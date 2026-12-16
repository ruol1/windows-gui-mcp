"""Content-free machine facts and test outcomes for the local/hosted matrix."""
from __future__ import annotations

import ctypes
from importlib import metadata
import hashlib
import json
import locale
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
import unittest


CAPABILITIES: dict[str, str] = {}


def capability(name: str, result: dict, *, ci: bool, languages: dict | None = None) -> str:
    """Only explicitly diagnosed missing capabilities may use a CI degradation result."""
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        raise AssertionError(f"Invalid {name} response")
    if result["ok"] is True and not result.get("error_code"):
        if name == "audio" and type(result.get("volume")) in (int, float) and 0 <= result["volume"] <= 100:
            return "live"
        if name == "ocr" and type(result.get("match_count")) is int and result["match_count"] >= 1:
            return "live"
    if ci and result["ok"] is False and not result.get("do_not_retry"):
        if name == "audio" and result.get("error_code") == "AUDIO_ENDPOINT_NOT_FOUND":
            return "degraded:no_endpoint"
        if (name == "audio" and result.get("hresult") == -2147023834
                and not result.get("error_code")):
            return "degraded:service_not_running"
        if (name == "ocr" and languages and languages.get("ok") is True
                and languages.get("languages") == [] and not result.get("error_code")
                and "No supported Windows OCR engine" in str(result.get("error", ""))):
            return "degraded:no_language"
    raise AssertionError(f"Unrecognized {name} failure or invalid readback: {result}")


def inventory_hash(names) -> str:
    return hashlib.sha256("\n".join(sorted(names)).encode("utf-8")).hexdigest()


class MeasuredResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.executed_ids = []

    def startTest(self, test):
        self.executed_ids.append(test.id())
        super().startTest(test)



def _command(*args: str) -> str | None:
    try:
        return subprocess.check_output(args, stderr=subprocess.DEVNULL, text=True, timeout=12,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def architecture() -> tuple[str, str]:
    """Return actual native and process CPU, including x64 emulation on ARM64."""
    machine = {0x8664: "x64", 0xAA64: "arm64", 0x14C: "x86"}
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        wow, native = ctypes.c_ushort(), ctypes.c_ushort()
        check = kernel.IsWow64Process2
        check.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ushort), ctypes.POINTER(ctypes.c_ushort)]
        if check(ctypes.c_void_p(-1), ctypes.byref(wow), ctypes.byref(native)):
            return machine.get(native.value, "unknown"), machine.get(wow.value or native.value, "unknown")
    except (AttributeError, OSError):
        pass
    return "unknown", "unknown"


def environment(root: Path) -> dict:
    from windows_gui_mcp.cli import resolve_arch
    deps = {}
    for dist in ("mcp", "Pillow", "pydantic", "numpy", "opencv-python", "opencv-python-headless"):
        try:
            deps[dist] = metadata.version(dist)
        except metadata.PackageNotFoundError:
            deps[dist] = None
    os_cpu, process = architecture()
    sha = _command("git", "-C", str(root), "rev-parse", "HEAD")
    status = _command("git", "-C", str(root), "status", "--porcelain", "--untracked-files=no")
    os_version = sys.getwindowsversion() if os.name == "nt" else None
    ps = {shell: _command(shell, "-NoProfile", "-NonInteractive", "-Command",
                          "$PSVersionTable.PSVersion.ToString()") for shell in ("powershell", "pwsh")}
    return {
        "sha": sha if re.fullmatch("[a-f0-9]{40}", sha or "") else None,
        "dirty": bool(status) if status is not None else None,
        "os": platform.system(), "version": platform.version(),
        "build": os_version.build if os_version else None,
        "product_type": os_version.product_type if os_version else None,
        "native": os_cpu, "process": process, "python": platform.python_version(),
        "driver": resolve_arch(), "deps": deps, "shells": ps,
        "elevated": bool(ctypes.windll.shell32.IsUserAnAdmin()) if os.name == "nt" else None,
        "locale": locale.getlocale()[0], "node": _command("node", "--version"),
    }


def outcome(result) -> dict:
    if result is None:
        return {"tests": 0, "ok": False}
    return {
        "tests": result.testsRun, "ok": result.wasSuccessful(),
        "inventory": inventory_hash(getattr(result, "executed_ids", [])),
        "failures": [t.id() for t, _ in result.failures],
        "errors": [t.id() for t, _ in result.errors],
        "skips": [{"id": t.id(), "reason": reason} for t, reason in result.skipped],
        "expected_failures": [t.id() for t, _ in result.expectedFailures],
        "unexpected_successes": [t.id() for t in result.unexpectedSuccesses],
    }


def write(path: Path, facts: dict, started: float, result, fixture, smoke: str, observer, ok: bool):
    vision = sys.modules.get("vision_tools")
    report = {
        **facts, **outcome(result), "ok": ok,
        "backends": {"numpy": vision._np is not None, "opencv": vision._cv2 is not None} if vision else {},
        "seconds": round(time.monotonic() - started, 3),
        "browser": {"requested": fixture.requested, "actual": fixture.identity,
                    "product": fixture.product, "contexts": fixture.contexts,
                    "live_cdp": smoke, "extension": "mock_node_vm" if facts.get("node") else "unavailable"},
        "desktop": observer.result(), "capabilities": dict(CAPABILITIES),
        "unmeasured": ["physical_input", "office_coediting", "live_extension", "multi_display", "hdr"],
    }
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
