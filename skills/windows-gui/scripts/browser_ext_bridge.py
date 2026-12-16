"""
Optional zero-restart Chrome/Edge Manifest V3 Browser Bridge (loopback-only, zero deps).

Allows everyday Chrome/Edge windows (WITHOUT restarting with `--remote-debugging-port`)
to connect to the existing local `windows-gui` HTTP daemon (`127.0.0.1:18765/ext/*`)
using the exact same random Bearer token. When installed and connected, `gui_browser_cdp`
and `gui_list_windows` transparently operate background tabs (list tabs, read text/tables/
links, query CSS/Shadow-DOM, click, fill, navigate, eval JS, resource timing, console logs).

100% optional: when not installed or disconnected, `is_connected()` returns `False` in
<0.1 ms and callers transparently fall back to CDP / UIA / OCR with zero errors.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import asyncio
import hashlib
import re
import threading
import time
from typing import Any
import uuid

_CONNECTED_TTL_S = 35.0
_MAX_QUEUE = 64
_MAX_CLIENTS = 16
_MAX_TABS = 1000
_LOCK = threading.RLock()
_CMD_COND = threading.Condition(_LOCK)


@dataclass(eq=False)
class ClientState:
    browser: str
    client_id: str
    last_seen: float = field(default_factory=time.monotonic)
    version: str = ""
    tabs: list[dict] = field(default_factory=list)
    pending: deque[dict] = field(default_factory=deque)
    waiters: dict[str, tuple[threading.Event, dict]] = field(default_factory=dict)
    poll_epoch: int = 0
    loop: asyncio.AbstractEventLoop | None = None
    ready: asyncio.Event | None = None
    qualified: bool = False
    identified_poll: bool = False

    @property
    def key(self) -> tuple[str, str]:
        return self.browser.casefold(), self.client_id

    @property
    def prefix(self) -> str:
        identity = "\0".join(self.key).encode("utf-8")
        return "ext-" + hashlib.sha256(identity).hexdigest()[:16] + ":"

    def notify(self) -> None:
        if self.ready is not None:
            try:
                self.loop.call_soon_threadsafe(self.ready.set)
            except RuntimeError:
                pass  # the ASGI event loop already exited
        else:
            _CMD_COND.notify_all()


_CLIENTS: dict[tuple[str, str], ClientState] = {}


def compact_tab_url(raw_url: str, max_len: int = 120) -> tuple[str, bool]:
    """Remove credentials and queries, preserving ordinary SPA fragments for callers."""
    original = str(raw_url or "")
    url = re.sub(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)[^/?#]+@", r"\1", original)
    url = url.split("?", 1)[0][:max_len]
    return url, original != url


def _sanitize_tabs(raw_tabs: Any) -> list[dict]:
    if not isinstance(raw_tabs, list):
        return []
    out = []
    for t in raw_tabs[:_MAX_TABS]:
        if not isinstance(t, dict) or not t.get("id"):
            continue
        raw_url = str(t.get("url") or "")
        clean_url, trunc = compact_tab_url(raw_url.split("#", 1)[0])
        title = str(t.get("title") or "").strip()
        if re.match(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*://|(?:[\w-]+\.)+[\w-]+[/?#])", title):
            title = clean_url
        entry = {"id": str(t["id"])[:120], "title": title[:60], "url": clean_url}
        if trunc and len(raw_url) > 120:
            entry["url_truncated"] = True
        for key in ("active", "discarded"):
            if t.get(key):
                entry[key] = True
        if isinstance(t.get("window_id"), int):
            entry["window_id"] = t["window_id"]
        out.append(entry)
    return out


def is_allowed_extension_origin(origin: str | None) -> bool:
    return not origin or bool(re.fullmatch(r"(?:chrome-)?extension://[a-z0-9_-]{1,64}", origin, re.I))


def _drop(client: ClientState) -> None:
    # Identity comparison protects a new connection from the old socket's finally.
    if _CLIENTS.get(client.key) is not client:
        return
    del _CLIENTS[client.key]
    client.pending.clear()
    for event, box in client.waiters.values():
        box["result"] = {"ok": False, "extension_connected": False, "error_code": "EXTENSION_DISCONNECTED",
                         "error": "Browser extension disconnected. Check the tab before retrying."}
        event.set()
    client.waiters.clear()
    client.notify()


def _live() -> list[ClientState]:
    now = time.monotonic()
    for client in list(_CLIENTS.values()):
        if now - client.last_seen > _CONNECTED_TTL_S:
            _drop(client)
    return list(_CLIENTS.values())


def _touch(client: ClientState, info: dict) -> None:
    client.last_seen = time.monotonic()
    if info.get("transport") == "poll" and info.get("client_id"):
        client.identified_poll = True
    if info.get("extension_version"):
        client.version = str(info["extension_version"])[:32]
    if isinstance(info.get("tabs"), list):
        client.tabs = _sanitize_tabs(info["tabs"])


def _key(info: dict) -> tuple[str, str]:
    return (str(info.get("browser") or "Chrome").strip().casefold()[:64],
            str(info.get("client_id") or "__default__").strip()[:64])


def _register(info: dict, *, socket: bool) -> ClientState | None:
    live = _live()
    key = _key(info)
    if not socket and not info.get("client_id") and not info.get("browser"):
        # Pre-client_id extensions omit metadata on subsequent polls.
        legacy = [c for c in live if c.client_id == "__default__" and c.ready is None]
        if len(live) == 1 and live[0].ready is None and not live[0].identified_poll and live[0].version.startswith("2.5."):
            key = live[0].key
        elif len(legacy) == 1:
            key = legacy[0].key
        elif live:
            return None
    prior = _CLIENTS.get(key)
    if prior and not socket:
        if prior.ready is not None:
            return None  # an old HTTP request must not steal WebSocket work
        client = prior
    else:
        if prior:
            _drop(prior)
        elif len(_CLIENTS) >= _MAX_CLIENTS:
            return None
        client = ClientState(str(info.get("browser") or "Chrome").strip()[:64], key[1])
        if socket:
            client.loop = asyncio.get_running_loop()
            client.ready = asyncio.Event()
        _CLIENTS[client.key] = client
        if len(_CLIENTS) > 1:
            for peer in _CLIENTS.values():
                peer.qualified = True
        elif socket or info.get("client_id") or (prior and prior.qualified):
            client.qualified = True
    _touch(client, info)
    client.poll_epoch += 1
    _CMD_COND.notify_all()
    return client


def _public_tab(client: ClientState, tab: dict) -> dict:
    out = dict(tab, browser=client.browser)
    if client.qualified:
        out["id"] = client.prefix + str(tab["id"])
    return out


def _combined(live: list[ClientState], limit: int | None = None) -> list[dict]:
    # Round robin keeps Edge visible even with 100+ Chrome tabs.
    out = []
    for i in range(max((len(c.tabs) for c in live), default=0)):
        for c in live:
            if i < len(c.tabs):
                item = _public_tab(c, c.tabs[i])
                if limit:
                    item.pop("window_id", None)
                    if len(live) == 1:
                        item.pop("browser", None)
                        item["title"] = item["title"][:48]
                out.append(item)
                if limit and len(out) >= limit:
                    return out
    return out


def is_connected() -> bool:
    with _LOCK:
        return bool(_live())


def quick_status() -> dict[str, Any]:
    with _LOCK:
        live = _live()
        return {
            "connected": bool(live),
            "browser": ", ".join(dict.fromkeys(c.browser for c in live)) or None,
            "extension_version": live[0].version if live else None,
            "client_count": len(live),
            "clients": [{"browser": c.browser, "transport": "ws" if c.ready else "poll",
                         "tab_count": len(c.tabs)} for c in live],
            "tab_count": sum(len(c.tabs) for c in live),
            "tabs": _combined(live, limit=20),
            "last_seen_age_s": round(time.monotonic()-max(c.last_seen for c in live), 2) if live else None,
        }


def handle_poll(*, client_info: dict | None = None, wait_ms: int = 20000) -> dict:
    """Legacy transport, with independent queues and one current poll per client."""
    deadline = time.monotonic() + max(0.0, min(25.0, float(wait_ms) / 1000))
    with _CMD_COND:
        client = _register(client_info or {}, socket=False)
        if client is not None:
            epoch = client.poll_epoch
            while _CLIENTS.get(client.key) is client and epoch == client.poll_epoch:
                if client.pending or deadline <= time.monotonic():
                    client.last_seen = time.monotonic()
                    return {"ok": True, "command": client.pending.popleft() if client.pending else None}
                _CMD_COND.wait(max(0, deadline-time.monotonic()))
        return {"ok": True, "command": None, "superseded": True}


def _reply(client: ClientState, cid: str, result: Any, tabs: Any) -> bool:
    if _CLIENTS.get(client.key) is not client:
        return False
    waiter = client.waiters.pop(cid, None)
    if waiter is None:
        return False
    payload = dict(result) if isinstance(result, dict) else {"ok": False, "error": "Invalid extension reply."}
    _touch(client, {"tabs": tabs})
    evt, box = waiter
    box["result"] = payload
    evt.set()
    return True


def handle_reply(cmd_id: str, result: Any, *, tabs: list | None = None, client_info: dict | None = None) -> dict:
    """Legacy replies cannot complete WebSocket requests or revive an expired client."""
    if not cmd_id:
        return {"ok": False, "error": "Missing command id."}
    with _LOCK:
        for client in _live():
            if (client.ready is not None or (client_info and client.key != _key(client_info))
                    or (client.identified_poll and not client_info)):
                continue
            if _reply(client, cmd_id, result, tabs):
                return {"ok": True, "delivered": True}
    return {"ok": True, "delivered": False}


def handle_disconnect(client_info: dict | None = None) -> dict:
    with _CMD_COND:
        live = _live()
        if not client_info and (len(live) > 1 or any(
                c.ready is not None or c.identified_poll or
                (c.qualified and not c.version.startswith(("2.5.", "2.6."))) for c in live)):
            return {"ok": False, "connected": True, "error": "Specify client_id and browser."}
        for client in live:
            if client.ready is not None and (not client_info or client_info.get("transport") == "poll"):
                continue
            if not client_info or client.key == _key(client_info):
                _drop(client)
        return {"ok": True, "connected": bool(_CLIENTS)}


def reset() -> None:
    with _CMD_COND:
        for client in list(_CLIENTS.values()):
            _drop(client)


def _error(code: str, message: str) -> dict:
    return {"ok": False, "bridge": "extension", "extension_connected": True, "error_code": code, "error": message}


def _pick(live: list[ClientState], args: dict) -> ClientState | dict:
    raw = str(args.get("tab_id") or "")
    matches = live
    if raw.startswith("ext-"):
        matches = [c for c in live if raw.startswith(c.prefix)]
        if matches:
            local = raw[len(matches[0].prefix):]
            if not local or len(local) > 16 or not local.isascii() or not local.isdecimal() or int(local) <= 0:
                return _error("INVALID_TAB_ID", "Pass the complete id from list_tabs.")
            args["tab_id"] = local
    elif len(live) > 1:
        if raw:
            matches = [c for c in live if any(tab["id"] == raw for tab in c.tabs)]
        elif args.get("tab_title") or args.get("tab_url"):
            title, url = (str(args.get(k) or "").casefold() for k in ("tab_title", "tab_url"))
            matches = [c for c in live if any(title in t["title"].casefold() and url in t["url"].casefold()
                                               for t in c.tabs)]
    if len(matches) != 1:
        code = "AMBIGUOUS_BROWSER_TARGET" if matches else "EXTENSION_TAB_NOT_FOUND"
        return _error(code, "No unique connected browser target. Call list_tabs and pass its complete id as tab_id.")
    return matches[0]


def browser_for(params: dict) -> str:
    """For focus and notification routing, never guess based on the most recent poll."""
    with _LOCK:
        selected = _pick(_live(), dict(params))
        return selected.browser if isinstance(selected, ClientState) else ""


def needs_precise_target(tab_id: str | None) -> bool:
    """Require a positive tab and window match for modern, multi-client transports."""
    with _LOCK:
        return str(tab_id or "").startswith("ext-") or any(c.qualified for c in _live())


def _public_result(client: ClientState, payload: dict) -> dict:
    result = dict(payload)
    result.setdefault("bridge", "extension")
    result.setdefault("extension_connected", True)
    result["browser"] = client.browser
    if client.qualified:
        if result.get("tab_id") is not None:
            result["tab_id"] = client.prefix + str(result["tab_id"])
        if isinstance(result.get("released_tabs"), list):
            result["released_tabs"] = [client.prefix + str(t) for t in result["released_tabs"]]
        if isinstance(result.get("opened_tabs"), list):
            result["opened_tabs"] = [
                {**t, "tab_id": client.prefix + str(t["tab_id"])} if isinstance(t, dict) and t.get("tab_id") else t
                for t in result["opened_tabs"]
            ]
    if isinstance(result.get("tabs"), list):
        result["tabs"] = [_public_tab(client, t) for t in _sanitize_tabs(result["tabs"])]
    return result


def call(action: str, params: dict | None = None, *, timeout_s: float = 15.0) -> dict:
    """Submit to one client. A synchronous tool waits outside the ASGI event loop."""
    args = dict(params or {})
    timeout = max(0.05, float(timeout_s))
    end = time.monotonic() + timeout
    requests = []
    with _CMD_COND:
        live = _live()
        if not live:
            return {"ok": False, "extension_connected": False, "cdp_available": False,
                    "error": "Optional browser bridge extension is not connected."}
        if len(live) > 1 and action in ("discover", "list_tabs") and not args.get("tab_id"):
            title, url = (str(args.get(k) or "").casefold() for k in ("tab_title", "tab_url"))
            tabs = [t for t in _combined(live) if title in t["title"].casefold() and url in t["url"].casefold()]
            return {"ok": True, "bridge": "extension", "extension_connected": True,
                    "tab_count": len(tabs), "tabs": tabs, "client_count": len(live)}
        if (action == "release_wake" and args.get("tab_id") is not None
                and not re.fullmatch(r"(?:ext-[0-9a-f]{16}:)?[1-9][0-9]{0,15}", str(args["tab_id"]))):
            return _error("INVALID_TAB_ID", "Pass the complete id from list_tabs, or omit tab_id for all tabs.")
        if action == "release_wake" and not any(args.get(k) for k in ("tab_id", "tab_title", "tab_url")):
            targets = live
        else:
            selected = _pick(live, args)
            if isinstance(selected, dict):
                return selected
            targets = [selected]
        if any(len(c.waiters) >= _MAX_QUEUE for c in targets):
            return _error("EXTENSION_QUEUE_FULL", "Browser extension command queue is full.")
        for client in targets:
            cid = uuid.uuid4().hex
            evt, box = threading.Event(), {}
            cmd = {"id": cid, "req_id": cid, "action": str(action), "params": args,
                   "expires_at": int((time.time() + timeout) * 1000)}
            requests.append((client, cmd, evt, box))
            client.waiters[cid] = evt, box
            client.pending.append(cmd)
            client.notify()

    results = []
    for client, cmd, evt, box in requests:
        try:
            evt.wait(max(0, end - time.monotonic()))
        finally:
            with _LOCK:
                client.waiters.pop(cmd["id"], None)
                if cmd in client.pending:
                    client.pending.remove(cmd)
        payload = dict(box.get("result") or {})
        if "result" not in box:
            payload = _error("EXTENSION_TIMEOUT",
                             f"Browser extension timed out after {timeout_s:.1f}s during '{action}'. "
                             "Check the tab for a native dialog with dismiss_dialog before retrying.")
        if args.get("tab_id") and action in ("dismiss_dialog", "activate_tab"):
            payload.setdefault("tab_id", args["tab_id"])
        results.append(_public_result(client, payload))
    return results[0] if len(results) == 1 else {
        "ok": all(r.get("ok") for r in results), "bridge": "extension", "clients": results,
    }


async def serve_socket(info: dict, receive, send) -> None:
    """Authenticated full-duplex transport. One sender per socket, no blocking pool."""
    with _CMD_COND:
        client = _register(info, socket=True)
    if client is None:
        await send({"type": "error", "error": "Too many browser clients."})
        return

    async def sender():
        while True:
            await client.ready.wait()
            with _LOCK:
                if _CLIENTS.get(client.key) is not client:
                    return
                if not client.pending:
                    client.ready.clear()
                    continue
                cmd = client.pending.popleft()
            await send({"type": "command", "req_id": cmd["req_id"], "command": cmd})

    async def receiver():
        while True:
            packet = await asyncio.wait_for(receive(), timeout=_CONNECTED_TTL_S)
            if not packet:
                return
            with _LOCK:
                if _CLIENTS.get(client.key) is not client:
                    return
                if packet.get("type") == "heartbeat":
                    _touch(client, packet)
                elif packet.get("type") == "reply":
                    _reply(client, str(packet.get("req_id") or ""), packet.get("result"), packet.get("tabs"))
                else:
                    return
            if packet.get("type") == "heartbeat":
                await send({"type": "pong"})

    tasks = []
    try:
        await send({"type": "ready", "heartbeat_ms": 20000})
        tasks = [asyncio.create_task(sender()), asyncio.create_task(receiver())]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        with _CMD_COND:
            _drop(client)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class LoopbackWebSocket(asyncio.Protocol):
    """Small RFC 6455 text transport used only if Uvicorn has no optional WS backend.

    Uvicorn's HTTP parser passes the parsed upgrade as a reconstructed request.
    No compression, extensions, binary data, or non-loopback peers are accepted.
    The same ASGI application still validates Host/Origin and the first frame.
    """
    limit = 8 * 1024 * 1024

    def __init__(self, config, server_state, **kwargs):
        self.app = config.loaded_app
        self.server = server_state
        self.queue = asyncio.Queue(maxsize=_MAX_QUEUE + 8)
        self.buffer = bytearray()
        self.fragment: bytearray | None = None
        self.queued_bytes = 0
        self.writable = asyncio.Event()
        self.writable.set()
        self.started = self.accepted = self.closed = False

    def connection_made(self, transport):
        self.transport = transport
        self.server.connections.add(self)
        self.timer = asyncio.get_running_loop().call_later(5.0, self.shutdown)

    def pause_writing(self):
        self.writable.clear()

    def resume_writing(self):
        self.writable.set()

    def connection_lost(self, exc):
        self.server.connections.discard(self)
        self.closed = True
        self.timer.cancel()
        self.writable.set()
        while not self.queue.empty():
            self.queue.get_nowait()
        self.queue.put_nowait({"type": "websocket.disconnect", "code": 1006})

    def shutdown(self, code=1001):
        if self.closed:
            return
        self.closed = True
        if self.accepted:
            self._write(8, code.to_bytes(2, "big"))
        else:
            self.transport.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        self.transport.close()

    def _upgrade(self, raw):
        import base64
        lines = raw.split(b"\r\n")
        if lines[0] != b"GET /ext/ws HTTP/1.1":
            raise ValueError
        headers = []
        for line in lines[1:]:
            name, value = line.split(b":", 1)
            headers.append((name.lower(), value.strip()))
        keys = [v for k, v in headers if k == b"sec-websocket-key"]
        values = dict(headers)
        if (len(keys) != 1 or len(base64.b64decode(keys[0], validate=True)) != 16
                or values.get(b"sec-websocket-version") != b"13"
                or values.get(b"upgrade", b"").lower() != b"websocket"):
            raise ValueError
        digest = hashlib.sha1(keys[0] + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()
        self.accept_key = base64.b64encode(digest)
        self.started = True
        self.queue.put_nowait({"type": "websocket.connect"})
        scope = {"type": "websocket", "scheme": "ws", "asgi": {"version": "3.0", "spec_version": "2.1"},
                 "http_version": "1.1", "path": "/ext/ws", "raw_path": b"/ext/ws", "query_string": b"",
                 "root_path": "", "headers": headers, "subprotocols": [],
                 "client": self.transport.get_extra_info("peername"), "server": self.transport.get_extra_info("sockname")}
        task = asyncio.create_task(self._run(scope))
        self.server.tasks.add(task)
        task.add_done_callback(self.server.tasks.discard)

    async def _run(self, scope):
        try:
            await self.app(scope, self._receive, self._send)
        finally:
            self.shutdown()

    async def _receive(self):
        item = await self.queue.get()
        self.queued_bytes -= item.pop("size", 0)
        return item

    async def _send(self, event):
        if self.closed:
            raise ConnectionError
        if event["type"] == "websocket.accept":
            self.transport.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                                 b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + self.accept_key + b"\r\n\r\n")
            self.accepted = True
            self.timer.cancel()
        elif event["type"] == "websocket.close":
            self.shutdown(event.get("code", 1000))
        elif self.accepted and event["type"] == "websocket.send":
            await asyncio.wait_for(self.writable.wait(), 5.0)
            raw = event["text"].encode("utf-8")
            if len(raw) > self.limit or self.closed:
                self.shutdown(1009)
                raise ConnectionError
            self._write(1, raw)

    def _write(self, opcode, data):
        n = len(data)
        length = bytes([n]) if n < 126 else b"\x7e" + n.to_bytes(2, "big") if n < 65536 else b"\x7f" + n.to_bytes(8, "big")
        self.transport.write(bytes([0x80 | opcode]) + length + data)

    def data_received(self, data):
        if self.closed:
            return
        self.buffer.extend(data)
        try:
            if not self.started:
                if len(self.buffer) > 16384:
                    raise ValueError
                end = self.buffer.find(b"\r\n\r\n")
                if end < 0:
                    return
                self._upgrade(bytes(self.buffer[:end]))
                del self.buffer[:end+4]
            while self.buffer and not self.closed:
                if not self.accepted:
                    raise ValueError
                if not self._frame():
                    break
        except (ValueError, asyncio.QueueFull, UnicodeError):
            self.shutdown(1002)

    def _frame(self):
        buf = self.buffer
        if len(buf) < 2:
            return False
        first, second = buf[:2]
        fin, op, n = first & 128, first & 15, second & 127
        if first & 112 or not second & 128 or op not in (0, 1, 8, 9, 10):
            raise ValueError
        if op >= 8 and (not fin or n > 125):
            raise ValueError
        offset = 4 if n == 126 else 10 if n == 127 else 2
        if len(buf) < offset + 4:
            return False
        if offset > 2:
            n = int.from_bytes(buf[2:offset], "big")
            if n < (126 if offset == 4 else 65536):
                raise ValueError
        if n + len(self.fragment or b"") + self.queued_bytes > self.limit:
            raise ValueError
        end = offset + 4 + n
        if len(buf) < end:
            return False
        mask = bytes(buf[offset:offset+4])
        word = int.from_bytes(buf[offset+4:end], "little")
        data = (word ^ int.from_bytes((mask * ((n+3)//4))[:n], "little")).to_bytes(n, "little")
        del buf[:end]
        if op == 8:
            self.shutdown(1000)
        elif op == 9:
            self._write(10, data)
        elif op != 10:
            if (op == 1) != (self.fragment is None):
                raise ValueError
            if self.fragment is None:
                self.fragment = bytearray()
            self.fragment.extend(data)
            if fin:
                self.queue.put_nowait({"type": "websocket.receive", "text": self.fragment.decode("utf-8"),
                                       "size": len(self.fragment)})
                self.queued_bytes += len(self.fragment)
                self.fragment = None
        return True
