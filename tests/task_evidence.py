"""Independent, content-free observations for the regression and scenario runners.

Never infer a quiet desktop from equal start/end values. Counts have no implied
attribution. A user switching applications is not proof of a product failure.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
import threading

@dataclass
class Transitions:
    first: int | None = None
    last: int | None = None
    count: int = 0
    incomplete: bool = False

    def record(self, value: int | None) -> None:
        if value is None:
            self.incomplete = True
            return
        if self.first is None:
            self.first = value
        elif value != self.last:
            self.count += 1
        self.last = value

    def result(self) -> dict:
        known = self.first is not None and not self.incomplete
        return {"observed": self.count if self.first is not None else None,
                "complete": known, "same_at_end": self.first == self.last if known else None}


@dataclass
class TaskEvidence:
    """Only the fixture/application observer supplies facts, never the tool under test."""

    expected: dict[str, int]
    actions: dict[str, int] = field(default_factory=dict)
    uncertain: set[str] = field(default_factory=set)
    target_ok: bool | None = None
    protected_ok: bool | None = None
    observer_ready: bool = False

    def sent(self, name: str, receipt: bool = True) -> None:
        self.actions[name] = self.actions.get(name, 0) + 1
        if not receipt:
            self.uncertain.add(name)

    def verify(self, name: str, confirmed: bool) -> None:
        if confirmed:
            self.uncertain.discard(name)

    def result(self) -> dict:
        excess = sum(max(0, count - self.expected.get(name, 0))
                     for name, count in self.actions.items())
        missing = sum(max(0, count - self.actions.get(name, 0))
                      for name, count in self.expected.items())
        if excess or self.target_ok is False or self.protected_ok is False:
            outcome = "failure"
        elif not self.observer_ready or self.uncertain or self.target_ok is None or self.protected_ok is None:
            outcome = "unresolved"
        elif missing:
            outcome = "failure"
        else:
            outcome = "success"
        return {"outcome": outcome, "extra": excess, "missing": missing if self.observer_ready else None,
                "unresolved": len(self.uncertain), "observed": dict(self.actions)}


def summarize(attempts: list[dict]) -> dict:
    """Keep correct stops, timeouts and incomplete observations separate."""
    normal = [a for a in attempts if a.get("expected", "success") == "success"]
    stops = [a for a in attempts if a.get("expected") == "stop"]
    if len(stops) + len(normal) != len(attempts):
        raise ValueError("Unknown task expectation")
    times = sorted(a["ms"] for a in normal if type(a.get("ms")) in (int, float)
                   and math.isfinite(a["ms"]) and a["ms"] >= 0)
    return {
        "attempts": len(normal),
        "first_success": sum(a.get("first", a.get("outcome")) == "success" for a in normal),
        "success": sum(a.get("outcome") == "success" for a in normal),
        "unresolved": sum(a.get("outcome") in (None, "unresolved") for a in normal),
        "timeouts": sum(a.get("outcome") == "timeout" for a in normal),
        "expected_stops": len(stops),
        "correct_stops": sum(a.get("outcome") == "stop" for a in stops),
        "timed": len(times),
        **{f"p{q}_ms": times[math.ceil(len(times) * q / 100) - 1]
           if times and len(times) == len(normal) else None for q in (50, 95)},
    }


class DesktopObserver:
    """Observe foreground notifications and clipboard sequence only. Never open the clipboard."""

    def __init__(self):
        self.foreground = Transitions()
        self.sampled = Transitions()
        self.clipboard = Transitions()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True, name="test-desktop-observer")
        self.hooked = False
        self.error = None
        self.samples = 0

    def __enter__(self):
        self._thread.start()
        if not self._ready.wait(3):
            self.error = "observer_start_timeout"
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join(3)
        if self._thread.is_alive():
            self.error = "observer_stop_timeout"

    def _watch(self):
        try:
            if os.name != "nt":
                self.error = "not_windows"
                return
            import ctypes as C
            from ctypes import wintypes as W
            user = C.WinDLL("user32", use_last_error=True)
            user.GetForegroundWindow.restype = W.HWND
            user.GetClipboardSequenceNumber.restype = W.DWORD
            callback_type = C.WINFUNCTYPE(None, W.HANDLE, W.DWORD, W.HWND, W.LONG, W.LONG, W.DWORD, W.DWORD)

            @callback_type
            def receive(hook, event, hwnd, obj, child, tid, tick):
                self.foreground.record(hwnd)

            install = user.SetWinEventHook
            install.argtypes = [W.DWORD, W.DWORD, W.HMODULE, callback_type, W.DWORD, W.DWORD, W.DWORD]
            install.restype = W.HANDLE
            user.UnhookWinEvent.argtypes = [W.HANDLE]
            msg = W.MSG()
            user.PeekMessageW(C.byref(msg), None, 0, 0, 0)
            hook = install(3, 3, None, receive, 0, 0, 0)  # EVENT_SYSTEM_FOREGROUND, out of context
            self.hooked = bool(hook)
            try:
                if self.hooked:
                    self.foreground.record(user.GetForegroundWindow())
                else:
                    self.foreground.incomplete = True
                while True:
                    # Drain notifications on the installing thread. Keep event and
                    # sampled counts separate so a late callback cannot count twice.
                    for _ in range(128):
                        if not user.PeekMessageW(C.byref(msg), None, 0, 0, 1):
                            break
                        user.DispatchMessageW(C.byref(msg))
                    self.sampled.record(user.GetForegroundWindow())
                    self.clipboard.record(user.GetClipboardSequenceNumber() or None)
                    self.samples += 1
                    self._ready.set()
                    if self._stop.is_set():
                        if self.hooked:
                            self.foreground.record(self.sampled.last)
                        break
                    self._stop.wait(.025)
            finally:
                if hook and not user.UnhookWinEvent(hook):
                    self.error = "observer_unhook_failed"
        except Exception as exc:
            self.error = type(exc).__name__
        finally:
            self._ready.set()

    def result(self):
        if self.error or self._thread.is_alive():
            for source in (self.foreground, self.sampled, self.clipboard):
                source.incomplete = True
        return {"foreground_events": self.foreground.result(),
                "foreground_samples": self.sampled.result(), "clipboard_sequence": self.clipboard.result(),
                "samples": self.samples, "hook_installed": self.hooked, "error": self.error,
                "attribution": "not_measured"}
