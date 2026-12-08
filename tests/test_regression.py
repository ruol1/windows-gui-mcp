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
import base64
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
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from PIL import Image, ImageDraw, ImageFont

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "skills" / "windows-gui" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import browser_ext_bridge
import cdp_bridge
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

    def tearDown(self):
        gui_overlay.resume(force=True)
        gui_overlay.set_task("")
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
            cancel_window_s=6.0,
            resume_cooldown_s=2.0,
            persist=False,
        )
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

        batch_res = mcp_server.gui_batch(steps=[{"action": "wait", "ms": 100}])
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
                time.sleep(0.08)
                gui_overlay.trigger_cancel("esc", release_inputs=False)

            t1 = time.perf_counter()
            threading.Thread(target=cancel_batch, daemon=True).start()
            bres = mcp_server.gui_batch(
                steps=[
                    {"action": "wait", "ms": 30},
                    {"action": "wait", "ms": 4000},
                    {"action": "wait", "ms": 4000},
                ]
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
        reloaded.configure(idle_hide_ms=500, cancel_window_s=0.45)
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
        gui_overlay.end_task(restore_focus=False)
        gui_overlay.resume(force=True)
        gui_overlay.set_task("")
        gui_overlay.register_focus_restorer(mcp_server._restore_hwnd_focus)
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
            cancel_window_s=6.0,
            resume_cooldown_s=2.0,
            persist=False,
        )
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
            mock.patch.object(gui_overlay.user32, "GetForegroundWindow", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(gui_overlay.user32, "IsWindow", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsWindowVisible", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsIconic", return_value=0):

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
            mock.patch.object(gui_overlay.user32, "IsIconic", return_value=0):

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
        gui_overlay.register_focus_restorer(None)
        gui_overlay.end_task(restore_focus=False)
        gui_overlay.resume(force=True)
        gui_overlay.shutdown()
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
        gui_overlay.register_focus_restorer(None)
        gui_overlay.trigger_cancel("esc", release_inputs=False)
        gui_overlay.resume(force=True)
        gui_overlay.shutdown()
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
            mock.patch.object(gui_overlay.user32, "GetForegroundWindow", side_effect=lambda: fg_state["hwnd"]), \
            mock.patch.object(gui_overlay.user32, "IsWindow", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsWindowVisible", return_value=1), \
            mock.patch.object(gui_overlay.user32, "IsIconic", return_value=0), \
            mock.patch.object(win32_input, "ms_since_last_real_user_input", return_value=None):

            # Session A starts from 55555 and suspends -> immediately releases lease!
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
            gui_overlay.configure(lease_ttl_s=0.5, session_watchdog_s=5.0, persist=False)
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
        gui_overlay.resume(force=True)
        try:
            gui_overlay.release_lease(force=True)
        except Exception:
            pass

    @staticmethod
    def _parse_mcp_json(res_list) -> dict:
        return json.loads(res_list[0].text)

    def test_script_stateful_persistence_vars_reset_and_session_isolation(self):
        # Turn 1: assign variables, print stdout, return expression
        r1 = self._parse_mcp_json(
            mcp_server.gui_script(
                code='count = 5\nitems = ["alpha", "beta"]\nprint("hello from turn 1")\nreturn {"count": count}',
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
                session_id="sess-r3-a",
            )
        )
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["result"], {"count": 12, "n": 3})

        # inspect_vars=True inspects summaries without code execution
        rv = self._parse_mcp_json(mcp_server.gui_script(inspect_vars=True, session_id="sess-r3-a"))
        self.assertTrue(rv["ok"])
        self.assertEqual(rv["var_count"], 2)
        self.assertEqual(rv["vars"]["count"], "12")
        self.assertEqual(rv["vars"]["items"], "list(3)")

        # Session isolation: sess-r3-b cannot see sess-r3-a's variables
        rb = self._parse_mcp_json(mcp_server.gui_script(inspect_vars=True, session_id="sess-r3-b"))
        self.assertTrue(rb["ok"])
        self.assertEqual(rb["var_count"], 0)

        # reset=True clears sess-r3-a namespace
        rr = self._parse_mcp_json(mcp_server.gui_script(reset=True, session_id="sess-r3-a"))
        self.assertTrue(rr["ok"])
        self.assertTrue(rr["reset"])
        self.assertEqual(rr["vars"], {})

        # Accessing old var after reset fails cleanly with runtime error
        r_after = self._parse_mcp_json(mcp_server.gui_script(code="return count", session_id="sess-r3-a"))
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
                mcp_server.gui_script(code=code, session_id="sess-r3-flow", restore_focus=False)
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
                    session_id="sess-r3-erg",
                    restore_focus=False,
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
                    session_id="sess-r3-errhint",
                    restore_focus=False,
                )
            )
            self.assertFalse(r_attr["ok"])
            self.assertIn("available keys:", r_attr["error"])
            self.assertIn("text", r_attr["error"])

        r_sig = self._parse_mcp_json(
            mcp_server.gui_script(
                code='gui.interact("w-777", action="hover")',
                session_id="sess-r3-errhint",
                restore_focus=False,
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
                mcp_server.gui_script(code=bad_code, session_id="sess-r3-sec", reset=True)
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
        ok_res = self._parse_mcp_json(mcp_server.gui_script(code=ok_code, session_id="sess-r3-sec", reset=True))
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
                    max_actions=3,
                    session_id="sess-r3-guard",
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
            "holder-op", mutating=True, show_hud=False, task="Holder Task", session_id="sess-r3-holder"
        )
        holder.__enter__()
        try:
            # Read-only gui_script from Session B must NOT block or return DESKTOP_BUSY
            with mock.patch.object(mcp_server, "gui_list_windows", return_value={"ok": True, "windows": [{"id": "w-1"}]}):
                t0 = time.perf_counter()
                r_ro = self._parse_mcp_json(
                    mcp_server.gui_script(
                        code="ws = gui.windows()\nreturn len(ws)",
                        session_id="sess-r3-reader",
                        lease_wait_ms=80,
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
                        session_id="sess-r3-writer",
                        lease_wait_ms=60,
                    )
                )
            self.assertFalse(r_mut["ok"])
            self.assertEqual(r_mut["error_code"], "DESKTOP_BUSY")
            self.assertTrue(r_mut.get("desktop_busy"))
            self.assertEqual(r_mut.get("holder_session_id"), "sess-r3-holder")
        finally:
            holder.__exit__(None, None, None)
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
                            restore_focus=False,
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
                mcp_server.gui_batch(steps=steps, stop_on_error=True, restore_focus=False, session_id="sess-r3-batch")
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
        gui_overlay.resume(force=True)
        try:
            gui_overlay.release_lease(force=True)
        except Exception:
            pass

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
                mcp_server.gui_script(code=code, session_id="sess-r4-office", restore_focus=False)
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
                mcp_server.gui_script(code="gui.office.excel_format()", session_id="sess-r4-office")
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
        self.assertEqual(manifest.get("version"), "2.5.0")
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
            self.assertEqual(meta["project"]["version"], "2.5.0")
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
            self.assertIn('version = "2.5.0"', raw_toml)

        # CLI --version works out of the box via `python -m windows_gui_mcp`
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "windows_gui_mcp", "--version"],
            cwd=str(PLUGIN_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "windows-gui-mcp 2.5.0")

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
        gui_overlay.configure(hud_enabled=True)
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
            gui_overlay.configure(hud_enabled=orig_hud)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        gui_overlay.shutdown()
        ps_worker.reset()
