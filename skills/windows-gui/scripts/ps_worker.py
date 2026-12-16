"""
Thread-safe persistent PowerShell clients with independent fast and slow queues.

Eliminates ~500-1200ms cold-start overhead on WinRT OCR, UIA text extraction,
headless WinRT notifications, Core Audio volume, WMI brightness, and Get-StartApps.
Read requests can respawn after a broken pipe. Writes require an acknowledgement.
"""

from __future__ import annotations

import atexit
import ctypes
import hmac
import json
import os
from pathlib import Path
import queue
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any

import desktop_scope

SCRIPT_DIR = Path(__file__).resolve().parent
WIN_WORKER_PS1 = SCRIPT_DIR / "win_worker.ps1"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _may_write(op: str, params: dict[str, Any]) -> bool:
    # PowerShell property names and switch labels are case insensitive.
    op = op.lower()
    if op in ("office", "notifications", "volume", "brightness"):
        fields = {k.lower(): v for k, v in params.items()}
        if op == "office":
            from win_office import OFFICE_ACTIONS, OFFICE_WRITE_ACTIONS

            action = str(fields.get("action", "")).lower()
            return (bool(fields.get("save_as") or fields.get("visible"))
                    or action not in OFFICE_ACTIONS or action in OFFICE_WRITE_ACTIONS)
        if op == "notifications":
            return str(fields.get("action", "")).lower() != "list"
        return str(fields.get("op", "")).lower() != "get"
    return False


class _LaunchFailed(RuntimeError):
    """The standard-user worker could not be launched. No request was sent."""


def _call_worker(worker, op: str, params: dict[str, Any] | None, timeout: float, *, warm_only: bool = False) -> dict[str, Any]:
    params = params or {}
    with worker._lock:
        for attempt in range(2):
            sent = False
            try:
                write = _may_write(op, params)
                if warm_only:
                    if not worker._is_alive():
                        return {"ok": False}
                else:
                    worker._ensure_started_locked()
                worker._req_id += 1
                rid = worker._req_id
                frame = (json.dumps({"id": rid, "op": op, "params": params}, ensure_ascii=False) + "\n").encode("utf-8")
                # A write/flush/sendall exception can follow a complete dispatch.
                sent = True
                worker._send_locked(frame)
                deadline = time.monotonic() + timeout
                while True:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise queue.Empty
                    line = worker._lines.get(timeout=rem)
                    if line is None:
                        raise BrokenPipeError(f"Worker exited during '{op}'.")
                    try:
                        reply = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(reply, dict) or type(reply.get("id")) is not int or reply["id"] != rid:
                        continue
                    result = reply.get("result")
                    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                        raise ValueError("Invalid worker response.")
                    if (result["ok"] and result.get("error_code")) or result.get("error_code") == "WORKER_NOT_STARTED":
                        raise ValueError("Contradictory worker response.")
                    result.pop("launch_failed", None)  # Only the local launcher can authorize fallback.
                    worker.calls_served += 1
                    return result
            except Exception as exc:
                worker._kill_locked()
                if sent and write:
                    return {"ok": False, "error_code": "ACTION_UNCERTAIN", "do_not_retry": True,
                            "error": f"Lost confirmation for '{op}'. Check the result before retrying."}
                if isinstance(exc, OSError) and attempt == 0 and not warm_only:
                    continue
                error = f"Worker '{op}' timed out after {timeout}s." if isinstance(exc, queue.Empty) else str(exc)
                failure = {"ok": False, "error": error}
                if not sent:
                    failure["error_code"] = "WORKER_NOT_STARTED"
                    if isinstance(exc, _LaunchFailed):
                        failure["launch_failed"] = True
                return failure


class PersistentPowerShellWorker:
    def __init__(self, script_path: Path = WIN_WORKER_PS1):
        self.script_path = script_path
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._req_id = 0
        self.calls_served = 0
        self.restarts = 0

    def _is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _reader_loop(self, stdout_stream, q: queue.Queue):
        try:
            with stdout_stream:
                for raw in stdout_stream:
                    q.put(raw.decode("utf-8", errors="replace").strip())
        except Exception:
            pass
        finally:
            q.put(None)

    def _kill_locked(self):
        proc = self._proc
        self._proc = None
        self._reader = None
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except Exception:
                    pass
            for stream in (proc.stdin, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass

    def _ensure_started_locked(self, start_timeout: float = 12.0):
        if self._is_alive():
            return
        self._kill_locked()
        if not self.script_path.is_file():
            raise FileNotFoundError(f"Worker script not found: {self.script_path}")

        q: queue.Queue[str | None] = queue.Queue()
        proc = subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self.script_path),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_CREATE_NO_WINDOW,
        )
        t = threading.Thread(target=self._reader_loop, args=(proc.stdout, q), daemon=True, name="win-ps-worker-stdout")
        t.start()

        # Wait for the one-time ready banner
        deadline = time.monotonic() + start_timeout
        ready = False
        while time.monotonic() < deadline:
            rem = max(0.05, deadline - time.monotonic())
            try:
                line = q.get(timeout=rem)
            except queue.Empty:
                break
            if line is None:
                break
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and obj.get("ready"):
                    ready = True
                    break
            except ValueError:
                continue

        if not ready:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass
            stderr_txt = ""
            try:
                if proc.stderr and proc.poll() is not None:
                    stderr_txt = proc.stderr.read().decode("utf-8", errors="replace").strip()[:400]
            except Exception:
                pass
            self._proc = proc
            self._kill_locked()
            raise RuntimeError(f"Persistent PowerShell worker failed to initialize: {stderr_txt or 'timeout'}")

        self._proc = proc
        self._lines = q
        self._reader = t
        self.restarts += 1

    def _send_locked(self, frame: bytes):
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(frame)
        self._proc.stdin.flush()

    def call(self, op: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        return _call_worker(self, op, params, timeout)

    def reset(self) -> bool:
        with self._lock:
            was_alive = self._is_alive()
            self._kill_locked()
            return was_alive

    def status(self) -> dict[str, Any]:
        # Diagnostics must not wait behind a long provider call. Take a local
        # reference so reset()/a respawn cannot swap PIDs part-way through.
        proc = self._proc
        alive = proc is not None and proc.poll() is None
        return {
            "alive": alive,
            "pid": int(proc.pid) if alive else None,
            "calls_served": self.calls_served,
            "restarts": self.restarts,
        }


def _terminate_pid(pid: int | None) -> None:
    if not pid or pid <= 0:
        return
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
        if h:
            try:
                k32.TerminateProcess(h, 1)
            finally:
                k32.CloseHandle(h)
    except Exception:
        pass


class MediumIntegrityOfficeWorker:
    """
    Lazy persistent Medium-Integrity PowerShell worker for Windows Office COM (ROT).

    When the MCP server runs elevated (High Integrity), Windows UAC isolates the COM
    Running Object Table (ROT) so elevated processes cannot see normal Medium-Integrity
    Excel/Word/PowerPoint instances via GetActiveObject. Spawning `win_worker.ps1 -OfficeOnly`
    under Explorer's Medium-Integrity token and bridging JSON-RPC over a single-use
    token-authenticated `127.0.0.1` loopback socket (closing the listener immediately after
    connect) provides ~5-15ms Office COM access with zero handle-inheritance issues and zero
    lingering listening ports.
    """

    def __init__(self, script_path: Path = WIN_WORKER_PS1):
        self.script_path = script_path
        self._lock = threading.RLock()
        self._sock: socket.socket | None = None
        self._pid: int | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._req_id = 0
        self.calls_served = 0
        self.restarts = 0

    def _is_alive(self) -> bool:
        return self._sock is not None and self._pid is not None

    def _reader_loop(self, sock: socket.socket, q: queue.Queue):
        buf = b""
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    q.put(raw_line.decode("utf-8", errors="replace").strip())
        except Exception:
            pass
        finally:
            q.put(None)

    def _kill_locked(self):
        sock = self._sock
        pid = self._pid
        self._sock = None
        self._pid = None
        self._reader = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        if pid is not None:
            _terminate_pid(pid)

    def _ensure_started_locked(self, start_timeout: float = 12.0):
        if self._is_alive():
            return
        self._kill_locked()
        if not self.script_path.is_file():
            raise FileNotFoundError(f"Worker script not found: {self.script_path}")

        ps_exe_str = shutil.which("powershell.exe") or r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        ps_exe = Path(ps_exe_str)
        token = secrets.token_urlsafe(24)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = int(srv.getsockname()[1])
        srv.listen(1)
        srv.settimeout(start_timeout)

        fd, auth_path_str = tempfile.mkstemp(prefix="wgui-office-auth-", suffix=".txt")
        auth_path = Path(auth_path_str)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(token)
            # Ensure Medium-Integrity user can read/delete auth file even when parent is elevated
            args = [
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(self.script_path),
                "-OfficeOnly",
                "-ConnectPort",
                str(port),
                "-AuthFile",
                str(auth_path),
            ]
            pid = desktop_scope._launch_exe_as_medium_user(
                ps_exe,
                args,
                creation_flags=_CREATE_NO_WINDOW,
                hide_window=True,
            )
            if not pid:
                raise _LaunchFailed("Failed to launch Medium-Integrity Office COM worker via Shell token.")

            try:
                conn, addr = srv.accept()
            except Exception as exc:
                _terminate_pid(pid)
                raise RuntimeError(f"Medium-Integrity Office COM worker did not connect: {exc}") from exc
            finally:
                try:
                    srv.close()
                except Exception:
                    pass

            if not addr or addr[0] != "127.0.0.1":
                conn.close()
                _terminate_pid(pid)
                raise RuntimeError("Rejected non-loopback Office worker connection.")

            conn.settimeout(None)
            q: queue.Queue[str | None] = queue.Queue()
            t = threading.Thread(target=self._reader_loop, args=(conn, q), daemon=True, name="win-office-worker-rx")
            t.start()

            try:
                first_line = q.get(timeout=min(6.0, start_timeout))
            except queue.Empty:
                conn.close()
                _terminate_pid(pid)
                raise RuntimeError("Medium-Integrity Office worker failed to send ready handshake.")

            if not first_line:
                conn.close()
                _terminate_pid(pid)
                raise RuntimeError("Medium-Integrity Office worker closed before handshake.")

            try:
                hello = json.loads(first_line)
            except ValueError:
                hello = {}
            if not (
                isinstance(hello, dict)
                and hello.get("ready")
                and isinstance(hello.get("auth"), str)
                and hmac.compare_digest(hello["auth"], token)
            ):
                conn.close()
                _terminate_pid(pid)
                raise RuntimeError("Medium-Integrity Office worker failed token authentication.")

            self._sock = conn
            self._pid = int(hello.get("pid") or pid)
            self._lines = q
            self._reader = t
            self.restarts += 1
        finally:
            try:
                srv.close()
            except Exception:
                pass
            try:
                auth_path.unlink(missing_ok=True)
            except Exception:
                pass

    def _send_locked(self, frame: bytes):
        assert self._sock is not None
        self._sock.sendall(frame)

    def call(self, op: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        return _call_worker(self, op, params, timeout)

    def reset(self) -> bool:
        with self._lock:
            was_alive = self._is_alive()
            self._kill_locked()
            return was_alive

    def status(self) -> dict[str, Any]:
        # Do not let status/doctor join the COM request queue.
        pid = self._pid
        alive = pid is not None and self._sock is not None
        return {
            "alive": alive,
            "pid": pid if alive else None,
            "integrity": "medium",
            "calls_served": self.calls_served,
            "restarts": self.restarts,
        }


# Processes are lazy. Keep UIA calls and same-integrity Office COM on the
# same slow worker so they reuse compiled types without holding up OCR.
_WORKER = PersistentPowerShellWorker()
_SLOW_WORKER = PersistentPowerShellWorker()
_SLOW_OPS = frozenset({"uia_text", "uia_ready", "office"})
_OFFICE_WORKER = MediumIntegrityOfficeWorker()
atexit.register(_WORKER.reset)
atexit.register(_SLOW_WORKER.reset)
atexit.register(_OFFICE_WORKER.reset)


def call(op: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
    worker = _SLOW_WORKER if op in _SLOW_OPS else _WORKER
    return worker.call(op, params=params, timeout=timeout)


def try_ocr(params: dict[str, Any]) -> dict[str, Any]:
    """Optional detail pass. Never wait for a busy lane or start a process."""
    worker = _WORKER
    if not worker._lock.acquire(blocking=False):
        return {"ok": False}
    try:
        return _call_worker(worker, "ocr", params, 1.0, warm_only=True)
    finally:
        worker._lock.release()


def call_office(op: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
    """
    Call an Office COM worker operation at the user's standard Medium Integrity level.
    When running elevated, routes via the lazy Medium-Integrity worker so COM ROT matches
    normal user Excel/Word/PowerPoint windows; falls back to `_SLOW_WORKER` if standard-mode or unavailable.
    """
    if desktop_scope.is_elevated():
        res = _OFFICE_WORKER.call(op, params=params, timeout=timeout)
        if (res.get("ok") or res.get("do_not_retry") or res.get("error_code") != "WORKER_NOT_STARTED"
                or res.get("launch_failed") is not True):
            return res
    return _SLOW_WORKER.call(op, params=params, timeout=timeout)


def reset() -> bool:
    a = _WORKER.reset()
    b = _SLOW_WORKER.reset()
    c = _OFFICE_WORKER.reset()
    return a or b or c


def status() -> dict[str, Any]:
    fast = _WORKER.status()
    return {**fast, "lanes": {"fast": fast, "slow": _SLOW_WORKER.status()}}


def office_status() -> dict[str, Any]:
    if desktop_scope.is_elevated():
        return _OFFICE_WORKER.status()
    st = _SLOW_WORKER.status()
    st["integrity"] = "shared_medium"
    return st
