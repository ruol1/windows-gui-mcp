"""
Thread-safe, self-healing persistent PowerShell JSON-RPC worker client.

Eliminates ~500-1200ms cold-start overhead on WinRT OCR, UIA text extraction,
headless WinRT notifications, Core Audio volume, WMI brightness, and Get-StartApps.
Automatically respawns on pipe crash/timeout and exposes reset() for gui_recover.
"""

from __future__ import annotations

import atexit
import json
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any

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


_WORKER = PersistentPowerShellWorker()
atexit.register(_WORKER.reset)


def call(op: str, params: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
    return _WORKER.call(op, params=params, timeout=timeout)


def reset() -> bool:
    return _WORKER.reset()


def status() -> dict[str, Any]:
    return _WORKER.status()
