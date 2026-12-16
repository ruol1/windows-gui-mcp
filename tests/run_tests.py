#!/usr/bin/env python3
"""
One-command test runner for the Antigravity windows-gui plugin.

Usage:
  python -X utf8 tests/run_tests.py            # Includes isolated local headless browser tests
  python -X utf8 tests/run_tests.py --live-cdp # Add a final CDP smoke test in the same browser
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = TESTS_DIR.parent
SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "windows-gui" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# unittest.discover imports test_regression as a top-level module.
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

if str(PLUGIN_ROOT) not in sys.path:
    sys.path.append(str(PLUGIN_ROOT))

import cdp_bridge
import browser_fixture
import run_evidence
from task_evidence import DesktopObserver


def run_live_headless_cdp_test() -> bool:
    if browser_fixture.executable(browser_fixture.suite_browser.requested) is None:
        print("[FAIL] No matching executable for required --live-cdp test.")
        return False

    with tempfile.TemporaryDirectory(prefix="wgui-live-cdp-") as tmp:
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
        with browser_fixture.suite_browser.page() as port:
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Run windows-gui regression tests.")
    parser.add_argument("--live-cdp", action="store_true", help="Add the final CDP smoke test to the local browser tests.")
    parser.add_argument("--browser", choices=tuple(browser_fixture.BROWSERS),
                        default=os.environ.get("WGUI_TEST_BROWSER", "auto"),
                        help="Pin the test browser. Only auto may fall back. none tests degradation.")
    parser.add_argument("--report", type=Path, default=os.environ.get("WGUI_TEST_REPORT"),
                        help="Write a machine-readable test receipt.")
    args = parser.parse_args()
    if args.browser not in browser_fixture.BROWSERS or args.browser == "none" and args.live_cdp:
        parser.error("Invalid browser selection or incompatible --live-cdp")
    browser = browser_fixture.suite_browser
    browser.requested = args.browser
    ok, res = False, None
    smoke = "pending" if args.live_cdp else "not_requested"
    started = time.monotonic()
    facts = run_evidence.environment(PLUGIN_ROOT) if args.report else {}
    observer = DesktopObserver()

    orig_plugin_data = os.environ.get("PLUGIN_DATA")
    orig_agent_home = os.environ.get("AGENT_DESKTOP_HOME")
    orig_isolated = os.environ.get("WGUI_TEST_STATE_ISOLATED")
    tmp_state: tempfile.TemporaryDirectory[str] | None = None
    gui_overlay = None
    ps_worker = None
    try:
        if args.report:
            observer.__enter__()
        if args.browser in ("chrome", "edge") and browser_fixture.executable(args.browser) is None:
            print(f"[FAIL] Requested {args.browser} executable unavailable. No fallback allowed.")
            return 1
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
        run_evidence.CAPABILITIES.clear()
        runner = unittest.TextTestRunner(verbosity=2, resultclass=run_evidence.MeasuredResult)
        res = runner.run(suite)
        if res.wasSuccessful() and res.testsRun:
            if args.live_cdp:
                smoke = "failed"
                if run_live_headless_cdp_test():
                    smoke = "passed"
            ok = smoke in ("not_requested", "passed") and (
                args.browser in ("auto", "none") or browser.identity == args.browser)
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
        try:
            browser.close()
        except BaseException:
            ok = False
            raise
        finally:
            if args.report:
                observer.__exit__(None, None, None)
                run_evidence.write(args.report, facts, started, res, browser, smoke, observer, ok)
        if browser.contexts:
            print(f"[Browser] PID {browser.proc.pid}, {browser.contexts} isolated contexts")


if __name__ == "__main__":
    sys.exit(main())
