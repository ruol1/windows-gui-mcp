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

import cdp_bridge
import desktop_scope
import gui_assist
import gui_audit
import gui_overlay
import gui_tray
import mcp_server
import ps_worker
import vision_tools
import win32_input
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
            "gui_tray.py",
            "win32_input.py",
            "vision_tools.py",
            "win_system.py",
            "ps_worker.py",
            "cdp_bridge.py",
            "mcp_server.py",
        ]
        for fname in py_files:
            p = SCRIPTS_DIR / fname
            self.assertTrue(p.is_file(), f"Missing module {p}")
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
        self.assertEqual(len(tools), 27, f"Expected 27 MCP tools, got {len(tools)}: {tools}")
        for required in (
            "gui_doctor",
            "gui_control",
            "gui_recover",
            "gui_screenshot",
            "gui_extract_text",
            "gui_find_image",
            "gui_inspect_point",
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


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        gui_overlay.shutdown()
        ps_worker.reset()
