"""
Standard CLI entry point for `uvx windows-gui-mcp` / `pip install windows-gui-mcp`.

Automatically locates or downloads & SHA-256 verifies `vercel-labs/agent-desktop` v1.3.1
into the user's local data directory on first launch, then delegates cleanly to `mcp_server.main()`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import tarfile
import tempfile
import urllib.request

from . import __version__

AGENT_DESKTOP_VERSION = "1.3.1"
AGENT_DESKTOP_CHECKSUMS: dict[str, dict[str, str]] = {
    "AMD64": {
        "asset": "agent-desktop-v1.3.1-x86_64-pc-windows-msvc.tar.gz",
        "sha256": "6EE4B1E078F4E78792E79F16E32E4A78B9919464AA3C55629B7E27ED53A08C13",
    },
    "ARM64": {
        "asset": "agent-desktop-v1.3.1-aarch64-pc-windows-msvc.tar.gz",
        "sha256": "805F1F61890F9983FCEAF38CDA94A37A049C379435D65607DB5CEDD22C8EF97B",
    },
}


def resolve_scripts_dir() -> Path:
    """Resolve runtime scripts directory from either a git checkout or an installed wheel."""
    pkg_dir = Path(__file__).resolve().parent
    repo_scripts = pkg_dir.parent / "skills" / "windows-gui" / "scripts"
    if (repo_scripts / "mcp_server.py").is_file():
        return repo_scripts
    bundled_runtime = pkg_dir / "_runtime"
    if (bundled_runtime / "mcp_server.py").is_file():
        return bundled_runtime
    raise FileNotFoundError(
        f"Could not locate windows-gui runtime scripts (checked {repo_scripts} and {bundled_runtime})."
    )


def default_user_data_dir() -> Path:
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
    return base / "windows-gui-mcp"


def resolve_arch() -> str:
    raw = (os.environ.get("PROCESSOR_ARCHITECTURE") or platform.machine() or "AMD64").upper()
    if "ARM" in raw or "AARCH64" in raw:
        return "ARM64"
    return "AMD64"


def find_existing_agent_desktop(scripts_dir: Path | None = None) -> Path | None:
    env_exe = os.environ.get("AGENT_DESKTOP_EXE", "").strip()
    if env_exe and Path(env_exe).is_file():
        return Path(env_exe)

    sdir = scripts_dir or resolve_scripts_dir()
    candidates = [
        sdir.parent / "bin" / "agent-desktop.exe",
        default_user_data_dir() / "bin" / "agent-desktop.exe",
    ]
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        candidates.insert(1, Path(plugin_data) / "bin" / "agent-desktop.exe")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def ensure_agent_desktop(
    *,
    force_download: bool = False,
    target_dir: Path | None = None,
    scripts_dir: Path | None = None,
) -> Path:
    """
    Ensure `agent-desktop.exe` v1.3.1 is present locally; downloads and verifies SHA-256 on first run.
    """
    if not force_download:
        existing = find_existing_agent_desktop(scripts_dir=scripts_dir)
        if existing is not None:
            os.environ.setdefault("AGENT_DESKTOP_EXE", str(existing))
            return existing

    arch = resolve_arch()
    meta = AGENT_DESKTOP_CHECKSUMS[arch]
    url = f"https://github.com/vercel-labs/agent-desktop/releases/download/v{AGENT_DESKTOP_VERSION}/{meta['asset']}"
    dest_dir = (target_dir or (default_user_data_dir() / "bin")).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_exe = dest_dir / "agent-desktop.exe"

    with tempfile.TemporaryDirectory(prefix="wgui-bootstrap-") as tmp:
        archive_path = Path(tmp) / meta["asset"]
        sys.stderr.write(f"[windows-gui-mcp] Downloading agent-desktop v{AGENT_DESKTOP_VERSION} ({arch})...\n")
        urllib.request.urlretrieve(url, archive_path)
        actual_hash = _sha256_file(archive_path)
        if actual_hash != meta["sha256"]:
            raise RuntimeError(
                f"SHA-256 mismatch for {meta['asset']}: expected {meta['sha256']}, got {actual_hash}"
            )
        with tarfile.open(archive_path, "r:gz") as tf:
            member = next((m for m in tf.getmembers() if m.isfile() and m.name.lower().endswith("agent-desktop.exe")), None)
            if member is None:
                raise RuntimeError(f"agent-desktop.exe not found inside {meta['asset']}")
            extracted = tf.extractfile(member)
            if extracted is None:
                raise RuntimeError("Failed to read agent-desktop.exe from archive.")
            tmp_exe = dest_dir / f".agent-desktop.{os.getpid()}.tmp"
            with tmp_exe.open("wb") as out_fh:
                shutil.copyfileobj(extracted, out_fh)
            tmp_exe.replace(dest_exe)

    os.environ["AGENT_DESKTOP_EXE"] = str(dest_exe)
    sys.stderr.write(f"[windows-gui-mcp] Verified and installed: {dest_exe}\n")
    return dest_exe


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="windows-gui-mcp",
        description="Windows GUI Automation MCP Server (29 tools, out-of-the-box uvx/pip CLI).",
        add_help=True,
    )
    parser.add_argument("--version", action="store_true", help="Print package version and exit.")
    parser.add_argument(
        "--bootstrap-only",
        action="store_true",
        help="Ensure agent-desktop.exe is downloaded & SHA-256 verified, print JSON status, and exit.",
    )
    parser.add_argument("--force-download", action="store_true", help="Re-download agent-desktop.exe even if present.")
    parser.add_argument("--skip-bootstrap", action="store_true", help="Skip automatic agent-desktop.exe download check.")
    args, remainder = parser.parse_known_args(argv)

    if args.version:
        print(f"windows-gui-mcp {__version__}")
        return

    scripts_dir = resolve_scripts_dir()
    if args.bootstrap_only:
        exe = ensure_agent_desktop(force_download=args.force_download, scripts_dir=scripts_dir)
        print(json.dumps({"ok": True, "version": __version__, "agent_desktop_exe": str(exe), "scripts_dir": str(scripts_dir)}, ensure_ascii=False))
        return

    if not args.skip_bootstrap:
        try:
            ensure_agent_desktop(force_download=args.force_download, scripts_dir=scripts_dir)
        except Exception as exc:
            sys.stderr.write(f"[windows-gui-mcp] Warning: agent-desktop auto-bootstrap failed: {exc}\n")

    if scripts_dir.name == "_runtime":
        os.environ.setdefault("PLUGIN_DATA", str(default_user_data_dir() / "state"))

    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import mcp_server  # type: ignore[import-not-found]

    prev_argv = sys.argv
    try:
        sys.argv = ["windows-gui-mcp", *remainder]
        mcp_server.main()
    finally:
        sys.argv = prev_argv
