"""
Thread-safe, self-healing persistent PowerShell JSON-RPC worker client.

Eliminates ~500-1200ms cold-start overhead on WinRT OCR, UIA text extraction,
headless WinRT notifications, Core Audio volume, WMI brightness, and Get-StartApps.
Automatically respawns on pipe crash/timeout and exposes reset() for gui_recover.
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
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=3)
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
                if proc.stderr:
                    stderr_txt = proc.stderr.read().decode("utf-8", errors="replace").strip()[:400]
            except Exception:
                pass
            raise RuntimeError(f"Persistent PowerShell worker failed to initialize: {stderr_txt or 'timeout'}")

        self._proc = proc
        self._lines = q
        self._reader = t
        self.restarts += 1

    def call(self, op: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_started_locked()
                    assert self._proc is not None and self._proc.stdin is not None
                    self._req_id += 1
                    rid = self._req_id
                    payload = json.dumps({"id": rid, "op": op, "params": params or {}}, ensure_ascii=False) + "\n"
                    self._proc.stdin.write(payload.encode("utf-8"))
                    self._proc.stdin.flush()

                    deadline = time.monotonic() + timeout
                    while True:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            self._kill_locked()
                            return {"ok": False, "error": f"PowerShell worker op '{op}' timed out after {timeout}s and was recycled."}
                        try:
                            line = self._lines.get(timeout=rem)
                        except queue.Empty:
                            self._kill_locked()
                            return {"ok": False, "error": f"PowerShell worker op '{op}' timed out after {timeout}s and was recycled."}
                        if line is None:
                            # Pipe closed unexpectedly — kill and retry once if this was attempt 0
                            self._kill_locked()
                            if attempt == 0:
                                break
                            return {"ok": False, "error": f"PowerShell worker exited unexpectedly during '{op}'."}
                        if not line:
                            continue
                        try:
                            resp = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(resp, dict) and resp.get("id") == rid:
                            self.calls_served += 1
                            res = resp.get("result")
                            return res if isinstance(res, dict) else {"ok": False, "error": "Invalid worker response."}
                except (BrokenPipeError, OSError):
                    self._kill_locked()
                    if attempt == 0:
                        continue
                    return {"ok": False, "error": f"PowerShell worker broken pipe during '{op}'."}
                except Exception as exc:
                    self._kill_locked()
                    return {"ok": False, "error": str(exc)}
            return {"ok": False, "error": f"PowerShell worker failed for '{op}' after respawn."}

    def reset(self) -> bool:
        with self._lock:
            was_alive = self._is_alive()
            self._kill_locked()
            return was_alive

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = self._is_alive()
            return {
                "alive": alive,
                "pid": int(self._proc.pid) if (alive and self._proc is not None) else None,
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
                raise RuntimeError("Failed to launch Medium-Integrity Office COM worker via Shell token.")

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

    def call(self, op: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        with self._lock:
            for attempt in range(2):
                try:
                    self._ensure_started_locked()
                    assert self._sock is not None
                    self._req_id += 1
                    rid = self._req_id
                    payload = (json.dumps({"id": rid, "op": op, "params": params or {}}, ensure_ascii=False) + "\n").encode("utf-8")
                    self._sock.sendall(payload)

                    deadline = time.monotonic() + timeout
                    while True:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            self._kill_locked()
                            return {"ok": False, "error": f"Office COM worker op '{op}' timed out after {timeout}s and was recycled."}
                        try:
                            line = self._lines.get(timeout=rem)
                        except queue.Empty:
                            self._kill_locked()
                            return {"ok": False, "error": f"Office COM worker op '{op}' timed out after {timeout}s and was recycled."}
                        if line is None:
                            self._kill_locked()
                            if attempt == 0:
                                break
                            return {"ok": False, "error": f"Office COM worker exited unexpectedly during '{op}'."}
                        if not line:
                            continue
                        try:
                            resp = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(resp, dict) and resp.get("id") == rid:
                            self.calls_served += 1
                            res = resp.get("result")
                            return res if isinstance(res, dict) else {"ok": False, "error": "Invalid Office worker response."}
                except OSError:
                    self._kill_locked()
                    if attempt == 0:
                        continue
                    return {"ok": False, "error": f"Office COM worker socket closed during '{op}'."}
                except Exception as exc:
                    self._kill_locked()
                    return {"ok": False, "error": str(exc)}
            return {"ok": False, "error": f"Office COM worker failed for '{op}' after respawn."}

    def reset(self) -> bool:
        with self._lock:
            was_alive = self._is_alive()
            self._kill_locked()
            return was_alive

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = self._is_alive()
            return {
                "alive": alive,
                "pid": self._pid if alive else None,
                "integrity": "medium",
                "calls_served": self.calls_served,
                "restarts": self.restarts,
            }


_WORKER = PersistentPowerShellWorker()
_OFFICE_WORKER = MediumIntegrityOfficeWorker()
atexit.register(_WORKER.reset)
atexit.register(_OFFICE_WORKER.reset)


def call(op: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
    return _WORKER.call(op, params=params, timeout=timeout)


def call_office(op: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
    """
    Call an Office COM worker operation at the user's standard Medium Integrity level.
    When running elevated, routes via the lazy Medium-Integrity worker so COM ROT matches
    normal user Excel/Word/PowerPoint windows; falls back to `_WORKER` if standard-mode or unavailable.
    """
    if desktop_scope.is_elevated():
        res = _OFFICE_WORKER.call(op, params=params, timeout=timeout)
        if res.get("ok") or not str(res.get("error") or "").startswith("Failed to launch Medium-Integrity"):
            return res
    return _WORKER.call(op, params=params, timeout=timeout)


def reset() -> bool:
    a = _WORKER.reset()
    b = _OFFICE_WORKER.reset()
    return a or b


def status() -> dict[str, Any]:
    return _WORKER.status()


def office_status() -> dict[str, Any]:
    if desktop_scope.is_elevated():
        return _OFFICE_WORKER.status()
    st = _WORKER.status()
    st["integrity"] = "shared_medium"
    return st
