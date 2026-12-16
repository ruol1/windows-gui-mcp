"""
Optional zero-dependency Chrome/Edge DevTools Protocol (CDP) hybrid bridge.

When a Chromium-based browser (Chrome, Edge, Electron) is running with
`--remote-debugging-port=<port>` on loopback (127.0.0.1), this module provides
direct DOM/CSS/Shadow-DOM querying, trusted CDP mouse/text input, JS evaluation,
page navigation, tab management, resource timing, and console log capture using
only Python stdlib (urllib + socket + RFC 6455 WebSocket client).

Strictly restricted to loopback hosts (127.0.0.1 / localhost / ::1).
When no debugging port is open, every function returns a structured
`{"ok": False, "cdp_available": False, ...}` response so callers seamlessly
fall back to UIA/OCR tools.
"""

from __future__ import annotations

import atexit
import base64
import hashlib
import http.client
import json
import os
import re
import select
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

DEFAULT_CDP_PORTS = (9222, 9223, 9229)
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _validate_port(port: int) -> int:
    p = int(port)
    if not 1 <= p <= 65535:
        raise ValueError(f"Invalid CDP port: {port}")
    return p


def _validate_loopback_ws(ws_url: str) -> tuple[str, int, str]:
    parsed = urlparse(ws_url)
    if parsed.scheme != "ws":
        raise ValueError(f"Only local ws:// CDP endpoints are supported (got {parsed.scheme!r}).")
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_HOSTS:
        raise ValueError(f"Refusing non-loopback CDP WebSocket host: {host!r}")
    port = _validate_port(parsed.port or 9222)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return ("127.0.0.1" if host == "localhost" else host), port, path


class _CdpHttpError(OSError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"CDP returned HTTP {status}")


def _http_json(port: int, path: str, method: str = "GET", timeout: float = 0.8) -> Any:
    # Avoid environment proxies and HTTP redirects, including from custom ports.
    connection = http.client.HTTPConnection("127.0.0.1", _validate_port(port), timeout=timeout)
    try:
        connection.request(method, path, headers={"Accept": "application/json"})
        with connection.getresponse() as resp:
            if not 200 <= resp.status < 300:
                raise _CdpHttpError(resp.status)
            raw = resp.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError("CDP metadata too large.")
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                return None
            try:
                return json.loads(text)
            except ValueError:
                return text
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Minimal RFC 6455 WebSocket Client (stdlib socket only, loopback-only)
# ---------------------------------------------------------------------------
class _LocalWebSocket:
    """Self-contained synchronous RFC 6455 WebSocket client for local CDP sockets."""

    def __init__(self, ws_url: str, timeout: float = 10.0):
        self.host, self.port, self.path = _validate_loopback_ws(ws_url)
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None
        self._buf = bytearray()

    def connect(self):
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        handshake = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(handshake)

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise ConnectionError("CDP WebSocket closed during HTTP upgrade handshake.")
            buf.extend(chunk)
            if len(buf) > 65536:
                sock.close()
                raise ConnectionError("CDP WebSocket HTTP handshake header too large.")

        sep = buf.index(b"\r\n\r\n")
        header_text = buf[:sep].decode("iso-8859-1", errors="replace")
        self._buf = bytearray(buf[sep + 4 :])
        lines = header_text.split("\r\n")
        if not lines or "101" not in lines[0]:
            sock.close()
            raise ConnectionError(f"CDP WebSocket upgrade failed: {lines[0] if lines else 'empty'}")

        headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != expected_accept:
            sock.close()
            raise ConnectionError("CDP WebSocket Sec-WebSocket-Accept mismatch.")
        self._sock = sock

    def close(self):
        if self._sock is not None:
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("CDP WebSocket connection closed unexpectedly.")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode: int, payload: bytes):
        assert self._sock is not None
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        if payload:
            # Mask the frame in native big-int loops, including a partial final word.
            stream = (mask * ((length + 3) // 4))[:length]
            masked = (int.from_bytes(payload, "little") ^ int.from_bytes(stream, "little")).to_bytes(length, "little")
            self._sock.sendall(bytes(header) + bytes(masked))
        else:
            self._sock.sendall(bytes(header))

    def send_text(self, text: str):
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, timeout: float | None = None) -> str:
        assert self._sock is not None
        if timeout is not None:
            self._sock.settimeout(max(0.05, float(timeout)))
        chunks: list[bytes] = []
        frame_opcode: int | None = None
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            data = self._recv_exact(length) if length else b""
            if mask and data:
                m0, m1, m2, m3 = mask
                arr = bytearray(data)
                for i in range(0, len(arr), 4):
                    arr[i] ^= m0
                    if i + 1 < len(arr):
                        arr[i + 1] ^= m1
                    if i + 2 < len(arr):
                        arr[i + 2] ^= m2
                    if i + 3 < len(arr):
                        arr[i + 3] ^= m3
                data = bytes(arr)

            if opcode == 0x9:  # Ping
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise ConnectionError("CDP WebSocket closed by browser.")
            if opcode in (0x1, 0x2):
                frame_opcode = opcode
                chunks = [data]
            elif opcode == 0x0 and frame_opcode is not None:
                chunks.append(data)
            if fin and frame_opcode is not None:
                return b"".join(chunks).decode("utf-8", errors="replace")


class BrowserDialogBlockedError(RuntimeError):
    """Raised immediately when Chrome emits Page.javascriptDialogOpening while executing a command."""

    def __init__(self, dialog_type: str = "dialog", dialog_message: str = ""):
        self.dialog_type = str(dialog_type or "dialog")
        self.dialog_message = str(dialog_message or "")
        super().__init__(
            f"Browser tab is blocked by a native JS '{self.dialog_type}' dialog"
            + (f" ({self.dialog_message!r})" if self.dialog_message else "")
            + ". Retry navigate with force=True, or call gui_browser_cdp(action='dismiss_dialog', accept=True/False)."
        )


def _dialog_blocked_payload(
    exc: BrowserDialogBlockedError,
    port: int | None,
    tab_id: str | None,
    action: str,
) -> dict[str, Any]:
    return {
        "ok": False,
        "cdp_available": True,
        "bridge": "cdp",
        "error_code": "BLOCKED_BY_BROWSER_DIALOG",
        "dialog_type": exc.dialog_type,
        "dialog_message": exc.dialog_message,
        "port": port,
        "tab_id": tab_id,
        "action": action,
        "error": str(exc),
    }


class CDPSession:
    """Short-lived synchronous CDP command/event session over _LocalWebSocket."""

    def __init__(self, ws_url: str, timeout: float = 10.0, *, auto_accept_dialogs: bool = False):
        self._ws = _LocalWebSocket(ws_url, timeout=timeout)
        self._req_id = 0
        self.events: list[dict[str, Any]] = []
        self.auto_accept_dialogs = bool(auto_accept_dialogs)
        self.navigation_sent = False

    def __enter__(self) -> "CDPSession":
        self._ws.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._ws.close()

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0,
             *, session_id: str | None = None) -> dict[str, Any]:
        self._req_id += 1
        rid = self._req_id
        payload: dict[str, Any] = {"id": rid, "method": method}
        if session_id:
            payload["sessionId"] = session_id
        if params:
            payload["params"] = params
        self._ws.send_text(json.dumps(payload, ensure_ascii=False))
        if method == "Page.navigate":
            self.navigation_sent = True
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP method '{method}' timed out after {timeout}s.")
            raw = self._ws.recv_text(timeout=rem)
            msg = json.loads(raw)
            if msg.get("id") == rid:
                if "error" in msg:
                    err = msg["error"]
                    raise RuntimeError(f"CDP {method} error ({err.get('code')}): {err.get('message')}")
                return msg.get("result") or {}
            if "method" in msg:
                self.events.append(msg)
                if msg.get("method") == "Page.javascriptDialogOpening":
                    dp = msg.get("params") or {}
                    dtype = str(dp.get("type") or "dialog")
                    dmsg = str(dp.get("message") or "")
                    if self.auto_accept_dialogs:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Timed out before handling the dialog.")
                        self._req_id += 1
                        self._ws.send_text(
                            json.dumps(
                                {
                                    "id": self._req_id,
                                    "method": "Page.handleJavaScriptDialog",
                                    "params": {"accept": True},
                                },
                                ensure_ascii=False,
                            )
                        )
                    else:
                        # For beforeunload under force=False, politely decline leaving (accept=False)
                        # before closing the CDP session so the renderer doesn't wedge on subsequent commands.
                        if dtype == "beforeunload":
                            try:
                                self._req_id += 1
                                self._ws.send_text(
                                    json.dumps(
                                        {
                                            "id": self._req_id,
                                            "method": "Page.handleJavaScriptDialog",
                                            "params": {"accept": False},
                                        },
                                        ensure_ascii=False,
                                    )
                                )
                            except Exception:
                                pass
                        raise BrowserDialogBlockedError(dialog_type=dtype, dialog_message=dmsg)

    def drain_events(self, duration_ms: int = 300) -> list[dict[str, Any]]:
        deadline = time.monotonic() + max(0.05, duration_ms / 1000.0)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                raw = self._ws.recv_text(timeout=rem)
                msg = json.loads(raw)
                if "method" in msg:
                    self.events.append(msg)
            except (socket.timeout, TimeoutError):
                break
        return list(self.events)


# Only idle sockets live in the pool. A long observer never owns the pool lock
# or blocks another tool targeting the same tab. Keep one idle socket per tab.
_POOL_LOCK = threading.Lock()
_POOL_TTL = 15.0
_POOL: dict[tuple[int, str], tuple[str, CDPSession, float]] = {}
_POOL_TIMER: threading.Timer | None = None
_POOL_EPOCH = 0
_POOL_DEADLINE = 0.0


def _schedule_expiry() -> None:
    global _POOL_TIMER, _POOL_DEADLINE
    if not _POOL:
        return
    expires = min(v[2] for v in _POOL.values())
    if _POOL_TIMER is not None:
        if _POOL_DEADLINE <= expires:
            return
        _POOL_TIMER.cancel()
    _POOL_DEADLINE = expires
    _POOL_TIMER = threading.Timer(max(.01, expires - time.monotonic()), _expire_sockets)
    _POOL_TIMER.daemon = True
    _POOL_TIMER.start()


def _expire_sockets() -> None:
    global _POOL_TIMER
    with _POOL_LOCK:
        if _POOL_TIMER is not threading.current_thread():
            return
        _POOL_TIMER = None
        now = time.monotonic()
        expired = [_POOL.pop(k)[1] for k, v in list(_POOL.items()) if v[2] <= now]
        _schedule_expiry()
    for sess in expired:
        sess._ws.close()


def clear_connections(port: int | None = None, tab_id: str | None = None) -> None:
    global _POOL_EPOCH, _POOL_TIMER
    with _POOL_LOCK:
        _POOL_EPOCH += 1
        sessions = [_POOL.pop(k)[1] for k in list(_POOL) if
                    (port is None or k[0] == port) and (tab_id is None or k[1] == tab_id)]
        if not _POOL and _POOL_TIMER is not None:
            _POOL_TIMER.cancel()
            _POOL_TIMER = None
    for sess in sessions:
        sess._ws.close()


atexit.register(clear_connections)


def _pooled_eval(port: int, tab_id: str, url: str, expression: str, await_promise: bool,
                 timeout: float, retry_read: bool) -> Any:
    key = (port, tab_id)
    with _POOL_LOCK:
        cached = _POOL.pop(key, None)
        epoch = _POOL_EPOCH
    for attempt in range(2):
        sess = None
        if cached is not None:
            previous_url, previous, expires = cached
            cached = None
            sock = previous._ws._sock
            if previous_url == url and expires > time.monotonic() and sock and sock.fileno() >= 0:
                # No subscriptions on these sockets. Queued data can be a close frame.
                if not select.select([sock], [], [], 0)[0]:
                    sess = previous
            if sess is None:
                previous._ws.close()
        try:
            if sess is None:
                sess = CDPSession(url, timeout=timeout)
                sess._ws.connect()
            sess.events.clear()
            value = _eval_in_session(sess, expression, await_promise=await_promise, timeout=timeout)
        except (ConnectionError, EOFError, OSError) as exc:
            if sess is not None:
                sess._ws.close()
            if attempt or not retry_read or isinstance(exc, TimeoutError):
                raise
            continue
        except BaseException:
            if sess is not None:
                sess._ws.close()
            raise
        with _POOL_LOCK:
            keep = epoch == _POOL_EPOCH and key not in _POOL and len(_POOL) < 32
            if keep:
                _POOL[key] = (url, sess, time.monotonic() + _POOL_TTL)
                _schedule_expiry()
        if not keep:
            sess._ws.close()
        return value


# ---------------------------------------------------------------------------
# Discovery & Tab Helpers
# ---------------------------------------------------------------------------
def _unavailable_response(ports_tried: list[int], detail: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "cdp_available": False,
        "ports_tried": ports_tried,
        "error": detail or f"No Chrome/Edge CDP debugging endpoint detected on localhost ports {ports_tried}.",
        "hint": (
            "Check the browser extension or existing CDP port, or use UIA/OCR. "
            "If direct CDP is needed, start Chrome/Edge once with --remote-debugging-port=9222 "
            "and reuse one dedicated --user-data-dir. Do not relaunch in a loop."
        ),
    }
    return out


def fast_probe_open_ports(ports: list[int], timeout: float = 0.08) -> list[int]:
    """
    Parallel non-blocking TCP connect probe on 127.0.0.1 so closed CDP ports fail in <= 80ms
    total instead of waiting sequentially on Windows SYN retries (~1.8s for 3 closed ports).
    """
    socks: dict[socket.socket, int] = {}
    open_ports: list[int] = []
    try:
        for p in ports:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.setblocking(False)
                err = s.connect_ex(("127.0.0.1", int(p)))
                if err == 0:
                    open_ports.append(int(p))
                    s.close()
                else:
                    socks[s] = int(p)
            except OSError:
                continue
        if socks:
            deadline = time.monotonic() + max(0.01, float(timeout))
            while socks:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                try:
                    _, writable, errored = select.select([], list(socks.keys()), list(socks.keys()), rem)
                except (OSError, ValueError):
                    break
                if not writable and not errored:
                    break
                for s in writable:
                    port_num = socks.pop(s, None)
                    try:
                        so_err = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                        if so_err == 0 and port_num is not None:
                            open_ports.append(port_num)
                    except OSError:
                        pass
                    finally:
                        try:
                            s.close()
                        except OSError:
                            pass
                for s in errored:
                    socks.pop(s, None)
                    try:
                        s.close()
                    except OSError:
                        pass
    finally:
        for s in list(socks.keys()):
            try:
                s.close()
            except OSError:
                pass
    # Preserve candidate ordering
    order = {int(p): idx for idx, p in enumerate(ports)}
    return sorted(set(open_ports), key=lambda p: order.get(p, 999))


_PORT_LOCK = threading.Lock()
_port_job: threading.Event | None = None
_port_candidates: tuple[int, ...] = ()
_port_checked = -10.0
_port_roots = None


def _browser_roots() -> frozenset[int] | None:
    """Cheap invalidation: browser roots and renamed apps with same-executable children."""
    try:
        import desktop_scope

        rows = desktop_scope.process_snapshot()
    except (ImportError, OSError):
        return None
    browsers = {"chrome.exe", "msedge.exe", "chromium.exe", "brave.exe", "vivaldi.exe",
                "opera.exe", "electron.exe", "msedgewebview2.exe"}
    names = {pid: name.casefold() for pid, _, name in rows}
    roots = {parent for pid, parent, _ in rows if parent and names.get(parent) == names[pid]}
    roots.update(pid for pid, parent, _ in rows if names[pid] in browsers and names.get(parent) != names[pid])
    return frozenset(roots)


def _refresh_debug_ports(done: threading.Event, roots: frozenset[int] | None) -> None:
    global _port_job, _port_checked, _port_candidates, _port_roots
    ports = ()
    try:
        import ps_worker

        # Keep WMI off the OCR / audio lane and use the interactive user session.
        result = ps_worker.call_office("cdp_ports", timeout=4.0)
        if result.get("ok"):
            ports = tuple(p for p in result.get("ports", []) if type(p) is int and 0 < p < 65536)[:32]
    except Exception:
        pass  # Optional discovery must not interfere with explicit or default ports.
    finally:
        with _PORT_LOCK:
            if _port_job is done:
                _port_candidates, _port_checked, _port_roots = ports, time.monotonic(), roots
                _port_job = None
            done.set()


def _process_debug_ports(quick: bool) -> tuple[int, ...]:
    """Coalesce concurrent scans. An overview never waits for WMI startup."""
    global _port_job
    roots = _browser_roots()
    with _PORT_LOCK:
        if roots == _port_roots and time.monotonic() - _port_checked < 5:
            return _port_candidates
        if _port_job is None:
            _port_job = threading.Event()
            threading.Thread(target=_refresh_debug_ports, args=(_port_job, roots), daemon=True,
                             name="gui-cdp-discovery").start()
        job = _port_job
    if not quick:
        job.wait(4.0)
    with _PORT_LOCK:
        return _port_candidates if _port_roots == roots else ()


def discover(
    port: int | None = None,
    ports: list[int] | None = None,
    timeout: float = 0.6,
    fast_probe: bool = True,
) -> dict[str, Any]:
    """Probe loopback CDP ports and return browser metadata + open page tabs."""
    candidates = [_validate_port(port)] if port is not None else [
        _validate_port(p) for p in (ports or list(DEFAULT_CDP_PORTS))
    ]
    if port is None and ports is None:
        candidates = list(dict.fromkeys([*candidates, *_process_debug_ports(quick=timeout <= 0.1)]))
    probe_list = (
        fast_probe_open_ports(candidates, timeout=min(0.10, float(timeout)))
        if fast_probe
        else candidates
    )
    endpoints = []
    for p in probe_list:
        try:
            ver = _http_json(p, "/json/version", timeout=timeout)
            if not isinstance(ver, dict) or not (ver.get("Browser") or ver.get("Protocol-Version")):
                continue
            raw_targets = _http_json(p, "/json/list", timeout=timeout) or []
            if not isinstance(raw_targets, list):
                continue
            pages = [
                {
                    "id": t.get("id"),
                    "title": t.get("title", ""),
                    "url": t.get("url", ""),
                    "type": t.get("type", ""),
                    "ws_url": t.get("webSocketDebuggerUrl"),
                }
                for t in raw_targets
                if isinstance(t, dict) and t.get("type") == "page"
            ]
            endpoints.append(
                {
                    "port": p,
                    "browser": ver.get("Browser", ""),
                    "protocol_version": ver.get("Protocol-Version", ""),
                    "user_agent": ver.get("User-Agent", ""),
                    "browser_ws_url": ver.get("webSocketDebuggerUrl"),
                    "page_count": len(pages),
                    "tabs": pages,
                }
            )
        except (http.client.HTTPException, OSError, ValueError):
            continue

    if not endpoints:
        return _unavailable_response(candidates)
    preferred = endpoints[0]
    if port is None and ports is None:
        # A Node inspector on 9229 is not a usable page if Electron has one.
        preferred = next((ep for ep in endpoints if ep["tabs"]), preferred)
    return {
        "ok": True,
        "cdp_available": True,
        "port": preferred["port"],
        "endpoints": endpoints,
        "tabs": preferred["tabs"],
    }


def _resolve_port_and_tabs(port: int | None = None) -> tuple[int | None, list[dict[str, Any]], dict[str, Any] | None]:
    disc = discover(port=port)
    if not disc.get("ok"):
        return None, [], disc
    return int(disc["port"]), list(disc["tabs"]), None


def list_tabs(
    port: int | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    resolved_port, tabs, err = _resolve_port_and_tabs(port=port)
    if err is not None:
        return err
    filtered = tabs
    if tab_url:
        q = tab_url.casefold()
        filtered = [t for t in filtered if q in str(t.get("url") or "").casefold()]
    if tab_title:
        q = tab_title.casefold()
        filtered = [t for t in filtered if q in str(t.get("title") or "").casefold()]
    return {"ok": True, "cdp_available": True, "port": resolved_port, "count": len(filtered), "tabs": filtered}


def _pick_tab(
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> tuple[int | None, dict[str, Any] | None, dict[str, Any] | None]:
    resolved_port, tabs, err = _resolve_port_and_tabs(port=port)
    if err is not None:
        return None, None, err
    if not tabs:
        return resolved_port, None, {"ok": False, "cdp_available": True, "port": resolved_port, "error": "No open page tabs found."}
    if tab_id:
        for t in tabs:
            if t.get("id") == tab_id:
                _touch_wake(resolved_port, str(t.get("id") or ""))
                return resolved_port, t, None
        return resolved_port, None, {"ok": False, "cdp_available": True, "port": resolved_port, "error": f"Tab id '{tab_id}' not found."}
    candidates = tabs
    if tab_url:
        q = tab_url.casefold()
        candidates = [t for t in candidates if q in str(t.get("url") or "").casefold()]
    if tab_title:
        q = tab_title.casefold()
        candidates = [t for t in candidates if q in str(t.get("title") or "").casefold()]
    if not candidates:
        return resolved_port, None, {
            "ok": False,
            "cdp_available": True,
            "port": resolved_port,
            "error": f"No tab matched filter (tab_url={tab_url!r}, tab_title={tab_title!r}).",
            "available_tabs": [{"id": t["id"], "title": t["title"], "url": t["url"]} for t in tabs[:10]],
        }
    # Prefer normal web/file tabs over chrome:// or devtools:// unless explicitly filtered
    if not tab_url and not tab_title:
        non_internal = [
            t for t in candidates
            if not str(t.get("url") or "").startswith(("devtools://", "chrome-extension://"))
        ]
        if non_internal:
            _touch_wake(resolved_port, str(non_internal[0].get("id") or ""))
            return resolved_port, non_internal[0], None
    _touch_wake(resolved_port, str(candidates[0].get("id") or ""))
    return resolved_port, candidates[0], None


def new_tab(url: str = "about:blank", port: int | None = None) -> dict[str, Any]:
    resolved_port, _, err = _resolve_port_and_tabs(port=port)
    if err is not None:
        return err
    assert resolved_port is not None
    encoded = quote(url, safe=":/?&=#%+-_.~")
    path = f"/json/new?{encoded}" if url else "/json/new"
    base = {"cdp_available": True, "port": resolved_port}
    try:
        try:
            res = _http_json(resolved_port, path, method="PUT", timeout=3.0)
        except _CdpHttpError as exc:
            # Only an explicit method rejection permits trying legacy GET.
            if exc.status not in (405, 501):
                raise
            res = _http_json(resolved_port, path, method="GET", timeout=3.0)
        if not isinstance(res, dict) or not isinstance(res.get("id"), str) or not res["id"].strip():
            raise ValueError("CDP returned no tab ID.")
    except (OSError, http.client.HTTPException, ValueError) as exc:
        if isinstance(exc, _CdpHttpError) and 400 <= exc.status < 500:
            return {**base, "ok": False, "error": str(exc)}
        return {**base, "ok": False, "error_code": "ACTION_UNCERTAIN", "do_not_retry": True,
                "error": f"Could not confirm new tab: {exc} Check list_tabs before taking further action."}
    return {**base, "ok": True, "tab_id": res["id"],
            "tab": {"id": res["id"], "title": res.get("title", ""), "url": res.get("url", url),
                    "ws_url": res.get("webSocketDebuggerUrl")}}


def activate_tab(tab_id: str, port: int | None = None, focus_window: bool = False) -> dict[str, Any]:
    resolved_port, tabs, err = _resolve_port_and_tabs(port=port)
    if err is not None:
        return err
    assert resolved_port is not None
    matched = next((t for t in tabs if str(t.get("id") or "") == str(tab_id)), None)
    tab_title = str((matched or {}).get("title") or "")
    tab_url = str((matched or {}).get("url") or "")
    try:
        res = _http_json(resolved_port, f"/json/activate/{quote(tab_id, safe='')}", method="GET", timeout=2.0)
        return {
            "ok": True,
            "cdp_available": True,
            "port": resolved_port,
            "tab_id": tab_id,
            "activated": True,
            "tab_title": tab_title,
            "tab_url": tab_url,
            "window_focused": False,
            "detail": res,
        }
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "error": str(exc)}


def _snapshot_tab_ids(port: int) -> set[str]:
    try:
        raw = _http_json(port, "/json/list", timeout=0.8) or []
        return {
            str(t.get("id"))
            for t in raw
            if isinstance(t, dict) and t.get("type") == "page" and t.get("id")
        }
    except Exception:
        return set()


def _diff_opened_tabs(port: int, before_ids: set[str]) -> list[dict[str, str]]:
    try:
        raw = _http_json(port, "/json/list", timeout=0.8) or []
        opened: list[dict[str, str]] = []
        for t in raw:
            if not isinstance(t, dict) or t.get("type") != "page":
                continue
            tid = str(t.get("id") or "")
            if tid and tid not in before_ids:
                opened.append(
                    {
                        "tab_id": tid,
                        "url": str(t.get("url") or ""),
                        "title": str(t.get("title") or ""),
                    }
                )
        return opened
    except Exception:
        return []


def _lookup_tab_url(port: int, tab_id: str, fallback: str = "") -> str:
    try:
        raw = _http_json(port, "/json/list", timeout=0.8) or []
        for t in raw:
            if isinstance(t, dict) and str(t.get("id") or "") == str(tab_id):
                return str(t.get("url") or fallback)
    except Exception:
        pass
    return fallback


def _is_nav_destroyed_error(msg: str) -> bool:
    low = str(msg or "").lower()
    return any(
        tok in low
        for tok in (
            "execution context was destroyed",
            "cannot find context",
            "inspected target navigated",
            "promise was collected",
            "target closed",
            "context with specified id",
            "frame with id",
        )
    )


def close_tab(tab_id: str, port: int | None = None) -> dict[str, Any]:
    resolved_port, _, err = _resolve_port_and_tabs(port=port)
    if err is not None:
        return err
    assert resolved_port is not None
    try:
        clear_connections(resolved_port, tab_id)
        res = _http_json(resolved_port, f"/json/close/{quote(tab_id, safe='')}", method="GET", timeout=2.0)
        return {"ok": True, "cdp_available": True, "port": resolved_port, "tab_id": tab_id, "detail": res}
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "error": str(exc)}


# ---------------------------------------------------------------------------
# Deep Shadow-DOM Aware JS Helpers
# ---------------------------------------------------------------------------
def _read_dom_core() -> str:
    scripts = Path(__file__).resolve().parent
    if scripts.name == "_runtime":
        source = scripts.parent / "_ext" / "dom_core.js"
    else:
        source = scripts.parents[2] / "extensions" / "browser-bridge" / "dom_core.js"
    return source.read_text(encoding="utf-8")


_DOM_CORE = _read_dom_core()


def _dom_expr(method: str, *args: Any) -> str:
    return f"({_DOM_CORE})(...{json.dumps([method, *args])})"


# Keep the same query/visibility primitives in the trusted-input JS snippets.
_HELPERS, _BOUNDARY, _ = _DOM_CORE.partition("// End shared helpers (CDP locator boundary).")
_JS_QUERY_DEEP = "const {queryAll: __agyQueryAll, editable: __agyEditable} = (" + (
    _HELPERS + "}" if _BOUNDARY else _DOM_CORE
) + ')("helpers");'


def _dom_read(method: str, *args: Any, **target: Any) -> dict[str, Any]:
    res = eval_js(_dom_expr(method, *args), await_promise=False, _retry_read=True, **target)
    if res.get("ok"):
        value = res.pop("value", None)
        if not isinstance(value, dict):
            return {**res, "ok": False, "error": "DOM operation returned no result."}
        res.update(value)
    return res



_JS_DISPATCH_DOM_CLICK = r"""
function __agyDispatchDomClick(el) {
  if (!el || !el.isConnected) return { ok: false, error: 'Target element is no longer connected.' };
  const r = el.getBoundingClientRect();
  const cx = r.left + r.width / 2;
  const cy = r.top + r.height / 2;
  const common = { bubbles: true, cancelable: true, composed: true, clientX: cx, clientY: cy, button: 0, buttons: 1 };
  try { el.dispatchEvent(new PointerEvent('pointerdown', common)); } catch (_) {}
  try { el.dispatchEvent(new MouseEvent('mousedown', common)); } catch (_) {}
  try { el.dispatchEvent(new PointerEvent('pointerup', { ...common, buttons: 0 })); } catch (_) {}
  try { el.dispatchEvent(new MouseEvent('mouseup', { ...common, buttons: 0 })); } catch (_) {}
  try { el.click(); } catch (_) {}
  return { ok: true, clicked: true };
}
"""

_JS_ARM_CLICK_PROBE = r"""(() => {
  try { if (window.__wguiClickProbe && typeof window.__wguiClickProbe.cleanup === 'function') window.__wguiClickProbe.cleanup(); } catch (_) {}
  const state = { mousedown: false, click: false, trusted: false };
  const onDown = (e) => { state.mousedown = true; if (e && e.isTrusted) state.trusted = true; };
  const onClick = (e) => { state.click = true; if (e && e.isTrusted) state.trusted = true; };
  document.addEventListener('mousedown', onDown, true);
  document.addEventListener('click', onClick, true);
  const cleanup = () => {
    try { document.removeEventListener('mousedown', onDown, true); } catch (_) {}
    try { document.removeEventListener('click', onClick, true); } catch (_) {}
  };
  window.__wguiClickProbe = { state, cleanup };
  return { ok: true, origin: performance.timeOrigin };
})()"""

_JS_CONSUME_CLICK_PROBE = r"""(() => {
  const probe = window.__wguiClickProbe;
  if (!probe) return { mousedown: false, click: false, trusted: false, origin: performance.timeOrigin };
  try { if (typeof probe.cleanup === 'function') probe.cleanup(); } catch (_) {}
  try { delete window.__wguiClickProbe; } catch (_) { window.__wguiClickProbe = null; }
  const st = probe.state || {};
  return { mousedown: Boolean(st.mousedown), click: Boolean(st.click), trusted: Boolean(st.trusted) };
})()"""

_JS_ARM_OPEN_SPY = r"""(() => {
  try { if (window.__wguiOpenSpy && typeof window.__wguiOpenSpy.origOpen === 'function') window.open = window.__wguiOpenSpy.origOpen; } catch (_) {}
  const origOpen = window.open;
  if (typeof origOpen !== 'function') return { ok: false };
  const state = { popup_blocked: false, blocked_open_urls: [] };
  window.open = function(...args) {
    let win = null;
    try { win = origOpen.apply(this, args); } catch (_) { win = null; }
    if (!win) {
      state.popup_blocked = true;
      const rawUrl = args.length > 0 ? args[0] : '';
      const strUrl = rawUrl !== null && rawUrl !== undefined ? String(rawUrl).trim() : '';
      if (strUrl) {
        try { state.blocked_open_urls.push(new URL(strUrl, location.href).href); }
        catch (_) { state.blocked_open_urls.push(strUrl); }
      }
    }
    return win;
  };
  window.__wguiOpenSpy = { origOpen, state };
  return { ok: true };
})()"""

_JS_CONSUME_OPEN_SPY = r"""(() => {
  const spy = window.__wguiOpenSpy;
  if (!spy) return { popup_blocked: false, blocked_open_urls: [] };
  try { if (typeof spy.origOpen === 'function') window.open = spy.origOpen; } catch (_) {}
  try { delete window.__wguiOpenSpy; } catch (_) { window.__wguiOpenSpy = null; }
  const st = spy.state || {};
  const urls = Array.isArray(st.blocked_open_urls) ? Array.from(new Set(st.blocked_open_urls)) : [];
  return { popup_blocked: Boolean(st.popup_blocked), blocked_open_urls: urls };
})()"""

_JS_DISMISS_SELECT_DOM = r"""(() => {
  const target = document.activeElement || window.__wguiLastSelectTrigger || document.body;
  const evInit = { key: 'Escape', code: 'Escape', keyCode: 27, which: 27, bubbles: true, composed: true };
  if (target) {
    try { target.dispatchEvent(new KeyboardEvent('keydown', evInit)); } catch (_) {}
    try { target.dispatchEvent(new KeyboardEvent('keyup', evInit)); } catch (_) {}
    try { if (typeof target.blur === 'function') target.blur(); } catch (_) {}
  }
  const trig = window.__wguiLastSelectTrigger;
  if (trig && trig !== target) {
    try { trig.dispatchEvent(new KeyboardEvent('keydown', evInit)); } catch (_) {}
    try { trig.dispatchEvent(new KeyboardEvent('keyup', evInit)); } catch (_) {}
    try { if (typeof trig.blur === 'function') trig.blur(); } catch (_) {}
  }
  return true;
})()"""


def _js_click_stored_slot(slot: str = "click") -> str:
    slot_prop = (
        "__wguiLastSelectTrigger"
        if slot == "select_trigger"
        else "__wguiLastSelectOption"
        if slot == "select_option"
        else "__wguiLastClickTarget"
    )
    return f"(() => {{ {_JS_DISPATCH_DOM_CLICK} return __agyDispatchDomClick(window.{slot_prop}); }})()"


def _dispatch_cdp_mouse_with_probe(
    sess: CDPSession,
    cx: float,
    cy: float,
    *,
    tab_hidden: bool = False,
    timeout_s: float = 1.5,
    ref: str | None = None,
) -> tuple[bool, str | None, bool]:
    """
    Send CDP Input.dispatchMouseEvent wrapped with a DOM delivery probe.
    Returns (ok, fallback_reason, navigated).
    """
    probe_armed = False
    armed = None
    try:
        armed = _eval_in_session(sess, _JS_ARM_CLICK_PROBE, await_promise=False, timeout=1.0)
        probe_armed = isinstance(armed, dict) and armed.get("ok") is True
    except Exception:
        probe_armed = False

    dispatch_err: str | None = None
    pressed = False
    try:
        sess.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy}, timeout=timeout_s)
        if ref:
            expr = _dom_expr("pageClickSelector", ref, 0, False, bool(getattr(sess, "sid", None)), {"x":cx, "y":cy})
            current = _eval_in_session(sess, expr, await_promise=False, timeout=timeout_s)
            if not isinstance(current, dict) or not current.get("ok"):
                raise _ClickTargetChanged("Target changed on mouse move.")
            probe_armed = True
        pressed = True
        try:
            sess.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1}, timeout=timeout_s)
        finally:
            sess.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1}, timeout=timeout_s)
    except _ClickTargetChanged:
        dispatch_err = "STALE_REF"
    except TimeoutError:
        dispatch_err = "dispatch_timeout"
    except Exception as exc:
        dispatch_err = f"dispatch_error:{str(exc)[:120]}"

    navigated = False
    probe_has_fields = False
    delivered = trusted_click = False
    if probe_armed:
        try:
            p_res = _eval_in_session(sess, _JS_CONSUME_CLICK_PROBE, await_promise=False, timeout=1.0)
            if isinstance(p_res, dict) and "mousedown" in p_res:
                probe_has_fields = True
                # The new document may already be ready instead of throwing
                # "execution context destroyed". Never click a fallback there.
                navigated = bool(isinstance(armed, dict) and armed.get("origin") and p_res.get("origin")
                                 and armed["origin"] != p_res["origin"])
                trusted_click = bool(p_res.get("click") and p_res.get("trusted"))
                delivered = bool(navigated or p_res.get("mousedown") or p_res.get("click"))
        except Exception as exc:
            if _is_nav_destroyed_error(str(exc)) or isinstance(exc, ConnectionError):
                navigated = True
                delivered = True

    # An unanswered press can already have changed the page (e.g. pointerdown).
    # Never dispatch a second click to a referenced control in that case.
    if ref and pressed and not (navigated or trusted_click):
        return False, "ACTION_UNCERTAIN", False
    if dispatch_err is not None:
        if dispatch_err == "STALE_REF":
            return False, dispatch_err, False
        if navigated or trusted_click:
            return True, None, navigated
        return False, dispatch_err, False
    if probe_has_fields and not delivered:
        return False, ("dropped_while_occluded" if tab_hidden else "event_not_delivered"), False
    return True, None, navigated


class _ClickTargetChanged(RuntimeError):
    pass


def _dispatch_dom_click_with_open_spy(
    sess: CDPSession,
    slot: str = "click",
    ref: str | None = None,
) -> tuple[bool, list[str]]:
    """
    Run full DOM pointer/mouse/click event chain on stored slot while spying on window.open
    to detect browser popup blocking. Returns (popup_blocked, blocked_open_urls).
    """
    spy_armed = False
    try:
        armed = _eval_in_session(sess, _JS_ARM_OPEN_SPY, await_promise=False, timeout=1.0)
        spy_armed = isinstance(armed, dict) and armed.get("ok") is True
    except Exception:
        spy_armed = False

    try:
        expr = _dom_expr("pageFinishRefClick", ref) if ref else _js_click_stored_slot(slot)
        delivery = _eval_in_session(sess, expr, await_promise=False, timeout=2.0)
        if not isinstance(delivery, dict) or not delivery.get("ok"):
            raise _ClickTargetChanged((delivery or {}).get("error") if isinstance(delivery, dict) else "Target unavailable.")
    except Exception as exc:
        if not (_is_nav_destroyed_error(str(exc)) or isinstance(exc, ConnectionError)):
            if spy_armed:
                try:
                    _eval_in_session(sess, _JS_CONSUME_OPEN_SPY, await_promise=False, timeout=1.0)
                except Exception:
                    pass
            raise

    if not spy_armed:
        return False, []
    try:
        spy_res = _eval_in_session(sess, _JS_CONSUME_OPEN_SPY, await_promise=False, timeout=1.0)
        if isinstance(spy_res, dict) and spy_res.get("popup_blocked") is True:
            raw_urls = spy_res.get("blocked_open_urls")
            urls = [str(u) for u in raw_urls] if isinstance(raw_urls, list) else []
            return True, urls
    except Exception:
        pass
    return False, []


def _eval_in_session(session: CDPSession, expression: str, await_promise: bool = True, timeout: float = 10.0) -> Any:
    res = session.send(
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": bool(await_promise),
            "userGesture": True,
        },
        timeout=timeout,
    )
    if "exceptionDetails" in res:
        det = res["exceptionDetails"]
        desc = (det.get("exception") or {}).get("description") or det.get("text") or "JS evaluation exception"
        raise RuntimeError(str(desc))
    obj = res.get("result") or {}
    return obj.get("value")


def eval_js(
    expression: str,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
    await_promise: bool = True,
    timeout_ms: int = 10000,
    *, _retry_read: bool = False,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    resolved_port, tab, err = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if err is not None:
        return err
    assert tab is not None
    assert resolved_port is not None
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "error": "Selected tab has no webSocketDebuggerUrl (may already be attached)."}
    prev_url = str(tab.get("url") or "")
    try:
        val = _pooled_eval(resolved_port, str(tab["id"]), ws_url, expression, await_promise,
                           max(0.2, timeout_ms / 1000.0), _retry_read)
        # Built-in reads return visibility inline. Do not probe arbitrary scripts
        # again after they might have changed or navigated the document.
        tab_hidden = val.get("tab_hidden") if isinstance(val, dict) else None
        return {
            "ok": True,
            "cdp_available": True,
            "port": resolved_port,
            "tab_id": tab["id"],
            "tab_url": tab["url"],
            "tab_hidden": tab_hidden,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "value": val,
        }
    except BrowserDialogBlockedError as exc:
        return _dialog_blocked_payload(exc, resolved_port, tab["id"], "eval_js")
    except (TimeoutError, socket.timeout) as exc:
        tab_hidden = False
        try:
            with CDPSession(ws_url, timeout=0.8) as p_sess:
                h_val = _eval_in_session(p_sess, "Boolean(document.hidden)", await_promise=False, timeout=0.5)
                if isinstance(h_val, bool):
                    tab_hidden = h_val
        except Exception:
            pass
        out: dict[str, Any] = {
            "ok": False,
            "cdp_available": True,
            "bridge": "cdp",
            "port": resolved_port,
            "tab_id": tab["id"],
            "tab_hidden": tab_hidden,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "error": str(exc),
        }
        if tab_hidden:
            out["hint"] = "tab_occluded_throttled"
        return out
    except Exception as exc:
        err_msg = str(exc)
        if _is_nav_destroyed_error(err_msg) or isinstance(exc, ConnectionError):
            cur_url = _lookup_tab_url(resolved_port, tab["id"], fallback=prev_url)
            if _is_nav_destroyed_error(err_msg) or (cur_url and cur_url != prev_url):
                return {
                    "ok": False,
                    "cdp_available": True,
                    "bridge": "cdp",
                    "error_code": "PAGE_NAVIGATED",
                    "port": resolved_port,
                    "tab_id": tab["id"],
                    "previous_url": prev_url,
                    "current_url": cur_url,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "error": f"Page navigated or reloaded during eval_js (context destroyed; current_url={cur_url}).",
                }
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": err_msg}


def _observed_main_load(events, requested, frame):
    """Require an ordered chain on this top-level frame for fast redirects."""
    current = frame.get("loaderId")
    if current == requested:
        return True
    if not frame.get("id") or not current:
        return False
    seen = False
    for event in events:
        if event.get("method") != "Page.frameNavigated":
            continue
        info = event.get("params", {}).get("frame", {})
        if info.get("id") != frame["id"] or info.get("parentId"):
            continue
        if info.get("loaderId") == requested:
            seen = True
        elif seen and info.get("loaderId") == current:
            return True
    return False


def navigate(
    url: str,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
    wait_load: bool = True,
    wait_until: str | None = None,
    force: bool = False,
    timeout_ms: int = 15000,
    wake: bool = False,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    resolved_port, tab, err = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if err is not None:
        return err
    assert tab is not None
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "error": "Selected tab has no webSocketDebuggerUrl."}
    raw_wu = str(wait_until).strip().lower() if wait_until is not None else ""
    if raw_wu in ("load", "domcontentloaded", "none"):
        eff_wait = raw_wu
    else:
        eff_wait = "load" if wait_load else "none"
    budget_s = max(0.001, timeout_ms / 1000.0)
    deadline = t0 + budget_s
    ready_state = None
    final_url = url
    final_title = ""
    sent = False

    def remaining():
        left = deadline - time.perf_counter()
        if left <= 0:
            raise TimeoutError("Navigation deadline elapsed.")
        return left

    def dispatched():
        out = {"ok": True, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"],
               "pending": True, "url": url, "wait_until": eff_wait, "forced": bool(force),
               "ready_state": None, "title": "", "tab_hidden": None,
               "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}
        if wake:
            out.update(auto_woken=False, wake_skipped="navigation_pending")
        return out

    def timed_out():
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"],
                "error_code": "NAVIGATION_TIMEOUT", "timed_out": True, "wait_until": eff_wait,
                "error": f"Navigation timed out after {timeout_ms}ms (wait_until={eff_wait}).",
                "ready_state": ready_state, "url": final_url, "requested_url": url,
                "do_not_retry": sent, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}

    try:
        tab_hidden = False
        text_len = -1
        with CDPSession(ws_url, timeout=remaining(), auto_accept_dialogs=bool(force)) as sess:
            sess.send("Page.enable", timeout=remaining())
            if force:
                try:
                    # The session already handles new dialogs. Probe for a
                    # pre-existing modal without changing the current document.
                    _eval_in_session(sess, "true", await_promise=False, timeout=min(1.2, remaining()))
                except Exception:
                    try:
                        sess.send("Page.handleJavaScriptDialog", {"accept": True}, timeout=min(1.0, remaining()))
                    except Exception:
                        pass
            # Page.navigate itself can block on response headers. In none mode
            # a pending command is a dispatch receipt, not a completed load.
            wait = remaining()
            first_event = len(sess.events)
            sent = True
            nav = sess.send("Page.navigate", {"url": url}, timeout=min(.18, wait) if eff_wait == "none" else wait)
            if nav.get("errorText"):
                return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": nav["errorText"]}
            if eff_wait == "none" and not wake:
                return {**dispatched(), "frame_id": nav.get("frameId")}
            loader = nav.get("loaderId")
            while eff_wait != "none" or wake:
                # A previous complete document may still be scriptable. Match
                # the committed main-frame loader before accepting its status.
                try:
                    if loader:
                        tree = sess.send("Page.getFrameTree", timeout=min(.14, remaining()) if eff_wait == "none" else remaining())
                        frame = tree["frameTree"]["frame"]
                        if not _observed_main_load(sess.events[first_event:], loader, frame):
                            if eff_wait == "none":
                                return dispatched()
                            time.sleep(min(.04, remaining()))
                            continue
                    st = _eval_in_session(
                        sess,
                        """({ready:document.readyState, url:location.href, title:document.title,
                            dom:performance.getEntriesByType('navigation')[0]?.domContentLoadedEventEnd > 0,
                            hidden:Boolean(document.hidden),
                            text_len:document.hidden ? (document.body?.innerText || '').trim().length : -1})""",
                        await_promise=False, timeout=min(.14, remaining()) if eff_wait == "none" else remaining(),
                    )
                except BrowserDialogBlockedError:
                    raise
                except RuntimeError as exc:
                    if not _is_nav_destroyed_error(str(exc)):
                        raise
                    st = None
                if eff_wait == "none" and not isinstance(st, dict):
                    return dispatched()
                remaining()
                if isinstance(st, dict):
                    # On a renderer swap the old document can still answer a
                    # read after the browser process reports a new loader.
                    # Only repeat the read. Never issue another navigation.
                    if loader and frame.get("url") and (
                            str(st.get("url") or "").partition("#")[0] != frame["url"].partition("#")[0]):
                        if eff_wait == "none":
                            return dispatched()
                        time.sleep(min(.04, remaining()))
                        continue
                    # The requested document has now been observed. Subsequent
                    # same-tab redirects can replace its loader before load.
                    loader = None
                    ready_state = st.get("ready")
                    final_url = st.get("url") or final_url
                    final_title = st.get("title") or ""
                    tab_hidden = bool(st.get("hidden"))
                    text_len = st.get("text_len", -1)
                    if (eff_wait == "none" or ready_state == "complete"
                            or (eff_wait == "domcontentloaded" and st.get("dom"))):
                        break
                time.sleep(min(.08, remaining()))
        out: dict[str, Any] = {
            "ok": True,
            "cdp_available": True,
            "port": resolved_port,
            "tab_id": tab["id"],
            "frame_id": nav.get("frameId"),
            "wait_until": eff_wait,
            "ready_state": ready_state,
            "url": final_url,
            "title": final_title,
            "tab_hidden": tab_hidden,
            "forced": bool(force),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if eff_wait == "none":
            out.update(pending=True, url=url, title="", ready_state=None)
        if tab_hidden and 0 <= text_len < 40:
            out["hint"] = "tab_occluded_throttled"
            if wake:
                if deadline - time.perf_counter() <= 1.25:
                    out.update(auto_woken=False, wake_skipped="time_budget")
                else:
                    woken = wake_tab(port=resolved_port, tab_id=tab["id"], timeout_ms=timeout_ms,
                                     _navigation=({**tab, "url": final_url}, deadline))
                    out["auto_woken"] = bool(woken.get("ok"))
                    if out["auto_woken"] and woken.get("tab_hidden") is False:
                        out["tab_hidden"] = False
                        out.pop("hint", None)
                out["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return out
    except BrowserDialogBlockedError as exc:
        return _dialog_blocked_payload(exc, resolved_port, tab["id"], "navigate")
    except TimeoutError:
        return dispatched() if sent and sess.navigation_sent and eff_wait == "none" else timed_out()
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"],
                "do_not_retry": sent, "error": str(exc)}



def dismiss_dialog(
    accept: bool = True,
    prompt_text: str | None = None,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    resolved_port, tab, err = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if err is not None:
        return err
    assert tab is not None
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "error": "Selected tab has no webSocketDebuggerUrl."}
    params: dict[str, Any] = {"accept": bool(accept)}
    if prompt_text is not None:
        params["promptText"] = str(prompt_text)
    # If an active Direct CDP wake_tab session already has Page.enable on this tab, use THAT session first!
    wake_sess = _get_wake_session(resolved_port, str(tab["id"]))
    if wake_sess is not None:
        try:
            wake_sess.send_command("Page.handleJavaScriptDialog", params, timeout=2.0)
            return {
                "ok": True,
                "cdp_available": True,
                "bridge": "cdp",
                "method": "cdp_wake_active_session",
                "port": resolved_port,
                "tab_id": tab["id"],
                "dismissed": True,
                "accept": bool(accept),
            }
        except Exception:
            pass
    try:
        with CDPSession(ws_url, timeout=2.5) as sess:
            # Send Page.handleJavaScriptDialog directly (browser-process command; avoid blocking Page.enable on paused renderer)
            sess.send("Page.handleJavaScriptDialog", params, timeout=2.0)
        return {
            "ok": True,
            "cdp_available": True,
            "bridge": "cdp",
            "port": resolved_port,
            "tab_id": tab["id"],
            "dismissed": True,
            "accept": bool(accept),
        }
    except TimeoutError as exc:
        return {
            "ok": False,
            "cdp_available": True,
            "bridge": "cdp",
            "error_code": "DISMISS_DIALOG_TIMEOUT",
            "dialog_blocking": True,
            "timed_out": True,
            "port": resolved_port,
            "tab_id": tab["id"],
            "error": str(exc),
        }
    except Exception as exc:
        err_msg = str(exc)
        # Confirm via fast 800ms liveness probe whether a pre-existing modal dialog is still blocking the tab
        blocked = False
        try:
            with CDPSession(ws_url, timeout=0.9) as probe_sess:
                _eval_in_session(probe_sess, "1", await_promise=False, timeout=0.8)
            blocked = False
        except (TimeoutError, socket.timeout, BrowserDialogBlockedError):
            blocked = True
        except Exception:
            blocked = False
        if blocked:
            return {
                "ok": False,
                "cdp_available": True,
                "bridge": "cdp",
                "error_code": "PREEXISTING_BROWSER_DIALOG",
                "dialog_blocking": True,
                "port": resolved_port,
                "tab_id": tab["id"],
                "error": f"Pre-existing native JS dialog is blocking tab (CDP returned: {err_msg}).",
            }
        is_no_dlg = "no dialog is showing" in err_msg.lower()
        return {
            "ok": False,
            "cdp_available": True,
            "bridge": "cdp",
            "error_code": "NO_DIALOG" if is_no_dlg else "DISMISS_DIALOG_FAILED",
            "dialog_blocking": False,
            "port": resolved_port,
            "tab_id": tab["id"],
            "error": err_msg,
        }


def set_files(
    file_paths: list[str],
    selector: str = 'input[type="file"]',
    index: int = 0,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    resolved_port, tab, err = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if err is not None:
        return err
    assert tab is not None
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "error": "Selected tab has no webSocketDebuggerUrl."}
    sel = selector or 'input[type="file"]'
    locate_js = f"""(() => {{
{_JS_QUERY_DEEP}
const els = __agyQueryAll({json.dumps(sel)});
const idx = Math.max(0, {int(index)});
return els[idx] || null;
}})()"""
    try:
        with CDPSession(ws_url, timeout=10.0) as sess:
            sess.send("DOM.enable", timeout=5.0)
            sess.send("DOM.getDocument", {"depth": 0}, timeout=5.0)
            eval_res = sess.send(
                "Runtime.evaluate",
                {"expression": locate_js, "returnByValue": False},
                timeout=5.0,
            )
            obj_id = (eval_res.get("result") or {}).get("objectId")
            if not obj_id:
                return {
                    "ok": False,
                    "cdp_available": True,
                    "port": resolved_port,
                    "tab_id": tab["id"],
                    "selector": sel,
                    "error": f"No file input matched selector {sel!r} at index {index}.",
                }
            desc = sess.send("DOM.describeNode", {"objectId": obj_id}, timeout=5.0)
            backend_id = (desc.get("node") or {}).get("backendNodeId")
            if not backend_id:
                return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": "Failed to resolve backendNodeId for file input."}
            sess.send("DOM.setFileInputFiles", {"backendNodeId": int(backend_id), "files": list(file_paths)}, timeout=5.0)
            verified: list[dict[str, Any]] = []
            try:
                chk = sess.send(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": obj_id,
                        "functionDeclaration": "function() { return Array.from(this.files || []).map(f => ({name: f.name, size: f.size, type: f.type})); }",
                        "returnByValue": True,
                    },
                    timeout=3.0,
                )
                val = (chk.get("result") or {}).get("value")
                if isinstance(val, list):
                    verified = val
            except Exception:
                pass
        return {
            "ok": True,
            "cdp_available": True,
            "bridge": "cdp",
            "method": "cdp_set_file_input_files",
            "port": resolved_port,
            "tab_id": tab["id"],
            "selector": sel,
            "index": int(index),
            "file_count": len(verified) or len(file_paths),
            "files": verified,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    except BrowserDialogBlockedError as exc:
        return _dialog_blocked_payload(exc, resolved_port, tab["id"], "set_files")
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}



def _strip_url_query(url: Any) -> str:
    """Strip authority userinfo (user:pass@), ?query, and #hash segments from a URL to prevent leaking secrets."""
    s = re.sub(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)[^/?#]+@", r"\1", str(url or ""))
    for sep in ("?", "#"):
        idx = s.find(sep)
        if idx >= 0:
            s = s[:idx]
    return s


def query_selector(
    selector: str,
    limit: int = 30,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    res = _dom_read("pageQuerySelector", selector, limit, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if not res.get("ok"):
        return res
    elements = res.get("elements") or res.get("matches") or []
    for item in elements:
        if isinstance(item, dict) and str(item.get("tag")).lower() == "input":
            if str(item.get("type")).strip().lower() == "password" and item.get("value"):
                item["value"] = "***"
    total = res.get("total", len(elements))
    res.update(selector=selector, elements=elements, matches=elements, total=total, count=total)
    return res


class _FrameCommands:
    """Bind click probes and input to a single flattened session and JS world."""
    def __init__(self, session: CDPSession, sid: str | None, context: int):
        self.session, self.sid, self.context = session, sid, context

    def send(self, method: str, params: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
        if method == "Runtime.evaluate":
            params = {**params, "contextId": self.context}
        return self.session.send(method, params, timeout, session_id=self.sid)


def click_selector(
    selector: str,
    index: int = 0,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
    frame_id: int | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    resolved_port, tab, err = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if err is not None:
        return err
    assert tab is not None
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "error": "Selected tab has no webSocketDebuggerUrl."}
    try:
        assert resolved_port is not None
        before_ids = _snapshot_tab_ids(resolved_port)
        tab_hidden = False
        debugger_fallback_reason: str | None = None
        popup_blocked = False
        blocked_open_urls: list[str] = []
        created_tabs: list[dict[str, str]] = []
        with CDPSession(ws_url, timeout=10.0) as parent:
            sess = parent
            sid = None
            if frame_id:
                frame = _frame_contexts(parent).get(frame_id)
                if frame is None:
                    return {"ok": False, "error_code": "STALE_REF", "error": "Frame no longer exists."}
                sid, ctx = frame
                sess = _FrameCommands(parent, sid, ctx)
            locate_js = _dom_expr("pageClickSelector", selector, index, False, bool(sid))
            info = _eval_in_session(sess, locate_js, await_promise=False)
            if not isinstance(info, dict) or not info.get("ok"):
                return {
                    "ok": False,
                    "cdp_available": True,
                    "port": resolved_port,
                    "tab_id": tab["id"],
                    "selector": selector,
                    **(info if isinstance(info, dict) else {"error": "Click target not found."}),
                }
            tab_hidden = bool(info.get("tab_hidden", False))
            w_val = float(info.get("w") or 0)
            h_val = float(info.get("h") or 0)
            in_viewport = bool(info.get("in_viewport", w_val > 0 and h_val > 0))
            used_cdp_mouse = False
            if w_val > 0 and h_val > 0 and in_viewport:
                cx, cy = float(info["cx"]), float(info["cy"])
                ok_cdp, fb_reason, _nav = _dispatch_cdp_mouse_with_probe(
                    sess,
                    cx,
                    cy,
                    tab_hidden=tab_hidden,
                    timeout_s=0.45 if tab_hidden else 1.5,
                    ref=selector if re.fullmatch(r"@e\d+", selector) else None,
                )
                if fb_reason == "ACTION_UNCERTAIN":
                    return {"ok": False, "error_code": fb_reason, "do_not_retry": True}
                if fb_reason == "STALE_REF":
                    return {"ok": False, "error_code": fb_reason, "error": "Target changed on mouse move."}
                if ok_cdp:
                    used_cdp_mouse = True
                    method = "cdp_input_mouse"
                else:
                    debugger_fallback_reason = fb_reason or "dispatch_failed"
            else:
                debugger_fallback_reason = "out_of_viewport" if not in_viewport else "invalid_coords"

            if not used_cdp_mouse:
                method = "dom_click_fallback"
                ref = selector if re.fullmatch(r"@e\d+", selector) else None
                try:
                    popup_blocked, blocked_open_urls = _dispatch_dom_click_with_open_spy(sess, ref=ref)
                except _ClickTargetChanged as exc:
                    return {"ok": False, "error_code": "STALE_REF", "error": str(exc), "tab_id": tab["id"]}
                if popup_blocked and blocked_open_urls:
                    for u in blocked_open_urls:
                        if u.lower().startswith(("http://", "https://")):
                            nt = new_tab(url=u, port=resolved_port)
                            if isinstance(nt, dict) and nt.get("ok") and isinstance(nt.get("tab"), dict):
                                t_obj = nt["tab"]
                                created_tabs.append(
                                    {
                                        "tab_id": str(t_obj.get("id") or ""),
                                        "url": str(t_obj.get("url") or u),
                                        "title": str(t_obj.get("title") or ""),
                                    }
                                )
                    if created_tabs:
                        method = "dom_click_fallback_tab_create"
        time.sleep(0.16)
        diff_tabs = _diff_opened_tabs(resolved_port, before_ids)
        seen_tids = {t["tab_id"] for t in diff_tabs}
        opened_tabs = list(diff_tabs) + [t for t in created_tabs if t["tab_id"] not in seen_tids]
        out: dict[str, Any] = {
            "ok": True,
            "cdp_available": True,
            "method": method,
            "port": resolved_port,
            "tab_id": tab["id"],
            "selector": f"@f{frame_id}:{selector[1:]}" if frame_id and re.fullmatch(r"@e\d+", selector) else selector,
            "tab_hidden": tab_hidden,
            "clicked": True,
            "element": {**info, "clicked": True},
            "trusted": used_cdp_mouse,
            "frame_id": frame_id or 0,
            "opened_tabs": opened_tabs,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if debugger_fallback_reason:
            out["debugger_fallback_reason"] = debugger_fallback_reason
        if popup_blocked:
            out["popup_blocked"] = True
            if blocked_open_urls:
                out["blocked_open_urls"] = blocked_open_urls
        if popup_blocked and method != "dom_click_fallback_tab_create":
            out["hint"] = "tab_occluded_popup_blocked"
        elif tab_hidden and method == "dom_click_fallback":
            out["hint"] = "tab_occluded_throttled"
        return out
    except BrowserDialogBlockedError as exc:
        return _dialog_blocked_payload(exc, resolved_port, tab["id"], "click")
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}



def fill_selector(
    selector: str,
    text: str,
    clear: bool = True,
    press_enter: bool = False,
    index: int = 0,
    blur: bool | None = None,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    # Keep input and focus checks in one page invocation. A subsequent CDP
    # Input.insertText command could be delivered to a different active field.
    result = page_command(
        "fill",
        {"selector": selector, "text": text, "clear": clear, "press_enter": press_enter,
         "index": index, "blur": blur},
        port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title,
    )
    result.setdefault("selector", selector)
    return result



def click_text(
    text: str,
    exact: bool = False,
    index: int = 0,
    selector: str | None = None,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    resolved_port, tab, err = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if err is not None:
        return err
    assert tab is not None
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "error": "Selected tab has no webSocketDebuggerUrl."}
    locate_js = _dom_expr("pageClickText", text, exact, index, selector, False)
    try:
        assert resolved_port is not None
        before_ids = _snapshot_tab_ids(resolved_port)
        tab_hidden = False
        debugger_fallback_reason: str | None = None
        popup_blocked = False
        blocked_open_urls: list[str] = []
        created_tabs: list[dict[str, str]] = []
        with CDPSession(ws_url, timeout=10.0) as sess:
            info = _eval_in_session(sess, locate_js, await_promise=False)
            if not isinstance(info, dict) or not info.get("ok"):
                return {
                    "ok": False,
                    "cdp_available": True,
                    "port": resolved_port,
                    "tab_id": tab["id"],
                    "matched_count": info.get("matched_count", 0) if isinstance(info, dict) else 0,
                    "error": (info.get("error") if isinstance(info, dict) and info.get("error") else f"No visible element matched text {text!r} (exact={exact})."),
                }
            tab_hidden = bool(info.get("tab_hidden", False))
            w_val = float(info.get("w") or 0)
            h_val = float(info.get("h") or 0)
            in_viewport = bool(info.get("in_viewport", w_val > 0 and h_val > 0))
            used_cdp_mouse = False
            if w_val > 0 and h_val > 0 and in_viewport:
                cx, cy = float(info["cx"]), float(info["cy"])
                ok_cdp, fb_reason, _nav = _dispatch_cdp_mouse_with_probe(
                    sess,
                    cx,
                    cy,
                    tab_hidden=tab_hidden,
                    timeout_s=0.45 if tab_hidden else 1.5,
                )
                if ok_cdp:
                    used_cdp_mouse = True
                    method = "cdp_input_mouse"
                else:
                    debugger_fallback_reason = fb_reason or "dispatch_failed"
            else:
                debugger_fallback_reason = "out_of_viewport" if not in_viewport else "invalid_coords"

            if not used_cdp_mouse:
                method = "dom_click_fallback"
                popup_blocked, blocked_open_urls = _dispatch_dom_click_with_open_spy(sess, slot="click")
                if popup_blocked and blocked_open_urls:
                    for u in blocked_open_urls:
                        if u.lower().startswith(("http://", "https://")):
                            nt = new_tab(url=u, port=resolved_port)
                            if isinstance(nt, dict) and nt.get("ok") and isinstance(nt.get("tab"), dict):
                                t_obj = nt["tab"]
                                created_tabs.append(
                                    {
                                        "tab_id": str(t_obj.get("id") or ""),
                                        "url": str(t_obj.get("url") or u),
                                        "title": str(t_obj.get("title") or ""),
                                    }
                                )
                    if created_tabs:
                        method = "dom_click_fallback_tab_create"
        time.sleep(0.16)
        diff_tabs = _diff_opened_tabs(resolved_port, before_ids)
        seen_tids = {t["tab_id"] for t in diff_tabs}
        opened_tabs = list(diff_tabs) + [t for t in created_tabs if t["tab_id"] not in seen_tids]
        out: dict[str, Any] = {
            "ok": True,
            "cdp_available": True,
            "bridge": "cdp",
            "clicked": True,
            "method": method,
            "port": resolved_port,
            "tab_id": tab["id"],
            "tab_hidden": tab_hidden,
            "matched_count": info.get("matched_count", 1),
            "index": info.get("index", 0),
            "exact_match": bool(info.get("exact_match")),
            "tag": info.get("tag"),
            "role": info.get("role"),
            "text": info.get("text"),
            "bounds": info.get("bounds"),
            "opened_tabs": opened_tabs,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if info.get("scoped_to_top_modal"):
            out["scoped_to_top_modal"] = True
            if info.get("total_visible_matches") is not None:
                out["total_visible_matches"] = info.get("total_visible_matches")
        if debugger_fallback_reason:
            out["debugger_fallback_reason"] = debugger_fallback_reason
        if popup_blocked:
            out["popup_blocked"] = True
            if blocked_open_urls:
                out["blocked_open_urls"] = blocked_open_urls
        if popup_blocked and method != "dom_click_fallback_tab_create":
            out["hint"] = "tab_occluded_popup_blocked"
        elif tab_hidden and method == "dom_click_fallback":
            out["hint"] = "tab_occluded_throttled"
        return out
    except BrowserDialogBlockedError as exc:
        return _dialog_blocked_payload(exc, resolved_port, tab["id"], "click_text")
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}



def select_option(
    option_text: str | list[str],
    selector: str | None = None,
    label: str | None = None,
    multiple: bool = False,
    exact: bool = False,
    index: int = 0,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    """Select one or more options from native <select> or AntD/ElementUI/Formily/MTD custom dropdown portals."""
    t0 = time.perf_counter()
    if isinstance(option_text, (list, tuple)):
        option_list = [str(x).strip() for x in option_text if str(x).strip()]
    else:
        s = str(option_text or "").strip()
        option_list = [s] if s else []
    if not option_list:
        return {"ok": False, "cdp_available": True, "error": "Provide non-empty option_text for action='select_option'."}
    is_multi = bool(multiple) or len(option_list) > 1
    resolved_port, tab, err = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if err is not None:
        return err
    assert tab is not None
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "error": "Selected tab has no webSocketDebuggerUrl."}

    prep_js = _dom_expr("pagePrepareSelectTrigger", selector, label, index, option_list, is_multi, exact)

    def click_ref(sess, ref):
        delivery = _eval_in_session(sess, _dom_expr("pageFinishRefClick", ref, True), await_promise=False)
        return delivery if isinstance(delivery, dict) else {"ok": False, "error_code": "STALE_REF"}

    read_back_js = _dom_expr("pageReadSelectValue")

    try:
        with CDPSession(ws_url, timeout=10.0) as sess:
            prep = _eval_in_session(sess, prep_js, await_promise=False)
            if not isinstance(prep, dict) or not prep.get("ok"):
                return {
                    "ok": False,
                    "cdp_available": True,
                    "bridge": "cdp",
                    "port": resolved_port,
                    "tab_id": tab["id"],
                    **({"error_code": prep["error_code"]} if isinstance(prep, dict) and prep.get("error_code") else {}),
                    "error": (prep.get("error") or "Select target unavailable." if isinstance(prep, dict) else "Failed to prepare select trigger."),
                }
            tab_hidden = bool(prep.get("tab_hidden", False))
            if prep.get("native_done"):
                return {
                    "ok": True,
                    "cdp_available": True,
                    "bridge": "cdp",
                    "method": "native_select",
                    "port": resolved_port,
                    "tab_id": tab["id"],
                    "tab_hidden": tab_hidden,
                    "selected": prep.get("selected") or [],
                    "value_after": prep.get("value_after") or "",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                }

            # Open trigger: skip CDP mouse when occluded/off-viewport (dropdown open needs no userGesture)
            pw, ph = float(prep.get("w") or 0), float(prep.get("h") or 0)
            trig_in_vp = bool(prep.get("in_viewport", pw > 0 and ph > 0))
            open_method = "dom_trigger_click"
            debugger_fallback_reason: str | None = None
            if prep.get("already_open"):
                open_method = "already_open"
            elif tab_hidden or not trig_in_vp or prep.get("covered") or pw <= 0 or ph <= 0:
                delivery = click_ref(sess, prep["ref"])
                if not delivery.get("ok"):
                    return delivery
                if prep.get("covered") and not tab_hidden:
                    open_method = "dom_trigger_retry"
                    debugger_fallback_reason = "covered"
                else:
                    debugger_fallback_reason = "skipped_while_occluded" if tab_hidden else (
                        "out_of_viewport" if not trig_in_vp else "invalid_coords")
            else:
                ok_open, open_err, _nav = _dispatch_cdp_mouse_with_probe(
                    sess, float(prep["cx"]), float(prep["cy"]), tab_hidden=tab_hidden, timeout_s=1.5,
                    ref=prep.get("ref"),
                )
                if open_err == "ACTION_UNCERTAIN":
                    return {"ok": False, "error_code": open_err, "do_not_retry": True}
                if open_err == "STALE_REF":
                    return {"ok": False, "error_code": open_err, "error": "Select trigger changed."}
                if ok_open:
                    open_method = "cdp_input_mouse"
                else:
                    debugger_fallback_reason = open_err or "dispatch_failed"
                    delivery = click_ref(sess, prep["ref"])
                    if not delivery.get("ok"):
                        return delivery
                    open_method = "dom_trigger_fallback"

            picked: list[str] = []
            last_opt_method: str | None = None
            for target_opt in option_list:
                hit: dict[str, Any] | None = None
                filtered_tried = False
                deadline = time.monotonic() + 2.2
                find_js = _dom_expr("pageFindPortalOption", target_opt, exact, prep["ref"])
                while time.monotonic() < deadline:
                    time.sleep(0.10)
                    probe = _eval_in_session(sess, find_js, await_promise=False)
                    if isinstance(probe, dict) and probe.get("error_code"):
                        return {**probe, "selected_so_far": picked}
                    if isinstance(probe, dict) and probe.get("found"):
                        hit = probe
                        break
                    if not filtered_tried and prep.get("has_search_input") and (deadline - time.monotonic()) < 1.7:
                        filtered_tried = True
                        filter_js = _dom_expr("pageFilterSelectInput", target_opt, prep["ref"])
                        try:
                            _eval_in_session(sess, filter_js, await_promise=False)
                        except Exception:
                            pass
                        time.sleep(0.20)
                    hit = probe if isinstance(probe, dict) else None
                if not hit or not hit.get("found"):
                    fail_out: dict[str, Any] = {
                        "ok": False,
                        "cdp_available": True,
                        "bridge": "cdp",
                        "port": resolved_port,
                        "tab_id": tab["id"],
                        "tab_hidden": tab_hidden,
                        "open_method": open_method,
                        "option_click_method": last_opt_method,
                        "error": f"Dropdown option {target_opt!r} not found in visible portal options.",
                        "visible_options": (hit or {}).get("visible_options", []),
                        "selected_so_far": picked,
                    }
                    if debugger_fallback_reason:
                        fail_out["debugger_fallback_reason"] = debugger_fallback_reason
                    if tab_hidden:
                        fail_out["hint"] = "tab_occluded_throttled"
                    return fail_out

                opt_hidden = bool(hit.get("tab_hidden", tab_hidden))
                hw, hh = float(hit.get("w") or 0), float(hit.get("h") or 0)
                opt_in_vp = bool(hit.get("in_viewport", hw > 0 and hh > 0))
                if opt_hidden or (not opt_in_vp) or hw <= 0 or hh <= 0:
                    delivery = click_ref(sess, hit["ref"])
                    if not delivery.get("ok"):
                        return {**delivery, "selected_so_far": picked}
                    last_opt_method = "dom_option_click"
                else:
                    ok_opt, opt_err, _nav = _dispatch_cdp_mouse_with_probe(
                        sess, float(hit["cx"]), float(hit["cy"]), tab_hidden=opt_hidden, timeout_s=1.5,
                        ref=hit.get("ref"),
                    )
                    if opt_err == "ACTION_UNCERTAIN":
                        return {"ok": False, "error_code": opt_err, "do_not_retry": True, "selected_so_far": picked}
                    if opt_err == "STALE_REF":
                        return {"ok": False, "error_code": opt_err, "error": "Option changed.", "selected_so_far": picked}
                    if ok_opt:
                        last_opt_method = "cdp_input_mouse"
                    else:
                        if not debugger_fallback_reason and opt_err:
                            debugger_fallback_reason = opt_err
                        delivery = click_ref(sess, hit["ref"])
                        if not delivery.get("ok"):
                            return {**delivery, "selected_so_far": picked}
                        last_opt_method = "dom_option_fallback"
                picked.append(str(hit.get("text") or target_opt))
                time.sleep(0.10)

            if is_multi and not prep.get("already_open"):
                esc_ok = False
                if not tab_hidden:
                    try:
                        sess.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27}, timeout=0.8)
                        sess.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27}, timeout=0.8)
                        esc_ok = True
                    except Exception:
                        esc_ok = False
                if not esc_ok:
                    try:
                        _eval_in_session(sess, _JS_DISMISS_SELECT_DOM, await_promise=False, timeout=1.0)
                    except Exception:
                        pass
                time.sleep(0.08)
            val_after = ""
            try:
                rb = _eval_in_session(sess, read_back_js, await_promise=False)
                if isinstance(rb, dict):
                    val_after = str(rb.get("value_after") or "")
            except Exception:
                pass
        ok_out: dict[str, Any] = {
            "ok": True,
            "cdp_available": True,
            "bridge": "cdp",
            "method": "custom_portal_select",
            "port": resolved_port,
            "tab_id": tab["id"],
            "tab_hidden": tab_hidden,
            "open_method": open_method,
            "option_click_method": last_opt_method,
            "selected": picked,
            "value_after": val_after,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
        if debugger_fallback_reason:
            ok_out["debugger_fallback_reason"] = debugger_fallback_reason
        return ok_out
    except BrowserDialogBlockedError as exc:
        return _dialog_blocked_payload(exc, resolved_port, tab["id"], "select_option")
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}



def set_date(
    text: str | list[str],
    selector: str | None = None,
    label: str | None = None,
    index: int = 0,
    press_enter: bool = True,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    """Set single or range date values on native date/month inputs or readonly AntD/ElementUI/Formily pickers."""
    import re as _re

    if isinstance(text, (list, tuple)):
        values = [str(v).strip() for v in text if str(v).strip()]
    else:
        values = [p.strip() for p in _re.split(r"\s*(?:~|至|\bto\b)\s*", str(text or ""), flags=_re.IGNORECASE) if p.strip()]
    if not values:
        return {"ok": False, "cdp_available": True, "error": "Provide non-empty date text (e.g. '2025-09' or '2025-09 ~ 2026-06') for action='set_date'."}

    expr = _dom_expr("pageSetDate", selector, label, values, index, press_enter)
    res = eval_js(expr, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title, await_promise=True, timeout_ms=15000)
    if not res.get("ok"):
        return res
    val = res.pop("value") or {}
    if not isinstance(val, dict) or not val.get("ok"):
        out_err: dict[str, Any] = {
            "ok": False,
            "cdp_available": True,
            "bridge": "cdp",
            "port": res.get("port"),
            "tab_id": res.get("tab_id"),
            "set_date": False,
            "error": (val.get("error") if isinstance(val, dict) and val.get("error") else "Failed to set date."),
        }
        if isinstance(val, dict):
            for k in ("expected", "expected_values", "value_after", "values_after", "method", "tab_hidden"):
                if k in val:
                    out_err[k] = val[k]
        return out_err
    res.update(val)
    res["bridge"] = "cdp"
    return res


_FRAME_READS = frozenset({"extract_tables", "snapshot_page", "snapshot_form", "query_selector", "get_text", "wait_for"})


def _frame_contexts(sess: CDPSession, deadline: float | None = None) -> dict[int, tuple[str | None, int]]:
    """Enumerate default contexts in the page process and flattened OOPIF targets."""
    end = deadline or time.monotonic() + 10.0

    def budget() -> float:
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError("Frame discovery timed out.")
        return left

    root = sess.send("Page.getFrameTree", timeout=budget())["frameTree"]["frame"]["id"]
    queue: list[str | None] = [None]
    seen = set()
    while queue:
        target = queue.pop(0)
        if target in seen:
            continue
        seen.add(target)
        sess.send("Target.setAutoAttach", {
            "autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True,
            "filter": [{"type": "iframe", "exclude": False}, {"exclude": True}],
        }, session_id=target, timeout=budget())
        sess.send("Page.enable", session_id=target, timeout=budget())
        sess.send("Runtime.enable", session_id=target, timeout=budget())
        for event in sess.events:
            if event.get("method") != "Target.attachedToTarget":
                continue
            sid = event["params"]["sessionId"]
            if sid not in seen and sid not in queue:
                queue.append(sid)
        if len(seen) + len(queue) > 128:
            raise RuntimeError("Frame count exceeds the safety bound (128).")
    frames: dict[int, tuple[str | None, int]] = {}
    for ev in sess.events:
        if ev.get("method") == "Runtime.executionContextCreated":
            ctx = ev["params"]["context"]
            aux = ctx.get("auxData", {})
            fid = aux.get("frameId")
            if not fid or not aux.get("isDefault"):
                continue
            # Derive a stable decimal frame key, never use traversal position.
            number = 0 if fid == root else int(hashlib.sha256(fid.encode()).hexdigest()[:10], 16) + 1
            if number in frames and frames[number] != (ev.get("sessionId"), ctx["id"]):
                raise RuntimeError("Frame context changed during enumeration; refresh snapshot_page.")
            frames[number] = (ev.get("sessionId"), ctx["id"])
            if len(frames) > 128:
                raise RuntimeError("Frame count exceeds the safety bound (128).")
    return frames


def _prefix_frame(value: dict[str, Any], number: int) -> dict[str, Any]:
    value["frame_id"] = number
    if number:
        for key in ("nodes", "fields", "buttons", "elements", "matches"):
            for node in value.get(key, []):
                if re.fullmatch(r"@e\d+", str(node.get("ref", ""))):
                    node["ref"] = f"@f{number}:{node['ref'][1:]}"
    return value


def _evaluate_frames(sess: CDPSession, action: str, params: dict[str, Any],
                     target: int | None, timeout: float, cancelled=None) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    if target == 0:
        sess.send("Page.enable", timeout=timeout)
        frames = {0: (None, None)}
    else:
        frames = _frame_contexts(sess, deadline)
    if target is not None and target not in frames:
        return {"ok": False, "error_code": "STALE_REF", "error": "No matching frame. Refresh snapshot_page."}
    pending = {}
    wait_id = os.urandom(12).hex() if action == "wait_for" else None
    if wait_id:
        params = dict(params, waitId=wait_id, observeFrames=target is None)
    collect_id = os.urandom(12).hex() if action == "scroll_collect" else None
    if collect_id:
        params = dict(params, collectionId=collect_id)
        if cancelled and (payload := cancelled()):
            return payload
    expression = _dom_expr("pageCommand", action, params)
    # Issue all evaluations before awaiting responses. A slow iframe must not
    # delay a positive wait in another frame or multiply the overall deadline.
    for number, (session_id, context) in frames.items():
        if target is not None and number != target:
            continue
        sess._req_id += 1
        pending[sess._req_id] = number
        msg: dict[str, Any] = {"id": sess._req_id, "method": "Runtime.evaluate", "params": {
            "expression": expression, "awaitPromise": True, "returnByValue": True,
            "userGesture": action not in _FRAME_READS and action not in ("_fingerprint", "scroll_collect"),
        }}
        if context is not None:
            msg["params"]["contextId"] = context
        if session_id:
            msg["sessionId"] = session_id
        if time.monotonic() >= deadline:
            raise TimeoutError("Frame dispatch timed out.")
        sess._ws.send_text(json.dumps(msg))
    results = []
    gone_only = params.get("text_gone") and not any(params.get(k) for k in ("text", "selector", "url_contains"))
    try:
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Frame evaluation timed out.")
            if collect_id and cancelled:
                if payload := cancelled():
                    return payload
                # Poll only between complete frames. A timed out recv in the
                # middle of a WebSocket frame would corrupt the stream.
                if not sess._ws._buf and not select.select([sess._ws._sock], [], [], min(remaining, .05))[0]:
                    continue
            reply = json.loads(sess._ws.recv_text(timeout=remaining))
            if reply.get("method") == "Page.javascriptDialogOpening":
                dialog = reply.get("params") or {}
                raise BrowserDialogBlockedError(dialog.get("type"), dialog.get("message"))
            if action == "wait_for" and reply.get("method") == "Target.detachedFromTarget":
                return {"ok": False, "error_code": "PAGE_NAVIGATED", "error": "A frame was replaced."}
            if reply.get("id") not in pending:
                continue
            number = pending.pop(reply["id"])
            raw = reply.get("result") or {}
            value = (raw.get("result") or {}).get("value")
            if not isinstance(value, dict):
                detail = (reply.get("error") or raw.get("exceptionDetails") or {})
                reason = detail.get("message") or detail.get("text") or "Frame context unavailable"
                value = {"ok": False, "error": reason, "error_code": "PAGE_NAVIGATED"
                         if _is_nav_destroyed_error(reason) else "FRAME_UNAVAILABLE"}
            _prefix_frame(value, number)
            if target is not None:
                return value
            if action == "wait_for" and (value.get("error_code") == "PAGE_NAVIGATED" or
                                         (value.get("matched") and not gone_only)):
                return value
            results.append(value)
    finally:
        if (wait_id or collect_id) and pending:
            registry = "windows-gui.waiters" if wait_id else "windows-gui.collect.cancel"
            cancel = f'globalThis[Symbol.for("{registry}")]?.get("{wait_id or collect_id}")?.()'
            cleanup_end = time.monotonic() + .25
            for number in pending.values():
                if time.monotonic() >= cleanup_end:
                    break
                sid, ctx = frames[number]
                try:
                    cleanup = {"expression": cancel}
                    if ctx is not None:
                        cleanup["contextId"] = ctx
                    sess.send("Runtime.evaluate", cleanup, timeout=.15, session_id=sid)
                except (OSError, RuntimeError):
                    pass
    results.sort(key=lambda frame: frame["frame_id"])
    if not results:
        return {"ok": False, "error": "No scriptable frames."}
    if action == "wait_for":
        return (next((r for r in results if not r.get("ok")), None) or
                next((r for r in results if not r.get("matched")), results[0]))
    return {"ok": any(r.get("ok") for r in results), "frame_count": len(results), "frames": results}


def page_command(action: str, params: dict[str, Any], *, port: int | None = None,
                 tab_id: str | None = None, tab_title: str | None = None,
                 tab_url: str | None = None, cancelled=None) -> dict[str, Any]:
    """Shared command for semantic snapshots, references, waits and child frames."""
    params = dict(params)
    frame_id = params.pop("frame_id", None)
    all_frames = params.pop("all_frames", False)
    timeout = max(1, min(32, params.get("timeout_ms", 15000) / 1000 + 1))
    match = re.fullmatch(r"@f(\d+):(e\d+)", str(params.get("selector", "")))
    if match:
        frame_id, all_frames = int(match[1]), False
        params["selector"] = "@" + match[2]
    if action == "click" and not all_frames:
        return click_selector(params["selector"], params.get("index", 0), port=port, tab_id=tab_id,
                              tab_title=tab_title, tab_url=tab_url, frame_id=frame_id)
    if not frame_id and not all_frames and action not in ("extract_tables", "scroll_collect", "_fingerprint"):
        res = eval_js(_dom_expr("pageCommand", action, params), port=port, tab_id=tab_id, tab_url=tab_url,
                      tab_title=tab_title, await_promise=True, timeout_ms=int(timeout * 1000),
                      _retry_read=action in _FRAME_READS)
        if res.get("ok"):
            result = res.pop("value", None)
            if isinstance(result, dict):
                res.update(result)
            else:
                res.update(ok=False, error="No page result.")
        return res
    if all_frames and action not in _FRAME_READS:
        return {"ok": False, "error": "Cannot broadcast an action. Specify one frame reference."}
    resolved, tab, error = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if error is not None:
        return error
    assert tab and resolved
    try:
        # Keep protocol subscriptions off pooled eval sockets.
        with CDPSession(tab["ws_url"], timeout=timeout) as sess:
            result = _evaluate_frames(sess, action, params, None if all_frames else int(frame_id or 0),
                                      timeout, cancelled)
        return {"bridge": "cdp", "port": resolved, "tab_id": tab["id"], "cdp_available": True, **result}
    except BrowserDialogBlockedError as exc:
        return _dialog_blocked_payload(exc, resolved, tab["id"], action)
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        return {"ok": False, "bridge": "cdp", "error": str(exc), "tab_id": tab["id"],
                "error_code": "PAGE_NAVIGATED" if _is_nav_destroyed_error(str(exc)) else "FRAME_UNAVAILABLE"}


def with_action_diff(perform, *, frame_id=None, cancelled=None, **target) -> dict[str, Any]:
    """Pin one tab across both probes. Never retry an action after a failed observation."""
    port, tab, error = _pick_tab(**target)
    if error:
        return error
    fixed = {"port": port, "tab_id": tab["id"]}
    params = {"frame_id": frame_id, "timeout_ms": 1800}

    def probe():
        try:
            result = page_command("_fingerprint", params, **fixed)
            return result.get("fingerprint") if result.get("ok") else None
        except (OSError, ValueError, RuntimeError):
            return None

    before = probe()
    if cancelled and (payload := cancelled()):
        return payload
    result = perform(**fixed)
    if not result.get("ok"):
        return result
    if before:
        time.sleep(.12)
        after = probe()
        if after:
            changed = [v for v in after.get("fallback", []) if v not in before.get("descriptions", [])]
            errors = dict.fromkeys(after["errors"] + changed)
            result["diff"] = {
                "url_changed": before["url"] != after["url"],
                "new_dialogs": len(set(after["dialogs"]) - set(before["dialogs"])),
                "closed_dialogs": len(set(before["dialogs"]) - set(after["dialogs"])),
                "validation_errors_added": [v for v in errors if v not in before["errors"]],
                "toasts": [v for v in after["toasts"] if v not in before["toasts"]],
            }
            return result
    result.update(diff=None, diff_error="Observation unavailable. Check the tab without repeating the action.")
    return result


def extract_tables(*, port=None, tab_id=None, tab_url=None, tab_title=None, **params):
    return page_command("extract_tables", params, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)


def scroll_collect(*, port=None, tab_id=None, tab_url=None, tab_title=None, **params):
    return page_command("scroll_collect", params, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)


def snapshot_page(port: int | None = None, tab_id: str | None = None, tab_url: str | None = None,
                  tab_title: str | None = None, **options: Any) -> dict[str, Any]:
    return page_command("snapshot_page", options, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)


def snapshot_form(
    selector: str | None = None,
    limit: int = 80,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    return _dom_read("pageSnapshotForm", selector, limit,
                     port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)


def wait_for_probe(
    selector: str | None = None,
    text: str | None = None,
    text_gone: str | None = None,
    url_contains: str | None = None,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    return _dom_read("pageWaitForProbe", selector, text, text_gone, url_contains, timeout_ms=3500,
                     port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)


def get_text(
    selector: str | None = None,
    include_links: bool = True,
    max_chars: int = 30000,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    return _dom_read("pageGetText", selector, include_links, max_chars,
                     port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)


def network_entries(
    limit: int = 50,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
    include_query: bool = False,
) -> dict[str, Any]:
    inc_q_js = "true" if include_query else "false"
    expr = f"""(() => {{
const includeQuery = {inc_q_js};
const cleanUrl = (u) => {{
  const s = String(u || '').replace(/^([a-zA-Z][a-zA-Z0-9+.-]*:\\/\\/)[^/?#]+@/, '$1');
  if (includeQuery) return s;
  const idx = s.search(/[?#]/);
  return idx >= 0 ? s.slice(0, idx) : s;
}};
const nav = performance.getEntriesByType('navigation').map(e => ({{
  type: 'navigation',
  name: cleanUrl(e.name),
  duration_ms: Math.round(e.duration * 10) / 10,
  transfer_size: e.transferSize || 0,
  response_status: e.responseStatus || null,
}}));
const res = performance.getEntriesByType('resource').slice(-{max(1, min(200, int(limit)))}).map(e => ({{
  type: e.initiatorType || 'resource',
  name: cleanUrl(e.name),
  duration_ms: Math.round(e.duration * 10) / 10,
  transfer_size: e.transferSize || 0,
  response_status: e.responseStatus || null,
}}));
return {{ navigation: nav, resources: res, tab_hidden: Boolean(document.hidden) }};
}})()"""
    res = eval_js(expr, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title, await_promise=False, _retry_read=True)
    if not res.get("ok"):
        return res
    val = res.pop("value") or {}
    nav_list = val.get("navigation", []) or []
    res_list = val.get("resources", []) or []
    if not include_query:
        for entry in nav_list:
            if isinstance(entry, dict) and "name" in entry:
                entry["name"] = _strip_url_query(entry["name"])
        for entry in res_list:
            if isinstance(entry, dict) and "name" in entry:
                entry["name"] = _strip_url_query(entry["name"])
    else:
        for entry in nav_list:
            if isinstance(entry, dict) and "name" in entry:
                entry["name"] = re.sub(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)[^/?#]+@", r"\1", str(entry["name"] or ""))
        for entry in res_list:
            if isinstance(entry, dict) and "name" in entry:
                entry["name"] = re.sub(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)[^/?#]+@", r"\1", str(entry["name"] or ""))
    res["navigation"] = nav_list
    res["resources"] = res_list
    res["count"] = len(res_list)
    return res


def console_logs(
    duration_ms: int = 400,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    resolved_port, tab, err = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if err is not None:
        return err
    assert tab is not None
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "error": "Selected tab has no webSocketDebuggerUrl."}
    try:
        with CDPSession(ws_url, timeout=max(3.0, duration_ms / 1000.0 + 2.0)) as sess:
            sess.send("Runtime.enable")
            sess.send("Log.enable")
            events = sess.drain_events(duration_ms=max(100, min(10000, int(duration_ms))))
        entries = []
        for ev in events:
            m = ev.get("method")
            p = ev.get("params") or {}
            if m == "Log.entryAdded":
                e = p.get("entry") or {}
                entries.append({"source": e.get("source"), "level": e.get("level"), "text": e.get("text"), "url": e.get("url")})
            elif m == "Runtime.consoleAPICalled":
                args_txt = " ".join(
                    str(a.get("value") if "value" in a else a.get("description") or a.get("type") or "")
                    for a in (p.get("args") or [])
                )
                entries.append({"source": "console", "level": p.get("type"), "text": args_txt})
            elif m == "Runtime.exceptionThrown":
                det = p.get("exceptionDetails") or {}
                txt = (det.get("exception") or {}).get("description") or det.get("text") or "Uncaught exception"
                entries.append({"source": "exception", "level": "error", "text": txt})
        return {
            "ok": True,
            "cdp_available": True,
            "port": resolved_port,
            "tab_id": tab["id"],
            "count": len(entries),
            "entries": entries,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}



# ---------------------------------------------------------------------------
# Direct CDP Occluded-Tab Background Wake (Page.startScreencast + Focus Emulation)
# ---------------------------------------------------------------------------
_WAKE_LOCK = threading.RLock()
_WAKE_SESSIONS: dict[tuple[int, str], "_CdpWakeSession"] = {}


def _clamp_wake_ttl_ms(raw: int | float | None) -> int:
    try:
        n = int(raw or 15000)
    except (TypeError, ValueError):
        return 15000
    return max(3000, min(60000, n))


class _CdpWakeSession:
    """Background daemon holding Page.startScreencast + focus emulation with sliding TTL."""

    def __init__(self, port: int, tab_id: str, ws_url: str, ttl_ms: int):
        self.port = int(port)
        self.tab_id = str(tab_id)
        self.ws_url = ws_url
        self.ttl_ms = _clamp_wake_ttl_ms(ttl_ms)
        self.expires_mono = time.monotonic() + self.ttl_ms / 1000.0
        self.expires_epoch_ms = int((time.time() + self.ttl_ms / 1000.0) * 1000)
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._cmd_lock = threading.Lock()
        self._pending: list[tuple[str, dict[str, Any] | None, threading.Event, dict[str, Any]]] = []
        self._start_error: str | None = None
        self.page_enabled = False
        self.focus_emulated = False
        self.screencast_active = False
        self._ws: _LocalWebSocket | None = None
        self._req_id = 0
        self._thread = threading.Thread(
            target=self._run,
            name=f"cdp-wake-{self.port}-{self.tab_id[:8]}",
            daemon=True,
        )

    def start(self, wait_timeout: float = 4.0) -> tuple[bool, str | None]:
        self._thread.start()
        if not self._ready_event.wait(timeout=wait_timeout):
            self.stop()
            return False, "Timed out starting Direct CDP wake session."
        if self._start_error:
            return False, self._start_error
        return True, None

    def touch(self, ttl_ms: int | None = None) -> int:
        if ttl_ms is not None:
            self.ttl_ms = _clamp_wake_ttl_ms(ttl_ms)
        self.expires_mono = time.monotonic() + self.ttl_ms / 1000.0
        self.expires_epoch_ms = int((time.time() + self.ttl_ms / 1000.0) * 1000)
        return self.expires_epoch_ms

    def is_alive(self) -> bool:
        return self._thread.is_alive() and not self._stop_event.is_set()

    def send_command(self, method: str, params: dict[str, Any] | None = None, timeout: float = 2.0) -> dict[str, Any]:
        if not self.is_alive():
            raise RuntimeError("Direct CDP wake session is no longer active.")
        done = threading.Event()
        box: dict[str, Any] = {}
        with self._cmd_lock:
            self._pending.append((method, params, done, box))
        if not done.wait(timeout=timeout):
            raise TimeoutError(f"CDP wake session command '{method}' timed out after {timeout}s.")
        if "error" in box:
            raise RuntimeError(str(box["error"]))
        return box.get("result") or {}

    def stop(self, join_timeout: float = 1.0) -> None:
        self._stop_event.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=join_timeout)

    def _send_sync(self, ws: _LocalWebSocket, method: str, params: dict[str, Any] | None = None, timeout: float = 1.5) -> dict[str, Any]:
        self._req_id += 1
        rid = self._req_id
        payload: dict[str, Any] = {"id": rid, "method": method}
        if params:
            payload["params"] = params
        ws.send_text(json.dumps(payload, ensure_ascii=False))
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP '{method}' timed out.")
            raw = ws.recv_text(timeout=rem)
            msg = json.loads(raw)
            if msg.get("id") == rid:
                if "error" in msg:
                    err = msg["error"]
                    raise RuntimeError(f"CDP {method} error ({err.get('code')}): {err.get('message')}")
                return msg.get("result") or {}
            if msg.get("method") == "Page.screencastFrame":
                sid = (msg.get("params") or {}).get("sessionId")
                if sid is not None:
                    self._ack_frame(ws, sid)

    def _ack_frame(self, ws: _LocalWebSocket, session_id: Any) -> None:
        try:
            self._req_id += 1
            ws.send_text(
                json.dumps(
                    {"id": self._req_id, "method": "Page.screencastFrameAck", "params": {"sessionId": session_id}},
                    ensure_ascii=False,
                )
            )
        except Exception:
            pass

    def _run(self) -> None:
        ws = _LocalWebSocket(self.ws_url, timeout=3.0)
        self._ws = ws
        try:
            ws.connect()
            if self._stop_event.is_set():
                return
            try:
                self._send_sync(ws, "Page.enable", timeout=1.2)
                self.page_enabled = True
            except Exception:
                pass
            if self._stop_event.is_set():
                return
            try:
                self._send_sync(ws, "Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=1.0)
                self.focus_emulated = True
            except Exception:
                pass
            if self._stop_event.is_set():
                return
            self._send_sync(
                ws,
                "Page.startScreencast",
                {"format": "jpeg", "quality": 10, "maxWidth": 32, "maxHeight": 32, "everyNthFrame": 60},
                timeout=1.5,
            )
            self.screencast_active = True
            self._ready_event.set()

            while not self._stop_event.is_set() and time.monotonic() < self.expires_mono:
                # Drain any queued synchronous command on the single reader thread
                queued = None
                with self._cmd_lock:
                    if self._pending:
                        queued = self._pending.pop(0)
                if queued is not None:
                    m, p, ev, box = queued
                    try:
                        box["result"] = self._send_sync(ws, m, p, timeout=1.8)
                    except Exception as exc:
                        box["error"] = str(exc)
                    finally:
                        ev.set()
                    continue

                try:
                    raw = ws.recv_text(timeout=0.18)
                    msg = json.loads(raw)
                    if msg.get("method") == "Page.screencastFrame":
                        sid = (msg.get("params") or {}).get("sessionId")
                        if sid is not None:
                            self._ack_frame(ws, sid)
                except (socket.timeout, TimeoutError):
                    continue
                except Exception:
                    break
        except Exception as exc:
            self._start_error = str(exc)
            self._ready_event.set()
        finally:
            try:
                if self.screencast_active:
                    self._send_sync(ws, "Page.stopScreencast", timeout=0.4)
            except Exception:
                pass
            try:
                if self.focus_emulated:
                    self._send_sync(ws, "Emulation.setFocusEmulationEnabled", {"enabled": False}, timeout=0.3)
            except Exception:
                pass
            self.screencast_active = False
            self.focus_emulated = False
            ws.close()
            with self._cmd_lock:
                while self._pending:
                    _, _, ev, box = self._pending.pop(0)
                    box["error"] = "Wake session closed."
                    ev.set()
            with _WAKE_LOCK:
                if _WAKE_SESSIONS.get((self.port, self.tab_id)) is self:
                    _WAKE_SESSIONS.pop((self.port, self.tab_id), None)


def _get_wake_session(port: int | None, tab_id: str | None) -> _CdpWakeSession | None:
    if port is None or not tab_id:
        return None
    with _WAKE_LOCK:
        sess = _WAKE_SESSIONS.get((int(port), str(tab_id)))
        if sess is not None and not sess.is_alive():
            _WAKE_SESSIONS.pop((int(port), str(tab_id)), None)
            return None
        return sess


def _touch_wake(port: int | None, tab_id: str | None) -> None:
    sess = _get_wake_session(port, tab_id)
    if sess is not None:
        sess.touch()


def wake_tab(
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
    timeout_ms: int = 15000,
    *, _navigation: tuple[dict[str, Any], float] | None = None,
) -> dict[str, Any]:
    """Wake an occluded background Chromium tab via low-res Page.startScreencast + focus emulation."""
    if _navigation:
        resolved_port, tab, err = port, _navigation[0], None
    else:
        resolved_port, tab, err = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if err is not None:
        return err
    assert tab is not None and resolved_port is not None
    tid = str(tab["id"])
    t_url = str(tab.get("url") or "")
    if t_url.lower().startswith(("chrome://", "edge://", "chrome-extension://", "devtools://", "about:")):
        return {
            "ok": False,
            "cdp_available": True,
            "bridge": "cdp",
            "error_code": "RESTRICTED_INTERNAL_PAGE",
            "port": resolved_port,
            "tab_id": tid,
            "error": f"Cannot wake restricted internal browser page: {t_url.split('?')[0]}",
        }
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "bridge": "cdp", "port": resolved_port, "tab_id": tid, "error": "Selected tab has no webSocketDebuggerUrl."}

    ttl_ms = _clamp_wake_ttl_ms(timeout_ms)
    key = (int(resolved_port), tid)
    with _WAKE_LOCK:
        existing = _WAKE_SESSIONS.get(key)
        if existing is not None and existing.is_alive():
            exp_ms = existing.touch(ttl_ms)
            sess = existing
            started_new = False
        else:
            sess = _CdpWakeSession(resolved_port, tid, ws_url, ttl_ms)
            _WAKE_SESSIONS[key] = sess
            started_new = True
    if started_new:
        # start() can also join a failed worker for up to one second.
        allowance = max(0.0, _navigation[1] - time.perf_counter() - 1.0) if _navigation else 4.0
        ok, start_err = sess.start(wait_timeout=min(4.0, allowance))
        if not ok:
            with _WAKE_LOCK:
                if _WAKE_SESSIONS.get(key) is sess:
                    _WAKE_SESSIONS.pop(key, None)
            return {"ok": False, "cdp_available": True, "bridge": "cdp", "port": resolved_port, "tab_id": tid, "error": start_err or "Failed to wake tab."}
        exp_ms = sess.expires_epoch_ms
        time.sleep(min(.2, max(0, _navigation[1] - time.perf_counter())) if _navigation else .2)

    if _navigation:
        # Reuse the wake channel instead of re-discovering the tab.
        result = {"ok": True, "woken": True}
        left = _navigation[1] - time.perf_counter()
        if left > 0:
            try:
                state = sess.send_command("Runtime.evaluate", {"expression": "document.hidden",
                                          "returnByValue": True}, timeout=min(1.5, left))
                result["tab_hidden"] = state.get("result", {}).get("value")
            except Exception:
                pass
        return result

    tab_hidden = False
    vis_state = "visible"
    try:
        ev = eval_js(
            "({ hidden: Boolean(document.hidden), visibility_state: String(document.visibilityState || '') })",
            port=resolved_port,
            tab_id=tid,
            await_promise=False,
            timeout_ms=1500,
        )
        if ev.get("ok") and isinstance(ev.get("value"), dict):
            tab_hidden = bool(ev["value"].get("hidden", False))
            vis_state = str(ev["value"].get("visibility_state") or ("hidden" if tab_hidden else "visible"))
    except Exception:
        pass
    return {
        "ok": True,
        "cdp_available": True,
        "bridge": "cdp",
        "port": resolved_port,
        "tab_id": tid,
        "woken": True,
        "tab_hidden": tab_hidden,
        "visibility_state": vis_state,
        "page_enabled": sess.page_enabled,
        "screencast_active": sess.screencast_active,
        "focus_emulated": sess.focus_emulated,
        "ttl_ms": ttl_ms,
        "expires_at": exp_ms,
    }


def release_wake(tab_id: str | None = None, port: int | None = None) -> dict[str, Any]:
    """Stop screencast + focus emulation and close Direct CDP wake session(s)."""
    to_stop: list[tuple[tuple[int, str], _CdpWakeSession]] = []
    with _WAKE_LOCK:
        for key, sess in list(_WAKE_SESSIONS.items()):
            k_port, k_tid = key
            if port is not None and k_port != int(port):
                continue
            if tab_id is not None and str(tab_id).strip() and k_tid != str(tab_id).strip():
                continue
            to_stop.append((key, sess))
            _WAKE_SESSIONS.pop(key, None)
    released_tabs: list[str] = []
    for (_, k_tid), sess in to_stop:
        try:
            sess.stop(join_timeout=0.8)
        except Exception:
            pass
        released_tabs.append(k_tid)
    out: dict[str, Any] = {
        "ok": True,
        "cdp_available": True,
        "bridge": "cdp",
        "released": len(released_tabs) > 0,
        "released_count": len(released_tabs),
        "released_tabs": released_tabs,
    }
    if tab_id is not None and str(tab_id).strip():
        out["tab_id"] = str(tab_id).strip()
        if not released_tabs:
            out["already_released"] = True
    return out


def release_wake_all_silent() -> None:
    try:
        if _WAKE_SESSIONS:
            release_wake(tab_id=None, port=None)
    except Exception:
        pass


atexit.register(release_wake_all_silent)
