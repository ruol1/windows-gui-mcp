"""
Reusable automated regression test suite for the Antigravity windows-gui plugin.

Covers all 6 engineering groups with zero external test dependencies (pure unittest):
  - Group 1: Syntax/AST/schema checks, DACL hardening (no file ACL wipe), strict launch, OCR dedup, text stitching
  - Group 2: Win32 SendInput ABI layout, key combo parsing, virtual-screen coordinate normalization
  - Group 3: Pure-PIL 3-stage coarse-to-fine NCC template matching (thin stroke, alpha mask, multi-scale), diff, monitors
  - Group 4: Rich clipboard round-trips (HTML/RTF/Image, lossless backup/restore), read-only OS controls & keep-awake
  - Group 5: Persistent PowerShell worker (warm speed + crash auto-respawn), in-process gui_assist & temp cleanup
  - Group 6: Chrome/Edge CDP bridge loopback security, graceful unavailable fallback, and full mock RFC 6455 CDP server

Run via:
  python -X utf8 tests/run_tests.py
"""

from __future__ import annotations

import ast
import atexit
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import py_compile
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

from PIL import Image, ImageDraw, ImageFont

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "windows-gui" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# Isolate runtime state (audit.jsonl, preferences.json, focus_session.json, snapshots)
# BEFORE importing gui_overlay / mcp_server so running either `tests/run_tests.py` or
# `python -m unittest tests.test_regression` never pollutes the repo's real `state/` dir.
_OWN_ISOLATED_STATE_TMP: tempfile.TemporaryDirectory[str] | None = None
_ORIG_MODULE_ENV: dict[str, str | None] = {}
if os.environ.get("WGUI_TEST_STATE_ISOLATED") != "1":
    _ORIG_MODULE_ENV = {
        "PLUGIN_DATA": os.environ.get("PLUGIN_DATA"),
        "AGENT_DESKTOP_HOME": os.environ.get("AGENT_DESKTOP_HOME"),
        "WGUI_TEST_STATE_ISOLATED": os.environ.get("WGUI_TEST_STATE_ISOLATED"),
    }
    _OWN_ISOLATED_STATE_TMP = tempfile.TemporaryDirectory(prefix="wgui-regression-state-")
    os.environ["PLUGIN_DATA"] = _OWN_ISOLATED_STATE_TMP.name
    os.environ["AGENT_DESKTOP_HOME"] = str(Path(_OWN_ISOLATED_STATE_TMP.name) / "state")
    os.environ["WGUI_TEST_STATE_ISOLATED"] = "1"

import browser_ext_bridge
import cdp_bridge
if __package__:
    from . import browser_fixture
else:
    import browser_fixture
import desktop_scope
import gui_assist
import gui_audit
import gui_overlay
import gui_script
import gui_tray
import mcp_server
import ps_worker
import vision_tools
import win32_input
import win_office
import win_system

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_HUD_SHOW_PATCHER: Any = None


def _install_hud_no_show_patch(overlay_mod: Any = None) -> None:
    """Suppress SetWindowPos(SWP_SHOWWINDOW) on overlay HWNDs during automated tests
    (unless WGUI_SHOW_TEST_HUD=1), keeping the full Win32 UI thread, WDA_EXCLUDEFROMCAPTURE,
    UpdateLayeredWindow, WM_TIMER, and low-level hooks active with zero desktop flicker.
    """
    global _HUD_SHOW_PATCHER
    if _HUD_SHOW_PATCHER is not None:
        try:
            _HUD_SHOW_PATCHER.stop()
        except Exception:
            pass
        _HUD_SHOW_PATCHER = None
    if os.getenv("WGUI_SHOW_TEST_HUD", "").strip().lower() in ("1", "true", "yes"):
        return
    mod = overlay_mod if overlay_mod is not None else gui_overlay
    patcher = mock.patch.object(mod.SafetyOverlayManager, "_show_topmost_noactivate", return_value=None)
    patcher.start()
    _HUD_SHOW_PATCHER = patcher


def _mcp_on_cancel_cb(_reason: str) -> None:
    mcp_server._kill_tracked_children()


def _rebind_mcp_overlay_callbacks(overlay_mod: Any = None) -> None:
    """Restore mcp_server's exact focus_restorer and on_cancel callbacks on `gui_overlay`
    (prevents callback loss after `importlib.reload(gui_overlay)` without duplicating entries).
    """
    mod = overlay_mod if overlay_mod is not None else gui_overlay
    mgr = getattr(mod, "_MANAGER", None)
    if mgr is not None:
        with mgr._lock:
            mgr._on_cancel_callbacks = [_mcp_on_cancel_cb]
    mod.register_focus_restorer(mcp_server._restore_hwnd_focus)


def _reset_gui_overlay_defaults(*, shutdown_ui: bool = True) -> None:
    """Clear all active/suspended sessions, timers, toast cooldowns, and pauses without triggering
    real OS focus restores, and restore all 15 `gui_overlay` defaults + mcp_server callbacks.
    """
    mgr = getattr(gui_overlay, "_MANAGER", None)
    if mgr is not None:
        with mgr._lock:
            if mgr._idle_restore_timer is not None:
                try:
                    mgr._idle_restore_timer.cancel()
                except Exception:
                    pass
                mgr._idle_restore_timer = None
            mgr._cancel_orphan_listener_timer_locked()
            mgr._paused = False
            mgr._pause_reason = None
            mgr._paused_at_mono = 0.0
            mgr._pause_expires_at = 0.0
            mgr._pause_banner_until = 0.0
            mgr._resumed_banner_until = 0.0
            mgr._preview_until = 0.0
            mgr._preview_label = ""
            mgr._fade_out_until = 0.0
            mgr._fade_caption = ""
            mgr._bg_toast_until = 0.0
            mgr._bg_toast_start = 0.0
            mgr._bg_toast_label = ""
            mgr._bg_toast_last_shown.clear()
            mgr._ripple_queue.clear()
            mgr._active_ripple = None
            mgr._esc_press_times.clear()
            mgr._phys_mouse_samples.clear()
            mgr.thinking_delay_s = 1.5
            mgr.border_idle_fade_s = 9.0
            mgr._cancel_event.clear()
            mgr._sessions.clear()
            mgr._lease_holder = None
            mgr._lease_active_ops = 0
            mgr._lease_acquired_mono = 0.0
            mgr._lease_last_touch_mono = 0.0
            mgr._handoff_origin_profile = None
            mgr._handoff_origin_expires = 0.0
            mgr._active_ops = 0
            mgr._active_mutating_ops = 0
            mgr._last_activity_ts = 0.0
            mgr._current_action = ""
            mgr._clear_focus_snapshot()
            mgr._lease_cond.notify_all()
    if shutdown_ui:
        try:
            gui_overlay.shutdown()
        except Exception:
            pass
    gui_overlay.set_task("")
    _rebind_mcp_overlay_callbacks(gui_overlay)
    gui_overlay.configure(
        hud_enabled=True,
        border_enabled=True,
        click_ripple=True,
        smooth_cursor=True,
        restore_focus=True,
        cancel_mode="esc",
        mouse_override=False,
        mouse_override_px=180,
        idle_hide_ms=2200,
        session_watchdog_s=30.0,
        orphan_listener_timeout_s=1800.0,
        cancel_window_s=6.0,
        resume_cooldown_s=2.0,
        lease_wait_ms=4000,
        lease_ttl_s=35.0,
        persist=False,
    )


def _cleanup_module_isolated_state() -> None:
    global _OWN_ISOLATED_STATE_TMP
    if _OWN_ISOLATED_STATE_TMP is not None:
        tmp = _OWN_ISOLATED_STATE_TMP
        _OWN_ISOLATED_STATE_TMP = None
        try:
            gui_overlay.shutdown()
        except Exception:
            pass
        try:
            ps_worker.reset()
        except Exception:
            pass
        for k, v in _ORIG_MODULE_ENV.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        try:
            tmp.cleanup()
        except Exception:
            pass


atexit.register(_cleanup_module_isolated_state)


def setUpModule() -> None:
    _install_hud_no_show_patch(gui_overlay)


def tearDownModule() -> None:
    global _HUD_SHOW_PATCHER
    try:
        gui_overlay.shutdown()
    except Exception:
        pass
    if _HUD_SHOW_PATCHER is not None:
        try:
            _HUD_SHOW_PATCHER.stop()
        except Exception:
            pass
        _HUD_SHOW_PATCHER = None


# ---------------------------------------------------------------------------
# Group 1: Syntax, Schemas, DACL, Strict Launch & OCR/Text Helpers
# ---------------------------------------------------------------------------
class TestGroup1Core(unittest.TestCase):
    def test_all_python_modules_compile(self):
        py_files = [
            "desktop_scope.py",
            "gui_assist.py",
            "gui_audit.py",
            "gui_overlay.py",
            "gui_script.py",
            "gui_tray.py",
            "win32_input.py",
            "vision_tools.py",
            "win_office.py",
            "win_system.py",
            "ps_worker.py",
            "browser_ext_bridge.py",
            "cdp_bridge.py",
            "mcp_server.py",
        ]
        for fname in py_files:
            p = SCRIPTS_DIR / fname
            self.assertTrue(p.is_file(), f"Missing module {p}")
            py_compile.compile(str(p), doraise=True)
        for rel in ("windows_gui_mcp/__init__.py", "windows_gui_mcp/__main__.py", "windows_gui_mcp/cli.py"):
            p = PLUGIN_ROOT / rel
            self.assertTrue(p.is_file(), f"Missing package module {p}")
            py_compile.compile(str(p), doraise=True)

    def test_all_powershell_scripts_parse(self):
        ps_paths = [SCRIPTS_DIR / f for f in ("win_worker.ps1", "win_ocr.ps1", "win_uia_text.ps1", "win_notifications.ps1")]
        top_scripts = PLUGIN_ROOT / "scripts"
        for opt in ("install_elevated_service.ps1", "uninstall_elevated_service.ps1", "setup.ps1"):
            cand = top_scripts / opt
            if cand.is_file():
                ps_paths.append(cand)
        for p in ps_paths:
            self.assertTrue(p.is_file(), f"Missing script {p}")
            cmd = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"$t=$null;$e=$null;[void][System.Management.Automation.Language.Parser]::ParseFile('{p}',[ref]$t,[ref]$e);"
                "if($e.Count -gt 0){Write-Error $e[0].Message; exit 1}",
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"PS parse failed for {p.name}: {proc.stderr}")

    def test_mcp_tool_count_and_gui_assist_finish(self):
        src = (SCRIPTS_DIR / "mcp_server.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        tools = [
            node.name
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and any(
                isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr == "tool"
                for d in node.decorator_list
            )
        ]
        self.assertEqual(len(tools), 29, f"Expected 29 MCP tools, got {len(tools)}: {tools}")
        for required in (
            "gui_doctor",
            "gui_control",
            "gui_recover",
            "gui_screenshot",
            "gui_extract_text",
            "gui_find_image",
            "gui_inspect_point",
            "gui_batch",
            "gui_script",
            "gui_office",
            "gui_system",
            "gui_browser_cdp",
        ):
            self.assertIn(required, tools)

        ga_src = (SCRIPTS_DIR / "gui_assist.py").read_text(encoding="utf-8")
        bare_prints = [ln.strip() for ln in ga_src.splitlines() if "print(json.dumps(" in ln]
        self.assertEqual(len(bare_prints), 1, f"Unexpected bare print(json.dumps in gui_assist.py: {bare_prints}")

    def test_dacl_hardening_preserves_file_read_write(self):
        sid = desktop_scope.current_user_sid()
        self.assertTrue(sid and sid.startswith("S-1-5-"), f"Invalid SID: {sid}")
        with tempfile.TemporaryDirectory(prefix="wgui-dacl-test-") as tmp:
            root = Path(tmp) / "state"
            sub = root / "snapshots" / "s1"
            sub.mkdir(parents=True)
            f1 = root / "latest_snapshot_id"
            f2 = sub / "refmap.json"
            f1.write_text("s1", encoding="utf-8")
            f2.write_text('{"ok": true}', encoding="utf-8")
            ok = desktop_scope.harden_private_dir_dacl(root)
            self.assertTrue(ok)
            # Regression guard: files must stay readable and writable after hardening!
            self.assertEqual(f1.read_text(encoding="utf-8"), "s1")
            self.assertEqual(f2.read_text(encoding="utf-8"), '{"ok": true}')
            f1.write_text("s2", encoding="utf-8")
            self.assertEqual(f1.read_text(encoding="utf-8"), "s2")

    def test_strict_launch_and_uri_scheme(self):
        self.assertTrue(desktop_scope.is_uri_scheme("ms-settings:display"))
        self.assertTrue(desktop_scope.is_uri_scheme("https://example.com"))
        self.assertFalse(desktop_scope.is_uri_scheme(r"C:\Windows\System32\notepad.exe"))
        with self.assertRaises(FileNotFoundError):
            desktop_scope.launch_executable("definitely_nonexistent_app_xyz_998877")

    def test_normalized_app_and_appid_resolution(self):
        # Normalized hyphen/space filter matching
        win_clash = {"app_name": "clash-verge.exe", "title": "Clash Verge"}
        self.assertTrue(desktop_scope.matches_app_filter(win_clash, "clash-verge", "clash verge"))
        self.assertTrue(desktop_scope.matches_app_filter(win_clash, "clash-verge", "clash-verge"))
        win_ag = {"app_name": "Antigravity.exe", "title": "Antigravity"}
        self.assertTrue(desktop_scope.matches_app_filter(win_ag, "antigravity", "反重力"))
        win_codex = {"app_name": "ChatGPT.exe", "title": "ChatGPT"}
        self.assertTrue(desktop_scope.matches_app_filter(win_codex, "chatgpt", "codex"))

        # Verify AppID token resolution directly with mocked StartApps cache
        orig_cache = desktop_scope._START_APPS_CACHE
        try:
            desktop_scope._START_APPS_CACHE = (
                time.monotonic(),
                [
                    ("ChatGPT", "OpenAI.Codex_2p2nqsd0c76g0!App"),
                    ("Clash Verge", "io.github.clash-verge-rev.clash-verge-rev"),
                ],
            )
            self.assertEqual(
                desktop_scope._find_start_app_aumid(["codex"]),
                r"shell:AppsFolder\OpenAI.Codex_2p2nqsd0c76g0!App",
            )
            self.assertEqual(
                desktop_scope._find_start_app_aumid(["clash-verge"]),
                r"shell:AppsFolder\io.github.clash-verge-rev.clash-verge-rev",
            )
        finally:
            desktop_scope._START_APPS_CACHE = orig_cache

        # Verify gui_find exposes timeout_ms / limit / first
        import inspect
        sig = inspect.signature(mcp_server.gui_find)
        self.assertIn("timeout_ms", sig.parameters)
        self.assertEqual(sig.parameters["timeout_ms"].default, 12000)
        self.assertIn("limit", sig.parameters)
        self.assertIn("first", sig.parameters)

    def test_text_stitcher_overlap_dedup(self):
        p1 = "Line 1\nLine 2\nLine 3\nLine 4"
        p2 = "Line 3\nLine 4\nLine 5\nLine 6"
        merged, added = gui_assist.stitch_text_pages([p1, p2])
        self.assertEqual(added, 2)
        self.assertEqual(merged.splitlines(), ["Line 1", "Line 2", "Line 3", "Line 4", "Line 5", "Line 6"])
        merged2, added2 = gui_assist.stitch_text_pages([p1, p2, "Line 5\nLine 6"])
        self.assertEqual(added2, 0)
        self.assertEqual(merged2, merged)


# ---------------------------------------------------------------------------
# Group 2: Win32 SendInput Engine
# ---------------------------------------------------------------------------
class TestGroup2Win32Input(unittest.TestCase):
    def test_input_struct_abi_size(self):
        import ctypes
        expected = 40 if struct.calcsize("P") == 8 else 28
        self.assertEqual(ctypes.sizeof(win32_input.INPUT), expected)

    def test_key_combo_parsing(self):
        for combo in ("ctrl+c", "ctrl+shift+f12", "win+ctrl+right", "alt+f4", "volume_up", "numpad5", "return", "esc"):
            vks = win32_input.parse_key_combo(combo)
            self.assertTrue(len(vks) >= 1, f"Empty parse for {combo}")
        with self.assertRaises(ValueError):
            win32_input.parse_key_combo("ctrl+not_a_real_key_999")

    def test_unicode_cjk_auto_pacing(self):
        self.assertEqual(win32_input._effective_unicode_delay_ms("Hello 123!", 0), 0)
        self.assertGreaterEqual(win32_input._effective_unicode_delay_ms("你好微信", 0), 5)
        self.assertEqual(win32_input._effective_unicode_delay_ms("你好微信", 12), 12)


# ---------------------------------------------------------------------------
# Group 3: Pure-PIL Vision & Multi-Monitor
# ---------------------------------------------------------------------------
class TestGroup3Vision(unittest.TestCase):
    def test_ncc_thin_stroke_hamburger_icon(self):
        bg = Image.new("RGB", (320, 200), (32, 32, 36))
        draw = ImageDraw.Draw(bg)
        # Add distractor bars and rectangles
        draw.rectangle([10, 10, 310, 35], fill=(45, 45, 52))
        draw.rectangle([150, 80, 260, 140], outline=(90, 90, 100), width=2)
        # Target thin 1px 3-bar hamburger icon at (44, 62)
        tx, ty = 44, 62
        for dy in (4, 9, 14):
            draw.line([(tx + 3, ty + dy), (tx + 17, ty + dy)], fill=(235, 235, 240), width=1)
        tpl = bg.crop((tx, ty, tx + 21, ty + 19))

        with tempfile.TemporaryDirectory(prefix="wgui-tpl-") as tmp:
            tpl_p = Path(tmp) / "hamburger.png"
            tpl.save(tpl_p)
            res = vision_tools.find_template_in_image(bg, tpl_p, origin_x=100, origin_y=200, threshold=0.90, scales=[1.0])
        self.assertTrue(res.get("ok") and res.get("matches"), f"Hamburger match failed: {res}")
        top = res["matches"][0]
        self.assertEqual(top["screen_bounds"][:2], [100 + tx, 200 + ty])
        self.assertGreaterEqual(top["score"], 0.99)

    def test_ncc_alpha_masked_icon_and_multiscale(self):
        bg = Image.new("RGB", (300, 220), (240, 242, 245))
        draw = ImageDraw.Draw(bg)
        for x in range(0, 300, 20):
            draw.line([(x, 0), (x, 220)], fill=(225, 228, 232), width=1)
        # Draw a blue circle icon at (120, 90) size 24x24
        icon = Image.new("RGBA", (24, 24), (0, 0, 0, 0))
        idraw = ImageDraw.Draw(icon)
        idraw.ellipse([2, 2, 21, 21], fill=(37, 99, 235, 255))
        idraw.rectangle([9, 6, 14, 17], fill=(255, 255, 255, 255))
        bg.paste(icon, (120, 90), icon)

        with tempfile.TemporaryDirectory(prefix="wgui-tpl-alpha-") as tmp:
            tpl_p = Path(tmp) / "circle_icon.png"
            icon.save(tpl_p)
            res = vision_tools.find_template_in_image(bg, tpl_p, threshold=0.88, scales=[0.75, 1.0, 1.25])
        self.assertTrue(res.get("ok") and res.get("matches"), f"Alpha icon match failed: {res}")
        top = res["matches"][0]
        self.assertAlmostEqual(top["screen_bounds"][0], 120, delta=1)
        self.assertAlmostEqual(top["screen_bounds"][1], 90, delta=1)
        self.assertGreaterEqual(top["score"], 0.95)

    def test_ncc_large_flat_vector_icon_pyr4(self):
        # Regression guard: 72x72 flat-color vector icon triggers pyr=4 and must not suffer Stage-2 corner clustering
        bg = Image.new("RGB", (500, 400), (22, 24, 29))
        draw = ImageDraw.Draw(bg)
        tx, ty = 178, 129
        draw.rectangle([tx, ty, tx + 72, ty + 72], fill=(31, 41, 55))
        draw.ellipse([tx + 14, ty + 14, tx + 58, ty + 58], fill=(245, 158, 11))
        draw.ellipse([tx + 28, ty + 28, tx + 44, ty + 44], fill=(31, 41, 55))
        tpl = bg.crop((tx, ty, tx + 72, ty + 72))
        with tempfile.TemporaryDirectory(prefix="wgui-tpl-pyr4-") as tmp:
            tpl_p = Path(tmp) / "gear72.png"
            tpl.save(tpl_p)
            res = vision_tools.find_template_in_image(bg, tpl_p, threshold=0.90, scales=[1.0])
        self.assertTrue(res.get("ok") and res.get("matches"), f"Large flat vector icon failed: {res}")
        top = res["matches"][0]
        self.assertEqual(top["screen_bounds"][:2], [tx, ty])
        self.assertGreaterEqual(top["score"], 0.99)

    def test_image_diff_and_monitors(self):
        a = Image.new("RGB", (120, 80), (20, 20, 20))
        b = a.copy()
        same = vision_tools.image_diff_metrics(a, b)
        self.assertEqual(same["changed_ratio"], 0.0)
        ImageDraw.Draw(b).rectangle([10, 10, 70, 70], fill=(240, 50, 50))
        diff = vision_tools.image_diff_metrics(a, b)
        self.assertGreater(diff["changed_ratio"], 0.30)

        mons = vision_tools.list_monitors()
        self.assertGreaterEqual(len(mons), 1)
        b0 = vision_tools.monitor_bounds(0)
        self.assertEqual(len(b0), 4)
        self.assertGreater(b0[2], 0)
        with self.assertRaises(ValueError):
            vision_tools.monitor_bounds(99)

    def test_blank_window_frame_detection(self):
        # Solid dark-gray unpainted client area with a painted titlebar -> must be flagged True
        blank = Image.new("RGB", (600, 480), (43, 43, 43))
        d = ImageDraw.Draw(blank)
        d.rectangle([0, 0, 600, 36], fill=(10, 10, 12))
        d.text((16, 10), "CanvasLab", fill=(240, 240, 240))
        self.assertTrue(vision_tools.is_blank_window_frame(blank))

        # Populated window -> must be False
        populated = blank.copy()
        dp = ImageDraw.Draw(populated)
        dp.rectangle([60, 120, 260, 220], fill=(34, 197, 94))
        self.assertFalse(vision_tools.is_blank_window_frame(populated))


# ---------------------------------------------------------------------------
# Group 4: Rich Clipboard & OS Controls (Non-Destructive)
# ---------------------------------------------------------------------------
class TestGroup4SystemAndClipboard(unittest.TestCase):
    def test_rich_clipboard_roundtrips_with_lossless_restore(self):
        saved, _ = gui_assist.clipboard_backup()
        owner = gui_assist._clipboard_owner_window()
        try:
            # 1. HTML round-trip (Chinese + tags)
            html_frag = "<p><strong>回归测试</strong> — <em>Windows GUI</em></p>"
            gui_assist.clipboard_set_html(html_frag)
            got_html = gui_assist.clipboard_get_html()
            self.assertIsNotNone(got_html)
            self.assertEqual(got_html["fragment"], html_frag)
            self.assertIn("回归测试", gui_assist.clipboard_get_text() or "")

            # 2. RTF round-trip
            rtf_doc = r"{\rtf1\ansi\deff0 {\b Regression Test}}"
            gui_assist.clipboard_set_rtf(rtf_doc, text="Regression Test")
            self.assertEqual(gui_assist.clipboard_get_rtf(), rtf_doc)

            # 3. Image round-trip (CF_DIB -> PNG)
            with tempfile.TemporaryDirectory(prefix="wgui-clip-img-") as tmp:
                src_img = Path(tmp) / "src.png"
                dst_img = Path(tmp) / "dst.png"
                im = Image.new("RGB", (64, 48), (12, 134, 210))
                im.save(src_img)
                gui_assist.clipboard_set_image(src_img)
                info = gui_assist.clipboard_get_info()
                self.assertTrue(info["has_image"])
                self.assertEqual(info["image_size"], [64, 48])
                got_img = gui_assist.clipboard_get_image(save_path=dst_img)
                self.assertTrue(got_img["ok"] and dst_img.is_file())
                self.assertEqual((got_img["width"], got_img["height"]), (64, 48))
        finally:
            try:
                with gui_assist._open_clipboard(owner):
                    gui_assist._replace_open_clipboard(saved)
            finally:
                gui_assist.user32.DestroyWindow(owner)

    def test_os_controls_readonly_and_keep_awake(self):
        in_ci = os.getenv("CI", "").strip().lower() in ("1", "true", "yes")
        vol = win_system.get_volume()
        if not in_ci:
            self.assertTrue(vol.get("ok"), f"get_volume failed: {vol}")
            self.assertIn("volume", vol)
        else:
            # Headless Windows Server CI runners have no physical audio endpoint
            self.assertIsInstance(vol, dict)
        procs = win_system.list_processes(limit=5)
        self.assertTrue(procs.get("ok") and procs.get("count", 0) > 0)
        notifs = win_system.list_notifications_headless(limit=5)
        if not in_ci:
            self.assertTrue(notifs.get("ok"), f"list_notifications_headless failed: {notifs}")
        else:
            self.assertIsInstance(notifs, dict)
        on = win_system.set_keep_awake(True, keep_display=False)
        off = win_system.set_keep_awake(False)
        self.assertTrue(on.get("ok") and off.get("ok"))


# ---------------------------------------------------------------------------
# Group 5: Persistent Worker, In-Process Helper & Crash Recovery
# ---------------------------------------------------------------------------
class TestGroup5WorkerAndInProcess(unittest.TestCase):
    def test_inprocess_error_handling_and_temp_cleanup(self):
        err = gui_assist.invoke_inprocess(["--invalid-flag-xyz"])
        self.assertFalse(err.get("ok"))
        self.assertIn("error", err)

        old_f = gui_assist.TEMP_DIR / f"reg_old_{os.getpid()}.tmp"
        fresh_f = gui_assist.TEMP_DIR / f"reg_fresh_{os.getpid()}.tmp"
        try:
            old_f.write_text("old", encoding="utf-8")
            fresh_f.write_text("fresh", encoding="utf-8")
            past = time.time() - 3600
            os.utime(old_f, (past, past))
            cleaned = gui_assist.cleanup_temp_files(max_age_seconds=1800)
            self.assertGreaterEqual(cleaned, 1)
            self.assertFalse(old_f.exists())
            self.assertTrue(fresh_f.exists())
        finally:
            for f in (old_f, fresh_f):
                if f.exists():
                    f.unlink()

    def test_inprocess_warm_ocr_and_worker_crash_recovery(self):
        in_ci = os.getenv("CI", "").strip().lower() in ("1", "true", "yes")
        # Ensure persistent warm PowerShell worker starts cleanly
        pong0 = ps_worker.call("ping", timeout=15.0)
        self.assertTrue(pong0.get("ok"), f"Worker initial ping failed: {pong0}")

        # Generate a crisp synthetic image with large clear English text for deterministic OCR
        with tempfile.TemporaryDirectory(prefix="wgui-ocr-test-") as tmp:
            img_p = Path(tmp) / "ocr_sample.png"
            im = Image.new("RGB", (480, 120), (255, 255, 255))
            draw = ImageDraw.Draw(im)
            font = gui_assist._load_font(36)
            draw.text((28, 34), "ANTIGRAVITY 2026", fill=(15, 15, 15), font=font)
            im.save(img_p)

            res = mcp_server._helper("ocr-find", "--image", str(img_p), "--query", "ANTIGRAVITY", "--lang", "en-US")
            if not in_ci:
                self.assertTrue(res.get("ok"), f"In-process OCR failed: {res}")
                self.assertGreaterEqual(res.get("match_count", 0), 1)
            else:
                # Windows Server CI runners may lack WinRT OCR language packs; verify graceful structured response
                self.assertIsInstance(res, dict)
                if res.get("ok"):
                    self.assertGreaterEqual(res.get("match_count", 0), 1)

        # Verify crash recovery
        st1 = ps_worker.status()
        self.assertTrue(st1["alive"] and st1["pid"])
        pid1 = st1["pid"]
        subprocess.run(["taskkill", "/F", "/PID", str(pid1)], capture_output=True)
        time.sleep(0.15)
        pong = ps_worker.call("ping", timeout=12.0)
        self.assertTrue(pong.get("ok"), f"Worker did not recover after kill: {pong}")
        st2 = ps_worker.status()
        self.assertTrue(st2["alive"] and st2["pid"] != pid1)


# ---------------------------------------------------------------------------
# Group 6: CDP Hybrid Bridge (Security + Mock RFC 6455 HTTP/WS Server)
# ---------------------------------------------------------------------------
class _MockCDPServer:
    """Minimal loopback HTTP + RFC 6455 WebSocket mock server for deterministic CDP tests."""

    def __init__(self):
        self.tabs = [
            {"id": "TAB-1", "type": "page", "title": "Mock Bench", "url": "https://bench.local/home"},
        ]
        self.state = {"title": "Mock Bench", "url": "https://bench.local/home", "input_val": "", "clicks": 0}
        self._http_srv: HTTPServer | None = None
        self._ws_sock: socket.socket | None = None
        self._stop = threading.Event()
        self.http_port = 0
        self.ws_port = 0

    def _ws_send(self, conn: socket.socket, opcode: int, payload: bytes, fin: bool = True):
        b1 = (0x80 if fin else 0x00) | (opcode & 0x0F)
        n = len(payload)
        if n < 126:
            hdr = bytes([b1, n])
        elif n < 65536:
            hdr = bytes([b1, 126]) + struct.pack("!H", n)
        else:
            hdr = bytes([b1, 127]) + struct.pack("!Q", n)
        conn.sendall(hdr + payload)

    def _ws_recv(self, conn: socket.socket) -> tuple[int, bytes] | None:
        def exact(k: int) -> bytes | None:
            buf = bytearray()
            while len(buf) < k:
                chunk = conn.recv(k - len(buf))
                if not chunk:
                    return None
                buf.extend(chunk)
            return bytes(buf)

        hdr = exact(2)
        if not hdr:
            return None
        opcode = hdr[0] & 0x0F
        masked = bool(hdr[1] & 0x80)
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", exact(2) or b"\x00\x00")[0]
        elif length == 127:
            length = struct.unpack("!Q", exact(8) or b"\x00" * 8)[0]
        mask = exact(4) if masked else None
        data = exact(length) if length else b""
        if data is None:
            return None
        if mask:
            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        return opcode, data

    def _handle_ws_client(self, conn: socket.socket):
        try:
            conn.settimeout(5.0)
            req = b""
            while b"\r\n\r\n" not in req:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                req += chunk
            key = ""
            for ln in req.decode("iso-8859-1", errors="replace").split("\r\n"):
                if ln.lower().startswith("sec-websocket-key:"):
                    key = ln.split(":", 1)[1].strip()
            accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            while not self._stop.is_set():
                frame = self._ws_recv(conn)
                if frame is None:
                    break
                opcode, payload = frame
                if opcode == 0x8:
                    break
                if opcode != 0x1:
                    continue
                msg = json.loads(payload.decode("utf-8"))
                rid = msg["id"]
                method = msg["method"]
                params = msg.get("params") or {}
                result: dict = {}

                if method == "Page.navigate":
                    self.state["url"] = params.get("url", self.state["url"])
                    self.tabs[0]["url"] = self.state["url"]
                    result = {"frameId": "F-1"}
                elif method == "Input.dispatchMouseEvent":
                    if params.get("type") == "mouseReleased":
                        self.state["clicks"] += 1
                elif method == "Input.insertText":
                    self.state["input_val"] += str(params.get("text") or "")
                elif method == "Log.enable":
                    # Send ping + console event to test both Ping/Pong and event capture
                    self._ws_send(conn, 0x9, b"hb")
                    ev = {"method": "Log.entryAdded", "params": {"entry": {"source": "javascript", "level": "warning", "text": "Mock CDP warning"}}}
                    self._ws_send(conn, 0x1, json.dumps(ev).encode("utf-8"))
                elif method == "Runtime.evaluate":
                    expr = str(params.get("expression") or "")
                    if "document.readyState" in expr:
                        val = {"ready": "complete", "url": self.state["url"], "title": self.state["title"]}
                    elif "getEntriesByType('navigation')" in expr:
                        val = {
                            "navigation": [{"type": "navigation", "name": self.state["url"], "duration_ms": 12.3, "transfer_size": 1024, "response_status": 200}],
                            "resources": [{"type": "script", "name": "https://bench.local/app.js", "duration_ms": 4.5, "transfer_size": 512, "response_status": 200}],
                        }
                    elif "BIG_PAYLOAD_TEST" in expr:
                        val = "X" * 70000  # Forces >65535B (64-bit length) WebSocket frame!
                    elif "scrollIntoView" in expr and "isContentEditable" in expr:
                        if "clear" or True:
                            self.state["input_val"] = ""
                        val = {"found": True, "index": 0, "tag": "input", "is_content_editable": False}
                    elif "scrollIntoView" in expr and "cx:" in expr:
                        val = {"found": True, "total": 1, "index": 0, "tag": "button", "text": "Submit", "cx": 100, "cy": 50, "w": 80, "h": 30}
                    elif "el.isContentEditable ? el.innerText : el.value" in expr:
                        val = self.state["input_val"]
                    elif "getBoundingClientRect" in expr and "elements: out" in expr:
                        val = {"total": 1, "elements": [{"index": 0, "tag": "button", "id": "btn-go", "text": "Submit", "visible": True, "rect": [60, 35, 80, 30]}]}
                    elif "a[href]" in expr:
                        val = {"found": True, "title": self.state["title"], "url": self.state["url"], "total_chars": 15, "truncated": False, "text": "Hello CDP World", "links": [{"text": "Docs", "url": "https://bench.local/docs"}]}
                    else:
                        val = {"echo": expr, "clicks": self.state["clicks"]}
                    result = {"result": {"type": "object", "value": val}}

                resp_bytes = json.dumps({"id": rid, "result": result}).encode("utf-8")
                # Fragment mid-size responses into 2 frames to verify RFC 6455 reassembly
                if 200 < len(resp_bytes) < 500:
                    mid = len(resp_bytes) // 2
                    self._ws_send(conn, 0x1, resp_bytes[:mid], fin=False)
                    self._ws_send(conn, 0x0, resp_bytes[mid:], fin=True)
                else:
                    self._ws_send(conn, 0x1, resp_bytes, fin=True)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def __enter__(self):
        srv = self
        self._ws_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._ws_sock.bind(("127.0.0.1", 0))
        self._ws_sock.listen(8)
        self._ws_sock.settimeout(0.3)
        self.ws_port = self._ws_sock.getsockname()[1]

        def ws_loop():
            while not self._stop.is_set():
                try:
                    c, _ = self._ws_sock.accept()
                    threading.Thread(target=self._handle_ws_client, args=(c,), daemon=True).start()
                except socket.timeout:
                    continue
                except OSError:
                    break

        threading.Thread(target=ws_loop, daemon=True).start()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send_json(self, obj, code=200):
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/json/version":
                    self._send_json({"Browser": "MockChrome/130.0", "Protocol-Version": "1.3", "User-Agent": "MockUA"})
                elif self.path == "/json/list":
                    out = [{**t, "webSocketDebuggerUrl": f"ws://127.0.0.1:{srv.ws_port}/devtools/page/{t['id']}"} for t in srv.tabs]
                    self._send_json(out)
                elif self.path.startswith("/json/activate/"):
                    self._send_json("Target activated")
                elif self.path.startswith("/json/close/"):
                    tid = self.path.rsplit("/", 1)[-1]
                    srv.tabs = [t for t in srv.tabs if t["id"] != tid]
                    self._send_json("Target is closing")
                else:
                    self._send_json({"error": "not found"}, 404)

            def do_PUT(self):
                if self.path.startswith("/json/new"):
                    url = self.path.split("?", 1)[1] if "?" in self.path else "about:blank"
                    t = {"id": f"TAB-{len(srv.tabs)+1}", "type": "page", "title": "", "url": url}
                    srv.tabs.append(t)
                    self._send_json({**t, "webSocketDebuggerUrl": f"ws://127.0.0.1:{srv.ws_port}/devtools/page/{t['id']}"})
                else:
                    self._send_json({"error": "not found"}, 404)

        self._http_srv = HTTPServer(("127.0.0.1", 0), Handler)
        self.http_port = self._http_srv.server_address[1]
        threading.Thread(target=self._http_srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_args):
        self._stop.set()
        if self._http_srv:
            self._http_srv.shutdown()
            self._http_srv.server_close()
        if self._ws_sock:
            self._ws_sock.close()


class TestGroup6CDPBridge(unittest.TestCase):
    def tearDown(self):
        _reset_gui_overlay_defaults()

    def test_loopback_security_and_unavailable_port(self):
        with self.assertRaises(ValueError):
            cdp_bridge._validate_loopback_ws("ws://192.168.1.10:9222/devtools/page/1")
        with self.assertRaises(ValueError):
            cdp_bridge._validate_loopback_ws("wss://example.com/ws")
        disc = cdp_bridge.discover(port=19991, timeout=0.25)
        self.assertFalse(disc["ok"])
        self.assertFalse(disc["cdp_available"])

    def test_full_cdp_protocol_against_mock_server(self):
        with _MockCDPServer() as srv:
            p = srv.http_port
            disc = mcp_server.gui_browser_cdp(action="discover", port=p)
            self.assertTrue(disc["ok"] and disc["cdp_available"])
            self.assertEqual(disc["endpoints"][0]["browser"], "MockChrome/130.0")

            tabs = mcp_server.gui_browser_cdp(action="list_tabs", port=p)
            self.assertEqual(tabs["count"], 1)

            nav = mcp_server.gui_browser_cdp(action="navigate", port=p, url="https://bench.local/form")
            self.assertTrue(nav["ok"] and nav["url"] == "https://bench.local/form")

            q = mcp_server.gui_browser_cdp(action="query_selector", port=p, selector="#btn-go")
            self.assertTrue(q["ok"] and q["total"] == 1 and q["elements"][0]["id"] == "btn-go")

            fill = mcp_server.gui_browser_cdp(action="fill", port=p, selector="input#q", text="你好 CDP")
            self.assertTrue(fill["ok"] and fill["value_after"] == "你好 CDP")

            clk = mcp_server.gui_browser_cdp(action="click", port=p, selector="#btn-go")
            self.assertTrue(clk["ok"] and clk["method"] == "cdp_input_mouse")
            self.assertEqual(srv.state["clicks"], 1)

            txt = mcp_server.gui_browser_cdp(action="get_text", port=p)
            self.assertTrue(txt["ok"] and txt["text"] == "Hello CDP World" and txt["link_count"] == 1)

            # Test >65KB WebSocket frame decoding (64-bit length path)
            big = mcp_server.gui_browser_cdp(action="eval_js", port=p, expression="BIG_PAYLOAD_TEST")
            self.assertTrue(big["ok"] and len(big["value"]) == 70000)

            net = mcp_server.gui_browser_cdp(action="network_entries", port=p)
            self.assertTrue(net["ok"] and net["count"] == 1)

            logs = mcp_server.gui_browser_cdp(action="console_logs", port=p, duration_ms=150)
            self.assertTrue(logs["ok"] and any("Mock CDP warning" in e.get("text", "") for e in logs["entries"]))

            nt = mcp_server.gui_browser_cdp(action="new_tab", port=p, url="https://bench.local/new")
            self.assertTrue(nt["ok"] and nt["tab"]["id"] == "TAB-2")
            act = mcp_server.gui_browser_cdp(action="activate_tab", port=p, tab_id="TAB-2")
            self.assertTrue(act["ok"])
            cls = mcp_server.gui_browser_cdp(action="close_tab", port=p, tab_id="TAB-2")
            self.assertTrue(cls["ok"])


# ---------------------------------------------------------------------------
# Group 7: Safety HUD Overlay, Click Ripple & Esc / Mouse-Override Fence (v2.1)
# ---------------------------------------------------------------------------
class TestGroup7SafetyOverlay(unittest.TestCase):
    def setUp(self):
        self._tmp_home = tempfile.TemporaryDirectory(prefix="wgui-g7-state-")
        self._orig_home = os.environ.get("AGENT_DESKTOP_HOME")
        os.environ["AGENT_DESKTOP_HOME"] = self._tmp_home.name
        _reset_gui_overlay_defaults()

    def tearDown(self):
        _reset_gui_overlay_defaults()
        if self._orig_home is None:
            os.environ.pop("AGENT_DESKTOP_HOME", None)
        else:
            os.environ["AGENT_DESKTOP_HOME"] = self._orig_home
        self._tmp_home.cleanup()

    def test_hud_pill_ripple_render_and_premul_bgra(self):
        for st in ("active", "paused", "resumed"):
            im = gui_overlay.render_pill_image(st, "批量 2/5: smart_input", cancel_mode="double_esc", scale=1.25)
            self.assertEqual(im.mode, "RGBA")
            self.assertGreater(im.width, 120)
            self.assertGreater(im.height, 30)
            raw = gui_overlay._rgba_to_premul_bgra(im)
            self.assertEqual(len(raw), im.width * im.height * 4)

        rip = gui_overlay.render_ripple_image(84, 0.35, (59, 130, 246))
        self.assertEqual(rip.size, (84, 84))
        self.assertEqual(len(gui_overlay._rgba_to_premul_bgra(rip)), 84 * 84 * 4)

    def test_gui_control_configure_pause_cooldown_and_resume(self):
        cfg = mcp_server.gui_control(
            action="configure",
            cancel_mode="double_esc",
            mouse_override=True,
            mouse_override_px=220,
            click_ripple=True,
            resume_cooldown_s=1.2,
        )
        self.assertTrue(cfg["ok"])
        self.assertEqual(cfg["cancel_mode"], "double_esc")
        self.assertTrue(cfg["mouse_override"])
        self.assertEqual(cfg["mouse_override_px"], 220)

        with self.assertRaises(ValueError):
            mcp_server.gui_control(action="configure", cancel_mode="invalid_mode")

        # Trigger physical Esc cancel -> immediate fence + cooldown rejection
        c = gui_overlay.trigger_cancel("esc", release_inputs=False)
        self.assertFalse(c["ok"])
        self.assertEqual(c["error_code"], "USER_CANCELLED_ESC")
        self.assertTrue(c["user_interrupted"] and c["do_not_retry"] and c["paused"])

        # Immediate programmatic resume must be blocked by anti-auto-resume cooldown
        blocked = mcp_server.gui_control(action="resume")
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error_code"], "RESUME_COOLDOWN_ACTIVE")

        # Mutating tools must 0ms-reject while paused without touching the desktop
        press_res = mcp_server.gui_press("a")
        self.assertFalse(press_res["ok"])
        self.assertEqual(press_res["error_code"], "USER_CANCELLED_ESC")
        self.assertTrue(press_res["do_not_retry"])

        batch_res = mcp_server.gui_batch(steps=[{"action": "wait", "ms": 100}], task="测试暂停拦截")
        batch_obj = json.loads(batch_res[0].text)
        self.assertFalse(batch_obj["ok"])
        self.assertEqual(batch_obj["error_code"], "USER_CANCELLED_ESC")

        # User physical hotkey (Ctrl+Alt+R) bypasses cooldown cleanly
        resumed = gui_overlay.resume(by_user_hotkey=True)
        self.assertTrue(resumed["ok"] and resumed["resumed"] and not resumed["paused"])

        # Auto-reset verification: transient Esc cancel expires cleanly after cancel_window_s without manual resume
        gui_overlay.configure(cancel_window_s=0.35)
        c2 = gui_overlay.trigger_cancel("esc", release_inputs=False)
        self.assertEqual(c2["auto_reset_s"], 0.35)
        st_active = mcp_server.gui_control(action="status")
        self.assertTrue(st_active["paused"])
        self.assertIsNotNone(st_active["pause_expires_in_s"])
        time.sleep(0.45)
        st_expired = mcp_server.gui_control(action="status")
        self.assertFalse(st_expired["paused"], f"Transient Esc window did not auto-reset: {st_expired}")

        # Persistent manual pause does NOT auto-expire
        mcp_server.gui_control(action="pause")
        st_man = mcp_server.gui_control(action="status")
        self.assertTrue(st_man["paused"])
        self.assertIsNone(st_man["pause_expires_in_s"])
        time.sleep(0.45)
        self.assertTrue(mcp_server.gui_control(action="status")["paused"])
        mcp_server.gui_control(action="resume")
        self.assertFalse(mcp_server.gui_control(action="status")["paused"])

    def test_interruptible_sleep_and_gui_wait_cancel_midflight(self):
        from unittest import mock

        gui_overlay.configure(hud_enabled=False, cancel_mode="off", resume_cooldown_s=0.1)

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None):
            def cancel_soon():
                time.sleep(0.08)
                gui_overlay.trigger_cancel("mouse_override", release_inputs=False)

            t0 = time.perf_counter()
            threading.Thread(target=cancel_soon, daemon=True).start()
            res = mcp_server.gui_wait(ms=4000)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], "USER_CANCELLED_MOUSE")
            self.assertTrue(res["user_interrupted"] and res["do_not_retry"])
            self.assertLess(elapsed_ms, 800.0, f"gui_wait did not abort promptly: {elapsed_ms}ms")

            # Also verify gui_batch aborts cleanly mid-batch on Esc
            gui_overlay.resume(force=True)

            def cancel_batch():
                time.sleep(0.15)
                gui_overlay.trigger_cancel("esc", release_inputs=False)

            t1 = time.perf_counter()
            threading.Thread(target=cancel_batch, daemon=True).start()
            bres = mcp_server.gui_batch(
                task="测试Esc中断",
                steps=[
                    {"action": "wait", "ms": 30},
                    {"action": "wait", "ms": 4000},
                    {"action": "wait", "ms": 4000},
                ],
            )
            dt_batch = (time.perf_counter() - t1) * 1000.0
            bobj = json.loads(bres[0].text)
            self.assertFalse(bobj["ok"])
            self.assertEqual(bobj["error_code"], "USER_CANCELLED_ESC")
            self.assertTrue(bobj["user_interrupted"] and bobj["do_not_retry"])
            self.assertEqual(bobj["completed"], 1)
            self.assertLess(dt_batch, 900.0, f"gui_batch did not abort promptly: {dt_batch}ms")

    def test_win32_input_release_all_and_cancel_check(self):
        rel = win32_input.release_all_inputs()
        self.assertTrue(rel["ok"])
        self.assertIsInstance(rel["released_keys"], list)
        self.assertIsInstance(rel["released_buttons"], list)

        def boom():
            raise gui_overlay.UserCancelledError({"ok": False, "error_code": "USER_CANCELLED_ESC"})

        with self.assertRaises(gui_overlay.UserCancelledError):
            win32_input.type_unicode("ABC", cancel_check=boom)
        with self.assertRaises(gui_overlay.UserCancelledError):
            win32_input.mouse_drag_path([(10, 10), (50, 50)], duration_ms=100, cancel_check=boom)

    def test_win32_capture_excluded_hud_and_physical_vs_injected_hooks(self):
        import ctypes

        gui_overlay.configure(idle_hide_ms=500, cancel_mode="esc", mouse_override=True, mouse_override_px=150)
        gui_overlay.preview_hud(label="Regression HUD", duration_ms=500, ripple_xy=(200, 200))
        time.sleep(0.20)
        st = gui_overlay.status()
        self.assertTrue(st["ui_thread_alive"])
        if os.getenv("CI", "").strip().lower() not in ("1", "true", "yes"):
            self.assertTrue(st["capture_excluded"], f"WDA_EXCLUDEFROMCAPTURE failed: {st}")
        self.assertTrue(st["hud_visible"])
        self.assertTrue(st["hooks_armed"])

        # Auto-hide & automatic unhook when idle (prevents stuck Codex #46675 overlay)
        time.sleep(0.80)
        st2 = gui_overlay.status()
        self.assertFalse(st2["hud_visible"])
        self.assertFalse(st2["hooks_armed"])

        # Regression guard: hot-reloading gui_overlay in the SAME PID must NOT break WM_TIMER auto-hide!
        import importlib
        gui_overlay.shutdown()
        reloaded = importlib.reload(gui_overlay)
        _install_hud_no_show_patch(reloaded)
        _rebind_mcp_overlay_callbacks(reloaded)
        reloaded.configure(idle_hide_ms=500, cancel_window_s=0.45, persist=False)
        reloaded.preview_hud(label="Post-Reload HUD", duration_ms=450)
        time.sleep(0.18)
        self.assertTrue(reloaded.status()["hud_visible"])
        reloaded.trigger_cancel("esc", release_inputs=False)
        # Codex-style instant dismiss: HUD hides immediately on Esc while short cancel window holds
        time.sleep(0.15)
        st_mid = reloaded.status()
        self.assertFalse(st_mid["hud_visible"], f"HUD should dismiss immediately on Esc: {st_mid}")
        self.assertTrue(st_mid["paused"])
        time.sleep(0.45)
        st_post = reloaded.status()
        self.assertFalse(st_post["paused"], f"Post-reload Esc cancel did not auto-reset: {st_post}")
        self.assertFalse(st_post["hud_visible"])
        self.assertFalse(st_post["hooks_armed"], f"Post-reload hook did not unhook: {st_post}")

        # Verify physical vs injected Esc discrimination & double_esc & mouse_override
        mgr = gui_overlay._MANAGER
        try:
            with mgr._lock:
                mgr._active_ops = 1
                mgr._active_mutating_ops = 1
                mgr._arm_ts = time.monotonic() - 0.1

            # 1. AI-injected Esc must be ignored
            kb_inj = gui_overlay._KBDLLHOOKSTRUCT(
                vkCode=gui_overlay.VK_ESCAPE, scanCode=1, flags=gui_overlay.LLKHF_INJECTED, time=0, dwExtraInfo=0
            )
            mgr._on_kbd_hook(0, gui_overlay.WM_KEYDOWN, ctypes.addressof(kb_inj))
            self.assertFalse(gui_overlay.is_paused())

            # 2. Physical Esc triggers immediate cancel
            kb_phys = gui_overlay._KBDLLHOOKSTRUCT(
                vkCode=gui_overlay.VK_ESCAPE, scanCode=1, flags=0, time=0, dwExtraInfo=0
            )
            mgr._on_kbd_hook(0, gui_overlay.WM_KEYDOWN, ctypes.addressof(kb_phys))
            self.assertTrue(gui_overlay.is_paused())
            self.assertEqual(gui_overlay.status()["pause_reason"], "esc")

            # 3. double_esc requires two physical presses within 600ms
            gui_overlay.resume(force=True)
            gui_overlay.configure(cancel_mode="double_esc")
            mgr._on_kbd_hook(0, gui_overlay.WM_KEYDOWN, ctypes.addressof(kb_phys))
            self.assertFalse(gui_overlay.is_paused())
            time.sleep(0.05)
            mgr._on_kbd_hook(0, gui_overlay.WM_KEYDOWN, ctypes.addressof(kb_phys))
            self.assertTrue(gui_overlay.is_paused())

            # 4. Physical mouse override ignores AI-injected mouse moves, triggers on real user movement >= threshold
            gui_overlay.resume(force=True)
            gui_overlay.configure(cancel_mode="esc", mouse_override=True, mouse_override_px=150)
            ms_inj1 = gui_overlay._MSLLHOOKSTRUCT(
                pt=gui_overlay.wintypes.POINT(100, 100), mouseData=0, flags=gui_overlay.LLMHF_INJECTED, time=0, dwExtraInfo=0
            )
            ms_inj2 = gui_overlay._MSLLHOOKSTRUCT(
                pt=gui_overlay.wintypes.POINT(500, 500), mouseData=0, flags=gui_overlay.LLMHF_INJECTED, time=0, dwExtraInfo=0
            )
            mgr._on_mouse_hook(0, gui_overlay.WM_MOUSEMOVE, ctypes.addressof(ms_inj1))
            mgr._on_mouse_hook(0, gui_overlay.WM_MOUSEMOVE, ctypes.addressof(ms_inj2))
            self.assertFalse(gui_overlay.is_paused())

            ms_p1 = gui_overlay._MSLLHOOKSTRUCT(
                pt=gui_overlay.wintypes.POINT(100, 100), mouseData=0, flags=0, time=0, dwExtraInfo=0
            )
            ms_p2 = gui_overlay._MSLLHOOKSTRUCT(
                pt=gui_overlay.wintypes.POINT(300, 100), mouseData=0, flags=0, time=0, dwExtraInfo=0
            )
            mgr._on_mouse_hook(0, gui_overlay.WM_MOUSEMOVE, ctypes.addressof(ms_p1))
            mgr._on_mouse_hook(0, gui_overlay.WM_MOUSEMOVE, ctypes.addressof(ms_p2))
            self.assertTrue(gui_overlay.is_paused())
            self.assertEqual(gui_overlay.status()["pause_reason"], "mouse_override")
        finally:
            gui_overlay.resume(force=True)
            with mgr._lock:
                mgr._active_ops = 0
                mgr._active_mutating_ops = 0


# ---------------------------------------------------------------------------
# Group 8: v2.2 UX Upgrades (Macro Task, Smooth Cursor, Focus Restore, Tray, Audit)
# ---------------------------------------------------------------------------
class TestGroup8V22UXUpgrades(unittest.TestCase):
    def setUp(self):
        self._tmp_home = tempfile.TemporaryDirectory(prefix="wgui-g8-state-")
        self._orig_home = os.environ.get("AGENT_DESKTOP_HOME")
        os.environ["AGENT_DESKTOP_HOME"] = self._tmp_home.name

    def tearDown(self):
        _reset_gui_overlay_defaults()
        if self._orig_home is None:
            os.environ.pop("AGENT_DESKTOP_HOME", None)
        else:
            os.environ["AGENT_DESKTOP_HOME"] = self._orig_home
        self._tmp_home.cleanup()

    def test_v22_tool_schemas_and_defaults(self):
        import inspect

        batch_sig = inspect.signature(mcp_server.gui_batch)
        for p in ("task", "restore_focus", "keep_session", "end_task"):
            self.assertIn(p, batch_sig.parameters)

        ctrl_sig = inspect.signature(mcp_server.gui_control)
        for p in ("task", "smooth_cursor", "restore_focus", "session_watchdog_s", "limit"):
            self.assertIn(p, ctrl_sig.parameters)

        self.assertTrue(gui_overlay.is_smooth_cursor())
        self.assertTrue(gui_overlay.is_restore_focus())

    def test_continuous_task_session_heartbeat_watchdog_and_end_task(self):
        from unittest import mock

        restored: list[int] = []
        gui_overlay.register_focus_restorer(lambda hwnd: restored.append(hwnd) or True)
        gui_overlay.configure(
            hud_enabled=True,
            cancel_mode="esc",
            restore_focus=True,
            idle_hide_ms=500,
            session_watchdog_s=1.2,
            persist=False,
        )

        fg_state = {"hwnd": 55555}
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(desktop_scope, "window_pid", return_value=0), \
            mock.patch.object(gui_overlay.user32, "GetForegroundWindow", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(gui_overlay.user32, "IsWindow", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsWindowVisible", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsIconic", return_value=0), \
            mock.patch.object(win32_input, "ms_since_last_real_user_input", return_value=None):

            # Turn 1: keep_session=True keeps pill/hook alive & holds focus across thinking gap (> idle_hide_ms)
            r1 = mcp_server.gui_batch(
                task="连续多轮测试",
                keep_session=True,
                steps=[{"action": "wait", "ms": 20}],
            )
            self.assertTrue(json.loads(r1[0].text)["ok"])
            fg_state["hwnd"] = 77777  # target app took foreground
            time.sleep(0.75)  # exceeds idle_hide_ms (500ms) -> must STILL stay active & NOT restore focus!
            st_mid = gui_overlay.status()
            self.assertTrue(st_mid["session_active"], f"Session dropped during thinking gap: {st_mid}")
            self.assertTrue(st_mid["hud_visible"], f"HUD blinked off during thinking gap: {st_mid}")
            self.assertTrue(st_mid["hooks_armed"], f"Esc hook unhooked during thinking gap: {st_mid}")
            self.assertEqual(st_mid["task"], "连续多轮测试")
            self.assertEqual(restored, [], "Focus must NOT restore between turns of an active session")

            # Read-only heartbeat extends session past original watchdog window
            gui_overlay.heartbeat()
            time.sleep(0.65)
            self.assertTrue(gui_overlay.is_session_active())
            self.assertEqual(restored, [])

            # Turn 2 (final): end_task=True closes session immediately, restores focus ONCE to original 55555, fades HUD
            r2 = mcp_server.gui_batch(
                task="连续多轮测试",
                end_task=True,
                steps=[{"action": "wait", "ms": 20}],
            )
            o2 = json.loads(r2[0].text)
            self.assertTrue(o2["ok"] and o2.get("session_ended") and o2.get("focus_restored"))
            self.assertEqual(restored, [55555])
            self.assertFalse(gui_overlay.is_session_active())
            time.sleep(0.50)
            st_done = gui_overlay.status()
            self.assertFalse(st_done["hud_visible"], f"HUD did not fade out after end_task: {st_done}")
            self.assertFalse(st_done["hooks_armed"], f"Esc hook stayed armed after end_task: {st_done}")

            # Safety watchdog: orphaned start_task auto-expires after session_watchdog_s (prevents stuck HUD)
            restored.clear()
            fg_state["hwnd"] = 66666
            gui_overlay.configure(session_watchdog_s=0.55, persist=False)
            st_start = mcp_server.gui_control(action="start_task", task="看门狗兜底测试")
            self.assertTrue(st_start["session_active"])
            fg_state["hwnd"] = 88888
            time.sleep(0.80)
            st_exp = gui_overlay.status()
            self.assertFalse(st_exp["session_active"], f"Watchdog failed to expire session: {st_exp}")
            self.assertFalse(st_exp["hud_visible"], f"Watchdog failed to hide HUD: {st_exp}")
            self.assertEqual(restored, [66666])

            # Standalone heartbeat when completely idle must NEVER pop up the HUD
            gui_overlay.heartbeat()
            time.sleep(0.10)
            self.assertFalse(gui_overlay.status()["hud_visible"])

    def test_macro_task_friendly_app_and_prefs_persistence(self):
        self.assertEqual(gui_overlay.friendly_app_label("chrome.exe", lang="zh"), "操作 Chrome")
        self.assertEqual(gui_overlay.friendly_app_label("Weixin.exe", lang="zh"), "操作微信")
        self.assertEqual(gui_overlay.friendly_app_label("Taskmgr.exe", lang="zh"), "操作任务管理器")
        self.assertEqual(gui_overlay.friendly_app_label("chrome.exe", lang="en"), "Chrome")
        self.assertEqual(gui_overlay.friendly_app_label("Weixin.exe", lang="en"), "WeChat")
        self.assertEqual(gui_overlay.friendly_app_label("Taskmgr.exe", lang="en"), "Task Manager")
        self.assertEqual(gui_overlay.friendly_app_label("python.exe"), "")

        # Verify OS-language auto-detection override (WINDOWS_GUI_LANG) for HUD & tray
        orig_lang = os.environ.get("WINDOWS_GUI_LANG")
        try:
            os.environ["WINDOWS_GUI_LANG"] = "en"
            self.assertEqual(gui_overlay.detect_ui_lang(), "en")
            self.assertEqual(gui_overlay.default_preview_label(), "HUD Preview")
            im_en = gui_overlay.render_pill_image("active", "Chrome", cancel_mode="esc")
            self.assertGreater(im_en.width, 120)
            tr_en = gui_tray.get_tray_strings()
            self.assertEqual(tr_en["stop_submenu"], "Stop Desktop Control")
            self.assertEqual(tr_en["esc_single"], "Single Esc")
            self.assertEqual(tr_en["esc_double"], "Double Esc")
            self.assertEqual(tr_en["esc_off"], "None")

            os.environ["WINDOWS_GUI_LANG"] = "zh"
            self.assertEqual(gui_overlay.detect_ui_lang(), "zh")
            self.assertEqual(gui_overlay.default_preview_label(), "HUD 预览测试")
            tr_zh = gui_tray.get_tray_strings()
            self.assertEqual(tr_zh["stop_submenu"], "停止电脑操控")
            self.assertEqual(tr_zh["esc_single"], "单击 ESC")
            self.assertEqual(tr_zh["esc_double"], "双击 ESC")
            self.assertEqual(tr_zh["esc_off"], "无")
        finally:
            if orig_lang is None:
                os.environ.pop("WINDOWS_GUI_LANG", None)
            else:
                os.environ["WINDOWS_GUI_LANG"] = orig_lang

        st = mcp_server.gui_control(action="set_task", task="新建 GitHub 仓库")
        self.assertEqual(st["task"], "新建 GitHub 仓库")
        self.assertEqual(gui_overlay.current_task(), "新建 GitHub 仓库")
        st_clr = mcp_server.gui_control(action="set_task", task="")
        self.assertIsNone(st_clr["task_explicit"])

        # Persist settings into isolated temp preferences.json and verify a fresh manager loads them
        cfg = mcp_server.gui_control(
            action="configure",
            cancel_mode="double_esc",
            mouse_override=True,
            smooth_cursor=False,
            restore_focus=False,
        )
        self.assertFalse(cfg["smooth_cursor"])
        self.assertFalse(cfg["restore_focus"])
        pref_file = gui_overlay.preferences_path()
        self.assertTrue(pref_file.is_file())

        fresh = gui_overlay.SafetyOverlayManager()
        self.assertEqual(fresh.cancel_mode, "double_esc")
        self.assertTrue(fresh.mouse_override)
        self.assertFalse(fresh.smooth_cursor)
        self.assertFalse(fresh.restore_focus)

    def test_smooth_cursor_glide_and_cancel_abort(self):
        from unittest import mock

        moved: list[tuple[int, int]] = []
        with mock.patch.object(win32_input, "get_cursor_pos", return_value=(100, 100)), mock.patch.object(
            win32_input, "_move_pointer_abs", side_effect=lambda x, y: moved.append((x, y))
        ):
            # Tiny hop (<24px) must skip multi-step animation and jump directly (1 step)
            r_small = win32_input.mouse_glide_to(110, 108, duration_ms=80)
            self.assertEqual(r_small["steps"], 1)
            self.assertEqual(moved, [(110, 108)])

            # Long hop glides smoothly (~200ms) + settles on target before click
            moved.clear()
            t0 = time.perf_counter()
            r_long = win32_input.mouse_glide_to(900, 500, duration_ms=200, settle_ms=80)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertGreaterEqual(r_long["steps"], 10)
            self.assertEqual(r_long["settle_ms"], 80)
            self.assertEqual(moved[-1], (900, 500))
            self.assertGreaterEqual(elapsed_ms, 220.0)

            # Cancel callback mid-glide aborts immediately before reaching target
            calls = {"n": 0}

            def abort_on_second():
                calls["n"] += 1
                if calls["n"] >= 2:
                    raise gui_overlay.UserCancelledError({"ok": False, "error_code": "USER_CANCELLED_ESC"})

            with self.assertRaises(gui_overlay.UserCancelledError):
                win32_input.mouse_glide_to(900, 700, duration_ms=200, settle_ms=200, cancel_check=abort_on_second)

            # Cancel callback during settle pause also aborts before click lands
            settle_trigger = {"done_glide": False}

            def abort_in_settle():
                if settle_trigger["done_glide"]:
                    raise gui_overlay.UserCancelledError({"ok": False, "error_code": "USER_CANCELLED_ESC"})

            def track_move(x, y):
                moved.append((x, y))
                if (x, y) == (900, 700):
                    settle_trigger["done_glide"] = True

            with mock.patch.object(win32_input, "_move_pointer_abs", side_effect=track_move):
                with self.assertRaises(gui_overlay.UserCancelledError):
                    win32_input.mouse_glide_to(900, 700, duration_ms=100, settle_ms=200, cancel_check=abort_in_settle)

    def test_auto_focus_restore_and_guards(self):
        from unittest import mock

        restored: list[int] = []
        gui_overlay.register_focus_restorer(lambda hwnd: restored.append(hwnd) or True)
        gui_overlay.configure(hud_enabled=False, cancel_mode="off", restore_focus=True, idle_hide_ms=500, persist=False)

        fg_state = {"hwnd": 12345}

        with mock.patch.object(gui_overlay.user32, "GetForegroundWindow", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(gui_overlay.user32, "IsWindow", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsWindowVisible", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsIconic", return_value=0), \
            mock.patch.object(win32_input, "ms_since_last_real_user_input", return_value=None):

            # 1. Normal mutating operation -> target app becomes foreground -> idle grace restores original HWND
            with gui_overlay.operation("test_op", mutating=True, show_hud=False):
                fg_state["hwnd"] = 99999
            time.sleep(0.75)
            self.assertEqual(restored, [12345], f"Expected focus restore to 12345, got {restored}")

            # 2. Suppressed operation (e.g. standalone launch/focus) must NOT restore focus
            restored.clear()
            fg_state["hwnd"] = 22222
            with gui_overlay.operation("launch_op", mutating=True, show_hud=False, suppress_focus_restore=True):
                fg_state["hwnd"] = 88888
            time.sleep(0.75)
            self.assertEqual(restored, [])

            # 3. User Esc cancel must NEVER yank focus back
            restored.clear()
            fg_state["hwnd"] = 33333
            with gui_overlay.operation("cancel_op", mutating=True, show_hud=False):
                fg_state["hwnd"] = 77777
                gui_overlay.trigger_cancel("esc", release_inputs=False)
            time.sleep(0.75)
            self.assertEqual(restored, [])
            gui_overlay.resume(force=True)

            # 4. Immediate explicit restore (gui_batch restore_focus=True)
            restored.clear()
            fg_state["hwnd"] = 44444
            with gui_overlay.operation("batch_op", mutating=True, show_hud=False):
                fg_state["hwnd"] = 66666
            ok_now = gui_overlay.restore_origin_focus_now()
            self.assertTrue(ok_now)
            self.assertEqual(restored, [44444])

    def test_redacted_audit_log_rotation_and_batch_entry(self):
        from unittest import mock

        # Privacy redaction check: raw passwords, clipboard text, and URL tokens must never leak
        summary = gui_audit.redact_summary(
            "gui_smart_input",
            {
                "action": "fill",
                "text": "MySuperSecretPassword123!",
                "html": "<p>Confidential</p>",
                "url": "https://example.com/auth?token=SECRET_TOKEN_XYZ",
                "x": 320,
                "y": 480,
                "press_enter": True,
            },
        )
        self.assertNotIn("MySuperSecretPassword123", summary)
        self.assertNotIn("Confidential", summary)
        self.assertNotIn("SECRET_TOKEN_XYZ", summary)
        self.assertIn("text_len=25", summary)
        self.assertIn("html_len=19", summary)
        self.assertIn("url=https://example.com/auth", summary)
        self.assertIn("xy=(320,480)", summary)

        # End-to-end gui_batch writes ONE redacted audit record with macro task label
        gui_audit.clear()
        gui_overlay.configure(hud_enabled=False, cancel_mode="off", persist=False)
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None):
            res = mcp_server.gui_batch(
                task="审计回归任务",
                restore_focus=False,
                steps=[{"action": "wait", "ms": 20}, {"action": "wait", "ms": 20}],
            )
            obj = json.loads(res[0].text)
            self.assertTrue(obj["ok"])

        log_res = mcp_server.gui_control(action="audit_log", limit=10)
        self.assertTrue(log_res["ok"])
        self.assertEqual(log_res["count"], 1)
        entry = log_res["entries"][0]
        self.assertEqual(entry["tool"], "gui_batch")
        self.assertEqual(entry["task"], "审计回归任务")
        self.assertTrue(entry["ok"])
        self.assertIn("steps=2", entry["summary"])

        # Rotation verification
        orig_max = gui_audit._MAX_BYTES
        try:
            gui_audit._MAX_BYTES = 150
            for i in range(4):
                gui_audit.record_action(tool=f"t_{i}", summary="x" * 60, ok=True)
            bak = gui_audit.audit_log_path().with_suffix(".1.jsonl")
            self.assertTrue(bak.is_file(), "Audit log did not rotate into audit.1.jsonl")
        finally:
            gui_audit._MAX_BYTES = orig_max

    def test_tray_icon_rendering_hicon_and_menu_commands(self):
        logo = PLUGIN_ROOT / "assets" / "logo.png"
        img_on = gui_tray._build_icon_image(logo if logo.is_file() else None, disabled=False, size=32)
        img_off = gui_tray._build_icon_image(logo if logo.is_file() else None, disabled=True, size=32)
        self.assertEqual(img_on.size, (32, 32))
        self.assertEqual(img_off.size, (32, 32))
        self.assertNotEqual(img_on.tobytes(), img_off.tobytes())

        hicon = gui_tray.pil_to_hicon(img_on)
        self.assertTrue(hicon != 0, "pil_to_hicon returned NULL handle")
        self.assertTrue(bool(gui_tray.user32.DestroyIcon(hicon)))

        mgr = gui_tray.TrayIconManager()
        mgr._handle_menu_cmd(gui_tray.ID_TOGGLE_ENABLED)
        self.assertTrue(gui_overlay.is_paused())
        self.assertEqual(gui_overlay.status()["pause_reason"], "manual_pause")

        mgr._handle_menu_cmd(gui_tray.ID_TOGGLE_ENABLED)
        self.assertFalse(gui_overlay.is_paused())

        mgr._handle_menu_cmd(gui_tray.ID_TOGGLE_MOUSE_OVR)
        self.assertTrue(gui_overlay.status()["mouse_override"])
        mgr._handle_menu_cmd(gui_tray.ID_ESC_DOUBLE)
        self.assertEqual(gui_overlay.status()["cancel_mode"], "double_esc")
        mgr._handle_menu_cmd(gui_tray.ID_ESC_OFF)
        self.assertEqual(gui_overlay.status()["cancel_mode"], "off")
        mgr._handle_menu_cmd(gui_tray.ID_ESC_SINGLE)
        self.assertEqual(gui_overlay.status()["cancel_mode"], "esc")

    def test_antigravity_plugin_schema_and_plugin_data(self):
        """Verify strict compliance with https://antigravity.google/schemas/v1/plugin.json and PLUGIN_DATA."""
        manifest_path = PLUGIN_ROOT / "plugin.json"
        self.assertTrue(manifest_path.is_file(), "plugin.json missing")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        allowed_keys = {
            "$schema", "name", "displayName", "description", "version", "disabled",
            "logo", "suggestedPrompts", "skills", "author", "homepage",
            "repository", "license", "keywords", "extensions",
        }
        unknown = set(manifest.keys()) - allowed_keys
        self.assertFalse(unknown, f"Unknown plugin.json keys rejected by schema: {unknown}")

        # Required & Marketplace fields
        self.assertRegex(manifest["name"], r"^[a-z0-9]+(-[a-z0-9]+)*$")
        for bad_prefix in ("antigravity", "gemini", "claude", "cursor"):
            self.assertFalse(manifest["name"].lower().startswith(bad_prefix))
            self.assertFalse(manifest.get("displayName", "").lower().startswith(bad_prefix))
        self.assertIsInstance(manifest.get("repository"), str)
        self.assertTrue(manifest["repository"].startswith("https://"))
        self.assertIsInstance(manifest.get("homepage"), str)
        self.assertTrue(manifest["homepage"].startswith("https://"))
        self.assertIsInstance(manifest.get("license"), str)
        self.assertTrue(manifest["license"])
        self.assertIsInstance(manifest.get("keywords"), list)
        self.assertTrue(all(isinstance(k, str) and k == k.lower() for k in manifest["keywords"]))
        self.assertLessEqual(len(manifest.get("description", "")), 200)
        prompts = manifest.get("suggestedPrompts", [])
        self.assertTrue(1 <= len(prompts) <= 3)

        # Logo exists, is square, and >= 128x128
        logo_path = PLUGIN_ROOT / manifest["logo"]
        self.assertTrue(logo_path.is_file(), f"Bundled logo missing: {logo_path}")
        with Image.open(logo_path) as im:
            self.assertEqual(im.width, im.height, "Plugin logo must be 1:1 square")
            self.assertGreaterEqual(im.width, 128, "Plugin logo must be >= 128x128")

        # SKILL.md frontmatter name matches folder and description is 1..1024 chars
        skill_md = PLUGIN_ROOT / "skills" / "windows-gui" / "SKILL.md"
        skill_txt = skill_md.read_text(encoding="utf-8")
        fm = re.match(r"^---\s*\n(.*?)\n---", skill_txt, re.S)
        self.assertIsNotNone(fm, "SKILL.md YAML frontmatter missing")
        fm_body = fm.group(1)
        self.assertRegex(fm_body, r"(?m)^name:\s*windows-gui\s*$")
        desc_m = re.search(r"(?m)^description:\s*>-\s*\n((?:  .*\n?)+)", fm_body)
        self.assertIsNotNone(desc_m, "SKILL.md folded description missing")
        desc_flat = " ".join(line.strip() for line in desc_m.group(1).strip().splitlines())
        self.assertTrue(1 <= len(desc_flat) <= 1024, f"SKILL.md description len={len(desc_flat)} > 1024")

        # mcp_config.json must not duplicate PLUGIN_ROOT / PLUGIN_DATA in env
        mcp_cfg = json.loads((PLUGIN_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        for srv_name, srv in mcp_cfg.get("mcpServers", {}).items():
            env_map = srv.get("env") or {}
            self.assertNotIn("PLUGIN_ROOT", env_map, f"{srv_name} must not duplicate PLUGIN_ROOT")
            self.assertNotIn("PLUGIN_DATA", env_map, f"{srv_name} must not duplicate PLUGIN_DATA")

        # PLUGIN_DATA redirection for read-only Marketplace installs
        with tempfile.TemporaryDirectory(prefix="agy_plugin_data_") as td:
            orig_pd = os.environ.get("PLUGIN_DATA")
            try:
                os.environ["PLUGIN_DATA"] = td
                resolved = desktop_scope.agent_desktop_state_dir(PLUGIN_ROOT)
                self.assertEqual(resolved.parent.resolve(), Path(td).resolve())
            finally:
                if orig_pd is None:
                    os.environ.pop("PLUGIN_DATA", None)
                else:
                    os.environ["PLUGIN_DATA"] = orig_pd


class TestGroup9V23FocusReturnAndOptimizations(unittest.TestCase):
    """Dual-slot focus return, suspend_task gap tracking, OCR batch click, click guard, child-tree launch & fast focus."""

    def setUp(self):
        self._tmp_home = tempfile.TemporaryDirectory(prefix="agy_gui_test_v23_")
        self._orig_home = os.environ.get("AGENT_DESKTOP_HOME")
        os.environ["AGENT_DESKTOP_HOME"] = self._tmp_home.name
        gui_overlay.shutdown()
        gui_overlay.resume(force=True)
        gui_overlay.end_task(restore_focus=False)
        gui_overlay.configure(
            hud_enabled=True,
            border_enabled=True,
            click_ripple=True,
            smooth_cursor=True,
            restore_focus=True,
            cancel_mode="esc",
            mouse_override=False,
            idle_hide_ms=500,
            session_watchdog_s=30.0,
            orphan_listener_timeout_s=1800.0,
            cancel_window_s=6.0,
            resume_cooldown_s=1.5,
            persist=False,
        )

    def tearDown(self):
        _reset_gui_overlay_defaults()
        if self._orig_home is None:
            os.environ.pop("AGENT_DESKTOP_HOME", None)
        else:
            os.environ["AGENT_DESKTOP_HOME"] = self._orig_home
        self._tmp_home.cleanup()

    def test_dual_slot_suspend_program_popup_vs_real_user_switch(self):
        from unittest import mock

        restored: list[int] = []
        gui_overlay.register_focus_restorer(lambda hwnd: restored.append(hwnd) or True)
        fg_state = {"hwnd": 55555}
        tick_state = {"sys": 50000, "now": 50000}
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(gui_overlay.user32, "GetForegroundWindow", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(gui_overlay.user32, "IsWindow", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsWindowVisible", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsIconic", return_value=0), \
            mock.patch.object(win32_input, "get_system_last_input_tick", side_effect=lambda: tick_state["sys"]), \
            mock.patch.object(win32_input, "get_tick_count", side_effect=lambda: tick_state["now"]), \
            mock.patch.object(win32_input, "_LAST_AI_INPUT_TICK", 0):

            # Turn 1: launch/operate and suspend into external wait gap (baseline sys_tick=50000)
            r1 = mcp_server.gui_batch(
                task="运行外部程序校准",
                suspend_task=True,
                handoff_mode="external",
                steps=[{"action": "wait", "ms": 15}],
            )
            o1 = json.loads(r1[0].text)
            self.assertTrue(o1["ok"] and o1.get("task_suspended"))
            self.assertEqual(o1.get("handoff_mode"), "external")
            self.assertEqual(restored, [], "suspend_task must NOT yank focus away")
            st_susp = gui_overlay.status()
            self.assertTrue(st_susp["big_task_active"])
            self.assertTrue(st_susp["task_suspended"])
            self.assertEqual(st_susp["initial_origin"]["window_id"], "w-55555")
            self.assertEqual(st_susp["current_origin"]["window_id"], "w-55555")
            self.assertTrue(gui_overlay.focus_session_path().is_file())

            # Wait past fade-out -> HUD hidden, Esc unhooked, gap listener armed
            time.sleep(0.45)
            st_gap = gui_overlay.status()
            self.assertFalse(st_gap["hud_visible"], f"HUD stayed visible during suspend: {st_gap}")
            self.assertFalse(st_gap["hooks_armed"], f"Esc stayed armed during suspend: {st_gap}")
            self.assertTrue(st_gap["gap_listener_armed"], f"Gap foreground listener not armed: {st_gap}")

            # Program-driven popup (NO new real physical input: sys still 50000) must NOT overwrite current_origin
            fg_state["hwnd"] = 77777
            tick_state["now"] = 50300
            updated_prog = gui_overlay.on_gap_foreground_event(77777, _force_real_input=None)
            self.assertFalse(updated_prog)
            self.assertEqual(gui_overlay.status()["current_origin"]["window_id"], "w-55555")

            # Real user manually switches to window 88888 during the gap (sys=60000, now=60050) -> current_origin updates!
            fg_state["hwnd"] = 88888
            tick_state["sys"] = 60000
            tick_state["now"] = 60050
            updated_user = gui_overlay.on_gap_foreground_event(88888, _force_real_input=None)
            self.assertTrue(updated_user)
            st_upd = gui_overlay.status()
            self.assertEqual(st_upd["initial_origin"]["window_id"], "w-55555")
            self.assertEqual(st_upd["current_origin"]["window_id"], "w-88888")

            # Program popup arriving 400ms AFTER user's switch with NO new user input (sys still 60000)
            # must NOT overwrite current_origin!
            fg_state["hwnd"] = 77777
            tick_state["now"] = 60400
            self.assertFalse(gui_overlay.on_gap_foreground_event(77777, _force_real_input=None))
            self.assertEqual(gui_overlay.status()["current_origin"]["window_id"], "w-88888")

            # AI resumes final step & ends big task (now=62000, >800ms since user's 60000 click) -> restores 88888!
            tick_state["now"] = 62000
            r2 = mcp_server.gui_batch(
                task="结束校准任务",
                end_task=True,
                steps=[{"action": "wait", "ms": 15}],
            )
            o2 = json.loads(r2[0].text)
            self.assertTrue(o2["ok"] and o2.get("session_ended") and o2.get("focus_restored"))
            self.assertEqual(o2.get("focus_restore_reason"), "current_origin")
            self.assertEqual(o2.get("restored_window_id"), "w-88888")
            self.assertEqual(restored, [88888])
            self.assertFalse(gui_overlay.focus_session_path().is_file())

    def test_return_priority_closed_fallback_minimized_and_anti_collision(self):
        from unittest import mock

        restored: list[int] = []
        gui_overlay.register_focus_restorer(lambda hwnd: restored.append(hwnd) or True)
        fg_state = {"hwnd": 55555}
        alive = {55555: True, 88888: True, 77777: True}
        iconic = {55555: False, 88888: False, 77777: False}

        with mock.patch.object(gui_overlay.user32, "GetForegroundWindow", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(gui_overlay.user32, "IsWindow", side_effect=lambda h: 1 if alive.get(int(h), False) else 0), \
            mock.patch.object(gui_overlay.user32, "IsWindowVisible", side_effect=lambda h: 1 if alive.get(int(h), False) else 0), \
            mock.patch.object(gui_overlay.user32, "IsIconic", side_effect=lambda h: 1 if iconic.get(int(h), False) else 0):

            # Case A: current_origin closed -> fall back cleanly to initial_origin (55555)
            with mock.patch.object(win32_input, "ms_since_last_real_user_input", return_value=None):
                gui_overlay.start_task(task="Fallback 测试")
                gui_overlay.suspend_task(handoff_mode="external")
                gui_overlay.on_gap_foreground_event(88888, _force_real_input=True)
                alive[88888] = False
                fg_state["hwnd"] = 77777
                res_a = mcp_server.gui_control(action="end_task")
                self.assertTrue(res_a["focus_restored"])
                self.assertEqual(res_a["focus_restore_reason"], "fallback_initial_origin")
                self.assertEqual(restored, [55555])

            # Case B: current_origin minimized by user -> respect user, do NOT pop up or fall back!
            restored.clear()
            alive[88888] = True
            iconic[88888] = True
            fg_state["hwnd"] = 55555
            with mock.patch.object(win32_input, "ms_since_last_real_user_input", return_value=None):
                gui_overlay.start_task(task="Minimized 测试")
                gui_overlay.suspend_task(handoff_mode="external")
                iconic[88888] = False
                gui_overlay.on_gap_foreground_event(88888, _force_real_input=True)
                iconic[88888] = True
                fg_state["hwnd"] = 77777
                res_b = mcp_server.gui_control(action="end_task")
                self.assertFalse(res_b["focus_restored"])
                self.assertEqual(res_b["focus_restore_reason"], "user_minimized")
                self.assertEqual(restored, [])

            # Case C: current_origin already foreground -> no-op
            restored.clear()
            iconic[88888] = False
            fg_state["hwnd"] = 55555
            with mock.patch.object(win32_input, "ms_since_last_real_user_input", return_value=None):
                gui_overlay.start_task(task="AlreadyFG 测试")
                res_c = mcp_server.gui_control(action="end_task")
                self.assertFalse(res_c["focus_restored"])
                self.assertEqual(res_c["focus_restore_reason"], "already_foreground")
                self.assertEqual(restored, [])

            # Case D: Pre-return anti-collision -> user actively typing (<800ms) yields focus restore
            restored.clear()
            fg_state["hwnd"] = 55555
            gui_overlay.start_task(task="AntiCollision 测试")
            fg_state["hwnd"] = 77777
            with mock.patch.object(win32_input, "ms_since_last_real_user_input", return_value=220):
                res_d = mcp_server.gui_control(action="end_task")
                self.assertFalse(res_d["focus_restored"])
                self.assertEqual(res_d["focus_restore_reason"], "user_actively_typing")
                self.assertEqual(restored, [])

    def test_handoff_mode_user_assist_ignores_task_window_clicks(self):
        from unittest import mock

        restored: list[int] = []
        gui_overlay.register_focus_restorer(lambda hwnd: restored.append(hwnd) or True)
        fg_state = {"hwnd": 55555}
        with mock.patch.object(gui_overlay.user32, "GetForegroundWindow", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(gui_overlay.user32, "IsWindow", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsWindowVisible", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsIconic", return_value=0), \
            mock.patch.object(win32_input, "ms_since_last_real_user_input", return_value=None):

            gui_overlay.start_task(task="等待用户登录")
            gui_overlay.register_task_window("w-77777")
            mcp_server.gui_control(action="suspend_task", handoff_mode="user_assist")

            # Clicking the registered AI task window during user_assist must NOT overwrite origin
            self.assertFalse(gui_overlay.on_gap_foreground_event(77777, _force_real_input=True))
            self.assertEqual(gui_overlay.status()["current_origin"]["window_id"], "w-55555")

            # Switching to an unrelated window (e.g., notes/chat) DOES update current_origin
            self.assertTrue(gui_overlay.on_gap_foreground_event(99999, _force_real_input=True))
            self.assertEqual(gui_overlay.status()["current_origin"]["window_id"], "w-99999")

            fg_state["hwnd"] = 77777
            res = mcp_server.gui_control(action="end_task")
            self.assertTrue(res["focus_restored"])
            self.assertEqual(restored, [99999])

    def test_snapshot_persistence_reboot_invalidation_hot_reload_and_orphan_timeout(self):
        from unittest import mock

        with mock.patch.object(gui_overlay.user32, "GetForegroundWindow", return_value=55555), \
            mock.patch.object(gui_overlay.user32, "IsWindow", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsWindowVisible", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsIconic", return_value=0):

            gui_overlay.start_task(task="热重载保持测试")
            gui_overlay.suspend_task(handoff_mode="external")
            gui_overlay.on_gap_foreground_event(88888, _force_real_input=True)

            # Export -> fresh manager -> import preserves dual-slot archive cleanly (gui_recover hot-reload)
            exported = gui_overlay.export_session_state()
            self.assertTrue(exported["big_task_active"])
            fresh = gui_overlay.SafetyOverlayManager()
            try:
                self.assertTrue(fresh.import_session_state(exported))
                st_f = fresh.status()
                self.assertTrue(st_f["big_task_active"] and st_f["task_suspended"])
                self.assertEqual(st_f["initial_origin"]["window_id"], "w-55555")
                self.assertEqual(st_f["current_origin"]["window_id"], "w-88888")
            finally:
                fresh.shutdown()

            # Reboot invalidation: snapshot from previous boot epoch must be discarded automatically
            snap_path = gui_overlay.focus_session_path()
            self.assertTrue(snap_path.is_file())
            stale_data = json.loads(snap_path.read_text(encoding="utf-8"))
            stale_data["boot_epoch"] = 1000.0
            snap_path.write_text(json.dumps(stale_data), encoding="utf-8")
            after_reboot = gui_overlay.SafetyOverlayManager()
            try:
                self.assertFalse(after_reboot.is_big_task_active())
                self.assertFalse(snap_path.is_file(), "Stale pre-reboot snapshot should be removed")
            finally:
                after_reboot.shutdown()

            # Orphan listener timeout: heartbeat keeps alive; total silence detaches cleanly without focus steal
            restored: list[int] = []
            gui_overlay.register_focus_restorer(lambda hwnd: restored.append(hwnd) or True)
            gui_overlay.configure(orphan_listener_timeout_s=1.0, persist=False)
            gui_overlay.start_task(task="孤儿监听清理测试")
            gui_overlay.suspend_task(handoff_mode="external")
            time.sleep(0.55)
            gui_overlay.heartbeat()  # read-only heartbeat extends lifetime
            time.sleep(0.55)
            self.assertTrue(gui_overlay.is_big_task_active(), "heartbeat must keep suspended big task alive")
            time.sleep(1.15)  # now exceed 1.0s silence -> orphan cleanup detaches cleanly
            st_clean = gui_overlay.status()
            self.assertFalse(st_clean["big_task_active"], f"Orphan timeout failed to clean up: {st_clean}")
            self.assertFalse(st_clean["gap_listener_armed"])
            self.assertEqual(restored, [], "Orphan cleanup must NOT yank focus unexpectedly")

    def test_batch_ocr_click_wait_ocr_click_and_screenshot_scope(self):
        from unittest import mock

        clicked_calls: list[dict] = []
        shot_calls: list[dict] = []

        def fake_ocr_find(query, **kwargs):
            return {
                "ok": True,
                "query": query,
                "matches": [{"text": query, "screen_center": [400, 300], "screen_bounds": [360, 285, 80, 30]}],
            }

        def fake_wait_impl(**kwargs):
            return {
                "ok": True,
                "condition": "ocr_appear",
                "query": kwargs.get("ocr_appear"),
                "match": {"text": kwargs.get("ocr_appear"), "screen_center": [500, 350]},
                "matches": [{"text": kwargs.get("ocr_appear"), "screen_center": [500, 350]}],
                "elapsed_ms": 42.0,
            }

        def fake_mouse_click(**kwargs):
            clicked_calls.append(dict(kwargs))
            return {"ok": True, "activated_window_id": "w-42424"}

        def fake_capture_bytes(**kwargs):
            shot_calls.append(dict(kwargs))
            return {"ok": True, "capture_engine": "win32_gdi_window", "window_id": kwargs.get("window_id")}, b"\xff\xd8\xff\xd9"

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "gui_ocr_find", side_effect=fake_ocr_find), \
            mock.patch.object(mcp_server, "_gui_wait_impl", side_effect=fake_wait_impl), \
            mock.patch.object(mcp_server, "gui_mouse_click", side_effect=fake_mouse_click), \
            mock.patch.object(mcp_server, "_capture_screenshot_bytes", side_effect=fake_capture_bytes):

            # Auto screenshot_scope should infer w-42424 from ocr_click/wait_ocr_click!
            r_auto = mcp_server.gui_batch(
                task="截图自动裁剪测试",
                steps=[
                    {"action": "ocr_click", "query": "保存设置", "offset_x": 10, "offset_y": -5},
                    {"action": "wait_ocr_click", "query": "开始测试", "timeout_ms": 5000},
                ],
                screenshot_after=True,
                screenshot_grid=True,
                screenshot_scope="auto",
                restore_focus=False,
            )
            o_auto = json.loads(r_auto[0].text)
            self.assertTrue(o_auto["ok"])
            self.assertEqual(clicked_calls[0]["x"], 410)
            self.assertEqual(clicked_calls[0]["y"], 295)
            self.assertEqual(clicked_calls[1]["x"], 500)
            self.assertEqual(clicked_calls[1]["y"], 350)
            self.assertEqual(shot_calls[0]["window_id"], "w-42424")
            self.assertFalse(shot_calls[0]["screen"])
            self.assertTrue(shot_calls[0]["grid"])

            # screenshot_scope="screen" must force full-screen capture
            r_scr = mcp_server.gui_batch(
                task="全屏截图测试",
                steps=[{"action": "ocr_click", "query": "继续"}],
                screenshot_after=True,
                screenshot_scope="screen",
                restore_focus=False,
            )
            self.assertTrue(json.loads(r_scr[0].text)["ok"])
            self.assertIsNone(shot_calls[1]["window_id"])
            self.assertTrue(shot_calls[1]["screen"])

    def test_click_activation_guard_child_tree_launch_fast_focus_and_input_ticks(self):
        from unittest import mock

        # 1. Click-target activation guard: activates inactive normal window, skips popup/shell
        with mock.patch.object(desktop_scope, "window_from_point", return_value=2001), \
            mock.patch.object(desktop_scope, "is_popup_or_menu_hwnd", return_value=False), \
            mock.patch.object(desktop_scope, "normalize_top_level_hwnd", return_value=2000), \
            mock.patch.object(desktop_scope, "is_shell_or_transient_hwnd", return_value=False), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=1000), \
            mock.patch.object(desktop_scope, "force_focus_window", return_value=True) as mock_ff:
            act = desktop_scope.activate_window_under_point(300, 300)
            self.assertTrue(act["activated"])
            self.assertEqual(act["window_id"], "w-2000")
            mock_ff.assert_called_once_with("w-2000")

        with mock.patch.object(desktop_scope, "window_from_point", return_value=3001), \
            mock.patch.object(desktop_scope, "is_popup_or_menu_hwnd", return_value=True), \
            mock.patch.object(desktop_scope, "force_focus_window") as mock_ff_popup:
            act_pop = desktop_scope.activate_window_under_point(300, 300)
            self.assertFalse(act_pop["activated"])
            self.assertEqual(act_pop["reason"], "popup_or_menu")
            mock_ff_popup.assert_not_called()

        # 2. Child-process-tree discovery in gui_window_action(action="launch")
        poll_calls = {"n": 0}

        def fake_list_live(app=None):
            poll_calls["n"] += 1
            if app is None and poll_calls["n"] >= 4:
                return True, [{"id": "w-90909", "pid": 4444, "app": "ChildApp", "title": "Child Window", "is_focused": True}], None
            return True, [], None

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_list_live_windows", side_effect=fake_list_live), \
            mock.patch.object(mcp_server, "_launch_app_process", return_value=(3333, r"C:\Apps\Launcher.exe", "direct_exe")), \
            mock.patch.object(desktop_scope, "descendant_pids", return_value={3333, 4444}):
            launch_res = mcp_server.gui_window_action(action="launch", app=r"C:\Apps\Launcher.exe", wait_ms=2000)
            self.assertTrue(launch_res["ok"])
            self.assertEqual(launch_res["window_id"], "w-90909")
            self.assertEqual(launch_res["child_pids"], [4444])

        # 3. Fast focus without noisy nested failed driver_result
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_window", return_value={"id": "w-77777", "pid": 123, "app": "Demo"}), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=11111), \
            mock.patch.object(desktop_scope, "force_focus_window", return_value=True), \
            mock.patch.object(mcp_server, "_driver") as mock_drv:
            foc_res = mcp_server.gui_window_action(action="focus", window_id="w-77777")
            self.assertTrue(foc_res["ok"])
            self.assertEqual(foc_res["method"], "win32_force_focus")
            self.assertNotIn("driver_result", foc_res)
            mock_drv.assert_not_called()

        # 4. AI-injected vs real physical user input differentiation
        with mock.patch.object(win32_input, "get_tick_count", return_value=50000), \
            mock.patch.object(win32_input, "get_system_last_input_tick", return_value=50010):
            win32_input.mark_ai_input()
            self.assertFalse(win32_input.has_real_user_input_since(49000, ai_grace_ms=120)[0])
        with mock.patch.object(win32_input, "get_tick_count", return_value=50800), \
            mock.patch.object(win32_input, "get_system_last_input_tick", return_value=50600):
            self.assertTrue(win32_input.has_real_user_input_since(49000, ai_grace_ms=120)[0])
            self.assertEqual(win32_input.ms_since_last_real_user_input(since_tick=49000, ai_grace_ms=120), 200)


class TestGroup10V24R1MultiSessionLeaseAndGlobalState(unittest.TestCase):
    """Round 1 (v2.4.0-r1): Multi-session Desktop Lease, per-session focus isolation, and 1-call global overview."""

    def setUp(self):
        self._tmp_home = tempfile.TemporaryDirectory(prefix="agy_gui_test_v24r1_")
        self._orig_home = os.environ.get("AGENT_DESKTOP_HOME")
        os.environ["AGENT_DESKTOP_HOME"] = self._tmp_home.name
        gui_overlay.shutdown()
        gui_overlay.resume(force=True)
        gui_overlay.trigger_cancel("esc", release_inputs=False)
        gui_overlay.resume(force=True)
        gui_audit.clear()
        gui_overlay.configure(
            hud_enabled=False,
            border_enabled=False,
            click_ripple=False,
            smooth_cursor=False,
            restore_focus=True,
            cancel_mode="esc",
            mouse_override=False,
            idle_hide_ms=500,
            session_watchdog_s=30.0,
            orphan_listener_timeout_s=1800.0,
            cancel_window_s=6.0,
            resume_cooldown_s=1.5,
            lease_wait_ms=4000,
            lease_ttl_s=35.0,
            persist=False,
        )

    def tearDown(self):
        _reset_gui_overlay_defaults()
        if self._orig_home is None:
            os.environ.pop("AGENT_DESKTOP_HOME", None)
        else:
            os.environ["AGENT_DESKTOP_HOME"] = self._orig_home
        self._tmp_home.cleanup()

    def test_readonly_concurrency_during_active_mutating_batch(self):
        from unittest import mock

        batch_out: dict[str, Any] = {}
        started = threading.Event()

        def run_a():
            started.set()
            res = mcp_server.gui_batch(
                session_id="conv-a",
                task="长耗时桌面任务",
                steps=[{"action": "wait", "ms": 450}],
                restore_focus=False,
            )
            batch_out["res"] = json.loads(res[0].text)

        fake_wins = [{"id": "w-11111", "app": "Notepad", "title": "Note", "pid": 1001, "minimized": False}]
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, fake_wins, None)), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=11111), \
            mock.patch.object(desktop_scope, "normalize_top_level_hwnd", return_value=11111):
            t_a = threading.Thread(target=run_a, daemon=True)
            t_a.start()
            started.wait(timeout=1.0)
            time.sleep(0.08)

            # Session B read-only overview must NOT block behind Session A's 450ms batch!
            t0 = time.perf_counter()
            ov = mcp_server.gui_list_windows(session_id="conv-b", include_context=True, include_cdp=False)
            ro_ms = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(ov["ok"])
            self.assertLess(ro_ms, 220.0, f"Read-only gui_list_windows blocked behind mutating batch ({ro_ms:.1f}ms)")
            self.assertFalse(ov["lease"]["available"])
            self.assertEqual(ov["lease"]["holder_session_id"], "conv-a")
            self.assertEqual(ov["lease"]["holder_task"], "长耗时桌面任务")
            t_a.join(timeout=2.0)
            self.assertTrue(batch_out["res"]["ok"])
            self.assertEqual(batch_out["res"]["session_id"], "conv-a")

    def test_mutating_lease_busy_fifo_handoff_and_zero_flicker_focus(self):
        from unittest import mock

        restored: list[int] = []
        gui_overlay.register_focus_restorer(lambda hwnd: restored.append(hwnd) or True)
        fg_state = {"hwnd": 55555}

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(desktop_scope, "window_pid", return_value=0), \
            mock.patch.object(gui_overlay.user32, "GetForegroundWindow", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(gui_overlay.user32, "IsWindow", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsWindowVisible", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsIconic", return_value=0), \
            mock.patch.object(win32_input, "ms_since_last_real_user_input", return_value=None):

            # Subcase A: Held multi-turn session rejects contending session with DESKTOP_BUSY after short wait
            st_a = mcp_server.gui_control(action="start_task", session_id="conv-a", task="微信发消息")
            self.assertTrue(st_a["ok"] and st_a["session_active"])
            r_busy = mcp_server.gui_batch(
                session_id="conv-b",
                task="浏览器填表",
                lease_wait_ms=100,
                steps=[{"action": "wait", "ms": 10}],
            )
            o_busy = json.loads(r_busy[0].text)
            self.assertFalse(o_busy["ok"])
            self.assertEqual(o_busy["error_code"], "DESKTOP_BUSY")
            self.assertTrue(o_busy["desktop_busy"] and o_busy["retryable"])
            self.assertEqual(o_busy["holder_session_id"], "conv-a")
            self.assertEqual(o_busy["holder_task"], "微信发消息")
            # Audit log records session_id & DESKTOP_BUSY
            aud = mcp_server.gui_control(action="audit_log", limit=5)
            self.assertTrue(any(e.get("session_id") == "conv-b" and e.get("error_code") == "DESKTOP_BUSY" for e in aud["entries"]))
            mcp_server.gui_control(action="end_task", session_id="conv-a", restore_focus=False)

            # Subcase B: Queued handoff skips intermediate focus flash & restores user's original 55555 ONCE at end!
            restored.clear()
            fg_state["hwnd"] = 55555  # user is in Editor
            out_a: dict[str, Any] = {}
            out_b: dict[str, Any] = {}

            def run_session_a():
                res = mcp_server.gui_batch(
                    session_id="conv-a",
                    task="任务A",
                    end_task=True,
                    steps=[{"action": "wait", "ms": 260}],
                )
                out_a["res"] = json.loads(res[0].text)

            def run_session_b():
                res = mcp_server.gui_batch(
                    session_id="conv-b",
                    task="任务B",
                    lease_wait_ms=2500,
                    end_task=True,
                    steps=[{"action": "wait", "ms": 60}],
                )
                out_b["res"] = json.loads(res[0].text)

            ta = threading.Thread(target=run_session_a, daemon=True)
            tb = threading.Thread(target=run_session_b, daemon=True)
            ta.start()
            time.sleep(0.06)
            fg_state["hwnd"] = 77777  # Session A moved focus to Notepad
            tb.start()
            ta.join(timeout=3.0)
            tb.join(timeout=3.0)

            self.assertTrue(out_a["res"]["ok"])
            self.assertFalse(out_a["res"]["focus_restored"], "Handoff must NOT flash focus back between A and B")
            self.assertEqual(out_a["res"]["focus_restore_reason"], "handed_off_to_queued_session")
            self.assertTrue(out_b["res"]["ok"])
            self.assertTrue(out_b["res"]["focus_restored"])
            self.assertEqual(out_b["res"]["restored_window_id"], "w-55555")
            self.assertEqual(restored, [55555], f"Expected single zero-flicker restore to 55555, got {restored}")

    def test_suspend_releases_lease_and_isolates_per_session_archives(self):
        from unittest import mock

        restored: list[int] = []
        gui_overlay.register_focus_restorer(lambda hwnd: restored.append(hwnd) or True)
        fg_state = {"hwnd": 55555}

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(desktop_scope, "window_pid", return_value=0), \
            mock.patch.object(gui_overlay.user32, "GetForegroundWindow", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(gui_overlay.user32, "IsWindow", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsWindowVisible", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsIconic", return_value=0), \
            mock.patch.object(win32_input, "ms_since_last_real_user_input", return_value=None), \
            mock.patch.object(win32_input, "has_real_user_input_since", return_value=(False, 0, 0)):
            mcp_server.gui_control(action="start_task", session_id="conv-a", task="外部安装器")
            susp_a = mcp_server.gui_control(action="suspend_task", session_id="conv-a", handoff_mode="external")
            self.assertTrue(susp_a["task_suspended"] and susp_a["lease_released"])
            self.assertTrue(susp_a["lease"]["available"])

            # Session B takes over immediately from 66666 while A stays suspended
            fg_state["hwnd"] = 66666
            mcp_server.gui_control(action="start_task", session_id="conv-b", task="浏览器查资料", lease_wait_ms=0)
            # While B holds lease, foreground events must NOT overwrite A's suspended archive!
            fg_state["hwnd"] = 77777
            self.assertFalse(gui_overlay.on_gap_foreground_event(77777, _force_real_input=True))
            st_a_mid = mcp_server.gui_control(action="status", session_id="conv-a")
            self.assertEqual(st_a_mid["current_origin"]["window_id"], "w-55555")

            # Export -> fresh manager -> import preserves BOTH sessions cleanly!
            exported = gui_overlay.export_session_state()
            fresh = gui_overlay.SafetyOverlayManager()
            try:
                self.assertTrue(fresh.import_session_state(exported))
                self.assertEqual(fresh.status(session_id="conv-a")["current_origin"]["window_id"], "w-55555")
                self.assertEqual(fresh.status(session_id="conv-b")["current_origin"]["window_id"], "w-66666")
            finally:
                fresh.shutdown()

            # Session B finishes -> restores B's 66666 without harming A's suspended archive
            end_b = mcp_server.gui_control(action="end_task", session_id="conv-b")
            self.assertTrue(end_b["focus_restored"])
            self.assertEqual(end_b["restored_window_id"], "w-66666")
            self.assertTrue(gui_overlay.focus_session_path().is_file(), "A's persisted snapshot must remain intact")
            self.assertTrue(gui_overlay.is_big_task_active(session_id="conv-a"))

            # Session A finishes -> restores A's 55555 and removes snapshot cleanly
            fg_state["hwnd"] = 77777
            end_a = mcp_server.gui_control(action="end_task", session_id="conv-a")
            self.assertTrue(end_a["focus_restored"])
            self.assertEqual(end_a["restored_window_id"], "w-55555")
            self.assertEqual(restored, [66666, 55555])
            self.assertFalse(gui_overlay.focus_session_path().is_file())

    def test_lease_ttl_expiry_heartbeat_isolation_esc_aborts_waiters_and_release(self):
        from unittest import mock

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None):
            # 1. Non-holder heartbeat must NOT renew holder's expiring lease; expired lease auto-reclaims!
            gui_overlay.configure(lease_ttl_s=0.5, session_watchdog_s=5.0, restore_focus=False, persist=False)
            st_a = mcp_server.gui_control(action="start_task", session_id="conv-a", task="卡死会话")
            self.assertEqual(st_a["lease"]["holder_session_id"], "conv-a")
            time.sleep(0.25)
            gui_overlay.heartbeat(session_id="conv-b")  # must NOT touch conv-a's lease
            time.sleep(0.32)
            st_b = mcp_server.gui_control(action="start_task", session_id="conv-b", task="新会话接管", lease_wait_ms=100)
            self.assertTrue(st_b["ok"])
            self.assertEqual(st_b["lease"]["holder_session_id"], "conv-b")

            # Explicit release_lease frees desktop immediately
            rel = mcp_server.gui_control(action="release_lease", session_id="conv-b")
            self.assertTrue(rel["ok"] and rel["released"] and rel["lease"]["available"])

            # 2. Physical Esc wakes & aborts BOTH active holder and queued waiter in <200ms (no sneak-in!)
            gui_overlay.configure(lease_ttl_s=35.0, cancel_window_s=2.0, persist=False)
            res_holder: dict[str, Any] = {}
            res_waiter: dict[str, Any] = {}

            def run_holder():
                r = mcp_server.gui_batch(
                    session_id="conv-hold",
                    task="长动作",
                    steps=[{"action": "wait", "ms": 2000}],
                    restore_focus=False,
                )
                res_holder["out"] = json.loads(r[0].text)

            def run_waiter():
                r = mcp_server.gui_batch(
                    session_id="conv-wait",
                    task="排队动作",
                    lease_wait_ms=3000,
                    steps=[{"action": "wait", "ms": 20}],
                    restore_focus=False,
                )
                res_waiter["out"] = json.loads(r[0].text)

            th = threading.Thread(target=run_holder, daemon=True)
            tw = threading.Thread(target=run_waiter, daemon=True)
            th.start()
            time.sleep(0.08)
            tw.start()
            time.sleep(0.08)
            t_cancel = time.perf_counter()
            gui_overlay.trigger_cancel("esc", release_inputs=False)
            th.join(timeout=1.5)
            tw.join(timeout=1.5)
            abort_ms = (time.perf_counter() - t_cancel) * 1000.0

            self.assertLess(abort_ms, 300.0, f"Esc did not abort holder & queued waiter promptly ({abort_ms:.1f}ms)")
            self.assertEqual(res_holder["out"]["error_code"], "USER_CANCELLED_ESC")
            self.assertEqual(res_waiter["out"]["error_code"], "USER_CANCELLED_ESC")
            self.assertTrue(gui_overlay.status()["lease"]["available"])

    def test_global_desktop_state_overview_fast_cdp_probe_and_header_context(self):
        from unittest import mock

        # 1. Closed-port fast parallel probe completes in <300ms (vs ~1.8s sequential timeout)
        t0 = time.perf_counter()
        closed = cdp_bridge.discover(ports=[59991, 59992, 59993], timeout=0.06, fast_probe=True)
        probe_ms = (time.perf_counter() - t0) * 1000.0
        self.assertFalse(closed["ok"])
        self.assertFalse(closed["cdp_available"])
        self.assertLess(probe_ms, 400.0, f"Fast CDP probe took too long on closed ports: {probe_ms:.1f}ms")

        # 2. gui_list_windows(include_context=True) returns complete 1-call global overview & strips URL query secrets
        fake_wins = [
            {"id": "w-22222", "app": "chrome.exe", "title": "Docs - Chrome", "pid": 2002, "minimized": False},
            {"id": "w-33333", "app": "Weixin.exe", "title": "微信", "pid": 3003, "minimized": False},
        ]
        fake_cdp = {
            "ok": True,
            "cdp_available": True,
            "port": 9222,
            "tabs": [
                {"id": "t1", "title": "GitLab MR", "url": "https://git.local/mr/1?token=SECRET_SHOULD_STRIP"},
            ],
        }
        tok = mcp_server._REQUEST_SESSION_ID.set("hdr-conv-99")
        try:
            with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
                mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, fake_wins, None)), \
                mock.patch.object(desktop_scope, "foreground_window", return_value=22222), \
                mock.patch.object(desktop_scope, "normalize_top_level_hwnd", return_value=22222), \
                mock.patch.object(cdp_bridge, "discover", return_value=fake_cdp):
                ov = mcp_server.gui_list_windows(include_context=True, include_cdp=True)
                self.assertTrue(ov["ok"])
                self.assertEqual(ov["window_count"], 2)
                self.assertEqual(ov["foreground_window"]["window_id"], "w-22222")
                self.assertEqual(ov["foreground_window"]["app"], "chrome.exe")
                self.assertIn("desktop", ov)
                self.assertIn("lease", ov)
                self.assertEqual(ov["session"]["session_id"], "hdr-conv-99")
                cdp_ch = ov["channels"]["browser_cdp"]
                self.assertTrue(cdp_ch["available"])
                self.assertEqual(cdp_ch["port"], 9222)
                self.assertEqual(cdp_ch["tab_count"], 1)
                self.assertNotIn("SECRET_SHOULD_STRIP", cdp_ch["tabs"][0]["url"])
                self.assertEqual(cdp_ch["tabs"][0]["url"], "https://git.local/mr/1")

                # include_context=False keeps minimal window-only payload
                minimal = mcp_server.gui_list_windows(include_context=False)
                self.assertEqual(set(minimal.keys()), {"ok", "windows"})
        finally:
            mcp_server._REQUEST_SESSION_ID.reset(tok)

    def test_fastmcp_async_threadpool_true_concurrency_and_suspend_resume(self):
        """Regression for live-test findings:
        1) FastMCP tools run in AnyIO worker threads so blocking tools never freeze the HTTP event loop:
           concurrent read-only calls return immediately and queued mutating calls trigger live handoff.
        2) Resuming a suspended big task via a normal mutating tool restores `session_active=True`.
        """
        import anyio
        from unittest import mock

        mgr = gui_overlay._MANAGER
        restore_calls: list[int] = []
        fg_state = {"hwnd": 77777}
        fake_origin = {"hwnd": 77777, "pid": 777, "proc_create_time": 111, "app_name": "Antigravity.exe", "title": "Editor", "source": "initial"}

        def fake_capture(hwnd: int, source: str = "initial"):
            return dict(fake_origin, hwnd=hwnd, source=source)

        def fake_select(cur_prof, init_prof, anti_collision_since_tick=0):
            prof = cur_prof or init_prof or {}
            return int(prof.get("hwnd") or 0), "current_origin"

        def fake_restore(hwnd: int) -> bool:
            restore_calls.append(int(hwnd))
            return True

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server.desktop, "visible_top_windows", return_value=[]), \
            mock.patch.object(gui_overlay.user32, "GetForegroundWindow", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(mgr, "_capture_origin_profile_locked", side_effect=fake_capture), \
            mock.patch.object(mgr, "_select_return_target", side_effect=fake_select), \
            mock.patch.object(mgr, "_ensure_ui_started", return_value=False):
            gui_overlay.register_focus_restorer(fake_restore)

            # 1) Suspend -> resume via normal operation() must re-activate session_active=True
            gui_overlay.start_task("挂起再续测", session_id="conv-sr")
            gui_overlay.suspend_task(session_id="conv-sr", handoff_mode="external")
            self.assertFalse(gui_overlay.status(session_id="conv-sr")["session_active"])
            with gui_overlay.operation("resume_click", mutating=True, show_hud=False, session_id="conv-sr"):
                pass
            st_after = gui_overlay.status(session_id="conv-sr")
            self.assertTrue(st_after["session_active"], "Resuming suspended big task must restore session_active=True")
            self.assertFalse(st_after["task_suspended"])
            gui_overlay.end_task(restore_focus=False, session_id="conv-sr")
            restore_calls.clear()

            # 2) Concurrent FastMCP call_tool on real AnyIO event loop (must NOT block event loop!)
            results: dict[str, Any] = {}

            async def _extract_json(call_res):
                if isinstance(call_res, tuple):
                    items = call_res[0]
                else:
                    items = call_res
                return json.loads(items[0].text)

            async def _run_concurrent():
                async def run_a():
                    fg_state["hwnd"] = 88888  # simulate switched away to target app
                    res = await mcp_server.mcp.call_tool(
                        "gui_batch",
                        {
                            "session_id": "async-a",
                            "task": "异步A长批次",
                            "steps": [{"action": "wait", "ms": 480}],
                            "end_task": True,
                            "restore_clipboard": False,
                        },
                    )
                    results["a"] = await _extract_json(res)

                async def run_b_readonly_and_write():
                    await anyio.sleep(0.08)
                    t_ro = time.perf_counter()
                    ro_raw = await mcp_server.mcp.call_tool(
                        "gui_control",
                        {"action": "status", "session_id": "async-b"},
                    )
                    results["ro_ms"] = (time.perf_counter() - t_ro) * 1000.0
                    results["ro"] = await _extract_json(ro_raw)

                    b_raw = await mcp_server.mcp.call_tool(
                        "gui_batch",
                        {
                            "session_id": "async-b",
                            "task": "异步B接棒",
                            "lease_wait_ms": 2500,
                            "steps": [{"action": "wait", "ms": 50}],
                            "end_task": True,
                            "restore_clipboard": False,
                        },
                    )
                    results["b"] = await _extract_json(b_raw)

                # Prime origin as Editor (77777) before A starts
                gui_overlay.start_task("异步A长批次", session_id="async-a")
                async with anyio.create_task_group() as tg:
                    tg.start_soon(run_a)
                    tg.start_soon(run_b_readonly_and_write)

            anyio.run(_run_concurrent)

            self.assertLess(results["ro_ms"], 220.0, f"Read-only tool blocked on FastMCP event loop ({results['ro_ms']:.1f}ms)")
            self.assertEqual(results["ro"]["lease"]["holder_session_id"], "async-a")
            self.assertTrue(results["a"]["ok"])
            self.assertEqual(results["a"]["focus_restore_reason"], "handed_off_to_queued_session")
            self.assertFalse(results["a"]["focus_restored"])
            self.assertTrue(results["b"]["ok"])
            self.assertTrue(results["b"]["focus_restored"])
            self.assertEqual(restore_calls, [77777])


class TestGroup11V24R2ExternalRulerAndCenterZoom(unittest.TestCase):
    """Round 2 (v2.4.0-r2): External zero-occlusion margin ruler & center-point zoom-and-refine."""

    def test_external_ruler_zero_occlusion_and_exact_1to1_mapping(self):
        from PIL import Image, ImageChops

        font = gui_assist._load_font(11)

        # Build a synthetic high-contrast UI image with distinct corner & edge pixels (simulating toolbar icons right at edges)
        w, h = 800, 550  # represents 320x220 physical region at zoom=2.5
        ui = Image.new("RGB", (w, h), (245, 247, 250))
        px = ui.load()
        for x in range(w):
            px[x, 0] = (220, 38, 38)        # crisp red top edge
            px[x, h - 1] = (22, 163, 74)    # crisp green bottom edge
        for y in range(h):
            px[0, y] = (37, 99, 235)        # crisp blue left edge
            px[w - 1, y] = (147, 51, 234)   # crisp purple right edge
        # Place bright icon dot at physical (2420, 110) inside region wx=2240, wy=0, scale=2.5
        icon_ox = int(round((2420 - 2240) * 2.5))  # 450
        icon_oy = int(round((110 - 0) * 2.5))      # 275
        for dy in range(-6, 7):
            for dx in range(-6, 7):
                px[icon_ox + dx, icon_oy + dy] = (255, 102, 0)

        # 1) grid_lines=False + highlight_center=(2420, 110): interior pixels MUST be 100% bit-for-bit untouched!
        framed_pure, meta_pure = gui_assist._draw_external_ruler(
            ui, font, wx=2240.0, wy=0.0, scale_x=2.5, scale_y=2.5, grid_lines=False, highlight_center=(2420.0, 110.0)
        )
        self.assertEqual(meta_pure["style"], "external_margin")
        self.assertFalse(meta_pure["occludes_content"])
        self.assertFalse(meta_pure["grid_lines"])
        self.assertEqual(meta_pure["step_px"], 20)
        self.assertEqual(meta_pure["minor_step_px"], 10)
        ml = meta_pure["margins"]["left"]
        mt = meta_pure["margins"]["top"]
        mr = meta_pure["margins"]["right"]
        mb = meta_pure["margins"]["bottom"]
        self.assertEqual(framed_pure.size, (ml + w + mr, mt + h + mb))
        self.assertEqual(meta_pure["content_rect"], [ml, mt, w, h])
        # Exact bit-for-bit equality of ENTIRE interior UI rectangle (0 pixels occluded!)
        extracted = framed_pure.crop((ml, mt, ml + w, mt + h))
        self.assertIsNone(
            ImageChops.difference(ui, extracted).getbbox(),
            "External ruler with grid_lines=False must leave 100% of interior UI pixels bit-for-bit untouched!",
        )
        # Verify coral center pointer sits strictly on the outer margins aligned to (2420, 110)
        self.assertEqual(framed_pure.getpixel((ml + icon_ox, mt - 2)), (251, 113, 133))
        self.assertEqual(framed_pure.getpixel((ml - 2, mt + icon_oy)), (251, 113, 133))

        # 2) grid_lines=True: subtle translucent hairlines only, icon center & edges still clearly visible, no dark pills inside!
        framed_guides, meta_guides = gui_assist._draw_external_ruler(
            ui, font, wx=2240.0, wy=0.0, scale_x=2.5, scale_y=2.5, grid_lines=True, highlight_center=(2420.0, 110.0)
        )
        self.assertTrue(meta_guides["grid_lines"])
        self.assertFalse(meta_guides["occludes_content"])
        # Edge corner pixels inside UI must NOT be overwritten by any dark label box!
        self.assertEqual(framed_guides.getpixel((ml + 10, mt + 0)), (220, 38, 38))
        self.assertEqual(framed_guides.getpixel((ml + 0, mt + 10)), (37, 99, 235))
        # Icon pixel at (2420, 110) is on x=2420 (a major 20px line), verify alpha composite kept orange vivid (>200 R)
        r_ic, g_ic, _b_ic = framed_guides.getpixel((ml + icon_ox, mt + icon_oy))
        self.assertGreater(r_ic, 210, "Faint ~11% guide line must never obscure icon colors")

        # 3) Negative-coordinate left secondary monitor (-1920, -200) & full-screen downsampled scale
        neg_ui = Image.new("RGB", (640, 440), (30, 34, 42))
        framed_neg, meta_neg = gui_assist._draw_external_ruler(
            neg_ui, font, wx=-1920.0, wy=-200.0, scale_x=2.0, scale_y=2.0, grid_lines=False
        )
        self.assertEqual(meta_neg["step_px"], 25)
        self.assertEqual(meta_neg["minor_step_px"], 5)
        nml, nmt = meta_neg["margins"]["left"], meta_neg["margins"]["top"]
        self.assertGreaterEqual(nml, 44)
        self.assertIsNone(ImageChops.difference(neg_ui, framed_neg.crop((nml, nmt, nml + 640, nmt + 440))).getbbox())

        # Full-screen 2560x1440 downsampled to 1440x810 -> step=200, minor=50
        step_fs, minor_fs = gui_assist._choose_ruler_steps(2560.0, 1440.0, 1440.0 / 2560.0, 810.0 / 1440.0)
        self.assertEqual((step_fs, minor_fs), (200, 50))
        # Unzoomed small 320x220 crop (scale=1.0) -> bumps to 50 so numbers never collide!
        step_1x, minor_1x = gui_assist._choose_ruler_steps(320.0, 220.0, 1.0, 1.0)
        self.assertEqual((step_1x, minor_1x), (50, 10))

    def test_center_region_edge_clamping_primary_and_negative_monitors(self):
        # Primary 2560x1440 interior point -> centered cleanly, not clamped
        reg, clamped = gui_assist.resolve_center_region(1000, 500, 320, 220, bounds=[0, 0, 2560, 1440])
        self.assertEqual(reg, [840, 390, 320, 220])
        self.assertFalse(clamped)

        # Top-right close-button corner -> slides cleanly inward preserving full 320x220!
        reg_tr, cl_tr = gui_assist.resolve_center_region(2545, 16, 320, 220, bounds=[0, 0, 2560, 1440])
        self.assertEqual(reg_tr, [2240, 0, 320, 220])
        self.assertTrue(cl_tr)

        # Bottom-left Start-button corner -> slides cleanly inward preserving full 320x220!
        reg_bl, cl_bl = gui_assist.resolve_center_region(12, 1430, 320, 220, bounds=[0, 0, 2560, 1440])
        self.assertEqual(reg_bl, [0, 1220, 320, 220])
        self.assertTrue(cl_bl)

        # Secondary monitor at negative X [-1920, 0, 1920, 1080] near top-left edge
        reg_neg, cl_neg = gui_assist.resolve_center_region(-1905, 15, 320, 220, bounds=[-1920, 0, 1920, 1080])
        self.assertEqual(reg_neg, [-1920, 0, 320, 220])
        self.assertTrue(cl_neg)

        # Bounds smaller than requested crop -> clamps dimensions safely
        reg_sm, cl_sm = gui_assist.resolve_center_region(500, 300, 320, 220, bounds=[400, 200, 180, 120])
        self.assertEqual(reg_sm, [400, 200, 180, 120])
        self.assertTrue(cl_sm)

    def test_gui_screenshot_center_zoom_e2e_defaults_and_validation(self):
        import io
        from unittest import mock
        from PIL import Image

        # Validation guards
        with self.assertRaises(ValueError):
            mcp_server._capture_screenshot_bytes(region=[0, 0, 100, 100], center=[50, 50])
        with self.assertRaises(ValueError):
            mcp_server._capture_screenshot_bytes(center=[100])  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            mcp_server._capture_screenshot_bytes(center=[100, 100], zoom=5.0)
        with self.assertRaises(ValueError):
            mcp_server._capture_screenshot_bytes(center=[100, 100], crop_width=32)

        fake_monitors = [
            {"index": 0, "is_primary": True, "bounds": [0, 0, 2560, 1440], "work_area": [0, 0, 2560, 1400]},
            {"index": 1, "is_primary": False, "bounds": [-1920, 0, 1920, 1080], "work_area": [-1920, 0, 1920, 1040]},
        ]
        captured_rects: list[tuple[int, int, int, int]] = []

        def fake_capture_pil(x: int, y: int, w: int, h: int):
            captured_rects.append((x, y, w, h))
            return Image.new("RGB", (w, h), (235, 240, 248))

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(vision_tools, "list_monitors", return_value=fake_monitors), \
            mock.patch.object(vision_tools, "monitor_bounds", return_value=[0, 0, 2560, 1440]), \
            mock.patch.object(vision_tools, "virtual_desktop_bounds", return_value=[-1920, 0, 4480, 1440]), \
            mock.patch.object(vision_tools, "capture_region_pil", side_effect=fake_capture_pil):

            # 1) One-call center zoom: defaults to 400x260 clamped, zoom=2.0, external zero-occlusion ruler ON!
            items = mcp_server.gui_screenshot(center=[2540, 22])
            self.assertEqual(len(items), 2)
            meta = json.loads(items[0].text)
            self.assertTrue(meta["ok"])
            self.assertEqual(meta["capture_engine"], "win32_gdi")
            self.assertEqual(captured_rects[-1], (2160, 0, 400, 260))
            self.assertEqual(meta["screen_bounds"], [2160, 0, 400, 260])
            self.assertEqual(meta["center"], [2540, 22])
            self.assertTrue(meta["center_clamped"])
            self.assertAlmostEqual(meta["zoom"], 2.0, places=2)
            self.assertIn("ruler", meta)
            self.assertEqual(meta["ruler"]["style"], "external_margin")
            self.assertFalse(meta["ruler"]["occludes_content"])
            self.assertTrue(meta["ruler"]["grid_lines"])
            self.assertEqual(meta["ruler"]["step_px"], 25)
            self.assertEqual(meta["ruler"]["content_rect"][2:], [800, 520])
            # Final output JPEG must match reported image_size (includes outer ruler margins)
            ml = meta["ruler"]["margins"]["left"]
            mt = meta["ruler"]["margins"]["top"]
            self.assertEqual(meta["image_size"], [800 + ml * 2, 520 + mt * 2])

            # 1b) Tighter explicit 320x220 @ 2.5x micro-zoom -> 20px step
            items_tight = mcp_server.gui_screenshot(center=[2540, 22], crop_width=320, crop_height=220, zoom=2.5)
            meta_t = json.loads(items_tight[0].text)
            self.assertTrue(meta_t["ok"])
            self.assertEqual(meta_t["screen_bounds"], [2240, 0, 320, 220])
            self.assertEqual(meta_t["ruler"]["step_px"], 20)

            # 2) Explicit grid_lines=False + custom zoom=3.0 + crop 200x160 on negative secondary monitor
            items_neg = mcp_server.gui_screenshot(
                center=[-1910, 20], crop_width=200, crop_height=160, zoom=3.0, grid_lines=False
            )
            meta_neg = json.loads(items_neg[0].text)
            self.assertTrue(meta_neg["ok"])
            self.assertEqual(meta_neg["screen_bounds"], [-1920, 0, 200, 160])
            self.assertTrue(meta_neg["center_clamped"])
            self.assertAlmostEqual(meta_neg["zoom"], 3.0, places=2)
            self.assertFalse(meta_neg["ruler"]["grid_lines"])
            self.assertEqual(meta_neg["ruler"]["step_px"], 20)

            # 3) Explicit grid=False suppresses ruler even with center=[x, y]
            items_nogrid = mcp_server.gui_screenshot(center=[500, 400], grid=False, zoom=2.0)
            meta_ng = json.loads(items_nogrid[0].text)
            self.assertTrue(meta_ng["ok"])
            self.assertNotIn("ruler", meta_ng)
            self.assertEqual(meta_ng["image_size"], [800, 520])

    def test_true_iou_dedup_and_splitbutton_protection(self):
        # 1) Paint-style SplitButton ('选择' wrapper enclosing 2 distinct sub-buttons) MUST preserve BOTH children & inherit name
        # 2) Paint-style wrapper+leaf duplicate ('直线' option + switch, IoU >= 0.75) MUST merge to 1 actionable leaf
        # 3) Oversized empty layout group MUST be dropped without losing children
        # 4) Chrome-style identical-slot stacked buttons (IoU >= 0.92) MUST collapse to 1 anchor
        raw = [
            {"ref_id": "@s:g1", "role": "group", "name": "", "actions": [], "screen_bounds": [0, 0, 1400, 200], "_pixel_box": [0, 0, 1400, 200]},
            # SplitButton wrapper + 2 distinct child buttons (unnamed main icon + '更多选项' arrow)
            {"ref_id": "@s:sb_wrap", "role": "radiobutton", "name": "选择", "actions": ["Select"], "screen_bounds": [20, 20, 60, 84], "_pixel_box": [20, 20, 60, 84]},
            {"ref_id": "@s:sb_main", "role": "button", "name": "", "actions": ["Click"], "screen_bounds": [22, 22, 56, 54], "_pixel_box": [22, 22, 56, 54]},
            {"ref_id": "@s:sb_more", "role": "button", "name": "更多选项", "actions": ["Click"], "screen_bounds": [22, 78, 56, 24], "_pixel_box": [22, 78, 56, 24]},
            # True-IoU same-slot duplicate (option + switch on exact same 33x33 icon)
            {"ref_id": "@s:opt1", "role": "option", "name": "直线", "actions": ["Select"], "screen_bounds": [200, 40, 33, 33], "_pixel_box": [200, 40, 33, 33]},
            {"ref_id": "@s:sw1", "role": "switch", "name": "直线", "actions": ["Toggle", "Click"], "screen_bounds": [202, 42, 30, 30], "_pixel_box": [202, 42, 30, 30]},
            # Chrome identical-slot stacked hidden icons (IoU = 1.0)
            {"ref_id": "@s:ch1", "role": "button", "name": "安装应用", "actions": ["Click"], "screen_bounds": [900, 12, 32, 32], "_pixel_box": [900, 12, 32, 32]},
            {"ref_id": "@s:ch2", "role": "button", "name": "添加书签", "actions": ["Click"], "screen_bounds": [900, 12, 32, 32], "_pixel_box": [900, 12, 32, 32]},
            # Scroll-clipped bottom-row same-name duplicate (Paint '心形' 33x11 outer + 30x9 inner -> IoU = 0.744)
            {"ref_id": "@s:clip_opt", "role": "option", "name": "心形", "actions": ["Select"], "screen_bounds": [400, 379, 33, 11], "_pixel_box": [400, 379, 33, 11]},
            {"ref_id": "@s:clip_sw", "role": "switch", "name": "心形", "actions": ["Toggle", "Click"], "screen_bounds": [402, 381, 30, 9], "_pixel_box": [402, 381, 30, 9]},
        ]
        deduped, dropped = gui_assist.deduplicate_uia_elements(raw, 1440, 900)
        refs = {it["ref_id"]: it for it in deduped}
        self.assertNotIn("@s:g1", refs)
        self.assertNotIn("@s:sb_wrap", refs)
        self.assertIn("@s:sb_main", refs)
        self.assertIn("@s:sb_more", refs)
        # Primary unnamed SplitButton child must inherit parent name '选择'!
        self.assertEqual(refs["@s:sb_main"]["name"], "选择")
        self.assertEqual(refs["@s:sb_more"]["name"], "更多选项")
        # True-IoU duplicate must keep higher-priority 'switch' leaf
        self.assertIn("@s:sw1", refs)
        self.assertNotIn("@s:opt1", refs)
        # Scroll-clipped identical-name Heart duplicate (IoU=0.744) MUST merge to 1 actionable switch!
        self.assertIn("@s:clip_sw", refs)
        self.assertNotIn("@s:clip_opt", refs)
        # Stacked identical-slot Chrome buttons collapse to 1
        self.assertEqual(sum(1 for r in ("@s:ch1", "@s:ch2") if r in refs), 1)
        self.assertEqual(dropped, 5)

    def test_render_space_collision_driven_clustering_and_zoom_uncluster(self):
        bw, bh = 20.0, 15.0

        def _make_item(idx: int, x: float, y: float, w: float, h: float, scale: float = 1.0) -> dict:
            return {
                "id": str(idx),
                "screen_bounds": [int(round(x)), int(round(y)), int(round(w)), int(round(h))],
                "_pixel_box": [x * scale, y * scale, w * scale, h * scale],
            }

        # 1) Single-row toolbar (6 compact 28x28 icons with 2px gap): top/bottom clear -> MUST NOT cluster!
        row_items = [_make_item(i + 1, 100 + i * 30, 80, 28, 28) for i in range(6)]
        norm_r, cl_r = gui_assist.detect_dense_clusters_render_space(row_items, 1440, 900, bw, bh)
        self.assertEqual(cl_r, [])
        self.assertEqual(len(norm_r), 6)

        # 2) 2x3 Paint Tools block (6 compact 32x32 icons): row 1 top clear, row 2 bottom clear -> MUST NOT cluster!
        tools_2x3 = [
            _make_item(r * 3 + c + 1, 200 + c * 36, 100 + r * 36, 32, 32)
            for r in range(2) for c in range(3)
        ]
        norm_t, cl_t = gui_assist.detect_dense_clusters_render_space(tools_2x3, 1440, 900, bw, bh)
        self.assertEqual(cl_t, [])
        self.assertEqual(len(norm_t), 6)

        # 3) 3x7 Paint Shapes matrix (21 tightly packed 24x24 render icons, 0px gap): row 2 trapped -> 1 cluster D1!
        shapes_3x7 = [
            _make_item(r * 7 + c + 1, 500 + c * 33, 280 + r * 33, 33, 33, scale=0.72)
            for r in range(3) for c in range(7)
        ]
        norm_s, cl_s = gui_assist.detect_dense_clusters_render_space(shapes_3x7, 1440, 900, bw, bh)
        self.assertEqual(len(cl_s), 1)
        self.assertEqual(cl_s[0]["id"], "D1")
        self.assertEqual(cl_s[0]["count"], 21)
        self.assertEqual(norm_s, [])
        zp = cl_s[0]["zoom_params"]
        self.assertEqual(zp["center"], cl_s[0]["center"])
        self.assertGreaterEqual(zp["crop_width"], 240)
        self.assertGreaterEqual(zp["crop_height"], 180)
        self.assertEqual(zp["zoom"], 2.5)

        # 4) Zoom-in self-unclustering: same 3x7 matrix rendered at 2.5x zoom (82x82px each) -> 0 clusters!
        shapes_zoomed = [
            _make_item(r * 7 + c + 1, 500 + c * 33, 280 + r * 33, 33, 33, scale=2.5)
            for r in range(3) for c in range(7)
        ]
        norm_z, cl_z = gui_assist.detect_dense_clusters_render_space(shapes_zoomed, 2000, 1500, bw, bh)
        self.assertEqual(cl_z, [])
        self.assertEqual(len(norm_z), 21)

        # 5) Rule B: 4K-shrunk ultra-cramped horizontal strip (8 icons, 10px center spacing < 0.55*bw) -> 1 cluster!
        cramped_strip = [_make_item(i + 1, 100 + i * 10, 80, 10, 16) for i in range(8)]
        norm_c, cl_c = gui_assist.detect_dense_clusters_render_space(cramped_strip, 1440, 900, bw, bh)
        self.assertEqual(len(cl_c), 1)
        self.assertEqual(cl_c[0]["count"], 8)
        self.assertEqual(norm_c, [])

        # 6) Min-icon-aware zoom recommendation: 20x20 tiny icons in a 3x5 grid should auto-boost zoom >= 3.5x
        tiny_grid = [
            _make_item(r * 5 + c + 1, 400 + c * 20, 200 + r * 20, 20, 20, scale=0.8)
            for r in range(3) for c in range(5)
        ]
        _nt, cl_tiny = gui_assist.detect_dense_clusters_render_space(tiny_grid, 1440, 900, bw, bh)
        self.assertEqual(len(cl_tiny), 1)
        self.assertGreaterEqual(cl_tiny[0]["zoom_params"]["zoom"], 3.5)

        # 7) Zoomed 2.5x 3x7 shapes (75x75px render tiles) must auto-uncluster with 0 omitted badges (3.2*bdw corner fit!)
        from PIL import Image
        z_canvas = Image.new("RGB", (725, 450), (24, 28, 34))
        z_items = [
            {
                "ref_id": f"@s:z{r}_{c}",
                "role": "switch",
                "name": f"Sh{r}_{c}",
                "actions": ["Click"],
                "screen_bounds": [928 + c * 33, 282 + r * 33, 30, 30],
                "_pixel_box": [80.0 + c * 82.5, 90.0 + r * 82.5, 75.0, 75.0],
            }
            for r in range(3) for c in range(7)
        ]
        _zim, z_cls, z_omit = gui_assist._draw_smart_annotations(z_canvas, z_items, [], gui_assist._load_font(11))
        self.assertEqual(z_cls, [])
        self.assertEqual(z_omit, [], f"Expected 0 omitted badges on 75x75px zoomed tiles, got {z_omit}")

    def test_smart_annotations_zero_occlusion_orphan_and_mode_b_annotate_e2e(self):
        from unittest import mock
        from PIL import Image

        font = gui_assist._load_font(11)
        canvas = Image.new("RGB", (900, 600), (28, 32, 40))

        # Mix: 2 normal toolbar buttons + 3x5 dense cluster + 1 isolated orphan cramped on all 4 sides by large panels
        uia_items = [
            {"ref_id": "@s:b1", "role": "button", "name": "Save", "actions": ["Click"], "screen_bounds": [40, 40, 40, 36], "_pixel_box": [40.0, 40.0, 40.0, 36.0]},
            {"ref_id": "@s:b2", "role": "button", "name": "Redo", "actions": ["Click"], "screen_bounds": [100, 40, 40, 36], "_pixel_box": [100.0, 40.0, 40.0, 36.0]},
            # 3x5 dense icon grid
            *[
                {
                    "ref_id": f"@s:d{r}_{c}",
                    "role": "switch",
                    "name": f"Shape{r}_{c}",
                    "actions": ["Click"],
                    "screen_bounds": [300 + c * 24, 120 + r * 24, 24, 24],
                    "_pixel_box": [float(300 + c * 24), float(120 + r * 24), 24.0, 24.0],
                }
                for r in range(3) for c in range(5)
            ],
            # 4 large panels tightly enclosing a tiny 20x20 orphan icon at (700, 300)
            {"ref_id": "@s:p_top", "role": "button", "name": "TopPanel", "actions": ["Click"], "screen_bounds": [640, 230, 140, 68], "_pixel_box": [640.0, 230.0, 140.0, 68.0]},
            {"ref_id": "@s:p_bot", "role": "button", "name": "BotPanel", "actions": ["Click"], "screen_bounds": [640, 322, 140, 68], "_pixel_box": [640.0, 322.0, 140.0, 68.0]},
            {"ref_id": "@s:p_lft", "role": "button", "name": "LftPanel", "actions": ["Click"], "screen_bounds": [618, 298, 80, 24], "_pixel_box": [618.0, 298.0, 80.0, 24.0]},
            {"ref_id": "@s:p_rgt", "role": "button", "name": "RgtPanel", "actions": ["Click"], "screen_bounds": [722, 298, 80, 24], "_pixel_box": [722.0, 298.0, 80.0, 24.0]},
            {"ref_id": "@s:orphan", "role": "button", "name": "OrphanTiny", "actions": ["Click"], "screen_bounds": [700, 300, 20, 20], "_pixel_box": [700.0, 300.0, 20.0, 20.0]},
        ]
        # Paint bright magenta pixel inside the orphan icon center to verify ZERO badge occlusion!
        canvas.putpixel((710, 310), (255, 0, 255))

        out_im, clusters, omitted = gui_assist._draw_smart_annotations(canvas, uia_items, [], font)
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0]["id"], "D1")
        self.assertEqual(clusters[0]["count"], 15)
        orphan = next(it for it in uia_items if it["ref_id"] == "@s:orphan")
        self.assertTrue(orphan.get("label_omitted"))
        self.assertFalse(orphan.get("label_drawn"))
        self.assertIn(orphan["id"], omitted)
        # Orphan icon center pixel MUST remain completely untouched magenta (0% occlusion!)
        self.assertEqual(out_im.getpixel((710, 310)), (255, 0, 255))

        # Mode B end-to-end check on mcp_server.gui_annotate default args (grid=True, grid_lines=False)
        fake_win = {"id": "w-99999", "pid": 999, "title": "MockPaint", "app_name": "mspaint.exe", "bounds": {"x": 0, "y": 0, "width": 800, "height": 500}}
        fake_snap = {
            "ok": True,
            "data": {
                "snapshot_id": "snap-r25",
                "tree": {
                    "role": "window",
                    "children": [
                        {"ref_id": "@snap-r25:e1", "role": "button", "name": "Save", "available_actions": ["Click"], "bounds": {"x": 40, "y": 40, "width": 44, "height": 36}},
                        *[
                            {"ref_id": f"@snap-r25:d{r}_{c}", "role": "switch", "name": f"S{r}{c}", "available_actions": ["Click"], "bounds": {"x": 200 + c * 24, "y": 120 + r * 24, "width": 24, "height": 24}}
                            for r in range(3) for c in range(5)
                        ],
                    ],
                },
            },
        }
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_window", return_value=fake_win), \
            mock.patch.object(gui_assist, "resolve_window", return_value=fake_win), \
            mock.patch.object(gui_assist, "_fast_capture_foreground_window", return_value=(Image.new("RGB", (800, 500), (24, 28, 34)), 0.0, 0.0, 800.0, 500.0, None)), \
            mock.patch.object(gui_assist, "run_agent_desktop", return_value=fake_snap):
            res_items = mcp_server.gui_annotate(window_id="w-99999")
            self.assertEqual(len(res_items), 2)
            meta = json.loads(res_items[0].text)
            self.assertTrue(meta["ok"])
            # Mode B: external margin ruler ON by default, grid_lines OFF by default!
            self.assertIn("ruler", meta)
            self.assertEqual(meta["ruler"]["style"], "external_margin")
            self.assertFalse(meta["ruler"]["occludes_content"])
            self.assertFalse(meta["ruler"]["grid_lines"])
            self.assertEqual(len(meta["dense_clusters"]), 1)
            self.assertEqual(meta["dense_clusters"][0]["id"], "D1")
            self.assertEqual(meta["dense_clusters"][0]["count"], 15)


# ---------------------------------------------------------------------------
# Group 12: v2.4.0-r3 Stateful Sandboxed gui_script + gui_batch Tolerance & $prev
# ---------------------------------------------------------------------------
class TestGroup12V24R3StatefulScriptAndBatchTolerance(unittest.TestCase):
    def setUp(self):
        gui_script.clear_all_sessions()
        gui_overlay.resume(force=True)

    def tearDown(self):
        gui_script.clear_all_sessions()
        _reset_gui_overlay_defaults()

    @staticmethod
    def _parse_mcp_json(res_list) -> dict:
        return json.loads(res_list[0].text)

    def test_script_stateful_persistence_vars_reset_and_session_isolation(self):
        # Turn 1: assign variables, print stdout, return expression
        r1 = self._parse_mcp_json(
            mcp_server.gui_script(
                code='count = 5\nitems = ["alpha", "beta"]\nprint("hello from turn 1")\nreturn {"count": count}',
                task="测试状态持久化",
                session_id="sess-r3-a",
            )
        )
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["result"], {"count": 5})
        self.assertIn("hello from turn 1", r1.get("stdout", ""))
        self.assertIn("count", r1["vars"])
        self.assertIn("items", r1["vars"])
        self.assertEqual(r1["action_count"], 0)

        # Turn 2: variables persist + final standalone expression captured
        r2 = self._parse_mcp_json(
            mcp_server.gui_script(
                code='count += 7\nitems.append("gamma")\n{"count": count, "n": len(items)}',
                task="测试变量累加",
                session_id="sess-r3-a",
            )
        )
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["result"], {"count": 12, "n": 3})

        # inspect_vars=True inspects summaries without code execution
        rv = self._parse_mcp_json(mcp_server.gui_script(code="", task="查看变量", session_id="sess-r3-a", options={"inspect_vars": True}))
        self.assertTrue(rv["ok"])
        self.assertEqual(rv["var_count"], 2)
        self.assertEqual(rv["vars"]["count"], "12")
        self.assertEqual(rv["vars"]["items"], "list(3)")

        # Session isolation: sess-r3-b cannot see sess-r3-a's variables
        rb = self._parse_mcp_json(mcp_server.gui_script(code="", task="检查隔离", session_id="sess-r3-b", options={"inspect_vars": True}))
        self.assertTrue(rb["ok"])
        self.assertEqual(rb["var_count"], 0)

        # reset=True clears sess-r3-a namespace
        rr = self._parse_mcp_json(mcp_server.gui_script(code="", task="重置命名空间", session_id="sess-r3-a", options={"reset": True}))
        self.assertTrue(rr["ok"])
        self.assertTrue(rr["reset"])
        self.assertEqual(rr["vars"], {})

        # Accessing old var after reset fails cleanly with runtime error
        r_after = self._parse_mcp_json(mcp_server.gui_script(code="return count", task="验证重置", session_id="sess-r3-a"))
        self.assertFalse(r_after["ok"])
        self.assertEqual(r_after["error_code"], "SCRIPT_RUNTIME_ERROR")

    def test_script_branching_pagination_coord_math_and_local_filtering(self):
        from unittest import mock

        state = {"popup_open": True, "page": 0, "clicks": [], "scrolls": 0}
        pages = [
            "Order #101 status=DONE amount=20\nOrder #102 status=PENDING amount=45",
            "Order #103 status=PENDING amount=120\nOrder #104 status=DONE amount=15",
            "Order #105 status=PENDING amount=80\nTargetButton READY",
        ]

        def fake_ocr_find(query, **kwargs):
            if query == "暂不更新" and state["popup_open"]:
                return {"ok": True, "matches": [{"text": "暂不更新", "screen_center": [500, 300], "screen_bounds": [460, 285, 80, 30]}]}
            if query == "TargetButton" and state["page"] >= 2:
                return {"ok": True, "matches": [{"text": "TargetButton", "screen_center": [600, 420], "screen_bounds": [550, 405, 100, 30]}]}
            return {"ok": True, "matches": []}

        def fake_mouse_click(x, y, **kwargs):
            state["clicks"].append((x, y))
            if (x, y) == (500, 300):
                state["popup_open"] = False
            return {"ok": True, "x": x, "y": y}

        def fake_extract_text(**kwargs):
            return {"ok": True, "text": pages[min(state["page"], len(pages) - 1)]}

        def fake_scroll(direction, amount=3, **kwargs):
            state["scrolls"] += 1
            state["page"] = min(len(pages) - 1, state["page"] + 1)
            return {"ok": True}

        code = """
import re
from collections import Counter

# Branch 1: dismiss unpredictable popup if present
popup = gui.ocr_one("暂不更新", window_id="w-1001")
popup_closed = False
if popup:
    gui.mouse_click(popup.x, popup.y)
    popup_closed = True

# Loop: collect paginated lines locally, filter only PENDING orders, stop when TargetButton appears
pending = []
clicked_offset = None
for _ in range(5):
    txt = gui.extract_text(window_id="w-1001").text
    for m in re.finditer(r"Order #(\\d+) status=(\\w+) amount=(\\d+)", txt):
        if m.group(2) == "PENDING":
            pending.append({"id": int(m.group(1)), "amount": int(m.group(3))})
    btn = gui.ocr_one("TargetButton", window_id="w-1001")
    if btn:
        # Coordinate arithmetic via ergonomic dot access
        gui.mouse_click(btn.x + 80, btn.y - 10)
        clicked_offset = [btn.x + 80, btn.y - 10]
        break
    gui.scroll("down", amount=4, window_id="w-1001")

return {
    "popup_closed": popup_closed,
    "pending_count": len(pending),
    "pending_total": sum(p["amount"] for p in pending),
    "clicked_offset": clicked_offset,
}
"""
        with mock.patch.object(mcp_server, "gui_ocr_find", side_effect=fake_ocr_find), \
            mock.patch.object(mcp_server, "gui_mouse_click", side_effect=fake_mouse_click), \
            mock.patch.object(mcp_server, "gui_extract_text", side_effect=fake_extract_text), \
            mock.patch.object(mcp_server, "gui_scroll", side_effect=fake_scroll):
            res = self._parse_mcp_json(
                mcp_server.gui_script(code=code, task="翻页筛选订单", session_id="sess-r3-flow", options={"restore_focus": False})
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(
                res["result"],
                {
                    "popup_closed": True,
                    "pending_count": 3,
                    "pending_total": 245,
                    "clicked_offset": [680, 410],
                },
            )
            self.assertEqual(state["clicks"], [(500, 300), (680, 410)])
            self.assertEqual(state["scrolls"], 2)
            self.assertGreaterEqual(res["action_count"], 8)
            self.assertEqual(res["mutating_count"], 4)  # 2 mouse_clicks + 2 scrolls

        # Regression for real live/small-model findings:
        # 1) agent-desktop find(first=True) returns singular `data["match"]` & omits bounds -> lazy `.x/.y` via gui_get + _record_refs!
        # 2) gui.click(x, y) ergonomic numeric coordinate overload + 1-arg type() + NameError in try/except!
        clicks_xy = []
        fake_find_first = {
            "ok": True,
            "data": {"match": {"ref_id": "@s_first:e1", "name": "五角星", "role": "switch"}, "snapshot_id": "s_first"},
        }
        fake_get_bounds = {
            "ok": True,
            "data": {"property": "bounds", "ref": "@s_first:e1", "value": {"x": 996.0, "y": 348.0, "width": 30.0, "height": 30.0}},
        }
        # Verify _record_refs caches singular data["match"]
        mcp_server._record_refs(fake_find_first, "w-777", 1234, fake_find_first["data"], window_id="w-777")
        self.assertIn("@s_first:e1", mcp_server.observed_refs)

        with mock.patch.object(mcp_server, "gui_find", return_value=fake_find_first), \
            mock.patch.object(mcp_server, "gui_get", return_value=fake_get_bounds), \
            mock.patch.object(mcp_server, "gui_mouse_click", side_effect=lambda x, y, **kw: clicks_xy.append((x, y)) or {"ok": True}), \
            mock.patch.object(mcp_server, "gui_smart_input", side_effect=lambda text, window_id=None, ref=None, **kw: {"ok": True, "got": [text, window_id, ref]}), \
            mock.patch.object(mcp_server, "gui_scroll", side_effect=lambda direction="down", amount=3, window_id=None, **kw: {"ok": True, "got": [direction, amount, window_id]}), \
            mock.patch.object(mcp_server, "gui_ocr_find", side_effect=lambda query, window_id=None, **kw: {"ok": True, "matches": [{"text": query, "window_id": window_id, "screen_center": [10, 20]}]}):
            r_erg = self._parse_mcp_json(
                mcp_server.gui_script(
                    code="""
try:
    missing_var_xyz
except NameError:
    fallback_ok = True
btn = gui.find_one(window_id="w-777", name="五角星")
gui.click(btn.x + 10, btn.y - 5)
in1 = gui.input(btn, "hello")
in2 = gui.input("w-777", name="五角星", value="world")
sc1 = gui.scroll("w-777", direction="down", amount=5)
sc2 = gui.scroll("w-777", "up", 2)
oc1 = gui.ocr_one("w-777", "自动备份")
gui.click(oc1)
return {
    "t": str(type(btn)),
    "xy": [btn["x"], btn["y"]],
    "fallback": fallback_ok,
    "in1": in1.got,
    "in2": in2.got,
    "sc1": sc1.got,
    "sc2": sc2.got,
    "oc1": [oc1["text"], oc1["id"], oc1["x"], oc1["y"]],
}
""",
                    task="测试便捷重载",
                    session_id="sess-r3-erg",
                    options={"restore_focus": False},
                )
            )
        self.assertTrue(r_erg["ok"], r_erg)
        self.assertEqual(r_erg["result"]["xy"], [1011, 363])
        self.assertTrue(r_erg["result"]["fallback"])
        self.assertEqual(r_erg["result"]["in1"], ["hello", None, "@s_first:e1"])
        self.assertEqual(r_erg["result"]["in2"], ["world", "w-777", "@s_first:e1"])
        self.assertEqual(r_erg["result"]["sc1"], ["down", 5, "w-777"])
        self.assertEqual(r_erg["result"]["sc2"], ["up", 2, "w-777"])
        self.assertEqual(r_erg["result"]["oc1"], ["自动备份", "w-777", 10, 20])
        self.assertEqual(clicks_xy, [(1021, 358), (10, 20)])

        # Self-documenting errors: missing GuiResult attr lists available keys; TypeError on GuiFacade shows signature
        with mock.patch.object(mcp_server, "gui_extract_text", return_value={"ok": True, "text": "abc", "char_count": 3}):
            r_attr = self._parse_mcp_json(
                mcp_server.gui_script(
                    code='r = gui.extract_text("w-777")\nreturn r.content',
                    task="测试属性报错提示",
                    session_id="sess-r3-errhint",
                    options={"restore_focus": False},
                )
            )
            self.assertFalse(r_attr["ok"])
            self.assertIn("available keys:", r_attr["error"])
            self.assertIn("text", r_attr["error"])

        r_sig = self._parse_mcp_json(
            mcp_server.gui_script(
                code='gui.interact("w-777", action="hover")',
                task="测试签名报错提示",
                session_id="sess-r3-errhint",
                options={"restore_focus": False},
            )
        )
        self.assertFalse(r_sig["ok"])
        self.assertIn("Signature: gui.interact(", r_sig["error"])

    def test_script_sandbox_blocks_dangerous_builtins_imports_and_escapes(self):
        blocked_cases = [
            "import os\nreturn os.getcwd()",
            "import subprocess\nreturn subprocess.check_output(['whoami'])",
            "from pathlib import Path\nreturn str(Path('.'))",
            "import ctypes",
            'open("evil.txt", "w")',
            'eval("1 + 1")',
            'exec("a = 1")',
            'type("Evil", (), {})',
            "return ().__class__.__bases__[0].__subclasses__()",
            'return "{0.__class__}".format(1)',
            "g = (x for x in [1])\nreturn g.gi_frame.f_globals",
            "class Evil:\n    pass",
            "return len(range(10**9))",
            "return 2 ** 1000000",
        ]
        for bad_code in blocked_cases:
            res = self._parse_mcp_json(
                mcp_server.gui_script(code=bad_code, task="沙箱拦截测试", session_id="sess-r3-sec", options={"reset": True})
            )
            self.assertFalse(res["ok"], f"Sandbox FAILED to block: {bad_code!r}")
            self.assertEqual(
                res["error_code"],
                "SCRIPT_SECURITY_VIOLATION",
                f"Expected SCRIPT_SECURITY_VIOLATION for {bad_code!r}, got {res}",
            )

        # Allowed pure-compute stdlib modules work cleanly
        ok_code = """
import re, json, math, time, datetime, collections, itertools
d = json.loads('{"vals": [3, 4]}')
c = collections.Counter(["a", "b", "a"])
dt = datetime.date(2026, 12, 8).isoformat()
pairs = list(itertools.combinations([1, 2, 3], 2))
return {
    "hypot": math.hypot(*d["vals"]),
    "a_cnt": c["a"],
    "dt": dt,
    "pairs": len(pairs),
    "re_ok": bool(re.match(r"^\\d{4}-", dt)),
    "t_ok": time.monotonic() > 0,
}
"""
        ok_res = self._parse_mcp_json(mcp_server.gui_script(code=ok_code, task="安全模块测试", session_id="sess-r3-sec", options={"reset": True}))
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertEqual(ok_res["result"]["hypot"], 5.0)
        self.assertEqual(ok_res["result"]["a_cnt"], 2)
        self.assertEqual(ok_res["result"]["pairs"], 3)
        self.assertTrue(ok_res["result"]["re_ok"])
        self.assertTrue(ok_res["result"]["t_ok"])

    def test_script_timeout_action_limit_and_sub_10ms_esc_interrupt(self):
        from unittest import mock

        # 1. Hard timeout on infinite pure-Python loop (even wrapped in bare `except:`!)
        t0 = time.perf_counter()
        r_tmo = self._parse_mcp_json(
            mcp_server.gui_script(
                code="i = 0\ntry:\n    while True:\n        i += 1\nexcept:\n    pass\nreturn i",
                task="超时保护测试",
                timeout_s=0.10,
                session_id="sess-r3-guard",
            )
        )
        dt_tmo_ms = (time.perf_counter() - t0) * 1000.0
        self.assertFalse(r_tmo["ok"])
        self.assertEqual(r_tmo["error_code"], "SCRIPT_TIMEOUT")
        self.assertLess(dt_tmo_ms, 600.0, f"Timeout took too long: {dt_tmo_ms:.1f}ms")

        # 2. Max GUI action limit prevents runaway action loops
        calls = {"n": 0}

        def fake_list_windows(**kwargs):
            calls["n"] += 1
            return {"ok": True, "windows": []}

        with mock.patch.object(mcp_server, "gui_list_windows", side_effect=fake_list_windows):
            r_lim = self._parse_mcp_json(
                mcp_server.gui_script(
                    code="for _ in range(10):\n    gui.list_windows()",
                    task="动作上限测试",
                    session_id="sess-r3-guard",
                    options={"max_actions": 3},
                )
            )
        self.assertFalse(r_lim["ok"])
        self.assertEqual(r_lim["error_code"], "SCRIPT_ACTION_LIMIT")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(r_lim["action_count"], 3)

        # 3. Simulated physical Esc interrupts running script in < 10ms (and bare `except:` cannot swallow it!)
        esc_fired_at = {"t": 0.0}
        started = threading.Event()

        def _fire_esc():
            started.wait(timeout=2.0)
            time.sleep(0.03)
            esc_fired_at["t"] = time.perf_counter()
            gui_overlay.trigger_cancel("esc", release_inputs=False)

        def fake_mark_started(**kwargs):
            started.set()
            return {"ok": True, "windows": []}

        th = threading.Thread(target=_fire_esc, daemon=True)
        th.start()
        try:
            with mock.patch.object(mcp_server, "gui_list_windows", side_effect=fake_mark_started):
                r_esc = self._parse_mcp_json(
                    mcp_server.gui_script(
                        code="gui.list_windows()\ntry:\n    while True:\n        x = 1\nexcept:\n    pass",
                        task="Esc急停测试",
                        timeout_s=5.0,
                        session_id="sess-r3-esc",
                    )
                )
            abort_latency_ms = (time.perf_counter() - esc_fired_at["t"]) * 1000.0
            th.join(timeout=1.0)
            self.assertFalse(r_esc["ok"])
            self.assertEqual(r_esc["error_code"], "USER_CANCELLED_ESC")
            self.assertTrue(r_esc.get("user_interrupted"))
            self.assertTrue(r_esc.get("do_not_retry"))
            self.assertLess(abort_latency_ms, 10.0, f"Esc abort latency {abort_latency_ms:.2f}ms >= 10ms")
        finally:
            gui_overlay.resume(force=True)

    def test_script_lazy_lease_readonly_nonblocking_and_redacted_audit(self):
        from unittest import mock

        # Session A holds exclusive Desktop Lease
        holder = gui_overlay.operation(
            "holder-op",
            mutating=True,
            show_hud=False,
            suppress_focus_restore=True,
            task="Holder Task",
            session_id="sess-r3-holder",
        )
        holder.__enter__()
        try:
            # Read-only gui_script from Session B must NOT block or return DESKTOP_BUSY
            with mock.patch.object(mcp_server, "gui_list_windows", return_value={"ok": True, "windows": [{"id": "w-1"}]}):
                t0 = time.perf_counter()
                r_ro = self._parse_mcp_json(
                    mcp_server.gui_script(
                        code="ws = gui.windows()\nreturn len(ws)",
                        task="只读不阻塞测试",
                        session_id="sess-r3-reader",
                        options={"lease_wait_ms": 80},
                    )
                )
                dt_ro = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(r_ro["ok"], r_ro)
            self.assertEqual(r_ro["result"], 1)
            self.assertEqual(r_ro["mutating_count"], 0)
            self.assertLess(dt_ro, 500.0)

            # Mutating gui_script from Session B respects Desktop Lease -> DESKTOP_BUSY
            with mock.patch.object(mcp_server, "gui_press", return_value={"ok": True}):
                r_mut = self._parse_mcp_json(
                    mcp_server.gui_script(
                        code='gui.press("a")',
                        task="并发写入互斥测试",
                        session_id="sess-r3-writer",
                        options={"lease_wait_ms": 60},
                    )
                )
            self.assertFalse(r_mut["ok"])
            self.assertEqual(r_mut["error_code"], "DESKTOP_BUSY")
            self.assertTrue(r_mut.get("desktop_busy"))
            self.assertEqual(r_mut.get("holder_session_id"), "sess-r3-holder")
        finally:
            holder.__exit__(None, None, None)
            gui_overlay.end_task(restore_focus=False, session_id="sess-r3-holder")
            gui_overlay.release_lease(session_id="sess-r3-holder", force=True)

        # Redacted audit log: raw code & typed secrets MUST NEVER leak into audit.jsonl
        with tempfile.TemporaryDirectory(prefix="wgui-r3-audit-") as tmp:
            old_home = os.environ.get("AGENT_DESKTOP_HOME")
            os.environ["AGENT_DESKTOP_HOME"] = tmp
            try:
                secret = "TOP_SECRET_API_KEY_987654321"
                with mock.patch.object(mcp_server, "gui_smart_input", return_value={"ok": True}):
                    r_aud = self._parse_mcp_json(
                        mcp_server.gui_script(
                            code=f'gui.input("{secret}")\nreturn "{secret}"',
                            task="Audit Test",
                            session_id="sess-r3-audit",
                            options={"restore_focus": False},
                        )
                    )
                self.assertTrue(r_aud["ok"], r_aud)
                recent = gui_audit.read_recent(limit=5)
                self.assertTrue(recent["ok"])
                self.assertGreaterEqual(recent["count"], 1)
                entry = recent["entries"][-1]
                self.assertEqual(entry["tool"], "gui_script")
                self.assertEqual(entry["task"], "Audit Test")
                self.assertIn("actions=1", entry.get("summary", ""))
                self.assertIn("mutating=1", entry.get("summary", ""))
                self.assertIn("code_len=", entry.get("summary", ""))
                raw_log = (Path(tmp) / "audit.jsonl").read_text(encoding="utf-8")
                self.assertNotIn(secret, raw_log)
            finally:
                if old_home is None:
                    os.environ.pop("AGENT_DESKTOP_HOME", None)
                else:
                    os.environ["AGENT_DESKTOP_HOME"] = old_home

    def test_batch_on_error_continue_and_prev_coordinate_refs(self):
        from unittest import mock

        recorded = {"clicks": [], "drags": [], "uia_clicks": []}

        def fake_ocr_find(query, **kwargs):
            if query == "不存在的弹窗":
                return {"ok": True, "matches": []}
            if query == "保存":
                return {"ok": True, "matches": [{"text": "保存", "screen_center": [400, 250], "screen_bounds": [380, 240, 40, 20]}]}
            return {"ok": True, "matches": []}

        def fake_mouse_click(x, y, **kwargs):
            recorded["clicks"].append((x, y))
            return {"ok": True, "x": x, "y": y}

        def fake_drag(from_x=None, from_y=None, to_x=None, to_y=None, **kwargs):
            recorded["drags"].append((from_x, from_y, to_x, to_y))
            return {"ok": True}

        def fake_find(**kwargs):
            return {
                "ok": True,
                "data": {
                    "matches": [
                        {
                            "ref_id": "@s1:e9",
                            "name": "Submit",
                            "role": "button",
                            "bounds": {"x": 100, "y": 200, "width": 60, "height": 40},
                        }
                    ]
                },
            }

        def fake_click(ref, **kwargs):
            recorded["uia_clicks"].append(ref)
            return {"ok": True, "ref": ref}

        steps = [
            # Optional popup dismissal returns ok=False -> ignored & batch continues!
            {"action": "ocr_click", "query": "不存在的弹窗", "on_error": "continue"},
            # Find anchor coordinate (400, 250)
            {"action": "ocr_find", "query": "保存"},
            # Optional failing step raising ValueError must NOT wipe prev_xy!
            {"action": "unsupported_optional_op_xyz", "on_error": "continue"},
            # Click $prev.x + 80, $prev.y - 20 -> (480, 230)
            {"action": "mouse_click", "x": "$prev.x + 80", "y": "$prev.y - 20"},
            # Click at="$prev" + offset_x/offset_y -> (495, 225)
            {"action": "mouse_click", "at": "$prev", "offset_x": 15, "offset_y": -5},
            # Drag with ergonomic `at: "$prev"` + `to: {"x": ..., "y": ...}` -> (495, 225) to (595, 225)
            {"action": "drag", "at": "$prev", "to": {"x": "$prev.x + 100", "y": "$prev.y"}},
            # UIA find WITHOUT bounds (real agent-desktop shape) -> lazy bounds resolution on `$prev.x`!
            {"action": "find", "name": "Submit"},
            # Click ref="$prev" -> "@s1:e9"
            {"action": "click", "ref": "$prev"},
            # Click $prev.x + 10, $prev.y -> lazily resolves bounds center (130, 220) -> (140, 220)
            {"action": "mouse_click", "x": "$prev.x + 10", "y": "$prev.y"},
        ]

        def fake_find_no_bounds(**kwargs):
            return {
                "ok": True,
                "data": {
                    "matches": [
                        {
                            "ref_id": "@s1:e9",
                            "name": "Submit",
                            "role": "button",
                        }
                    ]
                },
            }

        def fake_get_submit_bounds(ref, property="text", **kwargs):
            if ref == "@s1:e9" and property == "bounds":
                return {"ok": True, "data": {"property": "bounds", "value": {"x": 100, "y": 200, "width": 60, "height": 40}}}
            return {"ok": False}

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "gui_ocr_find", side_effect=fake_ocr_find), \
            mock.patch.object(mcp_server, "gui_mouse_click", side_effect=fake_mouse_click), \
            mock.patch.object(mcp_server, "gui_drag", side_effect=fake_drag), \
            mock.patch.object(mcp_server, "gui_find", side_effect=fake_find_no_bounds), \
            mock.patch.object(mcp_server, "gui_get", side_effect=fake_get_submit_bounds), \
            mock.patch.object(mcp_server, "gui_click", side_effect=fake_click):
            res = self._parse_mcp_json(
                mcp_server.gui_batch(steps=steps, task="链式坐标批量测试", stop_on_error=True, restore_focus=False, session_id="sess-r3-batch")
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["completed"], len(steps))
        self.assertEqual(res["ignored_errors"], 2)
        self.assertFalse(res["results"][0]["ok"])
        self.assertTrue(res["results"][0]["continued_on_error"])
        self.assertFalse(res["results"][2]["ok"])
        self.assertTrue(res["results"][2]["continued_on_error"])
        self.assertEqual(recorded["clicks"], [(480, 230), (495, 225), (140, 220)])
        self.assertEqual(recorded["drags"], [(495, 225, 595, 225)])
        self.assertEqual(recorded["uia_clicks"], ["@s1:e9"])

        # Using $prev without any prior coordinate fails cleanly
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None):
            r_noprev = self._parse_mcp_json(
                mcp_server.gui_batch(
                    steps=[{"action": "mouse_click", "x": "$prev.x + 10", "y": "$prev.y"}],
                    task="空前序报错测试",
                    restore_focus=False,
                    session_id="sess-r3-batch",
                )
            )
        self.assertFalse(r_noprev["ok"])
        self.assertIn("no previous step", r_noprev["results"][0]["error"])


# ---------------------------------------------------------------------------
# Group 13: v2.4.0-r4 Native Windows Office Background Structured Channel
# ---------------------------------------------------------------------------
class TestGroup13V24R4NativeOfficeChannel(unittest.TestCase):
    def setUp(self):
        gui_script.clear_all_sessions()
        gui_overlay.resume(force=True)

    def tearDown(self):
        gui_script.clear_all_sessions()
        _reset_gui_overlay_defaults()

    @staticmethod
    def _parse_mcp_json(res_list) -> dict:
        return json.loads(res_list[0].text)

    def test_office_param_validation_and_normalization(self):
        # Unknown action
        r_bad = win_office.execute("excel_drop_database", {})
        self.assertFalse(r_bad["ok"])
        self.assertEqual(r_bad["error_code"], "INVALID_PARAMS")

        # Excel validation (strict required params & non-empty style check)
        self.assertEqual(win_office.execute("excel_write", {})["error_code"], "INVALID_PARAMS")
        self.assertEqual(win_office.execute("excel_write", {"values": [[1]]})["error_code"], "INVALID_PARAMS")  # missing range
        self.assertEqual(win_office.execute("excel_write", {"range": "A1", "values": []})["error_code"], "INVALID_PARAMS")
        self.assertEqual(win_office.execute("excel_format", {})["error_code"], "INVALID_PARAMS")
        self.assertEqual(win_office.execute("excel_format", {"range": "A1:D1"})["error_code"], "INVALID_PARAMS")  # missing style options!
        self.assertEqual(
            win_office.execute("excel_format", {"range": "A1:D1", "options": {"autofit": False}})["error_code"],
            "INVALID_PARAMS",
        )
        self.assertEqual(
            win_office.execute("excel_format", {"range": "A1:D1", "options": {"background_color": "#1E3A8A"}})["error_code"],
            "INVALID_PARAMS",  # unknown option typo rejected cleanly!
        )
        self.assertEqual(
            win_office.execute("excel_format", {"range": "A1:B2", "bg_color": "not-hex"})["error_code"],
            "INVALID_PARAMS",
        )
        self.assertEqual(
            win_office.execute("excel_format", {"range": "A1:B2", "font_size": 0})["error_code"],
            "INVALID_PARAMS",
        )

        # Word validation
        self.assertEqual(win_office.execute("word_replace", {})["error_code"], "INVALID_PARAMS")
        self.assertEqual(win_office.execute("word_replace", {"find_text": "2025"})["error_code"], "INVALID_PARAMS")  # missing replace_text!
        self.assertEqual(win_office.execute("word_insert", {})["error_code"], "INVALID_PARAMS")
        self.assertEqual(
            win_office.execute("word_insert", {"text": "hi", "position": "middle"})["error_code"],
            "INVALID_PARAMS",
        )
        self.assertEqual(
            win_office.execute("word_insert", {"text": "hi", "position": "after_text"})["error_code"],
            "INVALID_PARAMS",
        )

        # PowerPoint validation
        self.assertEqual(win_office.execute("ppt_read", {"slide_index": 0})["error_code"], "INVALID_PARAMS")
        self.assertEqual(win_office.execute("ppt_write", {"text": "hi"})["error_code"], "INVALID_PARAMS")  # missing slide_index!
        self.assertEqual(win_office.execute("ppt_write", {"slide_index": 1})["error_code"], "INVALID_PARAMS")
        self.assertEqual(
            win_office.execute("ppt_write", {"slide_index": 1, "find_text": "old"})["error_code"],
            "INVALID_PARAMS",  # missing replace_text!
        )
        self.assertEqual(
            win_office.execute("ppt_write", {"slide_index": 1, "target": "footer", "text": "x"})["error_code"],
            "INVALID_PARAMS",
        )
        self.assertEqual(win_office.execute("ppt_add_slide", {})["error_code"], "INVALID_PARAMS")  # missing content/layout!

        # Normalization: hex color gets leading '#', relative paths become absolute, unified `name` maps to suite key, options flatten
        act, cleaned = win_office.validate_office_request(
            "excel_format",
            {
                "name": "Budget",
                "range": "A1:D1",
                "options": {"bg_color": "1E3A8A", "font_color": "#FFF"},
                "file_path": "demo.xlsx",
                "save_as": "out.xlsx",
                "sheet": None,
            },
        )
        self.assertEqual(act, "excel_format")
        self.assertEqual(cleaned["workbook"], "Budget")
        self.assertEqual(cleaned["bg_color"], "#1E3A8A")
        self.assertEqual(cleaned["font_color"], "#FFF")
        self.assertTrue(os.path.isabs(cleaned["file_path"]))
        self.assertTrue(os.path.isabs(cleaned["save_as"]))
        self.assertNotIn("sheet", cleaned)

        # Compact 13-parameter gui_office schema (no save/keep_open/44-param bloat!)
        import inspect
        office_params = inspect.signature(mcp_server.gui_office).parameters
        self.assertEqual(len(office_params), 13, f"Expected compact 13-param gui_office, got {list(office_params)}")
        self.assertNotIn("save", office_params)
        self.assertNotIn("keep_open", office_params)
        _, cleaned_w = win_office.validate_office_request("excel_write", {"range": "D2:D4", "values": '["=B2*C2", "=B3*C3"]'})
        self.assertEqual(cleaned_w["values"], ["=B2*C2", "=B3*C3"])
        # Top-level `values` on word_insert maps cleanly to `table_data`; top-level `text` on ppt_add_slide maps to `body`
        _, cleaned_wi = win_office.validate_office_request("word_insert", {"name": "Doc1", "values": [["A", "B"], ["1", "2"]]})
        self.assertEqual(cleaned_wi["document"], "Doc1")
        self.assertEqual(cleaned_wi["table_data"], [["A", "B"], ["1", "2"]])
        _, cleaned_pa = win_office.validate_office_request("ppt_add_slide", {"name": "Deck1", "text": "Slide Body"})
        self.assertEqual(cleaned_pa["presentation"], "Deck1")
        self.assertEqual(cleaned_pa["body"], "Slide Body")

        # ppt_write accepts intuitive `title`/`body`/`notes` aliases when `text` omitted
        _, cleaned_p = win_office.validate_office_request("ppt_write", {"slide_index": 1, "options": {"target": "title", "body": "New Title"}})
        self.assertEqual(cleaned_p["text"], "New Title")
        self.assertEqual(cleaned_p["target"], "title")

    def test_office_mock_rpc_excel_word_ppt_degradation_and_elevated_fallback(self):
        from unittest import mock

        seen_calls: list[tuple[str, dict]] = []

        def fake_call_office(op, params=None, timeout=20.0):
            p = dict(params or {})
            seen_calls.append((op, p))
            act = p.get("action")
            if act == "excel_read":
                return {
                    "ok": True,
                    "workbook": "Q4.xlsx",
                    "sheet": "Summary",
                    "address": "A1:C3",
                    "rows": 3,
                    "cols": 3,
                    "values": [["Item", "Qty", "Total"], ["Pen", 10, 50], ["Book", 2, 40]],
                    "formulas": [["Item", "Qty", "Total"], ["Pen", 10, "=B2*5"], ["Book", 2, "=B3*20"]],
                }
            if act == "excel_write":
                return {"ok": True, "workbook": "Q4.xlsx", "sheet": "Summary", "written_range": "A4:C4", "rows_written": 1, "cols_written": 3, "saved": False}
            if act == "word_replace":
                return {"ok": True, "document": "Report.docx", "replaced_count": 3, "saved": False}
            if act == "ppt_add_slide":
                return {"ok": True, "presentation": "Deck.pptx", "slide_index": 4, "slide_count": 4, "saved": False}
            if act == "status":
                return {
                    "ok": True,
                    "available": True,
                    "running": True,
                    "wps_mode": True,
                    "wps_note": "WPS Office COM ProgID detected.",
                    "installed": {"excel": "Ket.Application", "word": "KWps.Application", "powerpoint": None},
                    "excel": [{"name": "Book1", "saved": False, "active_sheet": "Sheet1", "sheets": ["Sheet1"]}],
                    "word": [],
                    "powerpoint": [],
                    "protected_view": [{"app": "excel", "caption": "Download.xlsx", "source": "Download.xlsx"}],
                }
            if act == "word_read":
                return {"ok": False, "protected_view": True, "error_code": "OFFICE_PROTECTED_VIEW", "error": "Protected View"}
            if act == "excel_format":
                return {"ok": False, "error_code": "OFFICE_BUSY_EDITING", "error": "Excel busy editing"}
            if act == "excel_save":
                return {"ok": False, "error_code": "OFFICE_UNSAVED_NEEDS_SAVE_AS", "error": "Pass save_as"}
            if act == "ppt_read":
                return {"ok": False, "running": False, "error_code": "OFFICE_NOT_RUNNING", "error": "PowerPoint not running"}
            return {"ok": False, "office_available": False, "error_code": "OFFICE_NOT_INSTALLED", "error": "Not installed"}

        with mock.patch.object(ps_worker, "call_office", side_effect=fake_call_office), \
            mock.patch.object(desktop_scope, "is_elevated", return_value=False):
            r_ex = mcp_server.gui_office(action="excel_read", name="Q4", sheet="Summary", range="A1:C3", options={"include_formulas": True})
            self.assertTrue(r_ex["ok"])
            self.assertEqual(r_ex["values"][1][2], 50)
            self.assertEqual(r_ex["formulas"][1][2], "=B2*5")

            r_wr = mcp_server.gui_office(action="excel_write", name="Q4", range="A4", values=[["Total", "=SUM(B2:B3)", "=SUM(C2:C3)"]])
            self.assertTrue(r_wr["ok"])
            self.assertEqual(r_wr["written_range"], "A4:C4")

            r_wd = mcp_server.gui_office(action="word_replace", name="Report", options={"find_text": "2025", "replace_text": "2026"})
            self.assertTrue(r_wd["ok"])
            self.assertEqual(r_wd["replaced_count"], 3)

            r_pp = mcp_server.gui_office(action="ppt_add_slide", name="Deck", options={"title": "Summary", "body": "Key metrics", "notes": "Speak clearly"})
            self.assertTrue(r_pp["ok"])
            self.assertEqual(r_pp["slide_count"], 4)

            # WPS & Protected View / Busy Editing / Unsaved degradation codes
            r_st = mcp_server.gui_office(action="status")
            self.assertTrue(r_st["ok"] and r_st["wps_mode"])
            self.assertIn("wps_note", r_st)
            self.assertEqual(len(r_st["protected_view"]), 1)

            self.assertEqual(mcp_server.gui_office(action="word_read")["error_code"], "OFFICE_PROTECTED_VIEW")
            self.assertEqual(mcp_server.gui_office(action="excel_format", range="A1", options={"bold": True})["error_code"], "OFFICE_BUSY_EDITING")
            self.assertEqual(mcp_server.gui_office(action="excel_save")["error_code"], "OFFICE_UNSAVED_NEEDS_SAVE_AS")

        # Elevated fallback: Medium-Integrity worker sees OFFICE_NOT_RUNNING, elevated warm worker attaches to Admin PowerPoint!
        with mock.patch.object(desktop_scope, "is_elevated", return_value=True), \
            mock.patch.object(ps_worker, "call_office", return_value={"ok": False, "running": False, "error_code": "OFFICE_NOT_RUNNING"}), \
            mock.patch.object(ps_worker, "status", return_value={"alive": True}), \
            mock.patch.object(ps_worker, "call", return_value={"ok": True, "presentation": "AdminDeck.pptx", "slide_count": 2, "slides": []}) as m_elev:
            r_elev = win_office.execute("ppt_read", {})
            self.assertTrue(r_elev["ok"])
            self.assertEqual(r_elev["presentation"], "AdminDeck.pptx")
            self.assertEqual(r_elev.get("integrity_note"), "attached_elevated_office")
            m_elev.assert_called_once()

    def test_office_facade_in_gui_script_zero_lease_esc_guard_and_audit_redaction(self):
        from unittest import mock

        audit_entries: list[dict] = []

        def fake_record_action(**kwargs):
            audit_entries.append(dict(kwargs))
            return kwargs

        def fake_call_office(op, params=None, timeout=20.0):
            p = dict(params or {})
            act = p.get("action")
            if act == "excel_read":
                return {"ok": True, "workbook": "Sales.xlsx", "sheet": "Q1", "values": [["SKU", "Rev"], ["A1", 100], ["B2", 250]]}
            if act == "word_insert":
                return {"ok": True, "document": "Brief.docx", "inserted": "paragraph", "paragraph_count": 5, "saved": False}
            if act == "ppt_write":
                return {"ok": True, "presentation": "Pitch.pptx", "slide_index": 1, "updated": "title", "saved": False}
            return {"ok": True, "action": act}

        code = """
ex = gui.office.excel_read(workbook="Sales.xlsx", sheet="Q1")
total = sum(row[1] for row in ex.values[1:])
w = gui.office.word_insert(document="Brief.docx", text=f"TOP_SECRET_REVENUE_{total}", style="Heading 2")
p = gui.office.ppt_write(presentation="Pitch.pptx", slide_index=1, target="title", text=f"CONFIDENTIAL_TITLE_{total}")
return {"total": total, "word_ok": w.ok, "ppt_updated": p.updated}
"""
        with mock.patch.object(ps_worker, "call_office", side_effect=fake_call_office), \
            mock.patch.object(gui_audit, "record_action", side_effect=fake_record_action):
            res = self._parse_mcp_json(
                mcp_server.gui_script(code=code, task="后台Office流水线", session_id="sess-r4-office", options={"restore_focus": False})
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["result"], {"total": 350, "word_ok": True, "ppt_updated": "title"})
            # Background Office COM must NOT acquire exclusive mouse lease (`mutating_count == 0`)!
            self.assertEqual(res["action_count"], 3)
            self.assertEqual(res["mutating_count"], 0)
            self.assertTrue(gui_overlay.status()["lease"]["available"])

            # Redacted audit log must record gui_office writes WITHOUT leaking raw secret text!
            office_audits = [e for e in audit_entries if e.get("tool") == "gui_office"]
            self.assertEqual(len(office_audits), 2)
            for entry in office_audits:
                s = str(entry.get("summary") or "")
                self.assertNotIn("TOP_SECRET_REVENUE", s)
                self.assertNotIn("CONFIDENTIAL_TITLE", s)
                self.assertIn("text_len=", s)

            # Self-documenting TypeError signature hint on OfficeFacade
            bad_sig = self._parse_mcp_json(
                mcp_server.gui_script(code="gui.office.excel_format()", task="检查Office签名提示", session_id="sess-r4-office")
            )
            self.assertFalse(bad_sig["ok"])
            self.assertIn("Signature: gui.office.excel_format(", bad_sig["error"])

        # Direct audit redaction check for values/find_text/replace_text/file_path
        red = gui_audit.redact_summary(
            "gui_office",
            {
                "action": "excel_write",
                "workbook": "Budget.xlsx",
                "range": "A1:B2",
                "values": [["SalarySecret", 999999]],
                "find_text": "Password123",
                "replace_text": "NewSecret456",
                "file_path": r"C:\PrivateFolder\Confidential\Budget.xlsx",
                "save_as": r"C:\PrivateFolder\Confidential\Budget_v2.xlsx",
            },
        )
        self.assertNotIn("SalarySecret", red)
        self.assertNotIn("Password123", red)
        self.assertNotIn("NewSecret456", red)
        self.assertNotIn("PrivateFolder", red)
        self.assertIn("values_rows=1", red)
        self.assertIn("file_path=Budget.xlsx", red)
        self.assertIn("save_as=Budget_v2.xlsx", red)

        # Physical Esc cancellation must block gui_office immediately
        gui_overlay.trigger_cancel("esc", release_inputs=False)
        blocked = mcp_server.gui_office(action="status")
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked.get("user_interrupted"))
        gui_overlay.resume(force=True)

    def test_global_overview_office_channel_fast_idle_and_live_open(self):
        from unittest import mock

        # 1) No Office window open -> channels["office"] completes in <50ms WITHOUT calling ps_worker.call_office!
        idle_wins = [{"id": "w-101", "app": "notepad.exe", "title": "Untitled - Notepad", "pid": 101, "minimized": False}]
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, idle_wins, None)), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=101), \
            mock.patch.object(desktop_scope, "normalize_top_level_hwnd", return_value=101), \
            mock.patch.object(ps_worker, "call_office") as m_office:
            t0 = time.perf_counter()
            ov_idle = mcp_server.gui_list_windows(include_context=True, include_cdp=False)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertTrue(ov_idle["ok"])
            m_office.assert_not_called()
            self.assertLess(dt_ms, 150.0)
            off = ov_idle["channels"]["office"]
            self.assertFalse(off["running"])
            self.assertEqual(off["excel"], [])
            self.assertEqual(off["word"], [])
            self.assertEqual(off["powerpoint"], [])

        # 2) Excel & Word open -> channels["office"] returns compact open workbook/doc overview
        office_wins = [
            {"id": "w-201", "app": "EXCEL.EXE", "title": "Book1 - Excel", "pid": 201, "minimized": False},
            {"id": "w-202", "app": "WINWORD.EXE", "title": "Plan.docx - Word", "pid": 202, "minimized": False},
        ]
        fake_status = {
            "ok": True,
            "available": True,
            "running": True,
            "wps_mode": False,
            "installed": {"excel": "Excel.Application", "word": "Word.Application", "powerpoint": "PowerPoint.Application"},
            "excel": [{"name": "Book1", "full_path": "Book1", "saved": False, "active_sheet": "Sheet1", "sheets": ["Sheet1", "Q4"]}],
            "word": [{"name": "Plan.docx", "full_path": r"C:\Docs\Plan.docx", "saved": True, "paragraph_count": 42, "table_count": 2}],
            "powerpoint": [],
            "protected_view": [],
        }
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, office_wins, None)), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=201), \
            mock.patch.object(desktop_scope, "normalize_top_level_hwnd", return_value=201), \
            mock.patch.object(ps_worker, "call_office", return_value=fake_status) as m_office_live:
            ov_live = mcp_server.gui_list_windows(include_context=True, include_cdp=False)
            self.assertTrue(ov_live["ok"])
            m_office_live.assert_called_once()
            off_live = ov_live["channels"]["office"]
            self.assertTrue(off_live["running"])
            self.assertEqual(off_live["excel"][0]["name"], "Book1")
            self.assertEqual(off_live["excel"][0]["saved"], False)
            self.assertEqual(off_live["word"][0]["name"], "Plan.docx")
            self.assertEqual(off_live["word"][0]["paragraph_count"], 42)

    def test_office_only_worker_loopback_auth_handshake_and_ping(self):
        """Verify `win_worker.ps1 -OfficeOnly -ConnectPort -AuthFile` token handshake & ping RPC."""
        import secrets

        token = secrets.token_urlsafe(24)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = int(srv.getsockname()[1])
        srv.listen(1)
        srv.settimeout(12.0)

        proc = None
        conn = None
        with tempfile.TemporaryDirectory(prefix="wgui-office-auth-") as tmp:
            auth_file = Path(tmp) / "tok.txt"
            auth_file.write_text(token, encoding="ascii")
            try:
                proc = subprocess.Popen(
                    [
                        "powershell",
                        "-NoProfile",
                        "-NonInteractive",
                        "-ExecutionPolicy",
                        "Bypass",
                        "-File",
                        str(SCRIPTS_DIR / "win_worker.ps1"),
                        "-OfficeOnly",
                        "-ConnectPort",
                        str(port),
                        "-AuthFile",
                        str(auth_file),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                conn, addr = srv.accept()
                self.assertEqual(addr[0], "127.0.0.1")
                conn.settimeout(10.0)
                f = conn.makefile("rwb", buffering=0)

                hello_raw = f.readline().decode("utf-8").strip()
                hello = json.loads(hello_raw)
                self.assertTrue(hello.get("ready"))
                self.assertTrue(hello.get("office_only"))
                self.assertEqual(hello.get("auth"), token)
                # Worker must delete single-use auth file right after reading!
                self.assertFalse(auth_file.exists())

                # Ping RPC
                f.write((json.dumps({"id": 1, "op": "ping", "params": {}}) + "\n").encode("utf-8"))
                pong = json.loads(f.readline().decode("utf-8").strip())
                self.assertEqual(pong["id"], 1)
                self.assertTrue(pong["result"]["ok"])
                self.assertTrue(pong["result"]["office_only"])

                # Office status RPC (works even on CI runners without Office installed!)
                f.write((json.dumps({"id": 2, "op": "office", "params": {"action": "status"}}) + "\n").encode("utf-8"))
                st = json.loads(f.readline().decode("utf-8").strip())
                self.assertEqual(st["id"], 2)
                self.assertTrue(st["result"]["ok"])
                self.assertIn("installed", st["result"])
                self.assertIn("excel", st["result"])
                self.assertIn("word", st["result"])
                self.assertIn("powerpoint", st["result"])
            finally:
                try:
                    srv.close()
                except Exception:
                    pass
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if proc is not None and proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=3)
                    except Exception:
                        pass


# ---------------------------------------------------------------------------
# Group 14: v2.5.0-r6 Optional MV3 Browser Extension, uvx Packaging & Multi-Client Setup
# ---------------------------------------------------------------------------
class TestGroup14V25R6BrowserExtensionAndPackaging(unittest.TestCase):
    def setUp(self):
        browser_ext_bridge.reset()

    def tearDown(self):
        browser_ext_bridge.reset()
        _reset_gui_overlay_defaults()

    @staticmethod
    def _asgi_request(
        app,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        client_host: str = "127.0.0.1",
        query_string: bytes = b"",
    ) -> tuple[int, dict[str, str], bytes]:
        import anyio

        async def _run():
            raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method.upper(),
                "scheme": "http",
                "path": path,
                "raw_path": path.encode("ascii"),
                "query_string": query_string,
                "headers": raw_headers,
                "client": (client_host, 54321),
                "server": ("127.0.0.1", 18765),
            }
            sent_body = False

            async def receive():
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return {"type": "http.disconnect"}

            status_code = 0
            resp_headers: dict[str, str] = {}
            chunks: list[bytes] = []

            async def send(msg):
                nonlocal status_code
                if msg["type"] == "http.response.start":
                    status_code = int(msg["status"])
                    for k, v in msg.get("headers", []):
                        resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
                elif msg["type"] == "http.response.body":
                    chunks.append(msg.get("body", b""))

            await app(scope, receive, send)
            return status_code, resp_headers, b"".join(chunks)

        return anyio.run(_run)

    def test_extension_manifest_assets_and_url_redaction(self):
        ext_dir = PLUGIN_ROOT / "extensions" / "browser-bridge"
        for fname in ("manifest.json", "background.js", "popup.html", "popup.js", "README.md"):
            self.assertTrue((ext_dir / fname).is_file(), f"Missing extension asset: {fname}")

        manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("manifest_version"), 3)
        self.assertTrue(str(manifest.get("version") or "").startswith("2."), manifest)
        self.assertIn("http://127.0.0.1/*", manifest.get("host_permissions", []))
        self.assertEqual(manifest.get("background", {}).get("service_worker"), "background.js")

        # Heartbeat strips query-string secrets from reported tab URLs
        browser_ext_bridge.handle_poll(
            client_info={
                "browser": "Chrome",
                "extension_version": "2.5.0",
                "tabs": [
                    {
                        "id": "tab-1",
                        "title": "Secret Page",
                        "url": "https://example.com/app?token=supersecret&api_key=123",
                        "active": True,
                    }
                ],
            },
            wait_ms=0,
        )
        st = browser_ext_bridge.quick_status()
        self.assertTrue(st["connected"])
        self.assertEqual(st["tab_count"], 1)
        self.assertEqual(st["tabs"][0]["url"], "https://example.com/app")
        self.assertNotIn("supersecret", json.dumps(st))

    def test_extension_fast_handshake_abort_reconnect_and_popup_states(self):
        """Verify MV3 extension fast wait_ms=0 handshake on cold wake/reconnect, AbortController
        cancellation of in-flight 20s long-polls & 3s backoff, stale /ext/reply suppression,
        prevCfg.token disconnect fallback, server-side poll/disconnect epoch superseding
        (zero command theft & zero ghost resurrection), and popup.js 4-state + uiEpoch handlers.
        """
        import shutil

        # --- Part A: Server-side browser_ext_bridge superseding & non-resurrection ---
        browser_ext_bridge.reset()

        # A1. Reconnect with same client_id supersedes old long-poll -> live poll receives command, old poll steals NOTHING
        dead_out: dict[str, Any] = {}
        live_out: dict[str, Any] = {}
        call_out: dict[str, Any] = {}

        def _run_dead_poll():
            dead_out["res"] = browser_ext_bridge.handle_poll(
                client_info={"client_id": "prof-1", "browser": "Chrome", "extension_version": "2.6.4", "tabs": []},
                wait_ms=8000,
            )

        def _run_live_poll():
            live_out["res"] = browser_ext_bridge.handle_poll(
                client_info={"client_id": "prof-1", "browser": "Chrome", "extension_version": "2.6.4", "tabs": []},
                wait_ms=8000,
            )
            cmd = (live_out["res"] or {}).get("command")
            if isinstance(cmd, dict) and cmd.get("id"):
                browser_ext_bridge.handle_reply(cmd["id"], {"ok": True, "value": "live-ok"})

        t_dead = threading.Thread(target=_run_dead_poll, daemon=True)
        t_dead.start()
        time.sleep(0.06)

        # Fast handshake wait_ms=0 immediately retires t_dead with superseded=True
        hs = browser_ext_bridge.handle_poll(
            client_info={"client_id": "prof-1", "browser": "Chrome", "extension_version": "2.6.4", "tabs": []},
            wait_ms=0,
        )
        self.assertTrue(hs["ok"] and hs["command"] is None)
        t_dead.join(timeout=1.0)
        self.assertFalse(t_dead.is_alive(), "Superseded long-poll thread did not exit promptly")
        self.assertTrue(dead_out["res"].get("superseded"), dead_out)
        self.assertIsNone(dead_out["res"].get("command"))

        # Now start live long-poll and dispatch a command -> live poll gets it cleanly!
        t_live = threading.Thread(target=_run_live_poll, daemon=True)
        t_live.start()
        time.sleep(0.06)
        call_out["res"] = browser_ext_bridge.call("get_text", {}, timeout_s=3.0)
        t_live.join(timeout=1.0)
        self.assertTrue(call_out["res"]["ok"], call_out)
        self.assertEqual(call_out["res"].get("value"), "live-ok")

        # A2. Explicit disconnect immediately wakes long-poll without resurrecting is_connected(),
        #     and a late orphaned handle_reply after disconnect also does NOT resurrect is_connected().
        disc_poll_out: dict[str, Any] = {}

        def _run_disc_poll():
            disc_poll_out["res"] = browser_ext_bridge.handle_poll(
                client_info={"client_id": "prof-1", "browser": "Chrome", "extension_version": "2.6.4", "tabs": []},
                wait_ms=5000,
            )

        t_disc = threading.Thread(target=_run_disc_poll, daemon=True)
        t_disc.start()
        time.sleep(0.06)
        self.assertTrue(browser_ext_bridge.is_connected())
        browser_ext_bridge.handle_disconnect()
        t_disc.join(timeout=1.0)
        self.assertFalse(t_disc.is_alive(), "Long-poll thread did not exit immediately on disconnect")
        self.assertTrue(disc_poll_out["res"].get("superseded"), disc_poll_out)
        self.assertFalse(browser_ext_bridge.is_connected(), "Old long-poll resurrected connection after disconnect!")

        late_rep = browser_ext_bridge.handle_reply("orphan-cmd-1", {"ok": True}, tabs=[{"id": "1", "title": "Late", "url": "https://x.local"}])
        self.assertFalse(late_rep["delivered"])
        self.assertFalse(browser_ext_bridge.is_connected(), "Orphaned late handle_reply resurrected connection after disconnect!")

        # --- Part B: Client-side background.js & popup.js in Node.js VM ---
        if not shutil.which("node"):
            self.skipTest("node not installed")

        ext_dir = PLUGIN_ROOT / "extensions" / "browser-bridge"
        harness_js = r"""
const fs = require('fs');
const vm = require('vm');

const bgSrc = fs.readFileSync(process.argv[1], 'utf8');
const popupSrc = fs.readFileSync(process.argv[2], 'utf8');

let stored = { enabled: true, baseUrl: 'http://127.0.0.1:18765', token: 'tok-initial' };
let onMessageHandler = null;
const badges = [];
const pollLog = [];
const disconnectLog = [];
const replyLog = [];
let abortedLongPolls = 0;
let fetchMode = 'normal'; // 'normal' | 'fail_once' | 'command_slow'
let failNextPoll = false;

const chromeMock = {
  runtime: {
    onInstalled: { addListener() {} },
    onStartup: { addListener() {} },
    onMessage: { addListener(fn) { onMessageHandler = fn; } },
  },
  alarms: { create() {}, onAlarm: { addListener() {} } },
  action: {
    setBadgeText(o) { badges.push(o.text); },
    setBadgeBackgroundColor() {},
  },
  storage: {
    local: {
      get: async (defaults) => ({ ...defaults, ...stored }),
      set: async (next) => { stored = { ...stored, ...next }; },
    },
  },
  tabs: {
    onUpdated: { addListener() {} },
    onRemoved: { addListener() {} },
    query: async () => [{ id: 1, title: 'Demo', url: 'https://example.com/', active: true, discarded: false, windowId: 1 }],
  },
  debugger: {
    onDetach: { addListener() {} },
    onEvent: { addListener() {} },
  },
};

function fakeFetch(url, opts = {}) {
  const auth = (opts.headers && opts.headers.Authorization) || '';
  if (url.endsWith('/ext/disconnect')) {
    disconnectLog.push({ url, auth });
    return Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true }) });
  }
  if (url.endsWith('/ext/reply')) {
    replyLog.push({ url, auth, body: JSON.parse(opts.body || '{}') });
    return Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true }) });
  }
  const body = JSON.parse(opts.body || '{}');
  pollLog.push({
    wait_ms: body.wait_ms,
    auth,
    client_id: body.client_info && body.client_info.client_id,
  });
  if (failNextPoll) {
    failNextPoll = false;
    return Promise.resolve({ ok: false, status: 503, json: async () => ({}) });
  }
  if (fetchMode === 'command_slow' && body.wait_ms === 0) {
    fetchMode = 'normal';
    return Promise.resolve({
      ok: true,
      status: 200,
      json: async () => ({ ok: true, command: { id: 'cmd-slow-1', action: 'console_logs', params: {} } }),
    });
  }
  if (body.wait_ms === 0) {
    return Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true, command: null }) });
  }
  return new Promise((_resolve, reject) => {
    const sig = opts.signal;
    const onAb = () => {
      abortedLongPolls += 1;
      const e = new Error('Aborted');
      e.name = 'AbortError';
      reject(e);
    };
    if (sig && sig.aborted) { onAb(); return; }
    if (sig) sig.addEventListener('abort', onAb, { once: true });
  });
}

const bgCtx = {
  chrome: chromeMock,
  fetch: fakeFetch,
  navigator: { userAgent: 'Chrome/130.0' },
  URL,
  AbortController,
  Promise,
  Set,
  Map,
  Symbol,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Math,
  Date,
  JSON,
  Error,
  RegExp,
  setTimeout,
  clearTimeout,
};
vm.createContext(bgCtx);
vm.runInContext(bgSrc, bgCtx);

function sendMsg(msg) {
  return new Promise((resolve) => {
    onMessageHandler(msg, {}, (resp) => resolve(resp));
  });
}

(async () => {
  // 1. Cold wake via get_state auto-starts pollLoop -> immediate wait_ms=0 handshake (with client_id) -> wait_ms=20000
  const stWake = await sendMsg({ type: 'get_state' });
  await new Promise((r) => setTimeout(r, 40));
  const stAfterWake = await sendMsg({ type: 'get_state' });

  // 2. save_config with updated token aborts in-flight 20s long-poll and immediately runs new wait_ms=0 handshake
  const saveRes = await sendMsg({
    type: 'save_config',
    enabled: true,
    baseUrl: 'http://127.0.0.1:18765',
    token: 'tok-updated',
  });
  await new Promise((r) => setTimeout(r, 40));
  const stAfterSave = await sendMsg({ type: 'get_state' });

  // 3. Error backoff (3000ms) is aborted immediately when user clicks Save & Connect
  failNextPoll = true;
  await sendMsg({ type: 'save_config', enabled: true, baseUrl: 'http://127.0.0.1:18765', token: 'tok-err' });
  await new Promise((r) => setTimeout(r, 40));
  const stInBackoff = await sendMsg({ type: 'get_state' });
  const t0 = Date.now();
  await sendMsg({ type: 'save_config', enabled: true, baseUrl: 'http://127.0.0.1:18765', token: 'tok-recovered' });
  await new Promise((r) => setTimeout(r, 40));
  const backoffAbortMs = Date.now() - t0;
  const stRecovered = await sendMsg({ type: 'get_state' });

  // 4. Stale executeCommand suppressed from posting /ext/reply after disable
  const origExec = bgCtx.executeCommand;
  bgCtx.executeCommand = async () => {
    await new Promise((r) => setTimeout(r, 80));
    return { ok: true };
  };
  fetchMode = 'command_slow';
  await sendMsg({ type: 'save_config', enabled: true, baseUrl: 'http://127.0.0.1:18765', token: 'tok-slow' });
  await new Promise((r) => setTimeout(r, 20));
  // Disable with empty token while slow command is in flight -> must use prevCfg.token for /ext/disconnect and block late /ext/reply!
  const offRes = await sendMsg({
    type: 'save_config',
    enabled: false,
    baseUrl: 'http://127.0.0.1:18765',
    token: '',
  });
  await new Promise((r) => setTimeout(r, 110));
  const stAfterOff = await sendMsg({ type: 'get_state' });
  bgCtx.executeCommand = origExec;

  // 5. Missing token & non-loopback rejection in save_config / get_state
  const noTokRes = await sendMsg({
    type: 'save_config',
    enabled: true,
    baseUrl: 'http://127.0.0.1:18765',
    token: '',
  });
  const stNoTok = await sendMsg({ type: 'get_state' });
  const badUrlRes = await sendMsg({
    type: 'save_config',
    enabled: true,
    baseUrl: 'http://192.168.1.9:18765',
    token: 'tok-x',
  });

  // 6. Exercise real popup.js handlers: initial get_state, saveBtn (missing-token instant err, no 200ms flash), testBtn dot update, uiEpoch stale callback drop, chrome.runtime.lastError
  const listeners = {};
  const els = {
    enabled: { checked: false },
    baseUrl: { value: '' },
    token: { value: '' },
    dot: { className: 'dot' },
    msg: { textContent: '' },
    saveBtn: { addEventListener(ev, fn) { listeners['save_' + ev] = fn; } },
    testBtn: { addEventListener(ev, fn) { listeners['test_' + ev] = fn; } },
  };
  const pendingSendCallbacks = [];
  const popRuntime = {
    lastError: null,
    sendMessage(msg, cb) { pendingSendCallbacks.push({ msg, cb }); },
  };
  const popCtx = {
    document: { getElementById: (id) => els[id] },
    window: { addEventListener(ev, fn) { listeners['win_' + ev] = fn; } },
    chrome: { runtime: popRuntime },
    setTimeout,
    clearTimeout,
    Boolean,
    String,
  };
  vm.createContext(popCtx);
  vm.runInContext(popupSrc, popCtx);

  const states = {};
  // Stale initial get_state callback arrives AFTER user clicks testBtn -> uiEpoch must drop stale callback!
  const initCall = pendingSendCallbacks.shift();
  els.enabled.checked = true;
  listeners.test_click();
  const testCall = pendingSendCallbacks.shift();
  const dotWhileTesting = els.dot.className;
  // Fire stale init callback -> must be ignored!
  initCall.cb({ enabled: false, baseUrl: 'http://127.0.0.1:18765', token: '', connected: false, connecting: false, lastError: '' });
  const msgAfterStale = els.msg.textContent;
  // Now fire test response -> updates both dot and message!
  testCall.cb({ ok: true, status: { connected: true, tab_count: 5 } });
  states.afterTestOk = { dot: els.dot.className, msg: els.msg.textContent };

  // saveBtn with empty token gets immediate lastError from save_config response (zero amber flash!)
  els.enabled.checked = true;
  els.baseUrl.value = 'http://127.0.0.1:18765';
  els.token.value = '';
  listeners.save_click();
  const saveCall = pendingSendCallbacks.shift();
  saveCall.cb({ ok: true, connected: false, connecting: false, lastError: 'Missing Bearer token (copy from http_token.txt).' });
  states.afterSaveNoTok = { dot: els.dot.className, msg: els.msg.textContent };

  // chrome.runtime.lastError handling in testBtn
  listeners.test_click();
  const testErrCall = pendingSendCallbacks.shift();
  popRuntime.lastError = { message: 'SW sleeping' };
  testErrCall.cb(undefined);
  popRuntime.lastError = null;
  states.afterLastErr = { dot: els.dot.className, msg: els.msg.textContent };

  // Direct 4-state renderStatus verification
  popCtx.renderStatus(true, true, '', false);
  states.connected = { dot: els.dot.className, msg: els.msg.textContent };
  popCtx.renderStatus(false, false, '', false);
  states.disabled = { dot: els.dot.className, msg: els.msg.textContent };
  popCtx.renderStatus(false, true, '', true);
  states.connecting = { dot: els.dot.className, msg: els.msg.textContent };
  popCtx.renderStatus(false, true, 'HTTP 401', false);
  states.error = { dot: els.dot.className, msg: els.msg.textContent };

  listeners.win_unload();
  bgCtx.stopPollLoop();
  console.log(JSON.stringify({
    stWake,
    stAfterWake,
    saveRes,
    stAfterSave,
    stInBackoff,
    backoffAbortMs,
    stRecovered,
    offRes,
    stAfterOff,
    noTokRes,
    stNoTok,
    badUrlRes,
    pollLog,
    disconnectLog,
    replyLog,
    abortedLongPolls,
    badges,
    dotWhileTesting,
    msgAfterStale,
    states,
  }));
  process.exit(0);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", harness_js, str(ext_dir / "background.js"), str(ext_dir / "popup.js")],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout.strip().splitlines()[-1])

        # 1. Cold wake initiates connecting -> wait_ms=0 handshake with stable client_id -> connected=True + wait_ms=20000
        self.assertTrue(data["stWake"]["connecting"], data["stWake"])
        self.assertTrue(data["stAfterWake"]["connected"], data["stAfterWake"])
        self.assertEqual(data["stAfterWake"]["lastError"], "")
        self.assertEqual(data["pollLog"][0]["wait_ms"], 0)
        self.assertEqual(data["pollLog"][0]["auth"], "Bearer tok-initial")
        self.assertTrue(str(data["pollLog"][0]["client_id"] or "").startswith("ext-"))
        self.assertEqual(data["pollLog"][1]["wait_ms"], 20000)
        self.assertEqual(data["pollLog"][1]["client_id"], data["pollLog"][0]["client_id"])

        # 2. save_config aborted in-flight 20s long-poll and performed fresh wait_ms=0 handshake with new token
        self.assertTrue(data["saveRes"]["ok"])
        self.assertTrue(data["stAfterSave"]["connected"], data["stAfterSave"])
        self.assertGreaterEqual(data["abortedLongPolls"], 2)
        self.assertTrue(any(p["wait_ms"] == 0 and p["auth"] == "Bearer tok-updated" for p in data["pollLog"]))
        self.assertTrue(any(p["wait_ms"] == 20000 and p["auth"] == "Bearer tok-updated" for p in data["pollLog"]))

        # 3. 3000ms error backoff aborted immediately on reconnect
        self.assertIn("HTTP 503", data["stInBackoff"]["lastError"])
        self.assertLess(data["backoffAbortMs"], 1000, f"Expected immediate backoff abort, got {data['backoffAbortMs']}ms")
        self.assertTrue(data["stRecovered"]["connected"], data["stRecovered"])

        # 4. Disabling during slow command suppresses late /ext/reply AND falls back to prevCfg.token for /ext/disconnect
        self.assertTrue(data["offRes"]["ok"])
        self.assertFalse(data["stAfterOff"]["connected"])
        self.assertFalse(data["stAfterOff"]["enabled"])
        self.assertEqual(data["stAfterOff"]["lastError"], "")
        self.assertEqual(data["replyLog"], [], f"Stale /ext/reply leaked after disable: {data['replyLog']}")
        self.assertTrue(any(d["auth"] == "Bearer tok-slow" for d in data["disconnectLog"]), data["disconnectLog"])

        # 5. Missing token & non-loopback rejection + badge transitions
        self.assertTrue(data["noTokRes"]["ok"])
        self.assertIn("Missing Bearer token", data["noTokRes"]["lastError"])
        self.assertIn("Missing Bearer token", data["stNoTok"]["lastError"])
        self.assertFalse(data["badUrlRes"]["ok"])
        self.assertIn("loopback", data["badUrlRes"]["error"])
        for expected_badge in ("...", "ON", "", "!"):
            self.assertIn(expected_badge, data["badges"], data["badges"])

        # 6. popup.js handlers & 4-state rendering
        self.assertEqual(data["dotWhileTesting"], "dot pending")
        self.assertIn("Testing", data["msgAfterStale"])
        self.assertEqual(data["states"]["afterTestOk"]["dot"], "dot on")
        self.assertIn("Connected=true", data["states"]["afterTestOk"]["msg"])
        self.assertEqual(data["states"]["afterSaveNoTok"]["dot"], "dot err")
        self.assertIn("Missing Bearer token", data["states"]["afterSaveNoTok"]["msg"])
        self.assertEqual(data["states"]["afterLastErr"]["dot"], "dot err")
        self.assertIn("SW sleeping", data["states"]["afterLastErr"]["msg"])
        self.assertEqual(data["states"]["connected"]["dot"], "dot on")
        self.assertIn("Connected", data["states"]["connected"]["msg"])
        self.assertEqual(data["states"]["disabled"]["dot"], "dot")
        self.assertIn("disabled", data["states"]["disabled"]["msg"])
        self.assertEqual(data["states"]["connecting"]["dot"], "dot pending")
        self.assertIn("Connecting", data["states"]["connecting"]["msg"])
        self.assertNotIn("disabled", data["states"]["connecting"]["msg"])
        self.assertEqual(data["states"]["error"]["dot"], "dot err")
        self.assertIn("HTTP 401", data["states"]["error"]["msg"])

    def test_extension_http_asgi_auth_origin_and_cors(self):
        token = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"
        app = mcp_server._build_http_app(token)
        ext_origin = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"

        # 1. Non-loopback client rejected with 403
        st, _, _ = self._asgi_request(
            app, "GET", "/ext/status",
            headers={"Authorization": f"Bearer {token}"},
            client_host="192.168.1.42",
        )
        self.assertEqual(st, 403)

        # 2. Web origin rejected with 403 on both /ext/status and OPTIONS preflight
        st, _, _ = self._asgi_request(
            app, "GET", "/ext/status",
            headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"},
        )
        self.assertEqual(st, 403)
        st, _, _ = self._asgi_request(
            app, "OPTIONS", "/ext/poll",
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(st, 403)

        # 3. /mcp rejects EVEN chrome-extension:// origins (strictly zero-Origin on /mcp)
        st, _, _ = self._asgi_request(
            app, "POST", "/mcp",
            headers={"Authorization": f"Bearer {token}", "Origin": ext_origin},
        )
        self.assertEqual(st, 403)

        # 4. Extension origin without Bearer token -> 401
        st, hdrs, _ = self._asgi_request(
            app, "GET", "/ext/status",
            headers={"Origin": ext_origin},
        )
        self.assertEqual(st, 401)
        self.assertEqual(hdrs.get("access-control-allow-origin"), ext_origin)

        # 5. Extension origin OPTIONS preflight -> 204 + exact CORS headers
        st, hdrs, _ = self._asgi_request(
            app, "OPTIONS", "/ext/poll",
            headers={"Origin": ext_origin},
        )
        self.assertEqual(st, 204)
        self.assertEqual(hdrs.get("access-control-allow-origin"), ext_origin)

        # 6. Extension origin with valid Bearer token -> 200 + JSON status
        st, hdrs, body = self._asgi_request(
            app, "GET", "/ext/status",
            headers={"Authorization": f"Bearer {token}", "Origin": ext_origin},
        )
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("access-control-allow-origin"), ext_origin)
        data = json.loads(body.decode("utf-8"))
        self.assertFalse(data["connected"])

    def test_extension_asgi_roundtrip_global_overview_and_fallback(self):
        from unittest import mock

        token = "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2H1g0"
        app = mcp_server._build_http_app(token)
        ext_origin = "chrome-extension://testbridgeextensionid00000000000"
        auth_hdrs = {"Authorization": f"Bearer {token}", "Origin": ext_origin, "Content-Type": "application/json"}

        # Idle fallback (<1ms) when extension is disconnected & no CDP port is open
        with mock.patch.object(cdp_bridge, "discover", return_value={"ok": False, "cdp_available": False, "endpoints": [], "tabs": []}):
            t0 = time.perf_counter()
            idle = mcp_server.gui_browser_cdp(action="discover")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertFalse(idle.get("ok"))
            self.assertFalse(idle.get("cdp_available"))
            self.assertLess(elapsed_ms, 50.0)

        # Simulate connected extension via real ASGI /ext/poll + /ext/reply
        poller_ready = threading.Event()
        poller_errors: list[str] = []

        def _poller():
            try:
                # First short poll registers client_info + tabs immediately
                init_body = json.dumps({
                    "wait_ms": 0,
                    "client_info": {
                        "client_id": "test-ext-1",
                        "browser": "Edge",
                        "extension_version": "2.5.0",
                        "tabs": [
                            {"id": "42", "title": "Dashboard", "url": "https://intranet.local/dash?secret=abc", "active": True},
                        ],
                    },
                }).encode("utf-8")
                st0, _, _ = self._asgi_request(app, "POST", "/ext/poll", headers=auth_hdrs, body=init_body)
                if st0 != 200:
                    poller_errors.append(f"init poll status={st0}")
                    return
                poller_ready.set()

                # Long-poll waits for command from gui_browser_cdp
                st1, _, b1 = self._asgi_request(
                    app, "POST", "/ext/poll",
                    headers=auth_hdrs,
                    body=json.dumps({"wait_ms": 5000}).encode("utf-8"),
                )
                if st1 != 200:
                    poller_errors.append(f"cmd poll status={st1}")
                    return
                cmd = json.loads(b1.decode("utf-8")).get("command")
                if not cmd:
                    poller_errors.append("no command received")
                    return
                reply_payload = {
                    "id": cmd["id"],
                    "result": {
                        "ok": True,
                        "action": cmd["action"],
                        "selector": cmd.get("params", {}).get("selector"),
                        "text": "Hello From Background Tab!",
                        "tab_id": "42",
                    },
                }
                st2, _, _ = self._asgi_request(
                    app, "POST", "/ext/reply",
                    headers=auth_hdrs,
                    body=json.dumps(reply_payload).encode("utf-8"),
                )
                if st2 != 200:
                    poller_errors.append(f"reply status={st2}")
            except Exception as exc:
                poller_errors.append(f"{type(exc).__name__}: {exc}")

        th = threading.Thread(target=_poller, daemon=True)
        th.start()
        self.assertTrue(poller_ready.wait(timeout=5.0), "Extension poller did not register")

        # Global overview surfaces connected extension in <1ms without calling CDP probe
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, [], None)), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=0), \
            mock.patch.object(win_office, "quick_overview", return_value={"open": False, "excel": [], "word": [], "powerpoint": []}), \
            mock.patch.object(cdp_bridge, "discover", side_effect=AssertionError("Should NOT probe CDP when extension is connected")):
            ov = mcp_server.gui_list_windows(include_context=True, include_cdp=True)
            self.assertTrue(ov["ok"])
            ext_ch = ov["channels"]["browser_extension"]
            cdp_ch = ov["channels"]["browser_cdp"]
            self.assertTrue(ext_ch["connected"])
            self.assertEqual(ext_ch["browser"], "Edge")
            self.assertTrue(cdp_ch["available"])
            self.assertEqual(cdp_ch["bridge"], "extension")
            self.assertEqual(cdp_ch["tabs"][0]["url"], "https://intranet.local/dash")

        # gui_browser_cdp transparently routes get_text through the live extension
        res = mcp_server.gui_browser_cdp(action="get_text", selector="#main")
        th.join(timeout=5.0)
        self.assertEqual(poller_errors, [], f"Poller errors: {poller_errors}")
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("bridge"), "extension")
        self.assertEqual(res.get("text"), "Hello From Background Tab!")
        self.assertEqual(res.get("selector"), "#main")

        # Explicit port=9222 bypasses extension and calls CDP directly
        with mock.patch.object(cdp_bridge, "discover", return_value={"ok": True, "cdp_available": True, "endpoints": [{"port": 9222}], "tabs": []}) as m_cdp:
            r_port = mcp_server.gui_browser_cdp(action="discover", port=9222)
            self.assertTrue(r_port.get("ok"))
            m_cdp.assert_called_once_with(port=9222)

        # /ext/disconnect drops connection immediately and restores fallback
        st_disc, _, b_disc = self._asgi_request(app, "POST", "/ext/disconnect", headers=auth_hdrs)
        self.assertEqual(st_disc, 200)
        self.assertFalse(json.loads(b_disc.decode("utf-8"))["connected"])
        self.assertFalse(browser_ext_bridge.is_connected())

    def test_extension_doctor_field_present(self):
        from unittest import mock

        browser_ext_bridge.handle_poll(
            client_info={"browser": "Chrome", "extension_version": "2.5.0", "tabs": []},
            wait_ms=0,
        )
        with mock.patch.object(mcp_server, "_helper", return_value={"ok": True, "displays": [], "ocr_languages": []}), \
            mock.patch.object(mcp_server, "_driver", return_value={"ok": True, "data": {"windows": []}}), \
            mock.patch.object(win_office, "installed_office_suites", return_value={"excel": False, "word": False, "powerpoint": False}):
            doc = mcp_server.gui_doctor()
            self.assertIn("BrowserExtension", doc)
            self.assertTrue(doc["BrowserExtension"]["connected"])
            self.assertEqual(doc["BrowserExtension"]["browser"], "Chrome")

    def test_pyproject_and_cli_package_bootstrap_metadata(self):
        pyproject_path = PLUGIN_ROOT / "pyproject.toml"
        self.assertTrue(pyproject_path.is_file(), "Missing pyproject.toml")
        raw_toml = pyproject_path.read_text(encoding="utf-8")
        try:
            import tomllib  # Python 3.11+
            meta = tomllib.loads(raw_toml)
            self.assertEqual(meta["project"]["name"], "windows-gui-mcp")
            self.assertEqual(meta["project"]["version"], "2.6.4")
            deps = [d.lower() for d in meta["project"]["dependencies"]]
            self.assertEqual(len(deps), 2, f"Must keep minimal 2 deps (mcp + Pillow), got {deps}")
            self.assertTrue(any("mcp" in d for d in deps))
            self.assertTrue(any("pillow" in d for d in deps))
            self.assertEqual(meta["project"]["scripts"]["windows-gui-mcp"], "windows_gui_mcp.cli:main")
            pkgs = meta["tool"]["setuptools"]["packages"]
            for req_pkg in ("windows_gui_mcp", "windows_gui_mcp._runtime", "windows_gui_mcp._assets", "windows_gui_mcp._ext"):
                self.assertIn(req_pkg, pkgs)
        except ModuleNotFoundError:
            self.assertIn('name = "windows-gui-mcp"', raw_toml)
            self.assertIn('version = "2.6.4"', raw_toml)

        # CLI --version works out of the box via `python -m windows_gui_mcp`
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "windows_gui_mcp", "--version"],
            cwd=str(PLUGIN_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "windows-gui-mcp 2.6.4")

        # Validate CLI helper resolution & SHA-256 constants
        if str(PLUGIN_ROOT) not in sys.path:
            sys.path.insert(0, str(PLUGIN_ROOT))
        from windows_gui_mcp import cli as pkg_cli

        self.assertEqual(pkg_cli.resolve_scripts_dir().resolve(), SCRIPTS_DIR.resolve())
        for arch in ("AMD64", "ARM64"):
            sha = pkg_cli.AGENT_DESKTOP_CHECKSUMS[arch]["sha256"]
            self.assertRegex(sha, r"^[0-9A-F]{64}$")

        # Verify gui_assist._resolve_agent_desktop_exe honors %LOCALAPPDATA%\windows-gui-mcp\bin\agent-desktop.exe
        with tempfile.TemporaryDirectory(prefix="wgui-localapp-") as tmp:
            fake_bin = Path(tmp) / "windows-gui-mcp" / "bin"
            fake_bin.mkdir(parents=True)
            fake_exe = fake_bin / "agent-desktop.exe"
            fake_exe.write_bytes(b"MZ")
            from unittest import mock

            with mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp, "AGENT_DESKTOP_EXE": "", "PLUGIN_DATA": ""}, clear=False), \
                mock.patch.object(gui_assist, "SKILL_DIR", Path(tmp) / "nonexistent_skill"):
                resolved = gui_assist._resolve_agent_desktop_exe()
                self.assertEqual(resolved.resolve(), fake_exe.resolve())

    def test_setup_ps1_multiclient_dryrun_backup_upsert_and_uninstall(self):
        setup_ps1 = PLUGIN_ROOT / "scripts" / "setup.ps1"
        self.assertTrue(setup_ps1.is_file())

        with tempfile.TemporaryDirectory(prefix="wgui-clients-test-") as tmp:
            fake_home = Path(tmp)
            # Pre-seed all 5 supported MCP clients with existing user configs to test non-destructive merge & backup
            json_targets = [
                fake_home / ".gemini" / "config" / "mcp_config.json",
                fake_home / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json",
                fake_home / ".cursor" / "mcp.json",
                fake_home / ".codeium" / "windsurf" / "mcp_config.json",
            ]
            for jp in json_targets:
                jp.parent.mkdir(parents=True, exist_ok=True)
                jp.write_text(json.dumps({"mcpServers": {"existing-server": {"command": "echo"}}}, indent=2), encoding="utf-8")

            codex_toml = fake_home / ".codex" / "config.toml"
            codex_toml.parent.mkdir(parents=True, exist_ok=True)
            codex_toml.write_text(
                'model = "o3"\n\n[mcp_servers.other-tool]\ncommand = "npx"\nargs = ["other"]\n',
                encoding="utf-8",
            )
            skill_targets = [
                fake_home / ".gemini" / "config" / "skills" / "windows-gui" / "SKILL.md",
                fake_home / ".claude" / "skills" / "windows-gui" / "SKILL.md",
                fake_home / ".cursor" / "skills" / "windows-gui" / "SKILL.md",
                fake_home / ".codeium" / "windsurf" / "skills" / "windows-gui" / "SKILL.md",
                fake_home / ".codex" / "skills" / "windows-gui" / "SKILL.md",
            ]
            src_skill = (PLUGIN_ROOT / "skills" / "windows-gui" / "SKILL.md").read_text(encoding="utf-8")

            # 1. Dry-run must NOT mutate any file or create backups
            p_dry = subprocess.run(
                [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(setup_ps1),
                    "-DryRun", "-AllClients", "-SkipPip", "-StdioOnly", "-UseUvx",
                    "-ClientConfigRoot", str(fake_home),
                ],
                capture_output=True, text=True, timeout=25,
            )
            self.assertEqual(p_dry.returncode, 0, p_dry.stdout + p_dry.stderr)
            self.assertIn("[DRY-RUN]", p_dry.stdout)
            self.assertEqual(list(fake_home.rglob("*.bak.*")), [])
            for jp in json_targets:
                self.assertNotIn("windows-gui", jp.read_text(encoding="utf-8"))
            self.assertNotIn("windows-gui", codex_toml.read_text(encoding="utf-8"))
            for sp in skill_targets:
                self.assertFalse(sp.exists(), f"Dry-run must not write SKILL.md: {sp}")

            # 1b. Comma-separated -Clients via powershell -File works cleanly too
            p_comma = subprocess.run(
                [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(setup_ps1),
                    "-ClientsOnly", "-Clients", "antigravity,codex", "-DryRun",
                    "-ClientConfigRoot", str(fake_home),
                ],
                capture_output=True, text=True, timeout=25,
            )
            self.assertEqual(p_comma.returncode, 0, p_comma.stdout + p_comma.stderr)
            self.assertIn("Processing 2 MCP client(s)", p_comma.stdout)
            self.assertIn("[Antigravity]", p_comma.stdout)
            self.assertIn("[Codex]", p_comma.stdout)

            # 2. Isolated real write (-ClientsOnly -UseUvx) backs up originals & merges cleanly into all 5 clients
            p_write = subprocess.run(
                [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(setup_ps1),
                    "-ClientsOnly", "-AllClients", "-StdioOnly", "-UseUvx",
                    "-ClientConfigRoot", str(fake_home),
                ],
                capture_output=True, text=True, timeout=25,
            )
            self.assertEqual(p_write.returncode, 0, p_write.stdout + p_write.stderr)
            self.assertGreaterEqual(len(list(fake_home.rglob("*.bak.*"))), 5)

            for jp in json_targets:
                cfg = json.loads(jp.read_text(encoding="utf-8"))
                self.assertIn("existing-server", cfg["mcpServers"])
                self.assertIn("windows-gui", cfg["mcpServers"])
                self.assertEqual(cfg["mcpServers"]["windows-gui"]["command"], "uvx")
                self.assertEqual(cfg["mcpServers"]["windows-gui"]["args"], ["windows-gui-mcp"])

            toml_txt = codex_toml.read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.other-tool]", toml_txt)
            self.assertIn("[mcp_servers.windows-gui]", toml_txt)
            self.assertIn('command = "uvx"', toml_txt)
            for sp in skill_targets:
                self.assertTrue(sp.is_file(), f"Missing installed SKILL.md: {sp}")
                self.assertEqual(sp.read_text(encoding="utf-8"), src_skill)
            try:
                import tomllib
                parsed_toml = tomllib.loads(toml_txt)
                self.assertEqual(parsed_toml["mcp_servers"]["windows-gui"]["command"], "uvx")
                self.assertEqual(parsed_toml["mcp_servers"]["other-tool"]["command"], "npx")
            except ModuleNotFoundError:
                pass

            # 3. Isolated uninstall removes ONLY windows-gui and preserves existing servers (never touches live daemon!)
            p_rm = subprocess.run(
                [
                    "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", str(setup_ps1),
                    "-Uninstall", "-ClientsOnly", "-AllClients",
                    "-ClientConfigRoot", str(fake_home),
                ],
                capture_output=True, text=True, timeout=25,
            )
            self.assertEqual(p_rm.returncode, 0, p_rm.stdout + p_rm.stderr)
            for jp in json_targets:
                cfg = json.loads(jp.read_text(encoding="utf-8"))
                self.assertIn("existing-server", cfg["mcpServers"])
                self.assertNotIn("windows-gui", cfg["mcpServers"])
            toml_after = codex_toml.read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.other-tool]", toml_after)
            self.assertNotIn("windows-gui", toml_after)
            for sp in skill_targets:
                self.assertFalse(sp.exists(), f"Uninstall should remove SKILL.md: {sp}")

    def test_background_toast_pill_render_sliding_cooldown_and_triggers(self):
        from unittest import mock

        orig_hud = bool(gui_overlay.status().get("hud_enabled", True))
        gui_overlay.configure(hud_enabled=True, persist=False)
        gui_overlay.resume(force=True)
        gui_overlay.reset_background_toast_cooldown()
        try:
            # 1. Pill renders cleanly in both zh and en for Chrome & Excel with cyan dot
            for lbl in ("browser|Chrome", "browser|Edge", "office|Excel", "office|Word", "office|PowerPoint"):
                for lang in ("zh", "en"):
                    img = gui_overlay.render_pill_image("bg_toast", lbl, scale=1.0, lang=lang)
                    self.assertEqual(img.mode, "RGBA")
                    self.assertGreater(img.width, 180)
                    self.assertGreater(img.height, 40)

            # 2. Sliding cooldown & default eased timing (0.25s fade-in + 3.25s hold + 0.8s fade-out = 4.30s)
            r1 = gui_overlay.notify_background_action("Chrome", kind="browser", cooldown_s=30.0)
            self.assertTrue(r1["shown"], r1)
            self.assertEqual(r1["fade_in_ms"], 250)
            self.assertEqual(r1["hold_ms"], 3250)
            self.assertEqual(r1["fade_out_ms"], 800)
            self.assertEqual(r1["duration_ms"], 4300)
            r2 = gui_overlay.notify_background_action("Chrome", kind="browser", cooldown_s=30.0)
            self.assertFalse(r2["shown"], r2)
            self.assertEqual(r2["reason"], "cooldown_active")
            r3 = gui_overlay.notify_background_action("Excel", kind="office", duration_ms=1200, cooldown_s=30.0)
            self.assertTrue(r3["shown"], r3)
            # Desktop Lease stays completely free (no physical mouse lock)
            self.assertTrue(gui_overlay.status()["lease"]["available"])

            # 3. gui_office triggers toast ONLY for open-window writes (not reads, not closed silent file_path)
            gui_overlay.reset_background_toast_cooldown()
            toasts: list[tuple[str, str]] = []
            orig_notify = gui_overlay.notify_background_action

            def _spy_notify(app_name, *, kind="browser", **kw):
                toasts.append((kind, app_name))
                return orig_notify(app_name, kind=kind, **kw)

            with mock.patch.object(win_office, "execute", return_value={"ok": True}), \
                mock.patch.object(gui_overlay, "notify_background_action", side_effect=_spy_notify):
                # Read-only -> no toast
                mcp_server.gui_office(action="excel_read")
                self.assertEqual(toasts, [])
                # Closed disk file write (visible=False) -> no toast
                mcp_server.gui_office(action="excel_write", file_path=r"C:\tmp\silent.xlsx", range="A1", values=[[1]], visible=False)
                self.assertEqual(toasts, [])
                # Open desktop window write (file_path=None) -> fires calm office toast
                mcp_server.gui_office(action="excel_write", range="A1", values=[[2]])
                self.assertEqual(toasts, [("office", "Excel")])

            # 4. gui_browser_cdp: read-only no toast; mutating extension fires once without locking Desktop Lease
            gui_overlay.reset_background_toast_cooldown()
            toasts.clear()
            browser_ext_bridge.handle_poll(
                client_info={"browser": "Chrome", "extension_version": "2.5.0", "tabs": []},
                wait_ms=0,
            )
            with mock.patch.object(browser_ext_bridge, "call", return_value={"ok": True, "bridge": "extension", "extension_connected": True}), \
                mock.patch.object(gui_overlay, "notify_background_action", side_effect=_spy_notify):
                mcp_server.gui_browser_cdp(action="get_text")
                self.assertEqual(toasts, [])
                mcp_server.gui_browser_cdp(action="fill", selector="#q", text="hi")
                mcp_server.gui_browser_cdp(action="click", selector="#go")
                # Spy sees both calls, underlying manager suppressed the 2nd via sliding cooldown
                self.assertEqual(toasts, [("browser", "Chrome"), ("browser", "Chrome")])
                self.assertTrue(gui_overlay.status()["lease"]["available"])

            # 5. Manual pause / Esc still blocks mutating gui_browser_cdp
            gui_overlay.trigger_cancel("manual_pause", release_inputs=False)
            blocked = mcp_server.gui_browser_cdp(action="click", selector="#go")
            self.assertFalse(blocked.get("ok"))
            self.assertTrue(blocked.get("user_interrupted"))
        finally:
            gui_overlay.resume(force=True)
            gui_overlay.reset_background_toast_cooldown()
            gui_overlay.configure(hud_enabled=orig_hud, persist=False)


class TestGroup15V26BrowserSpaAndApiConsistency(unittest.TestCase):
    """v2.6.0 real-world SPA recruitment / browser bridge & API consistency upgrades."""

    def tearDown(self):
        browser_ext_bridge.reset()
        gui_script.clear_all_sessions()
        _reset_gui_overlay_defaults()

    def test_extension_manifest_debugger_and_background_js_async_eval_promise(self):
        """Verify manifest.json has 'debugger' permission and background.js pageEvalJs awaits Promises."""
        manifest = json.loads((PLUGIN_ROOT / "extensions" / "browser-bridge" / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("debugger", manifest.get("permissions") or [])
        bg_src = (PLUGIN_ROOT / "extensions" / "browser-bridge" / "background.js").read_text(encoding="utf-8")
        for marker in (
            "async function pageEvalJs(",
            "pageDisarmBeforeUnload",
            "pageClickText",
            "pageSnapshotForm",
            "pageWaitForProbe",
            "setFilesViaDebugger",
            "BLOCKED_BY_BROWSER_DIALOG",
            "DOM.setFileInputFiles",
            "_valueTracker",
        ):
            self.assertIn(marker, bg_src, f"Missing expected v2.6 symbol in background.js: {marker}")

        # Execute the real pageEvalJs function directly under Node.js to prove async Promises resolve (not {})
        import shutil
        if shutil.which("node"):
            node_test = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/async function pageEvalJs[\s\S]*?\r?\n\}\r?\n/);
if (!m) { console.error('pageEvalJs not found'); process.exit(2); }
const ctx = { Promise, setTimeout, clearTimeout, JSON, Error, String, Number, Math, Object, Function };
vm.createContext(ctx);
vm.runInContext(m[0], ctx);
(async () => {
  const r1 = await ctx.pageEvalJs('(async () => { await new Promise(r => setTimeout(r, 30)); return { step: 2, city: "北京", ok: true }; })()', true, 3000);
  const r2 = await ctx.pageEvalJs('Promise.resolve([1, 2, 3])', true, 3000);
  const r3 = await ctx.pageEvalJs('(async () => { await new Promise(r => setTimeout(r, 5000)); return "late"; })()', true, 550);
  console.log(JSON.stringify({ r1, r2, r3 }));
})();
"""
            proc = subprocess.run(
                ["node", "-e", node_test, str(PLUGIN_ROOT / "extensions" / "browser-bridge" / "background.js")],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"Node test failed: {proc.stderr or proc.stdout}")
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(data["r1"]["ok"])
            self.assertEqual(data["r1"]["value"], {"step": 2, "city": "北京", "ok": True})
            self.assertTrue(data["r2"]["ok"])
            self.assertEqual(data["r2"]["value"], [1, 2, 3])
            self.assertFalse(data["r3"]["ok"])
            self.assertIn("timed out", data["r3"]["error"].lower())

    def test_compact_list_windows_overview_url_truncation_and_no_tab_duplication(self):
        """15+ tabs with 500-char signed URLs stay compact, deduplicated, and never leak long query tokens."""
        from unittest import mock

        long_tabs = [
            {
                "id": str(100 + i),
                "title": f"校招投递系统 - 第{i}个岗位详情页面 " + ("超长标题" * 15),
                "url": f"https://campus.example.com/beisen/apply/very/long/path/{'a' * 140}/step-{i}?signature={'SECRET' * 80}&token=xyz",
                "active": (i == 0),
                "discarded": (i == 3),
                "window_id": 1,
            }
            for i in range(16)
        ]
        browser_ext_bridge.handle_poll(
            client_info={"browser": "Chrome", "extension_version": "2.6.0", "tabs": long_tabs},
            wait_ms=0,
        )
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, [], None)), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=0), \
            mock.patch.object(win_office, "quick_overview", return_value={"open": False, "excel": [], "word": [], "powerpoint": []}):
            ov = mcp_server.gui_list_windows(include_context=True, include_cdp=True)

        self.assertTrue(ov["ok"])
        ext_ch = ov["channels"]["browser_extension"]
        cdp_ch = ov["channels"]["browser_cdp"]
        self.assertNotIn("tabs", ext_ch, "browser_extension must NOT duplicate the full tabs list")
        self.assertEqual(ext_ch["tab_count"], 16)
        self.assertEqual(cdp_ch["tab_count"], 16)
        self.assertEqual(len(cdp_ch["tabs"]), 16)
        for t in cdp_ch["tabs"]:
            self.assertLessEqual(len(t["url"]), 120)
            self.assertNotIn("SECRET", t["url"])
            self.assertTrue(t.get("url_truncated"))
            self.assertLessEqual(len(t["title"]), 60)
        self.assertTrue(cdp_ch["tabs"][3].get("discarded"))
        # Compact session & lease (no verbose initial_origin / current_origin / idle_seconds)
        self.assertNotIn("initial_origin", ov["session"])
        self.assertNotIn("current_origin", ov["session"])
        self.assertEqual(ov["lease"], {"available": True})
        payload_bytes = len(json.dumps(ov, ensure_ascii=False).encode("utf-8"))
        self.assertLess(payload_bytes, 6500, f"Compact overview unexpectedly large: {payload_bytes} bytes")

    def test_wait_screen_press_ensure_active_handle_file_dialog_and_script_cdp_zero_lease(self):
        """Verify gui_wait(screen=True), gui_press(ensure_active+modal popup), handle_file_dialog, and zero-lease gui.cdp."""
        from unittest import mock

        # 1. gui_wait & gui_batch(wait) accept screen=True cleanly
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "gui_ocr_find", return_value={"ok": True, "matches": []}) as m_ocr:
            w_res = mcp_server.gui_wait(ocr_gone="上传中", screen=True, timeout_ms=1000)
            self.assertTrue(w_res["ok"])
            self.assertEqual(w_res["condition"], "ocr_gone")
            self.assertTrue(m_ocr.call_args.kwargs["screen"])
            self.assertIsNone(m_ocr.call_args.kwargs["window_id"])

            b_raw = mcp_server.gui_batch(
                task="等待上传完成",
                restore_focus=False,
                steps=[{"action": "wait", "ocr_gone": "上传中", "screen": True, "timeout_ms": 1000}],
            )
            b_res = json.loads(b_raw[0].text)
            self.assertTrue(b_res["ok"], b_res)

        # 2. gui_press with window_id auto-focuses AND works cleanly when an owned #32770 modal popup is foreground
        fg_state = {"hwnd": 99999}
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_window", return_value={"id": "w-67428"}), \
            mock.patch.object(desktop_scope, "is_minimized", return_value=False), \
            mock.patch.object(desktop_scope, "foreground_window", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(desktop_scope, "get_last_active_popup", return_value=88888), \
            mock.patch.object(desktop_scope, "force_focus_window", side_effect=lambda wid: fg_state.__setitem__("hwnd", 88888) or True), \
            mock.patch.object(win32_input, "press_key", return_value={"ok": True, "key": "enter"}) as m_press:
            p_res = mcp_server.gui_press(key="enter", window_id="w-67428")
            self.assertTrue(p_res["ok"], p_res)
            self.assertTrue(p_res.get("auto_focused"))
            self.assertTrue(p_res.get("popup_focused"))
            m_press.assert_called_once()

        # 3. handle_file_dialog validates missing files & fills #32770 via Win32 1148 in gui_batch + gui_script
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None):
            missing_raw = mcp_server.gui_batch(
                task="校验缺失文件",
                restore_focus=False,
                steps=[{"action": "handle_file_dialog", "file_path": r"C:\definitely\nonexistent_resume_xyz.pdf"}],
            )
        missing_res = json.loads(missing_raw[0].text)
        self.assertFalse(missing_res["ok"])
        self.assertEqual(missing_res["results"][0]["result"]["error_code"], "FILE_NOT_FOUND")

        with tempfile.TemporaryDirectory(prefix="wgui-upload-") as tmp:
            pdf = Path(tmp) / "resume.pdf"
            pdf.write_bytes(b"%PDF-1.4\n%test\n")
            fake_dlg = [{"id": "w-77001", "hwnd": 77001, "title": "打开", "class_name": "#32770", "owner_hwnd": 67428}]
            with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
                mock.patch.object(desktop_scope, "visible_top_windows", return_value=fake_dlg), \
                mock.patch.object(desktop_scope, "fill_file_dialog_win32", return_value={"ok": True, "method": "win32_1148"}) as m_fill, \
                mock.patch.object(desktop_scope, "is_window_visible", return_value=False):
                ok_raw = mcp_server.gui_batch(
                    task="上传本地简历",
                    restore_focus=False,
                    steps=[{"action": "handle_file_dialog", "file_path": str(pdf), "timeout_ms": 1500}],
                )
                ok_res = json.loads(ok_raw[0].text)
                self.assertTrue(ok_res["ok"], ok_res)
                step_r = ok_res["results"][0]["result"]
                self.assertTrue(step_r["closed"])
                self.assertEqual(step_r["method"], "win32_1148")
                self.assertEqual(step_r["files"], ["resume.pdf"])
                m_fill.assert_called_once()

        # 4. gui_script calling gui.cdp(...) background actions acquires ZERO Desktop Lease
        gui_overlay.release_lease()
        self.assertTrue(gui_overlay.status()["lease"]["available"])
        browser_ext_bridge.handle_poll(
            client_info={"browser": "Chrome", "extension_version": "2.6.0", "tabs": [{"id": "7", "title": "Apply", "url": "https://apply.local"}]},
            wait_ms=0,
        )
        with mock.patch.object(browser_ext_bridge, "call", return_value={"ok": True, "bridge": "extension", "extension_connected": True, "matched": True}):
            sc_raw = mcp_server.gui_script(
                session_id="sess-cdp-bg",
                task="后台投递简历",
                code=(
                    "a = gui.cdp('fill', selector='#city', text='上海', tab_id='7')\n"
                    "b = gui.cdp('click_text', text='提交简历', tab_id='7')\n"
                    "c = gui.cdp('wait_for', text='投递成功', tab_id='7', timeout_ms=1000)\n"
                    "return {'a': a.ok, 'b': b.ok, 'c': c.ok}\n"
                ),
            )
            sc = json.loads(sc_raw[0].text)
            self.assertTrue(sc["ok"], sc)
            self.assertEqual(sc["result"], {"a": True, "b": True, "c": True})
            self.assertEqual(sc["mutating_count"], 0, "Background gui.cdp calls should NOT acquire Desktop Lease")
            self.assertTrue(gui_overlay.status()["lease"]["available"])

    def test_live_headless_cdp_spa_primitives_set_files_wait_for_and_beforeunload(self):
        """Real headless Chromium test: async eval_js, React fill, fixed dropdown click_text, snapshot_form, set_files, wait_for, beforeunload force."""
        import http.server
        import socketserver

        spa_html = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>校招网申模拟 SPA</title>
<style>
  .fixed-menu { position: fixed; top: 120px; left: 40px; z-index: 9999; background: #fff; border: 1px solid #999; padding: 6px; display: none; }
  .fixed-menu.open { display: block; }
  #resumeFile { display: none; }
</style></head>
<body>
  <form id="applyForm">
    <div class="ant-form-item">
      <label class="ant-form-item-required" for="candidateName">姓名</label>
      <input id="candidateName" type="text" required placeholder="请输入姓名" />
      <div class="ant-form-item-explain-error" id="nameErr">请填写姓名</div>
    </div>
    <div class="ant-form-item">
      <label for="cityBtn">意向城市</label>
      <button id="cityBtn" type="button" onclick="document.getElementById('cityDrop').classList.add('open')">选择城市</button>
      <div id="cityDrop" class="fixed-menu">
        <div role="option" onclick="window.__city='上海'; document.getElementById('cityBtn').innerText='上海'; document.getElementById('cityDrop').classList.remove('open');"><span>上海</span></div>
        <div role="option" onclick="window.__city='北京'; document.getElementById('cityBtn').innerText='北京'; document.getElementById('cityDrop').classList.remove('open');"><span>北京</span></div>
      </div>
    </div>
    <div class="ant-form-item">
      <label for="resumeFile">上传简历</label>
      <input id="resumeFile" type="file" accept=".pdf" onchange="document.getElementById('fileOut').innerText = this.files[0] ? this.files[0].name : '';" />
      <div id="fileOut">NO_FILE</div>
    </div>
    <button id="submitBtn" type="button" onclick="setTimeout(() => { document.getElementById('doneBanner').style.display='block'; document.getElementById('loadingTip').style.display='none'; }, 180);">提交简历</button>
    <div id="loadingTip">上传中</div>
    <div id="doneBanner" style="display:none;">投递成功</div>
  </form>
  <script>
    window.__blurFired = false;
    window.__inputFired = false;
    const nm = document.getElementById('candidateName');
    nm.addEventListener('input', () => { window.__inputFired = true; if (nm.value) document.getElementById('nameErr').style.display='none'; });
    nm.addEventListener('blur', () => { window.__blurFired = true; });
    window.addEventListener('beforeunload', (e) => { e.preventDefault(); e.returnValue = ''; });
  </script>
</body></html>""".encode("utf-8")
        next_html = b"<!doctype html><html><head><meta charset='utf-8'><title>Next Page</title></head><body><h1>ARRIVED_NEXT</h1></body></html>"

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = next_html if self.path.startswith("/next") else spa_html
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        with browser_fixture.suite_browser.page() as cdp_port, tempfile.TemporaryDirectory(prefix="wgui-v26-spa-") as tmp:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s1:
                s1.bind(("127.0.0.1", 0))
                http_port = int(s1.getsockname()[1])

            socketserver.TCPServer.allow_reuse_address = True
            srv = socketserver.TCPServer(("127.0.0.1", http_port), _H)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            pdf_file = Path(tmp) / "campus_cv.pdf"
            pdf_file.write_bytes(b"%PDF-1.4\n%campus\n")
            url_spa = f"http://127.0.0.1:{http_port}/apply"
            url_next = f"http://127.0.0.1:{http_port}/next"
            try:
                deadline = time.monotonic() + 12.0
                ready = False
                while time.monotonic() < deadline:
                    d = cdp_bridge.discover(port=cdp_port, timeout=0.5)
                    if d.get("ok") and d.get("tabs"):
                        nav0 = cdp_bridge.navigate(url_spa, port=cdp_port, wait_load=True, timeout_ms=8000)
                        if nav0.get("ok"):
                            ready = True
                            break
                    time.sleep(0.2)
                self.assertTrue(ready, "Headless Chrome did not become ready")

                # 1. snapshot_form extracts label, required, error, visually hidden file input, and buttons in 1 call
                sf = mcp_server.gui_browser_cdp(action="snapshot_form", port=cdp_port)
                self.assertTrue(sf["ok"], sf)
                by_sel = {f["selector"]: f for f in sf["fields"]}
                self.assertIn("#candidateName", by_sel)
                self.assertTrue(by_sel["#candidateName"]["required"])
                self.assertEqual(by_sel["#candidateName"]["error"], "请填写姓名")
                self.assertIn("#resumeFile", by_sel)
                self.assertTrue(by_sel["#resumeFile"].get("hidden_file_input"))
                self.assertTrue(any(b["text"] == "提交简历" for b in sf["buttons"]))

                # 2. fill triggers input + change + blur cleanly
                fl = mcp_server.gui_browser_cdp(action="fill", port=cdp_port, selector="#candidateName", text="张三")
                self.assertTrue(fl["ok"] and fl["value_after"] == "张三", fl)
                chk = mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    expression="(async () => { await new Promise(r => setTimeout(r, 30)); return {inp: window.__inputFired, blur: window.__blurFired}; })()",
                    await_promise=True,
                )
                self.assertTrue(chk["ok"], chk)
                self.assertEqual(chk["value"], {"inp": True, "blur": True})

                # 3. click_text opens dropdown & clicks position:fixed option (offsetParent === null!)
                c1 = mcp_server.gui_browser_cdp(action="click_text", port=cdp_port, text="选择城市")
                self.assertTrue(c1["ok"], c1)
                c2 = mcp_server.gui_browser_cdp(action="click_text", port=cdp_port, text="上海", exact=True)
                self.assertTrue(c2["ok"], c2)
                city_res = mcp_server.gui_browser_cdp(action="eval_js", port=cdp_port, expression="window.__city")
                self.assertEqual(city_res["value"], "上海")

                # 4. Silent set_files binds real PDF to display:none <input type="file">
                up = mcp_server.gui_browser_cdp(action="set_files", port=cdp_port, selector="#resumeFile", file_paths=[str(pdf_file)])
                self.assertTrue(up["ok"], up)
                self.assertEqual(up["files"][0]["name"], "campus_cv.pdf")
                fout = mcp_server.gui_browser_cdp(action="get_text", port=cdp_port, selector="#fileOut")
                self.assertEqual(fout["text"], "campus_cv.pdf")

                # 5. click_text('提交简历') + wait_for(text='投递成功', text_gone='上传中', selector='#doneBanner')
                sub = mcp_server.gui_browser_cdp(action="click_text", port=cdp_port, text="提交简历")
                self.assertTrue(sub["ok"], sub)
                wf = mcp_server.gui_browser_cdp(
                    action="wait_for",
                    port=cdp_port,
                    selector="#doneBanner",
                    text="投递成功",
                    text_gone="上传中",
                    timeout_ms=5000,
                )
                self.assertTrue(wf["ok"] and wf["matched"], wf)

                # 6. navigate(force=False) fast-fails on beforeunload with BLOCKED_BY_BROWSER_DIALOG (<2s),
                #    then dismiss_dialog(accept=False) + navigate(force=True) cleanly bypasses beforeunload!
                # First trigger user activation so Chromium enforces beforeunload dialog
                mcp_server.gui_browser_cdp(action="click_text", port=cdp_port, text="提交简历")
                t_dlg = time.perf_counter()
                nav_blocked = mcp_server.gui_browser_cdp(action="navigate", port=cdp_port, url=url_next, force=False, timeout_ms=8000)
                dlg_elapsed = time.perf_counter() - t_dlg
                if not nav_blocked.get("ok"):
                    self.assertEqual(nav_blocked.get("error_code"), "BLOCKED_BY_BROWSER_DIALOG", nav_blocked)
                    self.assertLess(dlg_elapsed, 4.0, f"Dialog fast-fail took too long: {dlg_elapsed:.2f}s")
                    # In headless Chrome, closing the CDP session may auto-dismiss the transient dialog
                    dis = mcp_server.gui_browser_cdp(action="dismiss_dialog", port=cdp_port, accept=False)
                    self.assertTrue(dis["ok"] or "No dialog is showing" in str(dis.get("error") or ""), dis)

                nav_force = mcp_server.gui_browser_cdp(action="navigate", port=cdp_port, url=url_next, force=True, timeout_ms=8000)
                self.assertTrue(nav_force["ok"] and "/next" in (nav_force.get("url") or ""), nav_force)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_dismiss_dialog_short_timeout_no_page_enable_and_win32_fallback(self):
        """Verify dismiss_dialog avoids blocking Page.enable and auto-falls back to Win32 Enter/Esc on timeout."""
        from unittest import mock

        bg_src = (PLUGIN_ROOT / "extensions" / "browser-bridge" / "background.js").read_text(encoding="utf-8")
        m = re.search(r"async function dismissDialogViaDebugger[\s\S]*?\n\}\n", bg_src)
        self.assertIsNotNone(m)
        fn_src = m.group(0)
        self.assertNotIn('"Page.enable"', fn_src, "dismissDialogViaDebugger must skip Page.enable so blocked renderer never hangs")
        self.assertIn("DISMISS_DIALOG_TIMEOUT", fn_src)
        self.assertIn("PREEXISTING_BROWSER_DIALOG", fn_src)
        self.assertRegex(fn_src, r"isTabBlockedByDialog\((?:tabId|tid),\s*800\)")

        browser_ext_bridge.handle_poll(
            client_info={"browser": "Chrome", "extension_version": "2.6.0", "tabs": [{"id": "9", "title": "DialogTab", "url": "https://apply.local"}]},
            wait_ms=0,
        )

        # 1. On PREEXISTING_BROWSER_DIALOG (e.g. -32602 No dialog is showing + 800ms liveness probe blocked=True),
        #    server automatically falls back to Win32 Enter/Escape and verifies unblocked!
        fake_chrome = [{"id": "w-67428", "app": "chrome", "title": "Apply - Google Chrome", "is_focused": True}]
        with mock.patch.object(
            browser_ext_bridge,
            "call",
            side_effect=lambda act, *a, **kw: (
                {"ok": False, "bridge": "extension", "extension_connected": True, "error_code": "PREEXISTING_BROWSER_DIALOG", "dialog_blocking": True, "tab_id": "9", "error": "No dialog is showing"}
                if act == "dismiss_dialog"
                else (
                    {"ok": True, "bridge": "extension", "extension_connected": True, "blocked": False}
                    if act == "probe_blocked"
                    else {"ok": True, "bridge": "extension", "extension_connected": True}
                )
            ),
        ), mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, fake_chrome, None)), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=11111), \
            mock.patch.object(desktop_scope, "is_window", return_value=True), \
            mock.patch.object(desktop_scope, "is_window_visible", return_value=True), \
            mock.patch.object(desktop_scope, "is_iconic", return_value=False), \
            mock.patch.object(desktop_scope, "force_focus_window", return_value=True), \
            mock.patch.object(win32_input, "press_key", return_value={"ok": True}) as m_key:
            r_ok = mcp_server.gui_browser_cdp(action="dismiss_dialog", tab_id="9", accept=True)
            self.assertTrue(r_ok["ok"], r_ok)
            self.assertEqual(r_ok["bridge"], "win32_fallback")
            self.assertEqual(r_ok["key"], "enter")
            self.assertTrue(r_ok["verified_unblocked"])
            self.assertTrue(r_ok["focus_restored"])
            m_key.assert_called_with("enter")

            r_cancel = mcp_server.gui_browser_cdp(action="dismiss_dialog", tab_id="9", accept=False)
            self.assertTrue(r_cancel["ok"], r_cancel)
            self.assertEqual(r_cancel["key"], "escape")
            self.assertTrue(r_cancel["verified_unblocked"])
            m_key.assert_called_with("escape")

        # 2. On fast 'No dialog is showing' with dialog_blocking=False (liveness probe succeeded),
        #    MUST NOT send stray Win32 Enter/Escape keys!
        with mock.patch.object(
            browser_ext_bridge,
            "call",
            return_value={"ok": False, "bridge": "extension", "extension_connected": True, "error_code": "NO_DIALOG", "dialog_blocking": False, "error": "No dialog is showing"},
        ), mock.patch.object(win32_input, "press_key") as m_key_noop:
            r_none = mcp_server.gui_browser_cdp(action="dismiss_dialog", tab_id="9", accept=True)
            self.assertFalse(r_none["ok"])
            self.assertEqual(r_none["error_code"], "NO_DIALOG")
            m_key_noop.assert_not_called()


# ---------------------------------------------------------------------------
# Group 16: v2.6.0 Wave 2 Live-Feedback Upgrades (All 9 P0/P1/P2 Items + E2E)
# ---------------------------------------------------------------------------
class TestGroup16V26Wave2LiveFeedbackUpgrades(unittest.TestCase):
    def setUp(self):
        browser_ext_bridge.reset()
        gui_script.clear_all_sessions()
        _reset_gui_overlay_defaults()

    def tearDown(self):
        browser_ext_bridge.reset()
        gui_script.clear_all_sessions()
        _reset_gui_overlay_defaults()

    def test_p0_1_p0_2_schema_slimming_thinking_border_downgrade_and_bg_activate_tab(self):
        """P0 #1 + P0 #2: slim 7-param gui_script, required task, gui.set_task/status, thinking & 9s border downgrade, zero-lease activate_tab."""
        from unittest import mock

        tools = {t.name: t.parameters for t in mcp_server.mcp._tool_manager.list_tools()}
        gs_schema = tools["gui_script"]
        self.assertEqual(
            list(gs_schema["properties"].keys()),
            ["code", "task", "session_id", "keep_session", "end_task", "timeout_s", "options"],
        )
        self.assertEqual(gs_schema.get("required"), ["code", "task"])
        missing_gs = [k for k, v in gs_schema["properties"].items() if not v.get("description")]
        self.assertEqual(missing_gs, [], f"gui_script params missing description: {missing_gs}")

        gb_schema = tools["gui_batch"]
        self.assertEqual(gb_schema.get("required"), ["steps", "task"])
        for k in ("task", "restore_focus", "handoff_mode", "session_id", "lease_wait_ms"):
            self.assertTrue(gb_schema["properties"][k].get("description"), f"gui_batch.{k} missing description")

        # Unknown options key fails cleanly with ValueError
        with self.assertRaises(ValueError):
            mcp_server.gui_script(code="return 1", task="非法参数测试", options={"bogus_flag": True})

        # Pill rendering: active never blank, thinking state & 3-segment bg_toast render valid RGBA/BGRA
        for st, lbl in (
            ("active", ""),
            ("thinking", "投递字节算法岗 · 模型思考中…"),
            ("bg_toast", "browser|Chrome|投递字节算法岗"),
        ):
            im = gui_overlay.render_pill_image(st, lbl, cancel_mode="esc", scale=1.0)
            self.assertEqual(im.mode, "RGBA")
            self.assertGreater(im.width, 100)
            raw = gui_overlay._rgba_to_premul_bgra(im)
            self.assertEqual(len(raw), im.width * im.height * 4)

        # Pure background gui.cdp("activate_tab") (default focus_window=False) + gui.set_task / gui.status => ZERO Desktop Lease!
        browser_ext_bridge.handle_poll(
            client_info={"browser": "Chrome", "extension_version": "2.6.0", "tabs": [{"id": "11", "title": "Jobs", "url": "https://jobs.local"}]},
            wait_ms=0,
        )
        with mock.patch.object(browser_ext_bridge, "call", return_value={"ok": True, "bridge": "extension", "extension_connected": True, "tab_id": "11", "activated": True, "window_focused": False}):
            r_bg = json.loads(
                mcp_server.gui_script(
                    session_id="sess-w2-bg",
                    task="浏览岗位列表",
                    code=(
                        "gui.set_task('投递字节算法岗')\n"
                        "gui.status('切换招聘标签页')\n"
                        "t = gui.cdp('activate_tab', tab_id='11')\n"
                        "return {'ok': t.ok, 'wf': t.window_focused}\n"
                    ),
                )[0].text
            )
        self.assertTrue(r_bg["ok"], r_bg)
        self.assertEqual(r_bg["mutating_count"], 0, "Background activate_tab must NOT take Desktop Lease")
        self.assertTrue(gui_overlay.status()["lease"]["available"])
        self.assertEqual(gui_overlay.current_task(session_id="sess-w2-bg"), "投递字节算法岗")
        self.assertEqual(gui_overlay.status(session_id="sess-w2-bg").get("status_text"), "切换招聘标签页")

        # Explicit focus_window=True on activate_tab DOES escalate to foreground Desktop Lease
        fake_w2_chrome = [{"id": "w-9911", "app": "chrome", "title": "Jobs - Google Chrome", "is_focused": False}]
        with mock.patch.object(
            browser_ext_bridge,
            "call",
            return_value={
                "ok": True,
                "bridge": "extension",
                "extension_connected": True,
                "tab_id": "11",
                "activated": True,
                "tab_title": "Jobs",
                "window_focused": True,
            },
        ), mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, fake_w2_chrome, None)), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=55555), \
            mock.patch.object(desktop_scope, "is_minimized", return_value=False), \
            mock.patch.object(desktop_scope, "force_focus_window", return_value=True) as m_ff_w2:
            r_fg = json.loads(
                mcp_server.gui_script(
                    session_id="sess-w2-fg",
                    task="切前台处理页面",
                    code="return gui.cdp('activate_tab', tab_id='11', focus_window=True).ok",
                    options={"restore_focus": False},
                )[0].text
            )
        self.assertTrue(r_fg["ok"] and r_fg["result"] is True)
        self.assertEqual(r_fg["mutating_count"], 1)
        m_ff_w2.assert_called_once_with("w-9911")

        # keep_session=True thinking echo (1.5s) + border idle auto-fade (9s) -> verify with accelerated timers
        mgr = gui_overlay._MANAGER
        mgr.thinking_delay_s = 0.12
        mgr.border_idle_fade_s = 0.30
        gui_overlay.configure(hud_enabled=True, border_enabled=True, cancel_mode="off", session_watchdog_s=5.0, persist=False)
        try:
            with mock.patch.object(mcp_server, "_require_desktop", return_value=None):
                r_k = json.loads(
                    mcp_server.gui_batch(
                        session_id="sess-w2-think",
                        task="多轮思考状态测试",
                        keep_session=True,
                        restore_focus=False,
                        steps=[{"action": "wait", "ms": 20}],
                    )[0].text
                )
                self.assertTrue(r_k["ok"])
                time.sleep(0.18)
                st_think = gui_overlay.status(session_id="sess-w2-think")
                self.assertTrue(st_think["session_active"])
                self.assertTrue(st_think["thinking"], f"Expected thinking=True after 0.18s: {st_think}")

                time.sleep(0.22)  # total ~0.40s > border_idle_fade_s (0.30s)
                st_faded = gui_overlay.status(session_id="sess-w2-think")
                self.assertTrue(st_faded["session_active"])
                self.assertTrue(st_faded["hud_visible"], "Pill should stay visible while border fades out")
                self.assertFalse(st_faded["border_active"], f"4-edge border aura should fade out when foreground idle: {st_faded}")
        finally:
            gui_overlay.end_task(restore_focus=False, session_id="sess-w2-think")

    def test_p2_8_cdp_aliases_and_p2_9_electron_gui_find_speedup(self):
        """P2 #8: gui.cdp forgiving aliases; P2 #9: gui_find region/max_depth pruning & heavy Electron auto OCR fallback."""
        from unittest import mock

        seen: list[dict[str, Any]] = []

        def fake_cdp(**kwargs):
            seen.append(dict(kwargs))
            return {"ok": True, "echo": kwargs}

        with mock.patch.object(mcp_server, "gui_browser_cdp", side_effect=fake_cdp):
            sc = json.loads(
                mcp_server.gui_script(
                    session_id="sess-w2-alias",
                    task="测试CDP参数别名",
                    code=(
                        "gui.cdp('eval_js', js='1+1', timeout=5)\n"
                        "gui.cdp('set_files', files=['a.pdf'], sel='#up')\n"
                        "gui.cdp('select_option', label='城市', option=['北京', '上海'])\n"
                        "gui.cdp('set_date', label='毕业时间', date='2026-06')\n"
                        "gui.cdp('navigate', url='https://a.local', wait='domcontentloaded')\n"
                        "return len([1,2,3,4,5])\n"
                    ),
                )[0].text
            )
        self.assertTrue(sc["ok"], sc)
        self.assertEqual(seen[0]["expression"], "1+1")
        self.assertEqual(seen[0]["timeout_ms"], 5000)
        self.assertEqual(seen[1]["file_paths"], ["a.pdf"])
        self.assertEqual(seen[1]["selector"], "#up")
        self.assertEqual(seen[2]["option_text"], ["北京", "上海"])
        self.assertEqual(seen[3]["text"], "2026-06")
        self.assertEqual(seen[4]["wait_until"], "domcontentloaded")

        # P2 #9A: gui_find with max_depth + region runs depth-pruned snapshot and filters by physical region
        fake_tree = {
            "role": "window",
            "name": "Antigravity",
            "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1080},
            "children": [
                {"ref_id": "@dp:e1", "role": "tab", "name": "工作区", "bounds": {"x": 100, "y": 40, "width": 80, "height": 28}},
                {"ref_id": "@dp:e2", "role": "tab", "name": "工作区", "bounds": {"x": 1500, "y": 40, "width": 80, "height": 28}},
            ],
        }
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_window", return_value={"id": "w-888", "pid": 4321, "app": "Antigravity"}), \
            mock.patch.object(mcp_server, "_driver", return_value={"ok": True, "data": {"snapshot_id": "dp", "tree": fake_tree}}) as m_drv:
            dp_res = mcp_server.gui_find(window_id="w-888", name="工作区", max_depth=6, region=[0, 0, 500, 200])
            self.assertTrue(dp_res["ok"], dp_res)
            self.assertEqual(dp_res["search_mode"], "uia_depth_pruned")
            self.assertEqual(dp_res["data"]["count"], 1)
            self.assertEqual(dp_res["data"]["matches"][0]["ref_id"], "@dp:e1")
            drv_args = m_drv.call_args.args
            self.assertIn("snapshot", drv_args)
            self.assertIn("--max-depth", drv_args)

        # P2 #9B: Heavy Electron window auto-caps UIA timeout to 2500ms & auto-falls back to fast gui_ocr_find!
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_window", return_value={"id": "w-888", "pid": 4321, "app": "Antigravity"}), \
            mock.patch.object(mcp_server, "_driver", return_value={"ok": True, "data": {"matches": [], "count": 0}}) as m_drv2, \
            mock.patch.object(
                mcp_server,
                "gui_ocr_find",
                return_value={"ok": True, "matches": [{"text": "设置", "screen_center": [120, 64], "screen_bounds": [100, 50, 40, 28]}]},
            ) as m_ocr:
            el_res = mcp_server.gui_find(window_id="w-888", name="设置", region=[0, 0, 400, 120])
            self.assertTrue(el_res["ok"], el_res)
            self.assertEqual(el_res["search_mode"], "ocr_fallback")
            self.assertTrue(el_res["electron_accelerated"])
            self.assertEqual(el_res["matches"][0]["screen_center"], [120, 64])
            # Verify UIA timeout was auto-capped to 2500ms for heavy Electron app
            drv_args2 = list(m_drv2.call_args.args)
            t_idx = drv_args2.index("--timeout-ms")
            self.assertEqual(drv_args2[t_idx + 1], "2500")
            m_ocr.assert_called_once()

    def test_extension_wave2_js_contracts_and_wait_for_hidden_hint(self):
        """Verify background.js Wave 2 syntax/contracts and wait_for tab_occluded_throttled hint."""
        from unittest import mock

        bg_path = PLUGIN_ROOT / "extensions" / "browser-bridge" / "background.js"
        bg_src = bg_path.read_text(encoding="utf-8")
        manifest = json.loads((PLUGIN_ROOT / "extensions" / "browser-bridge" / "manifest.json").read_text(encoding="utf-8"))
        ver = str(manifest.get("version") or "")
        ver_tuple = tuple(int(p) for p in ver.split(".") if p.isdigit())
        self.assertGreaterEqual(ver_tuple, (2, 6, 2), f"Expected extension version >= 2.6.2, got {ver!r}")
        self.assertIn(f'const EXT_VERSION = "{ver}";', bg_src)
        for token in (
            "focus_window",
            "chrome_window_id",
            "window_bounds",
            "probe_hidden",
            "PAGE_NAVIGATED",
            "tab_hidden",
            "tab_occluded_throttled",
            "opened_tabs",
            "dispatchTrustedMouseClickViaDebugger",
            "pageArmClickProbe",
            "pageConsumeClickProbe",
            "pageArmWindowOpenSpy",
            "pageConsumeWindowOpenSpy",
            "blocked_open_urls",
            "__wguiLastSelectOption",
            "in_viewport",
            "pageDismissSelectDom",
            "dom_click_fallback_tab_create",
            "tab_occluded_popup_blocked",
            "dropped_while_occluded",
            "executeSelectOption",
            "pageSetDate",
            "domcontentloaded",
        ):
            self.assertIn(token, bg_src, f"background.js missing v2.6.1 feature token: {token}")

        # Verify Direct CDP bridge DOM click fallback dispatches full mousedown + pointerdown chain + probes + spy
        cdp_src = (PLUGIN_ROOT / "skills" / "windows-gui" / "scripts" / "cdp_bridge.py").read_text(encoding="utf-8")
        for token in (
            "_JS_DISPATCH_DOM_CLICK",
            "PointerEvent('pointerdown'",
            "MouseEvent('mousedown'",
            "_JS_ARM_CLICK_PROBE",
            "_JS_ARM_OPEN_SPY",
            "__wguiLastSelectOption",
            "in_viewport",
            "dom_trigger_retry",
            "tab_occluded_popup_blocked",
        ):
            self.assertIn(token, cdp_src, f"cdp_bridge.py missing v2.6.1 parity token: {token}")

        # Verify bg_toast renders '不影响当前使用' as a distinct tinted badge chip
        ov_src = (PLUGIN_ROOT / "skills" / "windows-gui" / "scripts" / "gui_overlay.py").read_text(encoding="utf-8")
        self.assertIn('badge_txt = "不影响当前使用"', ov_src)
        im_bg_det = gui_overlay.render_pill_image("bg_toast", "browser|Chrome|投递字节算法岗", scale=1.0)
        im_bg_plain = gui_overlay.render_pill_image("bg_toast", "browser|Chrome", scale=1.0)
        self.assertGreater(im_bg_det.width, im_bg_plain.width)

        # Verify wait_for timeout propagates tab_hidden + hint='tab_occluded_throttled'
        browser_ext_bridge.handle_poll(
            client_info={"browser": "Chrome", "extension_version": "2.6.0", "tabs": [{"id": "5", "title": "Hidden", "url": "https://spa.local"}]},
            wait_ms=0,
        )
        with mock.patch.object(
            browser_ext_bridge,
            "call",
            return_value={
                "ok": True,
                "bridge": "extension",
                "extension_connected": True,
                "matched": False,
                "tab_hidden": True,
                "url": "https://spa.local",
                "title": "Hidden",
            },
        ):
            wt = mcp_server.gui_browser_cdp(action="wait_for", tab_id="5", text="永远不会出现", timeout_ms=300)
            self.assertFalse(wt["ok"])
            self.assertTrue(wt["timed_out"])
            self.assertTrue(wt["tab_hidden"])
            self.assertEqual(wt.get("hint"), "tab_occluded_throttled")

    def test_live_headless_chrome_wave2_acceptance_e2e(self):
        """Real headless Chromium E2E verifying all Wave 2 browser upgrades: PAGE_NAVIGATED, opened_tabs, select_option, set_date, domcontentloaded, tab_hidden."""
        import http.server
        import socketserver

        main_html = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Wave2 E2E Bench</title>
<style>
  .ant-select-dropdown { position: fixed; top: 180px; left: 40px; width: 200px; background: #fff; border: 1px solid #888; display: none; z-index: 9999; }
  .ant-select-dropdown.open { display: block; }
  .ant-select-item-option { padding: 6px 10px; cursor: pointer; }
  .job-card { display: inline-block; padding: 10px 16px; border: 1px solid #333; cursor: pointer; margin: 6px; }
</style></head>
<body>
  <img src="/slow-img.png" alt="slow" width="2" height="2" />
  <div class="ant-form-item">
    <label for="degreeSelect">学历</label>
    <select id="degreeSelect"><option value="">请选择</option><option value="bachelor">本科</option><option value="master">硕士</option></select>
  </div>

  <div class="ant-form-item">
    <div class="ant-form-item-label"><label>期望部门</label></div>
    <div class="ant-select" id="deptSelect">
      <div class="ant-select-selector" role="combobox" onclick="document.getElementById('deptPortal').classList.toggle('open')">
        <span class="ant-select-selection-item" id="deptVal">请选择部门</span>
      </div>
    </div>
  </div>
  <div id="deptPortal" class="ant-select-dropdown">
    <div class="ant-select-item-option" role="option" onclick="document.getElementById('deptVal').innerText='基础架构'; document.getElementById('deptPortal').classList.remove('open');">基础架构</div>
    <div class="ant-select-item-option" role="option" onclick="document.getElementById('deptVal').innerText='大模型算法'; document.getElementById('deptPortal').classList.remove('open');">大模型算法</div>
  </div>

  <div class="ant-form-item">
    <div class="ant-form-item-label"><label>期望城市</label></div>
    <div class="ant-select" id="cityMulti">
      <div class="ant-select-selector" role="combobox" onclick="document.getElementById('cityPortal').classList.add('open')">
        <span id="cityTags"></span>
      </div>
    </div>
  </div>
  <div id="cityPortal" class="ant-select-dropdown" style="top:260px;">
    <div class="ant-select-item-option" role="option" onclick="window.__toggleCity('北京')">北京</div>
    <div class="ant-select-item-option" role="option" onclick="window.__toggleCity('上海')">上海</div>
    <div class="ant-select-item-option" role="option" onclick="window.__toggleCity('深圳')">深圳</div>
  </div>

  <div class="ant-form-item">
    <div class="ant-form-item-label"><label>实习时间</label></div>
    <div class="ant-picker-range">
      <input id="startDate" readonly placeholder="开始月份" />
      <input id="endDate" readonly placeholder="结束月份" />
    </div>
  </div>

  <div class="job-card" id="jobCard1" onclick="window.open('/job/42', '_blank')">大模型研发工程师（校招）</div>

  <script>
    window.__cities = [];
    window.__toggleCity = (c) => {
      if (!window.__cities.includes(c)) window.__cities.push(c);
      document.getElementById('cityTags').innerHTML = window.__cities.map(x => `<span class="ant-select-selection-item">${x}</span>`).join('');
    };
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') document.getElementById('cityPortal').classList.remove('open');
    });
  </script>
</body></html>""".encode("utf-8")
        job_html = b"<!doctype html><html><head><meta charset='utf-8'><title>Job 42 Detail</title></head><body><h1>JOB_42_OPENED</h1></body></html>"
        arrived_html = b"<!doctype html><html><head><meta charset='utf-8'><title>Arrived</title></head><body><h1>ARRIVED_FAST</h1></body></html>"
        blank_html = b"<!doctype html><html><head><meta charset='utf-8'><title>Blank Hidden</title></head><body><div id='root'></div></body></html>"

        class _Wave2Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    if self.path.startswith("/slow-img"):
                        time.sleep(3.5)
                        self.send_response(200)
                        self.send_header("Content-Type", "image/png")
                        self.end_headers()
                        self.wfile.write(b"")
                        return
                    if self.path.startswith("/job/42"):
                        body = job_html
                    elif self.path.startswith("/arrived"):
                        body = arrived_html
                    elif self.path.startswith("/blank"):
                        body = blank_html
                    else:
                        body = main_html
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        with browser_fixture.suite_browser.page() as cdp_port:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s1:
                s1.bind(("127.0.0.1", 0))
                http_port = int(s1.getsockname()[1])

            srv = _ThreadedHTTPServer(("127.0.0.1", http_port), _Wave2Handler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            url_main = f"http://127.0.0.1:{http_port}/bench"
            url_arrived = f"http://127.0.0.1:{http_port}/arrived"
            url_blank = f"http://127.0.0.1:{http_port}/blank"
            try:
                deadline = time.monotonic() + 12.0
                main_tab_id = None
                while time.monotonic() < deadline:
                    d = cdp_bridge.discover(port=cdp_port, timeout=0.5)
                    if d.get("ok") and d.get("tabs"):
                        main_tab_id = d["tabs"][0]["id"]
                        break
                    time.sleep(0.2)
                self.assertIsNotNone(main_tab_id, "Headless Chrome did not start")

                # 1. P1 #7: navigate(wait_until='domcontentloaded') returns fast despite 3.5s slow image!
                t_nav = time.perf_counter()
                nav_dcl = mcp_server.gui_browser_cdp(
                    action="navigate",
                    port=cdp_port,
                    tab_id=main_tab_id,
                    url=url_main,
                    wait_until="domcontentloaded",
                    timeout_ms=10000,
                )
                dcl_s = time.perf_counter() - t_nav
                self.assertTrue(nav_dcl["ok"], nav_dcl)
                self.assertEqual(nav_dcl["wait_until"], "domcontentloaded")
                self.assertIn("tab_hidden", nav_dcl)
                self.assertLess(dcl_s, 2.5, f"domcontentloaded waited on 3.5s slow image ({dcl_s:.2f}s)")

                # 2. P1 #6: select_option on native <select>, custom AntD single portal, and custom multi-select portal!
                so_native = mcp_server.gui_browser_cdp(
                    action="select_option", port=cdp_port, tab_id=main_tab_id, selector="#degreeSelect", option_text="硕士"
                )
                self.assertTrue(so_native["ok"], so_native)
                self.assertEqual(so_native["method"], "native_select")
                self.assertEqual(so_native["value_after"], "硕士")

                so_single = mcp_server.gui_browser_cdp(
                    action="select_option", port=cdp_port, tab_id=main_tab_id, label="期望部门", option_text="大模型算法"
                )
                self.assertTrue(so_single["ok"], so_single)
                self.assertEqual(so_single["method"], "custom_portal_select")
                self.assertIn("大模型算法", so_single["value_after"])

                so_multi = mcp_server.gui_browser_cdp(
                    action="select_option",
                    port=cdp_port,
                    tab_id=main_tab_id,
                    selector="#cityMulti",
                    option_text=["北京", "上海"],
                    multiple=True,
                )
                self.assertTrue(so_multi["ok"], so_multi)
                self.assertIn("北京", so_multi["value_after"])
                self.assertIn("上海", so_multi["value_after"])

                # 3. P1 #6 bonus: set_date on readonly range inputs
                sd = mcp_server.gui_browser_cdp(
                    action="set_date", port=cdp_port, tab_id=main_tab_id, label="实习时间", text="2025-09 ~ 2026-06"
                )
                self.assertTrue(sd["ok"], sd)
                self.assertEqual(sd["values_after"], ["2025-09", "2026-06"])

                # 4. P1 #5: click_text on job card triggers window.open with real userGesture & returns opened_tabs!
                ck = mcp_server.gui_browser_cdp(
                    action="click_text", port=cdp_port, tab_id=main_tab_id, text="大模型研发工程师"
                )
                self.assertTrue(ck["ok"], ck)
                self.assertTrue(ck.get("opened_tabs"), f"Expected opened_tabs from window.open, got: {ck}")
                self.assertTrue(any("/job/42" in t.get("url", "") for t in ck["opened_tabs"]), ck["opened_tabs"])

                # 5. P0 #3: eval_js triggering full-page navigation fast-fails with PAGE_NAVIGATED (<2s vs 15s timeout!)
                t_jump = time.perf_counter()
                ev_nav = mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=main_tab_id,
                    expression=f"(async () => {{ setTimeout(() => {{ location.href = {json.dumps(url_arrived)}; }}, 80); await new Promise(r => setTimeout(r, 12000)); return 'late'; }})()",
                    await_promise=True,
                    timeout_ms=12000,
                )
                jump_s = time.perf_counter() - t_jump
                self.assertFalse(ev_nav["ok"], ev_nav)
                self.assertEqual(ev_nav.get("error_code"), "PAGE_NAVIGATED", ev_nav)
                self.assertLess(jump_s, 2.5, f"eval_js PAGE_NAVIGATED took too long: {jump_s:.2f}s")

                # 6. P1 #4: tab_hidden + hint='tab_occluded_throttled' on blank hidden page
                mcp_server.gui_browser_cdp(action="navigate", port=cdp_port, tab_id=main_tab_id, url=url_blank, wait_until="domcontentloaded")
                mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=main_tab_id,
                    expression="Object.defineProperty(document, 'hidden', { configurable: true, get: () => true }); true",
                    await_promise=False,
                )
                gt_hid = mcp_server.gui_browser_cdp(action="get_text", port=cdp_port, tab_id=main_tab_id)
                self.assertTrue(gt_hid["ok"])
                self.assertTrue(gt_hid["tab_hidden"])
                self.assertEqual(gt_hid.get("hint"), "tab_occluded_throttled")

                sf_hid = mcp_server.gui_browser_cdp(action="snapshot_form", port=cdp_port, tab_id=main_tab_id)
                self.assertTrue(sf_hid["ok"])
                self.assertTrue(sf_hid["tab_hidden"])
                self.assertEqual(sf_hid.get("hint"), "tab_occluded_throttled")

                wf_hid = mcp_server.gui_browser_cdp(action="wait_for", port=cdp_port, tab_id=main_tab_id, text="MISSING_TEXT", timeout_ms=400)
                self.assertFalse(wf_hid["ok"])
                self.assertTrue(wf_hid["tab_hidden"])
                self.assertEqual(wf_hid.get("hint"), "tab_occluded_throttled")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_live_headless_chrome_occluded_fallback_and_open_spy_e2e(self):
        """Real headless Chromium E2E for v2.6.1: occluded mousedown select_option, covered-trigger DOM retry, off-viewport fallback + window.open spy."""
        import http.server
        import socketserver

        bench_html = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>v2.6.1 Occlusion & Fallback E2E</title>
<style>
  .ant-select-dropdown { position: fixed; top: 180px; left: 40px; width: 220px; background: #fff; border: 1px solid #888; display: none; z-index: 9999; }
  .ant-select-dropdown.open { display: block; }
  .ant-select-item-option { padding: 6px 10px; cursor: pointer; }
  #coveredWrap { position: relative; display: inline-block; margin-top: 20px; }
  #coverShield { position: absolute; inset: 0; z-index: 50000; background: rgba(0,0,0,0.01); }
  #offscreenBtn, #offscreenBlankBtn { position: fixed; left: -1200px; top: 40px; width: 120px; height: 32px; }
</style></head>
<body>
  <div class="ant-form-item">
    <div class="ant-form-item-label"><label>后台多选城市</label></div>
    <div class="ant-select" id="hiddenMulti">
      <div class="ant-select-selector" role="combobox" id="hiddenMultiTrigger">
        <span id="hiddenMultiTags"></span>
      </div>
    </div>
  </div>
  <div id="hiddenPortal" class="ant-select-dropdown">
    <div class="ant-select-item-option" role="option" data-city="北京">北京</div>
    <div class="ant-select-item-option" role="option" data-city="上海">上海</div>
    <div class="ant-select-item-option" role="option" data-city="杭州">杭州</div>
  </div>

  <div id="coveredWrap">
    <div class="ant-select" id="coveredSelect" style="width:180px;height:36px;border:1px solid #555;">
      <div class="ant-select-selector" role="combobox" id="coveredTrigger" style="width:180px;height:36px;">
        <span class="ant-select-selection-item" id="coveredVal">请选择岗位</span>
      </div>
    </div>
    <div id="coverShield" onmousedown="event.stopPropagation();" onclick="event.stopPropagation();"></div>
  </div>
  <div id="coveredPortal" class="ant-select-dropdown" style="top:280px;">
    <div class="ant-select-item-option" role="option" onclick="document.getElementById('coveredVal').innerText='算法工程师'; document.getElementById('coveredPortal').classList.remove('open');">算法工程师</div>
    <div class="ant-select-item-option" role="option" onclick="document.getElementById('coveredVal').innerText='后端开发'; document.getElementById('coveredPortal').classList.remove('open');">后端开发</div>
  </div>

  <button id="offscreenBtn" type="button" onclick="window.open('/blocked-job', '_blank')">打开职位详情</button>
  <button id="offscreenBlankBtn" type="button" onclick="window.open('', '_blank')">打开空白弹窗</button>

  <script>
    // 1. AntD-style mousedown-only multi-select trigger & options
    window.__pickedCities = [];
    document.getElementById('hiddenMultiTrigger').addEventListener('mousedown', () => {
      document.getElementById('hiddenPortal').classList.add('open');
    });
    for (const el of document.querySelectorAll('#hiddenPortal .ant-select-item-option')) {
      el.addEventListener('mousedown', () => {
        const c = el.getAttribute('data-city');
        if (!window.__pickedCities.includes(c)) window.__pickedCities.push(c);
        document.getElementById('hiddenMultiTags').innerHTML = window.__pickedCities.map(x => `<span class="ant-select-selection-item">${x}</span>`).join('');
      });
    }
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') document.getElementById('hiddenPortal').classList.remove('open');
    });

    // 2. Covered trigger opens only on direct trigger mousedown/click (blocked by #coverShield at cx,cy!)
    document.getElementById('coveredTrigger').addEventListener('mousedown', () => {
      document.getElementById('coveredPortal').classList.add('open');
    });

    // 3. Keep off-viewport buttons offscreen even after scrollIntoView to deterministically exercise out_of_viewport -> dom_click_fallback!
    for (const id of ['offscreenBtn', 'offscreenBlankBtn']) {
      document.getElementById(id).scrollIntoView = function() {};
    }
  </script>
</body></html>""".encode("utf-8")
        job_html = b"<!doctype html><html><head><meta charset='utf-8'><title>Blocked Job Opened</title></head><body><h1>RECOVERED_JOB_TAB</h1></body></html>"

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    body = job_html if self.path.startswith("/blocked-job") else bench_html
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        class _ThreadedSrv(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        with browser_fixture.suite_browser.page() as cdp_port:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s1:
                s1.bind(("127.0.0.1", 0))
                http_port = int(s1.getsockname()[1])

            srv = _ThreadedSrv(("127.0.0.1", http_port), _H)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            url_bench = f"http://127.0.0.1:{http_port}/bench"
            try:
                deadline = time.monotonic() + 12.0
                tab_id = None
                while time.monotonic() < deadline:
                    d = cdp_bridge.discover(port=cdp_port, timeout=0.5)
                    if d.get("ok") and d.get("tabs"):
                        nav0 = cdp_bridge.navigate(url_bench, port=cdp_port, wait_until="load", timeout_ms=8000)
                        if nav0.get("ok"):
                            tab_id = nav0["tab_id"]
                            break
                    time.sleep(0.2)
                self.assertIsNotNone(tab_id, "Headless Chrome did not become ready")

                # 1. Foreground covered trigger -> CDP mouse hits #coverShield (portal empty) -> automatic DOM retry opens portal!
                so_cov = mcp_server.gui_browser_cdp(
                    action="select_option",
                    port=cdp_port,
                    tab_id=tab_id,
                    selector="#coveredSelect",
                    option_text="算法工程师",
                )
                self.assertTrue(so_cov["ok"], so_cov)
                self.assertEqual(so_cov.get("open_method"), "dom_trigger_retry", so_cov)
                self.assertEqual(so_cov.get("value_after"), "算法工程师")

                # 2. Occluded tab (document.hidden === true) + mousedown-only AntD multi-select -> direct DOM mousedown succeeds!
                mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression="Object.defineProperty(document, 'hidden', { configurable: true, get: () => true }); true",
                    await_promise=False,
                )
                so_hid = mcp_server.gui_browser_cdp(
                    action="select_option",
                    port=cdp_port,
                    tab_id=tab_id,
                    selector="#hiddenMulti",
                    option_text=["北京", "上海"],
                    multiple=True,
                )
                self.assertTrue(so_hid["ok"], so_hid)
                self.assertTrue(so_hid.get("tab_hidden"))
                self.assertEqual(so_hid.get("open_method"), "dom_trigger_click")
                self.assertEqual(so_hid.get("option_click_method"), "dom_option_click")
                self.assertIn("北京", so_hid.get("value_after", ""))
                self.assertIn("上海", so_hid.get("value_after", ""))
                # Multi-select DOM Escape closed portal cleanly
                portal_open = mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression="document.getElementById('hiddenPortal').classList.contains('open')",
                    await_promise=False,
                )
                self.assertFalse(portal_open["value"], "Multi-select portal should be closed by DOM Escape fallback")

                # 3. Simulate Chromium popup blocker returning null from window.open during dom_click_fallback!
                mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression="window.open = function() { return null; }; true",
                    await_promise=False,
                )
                ck_url = mcp_server.gui_browser_cdp(
                    action="click_text",
                    port=cdp_port,
                    tab_id=tab_id,
                    text="打开职位详情",
                )
                self.assertTrue(ck_url["ok"], ck_url)
                self.assertTrue(ck_url.get("tab_hidden"))
                self.assertEqual(ck_url.get("debugger_fallback_reason"), "out_of_viewport")
                self.assertTrue(ck_url.get("popup_blocked"))
                self.assertTrue(any("/blocked-job" in u for u in ck_url.get("blocked_open_urls", [])), ck_url)
                self.assertEqual(ck_url.get("method"), "dom_click_fallback_tab_create")
                self.assertTrue(any("/blocked-job" in t.get("url", "") for t in ck_url.get("opened_tabs", [])), ck_url)

                # 4. Empty window.open("") blocked -> no blank tab created, returns hint='tab_occluded_popup_blocked'
                ck_blank = mcp_server.gui_browser_cdp(
                    action="click_text",
                    port=cdp_port,
                    tab_id=tab_id,
                    text="打开空白弹窗",
                )
                self.assertTrue(ck_blank["ok"], ck_blank)
                self.assertTrue(ck_blank.get("popup_blocked"))
                self.assertEqual(ck_blank.get("method"), "dom_click_fallback")
                self.assertEqual(ck_blank.get("hint"), "tab_occluded_popup_blocked")
                self.assertEqual(ck_blank.get("opened_tabs"), [])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_activate_tab_focus_window_win32_disambiguation_fallback_and_cdp_parity(self):
        """Verify activate_tab(focus_window=False vs True): zero focus steal in bg, multi-window title/DPI disambiguation, Win32 force_focus, visibility convergence, graceful fallback, and CDP parity."""
        from unittest import mock

        browser_ext_bridge.handle_poll(
            client_info={"browser": "Chrome", "extension_version": "2.6.2", "tabs": [{"id": "42", "title": "字节跳动校招", "url": "https://jobs.bytedance.com/apply"}]},
            wait_ms=0,
        )

        # 1. focus_window=False: stays 100% background, zero Win32 force_focus_window call, mutating_count == 0
        with mock.patch.object(
            browser_ext_bridge,
            "call",
            return_value={
                "ok": True,
                "bridge": "extension",
                "extension_connected": True,
                "tab_id": "42",
                "activated": True,
                "tab_title": "字节跳动校招",
                "tab_url": "https://jobs.bytedance.com/apply",
                "window_focused": False,
            },
        ), mock.patch.object(desktop_scope, "force_focus_window") as m_ff_bg:
            r_bg = json.loads(
                mcp_server.gui_script(
                    session_id="sess-act-bg",
                    task="后台切标签测试",
                    code="return gui.cdp('activate_tab', tab_id='42', focus_window=False)",
                )[0].text
            )
            self.assertTrue(r_bg["ok"], r_bg)
            self.assertEqual(r_bg["mutating_count"], 0)
            self.assertFalse(r_bg["result"]["window_focused"])
            m_ff_bg.assert_not_called()

        # 2. focus_window=True with 2 Chrome windows: title match selects w-200, Win32 force_focus bypasses OS lock,
        #    and probe_hidden converges document.hidden True -> False!
        two_wins = [
            {"id": "w-100", "app": "chrome", "title": "哔哩哔哩 - Google Chrome", "is_focused": False, "bounds": {"x": 0, "y": 0, "width": 1200, "height": 800}},
            {"id": "w-200", "app": "chrome", "title": "字节跳动校招 - Google Chrome", "is_focused": False, "bounds": {"x": 150, "y": 120, "width": 1800, "height": 1200}},
        ]
        probe_calls = {"n": 0}

        def fake_ext_call(action, params=None, **kw):
            if action == "activate_tab":
                return {
                    "ok": True,
                    "bridge": "extension",
                    "extension_connected": True,
                    "tab_id": "42",
                    "activated": True,
                    "tab_title": "字节跳动校招",
                    "tab_url": "https://jobs.bytedance.com/apply",
                    "chrome_window_id": 9,
                    "window_bounds": {"left": 100, "top": 80, "width": 1200, "height": 800},
                    "window_focused": False,  # OS ForegroundLockTimeout blocked chrome.windows.update!
                }
            if action == "probe_hidden":
                probe_calls["n"] += 1
                return {"ok": True, "bridge": "extension", "extension_connected": True, "tab_id": "42", "tab_hidden": probe_calls["n"] < 2}
            return {"ok": True, "bridge": "extension", "extension_connected": True}

        with mock.patch.object(browser_ext_bridge, "call", side_effect=fake_ext_call), \
            mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, two_wins, None)), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=99999), \
            mock.patch.object(desktop_scope, "is_minimized", return_value=False), \
            mock.patch.object(desktop_scope, "force_focus_window", return_value=True) as m_ff_fg:
            r_fg = mcp_server.gui_browser_cdp(action="activate_tab", tab_id="42", focus_window=True)
            self.assertTrue(r_fg["ok"], r_fg)
            self.assertTrue(r_fg["activated"])
            self.assertTrue(r_fg["window_focused"])
            self.assertEqual(r_fg["window_id"], "w-200")
            self.assertEqual(r_fg["focus_method"], "win32_force_focus")
            self.assertIs(r_fg.get("tab_hidden"), False)
            m_ff_fg.assert_called_once_with("w-200")
            self.assertEqual(probe_calls["n"], 2)

        # 2b. DPI-aware bounds disambiguation when two Chrome windows share identical titles
        dup_wins = [
            {"id": "w-301", "app": "chrome", "title": "新标签页 - Google Chrome", "is_focused": True, "bounds": {"x": 0, "y": 0, "width": 1200, "height": 800}},
            {"id": "w-302", "app": "chrome", "title": "新标签页 - Google Chrome", "is_focused": False, "bounds": {"x": 150, "y": 120, "width": 1800, "height": 1200}},
        ]
        with mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, dup_wins, None)):
            picked_wid = mcp_server._find_browser_window_id(
                "Chrome",
                tab_title="新标签页",
                window_bounds={"left": 100, "top": 80, "width": 1200, "height": 800},  # 150% DPI -> w-302!
            )
            self.assertEqual(picked_wid, "w-302")

        # 3. No matching browser window / Win32 focus failure degrades gracefully while preserving ok=True, activated=True
        with mock.patch.object(
            browser_ext_bridge,
            "call",
            return_value={
                "ok": True,
                "bridge": "extension",
                "extension_connected": True,
                "tab_id": "42",
                "activated": True,
                "tab_title": "字节跳动校招",
                "window_focused": False,
            },
        ), mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, [], None)), \
            mock.patch.object(desktop_scope, "visible_top_windows", return_value=[]):
            r_nowin = mcp_server.gui_browser_cdp(action="activate_tab", tab_id="42", focus_window=True)
            self.assertTrue(r_nowin["ok"], r_nowin)
            self.assertTrue(r_nowin["activated"])
            self.assertFalse(r_nowin["window_focused"])
            self.assertEqual(r_nowin.get("focus_warning"), "browser_window_not_found")

        with mock.patch.object(
            browser_ext_bridge,
            "call",
            return_value={
                "ok": True,
                "bridge": "extension",
                "extension_connected": True,
                "tab_id": "42",
                "activated": True,
                "tab_title": "字节跳动校招",
                "window_focused": False,
            },
        ), mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, two_wins, None)), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=99999), \
            mock.patch.object(desktop_scope, "is_minimized", return_value=False), \
            mock.patch.object(desktop_scope, "force_focus_window", return_value=False):
            r_fail = mcp_server.gui_browser_cdp(action="activate_tab", tab_id="42", focus_window=True)
            self.assertTrue(r_fail["ok"], r_fail)
            self.assertTrue(r_fail["activated"])
            self.assertFalse(r_fail["window_focused"])
            self.assertEqual(r_fail.get("focus_warning"), "win32_force_focus_failed")

        # 4. Direct CDP path parity: cdp_bridge.activate_tab(with tab_title) + focus_window=True calls force_focus_window("w-200")
        browser_ext_bridge.reset()
        with mock.patch.object(
            cdp_bridge,
            "activate_tab",
            return_value={
                "ok": True,
                "cdp_available": True,
                "port": 9222,
                "tab_id": "CDP-42",
                "activated": True,
                "tab_title": "字节跳动校招",
                "tab_url": "https://jobs.bytedance.com/apply",
                "window_focused": False,
            },
        ), mock.patch.object(
            cdp_bridge,
            "eval_js",
            return_value={"ok": True, "cdp_available": True, "value": False},
        ), mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, two_wins, None)), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=99999), \
            mock.patch.object(desktop_scope, "is_minimized", return_value=False), \
            mock.patch.object(desktop_scope, "force_focus_window", return_value=True) as m_ff_cdp:
            r_cdp = mcp_server.gui_browser_cdp(action="activate_tab", port=9222, tab_id="CDP-42", focus_window=True)
            self.assertTrue(r_cdp["ok"], r_cdp)
            self.assertTrue(r_cdp["window_focused"])
            self.assertEqual(r_cdp["window_id"], "w-200")
            self.assertEqual(r_cdp["focus_method"], "win32_force_focus")
            self.assertIs(r_cdp.get("tab_hidden"), False)
            m_ff_cdp.assert_called_once_with("w-200")


# ---------------------------------------------------------------------------
# Group 17: v2.6.3 AntD v3 set_date, eval_js CSP Debugger Fallback & Top-Modal click_text
# ---------------------------------------------------------------------------
class TestGroup17V263AntdV3CspAndTopModal(unittest.TestCase):
    def setUp(self):
        browser_ext_bridge.reset()

    def tearDown(self):
        browser_ext_bridge.reset()
        gui_script.clear_all_sessions()
        _reset_gui_overlay_defaults()

    @staticmethod
    def _extract_js_function(source: str, signature_prefix: str) -> str:
        """Extract a top-level JS function definition by balanced brace scanning."""
        start = source.find(signature_prefix)
        if start < 0:
            raise AssertionError(f"Could not find JS function starting with: {signature_prefix!r}")
        brace_open = source.find("{", start)
        if brace_open < 0:
            raise AssertionError(f"No opening brace for {signature_prefix!r}")
        depth = 0
        i = brace_open
        in_str: str | None = None
        escaped = False
        in_line_comment = False
        in_block_comment = False
        n = len(source)
        while i < n:
            ch = source[i]
            nxt = source[i + 1] if i + 1 < n else ""
            if in_line_comment:
                if ch == "\n":
                    in_line_comment = False
                i += 1
                continue
            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue
            if in_str is not None:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_str:
                    in_str = None
                i += 1
                continue
            if ch == "/" and nxt == "/":
                in_line_comment = True
                i += 2
                continue
            if ch == "/" and nxt == "*":
                in_block_comment = True
                i += 2
                continue
            if ch in ('"', "'", "`"):
                in_str = ch
                i += 1
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return source[start : i + 1]
            i += 1
        raise AssertionError(f"Unbalanced braces for {signature_prefix!r}")

    def test_extension_eval_js_csp_debugger_fallback_unit(self):
        """Run real background.js runEvalJsWithNavGuard in Node.js to verify CSP unsafe-eval -> chrome.debugger Runtime.evaluate fallback, bare object & comment handling, PAGE_NAVIGATED fast-fail, and non-CSP isolation."""
        ext_dir = PLUGIN_ROOT / "extensions" / "browser-bridge"
        manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
        ver = str(manifest.get("version") or "")
        ver_tuple = tuple(int(p) for p in ver.split(".") if p.isdigit())
        self.assertGreaterEqual(ver_tuple, (2, 6, 3), f"Expected extension version >= 2.6.3, got {ver!r}")

        bg_path = ext_dir / "background.js"
        harness_js = r"""
const fs = require('fs');
const vm = require('vm');
const bgSrc = fs.readFileSync(process.argv[1], 'utf8');

const tabUpdateListeners = new Set();
const tabRemoveListeners = new Set();
let mode = 'csp_ok';
const calls = { attach: [], send: [], detach: [], exec: [] };

const chromeMock = {
  runtime: { onInstalled: { addListener() {} }, onStartup: { addListener() {} }, onMessage: { addListener() {} } },
  alarms: { create() {}, onAlarm: { addListener() {} } },
  action: { setBadgeText() {}, setBadgeBackgroundColor() {} },
  storage: { local: { get: async () => ({ enabled: false, baseUrl: 'http://127.0.0.1:18765', token: '' }), set: async () => {} } },
  tabs: {
    onUpdated: { addListener: (fn) => tabUpdateListeners.add(fn), removeListener: (fn) => tabUpdateListeners.delete(fn) },
    onRemoved: { addListener: (fn) => tabRemoveListeners.add(fn), removeListener: (fn) => tabRemoveListeners.delete(fn) },
    get: async (tid) => ({ id: tid, url: mode === 'csp_nav' ? 'https://talent.baidu.com/next' : 'https://talent.baidu.com/jobs/list', discarded: false, status: 'complete' }),
    query: async () => [],
  },
  scripting: {
    executeScript: async (opts) => {
      calls.exec.push({ world: opts.world, fn: opts.func && opts.func.name });
      if (opts.func && opts.func.name === 'pageEvalJs') {
        if (mode === 'non_csp_err') {
          return [{ result: { ok: false, error: 'ReferenceError: missingVar is not defined', tab_hidden: false } }];
        }
        return [{
          result: {
            ok: false,
            error: "Evaluating a string as JavaScript violates the following Content Security Policy directive because 'unsafe-eval' is not an allowed source of script: script-src 'self' *.baidu.com 'unsafe-inline'",
            tab_hidden: false,
          }
        }];
      }
      // probeTabHidden / liveness probe in ISOLATED world
      return [{ result: { hidden: false, text_len: 120 } }];
    }
  },
  debugger: {
    attach: async (target, ver) => { calls.attach.push({ target, ver }); },
    detach: async (target) => { calls.detach.push({ target }); },
    sendCommand: async (target, method, params) => {
      calls.send.push({ target, method, params });
      if (mode === 'csp_nav') {
        return await new Promise(() => {
          setTimeout(() => {
            for (const fn of Array.from(tabUpdateListeners)) {
              fn(target.tabId, { status: 'loading', url: 'https://talent.baidu.com/next' }, { id: target.tabId, url: 'https://talent.baidu.com/next' });
            }
          }, 40);
        });
      }
      if (mode === 'csp_obj') {
        return { result: { type: 'object', value: { a: 1, b: 2 } } };
      }
      return { result: { type: 'object', value: { jobs: 42, exprSeen: params.expression } } };
    }
  }
};

const ctx = vm.createContext({
  chrome: chromeMock,
  navigator: { userAgent: 'Chrome/130' },
  fetch: async () => { throw new Error('no fetch in unit test'); },
  URL, console, setTimeout, clearTimeout, Promise, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Symbol, RegExp, Error, JSON,
});
vm.runInContext(bgSrc, ctx);

(async () => {
  // 1. Strict CSP unsafe-eval error -> automatic debugger Runtime.evaluate fallback
  mode = 'csp_ok';
  const r1 = await ctx.runEvalJsWithNavGuard(77, '(async () => ({ jobs: 42 }))() // comment', true, 5000);

  // 2. Bare object literal wrapped cleanly in (\n{...}\n)
  mode = 'csp_obj';
  const r2 = await ctx.runEvalJsWithNavGuard(77, '{ a: 1, b: 2 }', false, 5000);

  // 3. PAGE_NAVIGATED fast-fail during CSP debugger fallback + guaranteed detach
  mode = 'csp_nav';
  const tNav = Date.now();
  const r3 = await ctx.runEvalJsWithNavGuard(77, '(async () => { await new Promise(() => {}); })()', true, 8000);
  const navMs = Date.now() - tNav;

  // 4. Non-CSP runtime error must NOT attach debugger
  const attachBefore4 = calls.attach.length;
  mode = 'non_csp_err';
  const r4 = await ctx.runEvalJsWithNavGuard(77, 'missingVar', true, 5000);
  const attachAfter4 = calls.attach.length;

  console.log(JSON.stringify({
    extVersion: vm.runInContext('EXT_VERSION', ctx),
    r1, r2, r3, navMs, r4,
    attachCount: calls.attach.length,
    detachCount: calls.detach.length,
    attachDelta4: attachAfter4 - attachBefore4,
    sendCalls: calls.send,
  }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", harness_js, str(bg_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"Node harness failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["extVersion"], ver)

        # 1. CSP fallback succeeded with exact method annotation and awaitPromise=True
        r1 = out["r1"]
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["method"], "debugger_runtime_evaluate_csp_fallback")
        self.assertEqual(r1["value"]["jobs"], 42)
        self.assertEqual(r1["value"]["exprSeen"], "(async () => ({ jobs: 42 }))() // comment")
        self.assertEqual(out["sendCalls"][0]["method"], "Runtime.evaluate")
        self.assertTrue(out["sendCalls"][0]["params"]["awaitPromise"])
        self.assertTrue(out["sendCalls"][0]["params"]["returnByValue"])

        # 2. Bare object literal wrapped cleanly with newline guard
        r2 = out["r2"]
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["value"], {"a": 1, "b": 2})
        self.assertEqual(out["sendCalls"][1]["params"]["expression"], "(\n{ a: 1, b: 2 }\n)")
        self.assertFalse(out["sendCalls"][1]["params"]["awaitPromise"])

        # 3. PAGE_NAVIGATED fast-fail in <1s and debugger detached every single time
        r3 = out["r3"]
        self.assertFalse(r3["ok"], r3)
        self.assertEqual(r3["error_code"], "PAGE_NAVIGATED")
        self.assertEqual(r3["method"], "debugger_runtime_evaluate_csp_fallback")
        self.assertLess(out["navMs"], 1500)
        self.assertEqual(out["attachCount"], 3)
        self.assertEqual(out["detachCount"], 3)

        # 4. Non-CSP error returns cleanly without touching chrome.debugger
        r4 = out["r4"]
        self.assertFalse(r4["ok"], r4)
        self.assertIn("ReferenceError", r4["error"])
        self.assertEqual(out["attachDelta4"], 0)

    def test_live_headless_chrome_v263_antd_v3_set_date_csp_and_top_modal_e2e(self):
        """Real headless Chromium E2E verifying P0 (set_date false-positive fix + AntD v3 Date/Month/RangePicker + popup cleanup), P1 (strict CSP page), and P2 (multi-layer modal top-priority click_text) across BOTH cdp_bridge AND background.js functions."""
        import http.server
        import socketserver

        antd_html = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>v2.6.3 AntD v3 DatePicker E2E</title>
<style>
  body { font-family: sans-serif; padding: 30px; }
  .ant-calendar-picker { display: inline-block; margin: 12px; }
  .ant-calendar-picker-input { width: 220px; height: 32px; padding: 4px 8px; }
  .ant-calendar-picker-container { position: fixed; top: 140px; left: 40px; width: 320px; background: #fff; border: 1px solid #999; padding: 8px; z-index: 1050; }
  .ant-calendar-picker-container.slide-up-enter { opacity: 0; }
  .ant-calendar-picker-container.slide-up-leave { opacity: 1; }
  .ant-calendar-picker-container-hidden { display: none !important; }
  .ant-calendar-range { width: 620px; display: flex; gap: 16px; }
  .ant-calendar-date, .ant-calendar-month-panel-month, .ant-calendar-year-panel-year { display: inline-block; width: 42px; height: 26px; line-height: 26px; text-align: center; cursor: pointer; margin: 2px; border: 1px solid #eee; }
  .ant-calendar-selected-day .ant-calendar-date { background: #1890ff; color: #fff; }
</style></head>
<body>
  <!-- Pre-existing stale visible calendar container to verify set_date NEVER touches it -->
  <div id="staleCal" class="ant-calendar-picker-container" style="left:700px; top:20px; width:140px;">
    <div class="ant-calendar-header"><span class="ant-calendar-year-select">1999年</span></div>
  </div>

  <!-- 1. Stubborn controlled readonly input (rolls back direct writes & popup rejects changes, closes on Escape) -->
  <div class="ant-form-item">
    <span class="ant-calendar-picker" id="stubbornWrap">
      <input id="stubbornDate" class="ant-calendar-picker-input" readonly value="2029-04-01" placeholder="yyyy-mm-dd" />
    </span>
  </div>

  <!-- 2. AntD v3 DatePicker (controlled readonly outer input initialized to 2029-04-30, same day=30!) -->
  <div class="ant-form-item">
    <span class="ant-calendar-picker" id="antdDateWrap">
      <input id="antdDate" class="ant-calendar-picker-input" readonly value="2029-04-30" placeholder="yyyy-mm-dd" />
    </span>
  </div>

  <!-- 3. AntD v3 MonthPicker (controlled readonly, supports year panel + decade buttons + prev/next year + 12 month cells) -->
  <div class="ant-form-item">
    <span class="ant-calendar-picker" id="antdMonthWrap">
      <input id="antdMonth" class="ant-calendar-picker-input" readonly value="2024-09" placeholder="yyyy-mm" />
    </span>
  </div>

  <!-- 4. AntD v3 RangePicker (2 readonly inputs, async right-panel re-render after clicking start day) -->
  <div class="ant-form-item">
    <span class="ant-calendar-picker ant-picker-range" id="antdRangeWrap">
      <input id="antdRangeStart" class="ant-calendar-range-picker-input" readonly value="2024-01-01" />
      <span>~</span>
      <input id="antdRangeEnd" class="ant-calendar-range-picker-input" readonly value="2024-06-01" />
    </span>
  </div>

  <script>
    const nativeSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    function makeControlledRollback(inp, getState) {
      inp.addEventListener('input', () => {
        setTimeout(() => { nativeSetter.call(inp, getState()); }, 5);
      });
      inp.addEventListener('change', () => {
        setTimeout(() => { nativeSetter.call(inp, getState()); }, 5);
      });
    }

    // Stubborn picker starts in slide-up-enter (opacity: 0) & only closes via rc-trigger document mousedown + animationend
    let stubbornVal = '2029-04-01';
    const stubbornInp = document.getElementById('stubbornDate');
    makeControlledRollback(stubbornInp, () => stubbornVal);
    stubbornInp.addEventListener('click', () => {
      if (document.getElementById('stubbornPopup')) return;
      const pop = document.createElement('div');
      pop.id = 'stubbornPopup';
      pop.className = 'ant-calendar-picker-container slide-up-enter slide-up-enter-active';
      pop.addEventListener('animationend', () => {
        if (pop.classList.contains('slide-up-enter')) {
          pop.classList.remove('slide-up-enter', 'slide-up-enter-active');
        }
      });
      pop.innerHTML = '<div class="ant-calendar"><input class="ant-calendar-input" value="2029-04-01" /></div>';
      document.body.appendChild(pop);
    });

    // --- 2. AntD v3 DatePicker ---
    let dateState = { year: 2029, month: 4, day: 30, value: '2029-04-30' };
    const dateInp = document.getElementById('antdDate');
    makeControlledRollback(dateInp, () => dateState.value);
    function renderDatePopup(pop) {
      const p2 = n => (n < 10 ? '0' + n : String(n));
      let cells = '';
      for (let d = 1; d <= 30; d++) {
        const selCls = d === dateState.day ? ' ant-calendar-selected-day' : '';
        cells += `<span class="ant-calendar-cell${selCls}"><span class="ant-calendar-date">${d}</span></span>`;
      }
      pop.innerHTML = `
        <div class="ant-calendar">
          <input class="ant-calendar-input" placeholder="yyyy-mm-dd" value="${dateState.year}-${p2(dateState.month)}-${p2(dateState.day)}" />
          <div class="ant-calendar-header">
            <a class="ant-calendar-prev-year-btn">&laquo;</a>
            <a class="ant-calendar-prev-month-btn">&lsaquo;</a>
            <a class="ant-calendar-year-select">${dateState.year}年</a>
            <a class="ant-calendar-month-select">${dateState.month}月</a>
            <a class="ant-calendar-next-month-btn">&rsaquo;</a>
            <a class="ant-calendar-next-year-btn">&raquo;</a>
          </div>
          <div class="ant-calendar-body">${cells}</div>
        </div>`;
      const calInp = pop.querySelector('.ant-calendar-input');
      // Wire ONLY __reactEventHandlers$test.onChange (not native input listener) to exercise React fallback too!
      calInp.__reactEventHandlers$test = {
        onChange: (ev) => {
          const m = String(ev.target.value || '').trim().match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/);
          if (m) {
            dateState.year = Number(m[1]);
            dateState.month = Number(m[2]);
            dateState.day = Number(m[3]);
            renderDatePopup(pop);
          }
        }
      };
      pop.querySelector('.ant-calendar-prev-year-btn').onclick = () => { dateState.year--; renderDatePopup(pop); };
      pop.querySelector('.ant-calendar-next-year-btn').onclick = () => { dateState.year++; renderDatePopup(pop); };
      pop.querySelector('.ant-calendar-prev-month-btn').onclick = () => { dateState.month = dateState.month > 1 ? dateState.month - 1 : 12; renderDatePopup(pop); };
      pop.querySelector('.ant-calendar-next-month-btn').onclick = () => { dateState.month = dateState.month < 12 ? dateState.month + 1 : 1; renderDatePopup(pop); };
      for (const dEl of pop.querySelectorAll('.ant-calendar-date')) {
        dEl.onclick = () => {
          dateState.day = Number(dEl.textContent);
          dateState.value = `${dateState.year}-${p2(dateState.month)}-${p2(dateState.day)}`;
          nativeSetter.call(dateInp, dateState.value);
          pop.remove();
        };
      }
    }
    dateInp.addEventListener('click', () => {
      if (document.getElementById('antdDatePopup')) return;
      const pop = document.createElement('div');
      pop.id = 'antdDatePopup';
      pop.className = 'ant-calendar-picker-container';
      document.body.appendChild(pop);
      renderDatePopup(pop);
    });

    // --- 3. AntD v3 MonthPicker (faithful rc-trigger + rc-animate + boundary decade cells) ---
    let monthState = { year: 2024, month: 9, value: '2024-09', mode: 'month', decadeStart: 2020 };
    const monthInp = document.getElementById('antdMonth');
    makeControlledRollback(monthInp, () => monthState.value);
    const cnMonths = ['一月','二月','三月','四月','五月','六月','七月','八月','九月','十月','十一月','十二月'];
    function startRcLeave(pop) {
      if (!pop || !pop.isConnected || pop.classList.contains('slide-up-leave')) return;
      pop.classList.remove('slide-up-enter', 'slide-up-enter-active');
      pop.classList.add('slide-up-leave', 'slide-up-leave-active');
      // Only remove on animationend (reproduces paused CSS @keyframes in background tab!)
      pop.addEventListener('animationend', () => {
        if (pop.classList.contains('slide-up-leave')) pop.remove();
      }, { once: true });
    }
    function renderMonthPopup(pop) {
      const p2 = n => (n < 10 ? '0' + n : String(n));
      if (monthState.mode === 'year') {
        // Real AntD v3 renders 12 cells: boundary last-decade year + 10 decade years + boundary next-decade year!
        let yCells = `<span class="ant-calendar-year-panel-cell ant-calendar-year-panel-last-decade-cell"><a class="ant-calendar-year-panel-year">${monthState.decadeStart - 1}</a></span>`;
        for (let y = monthState.decadeStart; y < monthState.decadeStart + 10; y++) {
          yCells += `<span class="ant-calendar-year-panel-cell"><a class="ant-calendar-year-panel-year">${y}</a></span>`;
        }
        yCells += `<span class="ant-calendar-year-panel-cell ant-calendar-year-panel-next-decade-cell"><a class="ant-calendar-year-panel-year">${monthState.decadeStart + 10}</a></span>`;
        pop.innerHTML = `
          <div class="ant-calendar ant-calendar-month ant-calendar-month-calendar">
            <div class="ant-calendar-year-panel">
              <div class="ant-calendar-year-panel-header">
                <a class="ant-calendar-year-panel-prev-decade-btn">&laquo;</a>
                <a class="ant-calendar-year-panel-decade-select"><span class="ant-calendar-year-panel-decade-select-content">${monthState.decadeStart}-${monthState.decadeStart + 9}</span></a>
                <a class="ant-calendar-year-panel-next-decade-btn">&raquo;</a>
              </div>
              <div class="ant-calendar-year-panel-body">${yCells}</div>
            </div>
          </div>`;
        pop.querySelector('.ant-calendar-year-panel-prev-decade-btn').onclick = () => { monthState.decadeStart -= 10; renderMonthPopup(pop); };
        pop.querySelector('.ant-calendar-year-panel-next-decade-btn').onclick = () => { monthState.decadeStart += 10; renderMonthPopup(pop); };
        for (const yc of pop.querySelectorAll('.ant-calendar-year-panel-year')) {
          yc.onclick = () => {
            const cell = yc.closest('.ant-calendar-year-panel-cell');
            if (cell && cell.classList.contains('ant-calendar-year-panel-last-decade-cell')) {
              monthState.decadeStart -= 10;
              renderMonthPopup(pop);
              return;
            }
            if (cell && cell.classList.contains('ant-calendar-year-panel-next-decade-cell')) {
              monthState.decadeStart += 10;
              renderMonthPopup(pop);
              return;
            }
            monthState.year = Number(yc.textContent);
            monthState.mode = 'month';
            renderMonthPopup(pop);
          };
        }
        return;
      }
      let mCells = '';
      for (let i = 0; i < 12; i++) {
        mCells += `<span class="ant-calendar-month-panel-cell"><a class="ant-calendar-month-panel-month">${cnMonths[i]}</a></span>`;
      }
      pop.innerHTML = `
        <div class="ant-calendar ant-calendar-month ant-calendar-month-calendar">
          <!-- Real AntD v3 renders an outer .ant-calendar-header BEFORE .ant-calendar-month-panel (decoy/covered!) -->
          <div class="ant-calendar-header">
            <a class="ant-calendar-prev-year-btn">&laquo;</a>
            <a class="ant-calendar-year-select">2024年</a>
            <a class="ant-calendar-next-year-btn">&raquo;</a>
          </div>
          <div class="ant-calendar-month-panel">
            <div class="ant-calendar-month-panel-header">
              <a class="ant-calendar-month-panel-prev-year-btn">&laquo;</a>
              <a class="ant-calendar-month-panel-year-select"><span class="ant-calendar-month-panel-year-select-content">${monthState.year}</span><span class="ant-calendar-month-panel-year-select-arrow">x</span></a>
              <a class="ant-calendar-month-panel-next-year-btn">&raquo;</a>
            </div>
            <div class="ant-calendar-month-panel-body">${mCells}</div>
          </div>
        </div>`;
      pop.querySelector('.ant-calendar-month-panel-prev-year-btn').onclick = () => { monthState.year--; renderMonthPopup(pop); };
      pop.querySelector('.ant-calendar-month-panel-next-year-btn').onclick = () => { monthState.year++; renderMonthPopup(pop); };
      pop.querySelector('.ant-calendar-month-panel-year-select').onclick = () => {
        monthState.decadeStart = Math.floor(monthState.year / 10) * 10;
        monthState.mode = 'year';
        renderMonthPopup(pop);
      };
      const ms = pop.querySelectorAll('.ant-calendar-month-panel-month');
      ms.forEach((mc, idx) => {
        mc.onclick = () => {
          monthState.month = idx + 1;
          monthState.value = `${monthState.year}-${p2(monthState.month)}`;
          nativeSetter.call(monthInp, monthState.value);
          startRcLeave(pop);
        };
      });
    }
    monthInp.addEventListener('click', () => {
      if (document.getElementById('antdMonthPopup')) return;
      monthState.mode = 'month';
      const pop = document.createElement('div');
      pop.id = 'antdMonthPopup';
      // Starts in slide-up-enter (opacity: 0) until animationend fires (exact AntD v3 background-tab behavior!)
      pop.className = 'ant-calendar-picker-container slide-up-enter slide-up-enter-active';
      pop.addEventListener('animationend', () => {
        if (pop.classList.contains('slide-up-enter')) {
          pop.classList.remove('slide-up-enter', 'slide-up-enter-active');
        }
      });
      document.body.appendChild(pop);
      renderMonthPopup(pop);
    });
    // rc-trigger closes ONLY on document mousedown outside popup & trigger (NOT Escape!)
    document.addEventListener('mousedown', (e) => {
      for (const id of ['stubbornPopup', 'antdMonthPopup']) {
        const pop = document.getElementById(id);
        if (pop && !pop.contains(e.target) && e.target !== stubbornInp && e.target !== monthInp) {
          startRcLeave(pop);
        }
      }
    });

    // --- 4. AntD v3 RangePicker (async right panel re-render after start pick) ---
    let rangeState = { lY: 2024, lM: 1, rY: 2024, rM: 2, start: '2024-01-01', end: '2024-06-01', pendingStart: null };
    const rStartInp = document.getElementById('antdRangeStart');
    const rEndInp = document.getElementById('antdRangeEnd');
    makeControlledRollback(rStartInp, () => rangeState.start);
    makeControlledRollback(rEndInp, () => rangeState.end);
    function renderRangePopup(pop) {
      const p2 = n => (n < 10 ? '0' + n : String(n));
      const mkDays = (side) => {
        let h = '';
        for (let d = 1; d <= 28; d++) h += `<span class="ant-calendar-cell"><span class="ant-calendar-date" data-side="${side}" data-day="${d}">${d}</span></span>`;
        return h;
      };
      pop.innerHTML = `
        <div class="ant-calendar ant-calendar-range">
          <div class="ant-calendar-range-left">
            <div class="ant-calendar-header">
              <a class="ant-calendar-prev-year-btn">&laquo;</a>
              <a class="ant-calendar-prev-month-btn">&lsaquo;</a>
              <a class="ant-calendar-year-select">${rangeState.lY}年</a>
              <a class="ant-calendar-month-select">${rangeState.lM}月</a>
              <a class="ant-calendar-next-month-btn">&rsaquo;</a>
              <a class="ant-calendar-next-year-btn">&raquo;</a>
            </div>
            <div class="ant-calendar-body">${mkDays('left')}</div>
          </div>
          <div class="ant-calendar-range-right">
            <div class="ant-calendar-header">
              <a class="ant-calendar-prev-year-btn">&laquo;</a>
              <a class="ant-calendar-prev-month-btn">&lsaquo;</a>
              <a class="ant-calendar-year-select">${rangeState.rY}年</a>
              <a class="ant-calendar-month-select">${rangeState.rM}月</a>
              <a class="ant-calendar-next-month-btn">&rsaquo;</a>
              <a class="ant-calendar-next-year-btn">&raquo;</a>
            </div>
            <div class="ant-calendar-body">${mkDays('right')}</div>
          </div>
        </div>`;
      const lp = pop.querySelector('.ant-calendar-range-left');
      const rp = pop.querySelector('.ant-calendar-range-right');
      lp.querySelector('.ant-calendar-prev-year-btn').onclick = () => { rangeState.lY--; renderRangePopup(pop); };
      lp.querySelector('.ant-calendar-next-year-btn').onclick = () => { rangeState.lY++; renderRangePopup(pop); };
      lp.querySelector('.ant-calendar-prev-month-btn').onclick = () => { rangeState.lM = rangeState.lM > 1 ? rangeState.lM - 1 : 12; renderRangePopup(pop); };
      lp.querySelector('.ant-calendar-next-month-btn').onclick = () => { rangeState.lM = rangeState.lM < 12 ? rangeState.lM + 1 : 1; renderRangePopup(pop); };
      rp.querySelector('.ant-calendar-prev-year-btn').onclick = () => { rangeState.rY--; renderRangePopup(pop); };
      rp.querySelector('.ant-calendar-next-year-btn').onclick = () => { rangeState.rY++; renderRangePopup(pop); };
      rp.querySelector('.ant-calendar-prev-month-btn').onclick = () => { rangeState.rM = rangeState.rM > 1 ? rangeState.rM - 1 : 12; renderRangePopup(pop); };
      rp.querySelector('.ant-calendar-next-month-btn').onclick = () => { rangeState.rM = rangeState.rM < 12 ? rangeState.rM + 1 : 1; renderRangePopup(pop); };
      for (const el of pop.querySelectorAll('.ant-calendar-date')) {
        el.onclick = () => {
          const side = el.getAttribute('data-side');
          const d = Number(el.getAttribute('data-day'));
          const y = side === 'left' ? rangeState.lY : rangeState.rY;
          const m = side === 'left' ? rangeState.lM : rangeState.rM;
          const formatted = `${y}-${p2(m)}-${p2(d)}`;
          if (!rangeState.pendingStart) {
            rangeState.pendingStart = formatted;
            // Async React re-render of right panel after start pick!
            setTimeout(() => {
              rangeState.rY = y;
              rangeState.rM = m < 12 ? m + 1 : 1;
              if (m === 12) rangeState.rY++;
              if (pop.isConnected) renderRangePopup(pop);
            }, 35);
          } else {
            rangeState.start = rangeState.pendingStart;
            rangeState.end = formatted;
            rangeState.pendingStart = null;
            nativeSetter.call(rStartInp, rangeState.start);
            nativeSetter.call(rEndInp, rangeState.end);
            pop.remove();
          }
        };
      }
    }
    document.getElementById('antdRangeWrap').addEventListener('click', () => {
      if (document.getElementById('antdRangePopup')) return;
      rangeState.pendingStart = null;
      const pop = document.createElement('div');
      pop.id = 'antdRangePopup';
      pop.className = 'ant-calendar-picker-container';
      document.body.appendChild(pop);
      renderRangePopup(pop);
    });

    // Global Escape closes Date/Range popups (stubbornPopup & antdMonthPopup deliberately ignore Escape to test rc-trigger mousedown!)
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        for (const id of ['antdDatePopup', 'antdRangePopup']) {
          const el = document.getElementById(id);
          if (el) el.remove();
        }
      }
    });
  </script>
</body></html>""".encode("utf-8")

        modal_html = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>v2.6.3 Multi-Layer Modal click_text E2E</title>
<style>
  body { font-family: sans-serif; padding: 20px; }
  .ant-modal-wrap { position: fixed; inset: 0; display: flex; align-items: center; justify-content: center; }
  .ant-modal { width: 360px; height: 180px; background: #fff; border: 1px solid #666; padding: 16px; }
  .ant-modal-wrap.hidden-opacity { opacity: 0; pointer-events: none; z-index: 1000; }
  .ant-modal-wrap.hidden-display { display: none; z-index: 1000; }
  .ant-modal-wrap.low-visible { z-index: 1000; }
  .ant-modal-wrap.high-visible { z-index: 2000; }
  button span { pointer-events: none; }
</style></head>
<body>
  <button id="bgBtn" onclick="window.__clicked.push('bg')">确定</button>

  <!-- Scenario A: hidden earlier login modals + top visible resume modal -->
  <div id="loginModalOpacity" class="ant-modal-wrap hidden-opacity">
    <div class="ant-modal" role="dialog"><p>请先登录</p><button id="loginOpacityOk" onclick="window.__clicked.push('login_opacity')"><span>确定</span></button></div>
  </div>
  <div id="loginModalAria" class="ant-modal-wrap" aria-hidden="true" style="z-index:1001;">
    <div class="ant-modal" role="dialog"><p>请先登录(aria)</p><button id="loginAriaOk" onclick="window.__clicked.push('login_aria')"><span>确定</span></button></div>
  </div>
  <div id="loginModalDisp" class="ant-modal-wrap hidden-display">
    <div class="ant-modal" role="dialog"><p>请先登录(display)</p><button id="loginDispOk" onclick="window.__clicked.push('login_disp')"><span>确定</span></button></div>
  </div>
  <div id="resumeModal" class="ant-modal-wrap high-visible">
    <div class="ant-modal" role="dialog"><p>请切换简历类型并完善信息</p><button id="resumeOk" onclick="window.__clicked.push('resume_top')"><span>确定</span></button></div>
  </div>

  <!-- Scenario B: lower visible modal placed AFTER higher z-index modal in DOM -->
  <div id="lowerVisibleModal" class="ant-modal-wrap low-visible" style="display:none;">
    <div class="ant-modal" role="dialog"><p>底层可见弹窗</p><button id="lowOk" onclick="window.__clicked.push('low_visible')"><span>确定</span></button></div>
  </div>

  <script>
    window.__clicked = [];
  </script>
</body></html>""".encode("utf-8")

        csp_html = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Strict CSP Page</title></head>
<body>
  <h1>百度校招职位列表</h1>
  <form>
    <div class="ant-form-item"><label for="kw">关键词</label><input id="kw" name="kw" type="text" value="" /></div>
    <input id="resumeFile" type="file" />
  </form>
  <script>
    try { new Function('return 1')(); window.__pageEvalCheck = 'ALLOWED'; }
    catch (e) { window.__pageEvalCheck = String(e); }
  </script>
</body></html>""".encode("utf-8")

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    if self.path.startswith("/csp"):
                        # Strict CSP disabling unsafe-eval (matches talent.baidu.com)
                        self.send_header("Content-Security-Policy", "script-src 'self' 'unsafe-inline'")
                        body = csp_html
                    elif self.path.startswith("/modal"):
                        body = modal_html
                    else:
                        body = antd_html
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        class _ThreadedSrv(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        with browser_fixture.suite_browser.page() as cdp_port, tempfile.TemporaryDirectory(prefix="wgui-v263-e2e-") as tmp:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s1:
                s1.bind(("127.0.0.1", 0))
                http_port = int(s1.getsockname()[1])

            srv = _ThreadedSrv(("127.0.0.1", http_port), _H)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()

            bg_source = (PLUGIN_ROOT / "extensions" / "browser-bridge" / "background.js").read_text(encoding="utf-8")
            page_set_date_src = self._extract_js_function(bg_source, "async function pageSetDate(")
            page_click_text_src = self._extract_js_function(bg_source, "function pageClickText(")
            resume_pdf = Path(tmp) / "resume.pdf"
            resume_pdf.write_bytes(b"%PDF-1.4\n%test\n")
            url_antd = f"http://127.0.0.1:{http_port}/antd"
            url_modal = f"http://127.0.0.1:{http_port}/modal"
            url_csp = f"http://127.0.0.1:{http_port}/csp"
            try:
                deadline = time.monotonic() + 12.0
                tab_id = None
                while time.monotonic() < deadline:
                    d = cdp_bridge.discover(port=cdp_port, timeout=0.5)
                    if d.get("ok") and d.get("tabs"):
                        nav0 = cdp_bridge.navigate(url_antd, port=cdp_port, wait_until="load", timeout_ms=8000)
                        if nav0.get("ok"):
                            tab_id = nav0["tab_id"]
                            break
                    time.sleep(0.2)
                self.assertIsNotNone(tab_id, "Headless Chrome did not become ready")

                # === P0.1: Controlled readonly rollback MUST return ok=False, set_date=False, error='value_unchanged' & clean popup ===
                r_fail = mcp_server.gui_browser_cdp(
                    action="set_date", port=cdp_port, tab_id=tab_id, selector="#stubbornDate", text="2027-06-30"
                )
                self.assertFalse(r_fail["ok"], r_fail)
                self.assertIs(r_fail.get("set_date"), False, r_fail)
                self.assertEqual(r_fail.get("error"), "value_unchanged", r_fail)
                self.assertEqual(r_fail.get("expected"), "2027-06-30", r_fail)
                self.assertEqual(r_fail.get("value_after"), "2029-04-01", r_fail)
                lingering = mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression="Boolean(document.getElementById('stubbornPopup'))",
                    await_promise=False,
                )
                self.assertFalse(lingering["value"], "Stubborn calendar popup must be closed after failure!")

                # === P0.2: AntD v3 DatePicker (initial 2029-04-30 -> 2027-06-30, verifies header check & React fallback) ===
                r_date = mcp_server.gui_browser_cdp(
                    action="set_date", port=cdp_port, tab_id=tab_id, selector="#antdDate", text="2027-06-30"
                )
                self.assertTrue(r_date["ok"], r_date)
                self.assertTrue(r_date.get("set_date"), r_date)
                self.assertEqual(r_date.get("value_after"), "2027-06-30", r_date)
                self.assertFalse(
                    mcp_server.gui_browser_cdp(
                        action="eval_js", port=cdp_port, tab_id=tab_id, expression="Boolean(document.getElementById('antdDatePopup'))", await_promise=False
                    )["value"]
                )

                # === P0.2b: Same-value fast path (2027-06-30 -> 2027-06-30) must NOT open/leak any calendar popup ===
                r_same = mcp_server.gui_browser_cdp(
                    action="set_date", port=cdp_port, tab_id=tab_id, selector="#antdDate", text="2027-06-30"
                )
                self.assertTrue(r_same["ok"], r_same)
                self.assertEqual(r_same.get("method"), "already_matched", r_same)
                self.assertEqual(r_same.get("value_after"), "2027-06-30", r_same)
                self.assertFalse(
                    mcp_server.gui_browser_cdp(
                        action="eval_js", port=cdp_port, tab_id=tab_id, expression="Boolean(document.getElementById('antdDatePopup'))", await_promise=False
                    )["value"]
                )

                # === P0.3: AntD v3 MonthPicker under simulated background tab (document.hidden === true + slide-up-enter opacity:0 + rc-trigger mousedown leave) ===
                mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression="Object.defineProperty(document, 'hidden', { configurable: true, get: () => true }); true",
                    await_promise=False,
                )
                for target_ym in ("2019-09", "2027-06", "2023-06", "2026-11"):
                    r_mon = mcp_server.gui_browser_cdp(
                        action="set_date", port=cdp_port, tab_id=tab_id, selector="#antdMonth", text=target_ym
                    )
                    self.assertTrue(r_mon["ok"], f"MonthPicker failed for {target_ym}: {r_mon}")
                    self.assertEqual(r_mon.get("method"), "antd_v3_month_picker", r_mon)
                    self.assertTrue(r_mon.get("tab_hidden"), r_mon)
                    self.assertEqual(r_mon.get("value_after"), target_ym, r_mon)
                    self.assertFalse(
                        mcp_server.gui_browser_cdp(
                            action="eval_js", port=cdp_port, tab_id=tab_id, expression="Boolean(document.getElementById('antdMonthPopup'))", await_promise=False
                        )["value"],
                        f"MonthPicker popup leaked after setting {target_ym} in background tab!",
                    )
                mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression="Object.defineProperty(document, 'hidden', { configurable: true, get: () => false }); true",
                    await_promise=False,
                )

                # === P0.4: AntD v3 RangePicker with async right-panel re-render ===
                r_rng = mcp_server.gui_browser_cdp(
                    action="set_date", port=cdp_port, tab_id=tab_id, selector="#antdRangeWrap", text="2025-09-05 ~ 2026-06-20"
                )
                self.assertTrue(r_rng["ok"], r_rng)
                self.assertEqual(r_rng.get("values_after"), ["2025-09-05", "2026-06-20"], r_rng)
                self.assertFalse(
                    mcp_server.gui_browser_cdp(
                        action="eval_js", port=cdp_port, tab_id=tab_id, expression="Boolean(document.getElementById('antdRangePopup'))", await_promise=False
                    )["value"]
                )
                # Pre-existing stale container was left completely untouched
                self.assertTrue(
                    mcp_server.gui_browser_cdp(
                        action="eval_js", port=cdp_port, tab_id=tab_id, expression="Boolean(document.getElementById('staleCal'))", await_promise=False
                    )["value"]
                )

                # === P0.5: Direct parity check of background.js pageSetDate in live Chromium ===
                ext_sd = mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression=f"""(async () => {{
                        {page_set_date_src}
                        const rFail = await pageSetDate('#stubbornDate', '', ['2027-06-30'], 0, true);
                        const rDate = await pageSetDate('#antdDate', '', ['2028-03-15'], 0, true);
                        const rMonth = await pageSetDate('#antdMonth', '', ['2023-06'], 0, true);
                        const rRange = await pageSetDate('#antdRangeWrap', '', ['2025-10-01', '2026-03-10'], 0, true);
                        const openPopups = ['stubbornPopup','antdDatePopup','antdMonthPopup','antdRangePopup'].filter(id => Boolean(document.getElementById(id)));
                        return {{ rFail, rDate, rMonth, rRange, openPopups }};
                    }})()""",
                    await_promise=True,
                    timeout_ms=15000,
                )
                self.assertTrue(ext_sd["ok"], ext_sd)
                ev = ext_sd["value"]
                self.assertFalse(ev["rFail"]["ok"])
                self.assertEqual(ev["rFail"]["error"], "value_unchanged")
                self.assertTrue(ev["rDate"]["ok"])
                self.assertEqual(ev["rDate"]["value_after"], "2028-03-15")
                self.assertTrue(ev["rMonth"]["ok"])
                self.assertEqual(ev["rMonth"]["value_after"], "2023-06")
                self.assertTrue(ev["rRange"]["ok"])
                self.assertEqual(ev["rRange"]["values_after"], ["2025-10-01", "2026-03-10"])
                self.assertEqual(ev["openPopups"], [])

                # === P2: Multi-layer modal click_text (hidden underlay login modals + stacked visible z-index modals) ===
                nav_m = mcp_server.gui_browser_cdp(action="navigate", port=cdp_port, tab_id=tab_id, url=url_modal, wait_until="load")
                self.assertTrue(nav_m["ok"], nav_m)

                # Scenario A: 3 hidden login modals (opacity:0/pointer-events:none, aria-hidden, display:none) + top visible resume modal + bg button
                ck_a = mcp_server.gui_browser_cdp(action="click_text", port=cdp_port, tab_id=tab_id, text="确定", exact=True)
                self.assertTrue(ck_a["ok"], ck_a)
                self.assertTrue(ck_a.get("scoped_to_top_modal"), ck_a)
                self.assertEqual(ck_a.get("matched_count"), 1, ck_a)
                self.assertEqual(ck_a.get("total_visible_matches"), 2, ck_a)  # bgBtn + resumeOk (all 3 hidden modals excluded!)
                clicked_a = mcp_server.gui_browser_cdp(
                    action="eval_js", port=cdp_port, tab_id=tab_id, expression="window.__clicked.slice()", await_promise=False
                )["value"]
                self.assertEqual(clicked_a, ["resume_top"], f"Must click ONLY top visible modal! got {clicked_a}")

                # Scenario B: Enable lower visible modal (placed LATER in DOM, lower z-index=1000 vs resumeModal z-index=2000)
                mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression="window.__clicked = []; document.getElementById('lowerVisibleModal').style.display = 'flex'; true",
                    await_promise=False,
                )
                ck_b = mcp_server.gui_browser_cdp(action="click_text", port=cdp_port, tab_id=tab_id, text="确定", exact=True)
                self.assertTrue(ck_b["ok"], ck_b)
                self.assertTrue(ck_b.get("scoped_to_top_modal"), ck_b)
                self.assertEqual(ck_b.get("matched_count"), 1, ck_b)
                self.assertEqual(ck_b.get("total_visible_matches"), 3, ck_b)
                clicked_b = mcp_server.gui_browser_cdp(
                    action="eval_js", port=cdp_port, tab_id=tab_id, expression="window.__clicked.slice()", await_promise=False
                )["value"]
                self.assertEqual(clicked_b, ["resume_top"], f"Higher z-index modal must beat later DOM lower modal! got {clicked_b}")

                # Direct parity check of background.js pageClickText in live Chromium
                ext_ck = mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression=f"""(() => {{
                        window.__clicked = [];
                        {page_click_text_src}
                        const res = pageClickText('确定', true, 0, '', true);
                        return {{ res, clicked: window.__clicked.slice() }};
                    }})()""",
                    await_promise=False,
                )
                self.assertTrue(ext_ck["ok"], ext_ck)
                self.assertTrue(ext_ck["value"]["res"]["ok"], ext_ck["value"])
                self.assertTrue(ext_ck["value"]["res"].get("scoped_to_top_modal"))
                self.assertEqual(ext_ck["value"]["res"].get("matched_count"), 1)
                self.assertEqual(ext_ck["value"]["res"].get("total_visible_matches"), 3)
                self.assertEqual(ext_ck["value"]["clicked"], ["resume_top"])

                # === P1 + Non-regression: Strict CSP page (no unsafe-eval) ===
                nav_c = mcp_server.gui_browser_cdp(action="navigate", port=cdp_port, tab_id=tab_id, url=url_csp, wait_until="load")
                self.assertTrue(nav_c["ok"], nav_c)
                # Confirm page's own MAIN-world script was blocked from unsafe-eval, while CDP Runtime.evaluate bypasses CSP!
                csp_blocked_check = mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression="({ pageBlocked: window.__pageEvalCheck, cdpEvalOk: new Function('return 42')() })",
                    await_promise=False,
                )
                self.assertTrue(csp_blocked_check["ok"], csp_blocked_check)
                self.assertIn("Content Security Policy", csp_blocked_check["value"]["pageBlocked"])
                self.assertEqual(csp_blocked_check["value"]["cdpEvalOk"], 42)

                # Existing CSP-safe actions (get_text, snapshot_form, fill, set_files) remain 100% stable
                gt_c = mcp_server.gui_browser_cdp(action="get_text", port=cdp_port, tab_id=tab_id)
                self.assertTrue(gt_c["ok"] and "百度校招职位列表" in gt_c["text"], gt_c)
                sf_c = mcp_server.gui_browser_cdp(action="snapshot_form", port=cdp_port, tab_id=tab_id)
                self.assertTrue(sf_c["ok"] and sf_c["field_count"] >= 2, sf_c)
                fl_c = mcp_server.gui_browser_cdp(action="fill", port=cdp_port, tab_id=tab_id, selector="#kw", text="大模型算法")
                self.assertTrue(fl_c["ok"] and fl_c["value_after"] == "大模型算法", fl_c)
                up_c = mcp_server.gui_browser_cdp(action="set_files", port=cdp_port, tab_id=tab_id, selector="#resumeFile", file_paths=[str(resume_pdf)])
                self.assertTrue(up_c["ok"] and up_c["file_count"] == 1, up_c)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_v263_background_cdp_zero_lease_and_zero_mutating_count_non_regression(self):
        """Verify background gui.cdp (set_date, click_text, eval_js, snapshot_form, get_text) keeps mutating_count == 0 and never acquires Desktop Lease."""
        from unittest import mock

        gui_overlay.resume(force=True)
        browser_ext_bridge.handle_poll(
            client_info={"browser": "Chrome", "extension_version": "2.6.3", "tabs": [{"id": "88", "title": "网易校招", "url": "https://campus.163.com/app/personal/resume"}]},
            wait_ms=0,
        )

        def fake_ext(action, params=None, **kw):
            if action == "set_date":
                return {"ok": True, "bridge": "extension", "extension_connected": True, "set_date": True, "value_after": "2027-06-30"}
            if action == "click_text":
                return {"ok": True, "bridge": "extension", "extension_connected": True, "clicked": True, "scoped_to_top_modal": True, "matched_count": 1}
            if action == "eval_js":
                return {"ok": True, "bridge": "extension", "extension_connected": True, "method": "debugger_runtime_evaluate_csp_fallback", "value": 123}
            return {"ok": True, "bridge": "extension", "extension_connected": True, "text": "ok", "fields": []}

        with mock.patch.object(browser_ext_bridge, "call", side_effect=fake_ext), \
            mock.patch.object(gui_overlay._MANAGER, "_acquire_lease_locked", side_effect=AssertionError("Background gui.cdp must NEVER acquire Desktop Lease")):
            r = json.loads(
                mcp_server.gui_script(
                    session_id="sess-v263-bg",
                    task="网易简历后台填写",
                    code="""
a = gui.cdp('get_text', tab_id='88')
b = gui.cdp('snapshot_form', tab_id='88')
c = gui.cdp('set_date', tab_id='88', selector='#d', text='2027-06-30')
d = gui.cdp('click_text', tab_id='88', text='确定', exact=True)
e = gui.cdp('eval_js', tab_id='88', expression='123')
return {'a': a['ok'], 'b': b['ok'], 'c': c['value_after'], 'd': d['scoped_to_top_modal'], 'e': e['method']}
""",
                )[0].text
            )
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["mutating_count"], 0, r)
            self.assertEqual(r["result"], {"a": True, "b": True, "c": "2027-06-30", "d": True, "e": "debugger_runtime_evaluate_csp_fallback"})
            self.assertTrue(gui_overlay.status()["lease"]["available"])


# ---------------------------------------------------------------------------
# Group 18: v2.6.4 Unified TabDebuggerManager & Occluded-Tab Background Wake
# ---------------------------------------------------------------------------
class TestGroup18V264WakeTabDebuggerManager(unittest.TestCase):
    def setUp(self):
        browser_ext_bridge.reset()
        cdp_bridge.release_wake_all_silent()

    def tearDown(self):
        browser_ext_bridge.reset()
        cdp_bridge.release_wake_all_silent()
        gui_script.clear_all_sessions()
        _reset_gui_overlay_defaults()

    def test_extension_tab_debugger_manager_wake_reuse_ack_ttl_and_detach_unit(self):
        """Run real background.js in Node.js verifying TabDebuggerManager session reuse across all 5 debugger ops, Page.screencastFrameAck, restricted URL guard, onDetach/onRemoved cleanup, release_wake, alarm sweep, and navigate(wake=True)."""
        ext_dir = PLUGIN_ROOT / "extensions" / "browser-bridge"
        manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("version"), "2.6.4")

        bg_path = ext_dir / "background.js"
        harness_js = r"""
const fs = require('fs');
const vm = require('vm');
const bgSrc = fs.readFileSync(process.argv[1], 'utf8');

const onDetachListeners = new Set();
const onEventListeners = new Set();
const onRemovedListeners = new Set();
const onUpdatedListeners = new Set();
const attachedTabs = new Set();
const calls = { attach: [], detach: [], send: [] };
let probeHiddenMode = 'woken';
let navProbeCount = 0;

const tabsMap = new Map([
  [55, { id: 55, url: 'https://demo.jobs.feishu.cn/demo/position/123/detail', title: '飞书招聘', discarded: false, status: 'complete', active: true, windowId: 1 }],
  [99, { id: 99, url: 'chrome://extensions/', title: 'Extensions', discarded: false, status: 'complete', active: false, windowId: 1 }],
]);

const chromeMock = {
  runtime: { onInstalled: { addListener() {} }, onStartup: { addListener() {} }, onMessage: { addListener() {} } },
  alarms: { create() {}, onAlarm: { addListener() {} } },
  action: { setBadgeText() {}, setBadgeBackgroundColor() {} },
  storage: { local: { get: async () => ({ enabled: false, baseUrl: 'http://127.0.0.1:18765', token: '' }), set: async () => {} } },
  tabs: {
    onUpdated: { addListener: (fn) => onUpdatedListeners.add(fn), removeListener: (fn) => onUpdatedListeners.delete(fn) },
    onRemoved: { addListener: (fn) => onRemovedListeners.add(fn), removeListener: (fn) => onRemovedListeners.delete(fn) },
    get: async (tid) => {
      const t = tabsMap.get(Number(tid));
      if (!t) throw new Error('No tab with id ' + tid);
      return { ...t };
    },
    query: async () => Array.from(tabsMap.values()),
    update: async (tid, upd) => {
      const t = tabsMap.get(Number(tid));
      if (t && upd && upd.url) t.url = upd.url;
      return { ...t };
    },
  },
  scripting: {
    executeScript: async (opts) => {
      if (opts.func && opts.func.name === 'pageEvalJs') {
        return [{ result: { ok: false, error: "violates Content Security Policy 'unsafe-eval'", tab_hidden: false } }];
      }
      if (probeHiddenMode === 'nav_auto_wake') {
        navProbeCount += 1;
        if (navProbeCount === 1) {
          return [{ result: { hidden: true, visibility_state: 'hidden', text_len: 18 } }];
        }
        return [{ result: { hidden: false, visibility_state: 'visible', text_len: 520 } }];
      }
      const hidden = !attachedTabs.has(Number(opts.target.tabId));
      return [{ result: { hidden, visibility_state: hidden ? 'hidden' : 'visible', text_len: hidden ? 20 : 400 } }];
    },
  },
  debugger: {
    onDetach: { addListener: (fn) => onDetachListeners.add(fn) },
    onEvent: { addListener: (fn) => onEventListeners.add(fn) },
    attach: async (target, ver) => {
      const tid = Number(target.tabId);
      if (attachedTabs.has(tid)) {
        throw new Error(`Another debugger is already attached to the tab with id: ${tid}.`);
      }
      attachedTabs.add(tid);
      calls.attach.push({ tabId: tid, ver });
    },
    detach: async (target) => {
      const tid = Number(target.tabId);
      attachedTabs.delete(tid);
      calls.detach.push({ tabId: tid });
    },
    sendCommand: async (target, method, params) => {
      const tid = Number(target.tabId);
      calls.send.push({ tabId: tid, method, params });
      if (method === 'Runtime.evaluate') {
        if (params && params.returnByValue === false) {
          return { result: { objectId: 'obj-file-1' } };
        }
        return { result: { type: 'number', value: 777 } };
      }
      if (method === 'DOM.describeNode') {
        return { node: { backendNodeId: 42 } };
      }
      if (method === 'Runtime.callFunctionOn') {
        return { result: { value: [{ name: 'resume.pdf', size: 1024, type: 'application/pdf' }] } };
      }
      return {};
    },
  },
};

const ctx = vm.createContext({
  chrome: chromeMock,
  navigator: { userAgent: 'Chrome/130' },
  fetch: async () => { throw new Error('no fetch'); },
  URL, console, setTimeout, clearTimeout, Promise, Date, Math, Number, String, Boolean, Array, Object, Set, Map, Symbol, RegExp, Error, JSON,
});
vm.runInContext(bgSrc, ctx);

(async () => {
  const mgr = vm.runInContext('TabDebuggerManager', ctx);

  // 1. Restricted chrome:// page rejected with zero attach
  const rRestricted = await ctx.executeCommand({ action: 'wake_tab', params: { tab_id: '99', timeout_ms: 5000 } });

  // 2. wake_tab attaches once, enables Page + FocusEmulation + StartScreencast (32x32, everyNthFrame: 60)
  const rWake = await ctx.executeCommand({ action: 'wake_tab', params: { tab_id: '55', timeout_ms: 5000 } });

  // 3. Page.screencastFrame triggers immediate Page.screencastFrameAck
  for (const fn of onEventListeners) fn({ tabId: 55 }, 'Page.screencastFrame', { sessionId: 321, data: 'AA==' });
  await new Promise((r) => setTimeout(r, 15));
  const ackSent = calls.send.some((c) => c.method === 'Page.screencastFrameAck' && c.params && c.params.sessionId === 321);

  // 4. Reuse active wake_tab debugger session across ALL 5 operations without re-attach or premature detach!
  const attachBeforeReuse = calls.attach.length;
  const detachBeforeReuse = calls.detach.length;
  const rFiles = await ctx.executeCommand({ action: 'set_files', params: { tab_id: '55', file_paths: ['C:\\resume.pdf'], selector: 'input[type="file"]' } });
  const rClick = await ctx.dispatchTrustedMouseClickViaDebugger(55, 100, 120, 1000);
  const rEsc = await ctx.dispatchTrustedEscapeViaDebugger(55, 1000);
  const rEval = await ctx.executeCommand({ action: 'eval_js', params: { tab_id: '55', expression: '777', timeout_ms: 4000 } });
  const rDismiss = await ctx.executeCommand({ action: 'dismiss_dialog', params: { tab_id: '55', accept: true } });
  const attachAfterReuse = calls.attach.length;
  const detachAfterReuse = calls.detach.length;
  const stillWakeAfterReuse = mgr.isWakeActive(55);

  // 5. External Cancel banner (onDetach) cleanly resets state -> re-wake succeeds cleanly
  attachedTabs.delete(55);
  for (const fn of onDetachListeners) fn({ tabId: 55 }, 'canceled_by_user');
  const wakeAfterCancel = mgr.isWakeActive(55);
  const rReWake = await ctx.executeCommand({ action: 'wake_tab', params: { tab_id: '55', timeout_ms: 5000 } });

  // 6. Explicit release_wake(tab_id=None) sends stopScreencast + focusEmulation(false) + detach
  const rRelease = await ctx.executeCommand({ action: 'release_wake', params: {} });
  const wakeAfterRelease = mgr.isWakeActive(55);

  // 7. Alarm TTL sweep releases expired wake session automatically
  await ctx.executeCommand({ action: 'wake_tab', params: { tab_id: '55', timeout_ms: 5000 } });
  const sess = mgr.getSession(55);
  sess.wakeExpiresAt = Date.now() - 10;
  const swept = await mgr.sweepExpiredWakeSessions();
  const wakeAfterSweep = mgr.isWakeActive(55);

  // 8. Tab removal cleans up session
  await ctx.executeCommand({ action: 'wake_tab', params: { tab_id: '55', timeout_ms: 5000 } });
  for (const fn of onRemovedListeners) fn(55);
  const sessionAfterRemoved = mgr.getSession(55);
  attachedTabs.delete(55);

  // 9. navigate with wake=True auto-wakes blank hidden tab
  probeHiddenMode = 'nav_auto_wake';
  navProbeCount = 0;
  const rNavAuto = await ctx.executeCommand({
    action: 'navigate',
    params: { tab_id: '55', url: 'https://demo.jobs.feishu.cn/demo/position/999/detail', wait_until: 'none', wake: true },
  });
  await ctx.executeCommand({ action: 'release_wake', params: {} });

  console.log(JSON.stringify({
    extVersion: vm.runInContext('EXT_VERSION', ctx),
    rRestricted, rWake, ackSent,
    rFiles, rClick, rEsc, rEval, rDismiss,
    attachDeltaReuse: attachAfterReuse - attachBeforeReuse,
    detachDeltaReuse: detachAfterReuse - detachBeforeReuse,
    stillWakeAfterReuse,
    wakeAfterCancel, rReWake,
    rRelease, wakeAfterRelease,
    swept, wakeAfterSweep,
    sessionAfterRemoved,
    rNavAuto,
    stopScreencastCount: calls.send.filter((c) => c.method === 'Page.stopScreencast').length,
    focusDisableCount: calls.send.filter((c) => c.method === 'Emulation.setFocusEmulationEnabled' && c.params && c.params.enabled === false).length,
    startScreencastParams: (calls.send.find((c) => c.method === 'Page.startScreencast') || {}).params,
  }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", harness_js, str(bg_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"Node harness failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        out = json.loads(proc.stdout.strip())

        self.assertEqual(out["extVersion"], "2.6.4")
        # 1. Restricted internal page rejected cleanly
        self.assertFalse(out["rRestricted"]["ok"])
        self.assertEqual(out["rRestricted"]["error_code"], "RESTRICTED_INTERNAL_PAGE")

        # 2. wake_tab succeeded with exact minimal screencast params
        self.assertTrue(out["rWake"]["ok"], out["rWake"])
        self.assertTrue(out["rWake"]["woken"])
        self.assertFalse(out["rWake"]["tab_hidden"])
        self.assertEqual(out["rWake"]["ttl_ms"], 5000)
        self.assertEqual(
            out["startScreencastParams"],
            {"format": "jpeg", "quality": 10, "maxWidth": 32, "maxHeight": 32, "everyNthFrame": 60},
        )
        # 3. Screencast frame acknowledged immediately
        self.assertTrue(out["ackSent"])

        # 4. Zero attach/detach conflict across all 5 debugger operations
        self.assertTrue(out["rFiles"]["ok"], out["rFiles"])
        self.assertTrue(out["rClick"]["ok"], out["rClick"])
        self.assertTrue(out["rEsc"]["ok"], out["rEsc"])
        self.assertTrue(out["rEval"]["ok"] and out["rEval"]["value"] == 777, out["rEval"])
        self.assertTrue(out["rDismiss"]["ok"] and out["rDismiss"]["method"] == "debugger_active_session", out["rDismiss"])
        self.assertEqual(out["attachDeltaReuse"], 0)
        self.assertEqual(out["detachDeltaReuse"], 0)
        self.assertTrue(out["stillWakeAfterReuse"])

        # 5. External Cancel + re-wake
        self.assertFalse(out["wakeAfterCancel"])
        self.assertTrue(out["rReWake"]["ok"])

        # 6. Explicit release_wake
        self.assertTrue(out["rRelease"]["ok"])
        self.assertEqual(out["rRelease"]["released_count"], 1)
        self.assertFalse(out["wakeAfterRelease"])
        self.assertGreaterEqual(out["stopScreencastCount"], 2)
        self.assertGreaterEqual(out["focusDisableCount"], 2)

        # 7. Alarm sweep & onRemoved cleanup
        self.assertEqual(out["swept"], 1)
        self.assertFalse(out["wakeAfterSweep"])
        self.assertIsNone(out["sessionAfterRemoved"])

        # 8. navigate(wake=True) auto-woke occluded blank tab
        self.assertTrue(out["rNavAuto"]["ok"], out["rNavAuto"])
        self.assertTrue(out["rNavAuto"].get("auto_woken"), out["rNavAuto"])
        self.assertFalse(out["rNavAuto"].get("tab_hidden"), out["rNavAuto"])
        self.assertNotIn("hint", out["rNavAuto"])

    def test_mcp_wake_tab_zero_lease_end_task_cleanup_and_launch_no_occlusion(self):
        """Verify MCP wake_tab/release_wake keep zero top-level param bloat, mutating_count == 0, zero Desktop Lease, immediate release_wake on end_task (even for pure-bg gui_script!), and --no-occlusion Chromium launch expansion."""
        from unittest import mock

        gui_overlay.resume(force=True)
        browser_ext_bridge.handle_poll(
            client_info={"browser": "Chrome", "extension_version": "2.6.4", "tabs": [{"id": "55", "title": "飞书招聘", "url": "https://demo.jobs.feishu.cn/detail"}]},
            wait_ms=0,
        )

        ext_calls: list[tuple[str, dict[str, Any], float]] = []

        def fake_ext(action, params=None, **kw):
            ext_calls.append((action, dict(params or {}), float(kw.get("timeout_s", 0.0))))
            if action == "wake_tab":
                return {"ok": True, "bridge": "extension", "extension_connected": True, "tab_id": "55", "woken": True, "tab_hidden": False, "ttl_ms": int((params or {}).get("timeout_ms", 15000))}
            if action == "release_wake":
                return {"ok": True, "bridge": "extension", "extension_connected": True, "released": True, "released_count": 1, "released_tabs": ["55"]}
            return {"ok": True, "bridge": "extension", "extension_connected": True}

        with mock.patch.object(browser_ext_bridge, "call", side_effect=fake_ext):
            with mock.patch.object(gui_overlay._MANAGER, "_acquire_lease_locked", side_effect=AssertionError("wake_tab/release_wake must NEVER acquire Desktop Lease")):
                # 1. Pure-background gui_script with wake_tab(ttl_ms=10000) + end_task=True keeps mutating_count==0 and auto-releases wake!
                r = json.loads(
                    mcp_server.gui_script(
                        session_id="sess-wake-bg",
                        task="飞书招聘后台唤醒",
                        end_task=True,
                        code="""
w = gui.cdp('wake_tab', tab_id='55', ttl_ms=10000)
return w
""",
                    )[0].text
                )
                self.assertTrue(r["ok"], r)
                self.assertEqual(r["mutating_count"], 0, r)
                self.assertTrue(r["result"]["woken"])
                self.assertEqual(r["result"]["ttl_ms"], 10000)
                self.assertTrue(gui_overlay.status()["lease"]["available"])
                # First call was wake_tab, second call was automatic end_task release_wake (timeout_s=0.4)!
                self.assertEqual([c[0] for c in ext_calls], ["wake_tab", "release_wake"])
                self.assertEqual(ext_calls[0][2], 6.0)
                self.assertLessEqual(ext_calls[1][2], 0.5)

                # 2. gui_control(action="end_task") also triggers best-effort release_wake
                ext_calls.clear()
                mcp_server.gui_control(action="end_task", session_id="sess-wake-bg")
                self.assertEqual([c[0] for c in ext_calls], ["release_wake"])

            # 3. gui_batch(..., end_task=True) also triggers best-effort release_wake
            ext_calls.clear()
            with mock.patch.object(mcp_server, "_require_desktop", return_value=None):
                mcp_server.gui_batch(
                    steps=[{"action": "wait", "ms": 1}],
                    task="批处理结束释放",
                    end_task=True,
                    restore_focus=False,
                    session_id="sess-wake-bg",
                )
            self.assertIn("release_wake", [c[0] for c in ext_calls])

        # 4. P2: gui_window_action(action="launch", app="chrome", args=["--no-occlusion"]) expands to 4 official Chromium flags
        captured_launch: dict[str, Any] = {}

        def fake_launch(app, args=None, as_admin=False):
            captured_launch["app"] = app
            captured_launch["args"] = list(args or [])
            return 12345, r"C:\Program Files\Google\Chrome\Application\chrome.exe", "shell_medium"

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_launch_app_process", side_effect=fake_launch), \
            mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, [{"id": "w-9", "pid": 12345, "app": "chrome", "title": "Chrome", "is_focused": True}], None)):
            mcp_server.gui_window_action(action="launch", app="chrome", args=["--no-occlusion", "--new-window"], wait_ms=500)
        for flag in (
            "--disable-features=CalculateNativeWinOcclusion",
            "--disable-backgrounding-occluded-windows",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--new-window",
        ):
            self.assertIn(flag, captured_launch.get("args", []), captured_launch)

    def test_live_headless_chrome_direct_cdp_wake_tab_and_beforeunload_e2e(self):
        """Real headless Chromium E2E verifying Direct CDP wake_tab (Page.startScreencast + Emulation.setFocusEmulationEnabled), trusted click (isTrusted===true), unthrottled timers, and release_wake cleanup."""
        import http.server
        import socketserver

        page_html = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Direct CDP Wake E2E</title></head>
<body>
  <h1>飞书职位详情</h1>
  <button id="applyBtn" type="button">确认提交</button>
  <script>
    window.__clicks = [];
    document.getElementById('applyBtn').addEventListener('click', (e) => {
      window.__clicks.push({ trusted: Boolean(e.isTrusted), ts: Date.now() });
    });
  </script>
</body></html>""".encode("utf-8")

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(page_html)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        class _ThreadedSrv(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        with browser_fixture.suite_browser.page() as cdp_port:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s1:
                s1.bind(("127.0.0.1", 0))
                http_port = int(s1.getsockname()[1])

            srv = _ThreadedSrv(("127.0.0.1", http_port), _H)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            url_page = f"http://127.0.0.1:{http_port}/detail"
            try:
                deadline = time.monotonic() + 12.0
                tab_id = None
                while time.monotonic() < deadline:
                    d = cdp_bridge.discover(port=cdp_port, timeout=0.5)
                    if d.get("ok") and d.get("tabs"):
                        nav0 = cdp_bridge.navigate(url_page, port=cdp_port, wait_until="load", timeout_ms=8000)
                        if nav0.get("ok"):
                            tab_id = nav0["tab_id"]
                            break
                    time.sleep(0.2)
                self.assertIsNotNone(tab_id, "Headless Chrome did not become ready")

                # 1. wake_tab via Direct CDP succeeds and enables screencast + focus emulation + Page.enable
                wk = mcp_server.gui_browser_cdp(action="wake_tab", port=cdp_port, tab_id=tab_id, timeout_ms=6000)
                self.assertTrue(wk["ok"], wk)
                self.assertTrue(wk.get("woken"), wk)
                self.assertFalse(wk.get("tab_hidden"), wk)
                self.assertEqual(wk.get("visibility_state"), "visible")
                self.assertTrue(wk.get("screencast_active"))
                self.assertTrue(wk.get("focus_emulated"))
                self.assertTrue(wk.get("page_enabled"))

                # 2. Trusted click delivers isTrusted === true via cdp_input_mouse
                ck = mcp_server.gui_browser_cdp(action="click_text", port=cdp_port, tab_id=tab_id, text="确认提交", exact=True)
                self.assertTrue(ck["ok"], ck)
                self.assertEqual(ck.get("method"), "cdp_input_mouse", ck)
                clicks = mcp_server.gui_browser_cdp(action="eval_js", port=cdp_port, tab_id=tab_id, expression="window.__clicks", await_promise=False)["value"]
                self.assertEqual(len(clicks), 1, clicks)
                self.assertTrue(clicks[0]["trusted"], clicks)

                # 3. Unthrottled timers: 5 x setTimeout(50) finishes well under 600ms
                tm = mcp_server.gui_browser_cdp(
                    action="eval_js",
                    port=cdp_port,
                    tab_id=tab_id,
                    expression="(async () => { const t0 = Date.now(); for (let i = 0; i < 5; i++) await new Promise(r => setTimeout(r, 50)); return Date.now() - t0; })()",
                    await_promise=True,
                )
                self.assertTrue(tm["ok"], tm)
                self.assertLess(tm["value"], 600, f"Timers appear throttled: {tm}")

                # 4. release_wake stops background daemon cleanly
                rel = mcp_server.gui_browser_cdp(action="release_wake", port=cdp_port, tab_id=tab_id)
                self.assertTrue(rel["ok"], rel)
                self.assertTrue(rel.get("released"), rel)
                self.assertIsNone(cdp_bridge._get_wake_session(cdp_port, tab_id))
            finally:
                cdp_bridge.release_wake_all_silent()
                srv.shutdown()
                srv.server_close()


# ---------------------------------------------------------------------------
# Group 19: v2.6.5-r1 Security Redaction, Concurrency Guards & Win32/UIA Base
# ---------------------------------------------------------------------------
class TestGroup19V265SecurityGuardsAndWin32Base(unittest.TestCase):
    def setUp(self):
        self._tmp_home = tempfile.TemporaryDirectory(prefix="wgui-g19-state-")
        self._orig_home = os.environ.get("AGENT_DESKTOP_HOME")
        os.environ["AGENT_DESKTOP_HOME"] = self._tmp_home.name
        gui_overlay.shutdown()
        gui_overlay.release_lease(force=True)
        gui_overlay.resume(force=True)
        gui_audit.clear()
        gui_overlay.configure(
            hud_enabled=False,
            border_enabled=False,
            click_ripple=False,
            smooth_cursor=False,
            cancel_mode="off",
            mouse_override=False,
            resume_cooldown_s=0.05,
            lease_wait_ms=120,
            persist=False,
        )

    def tearDown(self):
        try:
            win_system.shutdown_keep_awake(clear_state=True)
        except Exception:
            pass
        gui_script.clear_all_sessions()
        _reset_gui_overlay_defaults()
        if self._orig_home is None:
            os.environ.pop("AGENT_DESKTOP_HOME", None)
        else:
            os.environ["AGENT_DESKTOP_HOME"] = self._orig_home
        self._tmp_home.cleanup()

    def test_cdp_password_redaction_and_network_query_stripping(self):
        from unittest import mock

        # 1. query_selector masks password values (including whitespace-padded type) in JS and Python
        seen_exprs: list[str] = []

        def fake_eval_qs(expr, **_kwargs):
            seen_exprs.append(expr)
            return {
                "ok": True,
                "cdp_available": True,
                "port": 9222,
                "tab_id": "T1",
                "value": {
                    "total": 4,
                    "elements": [
                        {"index": 0, "tag": "input", "type": "password", "value": "SuperSecret123", "visible": True},
                        {"index": 1, "tag": "input", "type": " password ", "value": "TrimmedSecret", "visible": True},
                        {"index": 2, "tag": "input", "type": "password", "value": "", "visible": True},
                        {"index": 3, "tag": "input", "type": "text", "value": "alice", "visible": True},
                    ],
                },
            }

        with mock.patch.object(cdp_bridge, "eval_js", side_effect=fake_eval_qs):
            qs = cdp_bridge.query_selector("input", port=9222)
        self.assertTrue(qs["ok"])
        self.assertIn("isPassword", seen_exprs[0])
        self.assertIn("parseFloat(cs.opacity", seen_exprs[0])
        self.assertEqual(qs["elements"][0]["value"], "***")
        self.assertEqual(qs["elements"][1]["value"], "***")
        self.assertEqual(qs["elements"][2]["value"], "")
        self.assertEqual(qs["elements"][3]["value"], "alice")

        # 2. network_entries strips userinfo (user:pass@), ?query, and #hash secrets by default (include_query=True keeps query but still strips userinfo)
        def fake_eval_net(expr, **_kwargs):
            return {
                "ok": True,
                "cdp_available": True,
                "port": 9222,
                "tab_id": "T1",
                "value": {
                    "navigation": [
                        {"type": "navigation", "name": "https://alice:pw123@app.example.com/oauth?code=SECRET_CODE#access_token=xyz", "duration_ms": 10.0, "transfer_size": 100, "response_status": 200}
                    ],
                    "resources": [
                        {"type": "fetch", "name": "https://user:sec@api.example.com/v1/me?access_token=TOK999#frag", "duration_ms": 5.0, "transfer_size": 50, "response_status": 200}
                    ],
                },
            }

        with mock.patch.object(cdp_bridge, "eval_js", side_effect=fake_eval_net):
            net_clean = cdp_bridge.network_entries(port=9222)
            net_raw = cdp_bridge.network_entries(port=9222, include_query=True)
        self.assertTrue(net_clean["ok"])
        self.assertEqual(net_clean["navigation"][0]["name"], "https://app.example.com/oauth")
        self.assertEqual(net_clean["resources"][0]["name"], "https://api.example.com/v1/me")
        self.assertNotIn("alice:pw123", net_raw["navigation"][0]["name"])
        self.assertNotIn("user:sec", net_raw["resources"][0]["name"])
        self.assertIn("access_token=TOK999", net_raw["resources"][0]["name"])

        # 3. RFC 3986 authority boundary edge cases (?email=a@b, #sec@2, password with @) across CDP, compact_tab_url & background.js
        self.assertEqual(cdp_bridge._strip_url_query("https://example.com?email=alice@corp.com"), "https://example.com")
        self.assertEqual(cdp_bridge._strip_url_query("https://example.com#sec@2"), "https://example.com")
        self.assertEqual(cdp_bridge._strip_url_query("https://u:p@ss@host.com/path?k=1#f"), "https://host.com/path")

        net_exprs: list[str] = []

        def fake_eval_rfc(expr, **_kwargs):
            net_exprs.append(expr)
            return {
                "ok": True,
                "cdp_available": True,
                "port": 9222,
                "tab_id": "T1",
                "value": {
                    "navigation": [{"type": "navigation", "name": "https://example.com?email=alice@corp.com", "duration_ms": 1.0, "transfer_size": 0, "response_status": 200}],
                    "resources": [
                        {"type": "fetch", "name": "https://example.com#sec@2", "duration_ms": 1.0, "transfer_size": 0, "response_status": 200},
                        {"type": "fetch", "name": "https://u:p@ss@host.com/path?k=1", "duration_ms": 1.0, "transfer_size": 0, "response_status": 200},
                    ],
                },
            }

        with mock.patch.object(cdp_bridge, "eval_js", side_effect=fake_eval_rfc):
            rfc_clean = cdp_bridge.network_entries(port=9222, include_query=False)
            rfc_raw = cdp_bridge.network_entries(port=9222, include_query=True)
        self.assertIn("[^/?#]+@", net_exprs[0])
        self.assertEqual(rfc_clean["navigation"][0]["name"], "https://example.com")
        self.assertEqual(rfc_clean["resources"][0]["name"], "https://example.com")
        self.assertEqual(rfc_clean["resources"][1]["name"], "https://host.com/path")
        self.assertEqual(rfc_raw["navigation"][0]["name"], "https://example.com?email=alice@corp.com")
        self.assertEqual(rfc_raw["resources"][1]["name"], "https://host.com/path?k=1")

        bg_src = (PLUGIN_ROOT / "extensions" / "browser-bridge" / "background.js").read_text(encoding="utf-8")
        self.assertIn("split(/[?#]/)[0]", bg_src)
        self.assertIn("[^/?#]+@", bg_src)
        clean_tab_u, trunc_tab = browser_ext_bridge.compact_tab_url("https://bob:p@ss@app.example.com/#/login?token=abc")
        self.assertEqual(clean_tab_u, "https://app.example.com/#/login")
        self.assertTrue(trunc_tab)
        self.assertEqual(browser_ext_bridge.compact_tab_url("https://example.com?email=alice@corp.com")[0], "https://example.com")
        self.assertEqual(browser_ext_bridge.compact_tab_url("https://example.com#sec@2")[0], "https://example.com#sec@2")

    def test_safety_guards_inspect_point_headed_notifications_wait_lease_and_keep_awake_reload(self):
        import importlib
        from unittest import mock

        gui_overlay.configure(hud_enabled=False, cancel_mode="off", lease_wait_ms=120, resume_cooldown_s=0.05, persist=False)

        # Hold Desktop Lease in conv-a while testing concurrent conv-b calls
        lease_ready = threading.Event()
        release_lease = threading.Event()

        def hold_lease():
            with gui_overlay.operation(
                "持锁任务", mutating=True, show_hud=False, suppress_focus_restore=True, session_id="conv-a"
            ):
                lease_ready.set()
                release_lease.wait(timeout=5.0)

        holder = threading.Thread(target=hold_lease, daemon=True)
        holder.start()
        self.assertTrue(lease_ready.wait(timeout=2.0))
        try:
            with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
                mock.patch.object(vision_tools, "inspect_point", return_value={"ok": True, "hex": "#FFFFFF"}), \
                mock.patch.object(win32_input, "mouse_move") as m_move, \
                mock.patch.object(mcp_server, "_resolve_session_id", return_value="conv-b"):
                # 1a. Pure read gui_inspect_point(move_to=False) runs concurrently without lease collision
                ro_pt = mcp_server.gui_inspect_point(x=10, y=20, move_to=False)
                self.assertTrue(ro_pt["ok"], ro_pt)
                m_move.assert_not_called()

                # 1b. Mutating gui_inspect_point(move_to=True) respects Desktop Lease (returns DESKTOP_BUSY)
                mut_pt = mcp_server.gui_inspect_point(x=10, y=20, move_to=True)
                self.assertFalse(mut_pt["ok"])
                self.assertEqual(mut_pt.get("error_code"), "DESKTOP_BUSY")
                m_move.assert_not_called()

                # 2. Passive gui_wait runs concurrently without blocking behind conv-a's Desktop Lease
                w_res = mcp_server.gui_wait(ms=40)
                self.assertTrue(w_res["ok"], w_res)

                # 3. gui_system(list_notifications): headless succeeds concurrently; headed fallback acquires lease
                with mock.patch.object(win_system, "list_notifications_headless", return_value={"ok": True, "notifications": []}):
                    n_ok = mcp_server.gui_system(action="list_notifications")
                    self.assertTrue(n_ok["ok"], n_ok)

                with mock.patch.object(win_system, "list_notifications_headless", return_value={"ok": False, "error": "denied"}), \
                    mock.patch.object(mcp_server, "_driver") as m_drv:
                    n_busy = mcp_server.gui_system(action="list_notifications")
                    self.assertFalse(n_busy["ok"])
                    self.assertEqual(n_busy.get("error_code"), "DESKTOP_BUSY")
                    m_drv.assert_not_called()
        finally:
            release_lease.set()
            holder.join(timeout=2.0)
            gui_overlay.end_task(restore_focus=False, session_id="conv-a")

        # 4. Headed list_notifications records audit.jsonl on both success and Esc rejection; gui_wait aborts on Esc
        gui_audit.clear()
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(desktop_scope, "force_focus_window", return_value=True), \
            mock.patch.object(win_system, "list_notifications_headless", return_value={"ok": False, "error": "denied"}), \
            mock.patch.object(mcp_server, "_driver", return_value={"ok": True, "data": []}):
            n_headed_ok = mcp_server.gui_system(action="list_notifications")
            self.assertTrue(n_headed_ok["ok"], n_headed_ok)
        entries_ok = gui_audit.read_recent(limit=5).get("entries") or []
        self.assertTrue(any(e.get("tool") == "gui_system" and e.get("ok") is True and "headed_fallback" in str(e.get("summary")) for e in entries_ok), entries_ok)

        gui_overlay.trigger_cancel("esc", release_inputs=False)
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(win32_input, "mouse_move") as m_move2, \
            mock.patch.object(win_system, "list_notifications_headless", return_value={"ok": False, "error": "denied"}), \
            mock.patch.object(mcp_server, "_driver") as m_drv2:
            c_pt = mcp_server.gui_inspect_point(x=10, y=20, move_to=True)
            self.assertFalse(c_pt["ok"])
            self.assertEqual(c_pt.get("error_code"), "USER_CANCELLED_ESC")
            m_move2.assert_not_called()

            c_wait = mcp_server.gui_wait(ms=500)
            self.assertFalse(c_wait["ok"])
            self.assertEqual(c_wait.get("error_code"), "USER_CANCELLED_ESC")

            c_notif = mcp_server.gui_system(action="list_notifications")
            self.assertFalse(c_notif["ok"])
            self.assertEqual(c_notif.get("error_code"), "USER_CANCELLED_ESC")
            m_drv2.assert_not_called()
        entries_esc = gui_audit.read_recent(limit=10).get("entries") or []
        self.assertTrue(any(e.get("tool") == "gui_system" and e.get("ok") is False and e.get("error_code") == "USER_CANCELLED_ESC" for e in entries_esc), entries_esc)
        gui_overlay.resume(force=True)

        # 5. gui_script: inspect_point(move_to=True) & headed list_notifications escalate script lease properly
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(desktop_scope, "force_focus_window", return_value=True), \
            mock.patch.object(vision_tools, "inspect_point", return_value={"ok": True, "hex": "#112233"}), \
            mock.patch.object(win32_input, "mouse_move", return_value={"ok": True}) as m_mv_sc:
            sc_pt = json.loads(
                mcp_server.gui_script(
                    session_id="sess-g19-pt",
                    task="探针移动测试",
                    code="return gui.inspect_point(10, 20, move_to=True)",
                )[0].text
            )
            self.assertTrue(sc_pt["ok"], sc_pt)
            self.assertGreaterEqual(int(sc_pt.get("mutating_count") or 0), 1)
            m_mv_sc.assert_called_once()

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(desktop_scope, "force_focus_window", return_value=True), \
            mock.patch.object(win_system, "list_notifications_headless", return_value={"ok": False, "error": "denied"}), \
            mock.patch.object(mcp_server, "_driver", return_value={"ok": True, "data": []}):
            sc_n = json.loads(
                mcp_server.gui_script(
                    session_id="sess-g19-notif",
                    task="脚本通知降级",
                    keep_session=True,
                    code="return gui.system('list_notifications')",
                )[0].text
            )
            self.assertTrue(sc_n["ok"], sc_n)
            self.assertGreaterEqual(int(sc_n.get("mutating_count") or 0), 1)
            self.assertTrue(gui_overlay.is_session_active(session_id="sess-g19-notif"))
            gui_overlay.end_task(session_id="sess-g19-notif")

            # One-shot gui_script (keep_session=False, restore_focus=True) must NOT clobber suppress_restore=True
            sc_oneshot = json.loads(
                mcp_server.gui_script(
                    session_id="sess-g19-oneshot",
                    task="单轮通知降级",
                    keep_session=False,
                    options={"restore_focus": True},
                    code="return gui.system('list_notifications')",
                )[0].text
            )
            self.assertTrue(sc_oneshot["ok"], sc_oneshot)
            self.assertGreaterEqual(int(sc_oneshot.get("mutating_count") or 0), 1)
            st_oneshot = (gui_overlay.export_session_state().get("sessions") or {}).get("sess-g19-oneshot") or {}
            self.assertFalse(bool(st_oneshot.get("suppress_restore")), f"suppress_restore was clobbered: {st_oneshot}")

            # One-shot gui_batch (restore_focus=True) with headed list_notifications preserves suppress_restore=False
            b_oneshot = mcp_server.gui_batch(
                task="批量通知降级",
                session_id="sess-g19-batch",
                restore_focus=True,
                steps=[{"action": "list_notifications"}],
            )
            b_payload = json.loads(b_oneshot[0].text) if isinstance(b_oneshot, list) else b_oneshot
            self.assertTrue(b_payload["ok"], b_payload)
            st_batch = (gui_overlay.export_session_state().get("sessions") or {}).get("sess-g19-batch") or {}
            self.assertFalse(bool(st_batch.get("suppress_restore")), f"batch suppress_restore clobbered: {st_batch}")

            # gui_script headed list_notifications under Esc cancel returns structured USER_CANCELLED_ESC
            gui_overlay.trigger_cancel("esc", release_inputs=False)
            sc_esc = json.loads(
                mcp_server.gui_script(
                    session_id="sess-g19-esc",
                    task="取消测试",
                    code="return gui.system('list_notifications')",
                )[0].text
            )
            self.assertFalse(sc_esc["ok"])
            self.assertEqual(sc_esc.get("error_code"), "USER_CANCELLED_ESC")
            gui_overlay.resume(force=True)

        # 6. set_keep_awake uses one dedicated thread across callers AND cleanly shuts down/re-applies on importlib.reload(win_system)
        tids: list[int] = []
        callers: list[int] = []

        def run_ka(enabled: bool):
            callers.append(threading.get_ident())
            res = win_system.set_keep_awake(enabled=enabled, keep_display=False)
            self.assertTrue(res["ok"], res)
            tids.append(int(res["worker_thread_id"]))

        t1 = threading.Thread(target=run_ka, args=(True,))
        t1.start()
        t1.join(timeout=3.0)
        old_worker_thread = win_system._KEEP_AWAKE_WORKER._thread
        self.assertIsNotNone(old_worker_thread)
        self.assertTrue(old_worker_thread.is_alive())

        # Reload win_system while keep_awake is active: old thread MUST exit & release ES_CONTINUOUS, new worker re-applies
        importlib.reload(win_system)
        self.assertFalse(old_worker_thread.is_alive(), "Old keep_awake thread leaked across importlib.reload(win_system)")
        self.assertEqual(
            win_system._KEEP_AWAKE_WORKER._last_flags,
            win_system.ES_CONTINUOUS | win_system.ES_SYSTEM_REQUIRED,
        )

        # Calling keep_awake(False) from another thread runs on the new worker thread and clears active flags
        t2 = threading.Thread(target=run_ka, args=(False,))
        t2.start()
        t2.join(timeout=3.0)
        self.assertIsNone(win_system._KEEP_AWAKE_WORKER._last_flags)
        self.assertNotIn(tids[0], callers)
        self.assertNotIn(tids[1], callers)

    def test_dpi_per_monitor_v2_reload_cloaked_filter_and_hwnd_argtypes(self):
        import ctypes
        from ctypes import wintypes
        import importlib
        from unittest import mock

        # 1. Verify Per-Monitor V2 DPI setup across desktop_scope, gui_assist, win_worker.ps1, and win_uia_text.ps1
        self.assertEqual(desktop_scope.DPI_AWARENESS_MODE, "per_monitor_v2")
        importlib.reload(desktop_scope)
        self.assertEqual(
            desktop_scope.DPI_AWARENESS_MODE,
            "per_monitor_v2",
            "importlib.reload(desktop_scope) must preserve 'per_monitor_v2' instead of misreporting 'per_monitor_v1'",
        )

        # Verify E_ACCESSDENIED queries actual mode rather than blindly reporting per_monitor_v1
        fake_user32 = mock.MagicMock()
        fake_user32.SetProcessDpiAwarenessContext.return_value = 0
        with mock.patch.object(desktop_scope, "user32", fake_user32), \
            mock.patch.object(desktop_scope, "_query_current_dpi_awareness", return_value="system_dpi"):
            self.assertEqual(desktop_scope.enable_per_monitor_dpi_awareness(), "system_dpi")

        ds_src = (SCRIPTS_DIR / "desktop_scope.py").read_text(encoding="utf-8")
        ga_src = (SCRIPTS_DIR / "gui_assist.py").read_text(encoding="utf-8")
        ps_src = (SCRIPTS_DIR / "win_worker.ps1").read_text(encoding="utf-8")
        uia_ps_src = (SCRIPTS_DIR / "win_uia_text.ps1").read_text(encoding="utf-8")
        for src in (ds_src, ga_src, ps_src, uia_ps_src):
            self.assertIn("SetProcessDpiAwarenessContext", src)
        self.assertLess(ds_src.index("SetProcessDpiAwarenessContext"), ds_src.index("SetProcessDPIAware"))
        self.assertLess(ga_src.index("SetProcessDpiAwarenessContext"), ga_src.index("SetProcessDPIAware"))

        # 2. Verify 64-bit HWND argtypes bound on gui_assist.user32 (without duplicate binding)
        self.assertEqual(list(gui_assist.user32.IsWindowVisible.argtypes or []), [wintypes.HWND])
        self.assertEqual(list(gui_assist.user32.IsIconic.argtypes or []), [wintypes.HWND])
        self.assertEqual(list(gui_assist.user32.IsWindow.argtypes or []), [wintypes.HWND])
        self.assertEqual(ga_src.count("user32.GetForegroundWindow.argtypes"), 1)

        # 3. Verify DWMWA_CLOAKED (attr 14) filters both normalize_top_level_hwnd AND visible_top_windows directly
        def fake_dwm_attr(hwnd, attr, ptr, _size):
            if attr == 14:
                val = 2 if int(hwnd) == 22222 else 0
                ctypes.memmove(ptr, ctypes.byref(wintypes.DWORD(val)), ctypes.sizeof(wintypes.DWORD))
                return 0
            return 1

        def fake_enum(cb, _lp):
            cb(22222, 0)  # cloaked
            cb(33333, 0)  # uncloaked
            return 1

        def fake_win_thread(hwnd, pid_ptr):
            ctypes.memmove(pid_ptr, ctypes.byref(wintypes.DWORD(1000 + int(hwnd) % 100)), ctypes.sizeof(wintypes.DWORD))
            return 1

        with mock.patch.object(desktop_scope, "_dwm_get_window_attr", side_effect=fake_dwm_attr):
            self.assertTrue(desktop_scope.is_window_cloaked(22222))
            self.assertFalse(desktop_scope.is_window_cloaked(33333))

            with mock.patch.object(desktop_scope, "enum_windows", side_effect=fake_enum), \
                mock.patch.object(desktop_scope, "is_window_visible", return_value=True), \
                mock.patch.object(desktop_scope, "_hwnd_rect", return_value=[0, 0, 800, 600]), \
                mock.patch.object(desktop_scope, "get_window", return_value=0), \
                mock.patch.object(desktop_scope, "window_thread", side_effect=fake_win_thread), \
                mock.patch.object(desktop_scope, "_hwnd_title", side_effect=lambda h: f"Win-{h}"), \
                mock.patch.object(desktop_scope, "_hwnd_class", return_value="Notepad"):
                vis = desktop_scope.visible_top_windows()
                self.assertEqual([w["hwnd"] for w in vis], [33333])

            with mock.patch.object(desktop_scope, "is_window", return_value=True), \
                mock.patch.object(desktop_scope, "is_window_visible", return_value=True), \
                mock.patch.object(desktop_scope, "window_ancestor", return_value=22222), \
                mock.patch.object(desktop_scope, "get_window", return_value=0), \
                mock.patch.object(desktop_scope, "is_shell_or_transient_hwnd", return_value=False), \
                mock.patch.object(desktop_scope, "_hwnd_rect", return_value=[0, 0, 800, 600]):
                self.assertEqual(desktop_scope.normalize_top_level_hwnd(22222), 0)

    def test_win32_fast_window_lookup_direct_and_launch_dedup(self):
        import ctypes
        from ctypes import wintypes
        from unittest import mock

        # 1. Direct execution tests of real desktop_scope.inspect_window_by_id()
        def fake_wt(hwnd, pid_ptr):
            ctypes.memmove(pid_ptr, ctypes.byref(wintypes.DWORD(4321)), ctypes.sizeof(wintypes.DWORD))
            return 1

        # 1a. Live visible top-level window
        with mock.patch.object(desktop_scope, "is_window", return_value=True), \
            mock.patch.object(desktop_scope, "window_ancestor", return_value=5001), \
            mock.patch.object(desktop_scope, "is_window_visible", return_value=True), \
            mock.patch.object(desktop_scope, "is_iconic", return_value=False), \
            mock.patch.object(desktop_scope, "is_window_cloaked", return_value=False), \
            mock.patch.object(desktop_scope, "window_thread", side_effect=fake_wt), \
            mock.patch.object(desktop_scope, "_process_image_path", return_value=Path(r"C:\Windows\notepad.exe")), \
            mock.patch.object(desktop_scope, "_hwnd_rect", return_value=[10, 20, 800, 600]), \
            mock.patch.object(desktop_scope, "_hwnd_title", return_value="Notes.txt - Notepad"), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=5001):
            w_live = desktop_scope.inspect_window_by_id("w-5001")
            self.assertIsNotNone(w_live)
            self.assertEqual(w_live["app"], "notepad")
            self.assertEqual(w_live["bounds"], {"x": 10, "y": 20, "width": 800, "height": 600})
            self.assertTrue(w_live["is_focused"])

        # 1b. Minimized cloaked UWP ApplicationFrameHost window IS allowed and unwraps CalculatorApp.exe
        with mock.patch.object(desktop_scope, "is_window", return_value=True), \
            mock.patch.object(desktop_scope, "window_ancestor", return_value=5002), \
            mock.patch.object(desktop_scope, "is_window_visible", return_value=True), \
            mock.patch.object(desktop_scope, "is_iconic", return_value=True), \
            mock.patch.object(desktop_scope, "is_window_cloaked", return_value=True), \
            mock.patch.object(desktop_scope, "window_thread", side_effect=fake_wt), \
            mock.patch.object(desktop_scope, "_uwp_child_pids", return_value=[8888]), \
            mock.patch.object(
                desktop_scope,
                "_process_image_path",
                side_effect=lambda p: Path(r"C:\Windows\System32\ApplicationFrameHost.exe") if p == 4321 else Path(r"C:\Program Files\WindowsApps\CalculatorApp.exe"),
            ), \
            mock.patch.object(desktop_scope, "_hwnd_rect", return_value=[-32000, -32000, 160, 28]), \
            mock.patch.object(desktop_scope, "_hwnd_title", return_value="Calculator"), \
            mock.patch.object(desktop_scope, "foreground_window", return_value=0):
            w_uwp = desktop_scope.inspect_window_by_id("w-5002")
            self.assertIsNotNone(w_uwp)
            self.assertEqual(w_uwp["app"], "calculator")
            self.assertTrue(w_uwp["minimized"])

        # 1c. Non-minimized cloaked ghost window -> None
        with mock.patch.object(desktop_scope, "is_window", return_value=True), \
            mock.patch.object(desktop_scope, "window_ancestor", return_value=5003), \
            mock.patch.object(desktop_scope, "is_window_visible", return_value=True), \
            mock.patch.object(desktop_scope, "is_iconic", return_value=False), \
            mock.patch.object(desktop_scope, "is_window_cloaked", return_value=True):
            self.assertIsNone(desktop_scope.inspect_window_by_id("w-5003"))

        # 1d. Non-top-level child HWND -> None
        with mock.patch.object(desktop_scope, "is_window", return_value=True), \
            mock.patch.object(desktop_scope, "window_ancestor", return_value=9999):
            self.assertIsNone(desktop_scope.inspect_window_by_id("w-5004"))

        # 1e. Inaccessible elevated/PPL process image -> None (falls back to agent-desktop)
        with mock.patch.object(desktop_scope, "is_window", return_value=True), \
            mock.patch.object(desktop_scope, "window_ancestor", return_value=5005), \
            mock.patch.object(desktop_scope, "is_window_visible", return_value=True), \
            mock.patch.object(desktop_scope, "is_iconic", return_value=False), \
            mock.patch.object(desktop_scope, "is_window_cloaked", return_value=False), \
            mock.patch.object(desktop_scope, "window_thread", side_effect=fake_wt), \
            mock.patch.object(desktop_scope, "_process_image_path", return_value=None):
            self.assertIsNone(desktop_scope.inspect_window_by_id("w-5005"))

        fake_fast_win = {
            "id": "w-777",
            "hwnd": 777,
            "title": "Notepad",
            "app_name": "notepad.exe",
            "app": "notepad",
            "pid": 1234,
            "visible": True,
            "minimized": True,
            "is_focused": False,
            "bounds": {"x": -32000, "y": -32000, "width": 160, "height": 28},
        }

        # 2. _window uses fast Win32 lookup + SW_RESTORE; reports accurate minimized/auto_restored if restore fails
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(desktop_scope, "inspect_window_by_id", return_value=dict(fake_fast_win)), \
            mock.patch.object(desktop_scope, "show_window", return_value=True) as m_sw, \
            mock.patch.object(desktop_scope, "is_minimized", return_value=False), \
            mock.patch.object(desktop_scope, "_hwnd_rect", return_value=[100, 120, 800, 600]), \
            mock.patch.object(mcp_server, "_driver") as m_drv, \
            mock.patch.object(gui_overlay, "interruptible_sleep", return_value=None):
            w = mcp_server._window("w-777", auto_restore=True)
            self.assertEqual(w["app"], "notepad")
            self.assertFalse(w["minimized"])
            self.assertTrue(w["_auto_restored"])
            self.assertEqual(w["bounds"], {"x": 100, "y": 120, "width": 800, "height": 600})
            m_sw.assert_called_once_with(777, 9)
            m_drv.assert_not_called()

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(desktop_scope, "inspect_window_by_id", return_value=dict(fake_fast_win)), \
            mock.patch.object(desktop_scope, "show_window", return_value=False), \
            mock.patch.object(desktop_scope, "is_minimized", return_value=True), \
            mock.patch.object(desktop_scope, "_hwnd_rect", return_value=[-32000, -32000, 160, 28]), \
            mock.patch.object(mcp_server, "_driver", return_value={"ok": False}), \
            mock.patch.object(gui_overlay, "interruptible_sleep", return_value=None):
            w_fail = mcp_server._window("w-777", auto_restore=True)
            self.assertTrue(w_fail["minimized"])
            self.assertFalse(w_fail["_auto_restored"])

        # 2b. Minimized READ tools under active Esc cancel fence must NOT call show_window and must return structured USER_CANCELLED_ESC
        gui_overlay.trigger_cancel("esc", release_inputs=False)
        try:
            with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
                mock.patch.object(desktop_scope, "inspect_window_by_id", return_value=dict(fake_fast_win)), \
                mock.patch.object(desktop_scope, "show_window") as m_sw_cancel:
                sn_c = mcp_server.gui_snapshot(window_id="w-777")
                self.assertFalse(sn_c["ok"])
                self.assertEqual(sn_c.get("error_code"), "USER_CANCELLED_ESC")

                fn_c = mcp_server.gui_find(window_id="w-777", name="OK")
                self.assertFalse(fn_c["ok"])
                self.assertEqual(fn_c.get("error_code"), "USER_CANCELLED_ESC")

                sh_c = json.loads(mcp_server.gui_screenshot(window_id="w-777")[0].text)
                self.assertFalse(sh_c["ok"])
                self.assertEqual(sh_c.get("error_code"), "USER_CANCELLED_ESC")

                an_c = json.loads(mcp_server.gui_annotate(window_id="w-777")[0].text)
                self.assertFalse(an_c["ok"])
                self.assertEqual(an_c.get("error_code"), "USER_CANCELLED_ESC")

                m_sw_cancel.assert_not_called()
        finally:
            gui_overlay.resume(force=True)

        # 3. gui_assist.resolve_window: fast Win32 hit, app mismatch returns None, and fallback when inspect returns None
        with mock.patch.object(desktop_scope, "inspect_window_by_id", return_value=dict(fake_fast_win)), \
            mock.patch.object(gui_assist, "run_agent_desktop") as m_rad:
            rw = gui_assist.resolve_window("w-777", None)
            self.assertEqual(rw["id"], "w-777")
            self.assertIsNone(gui_assist.resolve_window("w-777", "chrome"))
            m_rad.assert_not_called()

        with mock.patch.object(desktop_scope, "inspect_window_by_id", return_value=None), \
            mock.patch.object(gui_assist, "run_agent_desktop", return_value={"ok": True, "data": [{"id": "w-888", "visible": True}]}) as m_rad_fb:
            rw_fb = gui_assist.resolve_window("w-888", None)
            self.assertEqual(rw_fb["id"], "w-888")
            m_rad_fb.assert_called_once()

        # 4. launch calls _list_live_windows(app=None) once pre-launch + once per poll (never doubled)
        calls: list[Any] = []

        def fake_live(app=None):
            calls.append(app)
            if len(calls) >= 2:
                return True, [{"id": "w-4242", "pid": 4242, "app": "notepad", "app_name": "notepad.exe", "title": "Untitled", "is_focused": True}], None
            return True, [], None

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_list_live_windows", side_effect=fake_live), \
            mock.patch.object(mcp_server, "_launch_app_process", return_value=(4242, r"C:\Windows\notepad.exe", "direct_exe")), \
            mock.patch.object(desktop_scope, "descendant_pids", return_value={4242}), \
            mock.patch.object(mcp_server.time, "sleep", return_value=None):
            lr = mcp_server.gui_window_action(action="launch", app="notepad", wait_ms=1000)
            self.assertTrue(lr["ok"], lr)
            self.assertEqual(lr["window_id"], "w-4242")
            self.assertEqual(calls, [None, None])

    def test_list_windows_app_filter_preserves_office_context_and_gui_find_wait_bugs(self):
        from unittest import mock

        # 1. gui_list_windows(app="chrome") filters `windows` while passing ALL windows to _build_global_context (Office stays visible!)
        all_wins = [
            {"id": "w-101", "pid": 101, "app": "chrome", "app_name": "chrome.exe", "title": "Google Chrome", "visible": True},
            {"id": "w-202", "pid": 202, "app": "excel", "app_name": "EXCEL.EXE", "title": "Q4.xlsx - Excel", "visible": True},
        ]
        seen_office_targets: list[list[dict]] = []

        def fake_office_overview(wins):
            seen_office_targets.append(list(wins))
            return {"available": True, "running": True, "excel": [{"name": "Q4.xlsx"}], "word": [], "powerpoint": []}

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, all_wins, None)), \
            mock.patch.object(win_office, "quick_overview", side_effect=fake_office_overview):
            ov = mcp_server.gui_list_windows(app="chrome", include_context=True, include_cdp=False)
        self.assertTrue(ov["ok"], ov)
        self.assertEqual(len(ov["windows"]), 1)
        self.assertEqual(ov["windows"][0]["app"], "chrome")
        self.assertEqual(ov["window_count"], 2)
        self.assertTrue(ov["channels"]["office"]["running"])
        self.assertEqual(len(seen_office_targets[0]), 2)

        # 2a. gui_find(region=..., root=..., limit=2) hydrates 20 deep refs directly from refmap.json with ZERO extra subprocesses
        sid_rm = "sref99"
        rm_dir = Path(os.environ["AGENT_DESKTOP_HOME"]) / "snapshots" / sid_rm
        rm_dir.mkdir(parents=True, exist_ok=True)
        inner_rm = {}
        find_matches_20 = []
        for idx in range(1, 21):
            bx = 50 + idx * 10 if idx in (15, 18, 19) else 1500
            inner_rm[f"@e{idx}"] = {
                "role": "button",
                "name": "Delete",
                "bounds": {"x": float(bx), "y": 80.0, "width": 60.0, "height": 28.0},
                "path": [0] * 25,  # Depth 25 Electron node!
            }
            find_matches_20.append({"ref_id": f"@{sid_rm}:e{idx}", "role": "button", "name": "Delete"})
        (rm_dir / "refmap.json").write_text(json.dumps({"inner": inner_rm, "counter": 20}), encoding="utf-8")

        rm_driver_calls: list[tuple] = []

        def fake_find_refmap(*cmd, **_kwargs):
            rm_driver_calls.append(cmd)
            return {
                "ok": True,
                "data": {"snapshot_id": sid_rm, "matches": [dict(x) for x in find_matches_20], "count": 20},
            }

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_window", return_value={"id": "w-500", "pid": 500, "app": "antigravity"}), \
            mock.patch.object(mcp_server, "_driver", side_effect=fake_find_refmap):
            fr_rm = mcp_server.gui_find(
                window_id="w-500",
                root="@r0:e1",
                role="button",
                name="Delete",
                region=[0, 0, 400, 200],
                limit=2,
            )
        self.assertTrue(fr_rm["ok"], fr_rm)
        self.assertEqual(len(rm_driver_calls), 1, f"Expected 0 extra get/snapshot spawns, got: {rm_driver_calls}")
        self.assertNotIn("--limit", rm_driver_calls[0], "Small --limit must NOT be sent before region filtering")
        self.assertEqual(fr_rm["data"]["snapshot_id"], sid_rm)
        self.assertEqual(fr_rm["data"]["count"], 2)
        self.assertEqual([m["ref_id"] for m in fr_rm["data"]["matches"]], [f"@{sid_rm}:e15", f"@{sid_rm}:e18"])

        # 2b. gui_find(region=..., limit=1) when match #0 is outside region and match #1 is inside returns match #1
        # AND unbounded fallback without refmap.json + window_id=None is strictly capped at <= 12 `get` spawns
        get_count = {"n": 0}
        many_unbounded = [{"ref_id": f"@nomap:e{i}", "role": "button", "name": "Item"} for i in range(1, 35)]

        def fake_find_bounded_get(*cmd, **_kwargs):
            if cmd[0] == "find":
                self.assertNotIn("--limit", cmd)
                return {"ok": True, "data": {"matches": [dict(x) for x in many_unbounded], "count": len(many_unbounded)}}
            if cmd[0] == "get":
                get_count["n"] += 1
                # All outside except @nomap:e2 (inside on 2nd call)
                if cmd[1] == "@nomap:e2":
                    return {"ok": True, "data": {"value": {"x": 50, "y": 50, "width": 60, "height": 28}}}
                return {"ok": True, "data": {"value": {"x": 1600, "y": 900, "width": 60, "height": 28}}}
            return {"ok": False}

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_driver", side_effect=fake_find_bounded_get):
            fr_lim1 = mcp_server.gui_find(app="chrome", role="button", name="Item", region=[0, 0, 300, 200], limit=1, ocr_fallback=False)
        self.assertTrue(fr_lim1["ok"], fr_lim1)
        self.assertEqual(fr_lim1["data"]["count"], 1)
        self.assertEqual(fr_lim1["data"]["matches"][0]["ref_id"], "@nomap:e2")
        self.assertEqual(get_count["n"], 2, "Early-break should stop immediately after finding limit=1 overlapping hit")

        # Also verify cap of <= 12 get spawns when 0 matches overlap among 34 unbounded refs
        get_count_zero = {"n": 0}

        def fake_find_all_outside(*cmd, **_kwargs):
            if cmd[0] == "find":
                return {"ok": True, "data": {"matches": [dict(x) for x in many_unbounded], "count": len(many_unbounded)}}
            if cmd[0] == "get":
                get_count_zero["n"] += 1
                return {"ok": True, "data": {"value": {"x": 1600, "y": 900, "width": 60, "height": 28}}}
            return {"ok": False}

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_driver", side_effect=fake_find_all_outside):
            fr_cap = mcp_server.gui_find(app="chrome", role="button", name="Item", region=[0, 0, 300, 200], limit=5, ocr_fallback=False)
        self.assertTrue(fr_cap["ok"], fr_cap)
        self.assertEqual(fr_cap["data"]["count"], 0)
        self.assertLessEqual(get_count_zero["n"], 12)

        # 2c. limit=0 (unlimited) with region forwards --limit 0 and keeps all matching refs; corrupt & path-traversal refmaps handled safely; Esc aborts get loop cleanly
        bad_dir = Path(os.environ["AGENT_DESKTOP_HOME"]) / "snapshots" / "sbadjson"
        bad_dir.mkdir(parents=True, exist_ok=True)
        (bad_dir / "refmap.json").write_text("{corrupt", encoding="utf-8")
        self.assertEqual(
            mcp_server._hydrate_bounds_from_refmap([
                {"ref_id": "@../escape:e1"},
                {"ref_id": "@sbadjson:e1"},
            ]),
            0,
        )

        lim0_calls: list[tuple] = []

        def fake_find_lim0(*cmd, **_kwargs):
            lim0_calls.append(cmd)
            return {
                "ok": True,
                "data": {"snapshot_id": sid_rm, "matches": [dict(x) for x in find_matches_20], "count": 20},
            }

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_driver", side_effect=fake_find_lim0):
            fr_lim0 = mcp_server.gui_find(app="antigravity", role="button", name="Delete", region=[0, 0, 400, 200], limit=0, ocr_fallback=False)
        self.assertTrue(fr_lim0["ok"], fr_lim0)
        self.assertIn("--limit", lim0_calls[0])
        self.assertEqual(fr_lim0["data"]["count"], 3)

        gui_overlay.trigger_cancel("esc", release_inputs=False)
        try:
            with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
                mock.patch.object(mcp_server, "_driver", return_value={"ok": True, "data": {"matches": [{"ref_id": "@nomap:e1", "role": "button", "name": "Item"}], "count": 1}}):
                fr_esc = mcp_server.gui_find(app="chrome", role="button", name="Item", region=[0, 0, 300, 200], ocr_fallback=False)
            self.assertFalse(fr_esc["ok"])
            self.assertEqual(fr_esc.get("error_code"), "USER_CANCELLED_ESC")
        finally:
            gui_overlay.resume(force=True)

        # 3. _bounds_overlaps_region supports {left, top, right, bottom} AND _walk_snapshot_matches unwraps native_id + falls back to automation_id
        self.assertTrue(mcp_server._bounds_overlaps_region({"left": 50, "top": 50, "right": 150, "bottom": 100}, [0, 0, 200, 200]))
        self.assertFalse(mcp_server._bounds_overlaps_region({"left": 500, "top": 500, "right": 600, "bottom": 550}, [0, 0, 200, 200]))

        fake_tree = {
            "role": "window",
            "name": "Editor",
            "bounds": {"x": 0, "y": 0, "width": 1000, "height": 700},
            "children": [
                {
                    "ref_id": "@nid:e1",
                    "role": "button",
                    "name": "Save",
                    "native_id": {"value": "BtnSave"},
                    "bounds": {"x": 20, "y": 20, "width": 80, "height": 30},
                },
                {
                    "ref_id": "@nid:e2",
                    "role": "button",
                    "name": "Cancel",
                    "native_id": {"value": None},
                    "automation_id": "BtnCancel",
                    "bounds": {"x": 120, "y": 20, "width": 80, "height": 30},
                },
            ],
        }
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_window", return_value={"id": "w-500", "pid": 500, "app": "notepad"}), \
            mock.patch.object(mcp_server, "_driver", return_value={"ok": True, "data": {"snapshot_id": "nid", "tree": fake_tree}}):
            nid_res = mcp_server.gui_find(window_id="w-500", native_id="BtnSave", exact=True, max_depth=5)
            aid_res = mcp_server.gui_find(window_id="w-500", native_id="BtnCancel", exact=True, max_depth=5)
        self.assertEqual(nid_res["data"]["matches"][0]["ref_id"], "@nid:e1")
        self.assertEqual(aid_res["data"]["matches"][0]["ref_id"], "@nid:e2")

        # 4. gui_wait(element_gone=True, region=...) forwards region AND sets ocr_fallback=False
        seen_find_kwargs: list[dict] = []

        def fake_gui_find_gone(**kwargs):
            seen_find_kwargs.append(dict(kwargs))
            return {"ok": True, "data": {"matches": [], "count": 0}}

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "gui_find", side_effect=fake_gui_find_gone):
            wg = mcp_server.gui_wait(element_gone=True, window_id="w-888", name="加载中", region=[10, 20, 300, 150], timeout_ms=1000)
        self.assertTrue(wg["ok"], wg)
        self.assertEqual(seen_find_kwargs[0].get("ocr_fallback"), False)
        self.assertEqual(seen_find_kwargs[0].get("region"), [10, 20, 300, 150])


# ---------------------------------------------------------------------------
# Group 20: v2.6.5-r2 Vision DWM Geometry, Fast/Dark OCR & Annotate Fusion
# ---------------------------------------------------------------------------
class TestGroup20V265VisionOcrAndAnnotate(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="wgui-g20-")

    def tearDown(self):
        _reset_gui_overlay_defaults()
        self._tmp_dir.cleanup()

    def test_ocr_lazy_pass2_shortcircuit_bmp_and_dark_mode_inversion(self):
        from unittest import mock

        # 1. Lazy Pass 2: exact Pass-1 hit short-circuits Pass 2 completely
        img_p = Path(self._tmp_dir.name) / "sample.bmp"
        im = Image.new("RGB", (320, 120), (25, 25, 28))
        # Draw muted dark-mode gray bar (L=160, previously erased by L>210 binary threshold!)
        ImageDraw.Draw(im).rectangle([40, 40, 180, 75], fill=(160, 160, 160))
        im.save(img_p, format="BMP")

        single_calls: list[tuple[str, str, bool]] = []

        def fake_single(path, lang, mode="normal", pil_image=None):
            single_calls.append((lang, mode, pil_image is not None))
            return {
                "ok": True,
                "lang": lang,
                "lines": [
                    {
                        "text": "Submit",
                        "x": 40,
                        "y": 40,
                        "w": 80,
                        "h": 24,
                        "words": [{"text": "Submit", "x": 40, "y": 40, "w": 80, "h": 24}],
                    }
                ],
            }

        with mock.patch.object(gui_assist, "_run_win_ocr_single", side_effect=fake_single):
            fast_hit = gui_assist.run_win_ocr(img_p, lang="en-US", pil_image=im, query="Submit")
        self.assertTrue(fast_hit["ok"])
        self.assertTrue(fast_hit.get("pass2_skipped_exact_hit"))
        self.assertFalse(fast_hit.get("dual_pass"))
        self.assertEqual(len(single_calls), 1)
        self.assertEqual(single_calls[0], ("en-US", "normal", True))

        # 2. Pass-1 miss runs Pass 2 with in-memory pil_image
        single_calls.clear()
        with mock.patch.object(gui_assist, "_run_win_ocr_single", side_effect=fake_single):
            miss_res = gui_assist.run_win_ocr(img_p, lang="en-US", pil_image=im, query="MissingBtn")
        self.assertTrue(miss_res["ok"])
        self.assertTrue(miss_res.get("dual_pass"))
        self.assertEqual([c[1] for c in single_calls], ["normal", "white_text"])
        self.assertTrue(all(c[2] for c in single_calls))

        # 3. Real _run_win_ocr_single(mode="white_text"): saves uncompressed .bmp, inverts dark bg -> bright,
        #    and preserves muted gray (160,160,160) as dark crisp foreground (NOT erased to 255!)
        captured: dict[str, Any] = {}

        class FakeWorker:
            def call(self, op, payload, timeout=20.0):
                p = Path(payload["image_path"])
                captured["suffix"] = p.suffix.lower()
                with Image.open(p) as inv:
                    captured["bg_px"] = inv.getpixel((5, 5))
                    captured["text_px"] = inv.getpixel((min(100, inv.width - 1), min(55, inv.height - 1)))
                return {"ok": True, "lang": payload["lang"], "lines": []}

        with mock.patch.object(gui_assist, "_get_ps_worker", return_value=FakeWorker()):
            r_inv = gui_assist._run_win_ocr_single(img_p, lang="en-US", mode="white_text", pil_image=im)
        self.assertTrue(r_inv["ok"])
        self.assertEqual(captured["suffix"], ".bmp")
        self.assertGreaterEqual(captured["bg_px"], 230, f"Dark bg should invert to white: {captured}")
        self.assertLessEqual(captured["text_px"], 80, f"Muted gray dark-mode text should invert to dark: {captured}")

        # 4. Flat uniform image must not crash ImageOps.autocontrast
        flat_im = Image.new("RGB", (100, 100), (43, 43, 43))
        with mock.patch.object(gui_assist, "_get_ps_worker", return_value=FakeWorker()):
            r_flat = gui_assist._run_win_ocr_single(img_p, lang="en-US", mode="inverted", pil_image=flat_im)
        self.assertTrue(r_flat["ok"])

        # 5. Blocker regression (cutoff=0): 2-tone dark-mode UI with <1% text area AND light-mode UI with <1% blue button
        #    MUST preserve sharp foreground/background contrast (cutoff=1 previously clipped both to 0 or 255!)
        dark2 = Image.new("RGB", (1000, 700), (30, 30, 34))
        dd = ImageDraw.Draw(dark2)
        dd.rectangle([0, 0, 220, 700], fill=(20, 20, 24))  # dark sidebar
        dd.rectangle([300, 200, 360, 214], fill=(220, 220, 225))  # <0.2% bright text stroke
        dd.rectangle([300, 260, 360, 274], fill=(150, 150, 155))  # <0.2% muted gray text stroke
        dark2_samples: dict[str, int] = {}

        class Dark2Worker:
            def call(self, op, payload, timeout=20.0):
                with Image.open(payload["image_path"]) as inv:
                    dark2_samples["sidebar"] = inv.getpixel((50, 50))
                    dark2_samples["canvas"] = inv.getpixel((600, 400))
                    dark2_samples["bright_txt"] = inv.getpixel((330, 207))
                    dark2_samples["muted_txt"] = inv.getpixel((330, 267))
                return {"ok": True, "lang": payload["lang"], "lines": []}

        with mock.patch.object(gui_assist, "_get_ps_worker", return_value=Dark2Worker()):
            r_d2 = gui_assist._run_win_ocr_single(img_p, lang="en-US", mode="inverted", pil_image=dark2)
        self.assertTrue(r_d2["ok"])
        self.assertGreaterEqual(dark2_samples["canvas"], 220, f"Dark canvas must invert bright: {dark2_samples}")
        self.assertLessEqual(dark2_samples["bright_txt"], 40, f"Sparse bright text must not be clipped: {dark2_samples}")
        self.assertLessEqual(dark2_samples["muted_txt"], 120, f"Sparse muted text must preserve contrast: {dark2_samples}")

        light_btn = Image.new("RGB", (1000, 700), (255, 255, 255))
        ld = ImageDraw.Draw(light_btn)
        ld.rectangle([0, 0, 1000, 48], fill=(240, 240, 240))  # light toolbar
        ld.rectangle([400, 300, 500, 330], fill=(30, 100, 220))  # <0.5% blue button
        ld.rectangle([420, 310, 480, 320], fill=(225, 235, 245))  # light text on blue button
        light_samples: dict[str, int] = {}

        class LightBtnWorker:
            def call(self, op, payload, timeout=20.0):
                with Image.open(payload["image_path"]) as inv:
                    light_samples["btn_bg"] = inv.getpixel((405, 305))
                    light_samples["btn_txt"] = inv.getpixel((450, 315))
                return {"ok": True, "lang": payload["lang"], "lines": []}

        with mock.patch.object(gui_assist, "_get_ps_worker", return_value=LightBtnWorker()):
            r_lb = gui_assist._run_win_ocr_single(img_p, lang="en-US", mode="white_text", pil_image=light_btn)
        self.assertTrue(r_lb["ok"])
        self.assertGreaterEqual(
            light_samples["btn_bg"] - light_samples["btn_txt"],
            120,
            f"Sparse colored button on light page must retain sharp contrast: {light_samples}",
        )

        # 6. min_exact_hits > 1 (used for index > 0): Pass 1 with only 1 exact hit MUST NOT skip Pass 2!
        pass2_calls: list[str] = []

        def fake_two_hits(_path, lang, mode="normal", pil_image=None):
            pass2_calls.append(mode)
            if mode == "normal":
                return {
                    "ok": True,
                    "lang": lang,
                    "lines": [{"text": "Submit", "x": 10, "y": 10, "w": 60, "h": 20, "words": [{"text": "Submit", "x": 10, "y": 10, "w": 60, "h": 20}]}],
                }
            return {
                "ok": True,
                "lang": lang,
                "lines": [{"text": "Submit", "x": 10, "y": 80, "w": 60, "h": 20, "words": [{"text": "Submit", "x": 10, "y": 80, "w": 60, "h": 20}]}],
            }

        with mock.patch.object(gui_assist, "_run_win_ocr_single", side_effect=fake_two_hits):
            res_idx1 = gui_assist.run_win_ocr(img_p, lang="en-US", pil_image=im, query="Submit", min_exact_hits=2)
        self.assertTrue(res_idx1["ok"])
        self.assertTrue(res_idx1.get("dual_pass"))
        self.assertEqual(pass2_calls, ["normal", "white_text"])
        self.assertEqual(len(res_idx1["lines"]), 2)

        # 7. _run_win_ocr_single cleans up tmp BMP even if work.save raises partway
        created_tmps: list[Path] = []
        orig_save = Image.Image.save

        def failing_save(self_im, fp, *a, **kw):
            p = Path(fp)
            if p.name.startswith("ocr_tmp_") and p.suffix.lower() == ".bmp":
                created_tmps.append(p)
                p.write_bytes(b"partial")
                raise OSError("disk full simulated")
            return orig_save(self_im, fp, *a, **kw)

        with mock.patch.object(Image.Image, "save", failing_save):
            with self.assertRaises(OSError):
                gui_assist._run_win_ocr_single(img_p, lang="en-US", mode="inverted", pil_image=im)
        self.assertTrue(created_tmps and all(not p.exists() for p in created_tmps))

    def test_ocr_find_blank_recovery_and_english_page_lang_selection(self):
        from unittest import mock

        # 1. cmd_ocr_find recovers blank agent-desktop GPU window via _recover_blank_window_capture & maps DWM screen_bounds
        blank_frame = Image.new("RGB", (616, 496), (43, 43, 43))
        ImageDraw.Draw(blank_frame).rectangle([0, 0, 616, 36], fill=(10, 10, 12))
        recovered_frame = Image.new("RGB", (600, 480), (255, 255, 255))
        ImageDraw.Draw(recovered_frame).rectangle([50, 80, 250, 160], fill=(30, 120, 220))
        recovered_frame.info["screen_bounds"] = [100, 50, 600, 480]

        fake_win = {"id": "w-6601", "pid": 6601, "title": "Chrome", "app_name": "chrome.exe", "bounds": {"x": 92, "y": 42, "width": 616, "height": 496}}

        def fake_ad_shot(cmd):
            out_p = Path(cmd[-1])
            blank_frame.save(out_p)
            return {"ok": True}

        def fake_ocr_rec(path, lang="zh-Hans-CN", **_kwargs):
            self.assertEqual(Path(path).suffix.lower(), ".bmp")
            return {
                "ok": True,
                "lang": lang,
                "lines": [
                    {
                        "text": "Apply",
                        "x": 50,
                        "y": 80,
                        "w": 100,
                        "h": 30,
                        "words": [{"text": "Apply", "x": 50, "y": 80, "w": 100, "h": 30}],
                    }
                ],
            }

        with mock.patch.object(gui_assist, "resolve_window", return_value=fake_win), \
            mock.patch.object(gui_assist, "_fast_capture_foreground_window", return_value=None), \
            mock.patch.object(gui_assist, "run_agent_desktop", side_effect=fake_ad_shot), \
            mock.patch.object(gui_assist, "_recover_blank_window_capture", return_value=(recovered_frame, "win32_printwindow_dwm", False)), \
            mock.patch.object(gui_assist, "run_win_ocr", side_effect=fake_ocr_rec):
            res = gui_assist.invoke_inprocess(["ocr-find", "--window-id", "w-6601", "--query", "Apply", "--lang", "en-US"])
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["capture_engine"], "win32_printwindow_dwm")
        self.assertEqual(res["match_count"], 1)
        # Screen bounds must map from DWM recovered origin (100, 50), NOT uncropped win bounds (92, 42)!
        self.assertEqual(res["matches"][0]["screen_bounds"], [150, 130, 100, 30])

        # 2. Full-page OCR with lang="both": Latin-only zh-Hans-CN output switches to en-US; Chinese stays on zh-Hans-CN
        img_en = Path(self._tmp_dir.name) / "english_page.bmp"
        Image.new("RGB", (400, 200), (255, 255, 255)).save(img_en, format="BMP")
        langs_tried: list[str] = []

        def fake_ocr_english_page(_path, lang="zh-Hans-CN", **_kwargs):
            langs_tried.append(lang)
            txt = "Welcome to the documentation page for Windows automation" if lang == "en-US" else "Welcometo thedocumentation pagefor Windowsautomation"
            return {
                "ok": True,
                "lang": lang,
                "lines": [{"text": txt, "x": 10, "y": 10, "w": 360, "h": 24, "words": [{"text": txt, "x": 10, "y": 10, "w": 360, "h": 24}]}],
            }

        with mock.patch.object(gui_assist, "run_win_ocr", side_effect=fake_ocr_english_page):
            en_out = gui_assist.invoke_inprocess(["ocr-find", "--image", str(img_en), "--lang", "both", "--dedup-overlap"])
        self.assertTrue(en_out["ok"], en_out)
        self.assertEqual(langs_tried, ["zh-Hans-CN", "en-US"])
        self.assertEqual(en_out["lang"], "en-US")
        self.assertIn("Welcome to the documentation", en_out["matches"][0]["text"])

        # Chinese page must stay on zh-Hans-CN without wasting a second en-US pass
        langs_tried.clear()

        def fake_ocr_chinese_page(_path, lang="zh-Hans-CN", **_kwargs):
            langs_tried.append(lang)
            return {
                "ok": True,
                "lang": lang,
                "lines": [{"text": "校招投递系统首页", "x": 10, "y": 10, "w": 200, "h": 24, "words": [{"text": "校招投递系统首页", "x": 10, "y": 10, "w": 200, "h": 24}]}],
            }

        with mock.patch.object(gui_assist, "run_win_ocr", side_effect=fake_ocr_chinese_page):
            zh_out = gui_assist.invoke_inprocess(["ocr-find", "--image", str(img_en), "--lang", "both", "--dedup-overlap"])
        self.assertTrue(zh_out["ok"], zh_out)
        self.assertEqual(langs_tried, ["zh-Hans-CN"])
        self.assertEqual(zh_out["lang"], "zh-Hans-CN")

        # 3. If zh-Hans-CN succeeds with 0 matches and en-US errors (uninstalled), overall ok stays True & lang is populated
        def fake_ocr_second_missing(_path, lang="zh-Hans-CN", **_kwargs):
            if lang == "zh-Hans-CN":
                return {"ok": True, "lang": "zh-Hans-CN", "lines": []}
            return {"ok": False, "error": "Language en-US not installed"}

        with mock.patch.object(gui_assist, "run_win_ocr", side_effect=fake_ocr_second_missing):
            ok_zero = gui_assist.invoke_inprocess(["ocr-find", "--image", str(img_en), "--query", "Nope", "--lang", "both"])
        self.assertTrue(ok_zero["ok"], ok_zero)
        self.assertEqual(ok_zero["match_count"], 0)
        self.assertEqual(ok_zero["lang"], "zh-Hans-CN")

        # 4. Query with lang="both": exact en-US match beats fuzzy zh-Hans-CN match
        def fake_fuzzy_zh_exact_en(_path, lang="zh-Hans-CN", **_kwargs):
            if lang == "zh-Hans-CN":
                return {
                    "ok": True,
                    "lang": "zh-Hans-CN",
                    "lines": [{"text": "Subm1t", "x": 10, "y": 10, "w": 60, "h": 20, "words": [{"text": "Subm1t", "x": 10, "y": 10, "w": 60, "h": 20}]}],
                }
            return {
                "ok": True,
                "lang": "en-US",
                "lines": [{"text": "Submit", "x": 120, "y": 10, "w": 60, "h": 20, "words": [{"text": "Submit", "x": 120, "y": 10, "w": 60, "h": 20}]}],
            }

        with mock.patch.object(gui_assist, "run_win_ocr", side_effect=fake_fuzzy_zh_exact_en):
            exact_win = gui_assist.invoke_inprocess(["ocr-find", "--image", str(img_en), "--query", "Submit", "--lang", "both"])
        self.assertTrue(exact_win["ok"], exact_win)
        self.assertEqual(exact_win["lang"], "en-US")
        self.assertFalse(exact_win["matches"][0]["fuzzy"])
        self.assertEqual(exact_win["matches"][0]["screen_bounds"][0], 120)

        # 5. cmd_ocr_find --index 1 passes min_exact_hits=2 & mcp_server.gui_ocr_find forwards --index 1
        seen_min_hits: list[int] = []

        def fake_record_min_hits(_path, lang="zh-Hans-CN", min_exact_hits=1, **_kwargs):
            seen_min_hits.append(min_exact_hits)
            return {
                "ok": True,
                "lang": lang,
                "lines": [
                    {"text": "Submit", "x": 10, "y": 10, "w": 60, "h": 20, "words": [{"text": "Submit", "x": 10, "y": 10, "w": 60, "h": 20}]},
                    {"text": "Submit", "x": 10, "y": 90, "w": 60, "h": 20, "words": [{"text": "Submit", "x": 10, "y": 90, "w": 60, "h": 20}]},
                ],
            }

        with mock.patch.object(gui_assist, "run_win_ocr", side_effect=fake_record_min_hits):
            idx_out = gui_assist.invoke_inprocess(["ocr-find", "--image", str(img_en), "--query", "Submit", "--index", "1", "--lang", "en-US"])
        self.assertTrue(idx_out["ok"], idx_out)
        self.assertEqual(seen_min_hits, [2])
        self.assertEqual(idx_out["match_count"], 2)

        seen_ocr_helper_cmds: list[tuple] = []
        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_helper", side_effect=lambda *c, **_kw: (seen_ocr_helper_cmds.append(c) or {"ok": True, "matches": []})):
            mcp_server.gui_ocr_find(query="Submit", screen=True, index=1)
        self.assertIn("--index", seen_ocr_helper_cmds[0])
        self.assertEqual(seen_ocr_helper_cmds[0][list(seen_ocr_helper_cmds[0]).index("--index") + 1], "1")

        # 5b. match_ocr_query deduplicates overlapping exact Pass-1/Pass-2 matches on the same word box
        dup_exact_ocr = {
            "ok": True,
            "lang": "en-US",
            "lines": [
                {
                    "text": "Header Submit",
                    "x": 100,
                    "y": 50,
                    "w": 140,
                    "h": 20,
                    "words": [
                        {"text": "Header", "x": 100, "y": 50, "w": 70, "h": 20},
                        {"text": "Submit", "x": 180, "y": 50, "w": 60, "h": 20},
                    ],
                },
                {
                    "text": "Submit",
                    "x": 180,
                    "y": 50,
                    "w": 60,
                    "h": 20,
                    "pass": "inverted",
                    "words": [{"text": "Submit", "x": 180, "y": 50, "w": 60, "h": 20}],
                },
                {
                    "text": "Submit",
                    "x": 180,
                    "y": 140,
                    "w": 60,
                    "h": 20,
                    "pass": "inverted",
                    "words": [{"text": "Submit", "x": 180, "y": 140, "w": 60, "h": 20}],
                },
            ],
        }
        dedup_hits = gui_assist.match_ocr_query(dup_exact_ocr, "Submit")
        self.assertEqual(len(dedup_hits), 2)
        self.assertEqual([h["pixel_box"][1] for h in dedup_hits], [50.0, 140.0])

        # 5c. index=1 propagation in gui_batch (ocr_click + wait_ocr_click), _gui_wait_impl, and gui_script.ocr_click
        two_matches = [
            {"text": "Submit", "screen_center": [120, 60], "screen_bounds": [90, 50, 60, 20]},
            {"text": "Submit", "screen_center": [120, 260], "screen_bounds": [90, 250, 60, 20]},
        ]
        seen_batch_indices: list[int] = []
        clicked_xys: list[tuple[int, int]] = []

        def fake_gui_ocr_find_idx(*, query, index=0, **_kw):
            seen_batch_indices.append(index)
            # Simulate lazy Pass 2: only returns 2nd match when index >= 1!
            return {"ok": True, "matches": two_matches if index >= 1 else two_matches[:1]}

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "gui_ocr_find", side_effect=fake_gui_ocr_find_idx), \
            mock.patch.object(mcp_server, "gui_mouse_click", side_effect=lambda **kw: (clicked_xys.append((kw["x"], kw["y"])) or {"ok": True})), \
            mock.patch.object(gui_overlay, "check_cancelled", return_value=None):
            # _gui_wait_impl with _ocr_index=1
            w1 = mcp_server._gui_wait_impl(ocr_appear="Submit", screen=True, timeout_ms=500, _ocr_index=1)
            self.assertTrue(w1["ok"], w1)
            self.assertEqual(w1["screen_center"], [120, 260])

            # gui_batch: ocr_click (timeout_ms=0) & wait_ocr_click (timeout_ms=500) both propagate index=1
            b_res = mcp_server.gui_batch(
                task="Index Propagation Test",
                restore_focus=False,
                steps=[
                    {"action": "ocr_click", "query": "Submit", "screen": True, "index": 1},
                    {"action": "wait_ocr_click", "query": "Submit", "screen": True, "index": 1, "timeout_ms": 500},
                ],
            )
            b_data = json.loads(b_res[0].text)
            self.assertTrue(b_data["ok"], b_data)
            self.assertEqual(seen_batch_indices, [1, 1, 1])
            self.assertEqual(clicked_xys, [(120, 260), (120, 260)])

        # gui_script.GuiFacade.ocr_click propagates index=1 for both timeout_ms=0 and timeout_ms>0
        import gui_script
        script_ocr_indices: list[int] = []
        script_wait_indices: list[int] = []
        script_clicks: list[tuple[int, int]] = []
        bindings_with_wait_impl = {
            "ocr_find": lambda **kw: (script_ocr_indices.append(kw.get("index", 0)) or {"ok": True, "matches": two_matches if kw.get("index", 0) >= 1 else two_matches[:1]}),
            "wait": lambda **kw: {"ok": True, "matches": two_matches[:1], "match": two_matches[0]},
            "wait_impl": lambda **kw: (script_wait_indices.append(kw.get("_ocr_index", 0)) or {"ok": True, "matches": two_matches, "match": two_matches[1]}),
            "mouse_click": lambda **kw: (script_clicks.append((kw["x"], kw["y"])) or {"ok": True}),
        }
        facade = gui_script.GuiFacade(
            bindings=bindings_with_wait_impl,
            session_id="test-g20",
            deadline=time.monotonic() + 10.0,
            timeout_s=10.0,
            max_actions=20,
            on_before_mutating=lambda *_a, **_kw: None,
            on_check_cancelled=lambda: None,
            on_sleep=lambda _s: None,
        )
        r_sc0 = facade.ocr_click("Submit", screen=True, index=1, timeout_ms=0)
        r_sc1 = facade.ocr_click("Submit", screen=True, index=1, timeout_ms=500)
        self.assertTrue(r_sc0["ok"], r_sc0)
        self.assertTrue(r_sc1["ok"], r_sc1)
        self.assertEqual(script_ocr_indices, [1])
        self.assertEqual(script_wait_indices, [1])
        self.assertEqual(script_clicks, [(120, 260), (120, 260)])

        # Fallback when mock bindings omit wait_impl: still re-queries ocr_find(index=1)
        script_ocr_indices.clear()
        script_clicks.clear()
        bindings_no_wait_impl = {k: v for k, v in bindings_with_wait_impl.items() if k != "wait_impl"}
        facade2 = gui_script.GuiFacade(
            bindings=bindings_no_wait_impl,
            session_id="test-g20-fb",
            deadline=time.monotonic() + 10.0,
            timeout_s=10.0,
            max_actions=20,
            on_before_mutating=lambda *_a, **_kw: None,
            on_check_cancelled=lambda: None,
            on_sleep=lambda _s: None,
        )
        r_sc_fb = facade2.ocr_click("Submit", screen=True, index=1, timeout_ms=500)
        self.assertTrue(r_sc_fb["ok"], r_sc_fb)
        self.assertEqual(script_ocr_indices, [1])
        self.assertEqual(script_clicks, [(120, 260)])

        # 6. Capture-phase temp cleanup: screen GDI BMP save failure falls back to PNG and cleans BOTH files
        leaked_candidates: list[Path] = []
        orig_img_save = Image.Image.save

        def fail_gdi_bmp_save(self_im, fp, *a, **kw):
            p = Path(fp)
            if p.name.startswith("ocr_shot_") and p.suffix.lower() == ".bmp":
                leaked_candidates.append(p)
                p.write_bytes(b"partial-bmp")
                raise OSError("simulated bmp failure")
            return orig_img_save(self_im, fp, *a, **kw)

        def fake_screen_ad_fail(cmd):
            p = Path(cmd[-1])
            leaked_candidates.append(p)
            p.write_bytes(b"partial-png")
            return {"ok": False, "error": "ad failed"}

        with mock.patch.object(gui_assist, "_fast_capture_screen", return_value=(Image.new("RGB", (64, 64), (255, 255, 255)), 0.0, 0.0, 64.0, 64.0, None)), \
            mock.patch.object(Image.Image, "save", fail_gdi_bmp_save), \
            mock.patch.object(gui_assist, "run_agent_desktop", side_effect=fake_screen_ad_fail):
            fail_res = gui_assist.invoke_inprocess(["ocr-find", "--screen", "--query", "X"])
        self.assertFalse(fail_res["ok"])
        self.assertEqual(len(leaked_candidates), 2)
        self.assertTrue(all(not p.exists() for p in leaked_candidates), f"Leaked temp files: {leaked_candidates}")

    def test_annotate_horizontal_word_split_ocr_true_dedup_coverage_and_lang(self):
        from unittest import mock

        # 1. split_ocr_line_segments splits wide gaps ("确定      取消") while keeping normal phrase ("Hello World") intact
        merged_buttons_words = [
            {"text": "确", "x": 100, "y": 300, "w": 18, "h": 20},
            {"text": "定", "x": 119, "y": 300, "w": 18, "h": 20},
            {"text": "取", "x": 230, "y": 300, "w": 18, "h": 20},
            {"text": "消", "x": 249, "y": 300, "w": 18, "h": 20},
        ]
        segs = gui_assist.split_ocr_line_segments(merged_buttons_words)
        self.assertEqual(len(segs), 2)
        self.assertEqual(gui_assist.normalize_ocr_line(segs[0])[0], "确定")
        self.assertEqual(gui_assist.normalize_ocr_line(segs[1])[0], "取消")

        phrase_words = [
            {"text": "Hello", "x": 20, "y": 40, "w": 45, "h": 18},
            {"text": "World", "x": 73, "y": 40, "w": 48, "h": 18},
        ]
        self.assertEqual(len(gui_assist.split_ocr_line_segments(phrase_words)), 1)

        # 2. cmd_annotate with explicit ocr=True STILL deduplicates against UIA, splits horizontal OCR buttons,
        #    and uses true IoU for OCR-vs-OCR dedup (preserving distinct small Pass-2 box inside wide Pass-1 box)
        fake_win = {"id": "w-7701", "pid": 7701, "title": "HybridApp", "app_name": "hybrid.exe", "bounds": {"x": 0, "y": 0, "width": 1000, "height": 700}}
        fake_snap_5 = {
            "ok": True,
            "data": {
                "snapshot_id": "shyb1",
                "tree": {
                    "role": "window",
                    "children": [
                        {"ref_id": "@shyb1:e1", "role": "button", "name": "Save", "available_actions": ["Click"], "bounds": {"x": 20, "y": 20, "width": 80, "height": 30}},
                        {"ref_id": "@shyb1:e2", "role": "button", "name": "Open", "available_actions": ["Click"], "bounds": {"x": 110, "y": 20, "width": 80, "height": 30}},
                        {"ref_id": "@shyb1:e3", "role": "button", "name": "Help", "available_actions": ["Click"], "bounds": {"x": 200, "y": 20, "width": 80, "height": 30}},
                        {"ref_id": "@shyb1:e4", "role": "button", "name": "Menu", "available_actions": ["Click"], "bounds": {"x": 290, "y": 20, "width": 80, "height": 30}},
                    ],
                },
            },
        }
        fake_ocr_payload = {
            "ok": True,
            "lang": "en-US",
            "lines": [
                # Duplicate of UIA "Save" -> MUST be deduplicated even when ocr=True!
                {"text": "Save", "x": 24, "y": 24, "w": 72, "h": 22, "words": [{"text": "Save", "x": 24, "y": 24, "w": 72, "h": 22}]},
                # Two horizontally separated canvas buttons -> MUST split into T1 ("确定") & T2 ("取消")!
                {"text": "确定 取消", "x": 100, "y": 300, "w": 167, "h": 20, "words": merged_buttons_words},
                # Wide Pass-1 header banner + distinct smaller Pass-2 pill inside it -> true IoU < 0.50 keeps BOTH!
                {"text": "Banner Title Area", "x": 100, "y": 420, "w": 400, "h": 40, "words": [{"text": "Banner", "x": 100, "y": 420, "w": 80, "h": 24}, {"text": "Title", "x": 188, "y": 420, "w": 60, "h": 24}, {"text": "Area", "x": 256, "y": 420, "w": 60, "h": 24}]},
                {"text": "NEW", "x": 110, "y": 425, "w": 42, "h": 20, "pass": "inverted", "words": [{"text": "NEW", "x": 110, "y": 425, "w": 42, "h": 20}]},
            ],
        }
        seen_ocr_langs: list[str] = []

        def fake_ann_ocr(_path, lang="zh-Hans-CN", **_kwargs):
            seen_ocr_langs.append(lang)
            return dict(fake_ocr_payload, lang=lang)

        out_jpg = Path(self._tmp_dir.name) / "ann_hybrid.jpg"
        with mock.patch.object(gui_assist, "resolve_window", return_value=fake_win), \
            mock.patch.object(gui_assist, "_fast_capture_foreground_window", return_value=(Image.new("RGB", (1000, 700), (24, 28, 34)), 0.0, 0.0, 1000.0, 700.0, None)), \
            mock.patch.object(gui_assist, "run_agent_desktop", return_value=fake_snap_5), \
            mock.patch.object(gui_assist, "run_win_ocr", side_effect=fake_ann_ocr):
            # 2a. Hybrid app (4 client UIA controls covering ~1.4% < 8%) triggers auto_ocr even WITHOUT --ocr!
            res_auto = gui_assist.invoke_inprocess(["annotate", "--window-id", "w-7701", "--out", str(out_jpg), "--lang", "en-US"])
            self.assertTrue(res_auto["ok"], res_auto)
            self.assertTrue(res_auto["ocr_triggered"])
            self.assertLess(res_auto["client_uia_coverage"], 0.08)
            self.assertEqual(seen_ocr_langs[-1], "en-US")

            # 2b. Explicit --ocr STILL deduplicates UIA "Save", splits "确定" & "取消", and keeps "NEW" inside wider banner
            res_ocr = gui_assist.invoke_inprocess(["annotate", "--window-id", "w-7701", "--ocr", "--out", str(out_jpg), "--lang", "en-US"])
            self.assertTrue(res_ocr["ok"], res_ocr)
            ocr_texts = [e["text"] for e in res_ocr["ocr_elements"]]
            self.assertNotIn("Save", ocr_texts, f"UIA Save should be deduped even with ocr=True: {ocr_texts}")
            self.assertIn("确定", ocr_texts)
            self.assertIn("取消", ocr_texts)
            self.assertIn("NEW", ocr_texts, f"Small distinct Pass-2 box inside wider Pass-1 line should survive true-IoU dedup: {ocr_texts}")
            ok_elem = next(e for e in res_ocr["ocr_elements"] if e["text"] == "确定")
            cancel_elem = next(e for e in res_ocr["ocr_elements"] if e["text"] == "取消")
            self.assertLess(ok_elem["screen_center"][0], 150)
            self.assertGreater(cancel_elem["screen_center"][0], 220)

            # 2c. --lang both on Latin-dominant OCR output automatically upgrades from zh-Hans-CN to en-US
            seen_ocr_langs.clear()
            latin_payload = {
                "ok": True,
                "lines": [
                    {
                        "text": "Settings Preferences Configuration Panel",
                        "x": 100,
                        "y": 300,
                        "w": 360,
                        "h": 24,
                        "words": [
                            {"text": "Settings", "x": 100, "y": 300, "w": 70, "h": 24},
                            {"text": "Preferences", "x": 176, "y": 300, "w": 95, "h": 24},
                            {"text": "Configuration", "x": 277, "y": 300, "w": 110, "h": 24},
                            {"text": "Panel", "x": 393, "y": 300, "w": 55, "h": 24},
                        ],
                    }
                ],
            }
            with mock.patch.object(
                gui_assist,
                "run_win_ocr",
                side_effect=lambda _p, lang="zh-Hans-CN", **_kw: (seen_ocr_langs.append(lang) or dict(latin_payload, lang=lang)),
            ):
                res_both = gui_assist.invoke_inprocess(["annotate", "--window-id", "w-7701", "--ocr", "--out", str(out_jpg), "--lang", "both"])
            self.assertTrue(res_both["ok"], res_both)
            self.assertEqual(seen_ocr_langs, ["zh-Hans-CN", "en-US"])
            self.assertEqual(res_both["ocr_lang"], "en-US")

        # 2d. UIA-rich window (>8 client controls, even if small area < 8%) MUST NOT trigger auto_ocr
        rich_children = [
            {
                "ref_id": f"@srich:e{i}",
                "role": "button",
                "name": f"Tool{i}",
                "available_actions": ["Click"],
                "bounds": {"x": 10 + i * 44, "y": 20, "width": 36, "height": 28},
            }
            for i in range(1, 11)
        ]
        rich_snap = {"ok": True, "data": {"snapshot_id": "srich", "tree": {"role": "window", "children": rich_children}}}
        with mock.patch.object(gui_assist, "resolve_window", return_value=fake_win), \
            mock.patch.object(gui_assist, "_fast_capture_foreground_window", return_value=(Image.new("RGB", (1000, 700), (240, 240, 240)), 0.0, 0.0, 1000.0, 700.0, None)), \
            mock.patch.object(gui_assist, "run_agent_desktop", return_value=rich_snap), \
            mock.patch.object(gui_assist, "run_win_ocr", side_effect=AssertionError("auto_ocr must not trigger for >8 client UIA controls")):
            res_rich = gui_assist.invoke_inprocess(["annotate", "--window-id", "w-7701", "--out", str(out_jpg)])
        self.assertTrue(res_rich["ok"], res_rich)
        self.assertFalse(res_rich["ocr_triggered"])
        self.assertEqual(res_rich["client_uia_count"], 10)

        # 3. mcp_server.gui_annotate exposes and forwards `lang`, appended at end to preserve positional compat
        import inspect
        ann_params = list(inspect.signature(mcp_server.gui_annotate).parameters.keys())
        self.assertEqual(ann_params[-1], "lang", f"lang must stay last for positional compat: {ann_params}")
        self.assertEqual(ann_params[:3], ["window_id", "ocr", "grid"])

        seen_helper_cmds: list[tuple] = []

        def fake_helper(*cmd, **_kwargs):
            seen_helper_cmds.append(cmd)
            return {"ok": False, "error": "mock_stop"}

        with mock.patch.object(mcp_server, "_require_desktop", return_value=None), \
            mock.patch.object(mcp_server, "_window", return_value=fake_win), \
            mock.patch.object(mcp_server, "_helper", side_effect=fake_helper):
            mcp_server.gui_annotate(window_id="w-7701", lang="en-US")
        self.assertIn("--lang", seen_helper_cmds[0])
        l_idx = list(seen_helper_cmds[0]).index("--lang")
        self.assertEqual(seen_helper_cmds[0][l_idx + 1], "en-US")

        # 4. cmd_annotate and cmd_screenshot adopt recovered DWM screen_bounds when agent-desktop returned blank GPU frame
        blank_gpu = Image.new("RGB", (816, 616), (43, 43, 43))
        rec_dwm = Image.new("RGB", (800, 600), (245, 245, 245))
        ImageDraw.Draw(rec_dwm).rectangle([40, 40, 300, 120], fill=(30, 110, 210))
        rec_dwm.info["screen_bounds"] = [108, 50, 800, 600]
        rec_win = {"id": "w-7702", "pid": 7702, "title": "Chrome", "app_name": "chrome.exe", "bounds": {"x": 100, "y": 42, "width": 816, "height": 616}}
        shot_out = Path(self._tmp_dir.name) / "shot_rec.jpg"

        def fake_ad_shot_or_snap(cmd):
            if cmd and cmd[0] == "screenshot":
                blank_gpu.save(Path(cmd[-1]))
                return {"ok": True}
            return {"ok": True, "data": {"snapshot_id": "srec", "tree": {"role": "window", "children": []}}}

        with mock.patch.object(gui_assist, "resolve_window", return_value=rec_win), \
            mock.patch.object(gui_assist, "_fast_capture_foreground_window", return_value=None), \
            mock.patch.object(gui_assist, "run_agent_desktop", side_effect=fake_ad_shot_or_snap), \
            mock.patch.object(gui_assist, "_recover_blank_window_capture", return_value=(rec_dwm, "win32_printwindow_dwm", False)):
            sc_res = gui_assist.invoke_inprocess(["screenshot", "--window-id", "w-7702", "--out", str(shot_out)])
        self.assertTrue(sc_res["ok"], sc_res)
        self.assertEqual(sc_res["capture_engine"], "win32_printwindow_dwm")
        self.assertEqual(sc_res["screen_bounds"], [108, 50, 800, 600])

        ann_rec_out = Path(self._tmp_dir.name) / "ann_rec.jpg"
        with mock.patch.object(gui_assist, "resolve_window", return_value=rec_win), \
            mock.patch.object(gui_assist, "_fast_capture_foreground_window", return_value=None), \
            mock.patch.object(gui_assist, "run_agent_desktop", side_effect=fake_ad_shot_or_snap), \
            mock.patch.object(gui_assist, "_recover_blank_window_capture", return_value=(rec_dwm, "win32_printwindow_dwm", False)), \
            mock.patch.object(
                gui_assist,
                "run_win_ocr",
                return_value={"ok": True, "lang": "en-US", "lines": [{"text": "Go", "x": 50, "y": 50, "w": 40, "h": 20, "words": [{"text": "Go", "x": 50, "y": 50, "w": 40, "h": 20}]}]},
            ):
            an_res = gui_assist.invoke_inprocess(["annotate", "--window-id", "w-7702", "--out", str(ann_rec_out), "--lang", "en-US"])
        self.assertTrue(an_res["ok"], an_res)
        self.assertEqual(an_res["capture_engine"], "win32_printwindow_dwm")
        # OCR box (50, 50) + DWM origin (108, 50) => [158, 100, 40, 20], NOT uncropped (100, 42)!
        self.assertEqual(an_res["ocr_elements"][0]["screen_bounds"], [158, 100, 40, 20])

    def test_dwm_visible_rect_printwindow_crop_and_blank_frame_fixes(self):
        import ctypes
        from ctypes import wintypes
        from unittest import mock

        # 1. desktop_scope.hwnd_visible_rect uses DWMWA_EXTENDED_FRAME_BOUNDS (attr 9)
        def fake_dwm_ext(hwnd, attr, ptr, _size):
            if attr == 9:
                rc = wintypes.RECT(108, 50, 908, 650)
                ctypes.memmove(ptr, ctypes.byref(rc), ctypes.sizeof(rc))
                return 0
            return 1

        with mock.patch.object(desktop_scope, "_dwm_get_window_attr", side_effect=fake_dwm_ext):
            self.assertEqual(desktop_scope.hwnd_visible_rect(12345), [108, 50, 800, 600])

        # 1b. vision_tools.capture_window_pil samples DWM bounds BEFORE PrintWindow, trims DWM borders,
        #     and handles negative-coordinate secondary monitors cleanly
        call_order: list[str] = []

        def fake_get_window_rect(_hwnd, ptr):
            call_order.append("GetWindowRect")
            rc = wintypes.RECT(100, 50, 916, 666)  # 816x616 with 8px L/R and 16px bottom shadow
            ctypes.memmove(ptr, ctypes.byref(rc), ctypes.sizeof(rc))
            return 1

        def fake_dwm_ext_ordered(hwnd, attr, ptr, size):
            call_order.append("DwmGetWindowAttribute")
            return fake_dwm_ext(hwnd, attr, ptr, size)

        def fake_print_window(_hwnd, _hdc, _flags):
            call_order.append("PrintWindow")
            return 1

        def fake_get_dibits(_hdc, _hbmp, _start, lines, buf, _bmi, _usage):
            ctypes.memset(buf, 0x7F, ctypes.sizeof(buf))
            return lines

        with mock.patch.object(vision_tools.user32, "GetWindowRect", side_effect=fake_get_window_rect), \
            mock.patch.object(vision_tools.user32, "GetDC", return_value=11), \
            mock.patch.object(vision_tools.user32, "ReleaseDC", return_value=1), \
            mock.patch.object(vision_tools.user32, "PrintWindow", side_effect=fake_print_window), \
            mock.patch.object(vision_tools.gdi32, "CreateCompatibleDC", return_value=22), \
            mock.patch.object(vision_tools.gdi32, "CreateCompatibleBitmap", return_value=33), \
            mock.patch.object(vision_tools.gdi32, "SelectObject", return_value=44), \
            mock.patch.object(vision_tools.gdi32, "GetDIBits", side_effect=fake_get_dibits), \
            mock.patch.object(vision_tools.gdi32, "DeleteObject", return_value=1), \
            mock.patch.object(vision_tools.gdi32, "DeleteDC", return_value=1), \
            mock.patch.object(vision_tools, "_dwm_get_window_attr", side_effect=fake_dwm_ext_ordered):
            im_cropped = vision_tools.capture_window_pil(12345, crop_dwm=True)
            self.assertEqual(im_cropped.size, (800, 600))
            self.assertEqual(im_cropped.info.get("screen_bounds"), [108, 50, 800, 600])
            self.assertEqual(call_order[:3], ["GetWindowRect", "DwmGetWindowAttribute", "PrintWindow"])

            im_raw = vision_tools.capture_window_pil(12345, crop_dwm=False)
            self.assertEqual(im_raw.size, (816, 616))
            self.assertEqual(im_raw.info.get("screen_bounds"), [100, 50, 816, 616])

        # Negative-coordinate secondary monitor (left of primary): [-1928, -8, 8, 1088] -> DWM [-1920, 0, 0, 1080]
        def fake_neg_win_rect(_hwnd, ptr):
            rc = wintypes.RECT(-1928, -8, 8, 1088)
            ctypes.memmove(ptr, ctypes.byref(rc), ctypes.sizeof(rc))
            return 1

        def fake_neg_dwm(_hwnd, attr, ptr, _size):
            if attr == 9:
                rc = wintypes.RECT(-1920, 0, 0, 1080)
                ctypes.memmove(ptr, ctypes.byref(rc), ctypes.sizeof(rc))
                return 0
            return 1

        with mock.patch.object(vision_tools.user32, "GetWindowRect", side_effect=fake_neg_win_rect), \
            mock.patch.object(vision_tools.user32, "GetDC", return_value=11), \
            mock.patch.object(vision_tools.user32, "ReleaseDC", return_value=1), \
            mock.patch.object(vision_tools.user32, "PrintWindow", return_value=1), \
            mock.patch.object(vision_tools.gdi32, "CreateCompatibleDC", return_value=22), \
            mock.patch.object(vision_tools.gdi32, "CreateCompatibleBitmap", return_value=33), \
            mock.patch.object(vision_tools.gdi32, "SelectObject", return_value=44), \
            mock.patch.object(vision_tools.gdi32, "GetDIBits", side_effect=fake_get_dibits), \
            mock.patch.object(vision_tools.gdi32, "DeleteObject", return_value=1), \
            mock.patch.object(vision_tools.gdi32, "DeleteDC", return_value=1), \
            mock.patch.object(vision_tools, "_dwm_get_window_attr", side_effect=fake_neg_dwm):
            im_neg = vision_tools.capture_window_pil(12345, crop_dwm=True)
            self.assertEqual(im_neg.size, (1920, 1080))
            self.assertEqual(im_neg.info.get("screen_bounds"), [-1920, 0, 1920, 1080])

        # 2. vision_tools.is_blank_window_frame catches unpainted GPU frame WITH a 24px DPI-scaled right scrollbar!
        gpu_blank_sb = Image.new("RGB", (1000, 700), (32, 32, 32))
        d = ImageDraw.Draw(gpu_blank_sb)
        d.rectangle([0, 0, 1000, 48], fill=(15, 15, 18))  # painted titlebar
        d.rectangle([976, 48, 1000, 700], fill=(110, 110, 115))  # 24px DPI-scaled scrollbar
        self.assertTrue(vision_tools.is_blank_window_frame(gpu_blank_sb))

        # 3. _fast_capture_foreground_window uses hwnd_visible_rect (DWM), skips blank check on cropped region & naturally blank Notepad
        solid_white = Image.new("RGB", (800, 600), (255, 255, 255))
        solid_crop = Image.new("RGB", (300, 200), (255, 255, 255))
        chrome_win = {"id": "w-8100", "pid": 8100, "app": "chrome", "app_name": "chrome.exe", "bounds": {"x": 100, "y": 50, "width": 816, "height": 608}}
        notepad_win = {"id": "w-8101", "pid": 8101, "app": "notepad", "app_name": "notepad.exe", "bounds": {"x": 100, "y": 50, "width": 816, "height": 608}}

        with mock.patch.object(gui_assist.user32, "IsWindowVisible", return_value=1), \
            mock.patch.object(gui_assist.user32, "IsIconic", return_value=0), \
            mock.patch.object(gui_assist.user32, "GetForegroundWindow", side_effect=[8100, 8101, 8100]), \
            mock.patch.object(desktop_scope, "hwnd_visible_rect", return_value=[108, 50, 800, 600]), \
            mock.patch.object(vision_tools, "virtual_desktop_bounds", return_value=(0, 0, 2560, 1600)), \
            mock.patch.object(vision_tools, "capture_region_pil", side_effect=[solid_crop, solid_white, solid_white]):
            # 3a. Cropped solid region on Chrome is NOT rejected as blank
            crop_res = gui_assist._fast_capture_foreground_window(chrome_win, "200,150,300,200")
            self.assertIsNotNone(crop_res)
            self.assertEqual(crop_res[1:5], (200.0, 150.0, 300.0, 200.0))

            # 3b. Blank foreground Notepad IS accepted (no spurious fallback!) with DWM visible bounds [108, 50, 800, 600]
            np_res = gui_assist._fast_capture_foreground_window(notepad_win, None)
            self.assertIsNotNone(np_res)
            self.assertEqual(np_res[1:5], (108.0, 50.0, 800.0, 600.0))

            # 3c. Uncropped solid blank Chrome GPU frame STILL returns None to trigger PrintWindow recovery
            ch_res = gui_assist._fast_capture_foreground_window(chrome_win, None)
            self.assertIsNone(ch_res)

        # 4. _recover_blank_window_capture skips naturally blank Notepad & attaches DWM screen_bounds on foreground GDI fallback
        with mock.patch.object(vision_tools, "capture_window_pil", side_effect=AssertionError("Notepad must skip recovery")):
            out_np, eng_np, warn_np = gui_assist._recover_blank_window_capture(solid_white, notepad_win)
        self.assertEqual((eng_np, warn_np), ("agent_desktop", False))

        painted_fg = Image.new("RGB", (800, 600), (255, 255, 255))
        ImageDraw.Draw(painted_fg).rectangle([100, 120, 500, 400], fill=(20, 90, 200))
        with mock.patch.object(vision_tools, "capture_window_pil", side_effect=RuntimeError("pw failed")), \
            mock.patch.object(gui_assist.user32, "GetForegroundWindow", return_value=8100), \
            mock.patch.object(desktop_scope, "hwnd_visible_rect", return_value=[108, 50, 800, 600]), \
            mock.patch.object(vision_tools, "capture_region_pil", return_value=painted_fg):
            out_fg, eng_fg, warn_fg = gui_assist._recover_blank_window_capture(solid_white, chrome_win)
        self.assertEqual((eng_fg, warn_fg), ("win32_gdi_foreground_fallback", False))
        self.assertEqual(out_fg.info.get("screen_bounds"), [108, 50, 800, 600])


# ---------------------------------------------------------------------------
# Group 21: v2.6.5-r3 Office COM Hardening (Excel/Word/PPT & Elevated Fallback)
# ---------------------------------------------------------------------------
class TestGroup21V265OfficeComHardening(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="wgui-g21-")

    def tearDown(self):
        self._tmp_dir.cleanup()

    def _run_ps_harness(self, ps_body: str) -> dict[str, Any]:
        worker_ps1 = str(SCRIPTS_DIR / "win_worker.ps1")
        script_path = Path(self._tmp_dir.name) / "harness.ps1"
        full_ps = (
            "$ErrorActionPreference = 'Stop'\n"
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
            f". '{worker_ps1}' -OfficeOnly\n"
            + ps_body
        )
        script_path.write_text(full_ps, encoding="utf-8-sig")
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ],
            capture_output=True,
            timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stdout = proc.stdout.decode("utf-8", errors="replace").strip()
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        self.assertEqual(proc.returncode, 0, f"PS harness failed (rc={proc.returncode}):\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")
        return json.loads(stdout.splitlines()[-1])

    def test_office_r3_param_validation_schema_and_facade_forwarding(self):
        import inspect
        from unittest import mock

        # 1. gui_office keeps compact 13-parameter signature
        office_params = inspect.signature(mcp_server.gui_office).parameters
        self.assertEqual(len(office_params), 13, f"Expected compact 13-param gui_office, got {list(office_params)}")

        # 2. New Excel/Word/PPT read options validate & normalize cleanly
        act, ex_c = win_office.validate_office_request(
            "excel_read",
            {"options": {"value_mode": "FORMATTED", "start_row": 201, "visible_only": True, "max_rows": 50}},
        )
        self.assertEqual(act, "excel_read")
        self.assertEqual(ex_c["value_mode"], "formatted")
        self.assertEqual(ex_c["start_row"], 201)
        self.assertIs(ex_c["visible_only"], True)

        _, wd_c = win_office.validate_office_request("word_read", {"options": {"start_paragraph": 42, "max_paragraphs": 25}})
        self.assertEqual(wd_c["start_paragraph"], 42)

        _, pp_c = win_office.validate_office_request("ppt_read", {"options": {"start_slide": 61, "max_slides": 30}})
        self.assertEqual(pp_c["start_slide"], 61)
        self.assertEqual(pp_c["max_slides"], 30)

        # 3. Invalid new option values rejected cleanly with INVALID_PARAMS
        for bad_act, bad_params in (
            ("excel_read", {"options": {"value_mode": "invalid"}}),
            ("excel_read", {"options": {"start_row": 0}}),
            ("excel_read", {"options": {"start_row": True}}),
            ("excel_read", {"options": {"visible_only": "yes"}}),
            ("word_read", {"options": {"start_paragraph": 0}}),
            ("word_read", {"options": {"start_paragraph": False}}),
            ("ppt_read", {"options": {"start_slide": 0}}),
            ("ppt_read", {"options": {"max_slides": 201}}),
        ):
            r = win_office.execute(bad_act, bad_params)
            self.assertFalse(r["ok"], f"Expected INVALID_PARAMS for {bad_act} {bad_params}")
            self.assertEqual(r["error_code"], "INVALID_PARAMS")

        # 4. OfficeFacade forwards new read options cleanly
        seen_facade_calls: list[dict[str, Any]] = []

        def fake_office_tool(**kw):
            seen_facade_calls.append(dict(kw))
            return {"ok": True}

        facade = gui_script.GuiFacade(
            bindings={"office": fake_office_tool},
            session_id="test-g21",
            deadline=time.monotonic() + 10.0,
            timeout_s=10.0,
            max_actions=10,
            on_before_mutating=lambda *_a, **_kw: None,
            on_check_cancelled=lambda: None,
            on_sleep=lambda _s: None,
        )
        facade.office.excel_read(value_mode="raw", start_row=101, visible_only=True)
        facade.office.word_read(start_paragraph=51)
        facade.office.ppt_read(start_slide=11, max_slides=15)
        # Passing options={...} without overriding keyword args MUST NOT be clobbered by defaults!
        facade.office.excel_read(options={"value_mode": "formatted", "start_row": 50, "visible_only": True})
        facade.office.word_read(options={"start_paragraph": 77})
        facade.office.ppt_read(options={"start_slide": 5, "max_slides": 12})
        self.assertEqual(seen_facade_calls[0]["options"]["value_mode"], "raw")
        self.assertEqual(seen_facade_calls[0]["options"]["start_row"], 101)
        self.assertIs(seen_facade_calls[0]["options"]["visible_only"], True)
        self.assertEqual(seen_facade_calls[1]["options"]["start_paragraph"], 51)
        self.assertEqual(seen_facade_calls[2]["options"]["start_slide"], 11)
        self.assertEqual(seen_facade_calls[2]["options"]["max_slides"], 15)
        self.assertEqual(seen_facade_calls[3]["options"]["value_mode"], "formatted")
        self.assertEqual(seen_facade_calls[3]["options"]["start_row"], 50)
        self.assertIs(seen_facade_calls[3]["options"]["visible_only"], True)
        self.assertEqual(seen_facade_calls[4]["options"]["start_paragraph"], 77)
        self.assertEqual(seen_facade_calls[5]["options"]["start_slide"], 5)
        self.assertEqual(seen_facade_calls[5]["options"]["max_slides"], 12)

    def test_office_r3_elevated_fallback_when_main_worker_not_started(self):
        from unittest import mock

        # 1. OFFICE_NOT_RUNNING falls back to elevated worker EVEN WHEN ps_worker.status()["alive"] is False!
        with mock.patch.object(desktop_scope, "is_elevated", return_value=True), \
            mock.patch.object(ps_worker, "status", return_value={"alive": False}), \
            mock.patch.object(ps_worker, "call_office", return_value={"ok": False, "error_code": "OFFICE_NOT_RUNNING"}), \
            mock.patch.object(ps_worker, "call", return_value={"ok": True, "workbook": "Admin.xlsx", "values": [[1]]}) as m_elev:
            res = win_office.execute("excel_read", {})
        self.assertTrue(res["ok"])
        self.assertEqual(res["workbook"], "Admin.xlsx")
        self.assertEqual(res["integrity_note"], "attached_elevated_office")
        m_elev.assert_called_once()

        # 2. OFFICE_DOC_NOT_FOUND also falls back to elevated (including returning OFFICE_PROTECTED_VIEW)
        with mock.patch.object(desktop_scope, "is_elevated", return_value=True), \
            mock.patch.object(ps_worker, "status", return_value={"alive": False}), \
            mock.patch.object(ps_worker, "call_office", return_value={"ok": False, "error_code": "OFFICE_DOC_NOT_FOUND"}), \
            mock.patch.object(ps_worker, "call", return_value={"ok": False, "protected_view": True, "error_code": "OFFICE_PROTECTED_VIEW"}):
            res_pv = win_office.execute("word_read", {"name": "AdminProtected"})
        self.assertEqual(res_pv["error_code"], "OFFICE_PROTECTED_VIEW")
        self.assertEqual(res_pv["integrity_note"], "attached_elevated_office")

        # 2b. OFFICE_NO_DOCUMENT (e.g. Medium Excel on Start screen, Admin Excel has open doc) also falls back to elevated
        with mock.patch.object(desktop_scope, "is_elevated", return_value=True), \
            mock.patch.object(ps_worker, "status", return_value={"alive": False}), \
            mock.patch.object(ps_worker, "call_office", return_value={"ok": False, "error_code": "OFFICE_NO_DOCUMENT"}), \
            mock.patch.object(ps_worker, "call", return_value={"ok": True, "workbook": "AdminOpen.xlsx", "values": [[7]]}) as m_nd:
            res_nd = win_office.execute("excel_read", {})
        self.assertTrue(res_nd["ok"])
        self.assertEqual(res_nd["workbook"], "AdminOpen.xlsx")
        self.assertEqual(res_nd["integrity_note"], "attached_elevated_office")
        m_nd.assert_called_once()

        # 3. status with running=False falls back & deduplicates protected_view
        med_st = {
            "ok": True, "available": True, "running": False, "excel": [], "word": [], "powerpoint": [],
            "protected_view": [{"app": "excel", "caption": "DL.xlsx", "source": "DL.xlsx"}],
        }
        elev_st = {
            "ok": True, "available": True, "running": True,
            "excel": [{"name": "Admin.xlsx", "full_path": r"C:\Admin.xlsx"}], "word": [], "powerpoint": [],
            "protected_view": [{"app": "excel", "caption": "DL.xlsx", "source": "DL.xlsx"}],
        }
        with mock.patch.object(desktop_scope, "is_elevated", return_value=True), \
            mock.patch.object(ps_worker, "status", return_value={"alive": False}), \
            mock.patch.object(ps_worker, "call_office", return_value=med_st), \
            mock.patch.object(ps_worker, "call", return_value=elev_st):
            st_out = win_office.execute("status", {})
        self.assertTrue(st_out["running"])
        self.assertEqual(len(st_out["excel"]), 1)
        self.assertEqual(len(st_out["protected_view"]), 1)

        # 4. excel_list with count=0 falls back to elevated even when main worker cold
        with mock.patch.object(desktop_scope, "is_elevated", return_value=True), \
            mock.patch.object(ps_worker, "status", return_value={"alive": False}), \
            mock.patch.object(ps_worker, "call_office", return_value={"ok": True, "count": 0, "workbooks": [], "protected_view": []}), \
            mock.patch.object(ps_worker, "call", return_value={"ok": True, "count": 1, "workbooks": [{"name": "AdminBook.xlsx"}], "protected_view": []}):
            lst_out = win_office.execute("excel_list", {})
        self.assertEqual(lst_out["count"], 1)
        self.assertEqual(lst_out["integrity_note"], "attached_elevated_office")

        # 5. file_path calls do NOT invoke elevated fallback
        with mock.patch.object(desktop_scope, "is_elevated", return_value=True), \
            mock.patch.object(ps_worker, "call_office", return_value={"ok": False, "error_code": "OFFICE_NOT_RUNNING"}), \
            mock.patch.object(ps_worker, "call", side_effect=AssertionError("Must not fallback when file_path set")):
            res_fp = win_office.execute("excel_read", {"file_path": "missing.xlsx"})
        self.assertEqual(res_fp["error_code"], "OFFICE_NOT_RUNNING")

    def test_office_r3_ps_excel_preslice_cverr_dates_pagination_and_visible_only(self):
        ps_body = r"""
# 1. Convert-ExcelCellVal: CVErr Int32 vs real Double vs DateTime vs Decimal
$cv = [ordered]@{
    na       = Convert-ExcelCellVal ([int]-2146826246)
    div0     = Convert-ExcelCellVal ([int]-2146826281)
    ref      = Convert-ExcelCellVal ([int]-2146826265)
    value    = Convert-ExcelCellVal ([int]-2146826273)
    name     = Convert-ExcelCellVal ([int]-2146826259)
    num      = Convert-ExcelCellVal ([int]-2146826252)
    null_err = Convert-ExcelCellVal ([int]-2146826288)
    spill    = Convert-ExcelCellVal ([int]-2146826243)
    calc     = Convert-ExcelCellVal ([int]-2146826238)
    real_dbl = Convert-ExcelCellVal ([double]-2146826246)
    date_mid = Convert-ExcelCellVal ([DateTime]::new(2025, 1, 1, 0, 0, 0))
    date_ts  = Convert-ExcelCellVal ([DateTime]::new(2025, 1, 1, 14, 30, 5))
    dec_val  = Convert-ExcelCellVal ([decimal]123.45)
}

# 2. Mock 1,048,576-row x 50-col UsedRange: reading full UsedRange.Value2/Value MUST throw OOM!
$script:SliceCalls = New-Object System.Collections.Generic.List[string]
function New-MockSlice([int]$r0, [int]$c0, [int]$rc, [int]$cc, [bool]$f2Fail = $false) {
    $obj = [PSCustomObject]@{ Row = $r0; Column = $c0; _rc = $rc; _cc = $cc; _f2Fail = $f2Fail }
    $obj | Add-Member -MemberType ScriptMethod -Name Address -Value {
        param($a=$false, $b=$false)
        $c1 = [char](64 + $this.Column); $c2 = [char](64 + $this.Column + $this._cc - 1)
        return "${c1}$($this.Row):${c2}$($this.Row + $this._rc - 1)"
    }
    $obj | Add-Member -MemberType ScriptMethod -Name Value -Value {
        param($arg = 10)
        $m = New-Object 'object[,]' $this._rc, $this._cc
        for ($r = 0; $r -lt $this._rc; $r++) {
            for ($c = 0; $c -lt $this._cc; $c++) {
                if ($c -eq 0) { $m[$r, $c] = "R$($this.Row + $r)" }
                elseif ($c -eq 1) { $m[$r, $c] = [DateTime]::new(2025, 6, 1, 0, 0, 0) }
                else { $m[$r, $c] = [int]-2146826246 }
            }
        }
        return ,$m
    }
    $obj | Add-Member -MemberType ScriptProperty -Name Value2 -Value {
        $m = New-Object 'object[,]' $this._rc, $this._cc
        for ($r = 0; $r -lt $this._rc; $r++) {
            for ($c = 0; $c -lt $this._cc; $c++) {
                if ($c -eq 0) { $m[$r, $c] = "R$($this.Row + $r)" }
                elseif ($c -eq 1) { $m[$r, $c] = [double]45809 }
                else { $m[$r, $c] = [int]-2146826281 }
            }
        }
        return ,$m
    }
    $obj | Add-Member -MemberType ScriptProperty -Name Formula2 -Value {
        if ($this._f2Fail) { throw "Formula2 unsupported" }
        $m = New-Object 'object[,]' $this._rc, $this._cc
        for ($r = 0; $r -lt $this._rc; $r++) {
            for ($c = 0; $c -lt $this._cc; $c++) { $m[$r, $c] = "=UNIQUE(A1:A5)" }
        }
        return ,$m
    }
    $obj | Add-Member -MemberType ScriptProperty -Name Formula -Value {
        $m = New-Object 'object[,]' $this._rc, $this._cc
        for ($r = 0; $r -lt $this._rc; $r++) {
            for ($c = 0; $c -lt $this._cc; $c++) { $m[$r, $c] = "=SUM(A1:A5)" }
        }
        return ,$m
    }
    $cellsObj = [PSCustomObject]@{ _parent = $obj }
    $cellsObj | Add-Member -MemberType ScriptMethod -Name Item -Value {
        param($ri, $ci)
        return [PSCustomObject]@{ Text = "FMT_R$($this._parent.Row + $ri - 1)C$($this._parent.Column + $ci - 1)" }
    }
    $obj | Add-Member -MemberType NoteProperty -Name Cells -Value $cellsObj
    return $obj
}

$script:MockF2Fail = $false
$giantUsed = [PSCustomObject]@{
    Row     = 1
    Column  = 1
    Rows    = [PSCustomObject]@{ Count = 1048576 }
    Columns = [PSCustomObject]@{ Count = 50 }
    Areas   = [PSCustomObject]@{ Count = 1 }
}
$giantUsed | Add-Member -MemberType ScriptProperty -Name Value2 -Value { throw "OOM_FULL_RANGE_READ" }
$giantUsed | Add-Member -MemberType ScriptMethod -Name Value -Value { param($a=10) throw "OOM_FULL_RANGE_READ" }
$giantUsed | Add-Member -MemberType ScriptMethod -Name Address -Value { param($a=$false,$b=$false) return "A1:AX1048576" }
$giantCells = [PSCustomObject]@{}
$giantCells | Add-Member -MemberType ScriptMethod -Name Item -Value {
    param($ri, $ci)
    $anchor = [PSCustomObject]@{ _r = [int]$ri; _c = [int]$ci }
    $anchor | Add-Member -MemberType ScriptMethod -Name Resize -Value {
        param($rc, $cc)
        $script:SliceCalls.Add("$($this._r),$($this._c),${rc}x${cc}")
        return New-MockSlice $this._r $this._c $rc $cc $script:MockF2Fail
    }
    return $anchor
}
$giantUsed | Add-Member -MemberType NoteProperty -Name Cells -Value $giantCells

# Realistic cell-visibility mock helper: a cell is visible IFF BOTH its row AND its column are not hidden!
$script:HiddenRows = @{}
$script:HiddenCols = @{}
$script:ForceManyAreas = $false

function New-VisRange([int]$r0, [int]$c0, [int]$rc, [int]$cc, [string]$addr) {
    $rowsObj = [PSCustomObject]@{ Count = $rc; _r0 = $r0 }
    $rowsObj | Add-Member -MemberType ScriptMethod -Name Item -Value {
        param($idx)
        return [PSCustomObject]@{ Hidden = [bool]$script:HiddenRows.ContainsKey($this._r0 + [int]$idx - 1) }
    }
    $colsObj = [PSCustomObject]@{ Count = $cc; _c0 = $c0 }
    $colsObj | Add-Member -MemberType ScriptMethod -Name Item -Value {
        param($idx)
        return [PSCustomObject]@{ Hidden = [bool]$script:HiddenCols.ContainsKey($this._c0 + [int]$idx - 1) }
    }
    $obj = [PSCustomObject]@{ Row = $r0; Column = $c0; Rows = $rowsObj; Columns = $colsObj; Areas = [PSCustomObject]@{ Count = 1 }; _addr = $addr }
    $obj | Add-Member -MemberType ScriptMethod -Name Address -Value { param($a=$false,$b=$false) return $this._addr }
    $obj | Add-Member -MemberType ScriptMethod -Name Resize -Value { param($nr,$nc) throw "MUST_NOT_CALL_SPECIALCELLS_ON_1ROW" }
    return $obj
}

$visUsed = New-VisRange 1 1 4 3 "A1:C4"
$oneRowHidden = New-VisRange 5 1 1 1 "A5"
$manyAreasRng = New-VisRange 1 1 5000 2 "A1:B5000"

$mockSh = [PSCustomObject]@{ Name = "BigData"; UsedRange = $giantUsed }
$mockSh | Add-Member -MemberType ScriptMethod -Name Range -Value {
    param($addr)
    if ($addr -eq "A1:C4") { return $visUsed }
    if ($addr -eq "A5") { return $oneRowHidden }
    if ($addr -eq "A1:B5000") { return $manyAreasRng }
    return $giantUsed
}
$shCells = [PSCustomObject]@{}
$shCells | Add-Member -MemberType ScriptMethod -Name Item -Value {
    param($ri, $ci)
    $anchor = [PSCustomObject]@{ _r = [int]$ri; _c = [int]$ci }
    $anchor | Add-Member -MemberType ScriptMethod -Name Resize -Value {
        param($rc, $cc)
        $sl = [PSCustomObject]@{ Row = $this._r; Column = $this._c; _rc = [int]$rc; _cc = [int]$cc }
        $sl | Add-Member -MemberType ScriptMethod -Name SpecialCells -Value {
            param($t)
            if ($script:ForceManyAreas -and $this._cc -eq 1) {
                $areas = New-Object System.Collections.Generic.List[object]
                for ($k = 1; $k -le 2005; $k++) {
                    $areas.Add([PSCustomObject]@{ Row = ($k * 2 - 1); Rows = [PSCustomObject]@{ Count = 1 } })
                }
                return [PSCustomObject]@{ Areas = $areas.ToArray() }
            }
            if ($this._cc -eq 1) {
                # Single-column probe along Column=$($this.Column): throws if probe col is hidden or no visible rows!
                if ($script:HiddenCols.ContainsKey($this.Column)) { throw "COM 0x800A03EC No cells were found (probe col hidden)" }
                $areas = New-Object System.Collections.Generic.List[object]
                $runStart = 0; $runCnt = 0
                for ($dr = 0; $dr -lt $this._rc; $dr++) {
                    $rr = $this.Row + $dr
                    if (-not $script:HiddenRows.ContainsKey($rr)) {
                        if ($runStart -eq 0) { $runStart = $rr; $runCnt = 1 } else { $runCnt++ }
                    } else {
                        if ($runStart -gt 0) { $areas.Add([PSCustomObject]@{ Row = $runStart; Rows = [PSCustomObject]@{ Count = $runCnt } }); $runStart = 0; $runCnt = 0 }
                    }
                }
                if ($runStart -gt 0) { $areas.Add([PSCustomObject]@{ Row = $runStart; Rows = [PSCustomObject]@{ Count = $runCnt } }) }
                if ($areas.Count -eq 0) { throw "COM 0x800A03EC No cells were found" }
                return [PSCustomObject]@{ Areas = $areas.ToArray() }
            }
            if ($this._rc -eq 1) {
                # Single-row probe along Row=$($this.Row): throws if probe row is hidden or no visible cols!
                if ($script:HiddenRows.ContainsKey($this.Row)) { throw "COM 0x800A03EC No cells were found (probe row hidden)" }
                $areas = New-Object System.Collections.Generic.List[object]
                $runStart = 0; $runCnt = 0
                for ($dc = 0; $dc -lt $this._cc; $dc++) {
                    $cc2 = $this.Column + $dc
                    if (-not $script:HiddenCols.ContainsKey($cc2)) {
                        if ($runStart -eq 0) { $runStart = $cc2; $runCnt = 1 } else { $runCnt++ }
                    } else {
                        if ($runStart -gt 0) { $areas.Add([PSCustomObject]@{ Column = $runStart; Columns = [PSCustomObject]@{ Count = $runCnt } }); $runStart = 0; $runCnt = 0 }
                    }
                }
                if ($runStart -gt 0) { $areas.Add([PSCustomObject]@{ Column = $runStart; Columns = [PSCustomObject]@{ Count = $runCnt } }) }
                if ($areas.Count -eq 0) { throw "COM 0x800A03EC No cells were found" }
                return [PSCustomObject]@{ Areas = $areas.ToArray() }
            }
            throw "Unexpected SpecialCells shape"
        }
        $sl | Add-Member -MemberType ScriptMethod -Name Value -Value {
            param($a=10)
            if ($this._rc -eq 1 -and $this._cc -eq 1) { return "CELL_R$($this.Row)C$($this.Column)" }
            $m = New-Object 'object[,]' $this._rc, $this._cc
            for ($r = 0; $r -lt $this._rc; $r++) {
                for ($c = 0; $c -lt $this._cc; $c++) { $m[$r, $c] = "CELL_R$($this.Row + $r)C$($this.Column + $c)" }
            }
            return ,$m
        }
        $sl | Add-Member -MemberType ScriptProperty -Name Formula2 -Value {
            if ($this._rc -eq 1 -and $this._cc -eq 1) { return "=F_R$($this.Row)C$($this.Column)" }
            $m = New-Object 'object[,]' $this._rc, $this._cc
            for ($r = 0; $r -lt $this._rc; $r++) {
                for ($c = 0; $c -lt $this._cc; $c++) { $m[$r, $c] = "=F_R$($this.Row + $r)C$($this.Column + $c)" }
            }
            return ,$m
        }
        return $sl
    }
    return $anchor
}
$mockSh | Add-Member -MemberType NoteProperty -Name Cells -Value $shCells

$mockWb = [PSCustomObject]@{ Name = "Huge.xlsx"; FullName = "C:\Huge.xlsx"; Saved = $true; ActiveSheet = $mockSh; Worksheets = @($mockSh) }
function Acquire-ExcelWorkbook($p, [bool]$ReadOnlyOpen) {
    return [ordered]@{ ok = $true; app = $null; wb = $mockWb; launched_app = $false; opened_doc = $false; is_wps = $false }
}
function Cleanup-OfficeSession($ctx, [bool]$KeepOpen) {}

$rTyped = Handle-Excel "excel_read" @{ start_row = 500; max_rows = 2; max_cols = 3; value_mode = "typed"; include_formulas = $true }
$script:MockF2Fail = $true
$rRaw   = Handle-Excel "excel_read" @{ start_row = 1048576; max_rows = 5; max_cols = 3; value_mode = "raw"; include_formulas = $true }
$rFmt   = Handle-Excel "excel_read" @{ start_row = 1; max_rows = 2; max_cols = 2; value_mode = "formatted" }
$rPast  = Handle-Excel "excel_read" @{ start_row = 1048577; max_rows = 5; max_cols = 3 }

# Case A: Row 2 & Col 2 hidden
$script:HiddenRows = @{ 2 = $true }; $script:HiddenCols = @{ 2 = $true }
$rVis = Handle-Excel "excel_read" @{ range = "A1:C4"; visible_only = $true }

# Case B (Blocker #1): Row 1 hidden AND Col 1 hidden -> MUST still read Rows 2..4 x Cols B..C + pagination + formulas!
$script:HiddenRows = @{ 1 = $true }; $script:HiddenCols = @{ 1 = $true }
$rVisR1C1 = Handle-Excel "excel_read" @{ range = "A1:C4"; visible_only = $true }
$rVisPage = Handle-Excel "excel_read" @{ range = "A1:C4"; visible_only = $true; start_row = 2; max_rows = 1; include_formulas = $true }

# Case C (Blocker #1): Only Row 1 hidden
$script:HiddenRows = @{ 1 = $true }; $script:HiddenCols = @{}
$rVisR1 = Handle-Excel "excel_read" @{ range = "A1:C4"; visible_only = $true }

# Case D: All columns hidden -> MUST return rows=0 and NO next_start_row (Major #2)!
$script:HiddenRows = @{}; $script:HiddenCols = @{ 1 = $true; 2 = $true; 3 = $true }
$rVisAllColHid = Handle-Excel "excel_read" @{ range = "A1:C4"; visible_only = $true }

# Case E (Major #2): >2000 areas cap reached at end of cap -> truncated=true, area_cap_reached=true, NO infinite next_start_row!
$script:HiddenRows = @{}; $script:HiddenCols = @{}; $script:ForceManyAreas = $true
$rVisCapEnd = Handle-Excel "excel_read" @{ range = "A1:B5000"; visible_only = $true; start_row = 2000; max_rows = 5 }
$rVisCapPast = Handle-Excel "excel_read" @{ range = "A1:B5000"; visible_only = $true; start_row = 2001; max_rows = 5 }
$script:ForceManyAreas = $false

# Case F: Single-row hidden range (must NOT call SpecialCells)
$script:HiddenRows = @{ 5 = $true }; $script:HiddenCols = @{}
$rVis1 = Handle-Excel "excel_read" @{ range = "A5"; visible_only = $true }

$out = [ordered]@{
    cv            = $cv
    slice_calls   = $script:SliceCalls.ToArray()
    typed         = $rTyped
    raw           = $rRaw
    fmt           = $rFmt
    past          = $rPast
    vis           = $rVis
    vis_r1c1      = $rVisR1C1
    vis_page      = $rVisPage
    vis_r1        = $rVisR1
    vis_allcolhid = $rVisAllColHid
    vis_cap_end   = $rVisCapEnd
    vis_cap_past  = $rVisCapPast
    vis1          = $rVis1
}
Write-Output ($out | ConvertTo-Json -Depth 12 -Compress)
"""
        data = self._run_ps_harness(ps_body)
        cv = data["cv"]
        self.assertEqual(cv["na"], "#N/A")
        self.assertEqual(cv["div0"], "#DIV/0!")
        self.assertEqual(cv["ref"], "#REF!")
        self.assertEqual(cv["value"], "#VALUE!")
        self.assertEqual(cv["name"], "#NAME?")
        self.assertEqual(cv["num"], "#NUM!")
        self.assertEqual(cv["null_err"], "#NULL!")
        self.assertEqual(cv["spill"], "#SPILL!")
        self.assertEqual(cv["calc"], "#CALC!")
        self.assertEqual(cv["real_dbl"], -2146826246)
        self.assertEqual(cv["date_mid"], "2025-01-01")
        self.assertEqual(cv["date_ts"], "2025-01-01 14:30:05")
        self.assertEqual(cv["dec_val"], 123.45)

        # Pre-slicing verified on 1,048,576-row UsedRange
        self.assertEqual(data["slice_calls"], ["500,1,2x3", "1048576,1,1x3", "1,1,2x2"])
        rt = data["typed"]
        self.assertTrue(rt["ok"])
        self.assertEqual(rt["address"], "A500:C501")
        self.assertEqual(rt["source_address"], "A1:AX1048576")
        self.assertEqual(rt["next_start_row"], 502)
        self.assertEqual(rt["total_rows"], 1048576)
        self.assertEqual(rt["values"][0], ["R500", "2025-06-01", "#N/A"])
        self.assertEqual(rt["formulas"][0][0], "=UNIQUE(A1:A5)")

        rr = data["raw"]
        self.assertEqual(rr["values"][0], ["R1048576", 45809, "#DIV/0!"])
        self.assertEqual(rr["formulas"][0][0], "=SUM(A1:A5)")  # Formula2 fallback to Formula
        self.assertNotIn("next_start_row", rr)  # reached final row, only cols truncated
        self.assertTrue(rr["truncated"])

        rf = data["fmt"]
        self.assertEqual(rf["values"], [["FMT_R1C1", "FMT_R1C2"], ["FMT_R2C1", "FMT_R2C2"]])

        self.assertEqual(data["past"]["rows"], 0)
        self.assertEqual(data["past"]["values"], [])

        rv = data["vis"]
        self.assertTrue(rv["ok"])
        self.assertEqual(rv["row_numbers"], [1, 3, 4])
        self.assertEqual(rv["total_visible_rows"], 3)
        self.assertEqual(rv["values"], [["CELL_R1C1", "CELL_R1C3"], ["CELL_R3C1", "CELL_R3C3"], ["CELL_R4C1", "CELL_R4C3"]])

        # Blocker #1 regressions: hidden Row 1 + hidden Col 1, hidden Row 1 only, plus visible_only pagination + formulas
        rv_rc = data["vis_r1c1"]
        self.assertEqual(rv_rc["row_numbers"], [2, 3, 4])
        self.assertEqual(rv_rc["values"], [["CELL_R2C2", "CELL_R2C3"], ["CELL_R3C2", "CELL_R3C3"], ["CELL_R4C2", "CELL_R4C3"]])
        self.assertNotIn("next_start_row", rv_rc)

        rv_pg = data["vis_page"]
        self.assertEqual(rv_pg["row_numbers"], [3])
        self.assertEqual(rv_pg["values"], [["CELL_R3C2", "CELL_R3C3"]])
        self.assertEqual(rv_pg["formulas"], [["=F_R3C2", "=F_R3C3"]])
        self.assertEqual(rv_pg["next_start_row"], 3)

        rv_r1 = data["vis_r1"]
        self.assertEqual(rv_r1["row_numbers"], [2, 3, 4])
        self.assertEqual(rv_r1["cols"], 3)

        # Major #2 regressions: all cols hidden & >2000 area cap NEVER emit looping next_start_row!
        rv_ach = data["vis_allcolhid"]
        self.assertEqual(rv_ach["rows"], 0)
        self.assertEqual(rv_ach["values"], [])
        self.assertNotIn("next_start_row", rv_ach)

        rv_ce = data["vis_cap_end"]
        self.assertTrue(rv_ce["truncated"])
        self.assertTrue(rv_ce.get("area_cap_reached"))
        self.assertNotIn("next_start_row", rv_ce)

        rv_cp = data["vis_cap_past"]
        self.assertEqual(rv_cp["rows"], 0)
        self.assertTrue(rv_cp["truncated"])
        self.assertNotIn("next_start_row", rv_cp)

        rv1 = data["vis1"]
        self.assertTrue(rv1["ok"])
        self.assertEqual(rv1["rows"], 0)
        self.assertEqual(rv1["total_visible_rows"], 0)
        self.assertNotIn("next_start_row", rv1)

    def test_office_r3_ps_exact_path_protected_view_word_merged_and_ppt_blindspots(self):
        dir_a = Path(self._tmp_dir.name) / "dirA"
        dir_b = Path(self._tmp_dir.name) / "dirB"
        dir_a.mkdir()
        dir_b.mkdir()
        (dir_a / "report.docx").write_text("A", encoding="utf-8")
        (dir_b / "report.docx").write_text("B", encoding="utf-8")
        (dir_a / "report.xlsx").write_text("A", encoding="utf-8")
        (dir_b / "report.xlsx").write_text("B", encoding="utf-8")
        (dir_a / "deck.pptx").write_text("A", encoding="utf-8")
        (dir_b / "deck.pptx").write_text("B", encoding="utf-8")

        ps_body = f"""
$pathA_wd = '{str(dir_a / "report.docx")}'
$pathB_wd = '{str(dir_b / "report.docx")}'
$pathA_ex = '{str(dir_a / "report.xlsx")}'
$pathB_ex = '{str(dir_b / "report.xlsx")}'
$pathA_pp = '{str(dir_a / "deck.pptx")}'
$pathB_pp = '{str(dir_b / "deck.pptx")}'

# --- 1. Exact full-path match + Protected View coexistence (Word & PPT & Excel) ---
function Get-AvailableOfficeProgId([string[]]$ProgIds) {{ return [ordered]@{{ prog_id = $ProgIds[0]; is_wps = $false }} }}

$pvWin = [PSCustomObject]@{{ Caption = "Download.xlsx - Protected View"; SourceName = "Download.xlsx"; SourcePath = "C:\\Downloads" }}
$pvColl = [PSCustomObject]@{{ Count = 1; _item = $pvWin }}
$pvColl | Add-Member -MemberType ScriptMethod -Name Item -Value {{ param($i) return $this._item }}

$wdOpened = New-Object System.Collections.Generic.List[string]
$docA = [PSCustomObject]@{{ Name = "report.docx"; FullName = $pathA_wd }}
$wdDocs = New-Object System.Collections.ArrayList
[void]$wdDocs.Add($docA)
$wdDocs | Add-Member -MemberType ScriptMethod -Name Open -Value {{
    param($p, $ro1=$false, $ro2=$true)
    $wdOpened.Add([string]$p)
    return [PSCustomObject]@{{ Name = "report.docx"; FullName = [string]$p }}
}}
$mockWdApp = [PSCustomObject]@{{ Documents = $wdDocs; ProtectedViewWindows = $pvColl; ActiveDocument = $docA }}

$ppOpened = New-Object System.Collections.Generic.List[string]
$presA = [PSCustomObject]@{{ Name = "deck.pptx"; FullName = $pathA_pp }}
$ppPres = New-Object System.Collections.ArrayList
[void]$ppPres.Add($presA)
$ppPres | Add-Member -MemberType ScriptMethod -Name Open -Value {{
    param($p, $ro=-1, $u=0, $w=0)
    $ppOpened.Add([string]$p)
    return [PSCustomObject]@{{ Name = "deck.pptx"; FullName = [string]$p }}
}}
$mockPpApp = [PSCustomObject]@{{ Presentations = $ppPres; ProtectedViewWindows = $pvColl; ActivePresentation = $presA }}

$wbNormal = [PSCustomObject]@{{ Name = "Book1.xlsx"; FullName = "C:\\Work\\Book1.xlsx" }}
$wbDirA = [PSCustomObject]@{{ Name = "report.xlsx"; FullName = $pathA_ex }}
$exWbs = New-Object System.Collections.ArrayList
[void]$exWbs.Add($wbNormal)
[void]$exWbs.Add($wbDirA)
$exWbs | Add-Member -MemberType ScriptMethod -Name Open -Value {{ param($p,$u=0,$ro=$true) throw "MUST_NOT_OPEN_SAME_NAME_IN_EXISTING_INSTANCE" }}
$mockExApp = [PSCustomObject]@{{ Workbooks = $exWbs; ProtectedViewWindows = $pvColl; ActiveWorkbook = $wbNormal }}

$script:IsolatedLaunched = 0
$script:IsolatedOpened = New-Object System.Collections.Generic.List[string]
$script:IsolatedQuitCount = 0
$script:FailIsolatedOpen = $false
function New-OfficeComApp([string]$ProgId) {{
    $script:IsolatedLaunched++
    $isoWbs = New-Object System.Collections.ArrayList
    Add-Member -InputObject $isoWbs -MemberType ScriptMethod -Name Open -Value {{
        param($p, $u=0, $ro=$true)
        if ($script:FailIsolatedOpen) {{ throw "Corrupt file simulated" }}
        $script:IsolatedOpened.Add([string]$p)
        return [PSCustomObject]@{{ Name = "report.xlsx"; FullName = [string]$p }}
    }}
    $isoApp = [PSCustomObject]@{{ Visible = $false; DisplayAlerts = $false; Workbooks = $isoWbs; ProtectedViewWindows = [PSCustomObject]@{{ Count = 0 }} }}
    $isoApp | Add-Member -MemberType ScriptMethod -Name Quit -Value {{ $script:IsolatedQuitCount++ }}
    return $isoApp
}}

function Get-ActiveOfficeApp([string[]]$ProgIds) {{
    if ($ProgIds[0] -eq "Word.Application") {{ return [ordered]@{{ app = $mockWdApp; prog_id = "Word.Application"; is_wps = $false }} }}
    if ($ProgIds[0] -eq "PowerPoint.Application") {{ return [ordered]@{{ app = $mockPpApp; prog_id = "PowerPoint.Application"; is_wps = $false }} }}
    return [ordered]@{{ app = $mockExApp; prog_id = "Excel.Application"; is_wps = $false }}
}}

$acqWdB = Acquire-WordDocument @{{ file_path = $pathB_wd }} $true
$acqPpB = Acquire-PptPresentation @{{ file_path = $pathB_pp }} $true
$acqExB = Acquire-ExcelWorkbook @{{ file_path = $pathB_ex }} $true
$acqExPv = Acquire-ExcelWorkbook @{{ workbook = "Download" }} $true
# Verify .Open() failure after New-OfficeComApp cleanly calls Quit() even with visible=$true!
$script:FailIsolatedOpen = $true
$openFailCaught = $false
try {{ $null = Acquire-ExcelWorkbook @{{ file_path = $pathB_ex; visible = $true }} $true }} catch {{ $openFailCaught = $true }}
$script:FailIsolatedOpen = $false

# Verify missing file_path returns FILE_NOT_FOUND BEFORE launching Office COM (0 extra New-OfficeComApp calls!)
$beforeMissingLaunch = $script:IsolatedLaunched
$missingRes = Acquire-ExcelWorkbook @{{ file_path = "C:\\NoSuchFolder_wgui_g21\\missing.xlsx" }} $true
$missingLaunches = $script:IsolatedLaunched - $beforeMissingLaunch

# Verify Normalize-OfficeFullPath keeps bare unsaved names unexpanded and handles UNC paths cleanly
$normBare = Normalize-OfficeFullPath "Book1"
$normUnc  = Normalize-OfficeFullPath "\\\\server\\share\\dir\\..\\report.xlsx"

# Verify Acquire-WordDocument open-failure calls Quit([ref]$noSave) (NOT bare positional 0 which fails on real Word PIA!)
$script:WdQuitRefUsed = $false
$script:WdQuitBadArg = $false
$script:ForceWordCold = $true
function Get-ActiveOfficeApp([string[]]$ProgIds) {{
    if ($script:ForceWordCold -and $ProgIds[0] -eq "Word.Application") {{ return $null }}
    if ($ProgIds[0] -eq "Word.Application") {{ return [ordered]@{{ app = $mockWdApp; prog_id = "Word.Application"; is_wps = $false }} }}
    if ($ProgIds[0] -eq "PowerPoint.Application") {{ return [ordered]@{{ app = $mockPpApp; prog_id = "PowerPoint.Application"; is_wps = $false }} }}
    return [ordered]@{{ app = $mockExApp; prog_id = "Excel.Application"; is_wps = $false }}
}}
function New-OfficeComApp([string]$ProgId) {{
    $wdFailDocs = New-Object System.Collections.ArrayList
    Add-Member -InputObject $wdFailDocs -MemberType ScriptMethod -Name Open -Value {{ param($p,$a=$false,$b=$true) throw "Corrupt docx simulated" }}
    $wdFailApp = [PSCustomObject]@{{ Visible = $false; DisplayAlerts = 0; Documents = $wdFailDocs; ProtectedViewWindows = [PSCustomObject]@{{ Count = 0 }} }}
    Add-Member -InputObject $wdFailApp -MemberType ScriptMethod -Name Quit -Value {{
        param($saveChanges = $null)
        if ($saveChanges -is [System.Management.Automation.PSReference]) {{ $script:WdQuitRefUsed = $true }}
        elseif ($null -ne $saveChanges) {{ $script:WdQuitBadArg = $true; throw "NonRefArgumentToRefParameterMsg" }}
    }}
    return $wdFailApp
}}
$wdFailCaught = $false
try {{ $null = Acquire-WordDocument @{{ file_path = $pathB_wd; visible = $true }} $true }} catch {{ $wdFailCaught = $true }}
$script:ForceWordCold = $false

# --- 2. Word: foreach (no .Item($i)!), start_paragraph, outline_level, merged-cell Range.Cells ---
function New-MockPara([string]$t, [int]$ol, [bool]$inTbl = $false) {{
    $rng = [PSCustomObject]@{{ Text = $t; _inTbl = $inTbl }}
    $rng | Add-Member -MemberType ScriptMethod -Name Information -Value {{ param($code) return $this._inTbl }}
    return [PSCustomObject]@{{ Range = $rng; Style = [PSCustomObject]@{{ NameLocal = "Style_$ol" }}; OutlineLevel = $ol }}
}}
$parasList = New-Object System.Collections.ArrayList
[void]$parasList.Add((New-MockPara "Heading One`r" 1 $false))
[void]$parasList.Add((New-MockPara "Body Para 2`r" 10 $false))
[void]$parasList.Add((New-MockPara "Body Para 3`r" 10 $false))
[void]$parasList.Add((New-MockPara "InTableCell`r" 10 $true))
# Poison .Item($i) so we prove foreach is used instead of O(N^2) Paragraphs.Item($i)!
$parasList | Add-Member -MemberType ScriptMethod -Name Item -Value {{ param($idx) throw "FORBIDDEN_O_N2_ITEM_ACCESS" }}

$tblCells = @(
    [PSCustomObject]@{{ RowIndex = 1; ColumnIndex = 1; NestingLevel = 1; Range = [PSCustomObject]@{{ Text = "H1`r`a" }} }},
    [PSCustomObject]@{{ RowIndex = 1; ColumnIndex = 2; NestingLevel = 1; Range = [PSCustomObject]@{{ Text = "H2`r`a" }} }},
    [PSCustomObject]@{{ RowIndex = 1; ColumnIndex = 3; NestingLevel = 1; Range = [PSCustomObject]@{{ Text = "H3`r`a" }} }},
    [PSCustomObject]@{{ RowIndex = 2; ColumnIndex = 1; NestingLevel = 1; Range = [PSCustomObject]@{{ Text = "Vert`r`a" }} }},
    [PSCustomObject]@{{ RowIndex = 2; ColumnIndex = 2; NestingLevel = 1; Range = [PSCustomObject]@{{ Text = "B2`r`a" }} }},
    [PSCustomObject]@{{ RowIndex = 2; ColumnIndex = 3; NestingLevel = 1; Range = [PSCustomObject]@{{ Text = "C2`r`a" }} }},
    [PSCustomObject]@{{ RowIndex = 3; ColumnIndex = 2; NestingLevel = 1; Range = [PSCustomObject]@{{ Text = "Horiz`r`a" }} }},
    [PSCustomObject]@{{ RowIndex = 1; ColumnIndex = 1; NestingLevel = 2; Range = [PSCustomObject]@{{ Text = "NestedIgnored`r`a" }} }}
)
$mergedTbl = [PSCustomObject]@{{ Uniform = $false; NestingLevel = 1; Range = [PSCustomObject]@{{ Cells = $tblCells }} }}
$mergedTbl | Add-Member -MemberType ScriptProperty -Name Rows -Value {{ throw "COM 5991 vertically merged cells" }}
$mergedTbl | Add-Member -MemberType ScriptProperty -Name Columns -Value {{ throw "COM 5992 mixed cell widths" }}

$mockWordDoc = [PSCustomObject]@{{ Name = "Merged.docx"; FullName = "C:\\Merged.docx"; Saved = $true; Paragraphs = $parasList; Tables = @($mergedTbl) }}
function Acquire-WordDocument($p, [bool]$ReadOnlyOpen) {{
    return [ordered]@{{ ok = $true; app = $null; doc = $mockWordDoc; launched_app = $false; opened_doc = $false; is_wps = $false }}
}}
function Cleanup-OfficeSession($ctx, [bool]$KeepOpen) {{}}

$wdPage1 = Handle-Word "word_read" @{{ start_paragraph = 1; max_paragraphs = 2; include_tables = $true }}
$wdPage2 = Handle-Word "word_read" @{{ start_paragraph = 3; max_paragraphs = 2; include_tables = $true }}

# --- 3. PowerPoint: recursive msoGroup, Table, SmartArt, Chart, non-text shape, hidden, pagination ---
function New-MockPptTextShape([string]$name, [int]$type, [string]$txt, [bool]$useTf2 = $false) {{
    if ($useTf2) {{
        # Real PowerPoint.Shape has NO HasTextFrame2 property — only TextFrame2.HasText!
        return [PSCustomObject]@{{ Name = $name; Type = $type; HasTextFrame = 0; TextFrame2 = [PSCustomObject]@{{ HasText = -1; TextRange = [PSCustomObject]@{{ Text = $txt }} }}; HasTable = 0; HasSmartArt = 0; HasChart = 0; AlternativeText = "" }}
    }}
    return [PSCustomObject]@{{ Name = $name; Type = $type; HasTextFrame = -1; TextFrame = [PSCustomObject]@{{ HasText = -1; TextRange = [PSCustomObject]@{{ Text = $txt }} }}; HasTable = 0; HasSmartArt = 0; HasChart = 0; AlternativeText = "" }}
}}
$innerChild = New-MockPptTextShape "DeepText" 17 "Nested Level 2" $true
$innerGrp = [PSCustomObject]@{{ Name = "InnerGroup"; Type = 6; GroupItems = @($innerChild); AlternativeText = "" }}
$outerChild = New-MockPptTextShape "BoxA" 17 "Group Level 1" $false
$outerGrp = [PSCustomObject]@{{ Name = "OuterGroup"; Type = 6; GroupItems = @($outerChild, $innerGrp); AlternativeText = "" }}

$pptTblObj = [PSCustomObject]@{{ Rows = [PSCustomObject]@{{ Count = 2 }}; Columns = [PSCustomObject]@{{ Count = 2 }} }}
$pptTblObj | Add-Member -MemberType ScriptMethod -Name Cell -Value {{
    param($r, $c)
    return [PSCustomObject]@{{ Shape = (New-MockPptTextShape "C$r$c" 17 "T${{r}}_${{c}}" $false) }}
}}
$pptTblSh = [PSCustomObject]@{{ Name = "SlideTable"; Type = 19; HasTextFrame = 0; HasTable = -1; Table = $pptTblObj; HasSmartArt = 0; HasChart = 0; AlternativeText = "" }}

$saNodes = @(
    [PSCustomObject]@{{ Level = 1; TextFrame2 = [PSCustomObject]@{{ TextRange = [PSCustomObject]@{{ Text = "Phase 1" }} }} }},
    [PSCustomObject]@{{ Level = 2; TextFrame2 = [PSCustomObject]@{{ TextRange = [PSCustomObject]@{{ Text = "Subtask A" }} }} }}
)
$saSh = [PSCustomObject]@{{ Name = "RoadmapSA"; Type = 24; HasTextFrame = 0; HasTable = 0; HasSmartArt = -1; SmartArt = [PSCustomObject]@{{ Layout = [PSCustomObject]@{{ Name = "Process" }}; AllNodes = $saNodes }}; HasChart = 0; AlternativeText = "" }}

$ser1 = [PSCustomObject]@{{ Name = "Revenue"; Values = @([double]10, [double]25); XValues = @("Q1", "Q2") }}
$serColl = [PSCustomObject]@{{ Count = 1; _s = $ser1 }}
$serColl | Add-Member -MemberType ScriptMethod -Name Item -Value {{ param($k) return $this._s }}
$chObj = [PSCustomObject]@{{ HasTitle = $true; ChartTitle = [PSCustomObject]@{{ Text = "Annual Growth" }}; ChartType = 51 }}
$chObj | Add-Member -MemberType ScriptMethod -Name SeriesCollection -Value {{ return $serColl }}
$chSh = [PSCustomObject]@{{ Name = "RevChart"; Type = 3; HasTextFrame = 0; HasTable = 0; HasSmartArt = 0; HasChart = -1; Chart = $chObj; AlternativeText = "" }}

$picSh = [PSCustomObject]@{{ Name = "LogoPic"; Type = 13; HasTextFrame = 0; HasTable = 0; HasSmartArt = 0; HasChart = 0; AlternativeText = "Company Logo" }}
$emptyPh = [PSCustomObject]@{{ Name = "EmptyPH"; Type = 14; HasTextFrame = -1; TextFrame = [PSCustomObject]@{{ HasText = 0 }}; HasTable = 0; HasSmartArt = 0; HasChart = 0; AlternativeText = "" }}
$titleSh = New-MockPptTextShape "Title 1" 14 "Exec Summary" $false

$s1ShapesList = @($titleSh, $outerGrp, $pptTblSh, $saSh, $chSh, $picSh, $emptyPh)
$s1Shapes = [PSCustomObject]@{{ Count = $s1ShapesList.Count; HasTitle = -1; Title = $titleSh; _arr = $s1ShapesList }}
$s1Shapes | Add-Member -MemberType ScriptMethod -Name Item -Value {{ param($k) return $this._arr[$k - 1] }}
$slide1 = [PSCustomObject]@{{ Shapes = $s1Shapes; CustomLayout = [PSCustomObject]@{{ Name = "TitleAndContent" }}; SlideShowTransition = [PSCustomObject]@{{ Hidden = 0 }}; NotesPage = $null }}

$s2Title = New-MockPptTextShape "Title 2" 14 "Hidden Backup" $false
$s2Shapes = [PSCustomObject]@{{ Count = 1; HasTitle = -1; Title = $s2Title; _arr = @($s2Title) }}
$s2Shapes | Add-Member -MemberType ScriptMethod -Name Item -Value {{ param($k) return $this._arr[$k - 1] }}
$slide2 = [PSCustomObject]@{{ Shapes = $s2Shapes; CustomLayout = [PSCustomObject]@{{ Name = "Blank" }}; SlideShowTransition = [PSCustomObject]@{{ Hidden = -1 }}; NotesPage = $null }}

$s3Title = New-MockPptTextShape "Title 3" 14 "Appendix" $false
$s3Shapes = [PSCustomObject]@{{ Count = 1; HasTitle = -1; Title = $s3Title; _arr = @($s3Title) }}
$s3Shapes | Add-Member -MemberType ScriptMethod -Name Item -Value {{ param($k) return $this._arr[$k - 1] }}
$slide3 = [PSCustomObject]@{{ Shapes = $s3Shapes; CustomLayout = [PSCustomObject]@{{ Name = "Blank" }}; SlideShowTransition = [PSCustomObject]@{{ Hidden = 0 }}; NotesPage = $null }}

$slidesColl = [PSCustomObject]@{{ Count = 3; _arr = @($slide1, $slide2, $slide3) }}
$slidesColl | Add-Member -MemberType ScriptMethod -Name Item -Value {{ param($k) return $this._arr[$k - 1] }}
$mockPres = [PSCustomObject]@{{ Name = "Deck.pptx"; FullName = "C:\\Deck.pptx"; Saved = -1; Slides = $slidesColl }}
function Acquire-PptPresentation($p, [bool]$ReadOnlyOpen) {{
    return [ordered]@{{ ok = $true; app = $null; pres = $mockPres; launched_app = $false; opened_doc = $false; is_wps = $false }}
}}

$ppPage1 = Handle-Ppt "ppt_read" @{{ start_slide = 1; max_slides = 2 }}

$res = [ordered]@{{
    wd_opened    = $wdOpened.ToArray()
    wd_acq_path  = [string]$acqWdB.doc.FullName
    pp_opened    = $ppOpened.ToArray()
    pp_acq_path  = [string]$acqPpB.pres.FullName
    ex_iso_cnt   = $script:IsolatedLaunched
    ex_iso_path  = [string]$acqExB.wb.FullName
    ex_iso_flag  = [bool]$acqExB.launched_app
    ex_fail_quit  = $script:IsolatedQuitCount
    ex_fail_ok    = $openFailCaught
    missing_code  = $missingRes.error_code
    missing_spawn = $missingLaunches
    norm_bare     = $normBare
    norm_unc      = $normUnc
    wd_fail_ok    = $wdFailCaught
    wd_quit_ref   = $script:WdQuitRefUsed
    wd_quit_bad   = $script:WdQuitBadArg
    ex_pv         = $acqExPv
    wd_page1     = $wdPage1
    wd_page2     = $wdPage2
    pp_page1     = $ppPage1
}}
Write-Output ($res | ConvertTo-Json -Depth 12 -Compress)
"""
        data = self._run_ps_harness(ps_body)
        # 1. Exact full-path match: dirB opened cleanly, NEVER attached to dirA!
        self.assertEqual(len(data["wd_opened"]), 1)
        self.assertTrue(data["wd_acq_path"].lower().endswith(os.path.join("dirb", "report.docx").lower()))
        self.assertEqual(len(data["pp_opened"]), 1)
        self.assertTrue(data["pp_acq_path"].lower().endswith(os.path.join("dirb", "deck.pptx").lower()))
        # Excel same-name different-path opens in clean isolated instance; failed .Open() cleans up with Quit()
        self.assertTrue(data["ex_iso_flag"])
        self.assertTrue(data["ex_iso_path"].lower().endswith(os.path.join("dirb", "report.xlsx").lower()))
        self.assertEqual(data["ex_iso_cnt"], 2)
        self.assertTrue(data["ex_fail_ok"])
        self.assertEqual(data["ex_fail_quit"], 1)
        # Missing file fails fast without launching Office COM; Normalize-OfficeFullPath preserves bare & UNC paths
        self.assertEqual(data["missing_code"], "FILE_NOT_FOUND")
        self.assertEqual(data["missing_spawn"], 0)
        self.assertEqual(data["norm_bare"], "Book1")
        self.assertEqual(data["norm_unc"], r"\\server\share\report.xlsx")
        # Word open-failure cleanup passes [ref]$noSave (never bare int 0)
        self.assertTrue(data["wd_fail_ok"])
        self.assertTrue(data["wd_quit_ref"])
        self.assertFalse(data["wd_quit_bad"])
        # Protected View coexistence when normal workbook is open
        self.assertFalse(data["ex_pv"]["ok"])
        self.assertEqual(data["ex_pv"]["error_code"], "OFFICE_PROTECTED_VIEW")
        self.assertTrue(data["ex_pv"]["protected_view"])

        # 2. Word foreach + outline_level + pagination + merged table Range.Cells
        wp1 = data["wd_page1"]
        self.assertTrue(wp1["ok"])
        self.assertTrue(wp1["truncated"])
        self.assertEqual(wp1["next_start_paragraph"], 3)
        self.assertEqual([p["outline_level"] for p in wp1["paragraphs"]], [1, 10])
        self.assertEqual(len(wp1["tables"]), 1)
        tbl = wp1["tables"][0]
        self.assertTrue(tbl["has_merged_cells"])
        self.assertEqual(tbl["rows"], 3)
        self.assertEqual(tbl["cols"], 3)
        self.assertEqual(tbl["data"], [["H1", "H2", "H3"], ["Vert", "B2", "C2"], ["", "Horiz", ""]])

        # Page 2 finishes cleanly without false truncation on trailing table paragraph!
        wp2 = data["wd_page2"]
        self.assertTrue(wp2["ok"])
        self.assertFalse(wp2["truncated"])
        self.assertNotIn("next_start_paragraph", wp2)
        self.assertEqual([p["text"] for p in wp2["paragraphs"]], ["Body Para 3"])

        # 3. PowerPoint recursive groups, table, SmartArt, chart, non-text shape, hidden, pagination
        pp = data["pp_page1"]
        self.assertTrue(pp["ok"])
        self.assertEqual(pp["slide_count"], 3)
        self.assertEqual(pp["returned_slides"], 2)
        self.assertTrue(pp["truncated"])
        self.assertEqual(pp["next_start_slide"], 3)

        s1, s2 = pp["slides"][0], pp["slides"][1]
        self.assertEqual(s1["title"], "Exec Summary")
        self.assertEqual(s1["layout"], "TitleAndContent")
        self.assertFalse(s1["hidden"])
        txt_map = {t["text"]: t for t in s1["texts"]}
        self.assertIn("Group Level 1", txt_map)
        self.assertEqual(txt_map["Group Level 1"]["group_path"], "OuterGroup")
        self.assertIn("Nested Level 2", txt_map)
        self.assertEqual(txt_map["Nested Level 2"]["group_path"], "OuterGroup > InnerGroup")
        self.assertEqual(s1["tables"][0]["data"], [["T1_1", "T1_2"], ["T2_1", "T2_2"]])
        self.assertEqual(s1["smartart"][0]["layout"], "Process")
        self.assertEqual(s1["smartart"][0]["nodes"], [{"level": 1, "text": "Phase 1"}, {"level": 2, "text": "Subtask A"}])
        self.assertEqual(s1["charts"][0]["title"], "Annual Growth")
        self.assertEqual(s1["charts"][0]["series"][0], {"name": "Revenue", "values": [10, 25], "x_values": ["Q1", "Q2"]})
        self.assertEqual(len(s1["non_text_shapes"]), 1)  # empty placeholder skipped, LogoPic captured
        self.assertEqual(s1["non_text_shapes"][0]["type_name"], "picture")
        self.assertEqual(s1["non_text_shapes"][0]["alt_text"], "Company Logo")
        self.assertTrue(s2["hidden"])


@contextmanager
def _dom_site(html: str):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(("<!doctype html>" + html).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(2)


class TestBrowserFixtureIsolation(unittest.TestCase):
    def test_profile_is_dedicated_stable_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, LOCALAPPDATA=tmp):
            exe = Path("chrome.exe")
            profile = browser_fixture._profile(exe)
            self.assertEqual(browser_fixture._profile(exe), profile)
            self.assertEqual(profile.parent.parent, Path(tmp))
            (profile / ".test-browser").unlink()
            with self.assertRaises(RuntimeError):
                browser_fixture._profile(exe)

    def test_launch_failure_does_not_create_a_loop(self):
        fixture = browser_fixture.TestBrowser()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, LOCALAPPDATA=tmp), \
                mock.patch.object(browser_fixture, "executable", return_value=Path("chrome.exe")), \
                mock.patch.object(subprocess, "Popen", side_effect=OSError("test")) as launch:
            with self.assertRaises(OSError):
                fixture.start()
            for _ in range(3):
                with self.assertRaises(RuntimeError):
                    fixture.start()
            self.assertEqual(launch.call_count, 1)
            self.assertIsNone(fixture.lock)

    def test_shutdown_retains_lock_until_the_browser_has_stopped(self):
        fixture = browser_fixture.TestBrowser()
        fixture.proc = mock.Mock()
        fixture.proc.poll.return_value = None
        fixture.proc.wait.side_effect = subprocess.TimeoutExpired("test", 4)
        lock = fixture.lock = mock.Mock()
        with self.assertRaises(subprocess.TimeoutExpired):
            fixture.close()
        fixture.proc.terminate.assert_called_once()
        lock.close.assert_not_called()
        fixture.proc.poll.return_value = 0
        fixture.close()
        lock.close.assert_called_once()

    def test_context_cleanup_after_error_and_same_origin_isolation(self):
        fixture = browser_fixture.suite_browser
        with _dom_site("<title>Isolation</title>") as http:
            url = f"http://127.0.0.1:{http}/"
            with self.assertRaisesRegex(ValueError, "intentional"):
                with fixture.page() as first:
                    proc = fixture.proc
                    tab_id = cdp_bridge.navigate(url, port=first)["tab_id"]
                    self.assertTrue(cdp_bridge.eval_js(
                        "localStorage.x='yes'; document.cookie='x=yes'; document.cookie==='x=yes'",
                        port=first, tab_id=tab_id)["value"])
                    with self.assertRaises(RuntimeError), fixture.page():
                        pass
                    extra = cdp_bridge.new_tab(url=url, port=first)
                    self.assertTrue(extra["ok"])
                    self.assertTrue(cdp_bridge.navigate(url, port=first, tab_id=extra["tab"]["id"])["ok"])
                    self.assertTrue(cdp_bridge.eval_js(
                        "localStorage.y='yes'; document.cookie='y=yes'; true",
                        port=first, tab_id=extra["tab"]["id"])["value"])
                    raise ValueError("intentional")
            with fixture.page() as second:
                self.assertEqual(first, second)
                self.assertIs(proc, fixture.proc)
                self.assertNotIn(tab_id, [t["id"] for t in cdp_bridge.list_tabs(port=second)["tabs"]])
                self.assertNotIn(extra["tab"]["id"], [t["id"] for t in cdp_bridge.list_tabs(port=second)["tabs"]])
                isolated = cdp_bridge.list_tabs(port=second)["tabs"][0]["id"]
                self.assertNotEqual(isolated, fixture.anchor["id"])
                another = cdp_bridge.new_tab(url=url, port=second)
                self.assertTrue(another["ok"])
                try:
                    self.assertTrue(cdp_bridge.navigate(url, port=second, tab_id=another["tab"]["id"])["ok"])
                    self.assertTrue(cdp_bridge.eval_js(
                        "localStorage.y===undefined && document.cookie===''",
                        port=second, tab_id=another["tab"]["id"])["value"])
                finally:
                    self.assertTrue(cdp_bridge.close_tab(another["tab"]["id"], port=second)["ok"])
                nav = cdp_bridge.navigate(url, port=second, tab_id=isolated)
                self.assertTrue(nav["ok"], nav)
                self.assertTrue(cdp_bridge.eval_js(
                    "localStorage.x===undefined && document.cookie===''", port=second, tab_id=nav["tab_id"])["value"])


    def test_default_context_self_closed_and_navigated_popup(self):
        fixture = browser_fixture.suite_browser

        def open_default(port, url):
            with cdp_bridge.CDPSession(fixture.ws) as session:
                tid = session.send("Target.createTarget", {"url": "about:blank"})["targetId"]
                def context(identity):
                    return session.send("Target.getTargetInfo", {"targetId": identity})["targetInfo"]["browserContextId"]
                self.assertEqual(context(tid), context(fixture.anchor["id"]))
            self.assertTrue(cdp_bridge.navigate(url, port=port, tab_id=tid)["ok"])
            return tid

        with _dom_site("<title>Close</title>") as a, _dom_site("<title>Next</title>") as b:
            first = f"http://127.0.0.1:{a}/"
            second = f"http://127.0.0.1:{b}/"
            with fixture.page() as port:
                tid = open_default(port, first)
                self.assertTrue(cdp_bridge.eval_js(
                    "localStorage.marker='A'; document.cookie='a=yes'; true", port=port, tab_id=tid)["value"])
                self.assertTrue(cdp_bridge.navigate(second, port=port, tab_id=tid)["ok"])
                self.assertTrue(cdp_bridge.eval_js(
                    "localStorage.marker='B'; true", port=port, tab_id=tid)["value"])
                self.assertTrue(cdp_bridge.close_tab(tid, port=port)["ok"])
            with fixture.page() as port:
                for url in (first, second):
                    tid = open_default(port, url)
                    self.assertTrue(cdp_bridge.eval_js(
                        "localStorage.marker===undefined && document.cookie===''", port=port, tab_id=tid)["value"])


    def test_self_closing_popup_race_does_not_hide_real_close_errors(self):
        fixture = browser_fixture.TestBrowser()
        fixture.anchor = {"id": "idle", "ws_url": "unused"}
        pages = {"idle": "about:blank", "extra": "about:blank"}
        browser = mock.Mock(events=[])

        def send(method, params=None):
            if method == "Target.getTargets":
                return {"targetInfos": [{"targetId": key, "type": "page", "url": value}
                                        for key, value in pages.items()]}
            if method == "Target.closeTarget":
                if disappears:
                    pages.pop(params["targetId"])
                raise RuntimeError("close failed")

        browser.send.side_effect = send
        with mock.patch.object(cdp_bridge, "clear_connections", create=True), mock.patch.object(cdp_bridge, "CDPSession"):
            disappears = False
            with self.assertRaisesRegex(RuntimeError, "close failed"):
                fixture._cleanup(browser, "example")
            disappears = True
            fixture._cleanup(browser, "example")
            self.assertEqual(pages, {"idle": "about:blank"})


class TestBrowserLaunchGuard(unittest.TestCase):
    """All first-run and concurrency cases use simulated launches."""
    switch = "--user-data-dir"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, LOCALAPPDATA=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.chrome = self.root / "chrome.exe"

    def test_browser_discovery_skips_shortcuts_and_command_wrappers(self):
        edge = self.root / "MSEdge.exe"
        edge.touch()
        for name in ("Chrome.lnk", "chrome.cmd", "chrome.bat", "other.exe"):
            wrapper = self.root / name
            wrapper.touch()
            with mock.patch.object(desktop_scope, "launch_executable", side_effect=[wrapper, edge]):
                self.assertEqual(browser_fixture.executable(), edge)

    def test_redirected_test_profile_is_rejected_even_if_marked(self):
        import stat
        browser_fixture._profile(self.chrome)
        redirect = mock.Mock(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with mock.patch.object(Path, "lstat", return_value=redirect):
            with self.assertRaisesRegex(RuntimeError, "unowned browser profile"):
                browser_fixture._profile(self.chrome)

    def test_retries_after_failed_spawn_stop_before_process_creation(self):
        with mock.patch.object(desktop_scope, "launch_executable", return_value=self.chrome), \
                mock.patch.object(desktop_scope, "is_elevated", return_value=False), \
                mock.patch.object(subprocess, "Popen", side_effect=OSError("spawn failed")) as spawn:
            with self.assertRaisesRegex(OSError, "spawn failed"):
                desktop_scope.launch_app("chrome", [f"{self.switch}=first"])
            for i in range(10):
                with self.assertRaises(desktop_scope.BrowserProfileLaunchBlocked):
                    desktop_scope.launch_app("chrome", [f"{self.switch}=retry-{i}"])
            spawn.assert_called_once()

    def test_gate_is_shared_across_browsers_expires_and_preserves_reuse(self):
        guard = desktop_scope._guard_browser_profile
        (self.root / "empty").mkdir()
        ready = self.root / "ready profile"
        ready.mkdir()
        (ready / "Local State").write_text("{}", encoding="utf-8")
        with mock.patch.object(desktop_scope.time, "monotonic", return_value=100) as clock:
            guard(self.chrome, [f"{self.switch}=empty"])
            clock.return_value = 159.99
            edge = self.root / "MsEdge.EXE"
            for option in (self.switch, "-user-data-dir", "/USER-DATA-DIR"):
                with self.assertRaises(desktop_scope.BrowserProfileLaunchBlocked):
                    guard(edge, [f"{option}=fresh"])
            with self.assertRaises(desktop_scope.BrowserProfileLaunchBlocked):
                guard(self.chrome, [self.switch, "fresh"])
            guard(self.chrome, [f"{self.switch}={ready}"])
            guard(self.chrome, ["--new-tab", "https://example.test/"])
            guard(self.chrome, ["--", f"{self.switch}=ignored"])
            guard(self.root / "other.exe", [f"{self.switch}=unrelated"])
            clock.return_value = 160
            guard(edge, [f"{self.switch}=fresh"])

    def test_concurrent_first_run_allows_one_attempt(self):
        from concurrent.futures import ThreadPoolExecutor
        gate = threading.Barrier(8, timeout=10)

        def attempt(i):
            gate.wait()
            try:
                desktop_scope._guard_browser_profile(self.chrome, [f"{self.switch}=empty-{i}"])
            except desktop_scope.BrowserProfileLaunchBlocked:
                return False
            return True

        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(sum(pool.map(attempt, range(8))), 1)

    def test_separate_mcp_processes_share_the_same_reservation(self):
        code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import desktop_scope
try:
    desktop_scope._guard_browser_profile(Path(sys.argv[2]), [sys.argv[3]])
except desktop_scope.BrowserProfileLaunchBlocked:
    print('blocked')
else:
    print('reserved')
"""
        def attempt(directory):
            return subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", code, str(SCRIPTS_DIR),
                 str(self.chrome), f"{self.switch}={directory}"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

        with attempt("one") as first, attempt("two") as second:
            results = []
            for proc in (first, second):
                out, err = proc.communicate(timeout=15)
                self.assertEqual(proc.returncode, 0, err)
                results.append(out.strip())
        self.assertCountEqual(results, ["reserved", "blocked"])

    def test_tool_reports_stop_without_exposing_profile_paths(self):
        import inspect
        launch = inspect.unwrap(mcp_server.gui_window_action)
        desktop_scope._guard_browser_profile(self.chrome, [f"{self.switch}=first"])
        with mock.patch.object(mcp_server, "_require_desktop"), \
                mock.patch.object(mcp_server, "_list_live_windows", return_value=(True, [], None)), \
                mock.patch.object(desktop_scope, "launch_executable", return_value=self.chrome), \
                mock.patch.object(desktop_scope, "is_elevated", return_value=False), \
                mock.patch.object(subprocess, "Popen") as spawn:
            result = launch(action="launch", app="chrome", args=[f"{self.switch}={self.root / 'private'}"])
            spawn.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertTrue(result["do_not_retry"])
        self.assertEqual(result["error_code"], "BROWSER_PROFILE_LAUNCH_BLOCKED")
        self.assertNotIn(str(self.root), str(result))

    def test_second_suite_cannot_launch_into_a_busy_profile(self):
        import msvcrt
        profile = browser_fixture._profile(self.chrome)
        fixture = browser_fixture.TestBrowser()
        with (profile / ".suite.lock").open("a+b") as lock, \
                mock.patch.object(browser_fixture, "executable", return_value=self.chrome), \
                mock.patch.object(subprocess, "Popen") as spawn:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            with self.assertRaises(OSError):
                fixture.start()
        with self.assertRaises(RuntimeError):
            fixture.start()
        spawn.assert_not_called()
        self.assertIsNone(fixture.lock)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        gui_overlay.shutdown()
        ps_worker.reset()
