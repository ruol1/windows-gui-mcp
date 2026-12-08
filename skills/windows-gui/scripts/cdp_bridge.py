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

import base64
import hashlib
import json
import os
import select
import socket
import struct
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


class CDPSession:
    """Short-lived synchronous CDP command/event session over _LocalWebSocket."""

    def __init__(self, ws_url: str, timeout: float = 10.0):
        self._ws = _LocalWebSocket(ws_url, timeout=timeout)
        self._req_id = 0
        self.events: list[dict[str, Any]] = []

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
            "Launch Chrome/Edge with --remote-debugging-port=9222 and a dedicated --user-data-dir "
            "(via gui_window_action action='launch'), or continue using UIA/OCR tools "
            "(gui_extract_text, gui_snapshot, gui_annotate)."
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
            return resolved_port, non_internal[0], None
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


def activate_tab(tab_id: str, port: int | None = None) -> dict[str, Any]:
    resolved_port, _, err = _resolve_port_and_tabs(port=port)
    if err is not None:
        return err
    assert resolved_port is not None
    try:
        res = _http_json(resolved_port, f"/json/activate/{quote(tab_id, safe='')}", method="GET", timeout=2.0)
        return {"ok": True, "cdp_available": True, "port": resolved_port, "tab_id": tab_id, "detail": res}
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "error": str(exc)}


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
    ws_url = tab.get("ws_url")
    if not ws_url:
        return {"ok": False, "cdp_available": True, "error": "Selected tab has no webSocketDebuggerUrl (may already be attached)."}
    try:
        with CDPSession(ws_url, timeout=max(2.0, timeout_ms / 1000.0)) as sess:
            val = _eval_in_session(sess, expression, await_promise=await_promise, timeout=max(2.0, timeout_ms / 1000.0))
        return {
            "ok": True,
            "cdp_available": True,
            "port": resolved_port,
            "tab_id": tab["id"],
            "tab_url": tab["url"],
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "value": val,
        }
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}


def navigate(
    url: str,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
    wait_load: bool = True,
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
    timeout_s = max(2.0, timeout_ms / 1000.0)
    try:
        with CDPSession(ws_url, timeout=timeout_s) as sess:
            sess.send("Page.enable", timeout=timeout_s)
            nav = sess.send("Page.navigate", {"url": url}, timeout=timeout_s)
            if nav.get("errorText"):
                return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": nav["errorText"]}
            ready_state = None
            final_url = url
            final_title = ""
            if wait_load:
                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline:
                    try:
                        st = _eval_in_session(
                            sess,
                            "({ready: document.readyState, url: location.href, title: document.title})",
                            await_promise=False,
                            timeout=min(3.0, max(0.5, deadline - time.monotonic())),
                        )
                        if isinstance(st, dict):
                            ready_state = st.get("ready")
                            final_url = st.get("url") or final_url
                            final_title = st.get("title") or ""
                            if ready_state == "complete" and (url == "about:blank" or final_url != "about:blank"):
                                break
                    except Exception:
                        pass
                    time.sleep(0.15)
        return {
            "ok": True,
            "cdp_available": True,
            "port": resolved_port,
            "tab_id": tab["id"],
            "frame_id": nav.get("frameId"),
            "ready_state": ready_state,
            "url": final_url,
            "title": final_title,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}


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
  const visible = r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
  return {{
    index: idx,
    tag: el.tagName.toLowerCase(),
    id: el.id || null,
    name: el.getAttribute('name') || null,
    role: el.getAttribute('role') || null,
    aria_label: el.getAttribute('aria-label') || null,
    type: el.getAttribute('type') || null,
    text: (el.innerText || el.textContent || '').trim().slice(0, 160),
    value: ('value' in el && el.value !== undefined) ? String(el.value).slice(0, 160) : null,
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
    res["selector"] = selector
    res["total"] = val.get("total", 0)
    res["elements"] = val.get("elements", [])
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
const r = el.getBoundingClientRect();
return {{
  found: true,
  total: els.length,
  index: idx,
  tag: el.tagName.toLowerCase(),
  text: (el.innerText || el.textContent || '').trim().slice(0, 120),
  cx: r.left + r.width / 2,
  cy: r.top + r.height / 2,
  w: r.width,
  h: r.height,
}};
}})()"""
    try:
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
            if info.get("w", 0) > 0 and info.get("h", 0) > 0:
                cx, cy = float(info["cx"]), float(info["cy"])
                sess.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy})
                sess.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1})
                sess.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1})
                method = "cdp_input_mouse"
            else:
                _eval_in_session(
                    sess,
                    f"(() => {{ {_JS_QUERY_DEEP} const els = __agyQueryAll({json.dumps(selector)}); els[{info['index']}].click(); return true; }})()",
                    await_promise=False,
                )
                method = "dom_click_fallback"
        return {
            "ok": True,
            "cdp_available": True,
            "method": method,
            "port": resolved_port,
            "tab_id": tab["id"],
            "selector": selector,
            "element": info,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        }
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}


def fill_selector(
    selector: str,
    text: str,
    clear: bool = True,
    press_enter: bool = False,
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
  }} else if ('select' in el && typeof el.select === 'function') {{
    el.select();
    el.value = '';
    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
  }} else if ('value' in el) {{
    el.value = '';
    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
  }}
}}
return {{ found: true, index: idx, tag: el.tagName.toLowerCase(), is_content_editable: !!el.isContentEditable }};
}})()"""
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
                f"(() => {{ {_JS_QUERY_DEEP} const el = __agyQueryAll({json.dumps(selector)})[{info['index']}]; return el ? (el.isContentEditable ? el.innerText : el.value) : null; }})()",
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
    except Exception as exc:
        return {"ok": False, "cdp_available": True, "port": resolved_port, "tab_id": tab["id"], "error": str(exc)}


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
    res.update(
        title=val.get("title", ""),
        url=val.get("url", ""),
        char_count=len(val.get("text", "")),
        total_chars=val.get("total_chars", 0),
        truncated=bool(val.get("truncated")),
        text=val.get("text", ""),
        link_count=len(val.get("links") or []),
        links=val.get("links") or [],
    )
    return res


def network_entries(
    limit: int = 50,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
) -> dict[str, Any]:
    expr = f"""(() => {{
const nav = performance.getEntriesByType('navigation').map(e => ({{
  type: 'navigation',
  name: e.name,
  duration_ms: Math.round(e.duration * 10) / 10,
  transfer_size: e.transferSize || 0,
  response_status: e.responseStatus || null,
}}));
const res = performance.getEntriesByType('resource').slice(-{max(1, min(200, int(limit)))}).map(e => ({{
  type: e.initiatorType || 'resource',
  name: e.name,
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
    res["navigation"] = val.get("navigation", [])
    res["resources"] = val.get("resources", [])
    res["count"] = len(res["resources"])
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
