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
        ps_files = ["win_worker.ps1", "win_ocr.ps1", "win_uia_text.ps1", "win_notifications.ps1"]
        for fname in ps_files:
            p = SCRIPTS_DIR / fname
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
            self.assertEqual(proc.returncode, 0, f"PS parse failed for {fname}: {proc.stderr}")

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
        self.assertEqual(len(tools), 26, f"Expected 26 MCP tools, got {len(tools)}: {tools}")
        for required in (
            "gui_doctor",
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
        vol = win_system.get_volume()
        self.assertTrue(vol.get("ok"), f"get_volume failed: {vol}")
        self.assertIn("volume", vol)
        procs = win_system.list_processes(limit=5)
        self.assertTrue(procs.get("ok") and procs.get("count", 0) > 0)
        notifs = win_system.list_notifications_headless(limit=5)
        self.assertTrue(notifs.get("ok"), f"list_notifications_headless failed: {notifs}")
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
        # Generate a crisp synthetic image with large clear English text for deterministic OCR
        with tempfile.TemporaryDirectory(prefix="wgui-ocr-test-") as tmp:
            img_p = Path(tmp) / "ocr_sample.png"
            im = Image.new("RGB", (480, 120), (255, 255, 255))
            draw = ImageDraw.Draw(im)
            font = gui_assist._load_font(36)
            draw.text((28, 34), "ANTIGRAVITY 2026", fill=(15, 15, 15), font=font)
            im.save(img_p)

            res = mcp_server._helper("ocr-find", "--image", str(img_p), "--query", "ANTIGRAVITY", "--lang", "en-US")
            self.assertTrue(res.get("ok"), f"In-process OCR failed: {res}")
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


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        ps_worker.reset()
