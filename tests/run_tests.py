#!/usr/bin/env python3
"""
One-command test runner for the Antigravity windows-gui plugin.

Usage:
  python -X utf8 tests/run_tests.py            # Offline unit + mock CDP + worker recovery suite
  python -X utf8 tests/run_tests.py --live-cdp # Also verify real headless Chrome/Edge CDP end-to-end
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = TESTS_DIR.parent
SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "windows-gui" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cdp_bridge
import desktop_scope


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _find_chromium_exe() -> Path | None:
    for name in ("chrome", "msedge"):
        try:
            p = desktop_scope.launch_executable(name)
            if isinstance(p, Path) and p.is_file():
                return p
        except Exception:
            continue
    return None


def run_live_headless_cdp_test() -> bool:
    exe = _find_chromium_exe()
    if exe is None:
        print("[SKIP] Neither Chrome nor Edge executable found for --live-cdp.")
        return True

    port = _pick_free_port()
    with tempfile.TemporaryDirectory(prefix="wgui-live-cdp-") as tmp:
        profile_dir = Path(tmp) / "profile"
        html_file = Path(tmp) / "cdp_bench.html"
        html_file.write_text(
            """<!doctype html>
<html><head><meta charset="utf-8"><title>Windows-GUI Live CDP Bench</title></head>
<body>
  <h1 id="heading">CDP Live Test</h1>
  <input id="nameInput" type="text" placeholder="Type here">
  <button id="goBtn" onclick="document.getElementById('out').innerText='GREET:' + document.getElementById('nameInput').value; console.warn('LIVE_CDP_CLICKED');">Go</button>
  <div id="out">IDLE</div>
  <a href="https://example.com/cdp">Example Link</a>
  <div id="shadowHost"></div>
  <script>
    const host = document.getElementById('shadowHost');
    const root = host.attachShadow({ mode: 'open' });
    root.innerHTML = '<button id="shadowBtn">Shadow Button</button>';
  </script>
</body></html>
""",
            encoding="utf-8",
        )
        file_url = html_file.as_uri()
        proc = subprocess.Popen(
            [
                str(exe),
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                f"--remote-debugging-port={port}",
                f"--user-data-dir={profile_dir}",
                file_url,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            disc = None
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                d = cdp_bridge.discover(port=port, timeout=0.5)
                if d.get("ok") and d.get("tabs"):
                    disc = d
                    break
                time.sleep(0.25)
            assert disc and disc.get("ok"), f"Live headless CDP failed to start on port {port}"

            # Wait briefly for file URL load
            nav = cdp_bridge.navigate(file_url, port=port, wait_load=True, timeout_ms=8000)
            assert nav.get("ok") and "Live CDP Bench" in (nav.get("title") or ""), f"Navigate failed: {nav}"

            # Shadow DOM deep query check
            sq = cdp_bridge.query_selector("#shadowBtn", port=port)
            assert sq.get("ok") and sq.get("total") == 1 and sq["elements"][0]["text"] == "Shadow Button", f"Shadow query failed: {sq}"

            # Fill + Click + Verify DOM mutation
            fl = cdp_bridge.fill_selector("#nameInput", "中文CDP测试", port=port)
            assert fl.get("ok") and fl.get("value_after") == "中文CDP测试", f"Fill failed: {fl}"

            ck = cdp_bridge.click_selector("#goBtn", port=port)
            assert ck.get("ok") and ck.get("method") == "cdp_input_mouse", f"Click failed: {ck}"

            txt = cdp_bridge.get_text("#out", port=port)
            assert txt.get("ok") and txt.get("text") == "GREET:中文CDP测试", f"Text readback failed: {txt}"

            full_txt = cdp_bridge.get_text(port=port, include_links=True)
            assert full_txt.get("ok") and full_txt.get("link_count", 0) >= 1, f"Links failed: {full_txt}"

            net = cdp_bridge.network_entries(port=port)
            assert net.get("ok"), f"Network entries failed: {net}"

            print(
                "[PASS] Live headless CDP E2E:",
                json.dumps(
                    {
                        "browser": disc["endpoints"][0]["browser"],
                        "port": port,
                        "shadow_dom_matched": sq["elements"][0]["text"],
                        "output_after_fill_click": txt["text"],
                        "links": full_txt["link_count"],
                    },
                    ensure_ascii=False,
                ),
            )
            return True
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Run windows-gui regression tests.")
    parser.add_argument("--live-cdp", action="store_true", help="Also run real headless Chrome/Edge CDP E2E test.")
    args = parser.parse_args()

    orig_plugin_data = os.environ.get("PLUGIN_DATA")
    orig_agent_home = os.environ.get("AGENT_DESKTOP_HOME")
    orig_isolated = os.environ.get("WGUI_TEST_STATE_ISOLATED")
    tmp_state: tempfile.TemporaryDirectory[str] | None = None
    gui_overlay = None
    ps_worker = None
    try:
        tmp_state = tempfile.TemporaryDirectory(prefix="wgui-run-tests-state-")
        os.environ["PLUGIN_DATA"] = tmp_state.name
        os.environ["AGENT_DESKTOP_HOME"] = str(Path(tmp_state.name) / "state")
        os.environ["WGUI_TEST_STATE_ISOLATED"] = "1"

        import gui_overlay as _gui_overlay
        import ps_worker as _ps_worker
        gui_overlay = _gui_overlay
        ps_worker = _ps_worker

        loader = unittest.TestLoader()
        suite = loader.discover(str(TESTS_DIR), pattern="test_*.py")
        runner = unittest.TextTestRunner(verbosity=2)
        res = runner.run(suite)
        ok = res.wasSuccessful()
        if ok and args.live_cdp:
            ok = run_live_headless_cdp_test()
        return 0 if ok else 1
    finally:
        if gui_overlay is not None:
            try:
                gui_overlay.shutdown()
            except Exception:
                pass
        if ps_worker is not None:
            try:
                ps_worker.reset()
            except Exception:
                pass
        for k, v in (
            ("PLUGIN_DATA", orig_plugin_data),
            ("AGENT_DESKTOP_HOME", orig_agent_home),
            ("WGUI_TEST_STATE_ISOLATED", orig_isolated),
        ):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if tmp_state is not None:
            try:
                tmp_state.cleanup()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
