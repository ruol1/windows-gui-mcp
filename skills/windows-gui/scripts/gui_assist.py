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
import hashlib
from ctypes import wintypes
from difflib import SequenceMatcher
import io
import json
import math
import os
import re
import stat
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
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    user_cache = (Path(local_app) if local_app else Path.home() / "AppData" / "Local") / "windows-gui-mcp" / "bin" / "agent-desktop.exe"
    if user_cache.is_file():
        return user_cache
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


def _temp_image(prefix: str, suffix: str, image=None, **save_options) -> Path:
    """Bind cleanup to the file created here. A name match alone is insufficient."""
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    info = None
    try:
        with tempfile.NamedTemporaryFile(dir=TEMP_DIR, prefix=prefix + "_", suffix=suffix, delete=False) as tmp:
            path = Path(tmp.name)
            info = os.fstat(tmp.fileno())
            if image is not None:
                image.save(tmp, **save_options)
        # No stable ID means no automatic deletion.
        if not info.st_ino:
            return path
        target = path.with_name(f"{path.stem}.wg-{info.st_dev:x}-{info.st_ino:x}{suffix}")
        if not _finalize_temp_image(path, original=info, rename_to=target):
            raise OSError("Could not verify the newly created image.")
        return target
    except BaseException:
        if info is not None:
            _finalize_temp_image(path, original=info)
        raise


_file_api = ctypes.WinDLL("kernel32")
_file_api.CreateFileW.restype = wintypes.HANDLE


def _finalize_temp_image(path: Path | None, cutoff: float | None = None, *,
                         original=None, rename_to: Path | None = None) -> bool:
    """Bind a generated name or delete via one exclusive handle, never by path alone."""
    if path is None:
        return False
    import msvcrt

    # DELETE | FILE_READ_ATTRIBUTES, no sharing, OPEN_EXISTING, OPEN_REPARSE_POINT.
    handle = _file_api.CreateFileW(str(path), 0x10080, 0, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        return False
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_RDONLY)
    except OSError:
        _file_api.CloseHandle(wintypes.HANDLE(handle))
        return False
    try:
        info = os.fstat(fd)
        if (not info.st_ino or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return False
        if cutoff is not None and info.st_mtime > cutoff:
            return False
        if original is not None:
            if not os.path.samestat(original, info):
                return False
            if rename_to is not None:
                # FILE_RENAME_INFO with ReplaceIfExists=False and a full UTF-16 path.
                name = str(rename_to.absolute()).encode("utf-16-le")
                data = struct.pack("@IPI", 0, 0, len(name)) + name + b"\0\0"
                return bool(_file_api.SetFileInformationByHandle(wintypes.HANDLE(handle), 3, data, len(data)))
        elif not path.stem.endswith(f".wg-{info.st_dev:x}-{info.st_ino:x}"):
            return False
        # FileDispositionInfo marks this open file for deletion on final close.
        mark = ctypes.c_ubyte(1)
        return bool(_file_api.SetFileInformationByHandle(wintypes.HANDLE(handle), 4, ctypes.byref(mark), 1))
    except OSError:
        return False
    finally:
        os.close(fd)


def cleanup_temp_files(max_age_seconds: int = 1800) -> int:
    """Only sweep stale images whose marker still matches the original file ID."""
    cutoff = time.time() - int(max_age_seconds) if max_age_seconds > 0 else math.inf
    try:
        if getattr(TEMP_DIR.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return 0
        return sum(_finalize_temp_image(path, cutoff) for path in TEMP_DIR.iterdir()
                   if ".wg-" in path.name and path.suffix in (".jpg", ".png", ".bmp"))
    except OSError:
        return 0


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

# 6-color high-contrast palette (crisp on both dark and light Windows themes)
UIA_PALETTE = [
    (59, 130, 246),  # Bright Blue
    (34, 197, 94),   # Bright Green
    (245, 158, 11),  # Bright Amber
    (168, 85, 247),  # Bright Violet
    (239, 68, 68),   # Bright Red
    (6, 182, 212),   # Bright Cyan
]
OCR_COLOR = (20, 184, 166)  # Bright Teal for OCR boxes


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

# Enable Per-Monitor V2 DPI awareness first (falling back cleanly on older Windows) so Win32
# coordinate APIs match physical pixels across mixed-DPI multi-monitor displays.
def _enable_per_monitor_dpi() -> None:
    try:
        fn = user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = wintypes.BOOL
        if fn(ctypes.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            return
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        fn2 = shcore.SetProcessDpiAwareness
        fn2.argtypes = [ctypes.c_int]
        fn2.restype = ctypes.c_long
        if fn2(2) in (0, -2147024891):  # PROCESS_PER_MONITOR_DPI_AWARE or E_ACCESSDENIED
            return
    except Exception:
        pass
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


_enable_per_monitor_dpi()

user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL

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


def _check_clipboard_write():
    # The lock can take hundreds of milliseconds. Never defer this check
    # to after EmptyClipboard, or interrupt restoration of an owned backup.
    import win32_input
    win32_input.check_request()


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
        _check_clipboard_write()
        try:
            _replace_open_clipboard({CF_UNICODETEXT: raw})
            return user32.GetClipboardSequenceNumber(), hashlib.sha256(raw).digest(), len(raw)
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


def _clipboard_matches(stamp):
    """Called with the clipboard locked. Allow format conversion of our own text."""
    if stamp is None or user32.GetClipboardSequenceNumber() == stamp[0]:
        return True
    handle = user32.GetClipboardData(CF_UNICODETEXT)
    size = kernel32.GlobalSize(handle) if handle else 0
    ptr = kernel32.GlobalLock(handle) if size else None
    if not ptr:
        return False
    try:
        return size >= stamp[2] and hashlib.sha256(ctypes.string_at(ptr, stamp[2])).digest() == stamp[1]
    finally:
        kernel32.GlobalUnlock(handle)


def clipboard_restore(saved: dict[int, bytes], owner: int, *, stamp=None) -> bool:
    """Restore the snapshot unless the user or another app copied something new."""
    with _open_clipboard(owner):
        # The clipboard sequence can also advance during Windows format
        # conversion. Another copy, by contrast, takes ownership from us.
        if user32.GetClipboardOwner() != owner or not _clipboard_matches(stamp):
            return False
        _replace_open_clipboard(saved)
        return True


class PasteBuffer:
    """Own temporary text. Snapshot lazily, once per uninterrupted run of pastes."""

    def __init__(self):
        self.owner = None
        self.saved = None
        self.restored = None
        self.writes = 0
        self.merged = False
        self.stamp = None
        self.backup_formats = ()

    def write(self, text, restore=True):
        if not self.owner:
            self.owner = _clipboard_owner_window()
            self.saved = None
            self.restored = None
        if restore:
            sequence = user32.GetClipboardSequenceNumber()
            same = self.saved is not None and user32.GetClipboardOwner() == self.owner
            if same and self.stamp is not None and self.stamp[0] != sequence:
                with _open_clipboard(self.owner):
                    same = user32.GetClipboardOwner() == self.owner and _clipboard_matches(self.stamp)
                    sequence = user32.GetClipboardSequenceNumber()
            if not same:
                # A copy in between pastes (including Ctrl+C in this batch)
                # becomes the new value to preserve.
                self.saved, sequence = clipboard_backup()
                self.backup_formats = tuple(self.saved or {})
            else:
                self.merged = True
            stamp = clipboard_set_text(text, self.saved, sequence, self.owner)
            self.stamp = stamp if isinstance(stamp, tuple) else None
        else:
            with _open_clipboard(self.owner):
                _check_clipboard_write()
                _replace_open_clipboard({CF_UNICODETEXT: text.encode("utf-16-le") + b"\x00\x00"})
        self.writes += 1

    def close(self):
        if self.owner:
            try:
                if self.saved is not None and self.writes:
                    if self.stamp is None:
                        self.restored = clipboard_restore(self.saved, self.owner)
                    else:
                        self.restored = clipboard_restore(self.saved, self.owner, stamp=self.stamp)
            finally:
                user32.DestroyWindow(self.owner)
                self.owner = self.stamp = self.saved = None


@contextmanager
def paste_batch(buffer):
    previous = getattr(_INPROCESS_CTX, "paste_batch", None)
    _INPROCESS_CTX.paste_batch = buffer
    try:
        yield
    finally:
        _INPROCESS_CTX.paste_batch = previous


@contextmanager
def paste_text(text, restore):
    batch = getattr(_INPROCESS_CTX, "paste_batch", None) if restore else None
    buffer = batch or PasteBuffer()
    try:
        buffer.write(text, restore)
        yield buffer
    finally:
        if batch is None:
            buffer.close()


def clipboard_write_text(text: str):
    """Persistently write exact UTF-16LE text to Windows clipboard."""
    raw = text.encode("utf-16-le") + b"\x00\x00"
    with _open_clipboard():
        _check_clipboard_write()
        _replace_open_clipboard({CF_UNICODETEXT: raw})


def clipboard_clear():
    """Empty the Windows clipboard."""
    with _open_clipboard():
        _check_clipboard_write()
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
        _check_clipboard_write()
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
        _check_clipboard_write()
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
    return _decode_drop_files(raw)[0]


def _decode_drop_files(raw: bytes) -> tuple[list[str], bool]:
    if len(raw) < 20:
        return [], bool(raw)
    p_files, _, _, _, f_wide = struct.unpack_from("<IiiII", raw, 0)
    if not 20 <= p_files <= len(raw):
        return [], True
    payload = raw[p_files:]
    if f_wide:
        text = payload.decode("utf-16-le", errors="replace")
    else:
        text = payload.decode("mbcs", errors="replace")
    files = []
    entries = text.split("\x00")
    # Never expose a partially copied path as a complete file name.
    for entry in entries[:-1]:
        if not entry:
            return files, False
        files.append(entry)
    # A valid DROPFILES list ends in a second NUL. Do not turn a cut
    # suffix into a plausible file name, even for a malformed short handle.
    return files, True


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
        _check_clipboard_write()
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
        _check_clipboard_write()
        _replace_open_clipboard(payloads)


def clipboard_get_rtf() -> str | None:
    """Read Rich Text Format (CF_RTF) from Windows clipboard, if present."""
    raw = _read_clipboard_bytes(_cf_rtf_id())
    if not raw:
        return None
    return raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")


def _clipboard_prefix(fmt: int, limit: int) -> tuple[bytes, bool]:
    """Read at most limit bytes of an HGLOBAL while the caller owns the clipboard."""
    if not fmt:
        return b"", False
    handle = user32.GetClipboardData(fmt)
    size = kernel32.GlobalSize(handle) if handle else 0
    ptr = kernel32.GlobalLock(handle) if size else None
    if not ptr:
        return b"", False
    try:
        return ctypes.string_at(ptr, min(limit, size)), size > limit
    finally:
        kernel32.GlobalUnlock(handle)


def _clipboard_image_size(formats: list[int], png_id: int) -> list[int] | None:
    # Prefer formats already provided by the owner over Windows conversions.
    for fmt in dict.fromkeys([f for f in formats if f in (8, 17, png_id)] + [8, 17, png_id]):
        if not fmt or not user32.IsClipboardFormatAvailable(fmt):
            continue
        data, _ = _clipboard_prefix(fmt, 40)
        if fmt == png_id:
            if len(data) < 24 or data[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
                continue
            w, h = struct.unpack_from(">II", data, 16)
        elif len(data) >= 12 and struct.unpack_from("<I", data)[0] == 12:
            w, h = struct.unpack_from("<HH", data, 4)  # BITMAPCOREHEADER
        elif len(data) >= 40 and struct.unpack_from("<I", data)[0] >= 40:
            w, h = struct.unpack_from("<ii", data, 4)  # BITMAPINFOHEADER or DIBV5
            h = abs(h)  # negative height indicates a top-down DIB
        else:
            continue
        if w > 0 and h > 0:
            return [w, h]
    return None


def clipboard_get_info(max_chars: int = 16000) -> dict:
    """Read a single bounded snapshot. Never decode a full clipboard bitmap."""
    if not 1 <= max_chars <= 200000:
        raise ValueError("max_chars must be between 1 and 200000.")
    cf_html, cf_rtf, cf_png = _cf_html_id(), _cf_rtf_id(), _cf_png_id()
    formats: list[int] = []
    with _open_clipboard():
        fmt = 0
        while True:
            fmt = user32.EnumClipboardFormats(fmt)
            if not fmt:
                break
            formats.append(int(fmt))
        available = user32.IsClipboardFormatAvailable
        has_image = any(fmt and available(fmt) for fmt in (8, 17, 2, cf_png))
        has_text = bool(available(CF_UNICODETEXT))
        has_files = bool(available(15))
        has_html = bool(cf_html and available(cf_html))
        has_rtf = bool(cf_rtf and available(cf_rtf))
        image_size = _clipboard_image_size(formats, cf_png) if has_image else None
        raw_text, _ = _clipboard_prefix(CF_UNICODETEXT, 4 * (max_chars + 1)) if has_text else (b"", False)
        raw_files, partial = _clipboard_prefix(15, 20 + 6 * (max_chars + 1)) if has_files else (b"", False)

    text = raw_text.decode("utf-16-le", errors="replace").partition("\0")[0] if raw_text else None
    text_truncated = bool(text and len(text) > max_chars)
    if text_truncated:
        text = text[:max_chars]
    remaining = max_chars - len(text or "")
    files = []
    paths, malformed = _decode_drop_files(raw_files)
    partial = partial or malformed
    for entry in paths:
        if len(entry) > remaining:
            partial = True
            break
        files.append(entry)
        remaining -= len(entry)
    return {
        "has_text": has_text,
        "has_image": has_image,
        "image_size": image_size,
        "has_files": has_files,
        "has_html": has_html,
        "has_rtf": has_rtf,
        "text": text,
        "files": files,
        "formats": formats,
        "truncated": text_truncated or partial,
        "text_truncated": text_truncated,
        "files_truncated": partial,
    }


# ---------------------------------------------------------------------------
# agent-desktop & WinRT OCR Runners
# ---------------------------------------------------------------------------
def _is_dacl_error(res: dict) -> bool:
    if not isinstance(res, dict) or res.get("ok"):
        return False
    err = res.get("error") or {}
    return (isinstance(err, dict) and str(err.get("code") or "").upper() == "INTERNAL"
            and "dacl" in str(err.get("message") or "").lower())


def run_agent_desktop(args: list[str], timeout: float = 30.0) -> dict:
    if not AGENT_DESKTOP_EXE.exists():
        raise FileNotFoundError(f"agent-desktop binary not found at {AGENT_DESKTOP_EXE}")

    def _invoke() -> dict:
        import win32_input
        cmd = [str(AGENT_DESKTOP_EXE)] + args
        win32_input.check_request()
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
            result = json.loads(stdout)
        except json.JSONDecodeError:
            result = None
        if not isinstance(result, dict):
            return {"ok": False, "error": {"code": "INVALID_JSON", "message": "Expected a JSON object."}}
        return result

    res = _invoke()
    if _is_dacl_error(res):
        ad_home = os.environ.get("AGENT_DESKTOP_HOME")
        if ad_home and _harden_agent_desktop_home(Path(ad_home)):
            res = _invoke()
    return res


def resolve_window(window_id: str | None, app: str | None) -> dict | None:
    # Fast (<0.3ms) pure-Win32 path when a live `w-<hwnd>` is already known, avoiding a
    # redundant `agent-desktop list-windows` subprocess spawn on every screenshot/annotate/OCR call.
    if window_id:
        try:
            if str(SCRIPT_DIR) not in sys.path:
                sys.path.insert(0, str(SCRIPT_DIR))
            import desktop_scope

            fast_win = desktop_scope.inspect_window_by_id(window_id)
            if fast_win is not None:
                if app and not desktop_scope.matches_app_filter(fast_win, str(fast_win.get("app") or ""), app):
                    return None
                return fast_win
        except Exception:
            pass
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


def _run_win_ocr_single(
    image_path: Path | None,
    lang: str,
    mode: str = "normal",
    pil_image: Image.Image | None = None,
    *,
    worker_only: bool = False,
) -> dict:
    """
    Run a single WinRT OCR pass at native 1x resolution.
    mode='normal': original image (best for dark-on-light and general UI).
    mode='white_text' / 'inverted': luminance inversion + gentle autocontrast saved as
      uncompressed BMP (preserves anti-aliasing while recovering light-on-dark, muted gray
      dark-mode text, and colored buttons without PNG compression overhead).
    """
    ocr_target = image_path
    tmp_img = None

    try:
        if mode in ("white_text", "inverted") or image_path is None:
            if image_path is None and pil_image is None:
                raise ValueError("OCR needs an image path or pixel data.")
            if mode == "normal":
                work = pil_image
            elif pil_image is not None:
                gray = pil_image.convert("L")
            else:
                with Image.open(image_path) as opened:
                    gray = opened.convert("L")
            # cutoff=0 preserves sparse (<1% area) dark-mode text and single colored buttons on light pages
            if mode != "normal":
                work = ImageOps.autocontrast(ImageOps.invert(gray), cutoff=0)
            tmp_img = _temp_image("ocr_tmp", ".bmp", work, format="BMP")
            ocr_target = tmp_img

        worker = _get_ps_worker()
        if worker is not None:
            params = {"image_path": str(ocr_target), "lang": lang}
            if worker_only:
                return worker.try_ocr(params)
            w_res = worker.call("ocr", params, timeout=20.0)
            if isinstance(w_res, dict) and w_res.get("ok"):
                return w_res
        if worker_only:
            return {"ok": False}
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
        _finalize_temp_image(tmp_img)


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


def _fuzzy_rank(matches: list[dict], needed: int) -> tuple[int, float]:
    """Prefer a usable index, then the score of that specific match."""
    count = min(len(matches), max(1, needed))
    return count, float(matches[count - 1].get("score", 0.0)) if count else 0.0


def _in_frame_ocr(image, data):
    """Clip words before exact/fuzzy selection and before merging normal and inverted lines."""
    if image is None or not data.get("lines"):
        return data
    width, height = image.size
    frame = (0, 0, width, height)
    rows = []
    changed = False
    for row in data["lines"]:
        words = row.get("words", [])
        if not words:
            changed = True
            continue
        if all(w["x"] >= 0 and w["y"] >= 0 and 0 < w["w"] <= width - w["x"]
               and 0 < w["h"] <= height - w["y"] for w in words):
            rows.append(row)
            continue
        changed = True
        # Never join text across an entirely invisible word.
        run = []
        for word in [*words, None]:
            box = word and _intersection((word["x"], word["y"], word["w"], word["h"]), frame)
            if box:
                x, y, w, h = box
                run.append(dict(word, x=x, y=y, w=w, h=h))
            elif run:
                x, y = min(w["x"] for w in run), min(w["y"] for w in run)
                right = max(w["x"] + w["w"] for w in run)
                bottom = max(w["y"] + w["h"] for w in run)
                rows.append(dict(row, x=x, y=y, w=right - x, h=bottom - y,
                                 words=run, text=normalize_ocr_line(run)[0]))
                run = []
    return dict(data, lines=rows) if changed else data


def _image_matches(image, data, query, **options):
    return match_ocr_query(_in_frame_ocr(image, data), query, **options)


def run_win_ocr(
    image_path: Path | None,
    lang: str = "zh-Hans-CN",
    dual_pass: bool = True,
    dedup_overlap: bool = False,
    pil_image: Image.Image | None = None,
    query: str | None = None,
    min_exact_hits: int = 1,
    small_region: bool = False,
) -> dict:
    """Use a 2x bicubic pass on cropped details, reporting unscaled pixel coordinates."""
    options = dict(lang=lang, dual_pass=dual_pass, dedup_overlap=dedup_overlap,
                   query=query, min_exact_hits=min_exact_hits)
    if pil_image is None and image_path is None:
        raise ValueError("OCR needs an image path or pixel data.")
    if small_region:
        if pil_image is None:
            with Image.open(image_path) as source:
                pil_image = source.convert("RGB")
        w, h = pil_image.size
        if w <= 1280 and h <= 720:
            enlarged = pil_image.resize((w * 2, h * 2), Image.Resampling.BICUBIC)
            enlarged_path = None
            try:
                # StorageFile is the WinRT worker's input contract. Both OCR
                # passes share this scaled source. No returned JPEG uses it.
                enlarged_path = _temp_image("ocr_detail", ".bmp", enlarged.convert("RGB"), format="BMP")
                detail = _run_ocr_passes(enlarged_path, pil_image=enlarged, pixel_scale=2, **options)
                if detail.get("ok") and detail.get("lines"):
                    def to_source(box):
                        item = dict(box)
                        for key in ("x", "y", "w", "h"):
                            if key in item:
                                item[key] = float(item[key]) / 2.0
                        return item

                    lines = [dict(to_source(line), words=[to_source(word) for word in line.get("words", [])])
                             for line in detail["lines"]]
                    scaled = dict(detail, lines=lines, image_width=w, image_height=h, ocr_scale=2)
                    if query:
                        hits = _image_matches(pil_image, scaled, query, allow_fuzzy=False)
                        if len(hits) < max(1, min_exact_hits):
                            # Some fonts lose glyphs when enlarged. Check the
                            # original before accepting a fuzzy match or miss.
                            native = _run_ocr_passes(image_path, pil_image=pil_image, **options)
                            if native.get("ok"):
                                exact = _image_matches(pil_image, native, query, allow_fuzzy=False)
                                if len(exact) > len(hits):
                                    return native
                                if not hits:
                                    original = _fuzzy_rank(_image_matches(pil_image, native, query), min_exact_hits)
                                    enlarged_rank = _fuzzy_rank(_image_matches(pil_image, scaled, query), min_exact_hits)
                                    if original >= enlarged_rank and original[0]:
                                        return native
                    return scaled
            finally:
                _finalize_temp_image(enlarged_path)
    native = _run_ocr_passes(image_path, pil_image=pil_image, **options)
    if (query and dual_pass and not small_region and pil_image is not None and min_exact_hits == 1
            and lang.startswith("zh") and native.get("ok") and not native.get("pass2_skipped_exact_hit")):
        return _retry_small_ocr(pil_image, native, lang, query)
    return native


def _retry_small_ocr(image: Image.Image, native: dict, lang: str, query: str) -> dict:
    """Recheck one bounded patch when native OCR retained only part of a small word."""
    anchors = {ch for ch in query if "\u3400" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff"}
    if not anchors or len(query.strip()) < 2:
        return native
    lines = [ln for ln in native.get("lines", ())
             if 0 < ln["h"] <= 16 and not anchors.isdisjoint(ln.get("text") or "")]
    if not lines or _image_matches(image, native, query, allow_fuzzy=False):
        return native
    segments = _image_matches(image, {"lines": lines}, None, split_horizontal=True)
    boxes = [s["pixel_box"] for s in segments if not anchors.isdisjoint(s["text"])]
    if not boxes:
        return native

    left = max(0, math.floor(min(b[0] for b in boxes)) - 16)
    top = max(0, math.floor(min(b[1] for b in boxes)) - 10)
    right = min(image.width, math.ceil(max(b[0] + b[2] for b in boxes)) + 16)
    bottom = min(image.height, math.ceil(max(b[1] + b[3] for b in boxes)) + 10)
    w, h = right - left, bottom - top
    if not (0 < w <= 1024 and 0 < h <= 320 and w * h <= 64000):
        return native

    scale = 3

    def restore(box):
        if not (0 <= box["x"] < box["x"] + box["w"] <= w * scale
                and 0 <= box["y"] < box["y"] + box["h"] <= h * scale):
            raise ValueError("OCR box outside the detail image")
        return dict(box, x=left + box["x"] / scale, y=top + box["y"] / scale,
                    w=box["w"] / scale, h=box["h"] / scale)

    try:
        tile = image.crop((left, top, right, bottom)).resize((w * scale, h * scale), Image.Resampling.BILINEAR)
        detail = _run_win_ocr_single(None, lang=lang, pil_image=tile, worker_only=True)
        if not detail.get("ok"):
            return native
        recovered = []
        for row in detail.get("lines") or ():
            words = [restore(word) for word in row["words"]]
            for segment in split_ocr_line_segments(words):
                candidate = dict(restore(row), words=segment)
                hits = match_ocr_query({"lines": [candidate]}, query, allow_fuzzy=False)
                # A neighbouring label in the padding must not become a click target.
                if hits and all(any(_box_center_inside(m["pixel_box"], b) for b in boxes) for m in hits):
                    recovered.append(candidate)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return native
    if not recovered:
        return native
    return dict(native, lines=native["lines"] + recovered, ocr_scale=scale)


def _run_ocr_passes(
    image_path: Path | None,
    lang: str = "zh-Hans-CN",
    dual_pass: bool = True,
    dedup_overlap: bool = False,
    pil_image: Image.Image | None = None,
    query: str | None = None,
    min_exact_hits: int = 1,
    pixel_scale: int = 1,
) -> dict:
    """
    Run native Windows WinRT OCR at 1x native resolution.
    Pass 1: normal image; Pass 2 (optional, lazy): luminance-inverted image for dark-mode/colored buttons.
    When `query` is provided and Pass 1 already yields at least `min_exact_hits` exact matches,
    Pass 2 is short-circuited to cut latency ~2x while preserving `index > 0` lookup recall.
    When dedup_overlap=False (query search), both passes' differing variants are kept for recall.
    When dedup_overlap=True (full-page text extraction), overlapping second-pass boxes are dropped
    so dark-mode windows are never duplicated with garbled second-pass lines.
    """
    primary = _in_frame_ocr(pil_image, _run_win_ocr_single(
        image_path, lang=lang, mode="normal", pil_image=pil_image))
    if not primary.get("ok") or not dual_pass:
        return primary

    if query and str(query).strip():
        needed = max(1, int(min_exact_hits or 1))
        if len(match_ocr_query(primary, str(query), allow_fuzzy=False, pixel_scale=pixel_scale)) >= needed:
            primary["dual_pass"] = False
            primary["pass2_skipped_exact_hit"] = True
            primary["dedup_overlap"] = dedup_overlap
            return primary

    secondary = _in_frame_ocr(pil_image, _run_win_ocr_single(
        image_path, lang=lang, mode="white_text", pil_image=pil_image))
    if not secondary.get("ok"):
        return primary

    def line_key(words):
        # Identical text can straddle a control gap in only one of the passes.
        parts = split_ocr_line_segments(words, pixel_scale) if query else [words]
        return tuple(normalize_ocr_line(part)[0].strip().lower() for part in parts)

    merged_lines = list(primary.get("lines", []))
    primary_entries = []
    for ln in merged_lines:
        primary_entries.append(([ln["x"], ln["y"], ln["w"], ln["h"]], line_key(ln.get("words", []))))

    for ln in secondary.get("lines", []):
        box = [ln["x"], ln["y"], ln["w"], ln["h"]]
        key = line_key(ln.get("words", []))
        nt_clean = "".join(key)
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
            # Deduplicate only if overlapping (true IoU > 0.50) AND identical normalized text;
            # preserves distinct smaller dark-mode hits inside wider Pass-1 merged lines.
            duplicate_same_text = any(
                _true_iou(box, pb) > 0.50 and pt == key
                for pb, pt in primary_entries
            )
            if duplicate_same_text:
                continue
        merged_lines.append({**ln, "pass": "inverted"})
        primary_entries.append((box, key))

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
        txt = str(w.get("text") or "").strip()
        if not txt:
            continue
        first_is_cjk = bool(CJK_RE.match(txt[0]))
        if (chars and not prev_is_cjk and not first_is_cjk
                and chars[-1].isalnum() and txt[0].isalnum()):
            chars.append(" ")
            char_to_word.append(wi)
        for ch in txt:
            chars.append(ch)
            char_to_word.append(wi)
        prev_is_cjk = bool(CJK_RE.match(txt[-1]))
    return "".join(chars), char_to_word


def normalize_query(q: str) -> str:
    # Match the same spacing rule in the search string and OCR results.
    return normalize_ocr_line([{"text": word} for word in q.split()])[0]


def split_ocr_line_segments(words: list[dict], pixel_scale: int = 1) -> list[list[dict]]:
    """
    Split a single WinRT OcrLine's words into horizontally distinct control/label segments
    whenever adjacent word gap exceeds max(1.5 * median_word_height, 24px).
    Prevents horizontally separated buttons (e.g. '确定      取消') from merging into one wide box
    whose click center lands in empty space between controls.
    """
    valid = [
        w
        for w in words
        if isinstance(w, dict) and str(w.get("text") or "").strip() and float(w.get("w", 0) or 0) > 0 and float(w.get("h", 0) or 0) > 0
    ]
    if len(valid) <= 1:
        return [valid] if valid else []
    ordered = sorted(valid, key=lambda w: float(w.get("x", 0) or 0))
    heights = sorted(float(w.get("h", 0) or 0) for w in ordered)
    median_h = heights[len(heights) // 2]
    gap_thresh = max(1.5 * median_h, 24.0 * pixel_scale)

    segments: list[list[dict]] = [[ordered[0]]]
    prev_right = float(ordered[0].get("x", 0) or 0) + float(ordered[0].get("w", 0) or 0)
    for w in ordered[1:]:
        wx = float(w.get("x", 0) or 0)
        ww = float(w.get("w", 0) or 0)
        if wx - prev_right > gap_thresh:
            segments.append([w])
            prev_right = wx + ww
        else:
            segments[-1].append(w)
            prev_right = max(prev_right, wx + ww)
    return segments


def _is_latin_dominant_ocr(matches: list[dict]) -> bool:
    """Return True when full-page OCR output is overwhelmingly Latin/English (>=25 Latin chars, <3% CJK)."""
    cjk_chars = 0
    latin_chars = 0
    for m in matches:
        for ch in str(m.get("text") or ""):
            if CJK_RE.match(ch):
                cjk_chars += 1
            elif ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
                latin_chars += 1
    total = cjk_chars + latin_chars
    return latin_chars >= 25 and total > 0 and (cjk_chars / float(total)) < 0.03


def _union_rect_area(rects: list[list[float]]) -> float:
    """Compute exact 2D union area of [x, y, w, h] rectangles via X-coordinate sweep (zero deps)."""
    clean: list[tuple[float, float, float, float]] = []
    xs: list[float] = []
    for r in rects:
        if not r or len(r) < 4:
            continue
        x1, y1, w, h = float(r[0]), float(r[1]), float(r[2]), float(r[3])
        if w <= 0 or h <= 0:
            continue
        x2, y2 = x1 + w, y1 + h
        clean.append((x1, y1, x2, y2))
        xs.append(x1)
        xs.append(x2)
    if not clean:
        return 0.0
    xs_sorted = sorted(set(xs))
    area = 0.0
    for i in range(len(xs_sorted) - 1):
        sx1, sx2 = xs_sorted[i], xs_sorted[i + 1]
        dx = sx2 - sx1
        if dx <= 0:
            continue
        y_intervals = sorted((y1, y2) for x1, y1, x2, y2 in clean if x1 < sx2 and x2 > sx1)
        if not y_intervals:
            continue
        cur_y1, cur_y2 = y_intervals[0]
        covered_y = 0.0
        for ny1, ny2 in y_intervals[1:]:
            if ny1 <= cur_y2:
                if ny2 > cur_y2:
                    cur_y2 = ny2
            else:
                covered_y += cur_y2 - cur_y1
                cur_y1, cur_y2 = ny1, ny2
        covered_y += cur_y2 - cur_y1
        area += dx * covered_y
    return area


def match_ocr_query(
    ocr_data: dict,
    query: str | None,
    allow_fuzzy: bool = True,
    split_horizontal: bool = False,
    pixel_scale: int = 1,
) -> list[dict]:
    """
    Find OCR line/substring matches with exact pixel bounding boxes.
    Falls back to high-threshold sliding-window fuzzy matching when exact match yields 0 hits
    (handles occasional 1-char WinRT OCR splits on small/dark-mode Chinese text).
    When `query` is omitted and `split_horizontal=True` (used by `gui_annotate`), splits wide
    lines with large horizontal gaps into separate clickable segments.
    """
    matches = []
    norm_q = normalize_query(query).lower() if query else None
    parsed_lines = []

    lines = ocr_data.get("lines", [])
    crossed_gap = False
    if norm_q:
        # An exact string split across controls must not become a fuzzy
        # match on a single button (e.g. a short prefix of the target).
        candidates = []
        for row in lines:
            words = row.get("words", [])
            parts = split_ocr_line_segments(words, pixel_scale)
            if len(parts) == 1:
                candidates.append(row)
            elif parts:
                if norm_q in normalize_ocr_line(words)[0].lower():
                    crossed_gap = True
                candidates.extend({"words": part} for part in parts)
        lines = candidates
    for line in lines:
        words = line.get("words", [])
        if not words:
            continue
        if not norm_q:
            if split_horizontal:
                for seg_words in split_ocr_line_segments(words):
                    seg_text, _ = normalize_ocr_line(seg_words)
                    seg_text = seg_text.strip()
                    if not seg_text:
                        continue
                    xs1 = [float(w["x"]) for w in seg_words]
                    ys1 = [float(w["y"]) for w in seg_words]
                    xs2 = [float(w["x"]) + float(w["w"]) for w in seg_words]
                    ys2 = [float(w["y"]) + float(w["h"]) for w in seg_words]
                    bx, by = min(xs1), min(ys1)
                    bw, bh = max(xs2) - bx, max(ys2) - by
                    matches.append(
                        {
                            "text": seg_text,
                            "raw_text": " ".join(str(w.get("text") or "") for w in seg_words),
                            "pixel_box": [round(bx, 1), round(by, 1), round(bw, 1), round(bh, 1)],
                            "fuzzy": False,
                            "score": 1.0,
                        }
                    )
            else:
                norm_text, _ = normalize_ocr_line(words)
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

        norm_text, c2w = normalize_ocr_line(words)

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

    if norm_q and len(matches) > 1:
        deduped_exact = []
        for hit in matches:
            if any(_true_iou(hit["pixel_box"], d["pixel_box"]) > 0.50 for d in deduped_exact):
                continue
            deduped_exact.append(hit)
        matches = deduped_exact

    if matches or crossed_gap or not norm_q or not allow_fuzzy or len(norm_q) < 2:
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


def _true_iou(a, b) -> float:
    """True Intersection-over-Union (inter / union) on [x, y, w, h] rects (never merges child into larger parent)."""
    ax1, ay1, aw, ah = float(a[0]), float(a[1]), float(a[2]), float(a[3])
    bx1, by1, bw, bh = float(b[0]), float(b[1]), float(b[2]), float(b[3])
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = max(1.0, aw * ah + bw * bh - inter)
    return inter / union


def _rect_intersect_area(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    return (ix2 - ix1) * (iy2 - iy1)


def _rect_edge_dist(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


_CONTAINER_ROLES = {"group", "pane", "list", "tablist", "toolbar", "document", "custom", "scrollbar"}
_ACTIONABLE_VERBS = {"click", "invoke", "toggle", "select", "setvalue", "set_value",
                     "expand", "collapse", "expandcollapse", "scroll", "scrollintoview"}
_HIGH_LEAF_ROLES = {
    "button", "switch", "checkbox", "link", "textbox", "textfield",
    "menuitem", "menubutton", "combobox", "tab", "slider",
}
_MID_LEAF_ROLES = {"option", "listitem", "treeitem", "radiobutton", "splitbutton"}


def _uia_priority_key(item: dict) -> tuple[int, int, int, int]:
    role = str(item.get("role") or "").strip().lower()
    acts = {str(a).strip().lower() for a in (item.get("actions") or [])}
    has_act = 1 if (acts & _ACTIONABLE_VERBS) else 0
    if role in _HIGH_LEAF_ROLES:
        r_prio = 3
    elif role in _MID_LEAF_ROLES:
        r_prio = 2
    elif role in _CONTAINER_ROLES or role in ("statictext", "text", "image"):
        r_prio = 0
    else:
        r_prio = 1
    has_name = 1 if str(item.get("name") or "").strip() else 0
    has_aid = 1 if str(item.get("automation_id") or "").strip() else 0
    return (has_act, r_prio, has_name, has_aid)


def deduplicate_uia_elements(
    items: list[dict],
    img_w: float,
    img_h: float,
) -> tuple[list[dict], int]:
    """
    Production UIA deduplication with SplitButton protection:
      1) Container pruning: drop layout shells (`group`/`list`/`tablist`/composite SplitButton wrappers)
         when they enclose >=2 distinct mutually non-overlapping child controls (preserving every child,
         and inheriting parent `name` onto an unnamed primary child when helpful), or non-actionable
         oversized containers.
      2) True-IoU same-slot deduplication (inter/union >= 0.75, center offset <= max(6px, 0.15*min(w,h)),
         compatible names OR stacked identical-slot IoU >= 0.92) — NEVER eats a small child inside a larger parent.
      3) Winner priority: actionable > specific leaf role > non-empty name/automation_id, inheriting missing metadata.
    """
    if not items:
        return [], 0

    work = [dict(it) for it in items]
    img_area = max(1.0, float(img_w) * float(img_h))

    def _box(it: dict) -> list[float]:
        pb = it.get("_pixel_box")
        if pb and len(pb) == 4:
            return [float(v) for v in pb]
        sb = it.get("screen_bounds") or [0, 0, 0, 0]
        return [float(v) for v in sb]

    def _contains(parent_b: list[float], child_b: list[float], tol: float = 3.0) -> bool:
        pw, ph = parent_b[2], parent_b[3]
        cw, ch = child_b[2], child_b[3]
        if cw * ch >= pw * ph * 0.95:
            return False
        return (
            child_b[0] >= parent_b[0] - tol
            and child_b[1] >= parent_b[1] - tol
            and (child_b[0] + cw) <= (parent_b[0] + pw) + tol
            and (child_b[1] + ch) <= (parent_b[1] + ph) + tol
        )

    boxes = [_box(it) for it in work]
    drop_indices: set[int] = set()

    # Pass 1: Container & SplitButton wrapper pruning
    for i, it in enumerate(work):
        bi = boxes[i]
        area_i = bi[2] * bi[3]
        role_i = str(it.get("role") or "").strip().lower()
        acts_i = {str(a).strip().lower() for a in (it.get("actions") or [])}
        # Find strictly contained smaller children
        children: list[int] = []
        for j, other in enumerate(work):
            if i == j:
                continue
            bj = boxes[j]
            if bj[2] < 6 or bj[3] < 6:
                continue
            if _contains(bi, bj):
                r_j = str(other.get("role") or "").strip().lower()
                if r_j not in _CONTAINER_ROLES or (set(str(a).lower() for a in (other.get("actions") or [])) & _ACTIONABLE_VERBS):
                    children.append(j)

        # Count mutually non-overlapping children (true IoU < 0.35)
        distinct_children: list[int] = []
        for cj in children:
            if all(_true_iou(boxes[cj], boxes[k]) < 0.35 for k in distinct_children):
                distinct_children.append(cj)

        if len(distinct_children) >= 2:
            # Composite wrapper (layout container OR SplitButton like Paint's '选择'/'画笔'):
            # inherit parent's name onto the largest unnamed child before pruning wrapper!
            p_name = str(it.get("name") or "").strip()
            if p_name:
                unnamed = [cj for cj in distinct_children if not str(work[cj].get("name") or "").strip()]
                if unnamed:
                    primary = max(unnamed, key=lambda idx: boxes[idx][2] * boxes[idx][3])
                    work[primary]["name"] = p_name
            drop_indices.add(i)
            continue

        # Also prune oversized non-actionable layout shells (e.g. empty canvas group/tablist)
        if role_i in _CONTAINER_ROLES and (not (acts_i & _ACTIONABLE_VERBS)) and (area_i > 0.04 * img_area or bi[2] > img_w * 0.35):
            drop_indices.add(i)

    stage1 = [it for idx, it in enumerate(work) if idx not in drop_indices]

    # Pass 2: True-IoU same-slot wrapper/sibling deduplication
    kept: list[dict] = []
    kept_boxes: list[list[float]] = []
    for it in stage1:
        bi = _box(it)
        if bi[2] < 4 or bi[3] < 4:
            continue
        cix, ciy = bi[0] + bi[2] / 2.0, bi[1] + bi[3] / 2.0
        ni = str(it.get("name") or "").strip().casefold()
        merged = False
        for k_idx, prev in enumerate(kept):
            bp = kept_boxes[k_idx]
            iou = _true_iou(bi, bp)
            np_name = str(prev.get("name") or "").strip().casefold()
            exact_same_name = bool(ni and np_name and ni == np_name)
            # Same-name scroll-clipped wrapper+leaf pairs (e.g. 33x11 outer + 30x9 inner -> IoU 0.744)
            # safely deduplicate down to IoU >= 0.60 when one sits inside the other with tiny center shift;
            # all other pairs require strict true IoU >= 0.75 (never merging SplitButton children).
            iou_floor = 0.60 if exact_same_name else 0.75
            if iou < iou_floor:
                continue
            cpx, cpy = bp[0] + bp[2] / 2.0, bp[1] + bp[3] / 2.0
            max_shift = max(6.0, 0.15 * min(bi[2], bi[3], bp[2], bp[3]))
            if math.hypot(cix - cpx, ciy - cpy) > max_shift:
                continue
            sem_compat = (not ni) or (not np_name) or exact_same_name or (ni in np_name) or (np_name in ni)
            if not sem_compat and iou < 0.92:
                continue

            # Pick better winner and inherit missing name/automation_id
            if _uia_priority_key(it) > _uia_priority_key(prev):
                winner, loser = dict(it), prev
                kept_boxes[k_idx] = bi
            else:
                winner, loser = prev, it
            if (not str(winner.get("name") or "").strip()) and str(loser.get("name") or "").strip():
                winner["name"] = loser["name"]
            if (not winner.get("automation_id")) and loser.get("automation_id"):
                winner["automation_id"] = loser["automation_id"]
            kept[k_idx] = winner
            merged = True
            break
        if not merged:
            kept.append(it)
            kept_boxes.append(bi)

    dropped_count = max(0, len(items) - len(kept))
    return kept, dropped_count


def detect_dense_clusters_render_space(
    items: list[dict],
    img_w: int,
    img_h: int,
    bw: float,
    bh: float,
    *,
    min_cluster_size: int = 4,
) -> tuple[list[int], list[dict]]:
    """
    DPI- & resolution-independent render-space collision-driven dense icon clustering.

    Uses actual badge size `(bw, bh)` in output image pixels:
      1) Compact items (`img_w < 2.4*bw` and `img_h < 2.4*bh`) are tested for trapped-core status:
         - Rule A (2D surrounded): ALL 4 tight outside slots (top/bottom/left/right) collide with
           other items or exit image bounds.
         - Rule B (ultra-cramped horizontal strip): adjacent same-row compact item has horizontal
           center-to-center distance < 0.55*bw (staggered top/bottom badges still collide).
      2) Connected components of compact items with render-space edge gap < 0.60*bh that contain
         >=1 Trapped Core and >= min_cluster_size items are grouped into clean clusters `D1, D2...`
         with auto-padded `zoom_params` (zero mis-clustering of 1-row toolbars or 2-row blocks!).
    """
    if not items:
        return [], []

    rects: list[tuple[float, float, float, float]] = []
    compact_idxs: list[int] = []
    for i, it in enumerate(items):
        x, y, w, h = [float(v) for v in it["_pixel_box"]]
        r = (x, y, x + w, y + h)
        rects.append(r)
        if w < 3.0 * bw and h < 3.5 * bh:
            compact_idxs.append(i)

    def _slot_collides(slot: tuple[float, float, float, float], self_idx: int) -> bool:
        sx1, sy1, sx2, sy2 = slot
        if sx1 < 1.0 or sy1 < 1.0 or sx2 > img_w - 1.0 or sy2 > img_h - 1.0:
            return True
        for j, er in enumerate(rects):
            if j == self_idx:
                continue
            if _rect_intersect_area(slot, er) > 0.0:
                return True
        return False

    trapped: set[int] = set()
    for i in compact_idxs:
        x1, y1, x2, y2 = rects[i]
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        tight_4 = (
            (cx - bw / 2.0, y1 - bh - 2.0, cx + bw / 2.0, y1 - 2.0),  # Top
            (cx - bw / 2.0, y2 + 2.0, cx + bw / 2.0, y2 + 2.0 + bh),  # Bottom
            (x1 - bw - 2.0, cy - bh / 2.0, x1 - 2.0, cy + bh / 2.0),  # Left
            (x2 + 2.0, cy - bh / 2.0, x2 + 2.0 + bw, cy + bh / 2.0),  # Right
        )
        if all(_slot_collides(sl, i) for sl in tight_4):
            trapped.add(i)

    # Rule B: ultra-cramped horizontal strip (even staggered top/bottom badges collide horizontally)
    for pos, i in enumerate(compact_idxs):
        x1, y1, x2, y2 = rects[i]
        cxi, cyi, hi = (x1 + x2) / 2.0, (y1 + y2) / 2.0, (y2 - y1)
        for j in compact_idxs[pos + 1 :]:
            jx1, jy1, jx2, jy2 = rects[j]
            cxj, cyj, hj = (jx1 + jx2) / 2.0, (jy1 + jy2) / 2.0, (jy2 - jy1)
            if abs(cyi - cyj) < max(hi, hj) * 0.6 and abs(cxi - cxj) < bw * 0.55:
                trapped.add(i)
                trapped.add(j)

    # Connected components among compact items with render-space edge gap < 0.75 * bh
    gap_thresh = max(5.0, bh * 0.75)
    adj: dict[int, list[int]] = {i: [] for i in compact_idxs}
    for pos, i in enumerate(compact_idxs):
        ri = rects[i]
        for j in compact_idxs[pos + 1 :]:
            if _rect_edge_dist(ri, rects[j]) < gap_thresh:
                adj[i].append(j)
                adj[j].append(i)

    visited: set[int] = set()
    clusters: list[dict] = []
    clustered_set: set[int] = set()
    cid_num = 1
    for i in compact_idxs:
        if i in visited:
            continue
        comp: list[int] = []
        stack = [i]
        visited.add(i)
        while stack:
            u = stack.pop()
            comp.append(u)
            for v in adj[u]:
                if v not in visited:
                    visited.add(v)
                    stack.append(v)
        if len(comp) >= min_cluster_size and any(k in trapped for k in comp):
            comp.sort()
            clustered_set.update(comp)
            sbs = [items[k]["screen_bounds"] for k in comp]
            sx1 = min(int(b[0]) for b in sbs)
            sy1 = min(int(b[1]) for b in sbs)
            sx2 = max(int(b[0] + b[2]) for b in sbs)
            sy2 = max(int(b[1] + b[3]) for b in sbs)
            cw = max(1, sx2 - sx1)
            ch = max(1, sy2 - sy1)
            cx = min(sx2 - 1, round((sx1 + sx2) / 2))
            cy = min(sy2 - 1, round((sy1 + sy2) / 2))
            crop_w = max(240, min(960, int(math.ceil(cw * 1.25 / 10.0) * 10)))
            crop_h = max(180, min(640, int(math.ceil(ch * 1.35 / 10.0) * 10)))
            # Pick zoom factor that guarantees both readability AND enough magnified tile width
            # for two-digit inner-corner badges on zoomed auto-unclustered annotations (up to 4.0x)
            z_base = 2.5 if max(crop_w, crop_h) <= 440 else 2.0
            full_member_widths = [int(b[2]) for b in sbs if int(b[2]) >= 14 and int(b[3]) >= 14]
            if full_member_widths:
                min_w = min(full_member_widths)
                z_needed = (3.2 * max(20.0, bw)) / float(max(12, min_w))
                # Round neatly to nearest 0.5 step within [z_base, 4.0], avoiding huge >1440px zoomed canvases
                z_max_safe = min(4.0, 1440.0 / float(max(1, crop_w)))
                z_rec = min(z_max_safe, max(z_base, math.ceil(z_needed * 2.0) / 2.0))
                z_rec = round(max(1.5, min(4.0, z_rec)), 1)
            else:
                z_rec = z_base
            # Render-space union bbox for drawing dashed frame
            rx1 = min(rects[k][0] for k in comp)
            ry1 = min(rects[k][1] for k in comp)
            rx2 = max(rects[k][2] for k in comp)
            ry2 = max(rects[k][3] for k in comp)
            clusters.append(
                {
                    "id": f"D{cid_num}",
                    "count": len(comp),
                    "bounds": [sx1, sy1, cw, ch],
                    "center": [cx, cy],
                    "zoom_params": {
                        "center": [cx, cy],
                        "crop_width": crop_w,
                        "crop_height": crop_h,
                        "zoom": z_rec,
                    },
                    "_member_indices": comp,
                    "_img_rect": (rx1, ry1, rx2, ry2),
                }
            )
            cid_num += 1

    normal_indices = [i for i in range(len(items)) if i not in clustered_set]
    return normal_indices, clusters


def _draw_dashed_rect(
    draw: ImageDraw.ImageDraw,
    rect: tuple[float, float, float, float],
    color,
    width: int = 2,
    dash: int = 7,
    gap: int = 4,
) -> None:
    x1, y1, x2, y2 = [int(round(v)) for v in rect]
    x = x1
    while x < x2:
        draw.line([(x, y1), (min(x2, x + dash), y1)], fill=color, width=width)
        draw.line([(x, y2), (min(x2, x + dash), y2)], fill=color, width=width)
        x += dash + gap
    y = y1
    while y < y2:
        draw.line([(x1, y), (x1, min(y2, y + dash))], fill=color, width=width)
        draw.line([(x2, y), (x2, min(y2, y + dash))], fill=color, width=width)
        y += dash + gap


def _draw_smart_annotations(
    im: Image.Image,
    uia_items: list[dict],
    ocr_items: list[dict],
    font,
) -> tuple[Image.Image, list[dict], list[str]]:
    """
    Zero-occlusion integrated visual annotation renderer:
      - Dense congested icon clusters (`D1, D2...`) get ONE clean dashed outer boundary + single outer pill
        with ready-to-use `zoom_params` (zero stickers on icons, zero cross-row leader lines!).
      - Normal/edge controls get thin 4-corner L-brackets + 8-direction collision-free outer badges
        (large controls allow clean top-left interior fallback if surrounded).
      - Isolated cramped icons with zero collision-free slots omit drawing their badge on the image
        (never occluding UI pixels!) and are listed in `omitted_crowded_ids`.
    """
    img_w, img_h = im.size
    all_items: list[dict] = []

    def encloses_child(parent):
        x, y, w, h = parent["_pixel_box"]
        for child in uia_items + ocr_items:
            if child is parent:
                continue
            cx, cy, cw, ch = child["_pixel_box"]
            if (cw * ch < w * h * .95 and x - 1 <= cx and y - 1 <= cy
                    and cx + cw <= x + w + 1 and cy + ch <= y + h + 1):
                return True
        return False

    for idx, it in enumerate(uia_items, 1):
        it["id"] = str(idx)
        role = str(it.get("role") or "").strip().lower()
        actions = {str(action).strip().lower() for action in it.get("actions") or []}
        if role in _CONTAINER_ROLES and not actions.intersection(_ACTIONABLE_VERBS) and encloses_child(it):
            # Retain the semantic ref in JSON. A layout wrapper is neither
            # a physical target nor an obstacle for badges on its children.
            it["label_drawn"] = False
            continue
        it["_kind"] = "uia"
        it["_color"] = UIA_PALETTE[(idx - 1) % len(UIA_PALETTE)]
        all_items.append(it)
    for it in ocr_items:
        it["_kind"] = "ocr"
        it["_color"] = OCR_COLOR
        all_items.append(it)

    if not all_items:
        return im, [], []

    overlay = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    # Measure representative 2-digit badge size in actual render pixels
    sample_bb = odraw.textbbox((0, 0), "88", font=font)
    bw_rep = float((sample_bb[2] - sample_bb[0]) + 6)
    bh_rep = float((sample_bb[3] - sample_bb[1]) + 4)

    normal_indices, clusters = detect_dense_clusters_render_space(all_items, img_w, img_h, bw_rep, bh_rep)

    all_elem_rects: list[tuple[float, float, float, float]] = []
    for it in all_items:
        x, y, w, h = [float(v) for v in it["_pixel_box"]]
        all_elem_rects.append((x, y, x + w, y + h))

    placed_badges: list[tuple[float, float, float, float]] = []
    cluster_palette = [(56, 189, 248), (192, 132, 252), (52, 211, 153), (251, 191, 36)]

    # 1) Draw Dense Clusters (D1, D2...)
    clean_clusters: list[dict] = []
    for ci, cl in enumerate(clusters):
        col = cluster_palette[ci % len(cluster_palette)]
        rx1, ry1, rx2, ry2 = cl["_img_rect"]
        fx1 = max(2.0, rx1 - 3.0)
        fy1 = max(2.0, ry1 - 3.0)
        fx2 = min(float(img_w - 3), rx2 + 3.0)
        fy2 = min(float(img_h - 3), ry2 + 3.0)
        _draw_dashed_rect(odraw, (fx1, fy1, fx2, fy2), (col[0], col[1], col[2], 230), width=2, dash=7, gap=4)

        lbl = f"{cl['id']} ({cl['count']})"
        bb = odraw.textbbox((0, 0), lbl, font=font)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        pw, ph = float(tw + 10), float(th + 4)
        pill_slots = (
            (fx1, fy1 - ph - 3.0),
            (fx1, fy2 + 3.0),
            (fx2 - pw, fy1 - ph - 3.0),
            (fx2 - pw, fy2 + 3.0),
            (fx2 + 3.0, fy1),
            (fx1 - pw - 3.0, fy1),
        )
        chosen_pill = None
        for px1, py1 in pill_slots:
            cand = (max(1.0, min(img_w - pw - 1.0, px1)), max(1.0, min(img_h - ph - 1.0, py1)))
            pr = (cand[0], cand[1], cand[0] + pw, cand[1] + ph)
            if all(_rect_intersect_area(pr, pb) == 0.0 for pb in placed_badges) and all(
                _rect_intersect_area(pr, er) == 0.0 for er in all_elem_rects
            ):
                chosen_pill = pr
                break
        if chosen_pill is None:
            px1 = max(1.0, min(img_w - pw - 1.0, fx1))
            py1 = max(1.0, fy1 - ph - 3.0) if fy1 - ph - 3.0 >= 1.0 else min(img_h - ph - 1.0, fy2 + 3.0)
            chosen_pill = (px1, py1, px1 + pw, py1 + ph)
        placed_badges.append(chosen_pill)
        odraw.rounded_rectangle(
            chosen_pill,
            radius=4,
            fill=(15, 23, 42, 235),
            outline=(col[0], col[1], col[2], 255),
            width=1,
        )
        odraw.text((chosen_pill[0] + 5, chosen_pill[1] + 2 - bb[1]), lbl, fill=(col[0], col[1], col[2], 255), font=font)

        member_ids: list[str] = []
        for m_idx in cl["_member_indices"]:
            all_items[m_idx]["cluster_id"] = cl["id"]
            all_items[m_idx]["label_drawn"] = False
            member_ids.append(all_items[m_idx]["id"])
        clean_clusters.append(
            {
                "id": cl["id"],
                "count": cl["count"],
                "bounds": cl["bounds"],
                "center": cl["center"],
                "zoom_params": cl["zoom_params"],
                "member_ids": member_ids,
            }
        )

    # 2) Draw Normal / Edge elements with thin 4-corner L-brackets + strictly collision-free badges
    omitted_crowded_ids: list[str] = []
    for i in normal_indices:
        it = all_items[i]
        x1, y1, x2, y2 = all_elem_rects[i]
        ew, eh = x2 - x1, y2 - y1
        col = it["_color"]
        lbl = str(it["id"])
        bb = odraw.textbbox((0, 0), lbl, font=font)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        bdw, bdh = float(tw + 6), float(th + 4)
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0

        # 8 outside directions strictly non-overlapping with ALL elements & prior badges
        slots: list[tuple[float, float, bool]] = [
            (cx - bdw / 2.0, y1 - bdh - 2.0, False),    # Top
            (cx - bdw / 2.0, y2 + 2.0, False),          # Bottom
            (x2 + 2.0, cy - bdh / 2.0, False),          # Right
            (x1 - bdw - 2.0, cy - bdh / 2.0, False),    # Left
            (x2 - bdw, y1 - bdh - 2.0, False),          # Top-Right
            (x1, y1 - bdh - 2.0, False),                # Top-Left
            (x2 - bdw, y2 + 2.0, False),                # Bottom-Right
            (x1, y2 + 2.0, False),                      # Bottom-Left
        ]
        # Spacious tile/button interior top-left corner exception (e.g. >=64x30px zoomed tiles or large buttons;
        # keeps center icon/text completely clear while allowing 100% labeling on zoomed auto-unclustered grids)
        if ew >= 3.2 * bdw and eh >= 2.5 * bdh:
            slots.append((x1 + 3.0, y1 + 3.0, True))

        chosen = None
        for px1, py1, is_inner in slots:
            cand = (px1, py1, px1 + bdw, py1 + bdh)
            if cand[0] < 1.0 or cand[1] < 1.0 or cand[2] > img_w - 1.0 or cand[3] > img_h - 1.0:
                continue
            if any(_rect_intersect_area(cand, pb) > 0.0 for pb in placed_badges):
                continue
            hit_elem = False
            for j, er in enumerate(all_elem_rects):
                if is_inner and j == i:
                    continue
                if _rect_intersect_area(cand, er) > 0.0:
                    hit_elem = True
                    break
            if not hit_elem:
                chosen = cand
                break

        if chosen is not None:
            # At low output widths, a frame can cover an entire tiny icon.
            # Keep its external numbered badge and leave the icon untouched.
            if min(ew, eh) >= 8:
                rgba = (min(255, col[0] + 28), min(255, col[1] + 28), min(255, col[2] + 28), 235)
                arm = min(10, int(min(ew, eh) * 0.28))
                odraw.line([(x1, y1 + arm), (x1, y1), (x1 + arm, y1)], fill=rgba, width=2)
                odraw.line([(x2 - arm, y1), (x2, y1), (x2, y1 + arm)], fill=rgba, width=2)
                odraw.line([(x1, y2 - arm), (x1, y2), (x1 + arm, y2)], fill=rgba, width=2)
                odraw.line([(x2 - arm, y2), (x2, y2), (x2, y2 - arm)], fill=rgba, width=2)
            placed_badges.append(chosen)
            odraw.rounded_rectangle(chosen, radius=3, fill=(col[0], col[1], col[2], 225))
            odraw.text((chosen[0] + 3, chosen[1] + 2 - bb[1]), lbl, fill=(255, 255, 255, 255), font=font)
            it["label_drawn"] = True
        else:
            # Orphan cramped icon: omit badge rather than occluding neighboring UI pixels!
            it["label_drawn"] = False
            it["label_omitted"] = True
            omitted_crowded_ids.append(lbl)

    for it in all_items:
        it.pop("_kind", None)
        it.pop("_color", None)

    out_im = Image.alpha_composite(im.convert("RGBA"), overlay).convert("RGB")
    return out_im, clean_clusters, omitted_crowded_ids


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


def _choose_ruler_steps(ww: float, wh: float, scale_x: float, scale_y: float) -> tuple[int, int]:
    """Choose adaptive (major_step, minor_step) in 1:1 physical screen pixels so labels never overlap."""
    max_span = max(float(ww), float(wh))
    sx = max(0.05, float(scale_x))
    sy = max(0.05, float(scale_y))
    if max_span <= 240:
        min_pref = 20
    elif max_span <= 420:
        min_pref = 20 if sx >= 2.25 else 25
    elif max_span <= 760:
        min_pref = 50
    elif max_span <= 1500:
        min_pref = 100
    else:
        min_pref = 200

    candidates = (10, 20, 25, 50, 100, 200, 250, 500)
    major = 500
    for c in candidates:
        if c < min_pref:
            continue
        if c * sx >= 44.0 and c * sy >= 24.0:
            major = c
            break

    minor_map = {
        10: 5,
        20: 10,
        25: 5,
        50: 10,
        100: 25,
        200: 50,
        250: 50,
        500: 100,
    }
    minor = minor_map.get(major, max(5, major // 4))
    min_scale = min(sx, sy)
    if minor * min_scale < 8.0:
        half = major // 2
        minor = half if (half * min_scale >= 8.0 and major % 2 == 0) else 0
    return major, minor


def _ruler_metrics(font, wy: float, wh: float):
    # Measure label extents so negative / 4-digit coordinates never clip
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    y_samples = [str(int(math.floor(wy))), str(int(math.ceil(round(wy + wh, 6)))), "-1000"]
    max_y_w = 0
    max_lbl_h = 10
    for s in y_samples:
        bb = probe.textbbox((0, 0), s, font=font)
        max_y_w = max(max_y_w, bb[2] - bb[0])
        max_lbl_h = max(max_lbl_h, bb[3] - bb[1])

    tick_major = 8
    tick_minor = 4
    mt = max(26, max_lbl_h + tick_major + 8)
    mb = mt
    ml = max(44, max_y_w + tick_major + 10)
    mr = ml
    return mt, mb, ml, mr, tick_major, tick_minor


def _resize_capture(im, zoom, max_width, grid, font, wy, wh, *, detail):
    """Budget the final framed width. Resample once, even with a large zoom."""
    limit = (0 if detail else 1440) if max_width is None else int(max_width)
    if limit < 0:
        raise ValueError("max_width must be nonnegative.")
    if limit and grid:
        _, _, ml, mr, _, _ = _ruler_metrics(font, wy, wh)
        limit -= ml + mr
        if limit < 1:
            raise ValueError("max_width is too small for the coordinate ruler.")
    w, h = im.size
    ratio = min(zoom, limit / w) if limit else zoom
    target = max(1, round(w * ratio)), max(1, round(h * ratio))
    return im if target == im.size else im.resize(target, Image.Resampling.LANCZOS)


def _save_capture(im, out_img, quality, prefix="shot"):
    """The in-process path never creates an output file. CLI paths stay supported."""
    if str(out_img) == ":memory:":
        import vision_tools
        jpeg = vision_tools.encode_jpeg(im, quality)
        if getattr(_INPROCESS_CTX, "capturing", False):
            return {"_jpeg_bytes": jpeg, "image_kb": round(len(jpeg) / 1024, 1)}
        import base64
        return {"_jpeg_base64": base64.b64encode(jpeg).decode("ascii"), "image_kb": round(len(jpeg) / 1024, 1)}
    if out_img is None:
        out_img = _temp_image(prefix, ".jpg", im, format="JPEG", quality=quality)
    else:
        out_img.parent.mkdir(parents=True, exist_ok=True)
        if out_img.suffix.lower() in (".jpg", ".jpeg"):
            im.save(out_img, format="JPEG", quality=quality)
        else:
            im.save(out_img, format="PNG")
    return {"image_path": str(out_img), "image_kb": round(out_img.stat().st_size / 1024, 1)}


def _draw_external_ruler(
    im: Image.Image,
    font,
    wx: float,
    wy: float,
    scale_x: float,
    scale_y: float,
    *,
    grid_lines: bool = True,
    highlight_center: tuple[float, float] | None = None,
) -> tuple[Image.Image, dict]:
    """
    Frame `im` inside a Photoshop/Figma-style external dark coordinate ruler along all 4 sides.
    - ZERO UI pixels are occluded by numbers, pills, or tick marks (all ticks & labels sit strictly
      outside the original UI rectangle).
    - Optional ultra-faint internal hairline guides (~11% opacity) can be turned off (`grid_lines=False`)
      for 100% pixel-exact untouched interior content.
    - Adaptive physical coordinate ticks always stay 1:1 with true Windows screen pixels (including
      zoomed crops, downsampled frames, and negative-coordinate secondary monitors).
    """
    content = im.convert("RGB")
    img_w, img_h = content.size
    ww = img_w / scale_x if scale_x > 0 else float(img_w)
    wh = img_h / scale_y if scale_y > 0 else float(img_h)
    major, minor = _choose_ruler_steps(ww, wh, scale_x, scale_y)

    # Optional ultra-faint internal hairline guides (~11% opacity) on major physical multiples only
    if grid_lines:
        overlay = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        guide_rgba = (56, 189, 248, 28)  # ~11% translucent sky-cyan hairline
        first_sx = int(math.ceil(wx / major) * major)
        sx = first_sx
        while sx <= wx + ww + 1e-6:
            ox = int(round((sx - wx) * scale_x))
            if 0 < ox < img_w:
                odraw.line([(ox, 0), (ox, img_h - 1)], fill=guide_rgba, width=1)
            sx += major
        first_sy = int(math.ceil(wy / major) * major)
        sy = first_sy
        while sy <= wy + wh + 1e-6:
            oy = int(round((sy - wy) * scale_y))
            if 0 < oy < img_h:
                odraw.line([(0, oy), (img_w - 1, oy)], fill=guide_rgba, width=1)
            sy += major
        content = Image.alpha_composite(content.convert("RGBA"), overlay).convert("RGB")

    mt, mb, ml, mr, tick_major, tick_minor = _ruler_metrics(font, wy, wh)
    canvas_w = ml + img_w + mr
    canvas_h = mt + img_h + mb
    bar_bg = (20, 25, 35)
    corner_bg = (14, 18, 26)
    border_col = (71, 85, 105)
    major_tick_col = (250, 204, 21)   # crisp amber tick
    minor_tick_col = (100, 116, 139)  # cool slate minor tick
    label_col = (248, 250, 252)       # high-contrast crisp white
    corner_txt_col = (148, 163, 184)
    center_col = (251, 113, 133)      # vivid coral marker strictly on outer frame

    canvas = Image.new("RGB", (canvas_w, canvas_h), bar_bg)
    canvas.paste(content, (ml, mt))
    draw = ImageDraw.Draw(canvas)

    # 4 corner squares strictly outside UI rectangle
    draw.rectangle([0, 0, ml - 1, mt - 1], fill=corner_bg)
    draw.rectangle([ml + img_w, 0, canvas_w - 1, mt - 1], fill=corner_bg)
    draw.rectangle([0, mt + img_h, ml - 1, canvas_h - 1], fill=corner_bg)
    draw.rectangle([ml + img_w, mt + img_h, canvas_w - 1, canvas_h - 1], fill=corner_bg)

    # Subtle 1px frame border strictly 1px OUTSIDE UI pixels
    draw.line([(ml - 1, mt - 1), (ml + img_w, mt - 1)], fill=border_col, width=1)
    draw.line([(ml - 1, mt + img_h), (ml + img_w, mt + img_h)], fill=border_col, width=1)
    draw.line([(ml - 1, mt - 1), (ml - 1, mt + img_h)], fill=border_col, width=1)
    draw.line([(ml + img_w, mt - 1), (ml + img_w, mt + img_h)], fill=border_col, width=1)

    # Subtle "px" tag in top-left corner square
    px_bb = draw.textbbox((0, 0), "px", font=font)
    px_tw, px_th = px_bb[2] - px_bb[0], px_bb[3] - px_bb[1]
    draw.text(
        (max(2, (ml - px_tw) // 2), max(1, (mt - px_th) // 2) - px_bb[1]),
        "px",
        fill=corner_txt_col,
        font=font,
    )

    # Minor X ticks (top & bottom outer margins)
    if minor > 0:
        first_mx = int(math.ceil(wx / minor) * minor)
        sx = first_mx
        while sx <= wx + ww + 1e-6:
            if sx % major != 0:
                ox = int(round((sx - wx) * scale_x))
                if 0 <= ox <= img_w:
                    px = ml + ox
                    draw.line([(px, mt - tick_minor), (px, mt - 1)], fill=minor_tick_col, width=1)
                    draw.line([(px, mt + img_h), (px, mt + img_h + tick_minor - 1)], fill=minor_tick_col, width=1)
            sx += minor

    # Major X ticks + labels (top & bottom outer margins)
    first_sx = int(math.ceil(wx / major) * major)
    sx = first_sx
    last_x_right = -10**9
    while sx <= wx + ww + 1e-6:
        ox = int(round((sx - wx) * scale_x))
        if 0 <= ox <= img_w:
            px = ml + ox
            draw.line([(px, mt - tick_major), (px, mt - 1)], fill=major_tick_col, width=2)
            draw.line([(px, mt + img_h), (px, mt + img_h + tick_major - 1)], fill=major_tick_col, width=2)
            lbl = str(sx)
            bb = draw.textbbox((0, 0), lbl, font=font)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            lx = max(ml + 1, min(ml + img_w - tw - 1, px - tw // 2))
            if lx >= last_x_right + 4:
                ty = max(1, (mt - tick_major - th) // 2) - bb[1]
                by = mt + img_h + tick_major + max(1, (mb - tick_major - th) // 2) - bb[1]
                draw.text((lx, ty), lbl, fill=label_col, font=font)
                draw.text((lx, by), lbl, fill=label_col, font=font)
                last_x_right = lx + tw
        sx += major

    # Minor Y ticks (left & right outer margins)
    if minor > 0:
        first_my = int(math.ceil(wy / minor) * minor)
        sy = first_my
        while sy <= wy + wh + 1e-6:
            if sy % major != 0:
                oy = int(round((sy - wy) * scale_y))
                if 0 <= oy <= img_h:
                    py = mt + oy
                    draw.line([(ml - tick_minor, py), (ml - 1, py)], fill=minor_tick_col, width=1)
                    draw.line([(ml + img_w, py), (ml + img_w + tick_minor - 1, py)], fill=minor_tick_col, width=1)
            sy += minor

    # Major Y ticks + labels (left & right outer margins)
    first_sy = int(math.ceil(wy / major) * major)
    sy = first_sy
    last_y_bottom = -10**9
    while sy <= wy + wh + 1e-6:
        oy = int(round((sy - wy) * scale_y))
        if 0 <= oy <= img_h:
            py = mt + oy
            draw.line([(ml - tick_major, py), (ml - 1, py)], fill=major_tick_col, width=2)
            draw.line([(ml + img_w, py), (ml + img_w + tick_major - 1, py)], fill=major_tick_col, width=2)
            lbl = str(sy)
            bb = draw.textbbox((0, 0), lbl, font=font)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            ly = max(mt + 1, min(mt + img_h - th - 1, py - th // 2))
            if ly >= last_y_bottom + 3:
                lx = max(2, ml - tick_major - 4 - tw)
                rx = ml + img_w + tick_major + 4
                draw.text((lx, ly - bb[1]), lbl, fill=label_col, font=font)
                draw.text((rx, ly - bb[1]), lbl, fill=label_col, font=font)
                last_y_bottom = ly + th
        sy += major

    # Optional center-point indicator triangles strictly on the 4 external margin edges (zero interior occlusion)
    if highlight_center is not None:
        cx_phys, cy_phys = float(highlight_center[0]), float(highlight_center[1])
        if wx <= cx_phys <= wx + ww:
            px_c = ml + int(round((cx_phys - wx) * scale_x))
            draw.polygon([(px_c, mt - 1), (px_c - 4, mt - 7), (px_c + 4, mt - 7)], fill=center_col)
            draw.polygon([(px_c, mt + img_h), (px_c - 4, mt + img_h + 6), (px_c + 4, mt + img_h + 6)], fill=center_col)
        if wy <= cy_phys <= wy + wh:
            py_c = mt + int(round((cy_phys - wy) * scale_y))
            draw.polygon([(ml - 1, py_c), (ml - 7, py_c - 4), (ml - 7, py_c + 4)], fill=center_col)
            draw.polygon([(ml + img_w, py_c), (ml + img_w + 6, py_c - 4), (ml + img_w + 6, py_c + 4)], fill=center_col)

    ruler_meta = {
        "style": "external_margin",
        "occludes_content": False,
        "grid_lines": bool(grid_lines),
        "step_px": int(major),
        "minor_step_px": int(minor),
        "margins": {"left": ml, "top": mt, "right": mr, "bottom": mb},
        "content_rect": [ml, mt, img_w, img_h],
        "scale_x": round(float(scale_x), 4),
        "scale_y": round(float(scale_y), 4),
    }
    return canvas, ruler_meta


def _draw_grid(
    im: Image.Image,
    font,
    wx: float,
    wy: float,
    scale_x: float,
    scale_y: float,
    *,
    grid_lines: bool = True,
    highlight_center: tuple[float, float] | None = None,
) -> Image.Image:
    """Backward-compatible wrapper returning the external zero-occlusion margin ruler image."""
    framed, _meta = _draw_external_ruler(
        im,
        font,
        wx,
        wy,
        scale_x,
        scale_y,
        grid_lines=grid_lines,
        highlight_center=highlight_center,
    )
    return framed


def resolve_center_region(
    center_x: int | float,
    center_y: int | float,
    crop_width: int = 400,
    crop_height: int = 260,
    bounds: tuple[int, int, int, int] | list[int] | None = None,
) -> tuple[list[int], bool]:
    """
    Compute a physical screen crop [x, y, w, h] centered at (center_x, center_y),
    sliding cleanly inward at display/window edges to preserve full crop dimensions
    without going out of bounds. Supports negative-coordinate multi-monitor layouts.
    Returns (region_list, was_clamped).
    """
    cw_req = max(64, min(1920, int(crop_width)))
    ch_req = max(64, min(1440, int(crop_height)))
    cx = float(center_x)
    cy = float(center_y)

    if bounds is not None and len(bounds) == 4:
        bx, by, bw, bh = [int(round(float(v))) for v in bounds]
    else:
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        import vision_tools

        bx = by = bw = bh = 0
        try:
            for m in vision_tools.list_monitors():
                mx, my, mw, mh = [int(v) for v in m["bounds"]]
                if mx <= cx < mx + mw and my <= cy < my + mh:
                    bx, by, bw, bh = mx, my, mw, mh
                    break
        except Exception:
            pass
        if bw <= 0 or bh <= 0:
            bx, by, bw, bh = vision_tools.virtual_desktop_bounds()

    bw = max(1, bw)
    bh = max(1, bh)
    rw = max(1, min(cw_req, bw))
    rh = max(1, min(ch_req, bh))
    ideal_x = int(round(cx - rw / 2.0))
    ideal_y = int(round(cy - rh / 2.0))
    rx = max(bx, min(bx + bw - rw, ideal_x))
    ry = max(by, min(by + bh - rh, ideal_y))
    was_clamped = (rx != ideal_x) or (ry != ideal_y) or (rw != cw_req) or (rh != ch_req)
    return [int(rx), int(ry), int(rw), int(rh)], was_clamped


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


class _InvalidRegion(ValueError):
    pass


def control_states(states):
    """Normalize the list and flag forms returned by UI Automation providers."""
    if isinstance(states, dict):
        return [key for key, enabled in states.items() if enabled]
    if isinstance(states, str):
        return [states]
    return states or []


def _intersection(rect, bounds):
    """Intersect two half-open [x, y, width, height] rectangles in the same coordinate system."""
    x, y, w, h = rect
    bx, by, bw, bh = bounds
    left, top = max(x, bx), max(y, by)
    right, bottom = min(x + w, bx + bw), min(y + h, by + bh)
    if right <= left or bottom <= top:
        return None
    return left, top, right - left, bottom - top


def _capture_region(region_str, bounds):
    try:
        x, y, w, h = (round(float(v)) for v in region_str.split(","))
    except (ValueError, OverflowError):
        raise _InvalidRegion("Region must contain four finite physical pixel values.") from None
    if w <= 0 or h <= 0:
        raise _InvalidRegion("Region width and height must be positive.")
    clipped = _intersection((x, y, w, h), tuple(map(round, bounds)))
    if not clipped:
        raise _InvalidRegion("Region is outside the captured area. Check physical coordinates.")
    return clipped


def _crop_capture(im, bounds, region_str, win=None):
    """Clip before converting units. A disjoint request must never become an edge pixel."""
    x, y, w, h = _capture_region(region_str, bounds)
    raw_id = str((win or {}).get("id") or "")
    if raw_id.startswith("w-") and raw_id[2:].isdigit():
        # Driver screenshots may include an invisible resize border after a fast capture failed.
        import desktop_scope
        visible = desktop_scope.hwnd_visible_rect(int(raw_id[2:]))
        if visible:
            clipped = _intersection((x, y, w, h), visible)
            if not clipped:
                raise _InvalidRegion("Region is outside the visible window frame.")
            x, y, w, h = clipped
    bx, by, bw, bh = map(round, bounds)
    left, top = (x - bx) * im.width // bw, (y - by) * im.height // bh
    right = math.ceil((x + w - bx) * im.width / bw)
    bottom = math.ceil((y + h - by) * im.height / bh)
    image = im.crop((left, top, right, bottom))
    image.info["screen_bounds"] = [x, y, w, h]
    return image, x, y, w, h, [x, y, w, h]


def _pixel_rect(box):
    """The integer pixels covered by a clipped box, including fractional edge pixels."""
    x, y, w, h = box
    left, top = math.floor(x), math.floor(y)
    return [left, top, math.ceil(x + w) - left, math.ceil(y + h) - top]


def _screen_label(box, bounds, scale_x, scale_y):
    """Map an image box to physical pixels. Round outward only after scaling."""
    x, y, w, h = box
    bx, by, bw, bh = bounds

    def axis(origin, span, pos, size, scale):
        # Undo floating point noise when a UIA edge makes a round trip through a fractional scale.
        limit = round(origin + span)
        start = round(origin + pos / scale, 8)
        end = round(origin + (pos + size) / scale, 8)
        lo = min(limit - 1, max(round(origin), math.floor(start)))
        return lo, min(limit, max(lo + 1, math.ceil(end)))

    x1, x2 = axis(bx, bw, x, w, scale_x)
    y1, y2 = axis(by, bh, y, h, scale_y)
    return {"screen_bounds": [x1, y1, x2 - x1, y2 - y1],
            "screen_center": [min(x2 - 1, round((x1 + x2) / 2)), min(y2 - 1, round((y1 + y2) / 2))]}


def _capture_error(exc):
    payload = {"ok": False, "error": str(exc)}
    if isinstance(exc, _InvalidRegion):
        payload["error_code"] = "INVALID_REGION"
    return _finish(payload, 1)


def _fast_capture_screen(
    screen_index: int, region_str: str | None = None
) -> tuple[Image.Image, float, float, float, float, list[int] | None]:
    """Fast in-process Win32 GDI BitBlt screen/region capture (~10-35ms, zero subprocess overhead)."""
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    import vision_tools

    mx, my, mw, mh = vision_tools.monitor_bounds(int(screen_index))
    if region_str:
        cx1, cy1, cw, ch = _capture_region(region_str, vision_tools.virtual_desktop_bounds())
        im = vision_tools.capture_region_pil(cx1, cy1, cw, ch)
        return im, float(cx1), float(cy1), float(cw), float(ch), [cx1, cy1, cw, ch]

    im = vision_tools.capture_region_pil(mx, my, mw, mh)
    return im, float(mx), float(my), float(mw), float(mh), None


_NATURALLY_BLANK_CLASSES = frozenset({
    "notepad",
    "mspaintapp",
    "consolewindowclass",
    "cascadia_hosting_window_class",
})
_NATURALLY_BLANK_APPS = frozenset({
    "notepad",
    "paint",
    "mspaint",
    "cmd",
    "powershell",
    "pwsh",
    "windowsterminal",
    "wt",
})


def _is_naturally_blank_window(win: dict | None, hwnd: int | None = None) -> bool:
    """Return True for apps whose legitimate client canvas is often solid-colored (Notepad/Paint/Terminals)."""
    if isinstance(win, dict):
        for key in ("app", "app_name"):
            raw = str(win.get(key) or "").strip().casefold()
            if raw.endswith(".exe"):
                raw = raw[:-4]
            if raw in _NATURALLY_BLANK_APPS:
                return True
    if hwnd and int(hwnd) > 0:
        try:
            if str(SCRIPT_DIR) not in sys.path:
                sys.path.insert(0, str(SCRIPT_DIR))
            import desktop_scope

            cls = desktop_scope._hwnd_class(int(hwnd)).strip().casefold()
            if cls in _NATURALLY_BLANK_CLASSES:
                return True
        except Exception:
            pass
    return False


def _fast_capture_foreground_window(
    win: dict, region_str: str | None = None
) -> tuple[Image.Image, float, float, float, float, list[int] | None] | None:
    """
    Fast in-process Win32 GDI BitBlt cropped to a currently foreground window's visible physical bounds (~20-35ms).
    Uses DWMWA_EXTENDED_FRAME_BOUNDS to trim invisible 7-14px Win10/11 shadow borders while preserving exact 1:1
    full-screen physical coordinates for 4-edge rulers, UIA overlays, and OCR click centers.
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

    rect = desktop_scope.hwnd_visible_rect(hwnd)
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

    target = (wx, wy, ww, wh)
    if region_str:
        target = _capture_region(region_str, target)
    visible = _intersection(target, vision_tools.virtual_desktop_bounds())
    if not visible:
        return None
    cx1, cy1, cw, ch = visible
    cx2, cy2 = cx1 + cw, cy1 + ch
    applied_region = list(visible) if region_str else None
    if not region_str and (cw < 16 or ch < 16):
        return None
    hdr = vision_tools.wgc_capture.hdr_white(hwnd) is not None
    im = None if hdr else vision_tools.capture_region_pil(cx1, cy1, cw, ch)
    blank = (im is not None and not _is_naturally_blank_window(win, hwnd)
             and vision_tools.is_blank_window_frame(im))
    if hdr or blank:
        # WGC returns the whole DWM rectangle even when the caller asks for a
        # small detail. Only use the same physical pixels, including on negative monitors.
        fresh = vision_tools._capture_wgc(hwnd)
        if fresh is not None and not vision_tools.is_blank_window_frame(fresh):
            x, y, width, height = fresh.info["screen_bounds"]
            if x <= cx1 and y <= cy1 and cx2 <= x + width and cy2 <= y + height:
                im = fresh.crop((cx1 - x, cy1 - y, cx2 - x, cy2 - y))
                im.info["screen_bounds"] = [cx1, cy1, cw, ch]
                return im, float(cx1), float(cy1), float(cw), float(ch), applied_region
    if im is None:
        im = vision_tools.capture_region_pil(cx1, cy1, cw, ch)
        blank = not _is_naturally_blank_window(win, hwnd) and vision_tools.is_blank_window_frame(im)
    if applied_region is None and blank:
        return None
    return im, float(cx1), float(cy1), float(cw), float(ch), applied_region


def _driver_capture(shot_cmd, path, win):
    """Shared screenshot/annotation/OCR recovery, including failed or invalid PNG output."""
    try:
        response = run_agent_desktop(shot_cmd)
        if response.get("ok") and path.exists():
            with Image.open(path) as opened:
                image = opened.convert("RGB")
            if win:
                return (*_recover_blank_window_capture(image, win), None)
            return image, "agent_desktop", False, None
    except (OSError, subprocess.TimeoutExpired) as exc:
        response = {"ok": False, "error": str(exc)}
    if win:
        import vision_tools

        try:
            hwnd = int(win["id"].removeprefix("w-"))
            image = vision_tools.capture_window_pil(hwnd)
            blank = not _is_naturally_blank_window(win, hwnd) and vision_tools.is_blank_window_frame(image)
            return image, image.info.get("capture_engine", "win32_printwindow_dwm"), blank, None
        except (ValueError, RuntimeError, OSError):
            pass
    return None, "agent_desktop", False, response


def _recover_blank_window_capture(im: Image.Image, win: dict) -> tuple[Image.Image, str, bool]:
    """
    If agent-desktop returned an unpainted solid-color GPU client area (common on background Chromium/Edge
    windows before first composite), retry with WGC / PrintWindow (DWM-cropped),
    then foreground GDI BitBlt when the window is active. Returns (image, engine_name, blank_client_warning).
    """
    try:
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        import desktop_scope
        import vision_tools

        hwnd = int(str(win.get("id") or "").removeprefix("w-"))
        natural = _is_naturally_blank_window(win, hwnd)
        if natural or not vision_tools.is_blank_window_frame(im):
            if vision_tools._prefer_wgc(hwnd):
                fresh = vision_tools._capture_wgc(hwnd)
                if fresh is not None and not vision_tools.is_blank_window_frame(fresh):
                    return fresh, fresh.info["capture_engine"], False
            return im, "agent_desktop", False

        try:
            pw_im = vision_tools.capture_window_pil(hwnd, crop_dwm=True)
            if not vision_tools.is_blank_window_frame(pw_im):
                return pw_im, pw_im.info.get("capture_engine", "win32_printwindow_dwm"), False
        except Exception:
            pass

        if user32.GetForegroundWindow() == hwnd:
            vis_rc = desktop_scope.hwnd_visible_rect(hwnd)
            if vis_rc is not None:
                wx, wy, ww, wh = vis_rc
            else:
                wb = win.get("bounds") or {}
                wx = int(round(float(wb.get("x", 0))))
                wy = int(round(float(wb.get("y", 0))))
                ww = int(round(float(wb.get("width", im.width))))
                wh = int(round(float(wb.get("height", im.height))))
            if ww > 10 and wh > 10:
                try:
                    gdi_im = vision_tools.capture_region_pil(wx, wy, ww, wh)
                    gdi_im.info["screen_bounds"] = [wx, wy, ww, wh]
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

    raw_png = None

    im = None
    applied_region = None
    ocr_source_png = None
    capture_engine = "agent_desktop"
    blank_client_warning = False

    try:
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
                return _capture_error(exc)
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
                    capture_engine = im.info.get("capture_engine", "win32_gdi_window")
            except ValueError as exc:
                return _capture_error(exc)
            except Exception:
                im = None

        if im is None:
            shot_cmd = ["screenshot"]
            if args.screen:
                shot_cmd += ["--screen", str(args.screen_index)]
            else:
                shot_cmd += ["--window-id", win["id"]]
            raw_png = _temp_image("raw", ".png")
            shot_cmd.append(str(raw_png))
            im, capture_engine, blank_client_warning, error = _driver_capture(shot_cmd, raw_png, win)
            if im is None:
                return _finish({"ok": False, "stage": "screenshot", "detail": error}, 1)
            if capture_engine == "agent_desktop":
                ocr_source_png = raw_png
            img_w, img_h = im.size

            cap_sb = im.info.get("screen_bounds") if capture_engine != "agent_desktop" else None
            if isinstance(cap_sb, list) and len(cap_sb) == 4:
                wx, wy, ww, wh = float(cap_sb[0]), float(cap_sb[1]), float(cap_sb[2]), float(cap_sb[3])
            elif win:
                wb = win["bounds"]
                wx, wy, ww, wh = float(wb["x"]), float(wb["y"]), float(wb["width"]), float(wb["height"])
            else:
                wx, wy, ww, wh = _screen_origin_bounds(getattr(args, "screen_index", 0), img_w, img_h)

            scale_x = (img_w / ww) if ww > 0 else 1.0
            scale_y = (img_h / wh) if wh > 0 else 1.0

            if getattr(args, "region", None):
                try:
                    im, wx, wy, ww, wh, applied_region = _crop_capture(im, (wx, wy, ww, wh), args.region, win)
                except _InvalidRegion as exc:
                    return _capture_error(exc)
                img_w, img_h = im.size
                scale_x, scale_y = img_w / ww, img_h / wh
                ocr_source_png = None

        ocr_base_im = im
        ocr_src_w, ocr_src_h = img_w, img_h
        zoom = float(getattr(args, "zoom", 1.0) or 1.0)
        if zoom < 1.0 or zoom > 4.0:
            zoom = max(1.0, min(4.0, zoom))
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
                            # Intersect in physical space before a fractional scale can round an edge inward.
                            target = tuple(float(b[k]) for k in ("x", "y", "width", "height"))
                            visible = _intersection(target, (wx, wy, ww, wh))
                            if visible:
                                x, y, w, h = visible
                                box = [(x - wx) * scale_x, (y - wy) * scale_y, w * scale_x, h * scale_y]
                                nid = node.get("native_id")
                                uia_items.append(
                                    {
                                        "ref_id": ref,
                                        "role": node.get("role", ""),
                                        "name": node.get("name", ""),
                                        "automation_id": nid.get("value") if isinstance(nid, dict) else None,
                                        "actions": node.get("available_actions", []),
                                        **_screen_label((x - wx, y - wy, w, h), (wx, wy, ww, wh), 1, 1),
                                        "_pixel_box": list(box),
                                    }
                                )
                                states = control_states(node.get("states"))
                                if node.get("is_password") or "secure" in states or "password" in states:
                                    uia_items[-1]["is_password"] = True
                        for child in node.get("children", []):
                            walk(child)

                walk(sdata.get("tree"))

        raw_uia_count = len(uia_items)
        uia_items, dedup_dropped_count = deduplicate_uia_elements(uia_items, img_w, img_h)

        # Count non-titlebar client controls & client UIA area coverage to trigger auto-OCR on zero-UIA and hybrid Canvas/Qt apps
        chrome_aids = {"Minimize-Restore", "Maximize-Restore", "Close", "SystemMenuBar", "TitleBar"}
        client_uia_items = [
            it for it in uia_items
            if it.get("automation_id") not in chrome_aids and it.get("name") not in ("系统", "最小化", "最大化", "关闭", "Minimize", "Maximize", "Close")
        ]
        client_uia_count = len(client_uia_items)
        client_uia_coverage = (
            _union_rect_area([it["_pixel_box"] for it in client_uia_items]) / max(1.0, float(img_w * img_h))
            if client_uia_items
            else 0.0
        )

        should_ocr = bool(
            args.ocr
            or (
                args.auto_ocr
                and (
                    client_uia_count <= 2
                    or (client_uia_count <= 8 and client_uia_coverage < 0.08)
                )
            )
        )
        ocr_items = []
        ocr_lang_used = None
        ocr_scale = 1
        if should_ocr:
            small_region = bool(getattr(args, "region", None))
            req_lang = getattr(args, "lang", "zh-Hans-CN") or "zh-Hans-CN"
            if req_lang == "both":
                ocr_res = run_win_ocr(ocr_source_png, lang="zh-Hans-CN", pil_image=ocr_base_im, small_region=small_region)
                zh_matches = _image_matches(ocr_base_im, ocr_res, None, split_horizontal=True) if ocr_res.get("ok") else []
                if (not ocr_res.get("ok")) or (not zh_matches) or _is_latin_dominant_ocr(zh_matches):
                    en_res = run_win_ocr(ocr_source_png, lang="en-US", pil_image=ocr_base_im, small_region=small_region)
                    if en_res.get("ok") and ((not ocr_res.get("ok")) or _image_matches(ocr_base_im, en_res, None, split_horizontal=True)):
                        ocr_res = en_res
            else:
                ocr_res = run_win_ocr(ocr_source_png, lang=req_lang, pil_image=ocr_base_im, small_region=small_region)
            if ocr_res.get("ok"):
                ocr_lang_used = ocr_res.get("lang")
                ocr_scale = ocr_res.get("ocr_scale", 1)
                raw_matches = _image_matches(ocr_base_im, ocr_res, None, split_horizontal=True)
                drawn_ocr_boxes: list[tuple[list[float], str]] = []
                idx_t = 1
                for m in raw_matches:
                    pb = m["pixel_box"]
                    ocx, ocy = pb[0] + pb[2] / 2.0, pb[1] + pb[3] / 2.0
                    m_norm = re.sub(r"\s+", "", str(m.get("text") or "")).casefold()
                    # Always skip OCR segments that duplicate an already-kept UIA control (even when ocr=True)
                    dup_uia = False
                    for u_it in uia_items:
                        ub = u_it["_pixel_box"]
                        if _true_iou(pb, ub) >= 0.60:
                            dup_uia = True
                            break
                        if ub[0] <= ocx <= ub[0] + ub[2] and ub[1] <= ocy <= ub[1] + ub[3]:
                            u_norm = re.sub(r"\s+", "", str(u_it.get("name") or "")).casefold()
                            if m_norm and u_norm and (m_norm in u_norm or u_norm in m_norm):
                                dup_uia = True
                                break
                    if dup_uia:
                        continue
                    # Avoid drawing overlapping OCR boxes from dual passes using true IoU (preserves clean sub-boxes)
                    if any(
                        _true_iou(pb, ob) > 0.50
                        or (m_norm and m_norm == o_norm and (_box_center_inside(pb, ob) or _box_center_inside(ob, pb)))
                        for ob, o_norm in drawn_ocr_boxes
                    ):
                        continue
                    drawn_ocr_boxes.append((pb, m_norm))
                    ocr_items.append(
                        {
                            "id": f"T{idx_t}",
                            "text": m["text"],
                            **_screen_label(pb, (wx, wy, ww, wh), scale_x, scale_y),
                            "_pixel_box": pb,
                        }
                    )
                    idx_t += 1

        # All semantic filtering and OCR use original coordinates. Only layout
        # of the visible badges/clusters depends on the returned image budget.
        grid_font = _load_font(11)
        im = _resize_capture(im, zoom, getattr(args, "max_width", None), getattr(args, "grid", True),
                             grid_font, wy, wh, detail=bool(applied_region and img_w <= 1024))
        img_w, img_h = im.size
        scale_x = (img_w / ww) if ww > 0 else 1.0
        scale_y = (img_h / wh) if wh > 0 else 1.0
        if (img_w, img_h) != (ocr_src_w, ocr_src_h):
            sx, sy = img_w / ocr_src_w, img_h / ocr_src_h
            for item in uia_items + ocr_items:
                x, y, width, height = item["_pixel_box"]
                item["_pixel_box"] = [x * sx, y * sy, width * sx, height * sy]

        # 3. Draw badges on content, then apply the external margin ruler.
        draw_boxes = getattr(args, "draw_boxes", True)
        ruler_meta = None
        dense_clusters: list[dict] = []
        omitted_crowded_ids: list[str] = []

        if draw_boxes:
            im, dense_clusters, omitted_crowded_ids = _draw_smart_annotations(im, uia_items, ocr_items, grid_font)
            for it in uia_items:
                it.pop("_pixel_box", None)
            for it in ocr_items:
                it.pop("_pixel_box", None)
        else:
            for i, it in enumerate(uia_items, 1):
                it["id"] = str(i)
                it.pop("_pixel_box", None)
            for it in ocr_items:
                it.pop("_pixel_box", None)

        if getattr(args, "grid", True):
            im, ruler_meta = _draw_external_ruler(
                im,
                grid_font,
                wx,
                wy,
                scale_x,
                scale_y,
                grid_lines=bool(getattr(args, "grid_lines", False)),
            )
            img_w, img_h = im.size

        output_image = _save_capture(im, Path(args.out) if args.out else None, 88, "annotated")
    finally:
        _finalize_temp_image(raw_png)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    result = {
        "ok": True,
        "elapsed_ms": elapsed_ms,
        "capture_engine": capture_engine,
        **output_image,
        "image_size": [img_w, img_h],
        "original_size": [ocr_src_w, ocr_src_h],
        "screen_bounds": [int(round(v)) for v in (wx, wy, ww, wh)],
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
        "raw_uia_count": raw_uia_count,
        "dedup_dropped_count": dedup_dropped_count,
        "client_uia_count": client_uia_count,
        "client_uia_coverage": round(client_uia_coverage, 4),
        "dense_clusters": dense_clusters,
        "omitted_crowded_ids": omitted_crowded_ids,
        "ocr_triggered": should_ocr,
        "ocr_lang": ocr_lang_used,
        "ocr_scale": ocr_scale,
        "ocr_count": len(ocr_items),
        "uia_elements": uia_items,
        "ocr_elements": ocr_items,
    }
    if ruler_meta is not None:
        result["ruler"] = ruler_meta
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
    temp_files: list[Path] = []
    gdi_captured = False
    capture_engine = "image"
    blank_client_warning = False

    try:
        if args.image:
            img_path = Path(args.image)
            if not img_path.exists():
                return _finish({"ok": False, "error": f"Image not found: {img_path}"}, 1)
            with Image.open(img_path) as opened:
                im = opened.convert("RGB")
            img_w, img_h = im.size
            if args.offset:
                ox, oy = [float(v) for v in args.offset.split(",")]
            else:
                ox, oy = 0.0, 0.0
            wx, wy, ww, wh = ox, oy, float(img_w), float(img_h)
        elif args.screen:
            try:
                im, wx, wy, ww, wh, _ = _fast_capture_screen(
                    getattr(args, "screen_index", 0), getattr(args, "region", None)
                )
                tmp_shot = _temp_image("ocr_shot", ".bmp", im, format="BMP")
                temp_files.append(tmp_shot)
                img_path = tmp_shot
                img_w, img_h = im.size
                gdi_captured = True
                capture_engine = "win32_gdi"
            except ValueError as exc:
                return _capture_error(exc)
            except Exception:
                tmp_shot = _temp_image("ocr_shot", ".png")
                temp_files.append(tmp_shot)
                shot_res = run_agent_desktop(["screenshot", "--screen", str(args.screen_index), str(tmp_shot)])
                if not shot_res.get("ok") or not tmp_shot.is_file() or not tmp_shot.stat().st_size:
                    return _finish({"ok": False, "stage": "screenshot", "detail": shot_res}, 1)
                img_path = tmp_shot
                with Image.open(img_path) as opened:
                    im = opened.convert("RGB")
                img_w, img_h = im.size
                wx, wy, ww, wh = _screen_origin_bounds(getattr(args, "screen_index", 0), img_w, img_h)
                capture_engine = "agent_desktop"
        else:
            win = resolve_window(args.window_id, args.app)
            if not win:
                return _finish({"ok": False, "error": "Target window not found."}, 1)
            fg_fast = None
            try:
                fg_fast = _fast_capture_foreground_window(win, getattr(args, "region", None))
            except ValueError as exc:
                return _capture_error(exc)
            except Exception:
                fg_fast = None
            if fg_fast is not None:
                im, wx, wy, ww, wh, _ = fg_fast
                tmp_shot = _temp_image("ocr_shot", ".bmp", im, format="BMP")
                temp_files.append(tmp_shot)
                img_path = tmp_shot
                img_w, img_h = im.size
                gdi_captured = True
                capture_engine = im.info.get("capture_engine", "win32_gdi_window")
            else:
                tmp_shot = _temp_image("ocr_shot", ".png")
                temp_files.append(tmp_shot)
                im, capture_engine, blank_client_warning, error = _driver_capture(
                    ["screenshot", "--window-id", win["id"], str(tmp_shot)], tmp_shot, win)
                if im is None:
                    return _finish({"ok": False, "stage": "screenshot", "detail": error}, 1)
                if capture_engine != "agent_desktop" and not getattr(args, "region", None):
                    recovered_tmp = _temp_image("ocr_rec", ".bmp", im, format="BMP")
                    temp_files.append(recovered_tmp)
                    img_path = recovered_tmp
                else:
                    img_path = tmp_shot
                img_w, img_h = im.size
                cap_sb = im.info.get("screen_bounds") if capture_engine != "agent_desktop" else None
                if isinstance(cap_sb, list) and len(cap_sb) == 4:
                    wx, wy, ww, wh = float(cap_sb[0]), float(cap_sb[1]), float(cap_sb[2]), float(cap_sb[3])
                else:
                    wb = win["bounds"]
                    wx, wy, ww, wh = float(wb["x"]), float(wb["y"]), float(wb["width"]), float(wb["height"])

        scale_x = (img_w / ww) if ww > 0 else 1.0
        scale_y = (img_h / wh) if wh > 0 else 1.0

        ocr_pil_im = im
        if getattr(args, "region", None) and not gdi_captured:
            try:
                cropped, wx, wy, ww, wh, _ = _crop_capture(im, (wx, wy, ww, wh), args.region, win)
            except _InvalidRegion as exc:
                return _capture_error(exc)
            if cropped.mode != "RGB":
                cropped = cropped.convert("RGB")
            img_w, img_h = cropped.size
            crop_ocr_tmp = _temp_image("ocr_crop", ".bmp", cropped, format="BMP")
            temp_files.append(crop_ocr_tmp)
            img_path = crop_ocr_tmp
            ocr_pil_im = cropped
            scale_x = (img_w / ww) if ww > 0 else 1.0
            scale_y = (img_h / wh) if wh > 0 else 1.0

        langs = ["zh-Hans-CN", "en-US"] if args.lang == "both" else [args.lang]
        dedup_overlap = bool(getattr(args, "dedup_overlap", False) or not args.query)
        needed_hits = max(1, int(getattr(args, "index", 0) or 0) + 1) if args.query else 1
        matches = []
        used_lang = None
        last_ocr = None
        last_ok_lang = None
        any_ocr_ok = False
        best_exact_matches = []
        best_exact_lang = None
        best_exact_count = 0
        best_fuzzy_matches = []
        best_fuzzy_lang = None
        ocr_scales = {}
        for idx_lg, lg in enumerate(langs):
            ocr_res = run_win_ocr(
                img_path,
                lang=lg,
                dedup_overlap=dedup_overlap,
                pil_image=ocr_pil_im,
                small_region=bool(getattr(args, "region", None)),
                query=args.query,
                min_exact_hits=needed_hits,
            )
            last_ocr = ocr_res
            if not ocr_res.get("ok"):
                continue
            any_ocr_ok = True
            cur_lang = ocr_res.get("lang") or lg
            last_ok_lang = cur_lang
            ocr_scales[cur_lang] = ocr_res.get("ocr_scale", 1)
            cur_matches = _image_matches(ocr_pil_im, ocr_res, args.query)
            if args.query:
                exact_count = sum(1 for m in cur_matches if not m.get("fuzzy"))
                if exact_count >= needed_hits:
                    matches = cur_matches
                    used_lang = cur_lang
                    break
                if exact_count > best_exact_count:
                    best_exact_count = exact_count
                    best_exact_matches = cur_matches
                    best_exact_lang = cur_lang
                elif exact_count == 0 and cur_matches and (
                    not best_fuzzy_matches
                    or _fuzzy_rank(cur_matches, needed_hits) > _fuzzy_rank(best_fuzzy_matches, needed_hits)
                ):
                    best_fuzzy_matches = cur_matches
                    best_fuzzy_lang = cur_lang
            else:
                if cur_matches:
                    matches = cur_matches
                    used_lang = cur_lang
                    # On full-page extraction with lang='both', if zh-Hans-CN found English/Latin-only text,
                    # also run en-US so English word spacing & punctuation aren't degraded by the CJK recognizer.
                    if idx_lg == 0 and len(langs) > 1 and _is_latin_dominant_ocr(cur_matches):
                        continue
                    break
        if not matches and best_exact_matches:
            matches = best_exact_matches
            used_lang = best_exact_lang
        elif not matches and best_fuzzy_matches:
            matches = best_fuzzy_matches
            used_lang = best_fuzzy_lang
        if used_lang is None and last_ok_lang is not None:
            used_lang = last_ok_lang

        enriched = []
        for m in matches:
            box = m["pixel_box"]
            enriched.append(
                {
                    "text": m["text"],
                    "line_text": m.get("line_text", m["text"]),
                    "fuzzy": m.get("fuzzy", False),
                    "score": m.get("score", 1.0),
                    **_screen_label(box, (wx, wy, ww, wh), scale_x, scale_y),
                    "pixel_bounds": _pixel_rect(box),
                }
            )

        click_result = None
        if (args.click or args.double_click or args.right_click) and enriched:
            if not 0 <= args.index < len(enriched):
                return _finish({"ok": False, "error": "OCR match index out of range.", "matches": enriched}, 1)
            cx, cy = enriched[args.index]["screen_center"]
            click_cmd = ["--headed", "mouse-click", "--xy", f"{cx},{cy}"]
            if args.double_click:
                click_cmd += ["--count", "2"]
            elif args.right_click:
                click_cmd += ["--button", "right"]
            click_result = run_agent_desktop(click_cmd)

        out = {
            "ok": True,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "capture_engine": capture_engine,
            "lang": used_lang,
            "ocr_scale": ocr_scales.get(used_lang, 1),
            "query": args.query,
            "match_count": len(enriched),
            "matches": enriched,
            "click_result": click_result,
        }
        if blank_client_warning:
            out["blank_client_warning"] = True
            out["blank_client_hint"] = "Window client area appears unpainted/solid; focus the window or use screen=True if it is a background hardware-accelerated window."
        if not any_ocr_ok and last_ocr and not last_ocr.get("ok"):
            out["ok"] = False
            out["error"] = last_ocr.get("error")
        return _finish(out, 0 if out["ok"] else 1)
    finally:
        for p_clean in temp_files:
            _finalize_temp_image(p_clean)


# ---------------------------------------------------------------------------
# Subcommand 3: smart-input (UIA set-value first -> Lossless Clipboard Paste)
# ---------------------------------------------------------------------------
class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
        ("active", wintypes.HWND), ("focus", wintypes.HWND),
        ("capture", wintypes.HWND), ("menu_owner", wintypes.HWND),
        ("move_size", wintypes.HWND), ("caret", wintypes.HWND), ("rect", wintypes.RECT),
    ]


def _input_focus():
    """Identify a native focus change even when the foreground window stays the same."""
    info = _GuiThreadInfo()
    info.cbSize = ctypes.sizeof(info)
    if user32.GetGUIThreadInfo(0, ctypes.byref(info)):
        return info.active, info.focus
    return user32.GetForegroundWindow(), None


def _native_edit(hwnd):
    import desktop_scope
    return desktop_scope._hwnd_class(hwnd).lower() in ("edit", "richedit", "richedit20a", "richedit20w", "richedit50w")


def _legacy_ref_focused(ref):
    current = run_agent_desktop(["is", ref, "--property", "focused"])
    return bool(current.get("ok") and (current.get("data") or {}).get("result") is True)


@contextmanager
def input_context(check, session_id, scope, on_sent=None):
    """Carry the caller's deadline and key ownership into the in-process helper."""
    previous = getattr(_INPROCESS_CTX, "input_context", None)
    current = {"check": check, "owner": {"session_id": session_id, "scope": scope}, "on_sent": on_sent}
    _INPROCESS_CTX.input_context = current
    try:
        yield current
    finally:
        _INPROCESS_CTX.input_context = previous


def bind_input_window(hwnd, observed):
    """After activation, even explicit targets must respect a subsequent takeover."""
    context = getattr(_INPROCESS_CTX, "input_context", None)
    if context is not None:
        import gui_overlay
        if not all(observed) or observed[0] != hwnd or context.setdefault("window", observed) != observed:
            raise gui_overlay.TargetChangedError()


def verify_input_window():
    context = getattr(_INPROCESS_CTX, "input_context", None)
    if context and "window" in context:
        import gui_overlay
        if context["window"] != gui_overlay.foreground_identity():
            raise gui_overlay.TargetChangedError()


def verify_bound_focus(*, bind=False):
    """Check native focus at the send boundary without calling a UIA provider."""
    context = getattr(_INPROCESS_CTX, "input_context", None)
    if context is None:
        return
    verify_input_window()
    if bind and "bound_focus" not in context:
        context["bound_focus"] = _input_focus()
    target = context.get("bound_focus")
    if target is not None and (not all(target) or target != _input_focus()):
        import gui_overlay
        raise gui_overlay.TargetChangedError()


def _input_owner():
    context = getattr(_INPROCESS_CTX, "input_context", None)
    return context["owner"] if context else {}


def press_checked(combo, verify):
    import gui_overlay
    import win32_input

    def target():
        # Let press_key report a failed release even if the target changed
        # mid-chord. Explicit stops and script deadlines always propagate.
        try:
            verify()
        except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError):
            raise
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            return False
        return True

    return win32_input.press_key(combo, verify_target=target, **_input_owner())


def type_checked(text, delay, check, verify, result, *, before_send=None):
    """Count only completed batches. A partial SendInput failure may have sent more."""
    import gui_overlay
    import win32_input

    context = getattr(_INPROCESS_CTX, "input_context", None)
    progress = context.get("on_sent") if context else None

    def advance(count):
        result["issued_count"] = start + count
        if progress:
            progress(result["issued_count"])

    result["issued_count"] = 0
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for part in re.findall(r"[^\n\t]+|[\n\t]", normalized):
        verify()
        start = result["issued_count"]
        result["input_started"] = True
        typed = win32_input.type_unicode(part, delay_ms=delay, cancel_check=check,
                                         before_send=before_send or verify, on_sent=advance,
                                         **_input_owner())
        if not typed.get("ok"):
            result["type_result"] = typed
            raise RuntimeError("Unicode input incomplete.")
        if result["issued_count"] != start + len(part):
            advance(len(part))
        # Tab and Enter may move focus. Do not batch them with the following field.
        if part in ("\n", "\t"):
            gui_overlay.interruptible_sleep(.06)
    result["type_result"] = {**typed, "length": result["issued_count"]}


def cmd_smart_input(args):
    import gui_overlay
    try:
        gui_overlay.check_cancelled()
        return _smart_input(args, gui_overlay)
    except (gui_overlay.UserCancelledError, gui_overlay.TargetChangedError) as exc:
        return _finish(dict(exc.payload), 1)


def _smart_input(args, gui_overlay):
    t0 = time.perf_counter()
    if args.text_file:
        text = Path(args.text_file).read_bytes().decode("utf-8")
    elif args.text is not None:
        text = args.text
    else:
        return _finish({"ok": False, "error": "Provide --text or --text-file"}, 1)

    context = getattr(_INPROCESS_CTX, "input_context", None)
    check = context["check"] if context else gui_overlay.check_cancelled
    locked_focus = context.get("focus") if context else None
    point_click = context.get("point_click") if context else None

    def focus_valid():
        if args.window_id and user32.GetForegroundWindow() != int(args.window_id.removeprefix("w-")):
            return False
        return locked_focus is None or (all(locked_focus) and locked_focus == _input_focus())

    def ready():
        check()
        if args.ref and not _legacy_ref_focused(args.ref):
            return False
        check()
        return focus_valid()

    def verify():
        if not ready():
            raise gui_overlay.TargetChangedError()

    def press(combo, check_clipboard=None):
        def before_key():
            verify()
            if check_clipboard is not None:
                check_clipboard()
        return press_checked(combo, before_key)

    def select_all(check_clipboard=None):
        select = press("ctrl+a", check_clipboard)
        if not select.get("ok"):
            if select.get("do_not_retry"):
                result.update(do_not_retry=True, error_code=select.get("error_code", "ACTION_UNCERTAIN"))
            raise RuntimeError("Could not select the input.")
        return select

    uia_attempt = None
    mode = str(getattr(args, "mode", "auto") or "auto").strip().lower()
    is_focused_mode = bool(getattr(args, "focused", False))
    if mode == "uia" and (not args.ref or args.xy or is_focused_mode or args.force_paste):
        return _finish({"ok": False, "error": "mode='uia' requires a ref without a paste or point target.",
                        "clipboard_touched": False}, 1)

    if not text or len(text) > 16000 or "\x00" in text:
        return _finish({"ok": False, "error": "Provide 1–16000 Unicode characters without a null character."}, 1)
    if is_focused_mode and locked_focus is None and focus_valid():
        locked_focus = _input_focus()
    if context and (is_focused_mode or mode in ("paste", "unicode_type")) and not focus_valid():
        return _finish({**gui_overlay.TargetChangedError().payload, "ok": False, "error": "Input target changed.", "clipboard_touched": False}, 1)

    # Path 0: Direct Win32 KEYEVENTF_UNICODE typing without the clipboard.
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

        result = {"ok": False, "method": "win32_unicode_type", "clipboard_touched": False}
        if args.window_id and not focus_valid():
            if context:
                return _finish({**gui_overlay.TargetChangedError().payload, **result, "error": "Input target changed."}, 1)
            check()
            result["focus_window_result"] = run_agent_desktop(["--headed", "focus-window", "--window-id", args.window_id])
            time.sleep(0.06)
            if not focus_valid():
                return _finish({**gui_overlay.TargetChangedError().payload, **result, "error": "Could not focus the requested window."}, 1)

        check()
        focus_res = run_agent_desktop(["--headed", "focus", args.ref]) if args.ref else None
        if target_xy and not (focus_res and focus_res.get("ok")):
            check()
            if top_hwnd:
                at = user32.WindowFromPoint(wintypes.POINT(*target_xy))
                if not at or (user32.GetAncestor(at, 2) or at) != top_hwnd:
                    return _finish({**gui_overlay.TargetChangedError().payload, **result, "error": "The point left the requested window."}, 1)
            focus_res = (point_click(*target_xy) if point_click
                         else win32_input.mouse_click(*target_xy, **_input_owner()))
            if focus_res.get("do_not_retry"):
                return _finish({**result, **focus_res}, 1)
        result["focus_result"] = focus_res
        locked_focus = locked_focus or _input_focus()
        if context is not None:
            context["bound_focus"] = locked_focus
        time.sleep(0.05)
        if (focus_res is not None and not focus_res.get("ok")) or not ready():
            return _finish({**gui_overlay.TargetChangedError().payload, **result, "error": "Cannot confirm the input target."}, 1)

        def check_target():
            check()
            if not focus_valid():
                raise gui_overlay.TargetChangedError()

        clear_started = enter_started = False
        try:
            if args.clear:
                check_target()
                select = select_all()
                time.sleep(0.04)
                if not ready():
                    raise gui_overlay.TargetChangedError()
                clear_started = bool(select.get("ok"))
                delete = press("backspace") if clear_started else {"ok": False}
                result["clear_result"] = {"select_all": select, "backspace": delete}
                if not delete.get("ok"):
                    raise RuntimeError("Could not clear the input.")
                time.sleep(0.04)
            delay = int(getattr(args, "char_delay_ms", 0) or 0)
            # A native Edit has one field per HWND. Keep the expensive provider
            # probe at segment boundaries, and use the pinned child for bursts.
            # Virtual fields sharing one HWND still need a probe before every send.
            before_send = None
            if args.ref and locked_focus[1] != locked_focus[0] and _native_edit(locked_focus[1]):
                before_send = check_target
            type_checked(text, delay, check_target, verify, result, before_send=before_send)
            if args.enter:
                gui_overlay.interruptible_sleep(.05)
                if not ready():
                    raise gui_overlay.TargetChangedError()
                enter_started = True
                result["enter_result"] = press("return")
                if not result["enter_result"].get("ok"):
                    raise RuntimeError("Enter was not confirmed.")
            result["ok"] = True
        except (gui_overlay.UserCancelledError, gui_overlay.TargetChangedError) as exc:
            result.update(exc.payload)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            result["error"] = str(exc)
        if not result["ok"] and (result.get("input_started") or clear_started):
            result.update(do_not_retry=True, partial_input_possible=True, delivery="unknown")
            if args.enter:
                result["enter_delivery"] = "unknown" if enter_started else "not_sent"
            result.setdefault("issued_count", 0)
        result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return _finish(result, 0 if result["ok"] else 1)

    # Path 1: Semantic headless UIA set-value (no cursor, no focus steal, no clipboard!)
    if args.ref and not args.force_paste and mode in ("auto", "uia"):
        try:
            check()
            uia_attempt = run_agent_desktop(["set-value", args.ref, text])
        except (OSError, subprocess.SubprocessError) as exc:
            uia_attempt = {"ok": False, "error": {"code": "ACTION_UNCERTAIN", "message": type(exc).__name__}}
        if uia_attempt.get("ok"):
            enter_res = None
            if args.enter:
                if args.headed_fallback:
                    try:
                        check()
                        focus = run_agent_desktop(["--headed", "focus", args.ref])
                        locked_focus = _input_focus()
                        if context is not None:
                            context["bound_focus"] = locked_focus
                        enter_res = press("return") if focus.get("ok") else focus
                    except (gui_overlay.UserCancelledError, gui_overlay.TargetChangedError) as exc:
                        return _finish({**exc.payload, "value_written": True, "do_not_retry": True,
                                        "clipboard_touched": False}, 1)
                    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                        enter_res = {"ok": False, "error": type(exc).__name__}
                    if not enter_res.get("ok"):
                        return _finish({
                            "ok": False, "method": "uia_set_value", "value_written": True,
                            "clipboard_touched": False, "do_not_retry": True,
                            "error": "Value was set, but focus or Enter could not be confirmed.",
                            "enter_result": enter_res,
                        }, 1)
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
        detail = uia_attempt.get("error")
        code = detail.get("code") if isinstance(detail, dict) else None
        unsupported = code in ("UNSUPPORTED_PATTERN", "PATTERN_NOT_SUPPORTED", "NOT_SUPPORTED", "UNSUPPORTED")
        if mode == "uia" or not args.headed_fallback or not unsupported:
            failure = {"ok": False, "method": "uia_set_value_failed", "clipboard_touched": False,
                       "uia_result": uia_attempt}
            if unsupported:
                failure["hint"] = "Use mode='paste' or mode='unicode_type' for a verified editable target."
            elif code not in ("REF_NOT_FOUND", "STALE_REF", "WINDOW_NOT_FOUND", "INVALID_PARAMS",
                              "NOT_EDITABLE", "ACCESS_DENIED"):
                failure.update(error_code="ACTION_UNCERTAIN", do_not_retry=True,
                               value_written=None, partial_input_possible=True)
            return _finish(failure, 1)

    # Path 2: Lossless Clipboard Backup -> Focus/Click (or keep current focus) -> Ctrl+V (or WM_PASTE fallback) -> Restore Clipboard
    if not args.ref and not args.xy and not is_focused_mode:
        return _finish({"ok": False, "error": "Provide --ref, --xy, or --focused"}, 1)

    # A confirmed inability to focus can use window messages only on the
    # exact native edit seen before the click. Never substitute a new child.
    def try_win32_wm_paste(target, pid, clear_first):
        import desktop_scope

        def deliver(what, end=0):
            check()
            if (not focus_valid() or not target or not pid or target == top_hwnd
                    or user32.WindowFromPoint(wintypes.POINT(*target_xy)) != target
                    or user32.GetAncestor(target, 2) != top_hwnd
                    or desktop_scope.window_pid(target) != pid
                    or desktop_scope.window_pid(top_hwnd) != pid
                    or not desktop_scope.is_window_enabled(target)
                    or not _native_edit(target)
                    or desktop_scope._get_window_long(target, -16) & (0x20 | 0x800)):  # password / read-only
                raise gui_overlay.TargetChangedError()
            verify_owner()
            check()
            out = ctypes.c_size_t()
            if not desktop_scope.send_message_timeout(target, what, 0, end, 2, 1000, ctypes.byref(out)):
                raise RuntimeError("The edit control did not confirm delivery.")

        if clear_first:
            deliver(0x00B1, -1)  # EM_SETSEL
        deliver(0x0302)  # WM_PASTE
        return {"ok": True, "mechanism": "win32_wm_paste", "hwnd": int(target)}

    restore = not bool(getattr(args, "no_clipboard_backup", False))
    target_xy = None
    if args.xy:
        target_xy = tuple(int(round(float(v))) for v in args.xy.split(","))
    elif args.ref:
        b_res = run_agent_desktop(["get", args.ref, "--property", "bounds"])
        bounds = b_res.get("data", {}).get("value") if b_res.get("ok") else None
        if isinstance(bounds, dict) and bounds.get("width", 0) > 0 and bounds.get("height", 0) > 0:
            target_xy = tuple(int(round(bounds[k] + bounds[dim] / 2)) for k, dim in (("x", "width"), ("y", "height")))

    top_hwnd = int(args.window_id.removeprefix("w-")) if args.window_id else None
    method = "clipboard_paste_focused" if is_focused_mode else "clipboard_paste"
    result = {"ok": False, "method": method, "clipboard_touched": False, "uia_attempt": uia_attempt,
              "clear_result": None, "paste_result": None, "wm_paste_result": None, "enter_result": None,
              "verified_after_paste": None, "actual_after_paste": None}
    at = target_pid = None
    if top_hwnd and not focus_valid():
        if context:
            return _finish({**gui_overlay.TargetChangedError().payload, **result, "error": "Input target changed."}, 1)
        check()
        result["focus_window_result"] = run_agent_desktop(["--headed", "focus-window", "--window-id", args.window_id])
    check()
    focus_res = run_agent_desktop(["--headed", "focus", args.ref]) if args.ref else None
    if target_xy and not (focus_res and focus_res.get("ok")):
        check()
        if top_hwnd:
            at = user32.WindowFromPoint(wintypes.POINT(*target_xy))
            if not at or (user32.GetAncestor(at, 2) or at) != top_hwnd:
                return _finish({**gui_overlay.TargetChangedError().payload, **result, "error": "The point left the requested window."}, 1)
            import desktop_scope
            target_pid = desktop_scope.window_pid(at)
        focus_res = (point_click(*target_xy) if point_click
                     else run_agent_desktop(["--headed", "mouse-click", "--xy=%d,%d" % target_xy]))
    result["focus_result"] = focus_res
    locked_focus = locked_focus or _input_focus()
    if context is not None:
        context["bound_focus"] = locked_focus
    time.sleep(.06)
    check()
    focused = (is_focused_mode or bool(focus_res and focus_res.get("ok"))) and ready()
    if not focused:
        detail = (focus_res or {}).get("error")
        code = (focus_res or {}).get("error_code") or (detail.get("code") if isinstance(detail, dict) else None)
        fallback = (top_hwnd and at and target_pid and args.xy and not args.enter and not args.ref
                    and focus_res and focus_res.get("ok") is False
                    and not any(focus_res.get(k) for k in ("do_not_retry", "paused", "user_interrupted"))
                    and code in ("NOT_FOCUSABLE", "FOCUS_FAILED", "NOT_SUPPORTED", "UNSUPPORTED_PATTERN")
                    and focus_valid())
        if not fallback:
            if focus_res and (args.xy or focus_res.get("do_not_retry")):
                result.update(do_not_retry=True, error_code=code or "ACTION_UNCERTAIN")
            return _finish({**gui_overlay.TargetChangedError().payload, **result, "error": "Cannot confirm the input target."}, 1)

    buffer = None
    issued = enter_started = False
    try:
        with paste_text(text, restore) as buffer:
            result["clipboard_touched"] = True
            time.sleep(.03)

            def verify_owner():
                if user32.GetClipboardOwner() != buffer.owner:
                    raise RuntimeError("The clipboard changed before paste.")

            verify_owner()
            if focused:
                if args.clear:
                    select = select_all(verify_owner)
                    time.sleep(.04)
                    issued = bool(select.get("ok"))
                    delete = press("backspace", verify_owner) if issued else {"ok": False}
                    result["clear_result"] = {"select_all": select, "backspace": delete}
                    if not delete.get("ok"):
                        raise RuntimeError("Could not clear the input.")
                    time.sleep(.04)
                issued = True
                sent = result["paste_result"] = press("ctrl+v", verify_owner)
            else:
                result["method"] = "clipboard_wm_paste"
                issued = True
                sent = result["wm_paste_result"] = try_win32_wm_paste(at, target_pid, args.clear)
            if not sent.get("ok"):
                raise RuntimeError("Paste was not confirmed.")
            time.sleep(max(.05, args.paste_delay_ms / 1000.0))
            if args.ref:
                # A delayed read is not evidence that a second paste is safe.
                readback = run_agent_desktop(["get", args.ref, "--property", "value"])
                if readback.get("ok"):
                    actual = result["actual_after_paste"] = readback.get("data", {}).get("value")
                    verified = actual == text or (not args.clear and text in str(actual or ""))
                    result["verified_after_paste"] = verified
                    if not verified:
                        raise RuntimeError("The target value does not match the pasted text.")
                else:
                    raise RuntimeError("Could not verify the pasted value.")
            if args.enter:
                enter_started = True
                result["enter_result"] = press("return")
                if not result["enter_result"].get("ok"):
                    raise RuntimeError("Enter was not confirmed.")
            result["ok"] = True
    except (gui_overlay.UserCancelledError, gui_overlay.TargetChangedError) as exc:
        result.update(exc.payload)
        result["ok"] = False
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        result.update(ok=False, error=str(exc))
    if not result["ok"] and issued:
        result.update(do_not_retry=True, partial_input_possible=True, delivery="unknown",
                      value_written=True if result["verified_after_paste"] else None)
        if args.enter:
            result["enter_delivery"] = "unknown" if enter_started else "not_sent"
    if buffer:
        result.update(clipboard_had_backup=bool(buffer.backup_formats), clipboard_backup_formats=list(buffer.backup_formats),
                      clipboard_restored=buffer.restored is True,
                      clipboard_newer_copy_preserved=buffer.restored is False)
    result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return _finish(result, 0 if result["ok"] else 1)


# ---------------------------------------------------------------------------
# Subcommand 4: screenshot (lightweight raw capture, zero UIA/OCR overhead)
# ---------------------------------------------------------------------------
def cmd_screenshot(args):
    t0 = time.perf_counter()
    _maybe_sweep_temp_files()
    raw_region = getattr(args, "region", None)
    raw_center = getattr(args, "center", None)
    if raw_region and raw_center:
        return _finish({"ok": False, "error": "Specify either region or center, not both."}, 1)

    win = None
    if not args.screen:
        win = resolve_window(args.window_id, args.app)
        if not win:
            return _finish({"ok": False, "error": "Target window not found. Run agent-desktop list-windows first."}, 1)

    eff_region_str = raw_region
    highlight_center: tuple[float, float] | None = None
    center_clamped = False
    if raw_center:
        try:
            parts = [float(v.strip()) for v in str(raw_center).split(",")]
            if len(parts) != 2:
                raise ValueError("center must be x,y")
            cx, cy = parts[0], parts[1]
        except Exception:
            return _finish({"ok": False, "error": "center must be 'x,y' in physical screen pixels."}, 1)
        win_bounds = None
        if win is not None:
            wb = win.get("bounds") or {}
            wb_w = int(round(float(wb.get("width", 0) or 0)))
            wb_h = int(round(float(wb.get("height", 0) or 0)))
            if wb_w >= 32 and wb_h >= 32:
                win_bounds = [
                    int(round(float(wb.get("x", 0) or 0))),
                    int(round(float(wb.get("y", 0) or 0))),
                    wb_w,
                    wb_h,
                ]
        crop_w = int(getattr(args, "crop_width", 400) or 400)
        crop_h = int(getattr(args, "crop_height", 260) or 260)
        resolved_reg, center_clamped = resolve_center_region(cx, cy, crop_w, crop_h, bounds=win_bounds)
        eff_region_str = f"{resolved_reg[0]},{resolved_reg[1]},{resolved_reg[2]},{resolved_reg[3]}"
        highlight_center = (cx, cy)

    raw_png = None

    im = None
    applied_region = None
    capture_engine = "agent_desktop"
    blank_client_warning = False

    if args.screen:
        try:
            im, wx, wy, ww, wh, applied_region = _fast_capture_screen(
                getattr(args, "screen_index", 0), eff_region_str
            )
            img_w, img_h = im.size
            scale_x = (img_w / ww) if ww > 0 else 1.0
            scale_y = (img_h / wh) if wh > 0 else 1.0
            capture_engine = "win32_gdi"
        except ValueError as exc:
            return _capture_error(exc)
        except Exception:
            im = None
    elif win is not None:
        try:
            fg_fast = _fast_capture_foreground_window(win, eff_region_str)
            if fg_fast is not None:
                im, wx, wy, ww, wh, applied_region = fg_fast
                img_w, img_h = im.size
                scale_x = (img_w / ww) if ww > 0 else 1.0
                scale_y = (img_h / wh) if wh > 0 else 1.0
                capture_engine = im.info.get("capture_engine", "win32_gdi_window")
        except ValueError as exc:
            return _capture_error(exc)
        except Exception:
            im = None

    ruler_meta = None
    try:
        if im is None:
            shot_cmd = ["screenshot"]
            if args.screen:
                shot_cmd += ["--screen", str(args.screen_index)]
            else:
                shot_cmd += ["--window-id", win["id"]]
            raw_png = _temp_image("shot_raw", ".png")
            shot_cmd.append(str(raw_png))
            im, capture_engine, blank_client_warning, error = _driver_capture(shot_cmd, raw_png, win)
            if im is None:
                return _finish({"ok": False, "stage": "screenshot", "detail": error}, 1)
            img_w, img_h = im.size
            cap_sb = im.info.get("screen_bounds") if capture_engine != "agent_desktop" else None
            if isinstance(cap_sb, list) and len(cap_sb) == 4:
                wx, wy, ww, wh = float(cap_sb[0]), float(cap_sb[1]), float(cap_sb[2]), float(cap_sb[3])
            elif win:
                wb = win["bounds"]
                wx, wy, ww, wh = float(wb["x"]), float(wb["y"]), float(wb["width"]), float(wb["height"])
            else:
                wx, wy, ww, wh = _screen_origin_bounds(getattr(args, "screen_index", 0), img_w, img_h)
            scale_x = (img_w / ww) if ww > 0 else 1.0
            scale_y = (img_h / wh) if wh > 0 else 1.0

            if eff_region_str:
                try:
                    im, wx, wy, ww, wh, applied_region = _crop_capture(im, (wx, wy, ww, wh), eff_region_str, win)
                except _InvalidRegion as exc:
                    return _capture_error(exc)
                img_w, img_h = im.size
                scale_x, scale_y = img_w / ww, img_h / wh

        orig_size = [img_w, img_h]
        raw_zoom = getattr(args, "zoom", None)
        zoom = (2.0 if highlight_center is not None else 1.0) if raw_zoom is None else float(raw_zoom)
        zoom = max(1.0, min(4.0, zoom))
        raw_grid = getattr(args, "grid", None)
        use_grid = (highlight_center is not None) if raw_grid is None else bool(raw_grid)
        grid_font = _load_font(11) if use_grid else None
        detail = bool(raw_center or (raw_region and img_w <= 1024))
        im = _resize_capture(im, zoom, getattr(args, "max_width", None), use_grid,
                             grid_font, wy, wh, detail=detail)
        img_w, img_h = im.size
        scale_x = (img_w / ww) if ww > 0 else 1.0
        scale_y = (img_h / wh) if wh > 0 else 1.0
        if use_grid:
            im, ruler_meta = _draw_external_ruler(
                im,
                grid_font,
                wx,
                wy,
                scale_x,
                scale_y,
                grid_lines=bool(getattr(args, "grid_lines", True)),
                highlight_center=highlight_center,
            )
            img_w, img_h = im.size

        quality = max(40, min(95, int(getattr(args, "quality", 85) or 85)))
        output_image = _save_capture(im, Path(args.out) if args.out else None, quality)
    finally:
        _finalize_temp_image(raw_png)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    result = {
        "ok": True,
        "elapsed_ms": elapsed_ms,
        "capture_engine": capture_engine,
        **output_image,
        "original_size": orig_size,
        "image_size": [img_w, img_h],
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
    if highlight_center is not None:
        result["center"] = [int(round(highlight_center[0])), int(round(highlight_center[1]))]
        result["center_clamped"] = bool(center_clamped)
    if ruler_meta is not None:
        result["ruler"] = ruler_meta
    if blank_client_warning:
        result["blank_client_warning"] = True
        result["blank_client_hint"] = "Window client area appears unpainted/solid; focus the window or use screen=True if it is a background hardware-accelerated window."
    return _finish(result, 0)


# ---------------------------------------------------------------------------
# UIA Read-Only Document/Window Text Extraction & Multi-Page Overlap Stitcher
# ---------------------------------------------------------------------------
def uia_document_ready(hwnd: int, timeout_ms: int = 400) -> bool:
    """Check a cached visible document without enumerating text or reading the clipboard."""
    worker = _get_ps_worker()
    if worker is None:
        return False
    result = worker.call("uia_ready", {"hwnd": int(hwnd), "timeout_ms": min(400, max(1, timeout_ms))},
                         timeout=2.0)
    return bool(result and result.get("ok") and result.get("ready"))


def uia_budget_exhausted(result: dict) -> bool:
    error = str(result.get("error") or "").casefold()
    return bool(result.get("budget_hit") or result.get("timed_out") or "timed out" in error or "timeout" in error)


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
        if isinstance(w_res, dict) and (w_res.get("ok") or uia_budget_exhausted(w_res)):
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


def _viewport_lines(page: str, *, ocr: bool) -> tuple[list[str], list[str]]:
    if not ocr:
        # Tabs, empty cells, line breaks and indentation carry information in
        # TextPattern documents, source code and pasted spreadsheets.
        lines = page.splitlines() if page and page.strip() else []
        return lines, lines
    raw = [line.rstrip() for line in (page or "").splitlines() if line.strip()]
    return raw, [_norm_line(line) for line in raw]


def _ocr_line_variant(x: str, y: str) -> bool:
    # At most one substitution, insertion or deletion. Do not treat changed
    # identifiers or numerical values as equivalent.
    if (min(len(x), len(y)) < 4 or max(len(x), len(y)) > 192 or abs(len(x) - len(y)) > 1
            or (any(c.isdigit() for c in x) and any(c.isdigit() for c in y))):
        return False
    if len(x) == len(y):
        return sum(a != b for a, b in zip(x, y)) == 1
    if len(y) > len(x):
        x, y = y, x
    i = next((j for j, (a, b) in enumerate(zip(x, y)) if a != b), len(y))
    return x[i + 1:] == y[i:]


def _tail_overlap(left: list[str], right: list[str], *, ocr: bool = False) -> int:
    """KMP over a bounded tail. Also recognize a repeated viewport within that tail."""
    if not right or not left:
        return 0
    prefix = [0] * len(right)
    length = 0
    for i in range(1, len(right)):
        while length and right[i] != right[length]:
            length = prefix[length - 1]
        if right[i] == right[length]:
            length += 1
        prefix[i] = length
    length = 0
    for line in left[-max(80, 2 * len(right)):]:
        while length and line != right[length]:
            length = prefix[length - 1]
        if line == right[length]:
            length += 1
            if length == len(right):
                return length
    if length or not ocr:
        return length
    # OCR can corrupt a line inside an otherwise exact overlap. Bound both
    # windows and comparison sizes, require an exact anchor and >=75% exact
    # lines, and avoid collapsing real numeric changes such as train numbers.
    for count in range(min(len(left), len(right), 25), 3, -1):
        if left[-count] != right[0]:
            continue
        changed = [(x, y) for x, y in zip(left[-count:], right) if x != y]
        if len(changed) * 4 > count:
            continue
        if all(_ocr_line_variant(x, y) for x, y in changed):
            return count
    return 0


def repeated_text_view(previous: str, current: str, *, ocr: bool = False) -> bool:
    """A stop check for adjacent screenfuls, independent of all preceding pages."""
    _, lines = _viewport_lines(current, ocr=ocr)
    if not lines:
        return True
    _, last = _viewport_lines(previous, ocr=ocr)
    return _tail_overlap(last, lines) == len(lines)


def stitch_text_pages(pages: list[str], *, ocr: bool = True) -> tuple[str, int]:
    """Keep fixed headers/footers once, then merge line anchors in linear total input size.

    Set ocr=False for exact UIA text. Preserve indentation and repeated rows. Return
    (merged text, number of new content lines contributed by the last viewport).
    """
    views = [_viewport_lines(page, ocr=ocr) for page in pages]
    nonempty = [normalized for _, normalized in views if normalized]
    if not nonempty:
        return "", 0
    if len(nonempty) == 1:
        raw = next(lines for lines, _ in views if lines)
        return "\n".join(raw), len(views[-1][0])

    first = nonempty[0]
    shortest = min(map(len, nonempty))
    top = bottom = 0
    while top < shortest and all(v[top] == first[top] for v in nonempty[1:]):
        top += 1
    while bottom < shortest - top and all(v[-1-bottom] == first[-1-bottom] for v in nonempty[1:]):
        bottom += 1
    template = next(lines for lines, _ in views if lines)
    raw_out = template[:top]
    content: list[str] = []
    seen_pages: set[tuple[str, ...]] = set()
    added = 0
    for raw, normalized in views:
        body = normalized[top:len(raw) - bottom]
        key = tuple(body)
        added = 0
        if not body or key in seen_pages:
            continue
        seen_pages.add(key)
        overlap = _tail_overlap(content, body, ocr=ocr)
        raw_out.extend(raw[top + overlap:len(raw) - bottom])
        content.extend(body[overlap:])
        added = len(body) - overlap
    if bottom:
        raw_out.extend(template[-bottom:])
    return "\n".join(raw_out), added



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
    p_ann.add_argument("--lang", default="zh-Hans-CN", help="WinRT OCR language tag: zh-Hans-CN, en-US, or both (default: zh-Hans-CN)")
    p_ann.add_argument("--grid", dest="grid", action="store_true", default=True, help="Frame image with external zero-occlusion physical coordinate ruler (default: on)")
    p_ann.add_argument("--no-grid", dest="grid", action="store_false", help="Disable external physical coordinate ruler")
    p_ann.add_argument("--grid-lines", dest="grid_lines", action="store_true", default=False, help="Enable faint internal guide lines when --grid is enabled (default: off)")
    p_ann.add_argument("--no-grid-lines", dest="grid_lines", action="store_false", help="Omit faint internal guide lines when --grid is enabled (default)")
    p_ann.add_argument("--region", help="Crop to physical screen region x,y,w,h")
    p_ann.add_argument("--zoom", type=float, default=1.0, help="Zoom factor (1.0-4.0) for cropped regions")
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
    p_shot.add_argument("--center", help="Center-point zoom crop x,y in physical screen pixels (auto-clamps at edges, defaults to 400x260 @ 2.0x + external ruler)")
    p_shot.add_argument("--crop-width", type=int, default=400, help="Crop width around --center in physical pixels (default: 400)")
    p_shot.add_argument("--crop-height", type=int, default=260, help="Crop height around --center in physical pixels (default: 260)")
    p_shot.add_argument("--zoom", type=float, default=None, help="Zoom factor (1.0-4.0; defaults to 2.0 with --center, else 1.0)")
    p_shot.add_argument("--max-width", type=int, help="Downsample output width to at most N pixels (e.g. 1280 or 1440)")
    p_shot.add_argument("--quality", type=int, default=85, help="JPEG quality (40-95)")
    p_shot.add_argument("--grid", dest="grid", action="store_true", default=None, help="Frame with external zero-occlusion 4-edge physical coordinate ruler (default on with --center)")
    p_shot.add_argument("--no-grid", dest="grid", action="store_false", help="Disable external coordinate ruler (even when using --center)")
    p_shot.add_argument("--no-grid-lines", dest="grid_lines", action="store_false", default=True, help="Keep interior UI pixels 100%% untouched (external frame ruler ticks only, no faint internal hairlines)")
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
