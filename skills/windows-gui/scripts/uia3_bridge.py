"""Private stdio client for the native UIA worker. Never replay a dispatched write."""
from __future__ import annotations

import atexit
import importlib
import itertools
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

import gui_overlay


_SCRIPT = Path(__file__).with_name("win_uia3_worker.ps1")
_MAX_FRAME = 16 * 1024 * 1024


def enabled() -> bool:
    return os.environ.get("WINDOWS_GUI_UIA3", "auto").strip().lower() not in (
        "0", "false", "no", "off", "disabled", "legacy",
    )


def _uncertain() -> dict:
    return {"ok": False, "engine": "uia3", "error": {
        "code": "ACTION_UNCERTAIN",
        "message": "The UIA connection closed during an action. Inspect the window before any retry.",
    }}


class _Session:
    """One process generation. Its reader can only complete its own pending calls."""

    def __init__(self):
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        self.proc = subprocess.Popen(
            [str(shell), "-NoProfile", "-NonInteractive", "-MTA", "-ExecutionPolicy", "Bypass",
             "-File", str(_SCRIPT)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.pending = {}
        self.lock = threading.Lock()
        self.closed = False
        # A blocked pipe must never hold up the Esc path or the lifecycle lock.
        self.outbox = queue.Queue()
        for target in (self._read, self._write):
            threading.Thread(target=target, daemon=True, name="uia3-" + target.__name__).start()

    def close(self, *, idle_only=False):
        with self.lock:
            if self.closed or (idle_only and self.pending):
                return
            self.closed = True
            self.outbox.put(None)
            for q in self.pending.values():
                q.put(None)
            self.pending.clear()
        try:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _read(self):
        try:
            with self.proc.stdout as stream:
                while line := stream.readline(_MAX_FRAME + 1):
                    if len(line) > _MAX_FRAME:
                        break
                    frame = json.loads(line)
                    if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                        break
                    with self.lock:
                        q = self.pending.pop(frame.get("id"), None)
                        if q is not None:
                            q.put(frame.get("result"))
        except (ValueError, OSError, TypeError, RecursionError):
            pass
        finally:
            self.close()

    def _write(self):
        try:
            with self.proc.stdin as stream:
                while (item := self.outbox.get()) is not None:
                    rid, line = item
                    if rid is not None:
                        with self.lock:
                            if self.closed or rid not in self.pending:
                                continue
                    stream.write(line)
                    stream.flush()
        except (ValueError, OSError):
            pass
        finally:
            self.close()

    def request(self, rid, op, params, timeout, mutating):
        data = {"jsonrpc": "2.0", "id": rid, "method": op, "params": params}
        line = (json.dumps(data, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        q = queue.Queue()
        gui_overlay.check_cancelled()
        with self.lock:
            if self.closed or len(self.pending) >= 64 or len(line) > _MAX_FRAME:
                return None
            self.pending[rid] = q
            self.outbox.put((rid, line))
        deadline = time.monotonic() + timeout
        expired = False
        try:
            while True:
                gui_overlay.check_cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    expired = True
                    break
                try:
                    reply = q.get(timeout=min(.01, remaining))
                except queue.Empty:
                    continue
                if isinstance(reply, dict) and isinstance(reply.get("ok"), bool):
                    if reply.get("fallback"):
                        return None  # Worker explicitly guarantees no action started.
                    return reply
                break
        finally:
            with self.lock:
                if self.pending.pop(rid, None) is not None:
                    cancel = {"jsonrpc": "2.0", "method": "cancel", "params": {"target": rid}}
                    self.outbox.put((None, (json.dumps(cancel) + "\n").encode()))
            # Cancel only this command. Never kill an unrelated in-flight write
            # when a shorter read expires behind it in the MTA queue.
            if expired and op != "wait":
                self.close(idle_only=True)
        return _uncertain() if mutating else None


# importlib.reload runs in this same module dictionary. Keep the shared lock,
# monotonic ID source and shutdown hook across all hot reloads.
if "_lock" not in globals():
    _session: _Session | None = None
    _lock = threading.RLock()
    _ids = itertools.count(1)


def reset() -> bool:
    global _session
    with _lock:
        old, _session = _session, None
    if old is not None:
        old.close()
    return old is not None


def reload_worker() -> bool:
    with _lock:
        recycled = reset()
        importlib.reload(sys.modules[__name__])
        return recycled


def call(op: str, *, timeout_ms: int = 5000, mutating: bool = False, **params) -> dict | None:
    """None means safe to use the old driver. A live @u ref still needs positive identity."""
    global _session
    if not enabled():
        return None
    gui_overlay.check_cancelled()
    started = time.monotonic()
    deadline_utc_ms = time.time_ns() // 1_000_000 + timeout_ms
    try:
        with _lock:
            if _session is None or _session.closed or _session.proc.poll() is not None:
                _session = _Session()
            session = _session
            rid = next(_ids)
    except (KeyError, OSError, subprocess.SubprocessError):
        return None
    params["timeout_ms"] = timeout_ms
    params["deadline_utc_ms"] = deadline_utc_ms
    # Allow the worker to report the final check after its deadline, including
    # a Windows timer tick and pipe scheduling. This never extends its budget.
    timeout = timeout_ms / 1000.0 - (time.monotonic() - started) + .05
    if timeout <= 0:
        return None
    return session.request(rid, op, params, timeout, mutating)


if "_registered" not in globals():
    atexit.register(reset)
    _registered = True
