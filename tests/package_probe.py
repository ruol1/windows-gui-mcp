"""Isolated packaging, config migration and repeated process startup checks.

The subprocesses list the installed tools over stdio. They never send inputs,
open an application or install the desktop driver on the test host.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def stdio(folder, site, *, rounds=1, command=None):
    env = {**os.environ, "PYTHONPATH": str(site), "PYTHONNOUSERSITE": "1", "PYTHONUTF8": "1",
           "PLUGIN_DATA": str(folder / "data"), "AGENT_DESKTOP_HOME": str(folder / "data" / "state"),
           "LOCALAPPDATA": str(folder / "local"), "WINDOWS_GUI_NO_TRAY": "1"}
    for key in ("AGENT_DESKTOP_EXE", "WINDOWS_GUI_HTTP_TOKEN"):
        env.pop(key, None)
    cmd = command or [sys.executable, "-X", "utf8", "-m", "windows_gui_mcp"]
    durations = []
    for _ in range(rounds):
        start = time.monotonic()
        with subprocess.Popen([*cmd, "--skip-bootstrap"], env=env, cwd=folder, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, encoding="utf-8", creationflags=FLAGS) as child:
            lines = queue.Queue()

            def read():
                for line in child.stdout:
                    lines.put(line)
                lines.put(None)

            def request(method, params, rid=None):
                msg = dict(jsonrpc="2.0", method=method, params=params)
                if rid is not None:
                    msg["id"] = rid
                child.stdin.write(json.dumps(msg) + "\n")
                child.stdin.flush()
                if rid is None:
                    return
                line = lines.get(timeout=45)
                if line is None:
                    raise RuntimeError("Server closed without response")
                response = json.loads(line)
                if response.get("id") != rid or "result" not in response:
                    raise RuntimeError(f"MCP request failed: {method}")
                return response["result"]

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            try:
                request("initialize", dict(protocolVersion="2025-06-18", capabilities={},
                        clientInfo=dict(name="isolated-test", version="1.0")), 1)
                request("notifications/initialized", {})
                result = request("tools/list", {}, 2)
                names = {t["name"] for t in result["tools"]}
                if len(names) != 29 or not {"gui_script", "gui_control", "gui_office"} <= names:
                    raise RuntimeError("Unexpected installed tool inventory")
                child.stdin.close()
                if child.wait(timeout=15):
                    raise RuntimeError("Nonzero server exit")
                reader.join(timeout=3)
                if reader.is_alive():
                    raise RuntimeError("Server left a pipe open")
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
        durations.append(round(time.monotonic() - start, 3))
    print("Stdio startup, initialize, tools/list and shutdown (seconds)", durations)


def package(folder):
    site = folder / "installed"
    wheels = folder / "wheels"
    wheels.mkdir()
    subprocess.run([sys.executable, "-m", "pip", "wheel", str(ROOT), "--wheel-dir", str(wheels),
                    "--no-deps", "--quiet"], cwd=folder, check=True, creationflags=FLAGS)
    wheel, = wheels.glob("windows_gui_mcp-*.whl")
    with zipfile.ZipFile(wheel) as bundle:
        files = set(bundle.namelist())
        if any(p.endswith((".exe", ".log", "http_token.txt", "mcp_config.json")) for p in files):
            raise RuntimeError("Unexpected local runtime file in wheel")
        for required in ("_runtime/mcp_server.py", "_runtime/win_worker.ps1", "_ext/dom_core.js",
                         "_ext/background.js", "_ext/manifest.json", "_assets/logo.png"):
            if "windows_gui_mcp/" + required not in files:
                raise RuntimeError("Incomplete wheel: " + required)
    for _ in range(2):
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--target", str(site),
                        "--no-deps", "--upgrade", str(wheel)], cwd=folder, check=True, creationflags=FLAGS)
        stdio(folder, site)
    return wheel


def clients(folder):
    home = folder / "迁移 case & config"
    json_path, toml_path = home / ".cursor" / "mcp.json", home / ".codex" / "config.toml"
    for target in (json_path, toml_path):
        target.parent.mkdir(parents=True)
    old = {"mcpServers": {"keep": {"command": "fixture"}, "windows-gui": {"command": "old"}}}
    json_path.write_text(json.dumps(old), encoding="utf-8")
    previous = '[mcp_servers.keep]\ncommand = "fixture"\n[mcp_servers.windows-gui]\ncommand = "old"\n'
    toml_path.write_text(previous, encoding="utf-8")
    initial = {p: p.read_bytes() for p in (json_path, toml_path)}
    for flags in ([], [], ["-UseUvx"], ["-Uninstall"]):
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                        str(ROOT / "scripts" / "setup.ps1"), "-AllClients", "-ClientsOnly",
                        "-StdioOnly", "-ClientConfigRoot", str(home), "-PythonExe", sys.executable, *flags],
                       cwd=folder, check=True, stdout=subprocess.DEVNULL, creationflags=FLAGS)
        servers = json.loads(json_path.read_text("utf-8-sig"))["mcpServers"]
        toml = toml_path.read_text("utf-8-sig")
        if servers.get("keep") != old["mcpServers"]["keep"] or '[mcp_servers.keep]' not in toml:
            raise RuntimeError("An unrelated client entry changed")
        expected = int("-Uninstall" not in flags)
        if int("windows-gui" in servers) != expected or toml.count("[mcp_servers.windows-gui]") != expected:
            raise RuntimeError("Duplicate or missing client entry")
        if expected and ("old" in servers["windows-gui"]["command"] or 'command = "old"' in toml):
            raise RuntimeError("Old entry was not upgraded")
        if "-UseUvx" in flags and (servers["windows-gui"]["command"] != "uvx" or '"uvx"' not in toml):
            raise RuntimeError("Incorrect uvx entry")
    for p, content in initial.items():
        backups = [b for b in p.parent.glob(p.name + ".bak.*") if b.read_bytes() == content]
        if not backups:
            raise RuntimeError("Original backup unavailable")
        p.write_bytes(backups[0].read_bytes())
        if p.read_bytes() != content:
            raise RuntimeError("Configuration restore failed")
    print("Isolated JSON/TOML migration, repeat, uvx configuration, uninstall and backup restore passed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stress", action="store_true")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="wgui-package-") as td:
        folder = Path(td)
        if args.stress:
            stdio(folder, ROOT, rounds=10)
        else:
            package(folder)
            clients(folder)
    if args.report:
        args.report.write_text(json.dumps({
            "ok": True, "scope": "stability" if args.stress else "install",
            "rounds": 10 if args.stress else 2, "run": os.getenv("GITHUB_RUN_ID"),
            "attempt": os.getenv("GITHUB_RUN_ATTEMPT"), "lane": os.getenv("TEST_LANE"),
            "sha": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        }), encoding="utf-8")


if __name__ == "__main__":
    main()
