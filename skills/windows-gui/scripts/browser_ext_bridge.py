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
import re
import threading
import time
from typing import Any
import uuid

_CONNECTED_TTL_S = 35.0
_MAX_QUEUE = 64

_LOCK = threading.RLock()
_CMD_COND = threading.Condition(_LOCK)
_PENDING_CMDS: deque[dict[str, Any]] = deque()
_WAITERS: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
_DISCONNECT_EPOCH = 0
_POLL_EPOCHS: dict[str, int] = {}

_CLIENT_STATE: dict[str, Any] = {
    "connected_at": 0.0,
    "last_seen": 0.0,
    "client_id": None,
    "browser": None,
    "extension_version": None,
    "tabs": [],
}


def compact_tab_url(raw_url: str, max_len: int = 120) -> tuple[str, bool]:
    """Strip authority credentials (user:pass@) and query secrets, and cap long URLs for compact overview payloads."""
    s = str(raw_url or "")
    s_no_auth = re.sub(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)[^/?#]+@", r"\1", s)
    had_auth = s_no_auth != s
    had_query = "?" in s_no_auth
    base = s_no_auth.split("?", 1)[0]
    truncated = had_query or had_auth
    if len(base) > max_len:
        base = base[:max_len]
        truncated = True
    return base, truncated


def _sanitize_tabs(raw_tabs: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_tabs, list):
        return []
    out: list[dict[str, Any]] = []
    for t in raw_tabs[:50]:
        if not isinstance(t, dict):
            continue
        raw_url = str(t.get("url") or "")
        clean_url, url_trunc = compact_tab_url(raw_url, max_len=120)
        entry: dict[str, Any] = {
            "id": str(t.get("id") or ""),
            "title": str(t.get("title") or "")[:60],
            "url": clean_url,
        }
        if url_trunc and len(raw_url) > 120:
            entry["url_truncated"] = True
        if t.get("active"):
            entry["active"] = True
        if t.get("discarded"):
            entry["discarded"] = True
        out.append(entry)
    return out


def is_connected() -> bool:
    """Return True if an authenticated browser extension polled/replied within TTL."""
    with _LOCK:
        last = float(_CLIENT_STATE.get("last_seen") or 0.0)
        return last > 0.0 and (time.monotonic() - last) <= _CONNECTED_TTL_S


def quick_status() -> dict[str, Any]:
    """Fast (<0.1ms) in-memory browser extension status for `gui_list_windows` & `gui_doctor`."""
    with _LOCK:
        now = time.monotonic()
        last = float(_CLIENT_STATE.get("last_seen") or 0.0)
        connected = last > 0.0 and (now - last) <= _CONNECTED_TTL_S
        tabs = list(_CLIENT_STATE.get("tabs") or []) if connected else []
        return {
            "connected": connected,
            "browser": _CLIENT_STATE.get("browser") if connected else None,
            "extension_version": _CLIENT_STATE.get("extension_version") if connected else None,
            "tab_count": len(tabs),
            "tabs": tabs[:20],
            "last_seen_age_s": round(now - last, 2) if connected else None,
        }


def is_allowed_extension_origin(origin: str | None) -> bool:
    """Only allow empty origin (CLI/test) or Chrome/Edge extension origins on `/ext/*`."""
    if not origin:
        return True
    low = origin.strip().lower()
    return low.startswith("chrome-extension://") or low.startswith("extension://")


def handle_poll(
    *,
    client_info: dict[str, Any] | None = None,
    wait_ms: int = 20000,
) -> dict[str, Any]:
    """
    Long-poll endpoint handler invoked by the extension's background service worker.
    Updates heartbeat/tab snapshot immediately and returns the next queued command (or None).
    Supersedes any earlier orphaned long-poll for the same `client_id` (and exits immediately
    without touching `last_seen` or popping `_PENDING_CMDS` if superseded or disconnected).
    """
    wait_s = max(0.0, min(25.0, float(wait_ms) / 1000.0))
    cid_key = (
        str(client_info.get("client_id") or "").strip()[:64]
        if isinstance(client_info, dict)
        else ""
    ) or "__default__"
    now = time.monotonic()
    with _CMD_COND:
        my_disconnect_epoch = _DISCONNECT_EPOCH
        if len(_POLL_EPOCHS) >= 64 and cid_key not in _POLL_EPOCHS:
            _POLL_EPOCHS.pop(next(iter(_POLL_EPOCHS)), None)
        my_poll_epoch = _POLL_EPOCHS.get(cid_key, 0) + 1
        _POLL_EPOCHS[cid_key] = my_poll_epoch
        _CMD_COND.notify_all()

        if float(_CLIENT_STATE.get("last_seen") or 0.0) <= 0.0 or (now - float(_CLIENT_STATE["last_seen"])) > _CONNECTED_TTL_S:
            _CLIENT_STATE["connected_at"] = now
        _CLIENT_STATE["last_seen"] = now
        if isinstance(client_info, dict):
            if client_info.get("client_id"):
                _CLIENT_STATE["client_id"] = str(client_info["client_id"])[:64]
            if client_info.get("browser"):
                _CLIENT_STATE["browser"] = str(client_info["browser"])[:64]
            if client_info.get("extension_version"):
                _CLIENT_STATE["extension_version"] = str(client_info["extension_version"])[:32]
            if "tabs" in client_info and isinstance(client_info["tabs"], list):
                _CLIENT_STATE["tabs"] = _sanitize_tabs(client_info["tabs"])

        if _PENDING_CMDS:
            cmd = _PENDING_CMDS.popleft()
            return {"ok": True, "command": cmd}

        if wait_s > 0.0:
            deadline = time.monotonic() + wait_s
            while not _PENDING_CMDS:
                if _DISCONNECT_EPOCH != my_disconnect_epoch or _POLL_EPOCHS.get(cid_key, 0) != my_poll_epoch:
                    return {"ok": True, "command": None, "superseded": True}
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    break
                _CMD_COND.wait(timeout=rem)
            if _DISCONNECT_EPOCH != my_disconnect_epoch or _POLL_EPOCHS.get(cid_key, 0) != my_poll_epoch:
                return {"ok": True, "command": None, "superseded": True}
            _CLIENT_STATE["last_seen"] = time.monotonic()
            if _PENDING_CMDS:
                cmd = _PENDING_CMDS.popleft()
                return {"ok": True, "command": cmd}

        return {"ok": True, "command": None}


def handle_reply(
    cmd_id: str,
    result: Any,
    *,
    tabs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deliver a command execution result posted back by the browser extension."""
    cid = str(cmd_id or "").strip()
    if not cid:
        return {"ok": False, "error": "Missing command id."}
    payload = dict(result) if isinstance(result, dict) else {"ok": False, "error": "Invalid extension reply payload."}
    with _LOCK:
        waiter = _WAITERS.get(cid)
        if waiter is None and float(_CLIENT_STATE.get("last_seen") or 0.0) <= 0.0:
            # Never resurrect a disconnected bridge from an orphaned late reply
            return {"ok": True, "delivered": False}
        _CLIENT_STATE["last_seen"] = time.monotonic()
        if isinstance(tabs, list):
            _CLIENT_STATE["tabs"] = _sanitize_tabs(tabs)
        elif isinstance(payload.get("tabs"), list):
            _CLIENT_STATE["tabs"] = _sanitize_tabs(payload["tabs"])
        if waiter is not None:
            evt, box = waiter
            box["result"] = payload
            evt.set()
            return {"ok": True, "delivered": True}
    return {"ok": True, "delivered": False}


def handle_disconnect() -> dict[str, Any]:
    """Explicitly mark extension disconnected (e.g., toggled off in extension popup)."""
    global _DISCONNECT_EPOCH
    with _CMD_COND:
        _DISCONNECT_EPOCH += 1
        _POLL_EPOCHS.clear()
        _CLIENT_STATE["last_seen"] = 0.0
        _CLIENT_STATE["tabs"] = []
        _PENDING_CMDS.clear()
        for evt, box in list(_WAITERS.values()):
            box["result"] = {"ok": False, "extension_connected": False, "error": "Browser extension disconnected."}
            evt.set()
        _WAITERS.clear()
        _CMD_COND.notify_all()
    return {"ok": True, "connected": False}


def call(
    action: str,
    params: dict[str, Any] | None = None,
    *,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """
    Dispatch a browser automation action to the connected Chrome/Edge extension.
    Returns `{"ok": False, "extension_connected": False, ...}` immediately if not connected.
    """
    if not is_connected():
        return {
            "ok": False,
            "extension_connected": False,
            "cdp_available": False,
            "error": "Optional browser bridge extension is not connected.",
        }

    cid = uuid.uuid4().hex[:16]
    evt = threading.Event()
    box: dict[str, Any] = {}
    cmd = {"id": cid, "action": str(action), "params": dict(params or {})}

    with _CMD_COND:
        if len(_PENDING_CMDS) >= _MAX_QUEUE:
            return {"ok": False, "extension_connected": True, "error": "Browser extension command queue is full."}
        _WAITERS[cid] = (evt, box)
        _PENDING_CMDS.append(cmd)
        _CMD_COND.notify_all()

    try:
        signaled = evt.wait(timeout=max(1.0, float(timeout_s)))
    finally:
        with _LOCK:
            _WAITERS.pop(cid, None)

    if not signaled or "result" not in box:
        return {
            "ok": False,
            "extension_connected": is_connected(),
            "bridge": "extension",
            "error_code": "EXTENSION_TIMEOUT",
            "error": (
                f"Browser extension timed out after {timeout_s:.1f}s during '{action}'. "
                "If a native Chrome dialog ('Leave site?' / alert / confirm) is blocking the tab, "
                "call gui_browser_cdp(action='dismiss_dialog', accept=True) or retry navigate with force=True."
            ),
        }

    res = dict(box["result"])
    res.setdefault("bridge", "extension")
    res.setdefault("extension_connected", True)
    return res


def reset() -> None:
    """Clear all in-memory extension bridge state (used by tests & gui_recover)."""
    global _DISCONNECT_EPOCH
    with _CMD_COND:
        _DISCONNECT_EPOCH += 1
        _POLL_EPOCHS.clear()
        _PENDING_CMDS.clear()
        for evt, box in list(_WAITERS.values()):
            box["result"] = {"ok": False, "extension_connected": False, "error": "Browser extension bridge reset."}
            evt.set()
        _WAITERS.clear()
        _CLIENT_STATE.update(
            {
                "connected_at": 0.0,
                "last_seen": 0.0,
                "client_id": None,
                "browser": None,
                "extension_version": None,
                "tabs": [],
            }
        )
        _CMD_COND.notify_all()
