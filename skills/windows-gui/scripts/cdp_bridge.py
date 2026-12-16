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
import json
import os
import re
import select
import socket
import struct
import threading
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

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


def _http_json(port: int, path: str, method: str = "GET", timeout: float = 0.8) -> Any:
    port = _validate_port(port)
    url = f"http://127.0.0.1:{port}{path}"
    req = Request(url, method=method, headers={"Accept": "application/json"})
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw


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
            m0, m1, m2, m3 = mask
            masked = bytearray(payload)
            for i in range(0, length, 4):
                masked[i] ^= m0
                if i + 1 < length:
                    masked[i + 1] ^= m1
                if i + 2 < length:
                    masked[i + 2] ^= m2
                if i + 3 < length:
                    masked[i + 3] ^= m3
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

    def __enter__(self) -> "CDPSession":
        self._ws.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._ws.close()

    def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        self._req_id += 1
        rid = self._req_id
        payload: dict[str, Any] = {"id": rid, "method": method}
        if params:
            payload["params"] = params
        self._ws.send_text(json.dumps(payload, ensure_ascii=False))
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
    probe_list = (
        fast_probe_open_ports(candidates, timeout=min(0.10, float(timeout)))
        if fast_probe
        else candidates
    )
    endpoints = []
    for p in probe_list:
        try:
            ver = _http_json(p, "/json/version", timeout=timeout)
            if not isinstance(ver, dict):
                continue
            raw_targets = _http_json(p, "/json/list", timeout=timeout) or []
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
        except (URLError, HTTPError, OSError, TimeoutError, ValueError):
            continue

    if not endpoints:
        return _unavailable_response(candidates)
    return {
        "ok": True,
        "cdp_available": True,
        "port": endpoints[0]["port"],
        "endpoints": endpoints,
        "tabs": endpoints[0]["tabs"],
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
    # Chrome 113+ requires PUT for /json/new; older versions accept GET
    last_exc: Exception | None = None
    for method in ("PUT", "GET"):
        try:
            res = _http_json(resolved_port, path, method=method, timeout=3.0)
            if isinstance(res, dict):
                return {
                    "ok": True,
                    "cdp_available": True,
                    "port": resolved_port,
                    "tab": {
                        "id": res.get("id"),
                        "title": res.get("title", ""),
                        "url": res.get("url", url),
                        "ws_url": res.get("webSocketDebuggerUrl"),
                    },
                }
        except Exception as exc:
            last_exc = exc
    return {"ok": False, "cdp_available": True, "port": resolved_port, "error": f"Failed to open new tab: {last_exc}"}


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
        res = _http_json(resolved_port, f"/json/close/{quote(tab_id, safe='')}", method="GET", timeout=2.0)
        return {"ok": True, "cdp_available": True, "port": resolved_port, "tab_id": tab_id, "detail": res}
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "error": str(exc)}


# ---------------------------------------------------------------------------
# Deep Shadow-DOM Aware JS Helpers
# ---------------------------------------------------------------------------
_JS_QUERY_DEEP = r"""
function __agyQueryAll(selector) {
  let direct = [];
  try { direct = Array.from(document.querySelectorAll(selector)); } catch (e) { throw e; }
  if (direct.length > 0) return direct;
  const out = [];
  const seen = new Set();
  function walk(root) {
    let matched = [];
    try { matched = root.querySelectorAll(selector); } catch (_) {}
    for (const el of matched) {
      if (!seen.has(el)) { seen.add(el); out.push(el); }
    }
    const all = root.querySelectorAll('*');
    for (const node of all) {
      if (node.shadowRoot) walk(node.shadowRoot);
    }
  }
  walk(document);
  return out;
}
"""


_JS_IS_VISIBLE = r"""
function __agyIsVisible(el) {
  const r = el.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return false;
  const cs = window.getComputedStyle(el);
  if (cs.display === 'none' || cs.visibility === 'hidden') return false;
  if (parseFloat(cs.opacity || '1') <= 0) return false;
  return true;
}
"""

_JS_DISARM_BEFOREUNLOAD = r"""(() => {
  try { window.onbeforeunload = null; } catch (_) {}
  try {
    if (typeof BeforeUnloadEvent !== 'undefined' && BeforeUnloadEvent.prototype) {
      BeforeUnloadEvent.prototype.preventDefault = function() {};
      Object.defineProperty(BeforeUnloadEvent.prototype, 'returnValue', {
        configurable: true,
        get() { return ''; },
        set() {},
      });
    }
  } catch (_) {}
  try {
    if (!window.__wguiOrigAddEventListener) {
      const orig = window.addEventListener;
      window.__wguiOrigAddEventListener = orig;
      window.addEventListener = function(type, ...rest) {
        if (String(type || '').toLowerCase() === 'beforeunload') return;
        return orig.call(this, type, ...rest);
      };
    }
  } catch (_) {}
  return true;
})()"""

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
  return { ok: true };
})()"""

_JS_CONSUME_CLICK_PROBE = r"""(() => {
  const probe = window.__wguiClickProbe;
  if (!probe) return { mousedown: false, click: false, trusted: false };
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
) -> tuple[bool, str | None, bool]:
    """
    Send CDP Input.dispatchMouseEvent wrapped with a DOM delivery probe.
    Returns (ok, fallback_reason, navigated).
    """
    probe_armed = False
    try:
        armed = _eval_in_session(sess, _JS_ARM_CLICK_PROBE, await_promise=False, timeout=1.0)
        probe_armed = isinstance(armed, dict) and armed.get("ok") is True
    except Exception:
        probe_armed = False

    dispatch_err: str | None = None
    try:
        sess.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy}, timeout=timeout_s)
        sess.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1}, timeout=timeout_s)
        sess.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1}, timeout=timeout_s)
    except TimeoutError:
        dispatch_err = "dispatch_timeout"
    except Exception as exc:
        dispatch_err = f"dispatch_error:{str(exc)[:120]}"

    navigated = False
    probe_has_fields = False
    delivered = False
    if probe_armed:
        try:
            p_res = _eval_in_session(sess, _JS_CONSUME_CLICK_PROBE, await_promise=False, timeout=1.0)
            if isinstance(p_res, dict) and "mousedown" in p_res:
                probe_has_fields = True
                delivered = bool(p_res.get("mousedown") or p_res.get("click"))
        except Exception as exc:
            if _is_nav_destroyed_error(str(exc)) or isinstance(exc, ConnectionError):
                navigated = True
                delivered = True

    if dispatch_err is not None:
        if navigated:
            return True, None, True
        return False, dispatch_err, False
    if probe_has_fields and not delivered:
        return False, ("dropped_while_occluded" if tab_hidden else "event_not_delivered"), False
    return True, None, navigated


def _dispatch_dom_click_with_open_spy(
    sess: CDPSession,
    slot: str = "click",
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
        _eval_in_session(sess, _js_click_stored_slot(slot), await_promise=False, timeout=2.0)
    except Exception as exc:
        if not (_is_nav_destroyed_error(str(exc)) or isinstance(exc, ConnectionError)):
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
        tab_hidden = False
        with CDPSession(ws_url, timeout=max(2.0, timeout_ms / 1000.0)) as sess:
            val = _eval_in_session(sess, expression, await_promise=await_promise, timeout=max(2.0, timeout_ms / 1000.0))
            try:
                h_val = _eval_in_session(sess, "Boolean(document.hidden)", await_promise=False, timeout=0.5)
                if isinstance(h_val, bool):
                    tab_hidden = h_val
            except Exception:
                pass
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
    timeout_s = max(2.0, timeout_ms / 1000.0)
    try:
        tab_hidden = False
        text_len = -1
        with CDPSession(ws_url, timeout=timeout_s, auto_accept_dialogs=bool(force)) as sess:
            sess.send("Page.enable", timeout=timeout_s)
            if force:
                try:
                    _eval_in_session(sess, _JS_DISARM_BEFOREUNLOAD, await_promise=False, timeout=1.2)
                except Exception:
                    try:
                        sess.send("Page.handleJavaScriptDialog", {"accept": True}, timeout=1.0)
                    except Exception:
                        pass
            nav = sess.send("Page.navigate", {"url": url}, timeout=timeout_s)
            if nav.get("errorText"):
                return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": nav["errorText"]}
            ready_state = None
            final_url = url
            final_title = ""
            if eff_wait != "none":
                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline:
                    try:
                        st = _eval_in_session(
                            sess,
                            "({ready: document.readyState, url: location.href, title: document.title, hidden: Boolean(document.hidden), text_len: ((document.body && (document.body.innerText || document.body.textContent)) || '').trim().length})",
                            await_promise=False,
                            timeout=min(3.0, max(0.5, deadline - time.monotonic())),
                        )
                        if isinstance(st, dict):
                            ready_state = st.get("ready")
                            final_url = st.get("url") or final_url
                            final_title = st.get("title") or ""
                            if isinstance(st.get("hidden"), bool):
                                tab_hidden = bool(st["hidden"])
                            if isinstance(st.get("text_len"), int):
                                text_len = int(st["text_len"])
                            url_ready = url == "about:blank" or final_url != "about:blank"
                            if eff_wait == "domcontentloaded":
                                if ready_state in ("interactive", "complete") and url_ready:
                                    break
                            elif ready_state == "complete" and url_ready:
                                break
                    except BrowserDialogBlockedError:
                        raise
                    except Exception:
                        pass
                    time.sleep(0.10 if eff_wait == "domcontentloaded" else 0.15)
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
        if tab_hidden and 0 <= text_len < 40:
            out["hint"] = "tab_occluded_throttled"
        return out
    except BrowserDialogBlockedError as exc:
        return _dialog_blocked_payload(exc, resolved_port, tab["id"], "navigate")
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}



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
    expr = f"""(() => {{
{_JS_QUERY_DEEP}
const els = __agyQueryAll({json.dumps(selector)});
const total = els.length;
const out = els.slice(0, {max(1, min(200, int(limit)))}).map((el, idx) => {{
  const r = el.getBoundingClientRect();
  const cs = window.getComputedStyle(el);
  const visible = r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && parseFloat(cs.opacity || '1') > 0;
  const tag = el.tagName.toLowerCase();
  const inputType = el.getAttribute('type') || null;
  const isPassword = tag === 'input' && String(el.type || inputType || '').toLowerCase() === 'password';
  const rawVal = ('value' in el && el.value !== undefined) ? String(el.value) : null;
  return {{
    index: idx,
    tag,
    id: el.id || null,
    name: el.getAttribute('name') || null,
    role: el.getAttribute('role') || null,
    aria_label: el.getAttribute('aria-label') || null,
    type: inputType,
    text: (el.innerText || el.textContent || '').trim().slice(0, 160),
    value: rawVal === null ? null : (isPassword ? (rawVal ? '***' : '') : rawVal.slice(0, 160)),
    href: el.getAttribute('href') || null,
    visible,
    rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
  }};
}});
return {{ total, elements: out }};
}})()"""
    res = eval_js(expr, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title, await_promise=False)
    if not res.get("ok"):
        return res
    val = res.pop("value") or {}
    elements = val.get("elements", []) or []
    for item in elements:
        if isinstance(item, dict):
            if str(item.get("tag") or "").strip().lower() == "input" and str(item.get("type") or "").strip().lower() == "password":
                if item.get("value"):
                    item["value"] = "***"
    res["selector"] = selector
    res["total"] = val.get("total", 0)
    res["elements"] = elements
    return res


def click_selector(
    selector: str,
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
    locate_js = f"""(() => {{
{_JS_QUERY_DEEP}
const els = __agyQueryAll({json.dumps(selector)});
if (!els.length) return {{ found: false, total: 0 }};
const idx = Math.max(0, Math.min({int(index)}, els.length - 1));
const el = els[idx];
el.scrollIntoView({{ block: 'center', inline: 'center', behavior: 'instant' }});
try {{ el.focus({{ preventScroll: true }}); }} catch (_) {{}}
const r = el.getBoundingClientRect();
const cx = r.left + r.width / 2;
const cy = r.top + r.height / 2;
const inViewport = r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight;
window.__wguiLastClickTarget = el;
return {{
  found: true,
  total: els.length,
  index: idx,
  tag: el.tagName.toLowerCase(),
  text: (el.innerText || el.textContent || '').trim().slice(0, 120),
  tab_hidden: Boolean(document.hidden),
  in_viewport: inViewport,
  cx: cx,
  cy: cy,
  w: r.width,
  h: r.height,
}};
}})()"""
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
            if not isinstance(info, dict) or not info.get("found"):
                return {
                    "ok": False,
                    "cdp_available": True,
                    "port": resolved_port,
                    "tab_id": tab["id"],
                    "selector": selector,
                    "error": f"No DOM element matched selector {selector!r}.",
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
            "method": method,
            "port": resolved_port,
            "tab_id": tab["id"],
            "selector": selector,
            "tab_hidden": tab_hidden,
            "element": info,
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
    t0 = time.perf_counter()
    resolved_port, tab, err = _pick_tab(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
    if err is not None:
        return err
    assert tab is not None
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "error": "Selected tab has no webSocketDebuggerUrl."}
    prep_js = f"""(() => {{
{_JS_QUERY_DEEP}
const els = __agyQueryAll({json.dumps(selector)});
if (!els.length) return {{ found: false, total: 0 }};
const idx = Math.max(0, Math.min({int(index)}, els.length - 1));
const el = els[idx];
el.scrollIntoView({{ block: 'center', inline: 'center', behavior: 'instant' }});
el.focus();
if ({'true' if clear else 'false'}) {{
  if (el.isContentEditable) {{
    const range = document.createRange();
    range.selectNodeContents(el);
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    document.execCommand('delete');
  }} else if ('value' in el) {{
    const prev = String(el.value ?? '');
    if ('select' in el && typeof el.select === 'function') el.select();
    const tag = (el.tagName || '').toUpperCase();
    const proto = tag === 'TEXTAREA' ? HTMLTextAreaElement.prototype : (tag === 'SELECT' ? HTMLSelectElement.prototype : HTMLInputElement.prototype);
    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
    if (setter) setter.call(el, ''); else el.value = '';
    try {{ if (el._valueTracker && typeof el._valueTracker.setValue === 'function') el._valueTracker.setValue(prev); }} catch (_) {{}}
    el.dispatchEvent(new Event('input', {{ bubbles: true, composed: true }}));
  }}
}}
return {{ found: true, index: idx, tag: el.tagName.toLowerCase(), is_content_editable: !!el.isContentEditable }};
}})()"""
    blur_js_arg = "null" if blur is None else ("true" if blur else "false")
    try:
        with CDPSession(ws_url, timeout=10.0) as sess:
            info = _eval_in_session(sess, prep_js, await_promise=False)
            if not isinstance(info, dict) or not info.get("found"):
                return {
                    "ok": False,
                    "cdp_available": True,
                    "port": resolved_port,
                    "tab_id": tab["id"],
                    "selector": selector,
                    "error": f"No DOM element matched selector {selector!r}.",
                }
            if text:
                sess.send("Input.insertText", {"text": text})
            if press_enter:
                sess.send("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
                sess.send("Input.dispatchKeyEvent", {"type": "char", "text": "\r"})
                sess.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13})
            after_val = _eval_in_session(
                sess,
                f"""(() => {{
{_JS_QUERY_DEEP}
const el = __agyQueryAll({json.dumps(selector)})[{info['index']}];
if (!el) return null;
try {{
  el.dispatchEvent(new Event('change', {{ bubbles: true, composed: true }}));
  const role = (el.getAttribute('role') || '').toLowerCase();
  const isCombo = role === 'combobox' || el.hasAttribute('aria-autocomplete') || (el.getAttribute('aria-haspopup') || '').toLowerCase() === 'listbox' || Boolean(el.closest('[role="combobox"], .ant-select, [class*="select-selector"]'));
  const bm = {blur_js_arg};
  const shouldBlur = bm === true || (bm === null && !isCombo && {'false' if press_enter else 'true'});
  if (shouldBlur) {{
    el.dispatchEvent(new FocusEvent('blur', {{ bubbles: false, composed: true }}));
    el.dispatchEvent(new FocusEvent('focusout', {{ bubbles: true, composed: true }}));
  }}
}} catch (_) {{}}
const v = el.isContentEditable ? el.innerText : el.value;
return (el.type === 'password' && v) ? '***' : v;
}})()""",
                await_promise=False,
            )
        return {
            "ok": True,
            "cdp_available": True,
            "method": "cdp_insert_text",
            "port": resolved_port,
            "tab_id": tab["id"],
            "selector": selector,
            "value_after": after_val,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    except BrowserDialogBlockedError as exc:
        return _dialog_blocked_payload(exc, resolved_port, tab["id"], "fill")
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}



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
    scope_js = json.dumps(selector) if selector else "null"
    locate_template = r"""(() => {
__QUERY_DEEP__
const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
const needle = norm(__TEXT__);
if (!needle) return { found: false, error: 'Empty text' };
const needleLow = needle.toLowerCase();
const exact = __EXACT__;
const scopeSel = __SCOPE__;
const root = scopeSel ? (__agyQueryAll(scopeSel)[0] || null) : document;
if (!root) return { found: false, error: 'Scope selector not found' };

const MODAL_SEL = [
  '[role="dialog"]',
  '[role="alertdialog"]',
  'dialog[open]',
  '.ant-modal-wrap',
  '.ant-modal',
  '.el-dialog__wrapper',
  '.el-dialog',
  '.el-message-box__wrapper',
  '.mtd-modal-wrap',
  '.ud__modal__wrap',
  '.ud__dialog__wrap',
  '[class*="modal-wrap"]',
  '[class*="dialog-wrap"]',
  '[class*="modal-dialog"]',
].join(', ');

const HIDDEN_MODAL_CLASS_RE = /\b(ant-modal-hidden|ant-modal-wrap-hidden|el-dialog--hidden|modal-hidden|dialog-hidden|is-hidden|v-leave|v-leave-active|v-leave-to)\b/i;

function parentAcrossShadow(node) {
  if (!node) return null;
  if (node.parentElement) return node.parentElement;
  const rn = node.getRootNode ? node.getRootNode() : null;
  if (rn && rn.host && rn.host !== node) return rn.host;
  return null;
}

function containsAcrossShadow(container, el) {
  let cur = el;
  while (cur) {
    if (cur === container) return true;
    cur = parentAcrossShadow(cur);
  }
  return false;
}

function isTrulyVisible(el, checkSelfPointerEvents = false) {
  if (!el || !el.isConnected) return false;
  const r = el.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return false;
  let cur = el;
  while (cur && cur.nodeType === 1) {
    if (cur.hidden === true || cur.hasAttribute('inert')) return false;
    if (cur.getAttribute('aria-hidden') === 'true') return false;
    if (cur.tagName === 'DIALOG' && !cur.open) return false;
    const clsStr = typeof cur.className === 'string' ? cur.className : '';
    if (clsStr && HIDDEN_MODAL_CLASS_RE.test(clsStr)) return false;
    const cs = window.getComputedStyle(cur);
    if (cs.display === 'none' || cs.visibility === 'hidden' || cs.visibility === 'collapse') return false;
    if (parseFloat(cs.opacity || '1') <= 0) return false;
    if (cur === el && checkSelfPointerEvents && cs.pointerEvents === 'none') return false;
    const isModalWrap =
      cur.matches &&
      (cur.matches('.ant-modal-wrap, .el-dialog__wrapper, .el-message-box__wrapper, [role="dialog"], [role="alertdialog"], dialog') ||
        /modal-wrap|dialog-wrap|modal-dialog/i.test(clsStr));
    if (isModalWrap) {
      if (cs.pointerEvents === 'none') return false;
      const mr = cur.getBoundingClientRect();
      if (mr.width <= 0 || mr.height <= 0) return false;
    }
    if (cur !== el && (cs.overflow === 'hidden' || cs.overflowX === 'hidden' || cs.overflowY === 'hidden')) {
      const cr = cur.getBoundingClientRect();
      if (cr.width <= 0 || cr.height <= 0) return false;
    }
    if (cur === document.documentElement || cur === document.body) break;
    cur = parentAcrossShadow(cur);
  }
  return true;
}

function effectiveZIndex(el) {
  let maxZ = 0;
  let cur = el;
  while (cur && cur.nodeType === 1 && cur !== document.documentElement) {
    const cs = window.getComputedStyle(cur);
    const z = parseInt(cs.zIndex, 10);
    if (Number.isFinite(z) && z > maxZ && (cs.position !== 'static' || z > 0)) {
      maxZ = z;
    }
    cur = parentAcrossShadow(cur);
  }
  return maxZ;
}

function isInteractive(el) {
  const tag = (el.tagName || '').toLowerCase();
  if (['button', 'a', 'label', 'option', 'summary'].includes(tag)) return true;
  if (tag === 'input' && ['button', 'submit', 'reset', 'checkbox', 'radio'].includes((el.type || '').toLowerCase())) return true;
  const role = (el.getAttribute('role') || '').toLowerCase();
  if (['button', 'link', 'option', 'menuitem', 'menuitemradio', 'menuitemcheckbox', 'tab', 'radio', 'checkbox', 'switch', 'treeitem'].includes(role)) return true;
  if (el.hasAttribute('onclick') || el.tabIndex >= 0) return true;
  try { if (window.getComputedStyle(el).cursor === 'pointer') return true; } catch (_) {}
  return false;
}
function getLabel(el) {
  const tag = (el.tagName || '').toLowerCase();
  if (tag === 'input' && ['button', 'submit', 'reset'].includes((el.type || '').toLowerCase())) return norm(el.value || el.getAttribute('aria-label') || '');
  const t = norm(el.innerText || el.textContent || '');
  return t || norm(el.getAttribute('aria-label') || el.getAttribute('title') || '');
}
const allEls = [];
function collect(node) {
  for (const el of (node.querySelectorAll ? node.querySelectorAll('*') : [])) {
    allEls.push(el);
    if (el.shadowRoot) collect(el.shadowRoot);
  }
}
collect(root);

const rawHits = [];
for (const el of allEls) {
  const tag = (el.tagName || '').toLowerCase();
  if (['html', 'body', 'script', 'style', 'noscript', 'head'].includes(tag)) continue;
  if (!isTrulyVisible(el, false)) continue;
  const lbl = getLabel(el);
  if (!lbl || lbl.length > 300) continue;
  const low = lbl.toLowerCase();
  const isExact = low === needleLow;
  if (exact && !isExact) continue;
  if (!exact && !low.includes(needleLow)) continue;
  const r = el.getBoundingClientRect();
  rawHits.push({ el, lbl, isExact, interactive: isInteractive(el), area: Math.max(1, r.width * r.height) });
}
const filtered = rawHits.filter(h => {
  for (const other of rawHits) {
    if (other.el !== h.el && h.el.contains(other.el)) {
      if (h.interactive && !other.interactive && h.isExact === other.isExact) continue;
      return false;
    }
  }
  return true;
});
const promoted = [];
const seen = new Set();
for (const h of filtered) {
  let target = h.el;
  if (!h.interactive) {
    const anc = target.closest('button, a, [role="button"], [role="option"], [role="menuitem"], [role="tab"], [role="radio"], [role="checkbox"], [role="switch"], label, li');
    if (anc && isTrulyVisible(anc, true)) {
      const ancLbl = getLabel(anc);
      if (ancLbl.length <= Math.max(h.lbl.length + 24, 60)) target = anc;
    }
  }
  if (!isTrulyVisible(target, true)) continue;
  if (seen.has(target)) continue;
  seen.add(target);
  const r = target.getBoundingClientRect();
  const lbl = getLabel(target);
  promoted.push({ el: target, lbl, isExact: lbl.toLowerCase() === needleLow, interactive: isInteractive(target), area: Math.max(1, r.width * r.height) });
}
promoted.sort((a, b) => {
  if (a.isExact !== b.isExact) return a.isExact ? -1 : 1;
  if (a.interactive !== b.interactive) return a.interactive ? -1 : 1;
  if (a.lbl.length !== b.lbl.length) return a.lbl.length - b.lbl.length;
  return a.area - b.area;
});
const idx = Math.max(0, __INDEX__);
let candidates = promoted;
let scopedToTopModal = false;
const totalVisibleMatches = promoted.length;

if (!scopeSel && idx === 0 && promoted.length > 0) {
  const rawModals = [];
  for (let di = 0; di < allEls.length; di++) {
    const m = allEls[di];
    try { if (!m.matches || !m.matches(MODAL_SEL)) continue; } catch (_) { continue; }
    if (!isTrulyVisible(m, true)) continue;
    const mr = m.getBoundingClientRect();
    if (mr.width < 80 || mr.height < 40) continue;
    rawModals.push({ el: m, domOrder: di, z: effectiveZIndex(m) });
  }
  if (rawModals.length > 0) {
    const groups = [];
    for (const m of rawModals) {
      let merged = false;
      for (const g of groups) {
        if (containsAcrossShadow(g.el, m.el)) {
          if (m.z > g.z) g.z = m.z;
          if (m.domOrder > g.domOrder) g.domOrder = m.domOrder;
          merged = true;
          break;
        }
        if (containsAcrossShadow(m.el, g.el)) {
          g.el = m.el;
          if (m.z > g.z) g.z = m.z;
          if (m.domOrder > g.domOrder) g.domOrder = m.domOrder;
          merged = true;
          break;
        }
      }
      if (!merged) groups.push({ ...m });
    }
    groups.sort((a, b) => {
      if (a.z !== b.z) return b.z - a.z;
      return b.domOrder - a.domOrder;
    });
    const topModal = groups[0];
    const modalHits = promoted.filter(h => containsAcrossShadow(topModal.el, h.el));
    if (modalHits.length > 0) {
      candidates = modalHits;
      scopedToTopModal = true;
    }
  }
}

if (idx >= candidates.length) return { found: false, matched_count: candidates.length };
const chosen = candidates[idx];
const el = chosen.el;
el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
try { el.focus({ preventScroll: true }); } catch (_) {}
const r = el.getBoundingClientRect();
const cx = r.left + r.width / 2;
const cy = r.top + r.height / 2;
const inViewport = r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight;
window.__wguiLastClickTarget = el;
const out = {
  found: true,
  matched_count: candidates.length,
  index: idx,
  exact_match: chosen.isExact,
  tag: el.tagName.toLowerCase(),
  role: el.getAttribute('role') || '',
  text: chosen.lbl.slice(0, 120),
  tab_hidden: Boolean(document.hidden),
  in_viewport: inViewport,
  cx: cx,
  cy: cy,
  w: r.width,
  h: r.height,
  bounds: { x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height) },
};
if (scopedToTopModal) {
  out.scoped_to_top_modal = true;
  if (totalVisibleMatches !== candidates.length) {
    out.total_visible_matches = totalVisibleMatches;
  }
}
return out;
})()"""
    locate_js = (
        locate_template
        .replace("__QUERY_DEEP__", _JS_QUERY_DEEP)
        .replace("__TEXT__", json.dumps(text))
        .replace("__EXACT__", "true" if exact else "false")
        .replace("__SCOPE__", scope_js)
        .replace("__INDEX__", str(int(index)))
    )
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
            if not isinstance(info, dict) or not info.get("found"):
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

    prep_js = f"""(() => {{
{_JS_QUERY_DEEP}
{_JS_IS_VISIBLE}
const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim();
const sel = {json.dumps(selector) if selector else 'null'};
const lblArg = {json.dumps(label) if label else 'null'};
const optList = {json.dumps(option_list)};
const isMulti = {'true' if is_multi else 'false'};
const exact = {'true' if exact else 'false'};
const idx = Math.max(0, {int(index)});
const TRIGGER_SEL = 'select, .ant-select-selector, .ant-select, .el-select, .mtd-select, .ud__select, [role="combobox"], [aria-haspopup="listbox"], [class*="select-selector"], [class*="select-trigger"], [class*="select"]';

let el = null, container = null;
if (sel) {{
  const found = __agyQueryAll(sel);
  if (idx < found.length) {{
    el = found[idx];
    container = el.closest('.ant-select, .el-select, .mtd-select, .ud__select, .ant-form-item, .el-form-item, [class*="select"], [class*="form-item"]') || el.parentElement;
  }}
}} else if (lblArg) {{
  const needle = norm(lblArg).toLowerCase();
  const containers = __agyQueryAll('.ant-form-item, .el-form-item, .mtd-form-item, .ud__form-item, .atsx-form-item, [class*="form-item"], [class*="formItem"], [class*="FormItem"], [class*="field-wrapper"], fieldset, .form-group');
  for (const cont of containers) {{
    const le = cont.querySelector('label, .ant-form-item-label, .el-form-item__label, [class*="form-item-label"], [class*="label"], legend');
    if (!le) continue;
    const t = norm(le.innerText || le.textContent).replace(/^\\*\\s*|\\s*\\*$/g, '').toLowerCase();
    if (t === needle || t.includes(needle)) {{
      const trig = cont.querySelector(TRIGGER_SEL);
      if (trig && __agyIsVisible(trig)) {{ el = trig; container = cont; break; }}
    }}
  }}
  if (!el) {{
    for (const le of __agyQueryAll('label')) {{
      const t = norm(le.innerText || le.textContent).replace(/^\\*\\s*|\\s*\\*$/g, '').toLowerCase();
      if (t === needle || t.includes(needle)) {{
        const f = le.getAttribute('for');
        if (f) {{ const tg = document.getElementById(f); if (tg) {{ el = tg; container = tg.closest('form, div'); break; }} }}
        const nested = le.querySelector(TRIGGER_SEL);
        if (nested) {{ el = nested; container = le; break; }}
      }}
    }}
  }}
}}
if (!el) return {{ ok: false, error: sel ? `No select trigger matched selector '${{sel}}' (index=${{idx}}).` : `No select trigger found for label '${{lblArg}}'.` }};

if ((el.tagName || '').toLowerCase() === 'select') {{
  const opts = Array.from(el.options || []);
  const multiEl = isMulti || !!el.multiple;
  if (multiEl) for (const o of opts) o.selected = false;
  const matched = [];
  for (const t of optList) {{
    const low = norm(t).toLowerCase();
    let pick = opts.find(o => norm(o.textContent).toLowerCase() === low || String(o.value || '').toLowerCase() === low);
    if (!pick && !exact) pick = opts.find(o => norm(o.textContent).toLowerCase().includes(low));
    if (!pick) return {{ ok: false, error: `Option '${{t}}' not found in native <select>. Available: ${{opts.slice(0,12).map(o => norm(o.textContent)).join(', ')}}` }};
    pick.selected = true;
    matched.push(norm(pick.textContent));
    if (!multiEl) {{
      const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set;
      if (setter) setter.call(el, pick.value); else el.value = pick.value;
    }}
  }}
  el.dispatchEvent(new Event('input', {{ bubbles: true, composed: true }}));
  el.dispatchEvent(new Event('change', {{ bubbles: true, composed: true }}));
  try {{ el.dispatchEvent(new FocusEvent('blur', {{ bubbles: false, composed: true }})); }} catch (_) {{}}
  const selNow = Array.from(el.selectedOptions || []).map(o => norm(o.textContent));
  return {{ ok: true, native_done: true, selected: matched, value_after: selNow.join(', '), tab_hidden: Boolean(document.hidden), tag: 'select' }};
}}

const clickTarget = el.querySelector('.ant-select-selector, [class*="select-selector"], [role="combobox"]') || el;
try {{ clickTarget.scrollIntoView({{ block: 'center', inline: 'center', behavior: 'instant' }}); }} catch (_) {{}}
try {{ clickTarget.focus({{ preventScroll: true }}); }} catch (_) {{}}
const r = clickTarget.getBoundingClientRect();
const cx = r.left + r.width / 2;
const cy = r.top + r.height / 2;
const inViewport = r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight;
window.__wguiLastSelectTrigger = clickTarget;
window.__wguiLastSelectContainer = clickTarget.closest('.ant-select, .el-select, .mtd-select, .ud__select, [class*="select"]') || container || clickTarget;
const searchInp = (clickTarget.tagName && clickTarget.tagName.toLowerCase() === 'input' ? clickTarget : null) || window.__wguiLastSelectContainer.querySelector('input:not([readonly]):not([type="hidden"])');
return {{
  ok: true,
  native_done: false,
  tab_hidden: Boolean(document.hidden),
  in_viewport: inViewport,
  cx: cx,
  cy: cy,
  w: r.width,
  h: r.height,
  has_search_input: !!(searchInp && !searchInp.disabled),
  tag: (clickTarget.tagName || '').toLowerCase(),
}};
}})()"""

    def _find_opt_js(opt_text: str) -> str:
        return f"""(() => {{
{_JS_IS_VISIBLE}
const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim();
const needle = norm({json.dumps(opt_text)});
const needleLow = needle.toLowerCase();
const exact = {'true' if exact else 'false'};
const OPT_SEL = '.ant-select-item-option, .ant-select-dropdown-menu-item, .ant-cascader-menu-item, .el-select-dropdown__item, .mtd-option, .ud__select__option, [role="option"], [role="menuitem"], [role="menuitemradio"], [role="menuitemcheckbox"], [class*="select-item"], [class*="select-option"], [class*="dropdown-item"], [class*="option-item"], li[class*="option"]';
const all = [];
function collect(root) {{
  try {{ for (const el of root.querySelectorAll(OPT_SEL)) all.push(el); }} catch (_) {{}}
  for (const el of root.querySelectorAll('*')) {{ if (el.shadowRoot) collect(el.shadowRoot); }}
}}
collect(document);
const samples = [], matches = [], seen = new Set();
for (const el of all) {{
  if (seen.has(el) || !__agyIsVisible(el)) continue;
  seen.add(el);
  if (el.getAttribute('aria-disabled') === 'true' || String(el.className || '').includes('disabled')) continue;
  const lbl = norm(el.innerText || el.textContent || el.getAttribute('title') || '');
  if (!lbl || lbl.length > 200) continue;
  if (samples.length < 12) samples.push(lbl);
  const low = lbl.toLowerCase();
  const isExact = low === needleLow;
  if (exact && !isExact) continue;
  if (!exact && !low.includes(needleLow)) continue;
  const r = el.getBoundingClientRect();
  matches.push({{ el, lbl, isExact, len: lbl.length, area: Math.max(1, r.width * r.height) }});
}}
if (!matches.length) return {{ found: false, tab_hidden: Boolean(document.hidden), visible_options: samples }};
matches.sort((a, b) => (a.isExact !== b.isExact ? (a.isExact ? -1 : 1) : (a.len !== b.len ? a.len - b.len : a.area - b.area)));
const ch = matches[0];
try {{ ch.el.scrollIntoView({{ block: 'nearest', inline: 'center', behavior: 'instant' }}); }} catch (_) {{}}
const r = ch.el.getBoundingClientRect();
const cx = r.left + r.width / 2;
const cy = r.top + r.height / 2;
const inViewport = r.width > 0 && r.height > 0 && cx >= 0 && cy >= 0 && cx <= window.innerWidth && cy <= window.innerHeight;
window.__wguiLastSelectOption = ch.el;
return {{ found: true, text: ch.lbl, exact_match: ch.isExact, tab_hidden: Boolean(document.hidden), in_viewport: inViewport, cx: cx, cy: cy, w: r.width, h: r.height }};
}})()"""

    read_back_js = r"""(() => {
const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
const cont = window.__wguiLastSelectContainer || window.__wguiLastSelectTrigger;
if (!cont || !cont.isConnected) return '';
const tags = Array.from(cont.querySelectorAll('.ant-select-selection-item, .el-select__tags-text, .mtd-select-tag, .ud__select__tag, [class*="selection-item"], [class*="select-value"], [class*="tag-content"]'))
  .map(el => norm(el.innerText || el.textContent || el.getAttribute('title') || '')).filter(Boolean);
if (tags.length) return Array.from(new Set(tags)).join(', ');
const inp = cont.querySelector('input');
if (inp && inp.value) return norm(inp.value);
return norm(cont.innerText || cont.textContent || '').slice(0, 120);
})()"""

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
                    "error": (prep.get("error") if isinstance(prep, dict) else "Failed to prepare select trigger."),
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
            if tab_hidden or (not trig_in_vp) or pw <= 0 or ph <= 0:
                _eval_in_session(sess, _js_click_stored_slot("select_trigger"), await_promise=False)
                debugger_fallback_reason = (
                    "skipped_while_occluded"
                    if tab_hidden
                    else ("out_of_viewport" if not trig_in_vp else "invalid_coords")
                )
            else:
                ok_open, open_err, _nav = _dispatch_cdp_mouse_with_probe(
                    sess, float(prep["cx"]), float(prep["cy"]), tab_hidden=tab_hidden, timeout_s=1.5
                )
                if ok_open:
                    open_method = "cdp_input_mouse"
                else:
                    debugger_fallback_reason = open_err or "dispatch_failed"
                    _eval_in_session(sess, _js_click_stored_slot("select_trigger"), await_promise=False)
                    open_method = "dom_trigger_fallback"

            picked: list[str] = []
            last_opt_method: str | None = None
            dom_open_retried = False
            for idx_opt, target_opt in enumerate(option_list):
                hit: dict[str, Any] | None = None
                filtered_tried = False
                poll_start = time.monotonic()
                deadline = poll_start + 2.2
                while time.monotonic() < deadline:
                    time.sleep(0.10)
                    probe = _eval_in_session(sess, _find_opt_js(target_opt), await_promise=False)
                    if isinstance(probe, dict) and probe.get("found"):
                        hit = probe
                        break
                    vis_opts = probe.get("visible_options") if isinstance(probe, dict) else []
                    if (
                        idx_opt == 0
                        and open_method == "cdp_input_mouse"
                        and not dom_open_retried
                        and (time.monotonic() - poll_start) >= 0.35
                        and not vis_opts
                    ):
                        dom_open_retried = True
                        try:
                            _eval_in_session(sess, _js_click_stored_slot("select_trigger"), await_promise=False)
                        except Exception:
                            pass
                        open_method = "dom_trigger_retry"
                        time.sleep(0.12)
                    if not filtered_tried and prep.get("has_search_input") and (deadline - time.monotonic()) < 1.7:
                        filtered_tried = True
                        filter_js = f"""(() => {{
const cont = window.__wguiLastSelectContainer || window.__wguiLastSelectTrigger;
if (!cont) return false;
const inp = (cont.tagName && cont.tagName.toLowerCase() === 'input' ? cont : null) || cont.querySelector('input:not([readonly]):not([type="hidden"])');
if (!inp || inp.disabled) return false;
inp.focus();
const prev = String(inp.value || '');
const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
if (setter) setter.call(inp, {json.dumps(target_opt)}); else inp.value = {json.dumps(target_opt)};
try {{ if (inp._valueTracker && typeof inp._valueTracker.setValue === 'function') inp._valueTracker.setValue(prev); }} catch (_) {{}}
inp.dispatchEvent(new Event('input', {{ bubbles: true, composed: true }}));
return true;
}})()"""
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
                    _eval_in_session(sess, _js_click_stored_slot("select_option"), await_promise=False)
                    last_opt_method = "dom_option_click"
                else:
                    ok_opt, opt_err, _nav = _dispatch_cdp_mouse_with_probe(
                        sess, float(hit["cx"]), float(hit["cy"]), tab_hidden=opt_hidden, timeout_s=1.5
                    )
                    if ok_opt:
                        last_opt_method = "cdp_input_mouse"
                    else:
                        if not debugger_fallback_reason and opt_err:
                            debugger_fallback_reason = opt_err
                        _eval_in_session(sess, _js_click_stored_slot("select_option"), await_promise=False)
                        last_opt_method = "dom_option_fallback"
                picked.append(str(hit.get("text") or target_opt))
                time.sleep(0.10)

            if is_multi:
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
                if isinstance(rb, str):
                    val_after = rb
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

    expr_template = r"""(async () => {
__QUERY_DEEP__
const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
const waitTick = () => new Promise((resolve) => {
  try {
    const mc = new MessageChannel();
    mc.port1.onmessage = () => resolve();
    mc.port2.postMessage(0);
  } catch (_) {
    setTimeout(resolve, 0);
  }
});
const waitRender = async (ms = 45) => {
  if (document.hidden) {
    await waitTick();
    await waitTick();
    return;
  }
  await new Promise((resolve) => { setTimeout(resolve, ms); });
};
function flushCalendarAnimations(rootEl) {
  if (!rootEl || !rootEl.isConnected) return;
  const targets = [rootEl];
  try {
    for (const child of rootEl.querySelectorAll('[class*="-enter"], [class*="-leave"], [class*="-appear"]')) targets.push(child);
  } catch (_) {}
  for (const el of targets) {
    for (const evName of ['animationend', 'webkitAnimationEnd', 'transitionend']) {
      try { el.dispatchEvent(new Event(evName, { bubbles: true })); } catch (_) {}
    }
  }
}
const sel = __SEL__;
const lblArg = __LBL__;
const values = __VALUES__;
const idx = Math.max(0, __INDEX__);
const pressEnter = __PRESS_ENTER__;

const ENTER_ANIM_CLASS_RE = /(?:^|\s)[\w-]+-(?:enter|appear)(?:-active)?(?:\s|$)/;
const LEAVE_ANIM_CLASS_RE = /(?:^|\s)[\w-]+-leave(?:-active|-to)?(?:\s|$)/;
const HIDDEN_CAL_CLASS_RE = /\b(ant-calendar-picker-container-hidden|ant-picker-dropdown-hidden)\b/;

function isVisible(el, allowEnterOpacityZero = false) {
  if (!el || !el.isConnected) return false;
  const r = el.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return false;
  let cur = el;
  while (cur && cur.nodeType === 1) {
    if (cur.hidden === true) return false;
    const clsStr = typeof cur.className === 'string' ? cur.className : '';
    if (HIDDEN_CAL_CLASS_RE.test(clsStr)) return false;
    const cs = window.getComputedStyle(cur);
    if (cs.display === 'none' || cs.visibility === 'hidden') return false;
    if (parseFloat(cs.opacity || '1') <= 0) {
      const isEntering = allowEnterOpacityZero || ENTER_ANIM_CLASS_RE.test(clsStr);
      if (!isEntering) return false;
    }
    if (cur === document.body || cur === document.documentElement) break;
    cur = cur.parentElement || (cur.getRootNode && cur.getRootNode().host) || null;
  }
  return true;
}

function parseDateParts(raw) {
  let s = norm(raw);
  if (!s) return { kind: 'empty', canonical: '' };
  s = s.replace(/年/g, '-').replace(/月/g, '-').replace(/日/g, '').replace(/[/.]/g, '-').replace(/-+$/g, '');
  const mFull = s.match(/^(\d{4})-(\d{1,2})-(\d{1,2})(?:\b|T|\s)/) || s.match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
  if (mFull) {
    const y = Number(mFull[1]), mo = Number(mFull[2]), d = Number(mFull[3]);
    const pad2 = (n) => (n < 10 ? '0' + n : String(n));
    return { kind: 'date', year: y, month: mo, day: d, canonical: `${y}-${pad2(mo)}-${pad2(d)}` };
  }
  const mYm = s.match(/^(\d{4})-(\d{1,2})$/);
  if (mYm) {
    const y = Number(mYm[1]), mo = Number(mYm[2]);
    const pad2 = (n) => (n < 10 ? '0' + n : String(n));
    return { kind: 'month', year: y, month: mo, canonical: `${y}-${pad2(mo)}` };
  }
  const mY = s.match(/^(\d{4})$/);
  if (mY) return { kind: 'year', year: Number(mY[1]), canonical: mY[1] };
  return { kind: 'raw', canonical: s.toLowerCase() };
}

function datesMatch(actual, expected) {
  const a = parseDateParts(actual);
  const e = parseDateParts(expected);
  if (!a.canonical || !e.canonical) return false;
  return a.canonical === e.canonical;
}

function readInputValues(inpList, expectedCount) {
  const count = Math.max(1, Math.min(expectedCount, inpList.length));
  const vals = [];
  for (let i = 0; i < count; i++) vals.push(String(inpList[i].value || '').trim());
  return vals;
}

function allValuesMatch(actualVals, expectedVals) {
  if (!actualVals.length || !expectedVals.length) return false;
  if (expectedVals.length > 1 && actualVals.length === 1) {
    const parts = actualVals[0].split(/\s*(?:~|至|\bto\b)\s*/i).map(p => p.trim()).filter(Boolean);
    if (parts.length >= expectedVals.length) return expectedVals.every((ev, i) => datesMatch(parts[i], ev));
    return false;
  }
  if (actualVals.length < expectedVals.length) return false;
  return expectedVals.every((ev, i) => datesMatch(actualVals[i], ev));
}

function getVisibleCalendarContainers(includeLeaving = false) {
  return __agyQueryAll('.ant-calendar-picker-container, .ant-picker-dropdown, .el-picker-panel').filter((c) => {
    const clsStr = typeof c.className === 'string' ? c.className : '';
    if (!includeLeaving && LEAVE_ANIM_CLASS_RE.test(clsStr)) return false;
    return isVisible(c, true);
  });
}

function dispatchClick(el) {
  if (!el) return;
  try { el.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' }); } catch (_) {}
  const r = el.getBoundingClientRect();
  const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
  const common = { bubbles: true, cancelable: true, composed: true, clientX: cx, clientY: cy, button: 0, buttons: 1 };
  try { el.dispatchEvent(new PointerEvent('pointerdown', common)); } catch (_) {}
  try { el.dispatchEvent(new MouseEvent('mousedown', common)); } catch (_) {}
  try { el.dispatchEvent(new PointerEvent('pointerup', { ...common, buttons: 0 })); } catch (_) {}
  try { el.dispatchEvent(new MouseEvent('mouseup', { ...common, buttons: 0 })); } catch (_) {}
  try { el.click(); } catch (_) {}
}

const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;

function setReactInputValue(inp, valStr, withEnter = false) {
  const prev = String(inp.value || '');
  try { inp.focus({ preventScroll: true }); } catch (_) { try { inp.focus(); } catch (_) {} }
  if (setter) setter.call(inp, valStr); else inp.value = valStr;
  try { if (inp._valueTracker && typeof inp._valueTracker.setValue === 'function') inp._valueTracker.setValue(prev); } catch (_) {}
  try { inp.dispatchEvent(new InputEvent('input', { bubbles: true, composed: true, data: valStr, inputType: 'insertText' })); } catch (_) { inp.dispatchEvent(new Event('input', { bubbles: true, composed: true })); }
  inp.dispatchEvent(new Event('change', { bubbles: true, composed: true }));
  if (withEnter) {
    inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, composed: true }));
    inp.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, composed: true }));
  }
}

function invokeReactOnChangeFallback(inp) {
  try {
    for (const k of Object.keys(inp)) {
      if (k.startsWith('__reactEventHandlers') || k.startsWith('__reactProps')) {
        const handlers = inp[k];
        if (handlers && typeof handlers.onChange === 'function') {
          handlers.onChange({
            target: inp, currentTarget: inp, type: 'change',
            persist: () => {}, preventDefault: () => {}, stopPropagation: () => {},
          });
          return true;
        }
      }
    }
  } catch (_) {}
  return false;
}

function parseMonthNumber(str) {
  const s = norm(str).toLowerCase();
  const numM = s.match(/(\d{1,2})/);
  if (numM) {
    const n = Number(numM[1]);
    if (n >= 1 && n <= 12) return n;
  }
  const cnMap = { '十二': 12, '十一': 11, '十': 10, '九': 9, '八': 8, '七': 7, '六': 6, '五': 5, '四': 4, '三': 3, '二': 2, '一': 1 };
  for (const [k, v] of Object.entries(cnMap)) if (s.includes(k)) return v;
  const enMap = { jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6, jul: 7, aug: 8, sep: 9, oct: 10, nov: 11, dec: 12 };
  for (const [k, v] of Object.entries(enMap)) if (s.includes(k)) return v;
  return null;
}

function parseYearNumber(str) {
  const m = norm(str).match(/(\d{4})/);
  return m ? Number(m[1]) : null;
}

let inputs = [];
if (sel) {
  const found = __agyQueryAll(sel);
  if (idx < found.length) {
    const target = found[idx];
    if ((target.tagName || '').toLowerCase() === 'input') {
      inputs = [target];
      if (values.length > 1) {
        const wrap = target.closest('.ant-picker-range, .ant-calendar-picker, .el-date-editor--daterange, .el-date-editor--monthrange, [class*="range"]');
        if (wrap) {
          const multi = Array.from(wrap.querySelectorAll('input:not([type="hidden"])'));
          if (multi.length >= 2) inputs = multi;
        }
      }
    } else {
      inputs = Array.from(target.querySelectorAll('input:not([type="hidden"])'));
    }
  }
} else if (lblArg) {
  const needle = norm(lblArg).toLowerCase();
  const containers = __agyQueryAll('.ant-form-item, .el-form-item, .mtd-form-item, .ud__form-item, [class*="form-item"], [class*="formItem"], fieldset, .form-group');
  for (const cont of containers) {
    const le = cont.querySelector('label, .ant-form-item-label, .el-form-item__label, [class*="label"], legend');
    if (!le) continue;
    const t = norm(le.innerText || le.textContent).replace(/^\*\s*|\s*\*$/g, '').toLowerCase();
    if (t === needle || t.includes(needle)) {
      const fi = Array.from(cont.querySelectorAll('input:not([type="hidden"])')).filter(isVisible);
      if (fi.length) { inputs = fi; break; }
    }
  }
}
if (!inputs.length) {
  return {
    ok: false,
    set_date: false,
    error: sel ? `No date input matched selector '${sel}' (index=${idx}).` : `No date input found for label '${lblArg}'.`,
  };
}

const preExistingContainers = new Set(getVisibleCalendarContainers(false));
const findNewlyOpenedContainer = () => {
  const fresh = getVisibleCalendarContainers(false).filter(c => !preExistingContainers.has(c));
  return fresh.length ? fresh[fresh.length - 1] : null;
};

async function closeOpenedPopups() {
  const getAnyNew = () => getVisibleCalendarContainers(true).filter(c => !preExistingContainers.has(c));
  let opened = getAnyNew();
  if (!opened.length) return;
  for (const c of opened) {
    const clsStr = typeof c.className === 'string' ? c.className : '';
    if (LEAVE_ANIM_CLASS_RE.test(clsStr)) flushCalendarAnimations(c);
  }
  await waitTick();
  opened = getAnyNew();
  if (!opened.length) return;

  const blankEv = { bubbles: true, cancelable: true, composed: true, clientX: 1, clientY: 1, button: 0, buttons: 1 };
  const outsideTargets = [];
  if (document.body) outsideTargets.push(document.body);
  try {
    const topEl = document.elementFromPoint(1, 1);
    if (topEl && topEl !== document.body && !opened.some(c => c.contains(topEl)) && !topEl.closest('button, a, input, select, textarea')) {
      outsideTargets.push(topEl);
    }
  } catch (_) {}
  for (const target of outsideTargets) {
    try { target.dispatchEvent(new PointerEvent('pointerdown', blankEv)); } catch (_) {}
    try { target.dispatchEvent(new MouseEvent('mousedown', blankEv)); } catch (_) {}
    try { target.dispatchEvent(new PointerEvent('pointerup', { ...blankEv, buttons: 0 })); } catch (_) {}
    try { target.dispatchEvent(new MouseEvent('mouseup', { ...blankEv, buttons: 0 })); } catch (_) {}
    try { target.dispatchEvent(new MouseEvent('click', { ...blankEv, buttons: 0 })); } catch (_) {}
  }

  const escInit = { key: 'Escape', code: 'Escape', keyCode: 27, which: 27, bubbles: true, composed: true };
  const escTargets = [document.activeElement, inputs[0], document, document.body];
  for (const c of opened) {
    const ci = c.querySelector('.ant-calendar-input, input');
    if (ci) escTargets.unshift(ci);
  }
  for (const t of escTargets) {
    if (!t) continue;
    try { t.dispatchEvent(new KeyboardEvent('keydown', escInit)); } catch (_) {}
    try { t.dispatchEvent(new KeyboardEvent('keyup', escInit)); } catch (_) {}
  }
  try { if (document.activeElement && typeof document.activeElement.blur === 'function') document.activeElement.blur(); } catch (_) {}
  await waitTick();
  for (const c of getAnyNew()) flushCalendarAnimations(c);
  await waitRender(45);
  for (const c of getAnyNew()) flushCalendarAnimations(c);
  await waitTick();
}

async function navigateAntdV3MonthPanel(getPanelRoot, targetYear, targetMonth) {
  const getMonthPanel = () => {
    const panelRoot = getPanelRoot();
    if (!panelRoot) return null;
    return panelRoot.querySelector('.ant-calendar-month-panel') || panelRoot;
  };
  const getCurYear = () => {
    const mp = getMonthPanel();
    if (!mp) return null;
    const yEl =
      mp.querySelector('.ant-calendar-month-panel-year-select-content') ||
      mp.querySelector('.ant-calendar-month-panel-year-select') ||
      mp.querySelector('.ant-calendar-year-select');
    return yEl ? parseYearNumber(yEl.innerText || yEl.textContent) : null;
  };
  let curYear = getCurYear();
  const tryYearPanelJump = async () => {
    const mp0 = getMonthPanel();
    if (!mp0) return false;
    const yearSelectBtn =
      mp0.querySelector('.ant-calendar-month-panel-year-select') ||
      mp0.querySelector('.ant-calendar-year-select');
    if (!yearSelectBtn || !isVisible(yearSelectBtn)) return false;
    dispatchClick(yearSelectBtn);
    await waitRender(45);
    for (let hop = 0; hop < 12; hop++) {
      const panelRoot = getPanelRoot();
      if (!panelRoot) return false;
      const yp = panelRoot.querySelector('.ant-calendar-year-panel') || panelRoot;
      let yearCells = Array.from(
        yp.querySelectorAll('.ant-calendar-year-panel-cell:not(.ant-calendar-year-panel-last-decade-cell):not(.ant-calendar-year-panel-next-decade-cell) .ant-calendar-year-panel-year')
      );
      if (!yearCells.length) yearCells = Array.from(yp.querySelectorAll('.ant-calendar-year-panel-year'));
      const hit = yearCells.find(el => parseYearNumber(el.innerText || el.textContent) === targetYear);
      if (hit && isVisible(hit)) {
        dispatchClick(hit);
        await waitRender(55);
        return true;
      }
      const decEl =
        yp.querySelector('.ant-calendar-year-panel-decade-select-content') ||
        yp.querySelector('.ant-calendar-year-panel-decade-select');
      const decText = decEl ? norm(decEl.innerText || decEl.textContent) : '';
      const decNums = decText.match(/\d{4}/g);
      const startDec = decNums && decNums.length ? Number(decNums[0]) : curYear;
      const btn = targetYear < startDec
        ? yp.querySelector('.ant-calendar-year-panel-prev-decade-btn')
        : yp.querySelector('.ant-calendar-year-panel-next-decade-btn');
      if (!btn || !isVisible(btn)) break;
      dispatchClick(btn);
      await waitRender(35);
    }
    return false;
  };
  if (curYear !== null && curYear !== targetYear) {
    if (Math.abs(targetYear - curYear) > 3) await tryYearPanelJump();
    curYear = getCurYear();
    for (let hop = 0; hop < 30 && curYear !== null && curYear !== targetYear; hop++) {
      const mp = getMonthPanel();
      if (!mp) break;
      const btn = targetYear < curYear
        ? (mp.querySelector('.ant-calendar-month-panel-prev-year-btn') || mp.querySelector('.ant-calendar-prev-year-btn'))
        : (mp.querySelector('.ant-calendar-month-panel-next-year-btn') || mp.querySelector('.ant-calendar-next-year-btn'));
      if (!btn || !isVisible(btn)) break;
      dispatchClick(btn);
      await waitRender(30);
      const nextY = getCurYear();
      if (nextY === curYear) break;
      curYear = nextY;
    }
    curYear = getCurYear();
    if (curYear !== null && curYear !== targetYear) await tryYearPanelJump();
  }
  const finalMp = getMonthPanel();
  if (!finalMp) return false;
  const monthCells = Array.from(finalMp.querySelectorAll('.ant-calendar-month-panel-month')).filter(isVisible);
  let targetCell = null;
  for (const c of monthCells) {
    if (parseMonthNumber(c.innerText || c.textContent || c.getAttribute('title') || '') === targetMonth) {
      targetCell = c;
      break;
    }
  }
  if (!targetCell && monthCells.length === 12 && targetMonth >= 1 && targetMonth <= 12) {
    targetCell = monthCells[targetMonth - 1];
  }
  if (targetCell) {
    const td = targetCell.closest('.ant-calendar-month-panel-cell');
    if (td && td.classList.contains('ant-calendar-month-panel-cell-disabled')) return false;
    dispatchClick(targetCell);
    await waitRender(65);
    return true;
  }
  return false;
}

async function navigateAntdV3DatePanelAndClickDay(getPanelRoot, targetYear, targetMonth, targetDay) {
  const readYM = () => {
    const panelRoot = getPanelRoot();
    if (!panelRoot) return { year: null, month: null };
    const yEl = panelRoot.querySelector('.ant-calendar-year-select');
    const mEl = panelRoot.querySelector('.ant-calendar-month-select');
    return {
      year: yEl ? parseYearNumber(yEl.innerText || yEl.textContent) : null,
      month: mEl ? parseMonthNumber(mEl.innerText || mEl.textContent) : null,
    };
  };
  let ym = readYM();
  for (let hop = 0; hop < 30 && ym.year !== null && ym.year !== targetYear; hop++) {
    const panelRoot = getPanelRoot();
    if (!panelRoot) break;
    const btn = targetYear < ym.year
      ? panelRoot.querySelector('.ant-calendar-prev-year-btn')
      : panelRoot.querySelector('.ant-calendar-next-year-btn');
    if (!btn || !isVisible(btn)) break;
    dispatchClick(btn);
    await waitRender(28);
    const nextYm = readYM();
    if (nextYm.year === ym.year) break;
    ym = nextYm;
  }
  ym = readYM();
  for (let hop = 0; hop < 14 && ym.month !== null && ym.month !== targetMonth; hop++) {
    const panelRoot = getPanelRoot();
    if (!panelRoot) break;
    const btn = targetMonth < ym.month
      ? panelRoot.querySelector('.ant-calendar-prev-month-btn')
      : panelRoot.querySelector('.ant-calendar-next-month-btn');
    if (!btn || !isVisible(btn)) break;
    dispatchClick(btn);
    await waitRender(28);
    const nextYm = readYM();
    if (nextYm.month === ym.month && nextYm.year === ym.year) break;
    ym = nextYm;
  }
  const finalRoot = getPanelRoot();
  if (!finalRoot) return false;
  const cells = Array.from(
    finalRoot.querySelectorAll('.ant-calendar-cell:not(.ant-calendar-last-month-cell):not(.ant-calendar-next-month-cell):not(.ant-calendar-disabled-cell) .ant-calendar-date')
  ).filter(isVisible);
  const dayStr = String(targetDay);
  const hit = cells.find(el => norm(el.innerText || el.textContent) === dayStr);
  if (hit) {
    dispatchClick(hit);
    await waitRender(65);
    return true;
  }
  return false;
}

async function driveAntdV3Popup(popup, targetValues, targetInputs) {
  const getLivePopup = () => findNewlyOpenedContainer() || (popup.isConnected ? popup : null);
  const getLeftPanel = () => {
    const p = getLivePopup();
    return p ? (p.querySelector('.ant-calendar-range-left') || p) : null;
  };
  const getRightPanel = () => {
    const p = getLivePopup();
    return p ? (p.querySelector('.ant-calendar-range-right') || p) : null;
  };

  const isRange = Boolean(popup.querySelector('.ant-calendar-range, .ant-calendar-range-left')) || popup.classList.contains('ant-calendar-range');
  if (isRange && targetValues.length >= 2) {
    const pStart = parseDateParts(targetValues[0]);
    const pEnd = parseDateParts(targetValues[1]);
    if (pStart.kind === 'date' && pEnd.kind === 'date') {
      await navigateAntdV3DatePanelAndClickDay(getLeftPanel, pStart.year, pStart.month, pStart.day);
      await waitRender(90);
      const leftPanel2 = getLeftPanel();
      const lyEl = leftPanel2 && leftPanel2.querySelector('.ant-calendar-year-select');
      const lmEl = leftPanel2 && leftPanel2.querySelector('.ant-calendar-month-select');
      const lYear = lyEl ? parseYearNumber(lyEl.innerText || lyEl.textContent) : null;
      const lMonth = lmEl ? parseMonthNumber(lmEl.innerText || lmEl.textContent) : null;
      if (lYear === pEnd.year && lMonth === pEnd.month) {
        await navigateAntdV3DatePanelAndClickDay(getLeftPanel, pEnd.year, pEnd.month, pEnd.day);
      } else {
        await navigateAntdV3DatePanelAndClickDay(getRightPanel, pEnd.year, pEnd.month, pEnd.day);
      }
      await waitRender(75);
      const lpAfter = getLivePopup();
      const okBtn = lpAfter && lpAfter.querySelector('.ant-calendar-ok-btn:not(.ant-calendar-ok-btn-disabled)');
      if (okBtn && isVisible(okBtn)) { dispatchClick(okBtn); await waitRender(60); }
      return 'antd_v3_range_picker';
    }
    if (pStart.kind === 'month' && pEnd.kind === 'month') {
      const leftPanel = getLeftPanel();
      if (leftPanel && leftPanel.querySelector('.ant-calendar-month-panel')) {
        await navigateAntdV3MonthPanel(getLeftPanel, pStart.year, pStart.month);
        await waitRender(90);
        await navigateAntdV3MonthPanel(getRightPanel, pEnd.year, pEnd.month);
        await waitRender(75);
        return 'antd_v3_month_range_picker';
      }
    }
  }

  const firstParts = parseDateParts(targetValues[0]);
  const isMonthPanel = Boolean(popup.querySelector('.ant-calendar-month, .ant-calendar-month-calendar, .ant-calendar-month-panel')) || popup.classList.contains('ant-calendar-month') || popup.classList.contains('ant-calendar-month-calendar');
  if (isMonthPanel && (firstParts.kind === 'month' || firstParts.kind === 'date')) {
    await navigateAntdV3MonthPanel(getLivePopup, firstParts.year, firstParts.month);
    return 'antd_v3_month_picker';
  }

  if (firstParts.kind === 'date') {
    const calInput = popup.querySelector('.ant-calendar-input');
    if (calInput && isVisible(calInput)) {
      const sample = String(targetInputs[0].value || targetInputs[0].getAttribute('placeholder') || calInput.getAttribute('placeholder') || '');
      const sep = sample.includes('/') ? '/' : sample.includes('.') ? '.' : '-';
      const formatted = firstParts.canonical.replace(/-/g, sep);
      setReactInputValue(calInput, formatted, false);
      await waitRender(45);
      const getMatchingSelectedDay = () => {
        const lp = getLivePopup();
        if (!lp) return null;
        const sd = lp.querySelector('.ant-calendar-selected-day .ant-calendar-date');
        if (!sd || !isVisible(sd) || norm(sd.innerText || sd.textContent) !== String(firstParts.day)) return null;
        const yEl = lp.querySelector('.ant-calendar-year-select');
        const mEl = lp.querySelector('.ant-calendar-month-select');
        const curY = yEl ? parseYearNumber(yEl.innerText || yEl.textContent) : null;
        const curM = mEl ? parseMonthNumber(mEl.innerText || mEl.textContent) : null;
        if (curY !== null && curY !== firstParts.year) return null;
        if (curM !== null && curM !== firstParts.month) return null;
        return sd;
      };
      let selDayEl = getMatchingSelectedDay();
      if (!allValuesMatch(readInputValues(targetInputs, targetValues.length), targetValues) && !selDayEl) {
        invokeReactOnChangeFallback(calInput);
        await waitRender(45);
        selDayEl = getMatchingSelectedDay();
      }
      if (!allValuesMatch(readInputValues(targetInputs, targetValues.length), targetValues)) {
        if (selDayEl) {
          dispatchClick(selDayEl);
          await waitRender(60);
        } else {
          calInput.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, composed: true }));
          calInput.dispatchEvent(new KeyboardEvent('keyup', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, composed: true }));
          await waitRender(60);
        }
      }
      const lpOk = getLivePopup();
      const okBtn = lpOk && lpOk.querySelector('.ant-calendar-ok-btn:not(.ant-calendar-ok-btn-disabled)');
      if (okBtn && isVisible(okBtn)) { dispatchClick(okBtn); await waitRender(55); }
      if (allValuesMatch(readInputValues(targetInputs, targetValues.length), targetValues)) {
        return 'antd_v3_date_input';
      }
    }
    const livePopup = getLivePopup();
    if (livePopup && isVisible(livePopup)) {
      await navigateAntdV3DatePanelAndClickDay(getLivePopup, firstParts.year, firstParts.month, firstParts.day);
      const lpOk2 = getLivePopup();
      const okBtn = lpOk2 && lpOk2.querySelector('.ant-calendar-ok-btn:not(.ant-calendar-ok-btn-disabled)');
      if (okBtn && isVisible(okBtn)) { dispatchClick(okBtn); await waitRender(55); }
      return 'antd_v3_date_grid';
    }
  }
  return 'antd_v3_unmatched';
}

const initialValues = readInputValues(inputs, values.length);
if (allValuesMatch(initialValues, values)) {
  return {
    ok: true,
    set_date: true,
    method: 'already_matched',
    values_after: initialValues,
    value_after: initialValues.join(' ~ '),
    tab_hidden: Boolean(document.hidden),
  };
}

let methodUsed = 'direct_input';
try {
  const isAntdV3 = inputs.some(
    el => el.classList.contains('ant-calendar-picker-input') || el.classList.contains('ant-calendar-range-picker-input') || Boolean(el.closest('.ant-calendar-picker'))
  );
  let directMatched = false;
  if (!isAntdV3) {
    for (let i = 0; i < Math.min(values.length, inputs.length); i++) {
      const inp = inputs[i];
      const v = String(values[i] ?? '').trim();
      const wasRO = Boolean(inp.readOnly);
      try { inp.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' }); } catch (_) {}
      if (wasRO) inp.readOnly = false;
      try { inp.focus({ preventScroll: true }); } catch (_) { try { inp.focus(); } catch (_) {} }
      try { inp.click(); } catch (_) {}
      setReactInputValue(inp, v, pressEnter);
      try { inp.dispatchEvent(new FocusEvent('blur', { bubbles: false, composed: true })); } catch (_) {}
      try { inp.dispatchEvent(new FocusEvent('focusout', { bubbles: true, composed: true })); } catch (_) {}
      if (wasRO) inp.readOnly = true;
    }
    await waitRender(55);
    directMatched = allValuesMatch(readInputValues(inputs, values.length), values);
  }

  if (!directMatched) {
    const waitForPopup = async () => {
      for (let t = 0; t < 4; t++) {
        let p = findNewlyOpenedContainer();
        if (p) {
          flushCalendarAnimations(p);
          await waitTick();
          return findNewlyOpenedContainer() || p;
        }
        await waitTick();
      }
      const deadline = Date.now() + 450;
      const maxPolls = document.hidden ? 2 : 10;
      for (let i = 0; i < maxPolls && Date.now() < deadline; i++) {
        await new Promise((resolve) => setTimeout(resolve, 50));
        let p = findNewlyOpenedContainer();
        if (p) {
          flushCalendarAnimations(p);
          await waitTick();
          return findNewlyOpenedContainer() || p;
        }
      }
      return null;
    };

    let popup = findNewlyOpenedContainer();
    if (popup) {
      flushCalendarAnimations(popup);
      await waitTick();
      popup = findNewlyOpenedContainer() || popup;
    }
    if (!popup) {
      const trigger = inputs[0].closest('.ant-calendar-picker-input') || inputs[0].closest('.ant-calendar-picker') || inputs[0];
      try { trigger.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' }); } catch (_) {}
      dispatchClick(trigger);
      popup = await waitForPopup();
      if (!popup && trigger !== inputs[0]) {
        dispatchClick(inputs[0]);
        popup = await waitForPopup();
      }
    }
    if (popup) {
      methodUsed = await driveAntdV3Popup(popup, values, inputs);
    } else if (isAntdV3) {
      for (let i = 0; i < Math.min(values.length, inputs.length); i++) {
        const inp = inputs[i];
        const wasRO = Boolean(inp.readOnly);
        if (wasRO) inp.readOnly = false;
        setReactInputValue(inp, String(values[i] ?? '').trim(), pressEnter);
        if (wasRO) inp.readOnly = true;
      }
      await waitRender(55);
    }
  }
} finally {
  await closeOpenedPopups();
}

await waitRender(45);
const finalValues = readInputValues(inputs, values.length);
const matched = allValuesMatch(finalValues, values);
const expectedStr = values.length === 1 ? values[0] : values.join(' ~ ');
const valueAfterStr = finalValues.join(' ~ ');

if (!matched) {
  return {
    ok: false,
    set_date: false,
    error: 'value_unchanged',
    expected: expectedStr,
    expected_values: values,
    value_after: valueAfterStr,
    values_after: finalValues,
    method: methodUsed,
    tab_hidden: Boolean(document.hidden),
  };
}
return {
  ok: true,
  set_date: true,
  method: methodUsed,
  values_after: finalValues,
  value_after: valueAfterStr,
  tab_hidden: Boolean(document.hidden),
};
})()"""
    expr = (
        expr_template
        .replace("__QUERY_DEEP__", _JS_QUERY_DEEP)
        .replace("__SEL__", json.dumps(selector) if selector else "null")
        .replace("__LBL__", json.dumps(label) if label else "null")
        .replace("__VALUES__", json.dumps(values))
        .replace("__INDEX__", str(int(index)))
        .replace("__PRESS_ENTER__", "true" if press_enter else "false")
    )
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


def snapshot_form(
    selector: str | None = None,
    limit: int = 80,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    scope_js = json.dumps(selector) if selector else "null"
    cap = max(1, min(150, int(limit or 80)))
    expr = f"""(() => {{
{_JS_QUERY_DEEP}
{_JS_IS_VISIBLE}
const norm = (s) => String(s || '').replace(/\\s+/g, ' ').trim();
const cssEsc = (s) => (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(s) : String(s).replace(/([^\\w-])/g, '\\\\$1');
function buildSel(el) {{
  if (el.id) {{
    const s = '#' + cssEsc(el.id);
    try {{ if (document.querySelectorAll(s).length === 1) return s; }} catch (_) {{}}
  }}
  const tag = (el.tagName || '').toLowerCase();
  const nm = el.getAttribute('name');
  if (nm) {{
    const s = `${{tag}}[name="${{nm.replace(/"/g, '\\\\"')}}"]`;
    try {{ if (document.querySelectorAll(s).length === 1) return s; }} catch (_) {{}}
  }}
  const parts = [];
  let cur = el, depth = 0;
  while (cur && cur.nodeType === 1 && cur !== document.body && depth < 4) {{
    if (cur.id) {{ parts.unshift('#' + cssEsc(cur.id)); break; }}
    const t = cur.tagName.toLowerCase();
    let nth = 1, sib = cur.previousElementSibling;
    while (sib) {{ if (sib.tagName === cur.tagName) nth++; sib = sib.previousElementSibling; }}
    parts.unshift(`${{t}}:nth-of-type(${{nth}})`);
    cur = cur.parentElement; depth++;
  }}
  return parts.join(' > ') || tag;
}}
function findContainer(el) {{
  return el.closest('.ant-form-item, .ud__form-item, .atsx-form-item, [class*="form-item"], [class*="formItem"], [class*="field-wrapper"], [class*="FormItem"], fieldset, .form-group');
}}
function extractLabel(el, container) {{
  if (el.id) {{
    try {{ const l = document.querySelector(`label[for="${{cssEsc(el.id)}}"]`); if (l) {{ const t = norm(l.innerText || l.textContent); if (t) return t.slice(0, 80); }} }} catch (_) {{}}
  }}
  const wl = el.closest('label');
  if (wl) {{ const c = wl.cloneNode(true); c.querySelectorAll('input,textarea,select').forEach(n => n.remove()); const t = norm(c.textContent); if (t) return t.slice(0, 80); }}
  const al = norm(el.getAttribute('aria-label') || '');
  if (al) return al.slice(0, 80);
  if (container) {{
    const ln = container.querySelector('label, .ant-form-item-label, [class*="form-item-label"], [class*="label"], [class*="title"], legend');
    if (ln && !ln.contains(el)) {{ const t = norm(ln.innerText || ln.textContent); if (t && t.length <= 80) return t; }}
  }}
  return norm(el.getAttribute('placeholder') || el.getAttribute('name') || el.id || '').slice(0, 80);
}}
function extractRequired(el, container, lbl) {{
  if (el.required || el.getAttribute('aria-required') === 'true') return true;
  if (lbl && (lbl.startsWith('*') || lbl.endsWith('*'))) return true;
  if (container && container.querySelector('.ant-form-item-required, [class*="required"]')) return true;
  return false;
}}
function extractError(el, container) {{
  const eid = el.getAttribute('aria-errormessage');
  if (eid) {{ const n = document.getElementById(eid); if (n && __agyIsVisible(n)) {{ const t = norm(n.innerText || n.textContent); if (t) return t.slice(0, 120); }} }}
  if (container) {{
    const en = container.querySelector('.ant-form-item-explain-error, [role="alert"], [class*="error-msg"], [class*="error-tip"], [class*="errorMessage"], [class*="invalid-feedback"], [class*="field-error"]');
    if (en && __agyIsVisible(en)) {{ const t = norm(en.innerText || en.textContent); if (t) return t.slice(0, 120); }}
  }}
  return el.getAttribute('aria-invalid') === 'true' ? 'invalid' : '';
}}
const scopeSel = {scope_js};
const root = scopeSel ? (__agyQueryAll(scopeSel)[0] || null) : document;
if (!root) return {{ found: false }};
const CONTROL_SEL = 'input:not([type="hidden"]):not([type="button"]):not([type="submit"]):not([type="reset"]), textarea, select, [contenteditable="true"], [role="combobox"], [role="textbox"], [role="checkbox"], [role="radio"], [role="switch"]';
const BUTTON_SEL = 'button, input[type="submit"], input[type="button"], [role="button"]';
const allC = [], allB = [];
function collect(node) {{
  try {{ for (const el of node.querySelectorAll(CONTROL_SEL)) allC.push(el); }} catch (_) {{}}
  try {{ for (const el of node.querySelectorAll(BUTTON_SEL)) allB.push(el); }} catch (_) {{}}
  for (const el of node.querySelectorAll('*')) {{ if (el.shadowRoot) collect(el.shadowRoot); }}
}}
collect(root);
const fields = [], seen = new Set();
for (const el of allC) {{
  if (fields.length >= {cap}) break;
  if (seen.has(el)) continue;
  const tag = (el.tagName || '').toLowerCase();
  const type = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : (tag === 'textarea' || tag === 'select' ? tag : (el.getAttribute('role') || 'contenteditable'));
  const vis = __agyIsVisible(el);
  if (!vis && type !== 'file') continue;
  if (tag !== 'input' && tag !== 'textarea' && tag !== 'select' && el.querySelector('input, textarea, select')) continue;
  seen.add(el);
  const cont = findContainer(el);
  const lbl = extractLabel(el, cont);
  let val = '';
  if (type === 'password') val = el.value ? '***' : '';
  else if (type === 'checkbox' || type === 'radio' || type === 'switch') val = ((tag === 'input' ? el.checked : el.getAttribute('aria-checked') === 'true') ? (el.value && el.value !== 'on' ? String(el.value) : 'checked') : '');
  else if (type === 'file') val = el.files && el.files.length ? Array.from(el.files).map(f => f.name).join(', ') : '';
  else if (tag === 'select') {{ const o = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null; val = o ? norm(o.textContent) : String(el.value || ''); }}
  else if (tag === 'input' || tag === 'textarea') val = String(el.value || '');
  else val = norm(el.innerText || el.textContent || '');
  const item = {{ index: fields.length, selector: buildSel(el), label: lbl.replace(/^\\*\\s*|\\s*\\*$/g, ''), required: extractRequired(el, cont, lbl), type, value: val.slice(0, 120), error: extractError(el, cont) }};
  const ph = norm(el.getAttribute('placeholder') || '');
  if (ph && ph !== item.label) item.placeholder = ph.slice(0, 80);
  if (el.disabled || el.getAttribute('aria-disabled') === 'true') item.disabled = true;
  if (type === 'file' && !vis) item.hidden_file_input = true;
  if (tag === 'select' && el.options && el.options.length) item.options = Array.from(el.options).slice(0, 12).map(o => norm(o.textContent)).filter(Boolean);
  fields.push(item);
}}
const buttons = [], seenB = new Set();
for (const b of allB) {{
  if (buttons.length >= 25) break;
  if (seenB.has(b) || !__agyIsVisible(b)) continue;
  seenB.add(b);
  const txt = norm((b.tagName || '').toLowerCase() === 'input' ? (b.value || b.getAttribute('aria-label') || '') : (b.innerText || b.textContent || b.getAttribute('aria-label') || ''));
  if (!txt) continue;
  const bo = {{ selector: buildSel(b), text: txt.slice(0, 60) }};
  if (b.disabled || b.getAttribute('aria-disabled') === 'true') bo.disabled = true;
  buttons.push(bo);
}}
return {{ found: true, url: location.href, title: document.title || '', tab_hidden: Boolean(document.hidden), field_count: fields.length, fields, button_count: buttons.length, buttons }};
}})()"""
    res = eval_js(expr, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title, await_promise=False)
    if not res.get("ok"):
        return res
    val = res.pop("value") or {}
    if not val.get("found"):
        return {"ok": False, "cdp_available": True, "port": res.get("port"), "tab_id": res.get("tab_id"), "error": f"Scope selector {selector!r} not found."}
    tab_hidden = bool(val.get("tab_hidden", res.get("tab_hidden", False)))
    field_count = val.get("field_count", 0)
    res.update(
        url=val.get("url", ""),
        title=val.get("title", ""),
        tab_hidden=tab_hidden,
        field_count=field_count,
        fields=val.get("fields") or [],
        button_count=val.get("button_count", 0),
        buttons=val.get("buttons") or [],
    )
    if tab_hidden and field_count == 0:
        res["hint"] = "tab_occluded_throttled"
    return res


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
    expr = f"""(() => {{
{_JS_QUERY_DEEP}
{_JS_IS_VISIBLE}
const sel = {json.dumps(selector) if selector else 'null'};
const txt = {json.dumps(text) if text else 'null'};
const txtGone = {json.dumps(text_gone) if text_gone else 'null'};
const urlSub = {json.dumps(url_contains) if url_contains else 'null'};
const curUrl = location.href || '';
const curTitle = document.title || '';
let bodyText = null;
const getBody = () => {{ if (bodyText === null) bodyText = String((document.body && (document.body.innerText || document.body.textContent)) || ''); return bodyText; }};
const selector_matched = sel ? __agyQueryAll(sel).some(el => __agyIsVisible(el)) : true;
const text_matched = txt ? getBody().includes(txt) : true;
const text_gone_matched = txtGone ? !getBody().includes(txtGone) : true;
const url_matched = urlSub ? curUrl.toLowerCase().includes(urlSub.toLowerCase()) : true;
return {{ matched: !!(selector_matched && text_matched && text_gone_matched && url_matched), selector_matched, text_matched, text_gone_matched, url_matched, tab_hidden: Boolean(document.hidden), url: curUrl, title: curTitle }};
}})()"""
    res = eval_js(expr, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title, await_promise=False, timeout_ms=3500)
    if not res.get("ok"):
        return res
    val = res.pop("value") or {}
    res.update(val)
    return res


def get_text(
    selector: str | None = None,
    include_links: bool = True,
    max_chars: int = 30000,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    sel_js = json.dumps(selector) if selector else "null"
    expr = f"""(() => {{
{_JS_QUERY_DEEP}
const sel = {sel_js};
const root = sel ? (__agyQueryAll(sel)[0] || null) : (document.body || document.documentElement);
if (!root) return {{ found: false, text: '', links: [] }};
const raw = (root.innerText || root.textContent || '').trim();
const links = [];
if ({'true' if include_links else 'false'}) {{
  const seen = new Set();
  for (const a of root.querySelectorAll('a[href]')) {{
    const url = a.href || a.getAttribute('href') || '';
    const txt = (a.innerText || a.textContent || '').trim().slice(0, 120);
    const key = txt + '|' + url;
    if (url && !seen.has(key)) {{
      seen.add(key);
      links.push({{ text: txt, url }});
      if (links.length >= 200) break;
    }}
  }}
}}
return {{
  found: true,
  title: document.title || '',
  url: location.href || '',
  tab_hidden: Boolean(document.hidden),
  total_chars: raw.length,
  truncated: raw.length > {int(max_chars)},
  text: raw.slice(0, {int(max_chars)}),
  links,
}};
}})()"""
    res = eval_js(expr, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title, await_promise=False)
    if not res.get("ok"):
        return res
    val = res.pop("value") or {}
    if not val.get("found"):
        return {"ok": False, "cdp_available": True, "port": res["port"], "tab_id": res["tab_id"], "error": f"Selector {selector!r} not found."}
    tab_hidden = bool(val.get("tab_hidden", res.get("tab_hidden", False)))
    total_chars = int(val.get("total_chars", 0) or 0)
    res.update(
        title=val.get("title", ""),
        url=val.get("url", ""),
        tab_hidden=tab_hidden,
        char_count=len(val.get("text", "")),
        total_chars=total_chars,
        truncated=bool(val.get("truncated")),
        text=val.get("text", ""),
        link_count=len(val.get("links") or []),
        links=val.get("links") or [],
    )
    if tab_hidden and total_chars < 40:
        res["hint"] = "tab_occluded_throttled"
    return res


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
return {{ navigation: nav, resources: res }};
}})()"""
    res = eval_js(expr, port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title, await_promise=False)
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
            try:
                self._send_sync(ws, "Page.enable", timeout=1.2)
                self.page_enabled = True
            except Exception:
                pass
            try:
                self._send_sync(ws, "Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=1.0)
                self.focus_emulated = True
            except Exception:
                pass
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
) -> dict[str, Any]:
    """Wake an occluded background Chromium tab via low-res Page.startScreencast + focus emulation."""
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
        ok, start_err = sess.start(wait_timeout=4.0)
        if not ok:
            with _WAKE_LOCK:
                if _WAKE_SESSIONS.get(key) is sess:
                    _WAKE_SESSIONS.pop(key, None)
            return {"ok": False, "cdp_available": True, "bridge": "cdp", "port": resolved_port, "tab_id": tid, "error": start_err or "Failed to wake tab."}
        exp_ms = sess.expires_epoch_ms
        time.sleep(0.2)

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
