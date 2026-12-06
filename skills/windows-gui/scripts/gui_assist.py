#!/usr/bin/env python3
"""
Antigravity Windows GUI Assistant (Enhancement Layer for vercel-labs/agent-desktop)

Adds two key capabilities on top of agent-desktop:
  1. Visual Set-of-Mark annotation + Native Windows WinRT OCR text finder (zh-Hans-CN & en-US)
     for self-drawn / Canvas / non-accessible Windows apps.
  2. Smart Chinese/Emoji text input: UIA headless `set-value` first, with lossless
     clipboard backup -> UTF-16 Ctrl+V paste -> clipboard restore fallback.
"""

import argparse
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from difflib import SequenceMatcher
import io
import json
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
PLUGIN_ROOT = SKILL_DIR.parent.parent
def _resolve_agent_desktop_exe() -> Path:
    env_exe = os.environ.get("AGENT_DESKTOP_EXE", "").strip()
    if env_exe:
        return Path(env_exe)
    bundled = SKILL_DIR / "bin" / "agent-desktop.exe"
    if bundled.is_file():
        return bundled
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        data_exe = Path(plugin_data) / "bin" / "agent-desktop.exe"
        if data_exe.is_file():
            return data_exe
    return bundled


AGENT_DESKTOP_EXE = _resolve_agent_desktop_exe()
WIN_OCR_PS1 = SCRIPT_DIR / "win_ocr.ps1"
WIN_UIA_TEXT_PS1 = SCRIPT_DIR / "win_uia_text.ps1"
TEMP_DIR = Path(tempfile.gettempdir()) / "agy_windows_gui"
TEMP_DIR.mkdir(parents=True, exist_ok=True)

_INPROCESS_CTX = threading.local()
_LAST_TEMP_CLEANUP = 0.0


def _finish(payload: dict, code: int = 0) -> int:
    if getattr(_INPROCESS_CTX, "capturing", False):
        _INPROCESS_CTX.result = payload
        return code
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _get_ps_worker():
    try:
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        import ps_worker
        return ps_worker
    except Exception:
        return None


def cleanup_temp_files(max_age_seconds: int = 1800) -> int:
    """Remove stale temporary images left inside TEMP_DIR older than max_age_seconds."""
    removed = 0
    if not TEMP_DIR.is_dir():
        return 0
    cutoff = time.time() - max(0, int(max_age_seconds))
    for entry in TEMP_DIR.iterdir():
        if not entry.is_file():
            continue
        try:
            if max_age_seconds <= 0 or entry.stat().st_mtime <= cutoff:
                entry.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def _maybe_sweep_temp_files():
    global _LAST_TEMP_CLEANUP
    now = time.monotonic()
    if now - _LAST_TEMP_CLEANUP >= 600.0:
        _LAST_TEMP_CLEANUP = now
        try:
            cleanup_temp_files(max_age_seconds=1800)
        except Exception:
            pass

def _harden_agent_desktop_home(path: Path) -> bool:
    try:
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        import desktop_scope
        return desktop_scope.harden_private_dir_dacl(path)
    except Exception:
        path.mkdir(parents=True, exist_ok=True)
        return False


# Isolate agent-desktop state root by elevation and harden DACL so Windows ownership/ACL checks never fail
if not os.environ.get("AGENT_DESKTOP_HOME"):
    try:
        _is_adm = bool(ctypes.WinDLL("shell32", use_last_error=True).IsUserAnAdmin())
    except Exception:
        _is_adm = False
    _plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    _state_base = Path(_plugin_data) if _plugin_data else (PLUGIN_ROOT / "state")
    _ad_home = _state_base / ("elevated" if _is_adm else "standard")
    _harden_agent_desktop_home(_ad_home)
    os.environ["AGENT_DESKTOP_HOME"] = str(_ad_home)

# 6-color high-contrast palette for Set-of-Mark UIA boxes
UIA_PALETTE = [
    (37, 99, 235),   # Blue
    (22, 163, 74),   # Green
    (217, 119, 6),   # Amber
    (147, 51, 234),  # Purple
    (220, 38, 38),   # Red
    (8, 145, 178),   # Cyan
]
OCR_COLOR = (13, 148, 136)  # Teal for OCR boxes


# ---------------------------------------------------------------------------
# Win32 Lossless Clipboard Backup / Write / Restore (ctypes, zero dependencies)
# ---------------------------------------------------------------------------
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
MEMORY_CLIPBOARD_FORMATS = {
    1, 4, 5, 6, 7, 8, 10, 11, 12, 13, 15, 16, 17, 0x0081,
}

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.windll.kernel32

# Enable DPI awareness so Win32 coordinate APIs (ScreenToClient / WindowFromPoint)
# match physical coordinates on 125% / 150% / 200% Windows displays.
try:
    user32.SetProcessDPIAware()
except Exception:
    pass

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
user32.EnumClipboardFormats.restype = wintypes.UINT
user32.GetClipboardSequenceNumber.argtypes = []
user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
user32.GetClipboardOwner.argtypes = []
user32.GetClipboardOwner.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
    wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
user32.RegisterClipboardFormatW.restype = wintypes.UINT
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.ScreenToClient.argtypes = [wintypes.HWND, ctypes.c_void_p]
user32.ScreenToClient.restype = wintypes.BOOL
user32.RealChildWindowFromPoint.argtypes = [wintypes.HWND, wintypes.POINT]
user32.RealChildWindowFromPoint.restype = wintypes.HWND
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL


def _clipboard_owner_window() -> int:
    # A message-only window owns the temporary payload without taking focus.
    owner = user32.CreateWindowExW(0, "STATIC", "", 0, 0, 0, 0, 0, -3, None, None, None)
    if not owner:
        raise ctypes.WinError(ctypes.get_last_error())
    return owner


@contextmanager
def _open_clipboard(owner: int | None = None):
    for _ in range(10):
        if user32.OpenClipboard(owner):
            break
        time.sleep(0.03)
    else:
        raise RuntimeError("Failed to open Windows clipboard after retries")
    try:
        yield
    finally:
        user32.CloseClipboard()


def clipboard_backup() -> tuple[dict[int, bytes], int]:
    """Snapshot all available byte-backed formats, or stop before changing them."""
    saved = {}
    with _open_clipboard():
        has_dib = bool(user32.IsClipboardFormatAvailable(8) or user32.IsClipboardFormatAvailable(17))
        fmt = 0
        while True:
            ctypes.set_last_error(0)
            fmt = user32.EnumClipboardFormats(fmt)
            if not fmt:
                if ctypes.get_last_error():
                    raise ctypes.WinError(ctypes.get_last_error())
                return saved, user32.GetClipboardSequenceNumber()
            # Windows auto-synthesizes CF_BITMAP (2) and CF_PALETTE (9) from CF_DIB (8)/CF_DIBV5 (17).
            if fmt in (2, 9) and has_dib:
                continue
            if fmt not in MEMORY_CLIPBOARD_FORMATS and not 0xC000 <= fmt <= 0xFFFF:
                raise RuntimeError(f"Cannot safely preserve clipboard format {fmt}; use UIA input")
            handle = user32.GetClipboardData(fmt)
            size = kernel32.GlobalSize(handle) if handle else 0
            ptr = kernel32.GlobalLock(handle) if size else None
            if not ptr:
                raise RuntimeError(f"Cannot copy clipboard format {fmt}; use UIA input")
            try:
                saved[fmt] = ctypes.string_at(ptr, size)
            finally:
                kernel32.GlobalUnlock(handle)


def _put_clipboard_raw(fmt: int, raw_bytes: bytes):
    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw_bytes))
    if not hmem:
        raise MemoryError("GlobalAlloc failed")
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        kernel32.GlobalFree(hmem)
        raise MemoryError("GlobalLock failed")
    try:
        ctypes.memmove(ptr, raw_bytes, len(raw_bytes))
    finally:
        kernel32.GlobalUnlock(hmem)
    if not user32.SetClipboardData(fmt, hmem):
        kernel32.GlobalFree(hmem)
        raise RuntimeError(f"SetClipboardData failed for format {fmt}")


def _replace_open_clipboard(formats: dict[int, bytes]):
    if not user32.EmptyClipboard():
        raise ctypes.WinError(ctypes.get_last_error())
    for fmt, raw in formats.items():
        _put_clipboard_raw(fmt, raw)


def clipboard_set_text(text: str, saved: dict[int, bytes], expected_sequence: int, owner: int):
    """Write exact UTF-16LE text (Chinese, Emoji, multiline) directly to Windows clipboard."""
    raw = text.encode("utf-16-le") + b"\x00\x00"
    with _open_clipboard(owner):
        if user32.GetClipboardSequenceNumber() != expected_sequence:
            raise RuntimeError("Clipboard changed before paste; retry with the current clipboard")
        try:
            _replace_open_clipboard({CF_UNICODETEXT: raw})
        except Exception:
            _replace_open_clipboard(saved)
            raise


def clipboard_get_text() -> str | None:
    with _open_clipboard():
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)


def clipboard_restore(saved: dict[int, bytes], owner: int) -> bool:
    """Restore the snapshot unless the user or another app copied something new."""
    with _open_clipboard(owner):
        # The clipboard sequence can also advance during Windows format
        # conversion. Another copy, by contrast, takes ownership from us.
        if user32.GetClipboardOwner() != owner:
            return False
        _replace_open_clipboard(saved)
        return True


def clipboard_write_text(text: str):
    """Persistently write exact UTF-16LE text to Windows clipboard."""
    raw = text.encode("utf-16-le") + b"\x00\x00"
    with _open_clipboard():
        _replace_open_clipboard({CF_UNICODETEXT: raw})


def clipboard_clear():
    """Empty the Windows clipboard."""
    with _open_clipboard():
        if not user32.EmptyClipboard():
            raise ctypes.WinError(ctypes.get_last_error())


def clipboard_set_image(image_path: str | Path):
    """Load any Pillow-supported image (PNG/JPG/BMP/WEBP) and place it on the clipboard as CF_DIB."""
    p = Path(image_path)
    if not p.is_file():
        raise FileNotFoundError(f"Image file not found: {p}")
    buf = io.BytesIO()
    Image.open(p).convert("RGB").save(buf, format="BMP")
    bmp_bytes = buf.getvalue()
    # CF_DIB (format 8) is BMP bytes minus the 14-byte BITMAPFILEHEADER
    dib_bytes = bmp_bytes[14:]
    with _open_clipboard():
        _replace_open_clipboard({8: dib_bytes})


def clipboard_set_files(file_paths: list[str | Path]):
    """Place one or more local file paths on the clipboard as CF_HDROP (ready to Ctrl+V into WeChat/Explorer/Office)."""
    resolved = []
    for fp in file_paths:
        p = Path(fp).resolve()
        if not p.exists():
            raise FileNotFoundError(f"File not found: {p}")
        resolved.append(str(p))
    if not resolved:
        raise ValueError("Provide at least one existing file path.")
    # DROPFILES struct: DWORD pFiles(20), POINT pt(0,0), BOOL fNC(0), BOOL fWide(1)
    header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    body = ("\x00".join(resolved) + "\x00\x00").encode("utf-16-le")
    with _open_clipboard():
        _replace_open_clipboard({15: header + body})


def clipboard_get_files() -> list[str]:
    """Read CF_HDROP file paths from the clipboard, if present."""
    with _open_clipboard():
        if not user32.IsClipboardFormatAvailable(15):
            return []
        handle = user32.GetClipboardData(15)
        if not handle:
            return []
        size = kernel32.GlobalSize(handle)
        ptr = kernel32.GlobalLock(handle) if size >= 20 else None
        if not ptr:
            return []
        try:
            raw = ctypes.string_at(ptr, size)
        finally:
            kernel32.GlobalUnlock(handle)
    p_files, _, _, _, f_wide = struct.unpack_from("<IiiII", raw, 0)
    payload = raw[p_files:]
    if f_wide:
        text = payload.decode("utf-16-le", errors="replace")
    else:
        text = payload.decode("mbcs", errors="replace")
    files = []
    for entry in text.split("\x00"):
        if not entry:
            break
        files.append(entry)
    return files


def _cf_html_id() -> int:
    return int(user32.RegisterClipboardFormatW("HTML Format"))


def _cf_rtf_id() -> int:
    return int(user32.RegisterClipboardFormatW("Rich Text Format"))


def _cf_png_id() -> int:
    return int(user32.RegisterClipboardFormatW("PNG"))


def _read_clipboard_bytes(fmt: int) -> bytes | None:
    with _open_clipboard():
        if not user32.IsClipboardFormatAvailable(fmt):
            return None
        handle = user32.GetClipboardData(fmt)
        if not handle:
            return None
        size = kernel32.GlobalSize(handle)
        ptr = kernel32.GlobalLock(handle) if size else None
        if not ptr:
            return None
        try:
            return ctypes.string_at(ptr, size)
        finally:
            kernel32.GlobalUnlock(handle)


def _dib_to_pil(dib_bytes: bytes) -> Image.Image:
    """Convert raw Windows CF_DIB / CF_DIBV5 bytes into a PIL Image."""
    if len(dib_bytes) < 40:
        raise ValueError("Clipboard DIB payload is too small.")
    bi_size, bi_w, bi_h, _, bi_bpp, bi_comp, _, _, _, bi_clr_used, _ = struct.unpack_from("<IiiHHIIiiII", dib_bytes, 0)
    # Compute pixel data offset after BITMAPINFOHEADER/V4/V5 + optional color masks + palette
    palette_bytes = 0
    if bi_bpp <= 8:
        n_colors = bi_clr_used if bi_clr_used > 0 else (1 << bi_bpp)
        palette_bytes = n_colors * 4
    elif bi_comp == 3 and bi_size == 40:  # BI_BITFIELDS on BITMAPINFOHEADER (12 bytes masks)
        palette_bytes = 12
    elif bi_clr_used > 0:
        palette_bytes = bi_clr_used * 4
    bf_off_bits = 14 + bi_size + palette_bytes
    bf_size = 14 + len(dib_bytes)
    bmp_header = struct.pack("<2sIHHI", b"BM", bf_size, 0, 0, bf_off_bits)
    im = Image.open(io.BytesIO(bmp_header + dib_bytes))
    im.load()
    return im


def clipboard_get_image(save_path: str | Path | None = None) -> dict:
    """
    Read an image from the Windows clipboard (PNG, CF_DIBV5, or CF_DIB),
    optionally save it to `save_path` (PNG/JPG/BMP/WEBP), and return metadata + PNG bytes.
    """
    im: Image.Image | None = None
    source_fmt = None

    png_raw = _read_clipboard_bytes(_cf_png_id())
    if png_raw:
        try:
            im = Image.open(io.BytesIO(png_raw))
            im.load()
            source_fmt = "PNG"
        except Exception:
            im = None

    if im is None:
        for fid, fname in ((17, "CF_DIBV5"), (8, "CF_DIB")):
            dib = _read_clipboard_bytes(fid)
            if dib:
                try:
                    im = _dib_to_pil(dib)
                    source_fmt = fname
                    break
                except Exception:
                    im = None

    if im is None:
        return {"ok": False, "has_image": False, "error": "No image found on the Windows clipboard."}

    saved_to = None
    if save_path is not None:
        out_p = Path(save_path).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        ext = out_p.suffix.lower()
        if ext in (".jpg", ".jpeg"):
            im.convert("RGB").save(out_p, format="JPEG", quality=92)
        elif ext == ".bmp":
            im.convert("RGB").save(out_p, format="BMP")
        elif ext == ".webp":
            im.save(out_p, format="WEBP", quality=92)
        else:
            im.save(out_p, format="PNG")
        saved_to = str(out_p)

    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return {
        "ok": True,
        "has_image": True,
        "source_format": source_fmt,
        "width": int(im.width),
        "height": int(im.height),
        "mode": im.mode,
        "file_path": saved_to,
        "_png_bytes": buf.getvalue(),
    }


def _strip_html_tags(html: str) -> str:
    txt = re.sub(r"(?i)<br\s*/?>", "\n", html)
    txt = re.sub(r"(?i)</(p|div|li|tr|h[1-6])>", "\n", txt)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()


def _build_cf_html(fragment: str) -> bytes:
    """Wrap an HTML fragment in exact Windows CF_HTML v0.9 UTF-8 byte-offset headers."""
    prefix = "<html>\r\n<body>\r\n<!--StartFragment-->"
    suffix = "<!--EndFragment-->\r\n</body>\r\n</html>"
    header_tpl = (
        "Version:0.9\r\n"
        "StartHTML:{start_html:010d}\r\n"
        "EndHTML:{end_html:010d}\r\n"
        "StartFragment:{start_frag:010d}\r\n"
        "EndFragment:{end_frag:010d}\r\n"
    )
    dummy = header_tpl.format(start_html=0, end_html=0, start_frag=0, end_frag=0).encode("utf-8")
    p_bytes = prefix.encode("utf-8")
    f_bytes = fragment.encode("utf-8")
    s_bytes = suffix.encode("utf-8")
    start_html = len(dummy)
    start_frag = start_html + len(p_bytes)
    end_frag = start_frag + len(f_bytes)
    end_html = end_frag + len(s_bytes)
    header = header_tpl.format(
        start_html=start_html, end_html=end_html, start_frag=start_frag, end_frag=end_frag
    ).encode("utf-8")
    return header + p_bytes + f_bytes + s_bytes + b"\x00"


def clipboard_set_html(html: str, text: str | None = None):
    """Write CF_HTML + plain-text CF_UNICODETEXT fallback atomically to Windows clipboard."""
    cf_html = _cf_html_id()
    plain = text if text is not None else _strip_html_tags(html)
    payloads = {
        cf_html: _build_cf_html(html),
        CF_UNICODETEXT: plain.encode("utf-16-le") + b"\x00\x00",
    }
    with _open_clipboard():
        _replace_open_clipboard(payloads)


def clipboard_get_html() -> dict | None:
    """Read CF_HTML from Windows clipboard, returning both raw header payload and extracted fragment."""
    raw = _read_clipboard_bytes(_cf_html_id())
    if not raw:
        return None
    raw_clean = raw.split(b"\x00", 1)[0]
    text = raw_clean.decode("utf-8", errors="replace")
    fragment = text
    m_sf = re.search(r"StartFragment:(\d+)", text)
    m_ef = re.search(r"EndFragment:(\d+)", text)
    if m_sf and m_ef:
        sf, ef = int(m_sf.group(1)), int(m_ef.group(1))
        if 0 <= sf <= ef <= len(raw_clean):
            fragment = raw_clean[sf:ef].decode("utf-8", errors="replace")
    elif "<!--StartFragment-->" in text and "<!--EndFragment-->" in text:
        fragment = text.split("<!--StartFragment-->", 1)[1].split("<!--EndFragment-->", 1)[0]
    return {"fragment": fragment, "raw": text}


def clipboard_set_rtf(rtf: str, text: str | None = None):
    """Write Rich Text Format (CF_RTF) + optional plain-text CF_UNICODETEXT fallback to Windows clipboard."""
    cf_rtf = _cf_rtf_id()
    payloads: dict[int, bytes] = {cf_rtf: rtf.encode("utf-8") + b"\x00"}
    if text is not None:
        payloads[CF_UNICODETEXT] = text.encode("utf-16-le") + b"\x00\x00"
    with _open_clipboard():
        _replace_open_clipboard(payloads)


def clipboard_get_rtf() -> str | None:
    """Read Rich Text Format (CF_RTF) from Windows clipboard, if present."""
    raw = _read_clipboard_bytes(_cf_rtf_id())
    if not raw:
        return None
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def clipboard_get_info() -> dict:
    """Inspect current clipboard contents (text, files, image dimensions, HTML/RTF presence, format IDs)."""
    cf_html = _cf_html_id()
    cf_rtf = _cf_rtf_id()
    cf_png = _cf_png_id()
    formats: list[int] = []
    with _open_clipboard():
        fmt = 0
        while True:
            fmt = user32.EnumClipboardFormats(fmt)
            if not fmt:
                break
            formats.append(int(fmt))
        has_image = bool(
            user32.IsClipboardFormatAvailable(8)
            or user32.IsClipboardFormatAvailable(17)
            or user32.IsClipboardFormatAvailable(2)
            or user32.IsClipboardFormatAvailable(cf_png)
        )
        has_text = bool(user32.IsClipboardFormatAvailable(CF_UNICODETEXT))
        has_files = bool(user32.IsClipboardFormatAvailable(15))
        has_html = bool(user32.IsClipboardFormatAvailable(cf_html))
        has_rtf = bool(user32.IsClipboardFormatAvailable(cf_rtf))

    image_size = None
    if has_image:
        img_info = clipboard_get_image()
        if img_info.get("ok"):
            image_size = [img_info["width"], img_info["height"]]

    return {
        "has_text": has_text,
        "has_image": has_image,
        "image_size": image_size,
        "has_files": has_files,
        "has_html": has_html,
        "has_rtf": has_rtf,
        "text": clipboard_get_text() if has_text else None,
        "files": clipboard_get_files() if has_files else [],
        "formats": formats,
    }


# ---------------------------------------------------------------------------
# agent-desktop & WinRT OCR Runners
# ---------------------------------------------------------------------------
def _is_dacl_error(res: dict) -> bool:
    if not isinstance(res, dict) or res.get("ok"):
        return False
    err = res.get("error") or {}
    return str(err.get("code") or "").upper() == "INTERNAL" and "dacl" in str(err.get("message") or "").lower()


def run_agent_desktop(args: list[str], timeout: float = 30.0) -> dict:
    if not AGENT_DESKTOP_EXE.exists():
        raise FileNotFoundError(f"agent-desktop binary not found at {AGENT_DESKTOP_EXE}")

    def _invoke() -> dict:
        cmd = [str(AGENT_DESKTOP_EXE)] + args
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stdout = proc.stdout.decode("utf-8", errors="replace").strip()
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        if not stdout:
            return {"ok": False, "error": {"code": "EMPTY_OUTPUT", "message": stderr, "returncode": proc.returncode}}
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            return {"ok": False, "error": {"code": "INVALID_JSON", "message": stdout[:500], "stderr": stderr[:500]}}

    res = _invoke()
    if _is_dacl_error(res):
        ad_home = os.environ.get("AGENT_DESKTOP_HOME")
        if ad_home and _harden_agent_desktop_home(Path(ad_home)):
            res = _invoke()
    return res


def resolve_window(window_id: str | None, app: str | None) -> dict | None:
    args = ["list-windows"]
    if app:
        args += ["--app", app]
    res = run_agent_desktop(args)
    if not res.get("ok"):
        return None
    windows = res.get("data") or []
    if isinstance(windows, dict):
        windows = windows.get("windows", [])
    if window_id:
        for w in windows:
            if w.get("id") == window_id:
                return w
        return None
    if app:
        # Prefer visible, titled, non-minimized window
        candidates = [w for w in windows if w.get("visible") and not w.get("minimized")]
        titled = [w for w in candidates if w.get("title")]
        if titled:
            return titled[0]
        if candidates:
            return candidates[0]
        if windows:
            return windows[0]
    # Fallback to focused window if neither specified
    for w in windows:
        if w.get("is_focused"):
            return w
    return windows[0] if windows else None


def _run_win_ocr_single(image_path: Path, lang: str, mode: str = "normal") -> dict:
    """
    Run a single WinRT OCR pass at native 1x resolution.
    mode='normal': original image (best for dark-on-light and general UI).
    mode='white_text': isolates bright/white text (L > 210) as crisp black-on-white
                       (excels on solid colored buttons and dark-mode UI).
    """
    ocr_target = image_path
    tmp_img = None

    if mode == "white_text":
        im = Image.open(image_path).convert("RGB").convert("L")
        work = im.point(lambda p: 0 if p > 210 else 255)
        tmp_img = TEMP_DIR / f"ocr_tmp_{os.getpid()}_{int(time.time()*1000)}_wt.png"
        work.save(tmp_img)
        ocr_target = tmp_img

    try:
        worker = _get_ps_worker()
        if worker is not None:
            w_res = worker.call("ocr", {"image_path": str(ocr_target), "lang": lang}, timeout=20.0)
            if isinstance(w_res, dict) and w_res.get("ok"):
                return w_res
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(WIN_OCR_PS1),
                "-ImagePath",
                str(ocr_target),
                "-Lang",
                lang,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stdout = proc.stdout.decode("utf-8", errors="replace").strip()
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 or not stdout:
            return {"ok": False, "error": stderr or stdout or f"exit={proc.returncode}"}
        return json.loads(stdout)
    finally:
        if tmp_img and tmp_img.exists():
            try:
                tmp_img.unlink()
            except Exception:
                pass


def _box_center_inside(inner: list[float], outer: list[float]) -> bool:
    cx = inner[0] + inner[2] * 0.5
    cy = inner[1] + inner[3] * 0.5
    return outer[0] <= cx <= outer[0] + outer[2] and outer[1] <= cy <= outer[1] + outer[3]


def _box_vertical_overlap_ratio(a: list[float], b: list[float]) -> float:
    ay1, ay2 = a[1], a[1] + a[3]
    by1, by2 = b[1], b[1] + b[3]
    inter_y = max(0.0, min(ay2, by2) - max(ay1, by1))
    min_h = min(a[3], b[3])
    if min_h <= 0:
        return 0.0
    ax1, ax2 = a[0], a[0] + a[2]
    bx1, bx2 = b[0], b[0] + b[2]
    inter_x = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    min_w = min(a[2], b[2])
    if min_w <= 0:
        return 0.0
    return min(inter_y / min_h, inter_x / min_w)


def run_win_ocr(
    image_path: Path,
    lang: str = "zh-Hans-CN",
    dual_pass: bool = True,
    dedup_overlap: bool = False,
) -> dict:
    """
    Run native Windows WinRT OCR at 1x native resolution.
    Pass 1: normal image; Pass 2 (optional): bright-white text isolation for colored/dark buttons.
    When dedup_overlap=False (query search), both passes' differing variants are kept for recall.
    When dedup_overlap=True (full-page text extraction), overlapping white_text boxes are dropped
    so dark-mode windows are never duplicated with garbled second-pass lines.
    """
    primary = _run_win_ocr_single(image_path, lang=lang, mode="normal")
    if not primary.get("ok") or not dual_pass:
        return primary

    secondary = _run_win_ocr_single(image_path, lang=lang, mode="white_text")
    if not secondary.get("ok"):
        return primary

    merged_lines = list(primary.get("lines", []))
    primary_entries = []
    for ln in merged_lines:
        nt, _ = normalize_ocr_line(ln.get("words", []))
        primary_entries.append(([ln["x"], ln["y"], ln["w"], ln["h"]], nt.lower()))

    for ln in secondary.get("lines", []):
        box = [ln["x"], ln["y"], ln["w"], ln["h"]]
        nt, _ = normalize_ocr_line(ln.get("words", []))
        nt_clean = nt.strip()
        if len(nt_clean) <= 1 and not CJK_RE.search(nt_clean):
            continue
        if dedup_overlap:
            overlaps_primary = any(
                _box_iou(box, pb) > 0.25
                or _box_center_inside(box, pb)
                or _box_center_inside(pb, box)
                or _box_vertical_overlap_ratio(box, pb) > 0.50
                for pb, _ in primary_entries
            )
            if overlaps_primary:
                continue
        else:
            # Deduplicate only if overlapping AND identical normalized text; if text differs on a colored button,
            # keep the white_text variant as an alternate candidate for ocr-find (and deduplicate by IoU in annotate)
            duplicate_same_text = any(
                _box_iou(box, pb) > 0.50 and pt == nt_clean.lower()
                for pb, pt in primary_entries
            )
            if duplicate_same_text:
                continue
        ln["pass"] = "white_text"
        merged_lines.append(ln)
        primary_entries.append((box, nt_clean.lower()))

    if dedup_overlap:
        merged_lines.sort(key=lambda l: (round(float(l.get("y", 0)) / 14.0), float(l.get("x", 0))))

    primary["lines"] = merged_lines
    primary["dual_pass"] = True
    primary["dedup_overlap"] = dedup_overlap
    return primary


# ---------------------------------------------------------------------------
# CJK-Aware Text Normalization & Substring Word-Span Matching
# ---------------------------------------------------------------------------
CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")


def normalize_ocr_line(words: list[dict]) -> tuple[str, list[int]]:
    """
    Join OCR words into a clean searchable string (removing WinRT's artificial
    spaces between CJK characters) and return a char-index -> word-index map.
    """
    chars = []
    char_to_word = []
    prev_is_cjk = False
    for wi, w in enumerate(words):
        txt = str(w.get("text") or "")
        if not txt:
            continue
        first_is_cjk = bool(CJK_RE.match(txt[0]))
        if chars and not (prev_is_cjk and first_is_cjk):
            # Insert a single space between non-CJK tokens (e.g. English words)
            if not prev_is_cjk and not first_is_cjk:
                chars.append(" ")
                char_to_word.append(wi)
        for ch in txt:
            chars.append(ch)
            char_to_word.append(wi)
        prev_is_cjk = bool(CJK_RE.match(txt[-1]))
    return "".join(chars), char_to_word


def normalize_query(q: str) -> str:
    # Collapse spaces adjacent to CJK characters so "提交 测试" matches "提交测试"
    q = re.sub(r"\s+", " ", q.strip())
    out = []
    for i, ch in enumerate(q):
        if ch == " ":
            prev_cjk = i > 0 and bool(CJK_RE.match(q[i - 1]))
            next_cjk = i + 1 < len(q) and bool(CJK_RE.match(q[i + 1]))
            if prev_cjk or next_cjk:
                continue
        out.append(ch)
    return "".join(out)


def match_ocr_query(ocr_data: dict, query: str | None, allow_fuzzy: bool = True) -> list[dict]:
    """
    Find OCR line/substring matches with exact pixel bounding boxes.
    Falls back to high-threshold sliding-window fuzzy matching when exact match yields 0 hits
    (handles occasional 1-char WinRT OCR splits on small/dark-mode Chinese text).
    """
    matches = []
    norm_q = normalize_query(query).lower() if query else None
    parsed_lines = []

    for line in ocr_data.get("lines", []):
        words = line.get("words", [])
        if not words:
            continue
        norm_text, c2w = normalize_ocr_line(words)
        if not norm_q:
            matches.append(
                {
                    "text": norm_text,
                    "raw_text": line.get("text", ""),
                    "pixel_box": [line["x"], line["y"], line["w"], line["h"]],
                    "fuzzy": False,
                    "score": 1.0,
                }
            )
            continue

        lower_text = norm_text.lower()
        parsed_lines.append((words, norm_text, lower_text, c2w))
        start = 0
        while True:
            idx = lower_text.find(norm_q, start)
            if idx == -1:
                break
            end = idx + len(norm_q)
            word_indices = sorted(set(c2w[idx:end]))
            xs1 = [words[i]["x"] for i in word_indices]
            ys1 = [words[i]["y"] for i in word_indices]
            xs2 = [words[i]["x"] + words[i]["w"] for i in word_indices]
            ys2 = [words[i]["y"] + words[i]["h"] for i in word_indices]
            bx, by = min(xs1), min(ys1)
            bw, bh = max(xs2) - bx, max(ys2) - by
            matches.append(
                {
                    "text": norm_text[idx:end],
                    "line_text": norm_text,
                    "pixel_box": [round(bx, 1), round(by, 1), round(bw, 1), round(bh, 1)],
                    "fuzzy": False,
                    "score": 1.0,
                }
            )
            start = idx + 1

    if matches or not norm_q or not allow_fuzzy or len(norm_q) < 2:
        return matches

    # Fuzzy sliding-window fallback
    has_cjk = bool(CJK_RE.search(norm_q))
    threshold = 0.72 if has_cjk else 0.78
    qlen = len(norm_q)
    fuzzy_hits = []
    for words, norm_text, lower_text, c2w in parsed_lines:
        tlen = len(lower_text)
        if tlen == 0:
            continue
        best_score = 0.0
        best_span = None
        min_w = max(1, qlen - 1)
        max_w = min(tlen, qlen + 2)
        if tlen < min_w:
            min_w = tlen
            max_w = tlen
        for win_len in range(min_w, max_w + 1):
            for i in range(0, tlen - win_len + 1):
                seg = lower_text[i : i + win_len]
                score = SequenceMatcher(None, norm_q, seg).ratio()
                if score > best_score:
                    best_score = score
                    best_span = (i, i + win_len)
        if best_span and best_score >= threshold:
            idx, end = best_span
            word_indices = sorted(set(c2w[idx:end]))
            xs1 = [words[i]["x"] for i in word_indices]
            ys1 = [words[i]["y"] for i in word_indices]
            xs2 = [words[i]["x"] + words[i]["w"] for i in word_indices]
            ys2 = [words[i]["y"] + words[i]["h"] for i in word_indices]
            bx, by = min(xs1), min(ys1)
            bw, bh = max(xs2) - bx, max(ys2) - by
            fuzzy_hits.append(
                {
                    "text": norm_text[idx:end],
                    "line_text": norm_text,
                    "pixel_box": [round(bx, 1), round(by, 1), round(bw, 1), round(bh, 1)],
                    "fuzzy": True,
                    "score": round(best_score, 3),
                }
            )

    # Sort best score first and deduplicate overlapping dual-pass boxes
    fuzzy_hits.sort(key=lambda h: h["score"], reverse=True)
    deduped = []
    for hit in fuzzy_hits:
        if any(_box_iou(hit["pixel_box"], d["pixel_box"]) > 0.50 for d in deduped):
            continue
        deduped.append(hit)
    return deduped


# ---------------------------------------------------------------------------
# Visual Annotation Helpers (Set-of-Mark + Optional Ruler Grid)
# ---------------------------------------------------------------------------
def _load_font(size: int = 14):
    for name in ("msyhbd.ttc", "arialbd.ttf", "seguisb.ttf", "segoeui.ttf", "arial.ttf"):
        p = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / name
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size)
            except Exception:
                pass
    return ImageFont.load_default()


def _box_iou(a, b) -> float:
    ax1, ay1, aw, ah = a
    bx1, by1, bw, bh = b
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    area_a = max(1.0, aw * ah)
    area_b = max(1.0, bw * bh)
    return inter / min(area_a, area_b)


def _draw_badge(draw: ImageDraw.ImageDraw, font, label: str, x1: float, y1: float, x2: float, y2: float, color, img_w: int, img_h: int):
    # Measure text
    bbox = draw.textbbox((0, 0), label, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad_x, pad_y = 4, 2
    bw, bh = tw + pad_x * 2, th + pad_y * 2

    # Prefer top-right outside box; clamp inside image bounds
    bx = x2 - bw
    by = y1 - bh
    if by < 0:
        by = y1
    if bx < 0:
        bx = x1
    if bx + bw > img_w:
        bx = max(0, img_w - bw)
    if by + bh > img_h:
        by = max(0, img_h - bh)

    draw.rectangle([bx, by, bx + bw, by + bh], fill=color)
    draw.text((bx + pad_x, by + pad_y - bbox[1]), label, fill=(255, 255, 255), font=font)


def _draw_grid(im: Image.Image, font, wx: float, wy: float, scale_x: float, scale_y: float) -> Image.Image:
    """
    Draw a non-intrusive physical-screen coordinate ruler along all 4 edges with ultra-faint
    translucent guide lines (never obscuring body text). Works identically on zoomed or downsampled images.
    """
    img_w, img_h = im.size
    ww = img_w / scale_x if scale_x > 0 else float(img_w)
    wh = img_h / scale_y if scale_y > 0 else float(img_h)
    max_span = max(ww, wh)
    if max_span <= 600:
        step = 50
    elif max_span <= 1400:
        step = 100
    else:
        step = 200

    overlay = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    line_rgba = (30, 144, 255, 40)      # ~16% translucent guide line
    tick_rgba = (255, 215, 0, 220)      # Crisp 7px border tick
    pill_bg = (18, 24, 34, 185)         # Compact translucent label badge
    pill_fg = (255, 238, 110, 255)
    tick_len = 7
    corner_pad = 44

    # Vertical lines + top/bottom edge labels snapped to clean physical screen multiples
    first_sx = int(math.ceil(wx / step) * step)
    sx = first_sx
    while sx < wx + ww:
        px = int(round((sx - wx) * scale_x))
        if corner_pad <= px <= img_w - corner_pad:
            odraw.line([(px, 0), (px, img_h)], fill=line_rgba, width=1)
            odraw.line([(px, 0), (px, tick_len)], fill=tick_rgba, width=2)
            odraw.line([(px, img_h - tick_len), (px, img_h)], fill=tick_rgba, width=2)
            lbl = str(sx)
            bb = odraw.textbbox((0, 0), lbl, font=font)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            # Top label
            lx = max(2, min(img_w - tw - 6, px - tw // 2 - 2))
            odraw.rectangle([lx, tick_len + 1, lx + tw + 4, tick_len + th + 5], fill=pill_bg)
            odraw.text((lx + 2, tick_len + 2 - bb[1]), lbl, fill=pill_fg, font=font)
            # Bottom label
            by = img_h - tick_len - th - 6
            if by > tick_len + th + 12:
                odraw.rectangle([lx, by, lx + tw + 4, by + th + 4], fill=pill_bg)
                odraw.text((lx + 2, by + 1 - bb[1]), lbl, fill=pill_fg, font=font)
        sx += step

    # Horizontal lines + left/right edge labels snapped to clean physical screen multiples
    first_sy = int(math.ceil(wy / step) * step)
    sy = first_sy
    while sy < wy + wh:
        py = int(round((sy - wy) * scale_y))
        if corner_pad <= py <= img_h - corner_pad:
            odraw.line([(0, py), (img_w, py)], fill=line_rgba, width=1)
            odraw.line([(0, py), (tick_len, py)], fill=tick_rgba, width=2)
            odraw.line([(img_w - tick_len, py), (img_w, py)], fill=tick_rgba, width=2)
            lbl = str(sy)
            bb = odraw.textbbox((0, 0), lbl, font=font)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            ly = max(2, min(img_h - th - 6, py - th // 2 - 2))
            # Left label
            odraw.rectangle([tick_len + 1, ly, tick_len + tw + 5, ly + th + 4], fill=pill_bg)
            odraw.text((tick_len + 3, ly + 1 - bb[1]), lbl, fill=pill_fg, font=font)
            # Right label
            rx = img_w - tick_len - tw - 6
            if rx > tick_len + tw + 12:
                odraw.rectangle([rx, ly, rx + tw + 4, ly + th + 4], fill=pill_bg)
                odraw.text((rx + 2, ly + 1 - bb[1]), lbl, fill=pill_fg, font=font)
        sy += step

    return Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB")


def _screen_origin_bounds(screen_index: int, img_w: int, img_h: int) -> tuple[float, float, float, float]:
    """Resolve physical [x, y, w, h] origin for a captured monitor index (handles negative/secondary monitor offsets)."""
    try:
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        import vision_tools
        mx, my, mw, mh = vision_tools.monitor_bounds(int(screen_index))
        return float(mx), float(my), float(mw), float(mh)
    except Exception:
        return 0.0, 0.0, float(img_w), float(img_h)


def _fast_capture_screen(
    screen_index: int, region_str: str | None = None
) -> tuple[Image.Image, float, float, float, float, list[int] | None]:
    """Fast in-process Win32 GDI BitBlt screen/region capture (~10-35ms, zero subprocess overhead)."""
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    import vision_tools

    mx, my, mw, mh = vision_tools.monitor_bounds(int(screen_index))
    if region_str:
        rx, ry, rw, rh = [float(v) for v in region_str.split(",")]
        if rw <= 0 or rh <= 0:
            raise ValueError("Region width and height must be positive.")
        vx, vy, vw, vh = vision_tools.virtual_desktop_bounds()
        cx1 = max(vx, min(vx + vw - 1, int(round(rx))))
        cy1 = max(vy, min(vy + vh - 1, int(round(ry))))
        cx2 = max(cx1 + 1, min(vx + vw, int(round(rx + rw))))
        cy2 = max(cy1 + 1, min(vy + vh, int(round(ry + rh))))
        cw, ch = cx2 - cx1, cy2 - cy1
        im = vision_tools.capture_region_pil(cx1, cy1, cw, ch)
        return im, float(cx1), float(cy1), float(cw), float(ch), [cx1, cy1, cw, ch]

    im = vision_tools.capture_region_pil(mx, my, mw, mh)
    return im, float(mx), float(my), float(mw), float(mh), None


def _fast_capture_foreground_window(
    win: dict, region_str: str | None = None
) -> tuple[Image.Image, float, float, float, float, list[int] | None] | None:
    """
    Fast in-process Win32 GDI BitBlt cropped to a currently foreground window's visible physical bounds (~20-35ms).
    Captures Qt/Fluent/Chromium popups & dropdowns painted over the window at crisp 1:1 resolution while preserving
    exact full-screen physical coordinates for 4-edge rulers and OCR click centers.
    Returns None when the window is not foreground/visible (caller falls back cleanly to agent-desktop).
    """
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    import desktop_scope
    import vision_tools

    raw_id = str((win or {}).get("id") or "")
    if not raw_id.startswith("w-"):
        return None
    try:
        hwnd = int(raw_id[2:])
    except ValueError:
        return None
    if hwnd <= 0 or not bool(user32.IsWindowVisible(hwnd)) or bool(user32.IsIconic(hwnd)):
        return None

    fg = int(user32.GetForegroundWindow() or 0)
    if fg != hwnd:
        norm_fg = desktop_scope.normalize_top_level_hwnd(fg) if fg else 0
        if norm_fg != hwnd:
            # Also allow unowned popup/dropdown menus belonging to the same process
            if not (fg and desktop_scope.is_popup_or_menu_hwnd(fg) and desktop_scope.window_pid(fg) == desktop_scope.window_pid(hwnd) > 0):
                return None

    rect = desktop_scope._hwnd_rect(hwnd)
    if rect is not None:
        wx, wy, ww, wh = rect
    else:
        wb = (win or {}).get("bounds") or {}
        wx = int(round(float(wb.get("x", 0))))
        wy = int(round(float(wb.get("y", 0))))
        ww = int(round(float(wb.get("width", 0))))
        wh = int(round(float(wb.get("height", 0))))
    if ww < 32 or wh < 32:
        return None

    vx, vy, vw, vh = vision_tools.virtual_desktop_bounds()
    cx1 = max(vx, min(vx + vw - 1, wx))
    cy1 = max(vy, min(vy + vh - 1, wy))
    cx2 = max(cx1 + 1, min(vx + vw, wx + ww))
    cy2 = max(cy1 + 1, min(vy + vh, wy + wh))
    applied_region: list[int] | None = None

    if region_str:
        rx, ry, rw, rh = [float(v) for v in region_str.split(",")]
        if rw <= 0 or rh <= 0:
            raise ValueError("Region width and height must be positive.")
        ix1 = max(cx1, min(cx2 - 1, int(round(rx))))
        iy1 = max(cy1, min(cy2 - 1, int(round(ry))))
        ix2 = max(ix1 + 1, min(cx2, int(round(rx + rw))))
        iy2 = max(iy1 + 1, min(cy2, int(round(ry + rh))))
        cx1, cy1, cx2, cy2 = ix1, iy1, ix2, iy2
        applied_region = [cx1, cy1, cx2 - cx1, cy2 - cy1]

    cw, ch = cx2 - cx1, cy2 - cy1
    if cw < 16 or ch < 16:
        return None
    im = vision_tools.capture_region_pil(cx1, cy1, cw, ch)
    if vision_tools.is_blank_window_frame(im):
        return None
    return im, float(cx1), float(cy1), float(cw), float(ch), applied_region


def _recover_blank_window_capture(im: Image.Image, win: dict) -> tuple[Image.Image, str, bool]:
    """
    If agent-desktop returned an unpainted solid-color GPU client area (common on background Chromium/Edge
    windows before first composite), retry with Win32 PrintWindow(PW_RENDERFULLCONTENT), then foreground
    GDI BitBlt when the window is active. Returns (image, engine_name, blank_client_warning).
    """
    try:
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        import vision_tools
        if not vision_tools.is_blank_window_frame(im):
            return im, "agent_desktop", False

        hwnd = int(str(win.get("id") or "").removeprefix("w-"))
        try:
            pw_im = vision_tools.capture_window_pil(hwnd)
            if not vision_tools.is_blank_window_frame(pw_im):
                return pw_im, "win32_printwindow_dwm", False
        except Exception:
            pass

        if user32.GetForegroundWindow() == hwnd:
            wb = win.get("bounds") or {}
            wx = int(round(float(wb.get("x", 0))))
            wy = int(round(float(wb.get("y", 0))))
            ww = int(round(float(wb.get("width", im.width))))
            wh = int(round(float(wb.get("height", im.height))))
            if ww > 10 and wh > 10:
                try:
                    gdi_im = vision_tools.capture_region_pil(wx, wy, ww, wh)
                    if not vision_tools.is_blank_window_frame(gdi_im):
                        return gdi_im, "win32_gdi_foreground_fallback", False
                except Exception:
                    pass

        return im, "agent_desktop", True
    except Exception:
        return im, "agent_desktop", False


# ---------------------------------------------------------------------------
# Subcommand 1: annotate
# ---------------------------------------------------------------------------
def cmd_annotate(args):
    t0 = time.perf_counter()
    _maybe_sweep_temp_files()
    win = None
    if not args.screen:
        win = resolve_window(args.window_id, args.app)
        if not win:
            return _finish({"ok": False, "error": "Target window not found. Run agent-desktop list-windows first."}, 1)

    ts = int(time.time() * 1000)
    raw_png = TEMP_DIR / f"raw_{ts}.png"
    out_img = Path(args.out) if args.out else (TEMP_DIR / f"annotated_{ts}.jpg")
    out_img.parent.mkdir(parents=True, exist_ok=True)

    im = None
    applied_region = None
    crop_ocr_png = None
    ocr_source_png = None
    capture_engine = "agent_desktop"
    blank_client_warning = False

    # 1. Capture screenshot (fast GDI path when --screen; agent-desktop when capturing a specific window)
    if args.screen:
        try:
            im, wx, wy, ww, wh, applied_region = _fast_capture_screen(
                getattr(args, "screen_index", 0), getattr(args, "region", None)
            )
            img_w, img_h = im.size
            scale_x = (img_w / ww) if ww > 0 else 1.0
            scale_y = (img_h / wh) if wh > 0 else 1.0
            capture_engine = "win32_gdi"
        except ValueError as exc:
            return _finish({"ok": False, "error": str(exc)}, 1)
        except Exception:
            im = None
    elif win is not None:
        try:
            fg_fast = _fast_capture_foreground_window(win, getattr(args, "region", None))
            if fg_fast is not None:
                im, wx, wy, ww, wh, applied_region = fg_fast
                img_w, img_h = im.size
                scale_x = (img_w / ww) if ww > 0 else 1.0
                scale_y = (img_h / wh) if wh > 0 else 1.0
                capture_engine = "win32_gdi_window"
        except ValueError as exc:
            return _finish({"ok": False, "error": str(exc)}, 1)
        except Exception:
            im = None

    if im is None:
        shot_cmd = ["screenshot"]
        if args.screen:
            shot_cmd += ["--screen", str(args.screen_index)]
        else:
            shot_cmd += ["--window-id", win["id"]]
        shot_cmd.append(str(raw_png))
        shot_res = run_agent_desktop(shot_cmd)
        if not shot_res.get("ok") or not raw_png.exists():
            return _finish({"ok": False, "stage": "screenshot", "detail": shot_res}, 1)

        im = Image.open(raw_png).convert("RGB")
        ocr_source_png = raw_png
        if win:
            im, capture_engine, blank_client_warning = _recover_blank_window_capture(im, win)
            if capture_engine != "agent_desktop":
                ocr_source_png = None
        img_w, img_h = im.size

        if win:
            wb = win["bounds"]
            wx, wy, ww, wh = float(wb["x"]), float(wb["y"]), float(wb["width"]), float(wb["height"])
        else:
            wx, wy, ww, wh = _screen_origin_bounds(getattr(args, "screen_index", 0), img_w, img_h)

        scale_x = (img_w / ww) if ww > 0 else 1.0
        scale_y = (img_h / wh) if wh > 0 else 1.0

        if getattr(args, "region", None):
            rx, ry, rw, rh = [float(v) for v in args.region.split(",")]
            if rw <= 0 or rh <= 0:
                return _finish({"ok": False, "error": "Region width and height must be positive."}, 1)
            cx1 = max(0, min(img_w - 1, int(round((rx - wx) * scale_x))))
            cy1 = max(0, min(img_h - 1, int(round((ry - wy) * scale_y))))
            cx2 = max(cx1 + 1, min(img_w, int(round((rx + rw - wx) * scale_x))))
            cy2 = max(cy1 + 1, min(img_h, int(round((ry + rh - wy) * scale_y))))
            im = im.crop((cx1, cy1, cx2, cy2))
            wx = wx + cx1 / scale_x
            wy = wy + cy1 / scale_y
            ww = (cx2 - cx1) / scale_x
            wh = (cy2 - cy1) / scale_y
            img_w, img_h = im.size
            scale_x = (img_w / ww) if ww > 0 else 1.0
            scale_y = (img_h / wh) if wh > 0 else 1.0
            applied_region = [int(round(wx)), int(round(wy)), int(round(ww)), int(round(wh))]
            crop_ocr_png = TEMP_DIR / f"crop_{ts}.png"
            im.save(crop_ocr_png)
            ocr_source_png = crop_ocr_png

    ocr_base_im = im if ocr_source_png is None else None
    ocr_src_w, ocr_src_h = img_w, img_h
    zoom = float(getattr(args, "zoom", 1.0) or 1.0)
    if zoom < 1.0 or zoom > 3.0:
        zoom = max(1.0, min(3.0, zoom))
    if zoom != 1.0:
        im = im.resize((int(round(img_w * zoom)), int(round(img_h * zoom))), Image.Resampling.LANCZOS)
        img_w, img_h = im.size
        scale_x = (img_w / ww) if ww > 0 else 1.0
        scale_y = (img_h / wh) if wh > 0 else 1.0

    max_width = getattr(args, "max_width", None)
    if max_width and max_width > 0 and img_w > max_width:
        ratio = max_width / float(img_w)
        im = im.resize((int(max_width), max(1, int(round(img_h * ratio)))), Image.Resampling.LANCZOS)
        img_w, img_h = im.size
        scale_x = (img_w / ww) if ww > 0 else 1.0
        scale_y = (img_h / wh) if wh > 0 else 1.0

    # 2. Capture UIA snapshot with bounds (unless --screen without window)
    uia_items = []
    snapshot_id = None
    uia_error = None
    if win:
        snap_cmd = ["snapshot", "--window-id", win["id"], "--include-bounds", "--interactive-only", "--compact"]
        if args.max_depth:
            snap_cmd += ["--max-depth", str(args.max_depth)]
        snap_res = run_agent_desktop(snap_cmd)
        if not snap_res.get("ok"):
            uia_error = snap_res.get("error") or {"code": "UIA_FAILED", "message": "UIA snapshot failed."}
        else:
            sdata = snap_res.get("data", {})
            snapshot_id = sdata.get("snapshot_id")

            def walk(node):
                if isinstance(node, dict):
                    ref = node.get("ref_id")
                    b = node.get("bounds")
                    if ref and isinstance(b, dict) and b.get("width", 0) > 2 and b.get("height", 0) > 2:
                        # Convert screen bounds to image pixel coordinates
                        px = (float(b["x"]) - wx) * scale_x
                        py = (float(b["y"]) - wy) * scale_y
                        pw = float(b["width"]) * scale_x
                        ph = float(b["height"]) * scale_y
                        # Only keep controls visible inside this window image
                        if px + pw > 0 and py + ph > 0 and px < img_w and py < img_h:
                            cx = int(round(float(b["x"]) + float(b["width"]) / 2))
                            cy = int(round(float(b["y"]) + float(b["height"]) / 2))
                            nid = node.get("native_id")
                            bx1 = max(0.0, px)
                            by1 = max(0.0, py)
                            bx2 = min(float(img_w), px + pw)
                            by2 = min(float(img_h), py + ph)
                            uia_items.append(
                                {
                                    "ref_id": ref,
                                    "role": node.get("role", ""),
                                    "name": node.get("name", ""),
                                    "automation_id": nid.get("value") if isinstance(nid, dict) else None,
                                    "actions": node.get("available_actions", []),
                                    "screen_center": [cx, cy],
                                    "screen_bounds": [int(round(b["x"])), int(round(b["y"])), int(round(b["width"])), int(round(b["height"]))],
                                    "_pixel_box": [bx1, by1, max(1.0, bx2 - bx1), max(1.0, by2 - by1)],
                                }
                            )
                    for child in node.get("children", []):
                        walk(child)

            walk(sdata.get("tree"))

    # Count non-titlebar client controls to decide whether auto-OCR should kick in
    chrome_aids = {"Minimize-Restore", "Maximize-Restore", "Close", "SystemMenuBar", "TitleBar"}
    client_uia_count = sum(
        1 for it in uia_items
        if it.get("automation_id") not in chrome_aids and it.get("name") not in ("系统", "最小化", "最大化", "关闭", "Minimize", "Maximize", "Close")
    )

    should_ocr = args.ocr or (args.auto_ocr and client_uia_count <= 2)
    ocr_items = []
    ocr_lang_used = None
    if should_ocr:
        if ocr_source_png is None and ocr_base_im is not None:
            crop_ocr_png = TEMP_DIR / f"gdi_ocr_{ts}.png"
            ocr_base_im.save(crop_ocr_png)
            ocr_source_png = crop_ocr_png
        ocr_res = run_win_ocr(ocr_source_png, lang=args.lang)
        if ocr_res.get("ok"):
            ocr_lang_used = ocr_res.get("lang")
            ocr_sx = (img_w / float(ocr_src_w)) if ocr_src_w > 0 else 1.0
            ocr_sy = (img_h / float(ocr_src_h)) if ocr_src_h > 0 else 1.0
            raw_matches = match_ocr_query(ocr_res, None)
            uia_pboxes = [it["_pixel_box"] for it in uia_items]
            drawn_ocr_boxes = []
            idx_t = 1
            for m in raw_matches:
                mpb = m["pixel_box"]
                pb = [mpb[0] * ocr_sx, mpb[1] * ocr_sy, mpb[2] * ocr_sx, mpb[3] * ocr_sy]
                # Skip OCR lines that heavily overlap an already-labeled UIA box (unless --ocr explicitly forced)
                if not args.ocr and any(_box_iou(pb, ub) > 0.65 for ub in uia_pboxes):
                    continue
                # Avoid drawing two overlapping OCR boxes for the same button from dual passes
                if any(_box_iou(pb, ob) > 0.50 for ob in drawn_ocr_boxes):
                    continue
                drawn_ocr_boxes.append(pb)
                sx1 = wx + pb[0] / scale_x
                sy1 = wy + pb[1] / scale_y
                sw = pb[2] / scale_x
                sh = pb[3] / scale_y
                ocr_items.append(
                    {
                        "id": f"T{idx_t}",
                        "text": m["text"],
                        "screen_center": [int(round(sx1 + sw / 2)), int(round(sy1 + sh / 2))],
                        "screen_bounds": [int(round(sx1)), int(round(sy1)), int(round(sw)), int(round(sh))],
                        "_pixel_box": pb,
                    }
                )
                idx_t += 1

    # 3. Draw annotations
    badge_font = _load_font(14)
    grid_font = _load_font(11)
    draw_boxes = getattr(args, "draw_boxes", True)

    if args.grid:
        im = _draw_grid(im, grid_font, wx, wy, scale_x, scale_y)
    draw = ImageDraw.Draw(im)

    for i, it in enumerate(uia_items, 1):
        it["id"] = str(i)
        color = UIA_PALETTE[(i - 1) % len(UIA_PALETTE)]
        x, y, w, h = it.pop("_pixel_box")
        if draw_boxes:
            x2, y2 = min(img_w - 1, x + w), min(img_h - 1, y + h)
            draw.rectangle([x, y, x2, y2], outline=color, width=2)
            _draw_badge(draw, badge_font, str(i), x, y, x2, y2, color, img_w, img_h)

    for it in ocr_items:
        x, y, w, h = it.pop("_pixel_box")
        if draw_boxes:
            x2, y2 = min(img_w - 1, x + w), min(img_h - 1, y + h)
            draw.rectangle([x, y, x2, y2], outline=OCR_COLOR, width=2)
            _draw_badge(draw, badge_font, it["id"], x, y, x2, y2, OCR_COLOR, img_w, img_h)

    if out_img.suffix.lower() in (".jpg", ".jpeg"):
        im.save(out_img, format="JPEG", quality=88)
    else:
        im.save(out_img, format="PNG")

    for p_clean in (raw_png, crop_ocr_png):
        if p_clean and p_clean.exists():
            try:
                p_clean.unlink()
            except Exception:
                pass

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    result = {
        "ok": True,
        "elapsed_ms": elapsed_ms,
        "capture_engine": capture_engine,
        "image_path": str(out_img),
        "image_size": [img_w, img_h],
        "image_kb": round(out_img.stat().st_size / 1024, 1),
        "region": applied_region,
        "zoom": zoom,
        "window": {
            "id": win["id"],
            "title": win.get("title"),
            "app_name": win.get("app_name"),
            "bounds": win.get("bounds"),
        }
        if win
        else None,
        "snapshot_id": snapshot_id,
        "uia_count": len(uia_items),
        "client_uia_count": client_uia_count,
        "ocr_triggered": should_ocr,
        "ocr_lang": ocr_lang_used,
        "ocr_count": len(ocr_items),
        "uia_elements": uia_items,
        "ocr_elements": ocr_items,
    }
    if blank_client_warning:
        result["blank_client_warning"] = True
        result["blank_client_hint"] = "Window client area appears unpainted/solid; focus the window or use screen=True if it is a background hardware-accelerated window."
    if uia_error is not None:
        result["uia_error"] = uia_error
    return _finish(result, 0)


# ---------------------------------------------------------------------------
# Subcommand 2: ocr-find
# ---------------------------------------------------------------------------
def cmd_ocr_find(args):
    t0 = time.perf_counter()
    _maybe_sweep_temp_files()
    win = None
    tmp_shot = None
    gdi_captured = False

    if args.image:
        img_path = Path(args.image)
        if not img_path.exists():
            return _finish({"ok": False, "error": f"Image not found: {img_path}"}, 1)
        im = Image.open(img_path)
        img_w, img_h = im.size
        if args.offset:
            ox, oy = [float(v) for v in args.offset.split(",")]
        else:
            ox, oy = 0.0, 0.0
        wx, wy, ww, wh = ox, oy, float(img_w), float(img_h)
    elif args.screen:
        ts = int(time.time() * 1000)
        tmp_shot = TEMP_DIR / f"ocr_shot_{ts}.png"
        try:
            im, wx, wy, ww, wh, _ = _fast_capture_screen(
                getattr(args, "screen_index", 0), getattr(args, "region", None)
            )
            im.save(tmp_shot)
            img_path = tmp_shot
            img_w, img_h = im.size
            gdi_captured = True
        except ValueError as exc:
            return _finish({"ok": False, "error": str(exc)}, 1)
        except Exception:
            shot_res = run_agent_desktop(["screenshot", "--screen", str(args.screen_index), str(tmp_shot)])
            if not shot_res.get("ok") or not tmp_shot.exists():
                return _finish({"ok": False, "stage": "screenshot", "detail": shot_res}, 1)
            img_path = tmp_shot
            im = Image.open(img_path)
            img_w, img_h = im.size
            wx, wy, ww, wh = _screen_origin_bounds(getattr(args, "screen_index", 0), img_w, img_h)
    else:
        ts = int(time.time() * 1000)
        tmp_shot = TEMP_DIR / f"ocr_shot_{ts}.png"
        win = resolve_window(args.window_id, args.app)
        if not win:
            return _finish({"ok": False, "error": "Target window not found."}, 1)
        fg_fast = None
        try:
            fg_fast = _fast_capture_foreground_window(win, getattr(args, "region", None))
        except ValueError as exc:
            return _finish({"ok": False, "error": str(exc)}, 1)
        except Exception:
            fg_fast = None
        if fg_fast is not None:
            im, wx, wy, ww, wh, _ = fg_fast
            im.save(tmp_shot)
            img_path = tmp_shot
            img_w, img_h = im.size
            gdi_captured = True
        else:
            shot_res = run_agent_desktop(["screenshot", "--window-id", win["id"], str(tmp_shot)])
            if not shot_res.get("ok") or not tmp_shot.exists():
                return _finish({"ok": False, "stage": "screenshot", "detail": shot_res}, 1)
            img_path = tmp_shot
            im = Image.open(img_path)
            img_w, img_h = im.size
            wb = win["bounds"]
            wx, wy, ww, wh = float(wb["x"]), float(wb["y"]), float(wb["width"]), float(wb["height"])

    scale_x = (img_w / ww) if ww > 0 else 1.0
    scale_y = (img_h / wh) if wh > 0 else 1.0

    crop_ocr_tmp = None
    if getattr(args, "region", None) and not gdi_captured:
        rx, ry, rw, rh = [float(v) for v in args.region.split(",")]
        if rw <= 0 or rh <= 0:
            return _finish({"ok": False, "error": "Region width and height must be positive."}, 1)
        cx1 = max(0, min(img_w - 1, int(round((rx - wx) * scale_x))))
        cy1 = max(0, min(img_h - 1, int(round((ry - wy) * scale_y))))
        cx2 = max(cx1 + 1, min(img_w, int(round((rx + rw - wx) * scale_x))))
        cy2 = max(cy1 + 1, min(img_h, int(round((ry + rh - wy) * scale_y))))
        cropped = im.convert("RGB").crop((cx1, cy1, cx2, cy2))
        wx = wx + cx1 / scale_x
        wy = wy + cy1 / scale_y
        ww = (cx2 - cx1) / scale_x
        wh = (cy2 - cy1) / scale_y
        img_w, img_h = cropped.size
        crop_ocr_tmp = TEMP_DIR / f"ocr_crop_{int(time.time()*1000)}.png"
        cropped.save(crop_ocr_tmp)
        img_path = crop_ocr_tmp
        scale_x = (img_w / ww) if ww > 0 else 1.0
        scale_y = (img_h / wh) if wh > 0 else 1.0

    try:
        langs = ["zh-Hans-CN", "en-US"] if args.lang == "both" else [args.lang]
        dedup_overlap = bool(getattr(args, "dedup_overlap", False) or not args.query)
        matches = []
        used_lang = None
        last_ocr = None
        for lg in langs:
            ocr_res = run_win_ocr(img_path, lang=lg, dedup_overlap=dedup_overlap)
            last_ocr = ocr_res
            if not ocr_res.get("ok"):
                continue
            used_lang = ocr_res.get("lang")
            matches = match_ocr_query(ocr_res, args.query)
            if matches:
                break

        enriched = []
        for m in matches:
            px, py, pw, ph = m["pixel_box"]
            sx = wx + px / scale_x
            sy = wy + py / scale_y
            sw = pw / scale_x
            sh = ph / scale_y
            enriched.append(
                {
                    "text": m["text"],
                    "line_text": m.get("line_text", m["text"]),
                    "fuzzy": m.get("fuzzy", False),
                    "score": m.get("score", 1.0),
                    "screen_center": [int(round(sx + sw / 2)), int(round(sy + sh / 2))],
                    "screen_bounds": [int(round(sx)), int(round(sy)), int(round(sw)), int(round(sh))],
                    "pixel_bounds": [int(round(px)), int(round(py)), int(round(pw)), int(round(ph))],
                }
            )

        click_result = None
        if (args.click or args.double_click or args.right_click) and enriched:
            idx = max(0, min(args.index, len(enriched) - 1))
            cx, cy = enriched[idx]["screen_center"]
            click_cmd = ["--headed", "mouse-click", "--xy", f"{cx},{cy}"]
            if args.double_click:
                click_cmd += ["--count", "2"]
            elif args.right_click:
                click_cmd += ["--button", "right"]
            click_result = run_agent_desktop(click_cmd)

        out = {
            "ok": True,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "lang": used_lang,
            "query": args.query,
            "match_count": len(enriched),
            "matches": enriched,
            "click_result": click_result,
        }
        if last_ocr and not last_ocr.get("ok"):
            out["ok"] = False
            out["error"] = last_ocr.get("error")
        return _finish(out, 0 if out["ok"] else 1)
    finally:
        for p_clean in (tmp_shot, crop_ocr_tmp):
            if p_clean and p_clean.exists():
                try:
                    p_clean.unlink()
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Subcommand 3: smart-input (UIA set-value first -> Lossless Clipboard Paste)
# ---------------------------------------------------------------------------
def cmd_smart_input(args):
    t0 = time.perf_counter()
    if args.text_file:
        text = Path(args.text_file).read_text(encoding="utf-8")
    elif args.text is not None:
        text = args.text
    else:
        return _finish({"ok": False, "error": "Provide --text or --text-file"}, 1)

    def press(combo):
        cmd = ["--headed", "press"]
        if args.window_id:
            expected = int(args.window_id.removeprefix("w-"))
            if user32.GetForegroundWindow() != expected:
                return {"ok": False, "error": "The selected window is no longer foreground."}
            cmd += ["--window-id", args.window_id]
        return run_agent_desktop([*cmd, combo])

    uia_attempt = None
    mode = str(getattr(args, "mode", "auto") or "auto").strip().lower()
    is_focused_mode = bool(getattr(args, "focused", False))

    # Path 0: Direct Win32 KEYEVENTF_UNICODE typing (zero clipboard touch; works in password boxes / RDP / terminals)
    if mode == "unicode_type":
        if not args.ref and not args.xy and not is_focused_mode:
            return _finish({"ok": False, "error": "Provide --ref, --xy, or --focused for mode='unicode_type'."}, 1)
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        import win32_input

        target_xy = None
        if args.xy:
            tx, ty = [int(round(float(v))) for v in args.xy.split(",")]
            target_xy = (tx, ty)
        elif args.ref:
            b_res = run_agent_desktop(["get", args.ref, "--property", "bounds"])
            b = b_res.get("data", {}).get("value") if b_res.get("ok") else None
            if isinstance(b, dict) and b.get("width", 0) > 0:
                target_xy = (int(round(b["x"] + b["width"] / 2)), int(round(b["y"] + b["height"] / 2)))

        top_hwnd = None
        if args.window_id and args.window_id.startswith("w-"):
            try:
                top_hwnd = int(args.window_id.split("-", 1)[1])
            except ValueError:
                pass

        focus_win_res = None
        focus_res = None
        clear_res = None
        if args.window_id and (not top_hwnd or user32.GetForegroundWindow() != top_hwnd):
            focus_win_res = run_agent_desktop(["--headed", "focus-window", "--window-id", args.window_id])
            time.sleep(0.06)

        if args.ref:
            focus_res = run_agent_desktop(["--headed", "focus", args.ref])
            if not focus_res.get("ok") and target_xy:
                focus_res = win32_input.mouse_click(target_xy[0], target_xy[1])
        elif target_xy and not is_focused_mode:
            focus_res = win32_input.mouse_click(target_xy[0], target_xy[1])

        time.sleep(0.05)
        if args.clear:
            r_sel = win32_input.press_key("ctrl+a")
            time.sleep(0.04)
            r_del = win32_input.press_key("backspace")
            clear_res = {"select_all": r_sel, "backspace": r_del}
            time.sleep(0.04)

        char_delay = int(getattr(args, "char_delay_ms", 0) or 0)
        cancel_cb = None
        try:
            import gui_overlay as _go
            cancel_cb = _go.check_cancelled
        except Exception:
            cancel_cb = None
        type_res = win32_input.type_unicode(
            text, delay_ms=char_delay, press_enter=bool(args.enter), cancel_check=cancel_cb
        )
        return _finish(
            {
                "ok": bool(type_res.get("ok")),
                "method": "win32_unicode_type",
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                "clipboard_touched": False,
                "focus_window_result": focus_win_res,
                "focus_result": focus_res,
                "clear_result": clear_res,
                "type_result": type_res,
            },
            0 if type_res.get("ok") else 1,
        )

    # Path 1: Semantic headless UIA set-value (no cursor, no focus steal, no clipboard!)
    if args.ref and not args.force_paste and mode in ("auto", "uia"):
        uia_attempt = run_agent_desktop(["set-value", args.ref, text])
        if uia_attempt.get("ok"):
            enter_res = None
            if args.enter:
                if args.headed_fallback:
                    run_agent_desktop(["--headed", "focus", args.ref])
                    enter_res = press("return")
                else:
                    enter_res = {"skipped": True, "reason": "Pass --headed-fallback to send Enter key"}
            return _finish(
                {
                    "ok": True,
                    "method": "uia_set_value",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "clipboard_touched": False,
                    "uia_result": uia_attempt,
                    "enter_result": enter_res,
                },
                0,
            )
        if mode == "uia" or not args.headed_fallback:
            return _finish(
                {
                    "ok": False,
                    "method": "uia_set_value_failed",
                    "hint": "Re-run with --headed-fallback (mode='auto'/'paste') or mode='unicode_type'.",
                    "uia_result": uia_attempt,
                },
                1,
            )

    # Path 2: Lossless Clipboard Backup -> Focus/Click (or keep current focus) -> Ctrl+V (or WM_PASTE fallback) -> Restore Clipboard
    if not args.ref and not args.xy and not is_focused_mode:
        return _finish({"ok": False, "error": "Provide --ref, --xy, or --focused"}, 1)

    # Helper for headless Win32 WM_PASTE fallback when foreground focus is unavailable
    WM_PASTE = 0x0302
    EM_SETSEL = 0x00B1

    def try_win32_wm_paste(screen_x: int, screen_y: int, clear_first: bool, top_hwnd: int | None) -> dict:
        target_hwnd = None
        if top_hwnd:
            pt = wintypes.POINT(screen_x, screen_y)
            user32.ScreenToClient(wintypes.HWND(top_hwnd), ctypes.byref(pt))
            child = user32.RealChildWindowFromPoint(wintypes.HWND(top_hwnd), pt)
            if child and child != top_hwnd:
                target_hwnd = child
        if not target_hwnd:
            pt = wintypes.POINT(screen_x, screen_y)
            target_hwnd = user32.WindowFromPoint(pt)
        if not target_hwnd:
            return {"ok": False, "reason": "No Win32 child HWND found at target point"}
        if top_hwnd and (user32.GetAncestor(target_hwnd, 2) or target_hwnd) != top_hwnd:
            return {"ok": False, "reason": "The paste target is outside the selected window"}
        if clear_first:
            user32.SendMessageW(wintypes.HWND(target_hwnd), EM_SETSEL, 0, -1)
        user32.SendMessageW(wintypes.HWND(target_hwnd), WM_PASTE, 0, 0)
        return {"ok": True, "mechanism": "win32_wm_paste", "hwnd": int(target_hwnd)}

    skip_backup = bool(getattr(args, "no_clipboard_backup", False))
    backup: dict[int, bytes] = {}
    backup_sequence = 0
    if not skip_backup:
        try:
            backup, backup_sequence = clipboard_backup()
        except (OSError, RuntimeError) as exc:
            return _finish({"ok": False, "error": str(exc), "clipboard_touched": False}, 1)
    had_backup = bool(backup)
    backup_formats = list(backup.keys())
    focus_win_res = None
    focus_res = None
    clear_res = None
    paste_res = None
    enter_res = None
    wm_paste_res = None
    verified_after = None
    actual_after = None
    restored = False
    temporary_written = False
    target_xy = None

    # Resolve target center coordinates from --xy or --ref bounds
    if args.xy:
        tx, ty = [int(round(float(v))) for v in args.xy.split(",")]
        target_xy = (tx, ty)
    elif args.ref:
        b_res = run_agent_desktop(["get", args.ref, "--property", "bounds"])
        b = b_res.get("data", {}).get("value") if b_res.get("ok") else None
        if isinstance(b, dict) and b.get("width", 0) > 0:
            target_xy = (int(round(b["x"] + b["width"] / 2)), int(round(b["y"] + b["height"] / 2)))

    top_hwnd = None
    if args.window_id and args.window_id.startswith("w-"):
        try:
            top_hwnd = int(args.window_id.split("-", 1)[1])
        except ValueError:
            pass

    def click_at_target():
        x, y = target_xy
        if top_hwnd:
            handle = user32.WindowFromPoint(wintypes.POINT(x, y))
            if not handle or (user32.GetAncestor(handle, 2) or handle) != top_hwnd:
                return {"ok": False, "error": "The point is no longer in the selected window."}
        return run_agent_desktop(["--headed", "mouse-click", f"--xy={x},{y}"])

    clipboard_owner = _clipboard_owner_window()
    try:
        # Step 1: Optionally activate target window first (skip if already foreground to preserve inner caret)
        if args.window_id and (not top_hwnd or user32.GetForegroundWindow() != top_hwnd):
            focus_win_res = run_agent_desktop(["--headed", "focus-window", "--window-id", args.window_id])

        # Step 2: Focus or click target control (skipped in --focused mode to preserve active caret)
        focus_ok = False
        if is_focused_mode and not args.ref and not target_xy:
            focus_ok = True
        elif args.ref:
            focus_res = run_agent_desktop(["--headed", "focus", args.ref])
            focus_ok = bool(focus_res.get("ok"))
            if not focus_ok and target_xy:
                focus_res = click_at_target()
                focus_ok = bool(focus_res.get("ok"))
        elif target_xy:
            focus_res = click_at_target()
            focus_ok = bool(focus_res.get("ok"))

        time.sleep(0.06)

        # Step 3: Put exact UTF-16 Unicode text onto clipboard
        if skip_backup:
            clipboard_write_text(text)
        else:
            clipboard_set_text(text, backup, backup_sequence, clipboard_owner)
        temporary_written = True
        time.sleep(0.03)

        # Step 4: Try standard physical Ctrl+V if foreground focus succeeded (works on Electron/WeChat/Chrome/Qt/all apps)
        if (focus_ok or not target_xy) and (not top_hwnd or user32.GetForegroundWindow() == top_hwnd):
            if args.clear:
                r_sel = press("ctrl+a")
                time.sleep(0.04)
                r_del = press("backspace") if r_sel.get("ok") else {"ok": False}
                clear_res = {"select_all": r_sel, "backspace": r_del}
                time.sleep(0.04)
            if not args.clear or (r_sel.get("ok") and r_del.get("ok")):
                paste_res = press("ctrl+v")
            time.sleep(max(0.05, args.paste_delay_ms / 1000.0))
        elif target_xy:
            # A Win32 fallback remains scoped to the same window handle.
            wm_paste_res = try_win32_wm_paste(target_xy[0], target_xy[1], args.clear, top_hwnd)
            time.sleep(max(0.05, args.paste_delay_ms / 1000.0))

        # Step 5: Verify readback if --ref is available
        if args.ref:
            v_res = run_agent_desktop(["get", args.ref, "--property", "value"])
            if v_res.get("ok"):
                actual_after = v_res.get("data", {}).get("value")
                verified_after = (actual_after == text) or (not args.clear and text in str(actual_after or ""))
                # If physical Ctrl+V did not land and we haven't tried WM_PASTE yet, try WM_PASTE now!
                if not verified_after and wm_paste_res is None and target_xy:
                    wm_paste_res = try_win32_wm_paste(target_xy[0], target_xy[1], args.clear, top_hwnd)
                    time.sleep(max(0.05, args.paste_delay_ms / 1000.0))
                    v_res2 = run_agent_desktop(["get", args.ref, "--property", "value"])
                    if v_res2.get("ok"):
                        actual_after = v_res2.get("data", {}).get("value")
                        verified_after = (actual_after == text) or (not args.clear and text in str(actual_after or ""))

        if args.enter:
            enter_res = press("return")
    finally:
        try:
            if temporary_written and not skip_backup:
                restored = clipboard_restore(backup, clipboard_owner)
        finally:
            user32.DestroyWindow(clipboard_owner)

    if verified_after is not None:
        ok = verified_after
    else:
        ok = bool((paste_res and paste_res.get("ok")) or (wm_paste_res and wm_paste_res.get("ok")))

    if wm_paste_res and wm_paste_res.get("ok") and not (paste_res and paste_res.get("ok")):
        method = "clipboard_wm_paste"
    elif is_focused_mode and not args.ref and not target_xy:
        method = "clipboard_paste_focused"
    else:
        method = "clipboard_paste"
    return _finish(
        {
            "ok": ok,
            "method": method,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "clipboard_touched": True,
            "clipboard_had_backup": had_backup,
            "clipboard_backup_formats": backup_formats,
            "clipboard_restored": restored,
            "clipboard_newer_copy_preserved": temporary_written and not restored,
            "verified_after_paste": verified_after,
            "actual_after_paste": actual_after,
            "uia_attempt": uia_attempt,
            "focus_window_result": focus_win_res,
            "focus_result": focus_res,
            "clear_result": clear_res,
            "paste_result": paste_res,
            "wm_paste_result": wm_paste_res,
            "enter_result": enter_res,
        },
        0 if ok else 1,
    )


# ---------------------------------------------------------------------------
# Subcommand 4: screenshot (lightweight raw capture, zero UIA/OCR overhead)
# ---------------------------------------------------------------------------
def cmd_screenshot(args):
    t0 = time.perf_counter()
    _maybe_sweep_temp_files()
    win = None
    if not args.screen:
        win = resolve_window(args.window_id, args.app)
        if not win:
            return _finish({"ok": False, "error": "Target window not found. Run agent-desktop list-windows first."}, 1)

    ts = int(time.time() * 1000)
    raw_png = TEMP_DIR / f"shot_raw_{ts}.png"
    out_img = Path(args.out) if args.out else (TEMP_DIR / f"shot_{ts}.jpg")
    out_img.parent.mkdir(parents=True, exist_ok=True)

    im = None
    applied_region = None
    capture_engine = "agent_desktop"
    blank_client_warning = False

    if args.screen:
        try:
            im, wx, wy, ww, wh, applied_region = _fast_capture_screen(
                getattr(args, "screen_index", 0), getattr(args, "region", None)
            )
            img_w, img_h = im.size
            scale_x = (img_w / ww) if ww > 0 else 1.0
            scale_y = (img_h / wh) if wh > 0 else 1.0
            capture_engine = "win32_gdi"
        except ValueError as exc:
            return _finish({"ok": False, "error": str(exc)}, 1)
        except Exception:
            im = None
    elif win is not None:
        try:
            fg_fast = _fast_capture_foreground_window(win, getattr(args, "region", None))
            if fg_fast is not None:
                im, wx, wy, ww, wh, applied_region = fg_fast
                img_w, img_h = im.size
                scale_x = (img_w / ww) if ww > 0 else 1.0
                scale_y = (img_h / wh) if wh > 0 else 1.0
                capture_engine = "win32_gdi_window"
        except ValueError as exc:
            return _finish({"ok": False, "error": str(exc)}, 1)
        except Exception:
            im = None

    try:
        if im is None:
            shot_cmd = ["screenshot"]
            if args.screen:
                shot_cmd += ["--screen", str(args.screen_index)]
            else:
                shot_cmd += ["--window-id", win["id"]]
            shot_cmd.append(str(raw_png))
            shot_res = run_agent_desktop(shot_cmd)
            if not shot_res.get("ok") or not raw_png.exists():
                return _finish({"ok": False, "stage": "screenshot", "detail": shot_res}, 1)

            im = Image.open(raw_png).convert("RGB")
            if win:
                im, capture_engine, blank_client_warning = _recover_blank_window_capture(im, win)
            img_w, img_h = im.size
            if win:
                wb = win["bounds"]
                wx, wy, ww, wh = float(wb["x"]), float(wb["y"]), float(wb["width"]), float(wb["height"])
            else:
                wx, wy, ww, wh = _screen_origin_bounds(getattr(args, "screen_index", 0), img_w, img_h)
            scale_x = (img_w / ww) if ww > 0 else 1.0
            scale_y = (img_h / wh) if wh > 0 else 1.0

            if getattr(args, "region", None):
                rx, ry, rw, rh = [float(v) for v in args.region.split(",")]
                if rw <= 0 or rh <= 0:
                    return _finish({"ok": False, "error": "Region width and height must be positive."}, 1)
                cx1 = max(0, min(img_w - 1, int(round((rx - wx) * scale_x))))
                cy1 = max(0, min(img_h - 1, int(round((ry - wy) * scale_y))))
                cx2 = max(cx1 + 1, min(img_w, int(round((rx + rw - wx) * scale_x))))
                cy2 = max(cy1 + 1, min(img_h, int(round((ry + rh - wy) * scale_y))))
                im = im.crop((cx1, cy1, cx2, cy2))
                wx = wx + cx1 / scale_x
                wy = wy + cy1 / scale_y
                ww = (cx2 - cx1) / scale_x
                wh = (cy2 - cy1) / scale_y
                img_w, img_h = im.size
                scale_x = (img_w / ww) if ww > 0 else 1.0
                scale_y = (img_h / wh) if wh > 0 else 1.0
                applied_region = [int(round(wx)), int(round(wy)), int(round(ww)), int(round(wh))]

        orig_size = [img_w, img_h]
        zoom = float(getattr(args, "zoom", 1.0) or 1.0)
        zoom = max(1.0, min(3.0, zoom))
        if zoom != 1.0:
            im = im.resize((int(round(img_w * zoom)), int(round(img_h * zoom))), Image.Resampling.LANCZOS)
            img_w, img_h = im.size
            scale_x = (img_w / ww) if ww > 0 else 1.0
            scale_y = (img_h / wh) if wh > 0 else 1.0

        max_width = getattr(args, "max_width", None)
        if max_width and max_width > 0 and img_w > max_width:
            ratio = max_width / float(img_w)
            im = im.resize((int(max_width), max(1, int(round(img_h * ratio)))), Image.Resampling.LANCZOS)
            img_w, img_h = im.size
            scale_x = (img_w / ww) if ww > 0 else 1.0
            scale_y = (img_h / wh) if wh > 0 else 1.0

        if getattr(args, "grid", False):
            im = _draw_grid(im, _load_font(11), wx, wy, scale_x, scale_y)

        quality = max(40, min(95, int(getattr(args, "quality", 85) or 85)))
        if out_img.suffix.lower() in (".jpg", ".jpeg"):
            im.save(out_img, format="JPEG", quality=quality)
        else:
            im.save(out_img, format="PNG")
    finally:
        if raw_png.exists():
            try:
                raw_png.unlink()
            except Exception:
                pass

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    result = {
        "ok": True,
        "elapsed_ms": elapsed_ms,
        "capture_engine": capture_engine,
        "image_path": str(out_img),
        "original_size": orig_size,
        "image_size": [img_w, img_h],
        "image_kb": round(out_img.stat().st_size / 1024, 1),
        "screen_bounds": [int(round(wx)), int(round(wy)), int(round(ww)), int(round(wh))],
        "region": applied_region,
        "zoom": zoom,
        "window": {
            "id": win["id"],
            "title": win.get("title"),
            "app_name": win.get("app_name"),
            "bounds": win.get("bounds"),
        }
        if win
        else None,
    }
    if blank_client_warning:
        result["blank_client_warning"] = True
        result["blank_client_hint"] = "Window client area appears unpainted/solid; focus the window or use screen=True if it is a background hardware-accelerated window."
    return _finish(result, 0)


# ---------------------------------------------------------------------------
# UIA Read-Only Document/Window Text Extraction & Multi-Page Overlap Stitcher
# ---------------------------------------------------------------------------
def run_win_uia_text(
    hwnd: int,
    max_chars: int = 30000,
    max_nodes: int = 3000,
    timeout_ms: int = 8000,
    include_links: bool = True,
    include_chrome: bool = False,
) -> dict:
    worker = _get_ps_worker()
    if worker is not None:
        w_res = worker.call(
            "uia_text",
            {
                "hwnd": int(hwnd),
                "max_chars": int(max_chars),
                "max_nodes": int(max_nodes),
                "timeout_ms": int(timeout_ms),
                "include_links": bool(include_links),
                "include_chrome": bool(include_chrome),
            },
            timeout=max(12.0, timeout_ms / 1000.0 + 6.0),
        )
        if isinstance(w_res, dict) and w_res.get("ok"):
            return w_res
    if not WIN_UIA_TEXT_PS1.is_file():
        return {"ok": False, "error": f"win_uia_text.ps1 not found at {WIN_UIA_TEXT_PS1}"}
    cmd = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(WIN_UIA_TEXT_PS1),
        "-Hwnd",
        str(int(hwnd)),
        "-MaxChars",
        str(int(max_chars)),
        "-MaxNodes",
        str(int(max_nodes)),
        "-TimeoutMs",
        str(int(timeout_ms)),
    ]
    if include_links:
        cmd.append("-IncludeLinks")
    if include_chrome:
        cmd.append("-IncludeChrome")
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=max(12.0, timeout_ms / 1000.0 + 6.0),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"UIA text extraction timed out after {timeout_ms}ms."}
    stdout = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    if not stdout:
        return {"ok": False, "error": stderr or f"win_uia_text.ps1 returned empty output (exit {proc.returncode})."}
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        return {"ok": False, "error": stdout[:400], "stderr": stderr[:400]}


def _norm_line(line: str) -> str:
    return re.sub(r"\s+", " ", line).strip()


def stitch_text_pages(pages: list[str]) -> tuple[str, int]:
    """
    Merge consecutive viewport text extracts with line-level overlap deduplication.
    Returns (merged_text, newly_added_lines_on_last_page).
    """
    acc_lines: list[str] = []
    acc_norm: list[str] = []
    last_added = 0

    for page in pages:
        raw_lines = [ln.rstrip() for ln in (page or "").splitlines()]
        cur_lines = [ln for ln in raw_lines if ln.strip()]
        cur_norm = [_norm_line(ln) for ln in cur_lines]
        if not cur_lines:
            last_added = 0
            continue
        if not acc_lines:
            acc_lines.extend(cur_lines)
            acc_norm.extend(cur_norm)
            last_added = len(cur_lines)
            continue

        # Check if the whole page already appears in the recent tail
        tail_window = acc_norm[-max(len(cur_norm) + 20, 80):]
        if len(cur_norm) <= len(tail_window):
            # Exact contiguous subsequence check
            found_sub = False
            span = len(cur_norm)
            for i in range(len(tail_window) - span + 1):
                if tail_window[i : i + span] == cur_norm:
                    found_sub = True
                    break
            if found_sub:
                last_added = 0
                continue

        # Find longest suffix of acc_norm matching a prefix of cur_norm
        max_k = min(len(acc_norm), len(cur_norm), 60)
        overlap = 0
        for k in range(max_k, 0, -1):
            if acc_norm[-k:] == cur_norm[:k]:
                overlap = k
                break

        # Fallback: fuzzy single-line anchor at start of cur_norm if OCR had minor jitter
        if overlap == 0 and len(cur_norm) >= 2:
            tail_tail = acc_norm[-25:]
            for idx_tail in range(len(tail_tail) - 1, -1, -1):
                if tail_tail[idx_tail] == cur_norm[0]:
                    # Check if following lines match at least 60%
                    rem = len(tail_tail) - idx_tail
                    if rem <= len(cur_norm):
                        matches = sum(
                            1 for a, b in zip(tail_tail[idx_tail:], cur_norm[:rem])
                            if a == b or SequenceMatcher(None, a, b).ratio() >= 0.85
                        )
                        if matches / rem >= 0.7:
                            overlap = rem
                            break

        new_lines = cur_lines[overlap:]
        acc_lines.extend(new_lines)
        acc_norm.extend(cur_norm[overlap:])
        last_added = len(new_lines)

    return "\n".join(acc_lines), last_added


# ---------------------------------------------------------------------------
# Subcommand 5: doctor (health check)
# ---------------------------------------------------------------------------
def cmd_doctor(_args):
    status = run_agent_desktop(["status"])
    displays = run_agent_desktop(["list-displays"])
    ocr_langs: list[str] = []
    worker = _get_ps_worker()
    worker_status = None
    if worker is not None:
        w_res = worker.call("ocr_langs", {}, timeout=12.0)
        if isinstance(w_res, dict) and w_res.get("ok"):
            raw_langs = w_res.get("languages") or []
            ocr_langs = [str(s) for s in raw_langs if s] if isinstance(raw_langs, list) else [str(raw_langs)]
        worker_status = worker.status()
    if not ocr_langs:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
                "$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]; "
                "([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag }) -join ','",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        ocr_langs = [s for s in proc.stdout.decode("utf-8", errors="replace").strip().split(",") if s]
    out = {
        "ok": bool(status.get("ok")) and AGENT_DESKTOP_EXE.exists() and WIN_OCR_PS1.exists(),
        "agent_desktop_exe": str(AGENT_DESKTOP_EXE),
        "agent_desktop_version": status.get("data", {}).get("version"),
        "displays": displays.get("data"),
        "ocr_languages": ocr_langs,
        "ps_worker": worker_status,
        "temp_dir": str(TEMP_DIR),
    }
    return _finish(out, 0 if out["ok"] else 1)


class _InProcessArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        if getattr(_INPROCESS_CTX, "capturing", False):
            raise ValueError(message)
        super().error(message)


def build_parser() -> argparse.ArgumentParser:
    parser = _InProcessArgumentParser(
        description="Antigravity Windows GUI Helper (Set-of-Mark + WinRT OCR + Smart Chinese Input)"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    # annotate
    p_ann = sub.add_parser("annotate", help="Capture window/screen with Set-of-Mark UIA boxes and auto/optional WinRT OCR overlay")
    p_ann.add_argument("--window-id", help="Window ID from agent-desktop list-windows (e.g. w-12345)")
    p_ann.add_argument("--app", help="Application image name (e.g. notepad.exe)")
    p_ann.add_argument("--screen", action="store_true", help="Capture full screen instead of a single window")
    p_ann.add_argument("--screen-index", type=int, default=0, help="Display index when using --screen (default: 0)")
    p_ann.add_argument("--out", help="Output annotated JPEG/PNG path")
    p_ann.add_argument("--ocr", action="store_true", help="Always overlay Windows Native OCR boxes")
    p_ann.add_argument("--no-auto-ocr", dest="auto_ocr", action="store_false", default=True, help="Disable auto-OCR fallback when UIA tree is sparse")
    p_ann.add_argument("--lang", default="zh-Hans-CN", help="WinRT OCR language tag (default: zh-Hans-CN)")
    p_ann.add_argument("--grid", action="store_true", help="Overlay absolute-screen coordinate ruler grid")
    p_ann.add_argument("--region", help="Crop to physical screen region x,y,w,h")
    p_ann.add_argument("--zoom", type=float, default=1.0, help="Zoom factor (1.0-3.0) for cropped regions")
    p_ann.add_argument("--max-width", type=int, help="Downsample output width to at most N pixels (e.g. 1280 or 1440)")
    p_ann.add_argument("--no-draw-boxes", dest="draw_boxes", action="store_false", default=True, help="Keep clean image without drawing UIA/OCR boxes")
    p_ann.add_argument("--max-depth", type=int, help="Max UIA tree depth")
    p_ann.set_defaults(func=cmd_annotate)

    # screenshot (lightweight pure capture)
    p_shot = sub.add_parser("screenshot", help="Fast raw window/screen/region JPEG capture with zero UIA/OCR overhead")
    p_shot.add_argument("--window-id", help="Window ID from agent-desktop list-windows")
    p_shot.add_argument("--app", help="Application image name")
    p_shot.add_argument("--screen", action="store_true", help="Capture full screen")
    p_shot.add_argument("--screen-index", type=int, default=0, help="Display index when using --screen (default: 0)")
    p_shot.add_argument("--out", help="Output JPEG/PNG path")
    p_shot.add_argument("--region", help="Crop to physical screen region x,y,w,h")
    p_shot.add_argument("--zoom", type=float, default=1.0, help="Zoom factor (1.0-3.0)")
    p_shot.add_argument("--max-width", type=int, help="Downsample output width to at most N pixels (e.g. 1280 or 1440)")
    p_shot.add_argument("--quality", type=int, default=85, help="JPEG quality (40-95)")
    p_shot.add_argument("--grid", action="store_true", help="Overlay 4-edge physical-screen coordinate ruler + subtle translucent grid")
    p_shot.set_defaults(func=cmd_screenshot)

    # ocr-find
    p_ocr = sub.add_parser("ocr-find", help="Find text via native Windows OCR and optionally click its screen center")
    p_ocr.add_argument("--window-id", help="Window ID from agent-desktop list-windows")
    p_ocr.add_argument("--app", help="Application image name")
    p_ocr.add_argument("--screen", action="store_true", help="Search full screen")
    p_ocr.add_argument("--screen-index", type=int, default=0, help="Display index when using --screen (default: 0)")
    p_ocr.add_argument("--region", help="Restrict OCR to physical screen region x,y,w,h")
    p_ocr.add_argument("--image", help="Search an existing local image file instead of capturing")
    p_ocr.add_argument("--offset", help="Screen origin x,y when using --image (default: 0,0)")
    p_ocr.add_argument("--query", help="Text to search (CJK whitespace normalized; omit to list all OCR lines)")
    p_ocr.add_argument("--lang", default="zh-Hans-CN", help="Language tag: zh-Hans-CN, en-US, or both")
    p_ocr.add_argument("--click", action="store_true", help="Click the matched location (--headed)")
    p_ocr.add_argument("--double-click", action="store_true", help="Double-click the matched location (--headed)")
    p_ocr.add_argument("--right-click", action="store_true", help="Right-click the matched location (--headed)")
    p_ocr.add_argument("--dedup-overlap", action="store_true", help="Drop overlapping white_text pass boxes (clean full-page text extraction)")
    p_ocr.add_argument("--index", type=int, default=0, help="0-based index when multiple matches exist")
    p_ocr.set_defaults(func=cmd_ocr_find)

    # smart-input
    p_in = sub.add_parser("smart-input", help="Type Chinese/Emoji reliably: UIA set-value first, lossless clipboard Ctrl+V fallback")
    p_in.add_argument("--ref", help="Qualified @ref from agent-desktop snapshot (quote in PowerShell!)")
    p_in.add_argument("--window-id", help="Optional window ID (e.g. w-12345) for focus-window and Win32 paste targeting")
    p_in.add_argument("--xy", help="Absolute screen coordinates x,y for self-drawn/OCR inputs")
    p_in.add_argument("--focused", action="store_true", help="Paste directly into the currently focused control without clicking")
    p_in.add_argument("--text", help="Text to insert (UTF-8, supports Chinese & Emoji)")
    p_in.add_argument("--text-file", help="Read UTF-8 text from file (best for multiline/special chars)")
    p_in.add_argument("--clear", action="store_true", help="Clear existing field content first (Ctrl+A + Backspace in paste mode)")
    p_in.add_argument("--enter", action="store_true", help="Press Return after inserting text")
    p_in.add_argument("--headed-fallback", action="store_true", help="Allow physical clipboard Ctrl+V fallback if UIA set-value fails")
    p_in.add_argument("--force-paste", action="store_true", help="Force lossless clipboard Ctrl+V mode directly")
    p_in.add_argument("--mode", choices=("auto", "uia", "paste", "unicode_type"), default="auto", help="Input strategy: auto, uia, paste, or unicode_type (KEYEVENTF_UNICODE, zero clipboard touch)")
    p_in.add_argument("--char-delay-ms", type=int, default=0, help="Per-character delay in ms for mode='unicode_type' (default: 0)")
    p_in.add_argument("--no-clipboard-backup", action="store_true", help="Skip per-call clipboard backup/restore (used by merged gui_batch or restore_clipboard=False)")
    p_in.add_argument("--paste-delay-ms", type=int, default=180, help="Delay before restoring user clipboard (default: 180ms)")
    p_in.set_defaults(func=cmd_smart_input)

    # doctor
    p_doc = sub.add_parser("doctor", help="Verify agent-desktop binary, displays, and WinRT OCR languages")
    p_doc.set_defaults(func=cmd_doctor)

    return parser


def invoke_inprocess(argv: list[str]) -> dict:
    """Execute a gui_assist subcommand directly in-process without spawning python.exe."""
    parser = build_parser()
    prev_capturing = getattr(_INPROCESS_CTX, "capturing", False)
    prev_result = getattr(_INPROCESS_CTX, "result", None)
    _INPROCESS_CTX.capturing = True
    _INPROCESS_CTX.result = None
    try:
        parsed = parser.parse_args([str(a) for a in argv])
        code = parsed.func(parsed)
        res = _INPROCESS_CTX.result
        if isinstance(res, dict):
            return res
        return {
            "ok": code == 0,
            "error": {"code": "EMPTY_RESULT", "message": f"gui_assist {argv[0] if argv else ''} returned no payload (exit {code})."},
        }
    except SystemExit as exc:
        return {
            "ok": False,
            "error": {"code": "ARG_ERROR", "message": f"gui_assist exited with code {exc.code}"},
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": {"code": "INPROCESS_ERROR", "message": str(exc)},
        }
    finally:
        _INPROCESS_CTX.capturing = prev_capturing
        _INPROCESS_CTX.result = prev_result


def main():
    parser = build_parser()
    parsed = parser.parse_args()
    sys.exit(parsed.func(parsed))


if __name__ == "__main__":
    main()
