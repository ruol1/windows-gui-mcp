"""Optional local, content-addressed runtime for an installed HTTP service."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import sys


_SCRIPTS = "skills/windows-gui/scripts/"
_REQUIRED = {
    "skills/windows-gui/bin/agent-desktop.exe", "extensions/browser-bridge/dom_core.js",
    *(_SCRIPTS + name + ".ps1" for name in
      ("win_worker", "win_uia3_worker", "win_ocr", "win_uia_text", "win_notifications")),
    *(_SCRIPTS + name + ".py" for name in (
        "mcp_server", "browser_ext_bridge", "cdp_bridge", "desktop_scope", "gui_assist", "gui_audit",
        "gui_overlay", "gui_script", "gui_tray", "openxml_reader", "ps_worker", "uia3_bridge",
        "vision_tools", "wgc_capture", "win32_input", "win_office", "win_system")),
}


def _plain(path: Path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise RuntimeError("Linked path in installed runtime.")
    return info


def select_release(root: Path, args: list[str]) -> Path | None:
    """Only the explicitly installed, token-file service consumes this project's pin."""
    def option(name):
        for idx in reversed(range(len(args))):
            if args[idx] == name:
                return args[idx + 1] if idx + 1 < len(args) else None
            if args[idx].startswith(name + "="):
                return args[idx][len(name) + 1:]
        return None

    token = option("--token-file")
    if (not token or option("--transport") != "streamable-http"
            or (option("--port") or "18765") != "18765"
            or Path(os.path.abspath(token)) != root / "http_token.txt"):
        return None
    base = root / "build" / "deployed"
    pointer = base / "active.sha256"
    try:
        _plain(base.parent)
        _plain(base)
        if not stat.S_ISREG(_plain(pointer).st_mode):
            raise RuntimeError("Invalid runtime pointer.")
    except FileNotFoundError:
        return None
    key = pointer.read_text("ascii").strip()
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise RuntimeError("Invalid runtime identifier.")
    package = base / key
    _plain(package)
    hashes = {}
    pending = [package]
    while pending:
        for path in pending.pop().iterdir():
            info = _plain(path)
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                hashes[path.relative_to(package).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                raise RuntimeError("Unexpected object in installed runtime.")
    manifest = json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode("ascii")
    if hashlib.sha256(manifest).hexdigest() != key or not _REQUIRED.issubset(hashes):
        raise RuntimeError("Installed runtime is incomplete or changed.")
    return package


def start_installed(root: Path):
    try:
        package = select_release(root, sys.argv[1:])
    except Exception as exc:
        if sys.stderr is None:
            with (root / "http_server.log").open("a", encoding="utf-8") as log:
                print(f"windows-gui: installed release unavailable ({type(exc).__name__})", file=log)
        raise
    if package is None:
        return
    entry = package / _SCRIPTS / "mcp_server.py"
    if sys.stdout is None or sys.stderr is None:
        log = (root / "http_server.log").open("a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or log
        sys.stderr = sys.stderr or log
    print(f"windows-gui release={package.name} pid={os.getpid()}", file=sys.stderr, flush=True)
    sys.dont_write_bytecode = True
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    if not os.environ.get("PLUGIN_DATA", "").strip():
        os.environ["PLUGIN_DATA"] = str(root / "state")
    os.environ["AGENT_DESKTOP_EXE"] = str(entry.parents[1] / "bin" / "agent-desktop.exe")
    sys.path.insert(0, str(entry.parent))
    source = root / "skills" / "windows-gui" / "scripts"
    sys.path[:] = [p for p in sys.path if Path(p).absolute() != source]
    runpy.run_path(str(entry), run_name="__main__")
    raise SystemExit(0)
