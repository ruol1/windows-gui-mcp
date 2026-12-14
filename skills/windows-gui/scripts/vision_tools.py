"""
Fast Windows vision, template matching, frame diffing, point/cursor/caret inspection,
and multi-monitor utilities.

Designed for zero mandatory third-party dependencies beyond Pillow (PIL):
  - Fast Win32 GDI BitBlt screen/region capture (~15-30ms, multi-monitor safe).
  - C-speed PIL ImageChops + histogram visual change / stability metrics (<3ms).
  - Multi-stage coarse-to-fine Normalized Cross-Correlation (NCC) icon/template matching
    (auto-accelerates with OpenCV/NumPy if present; blazing-fast pure-PIL fallback otherwise).
  - Win32 GetCursorInfo (cursor shape), GetGUIThreadInfo (caret bounds), pixel RGB/HEX,
    and EnumDisplayMonitors (multi-monitor physical geometry).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
from pathlib import Path
import time
from typing import Any

from PIL import Image, ImageChops, ImageFilter

try:
    import numpy as _np  # type: ignore
except Exception:
    _np = None

try:
    import cv2 as _cv2  # type: ignore
except Exception:
    _cv2 = None

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
try:
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    _dwm_get_window_attr = _dwmapi.DwmGetWindowAttribute
    _dwm_get_window_attr.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    _dwm_get_window_attr.restype = ctypes.c_long
except Exception:
    _dwm_get_window_attr = None

# Prefer Per-Monitor V2 DPI awareness so all screen coordinates are exact physical pixels.
try:
    _set_dpi_ctx = user32.SetProcessDpiAwarenessContext
    _set_dpi_ctx.argtypes = [ctypes.c_void_p]
    _set_dpi_ctx.restype = wintypes.BOOL
    _set_dpi_ctx(ctypes.c_void_p(-4))
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Win32 Structs & API Bindings
# ---------------------------------------------------------------------------
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DIB_RGB_COLORS = 0
BI_RGB = 0
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
CURSOR_SHOWING = 0x00000001
MONITORINFOF_PRIMARY = 0x00000001
GA_ROOT = 2


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class _CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", wintypes.POINT),
    ]


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * 32),
    ]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
)

user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetCursorInfo.argtypes = [ctypes.POINTER(_CURSORINFO)]
user32.GetCursorInfo.restype = wintypes.BOOL
user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
user32.LoadCursorW.restype = wintypes.HANDLE
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, ctypes.POINTER(_GUITHREADINFO)]
user32.GetGUIThreadInfo.restype = wintypes.BOOL
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.ClientToScreen.restype = wintypes.BOOL
user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND
user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.PrintWindow.restype = wintypes.BOOL
user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.c_void_p, _MONITORENUMPROC, wintypes.LPARAM]
user32.EnumDisplayMonitors.restype = wintypes.BOOL
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFOEXW)]
user32.GetMonitorInfoW.restype = wintypes.BOOL

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.BitBlt.argtypes = [
    wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.GetDIBits.argtypes = [
    wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
    ctypes.c_void_p, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
]
gdi32.GetDIBits.restype = ctypes.c_int


# ---------------------------------------------------------------------------
# Multi-Monitor Geometry
# ---------------------------------------------------------------------------
def list_monitors() -> list[dict[str, Any]]:
    """Enumerate all physical display monitors (primary first, then left-to-right)."""
    found: list[dict[str, Any]] = []

    def _cb(hmon, _hdc, _lprc, _data):
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            w = info.rcWork
            found.append(
                {
                    "id": f"monitor-{int(hmon)}",
                    "device": info.szDevice,
                    "is_primary": bool(info.dwFlags & MONITORINFOF_PRIMARY),
                    "bounds": [int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top)],
                    "work_area": [int(w.left), int(w.top), int(w.right - w.left), int(w.bottom - w.top)],
                }
            )
        return True

    user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_cb), 0)
    found.sort(key=lambda m: (0 if m["is_primary"] else 1, m["bounds"][0], m["bounds"][1]))
    for i, m in enumerate(found):
        m["index"] = i
    if not found:
        vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = max(1, user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        vh = max(1, user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        found.append(
            {
                "index": 0,
                "id": "monitor-primary",
                "device": "DISPLAY",
                "is_primary": True,
                "bounds": [int(vx), int(vy), int(vw), int(vh)],
                "work_area": [int(vx), int(vy), int(vw), int(vh)],
            }
        )
    return found


def monitor_bounds(monitor_index: int = 0) -> list[int]:
    """Return [x, y, width, height] in physical pixels for the requested 0-based monitor index."""
    mons = list_monitors()
    if not 0 <= monitor_index < len(mons):
        raise ValueError(f"monitor_index={monitor_index} out of range (found {len(mons)} monitor(s)).")
    return list(mons[monitor_index]["bounds"])


def virtual_desktop_bounds() -> list[int]:
    vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    vw = max(1, user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = max(1, user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    return [int(vx), int(vy), int(vw), int(vh)]


# ---------------------------------------------------------------------------
# Fast Win32 GDI BitBlt Screen/Region Capture (~15-30ms)
# ---------------------------------------------------------------------------
def capture_region_pil(x: int, y: int, width: int, height: int) -> Image.Image:
    """Capture an exact physical screen rectangle [x, y, width, height] via Win32 GDI BitBlt."""
    w = max(1, int(width))
    h = max(1, int(height))
    hdc_screen = user32.GetDC(None)
    if not hdc_screen:
        raise ctypes.WinError(ctypes.get_last_error())
    hdc_mem = None
    hbmp = None
    old_obj = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            raise ctypes.WinError(ctypes.get_last_error())
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
        if not hbmp:
            raise ctypes.WinError(ctypes.get_last_error())
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        ok = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, int(x), int(y), SRCCOPY | CAPTUREBLT)
        if not ok:
            # Fallback without CAPTUREBLT if desktop composition rejects it
            ok = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, int(x), int(y), SRCCOPY)
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
        if not lines:
            raise RuntimeError("GDI GetDIBits returned 0 scanlines.")
        return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
    finally:
        if old_obj and hdc_mem:
            gdi32.SelectObject(hdc_mem, old_obj)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)


PW_RENDERFULLCONTENT = 0x00000002


def _dwm_extended_frame_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return (left, top, right, bottom) from DWMWA_EXTENDED_FRAME_BOUNDS (attr 9), or None if unavailable."""
    if _dwm_get_window_attr is None or not hwnd:
        return None
    er = wintypes.RECT()
    try:
        if _dwm_get_window_attr(wintypes.HWND(int(hwnd)), 9, ctypes.byref(er), ctypes.sizeof(er)) == 0:
            if er.right > er.left and er.bottom > er.top:
                return int(er.left), int(er.top), int(er.right), int(er.bottom)
    except Exception:
        pass
    return None


def capture_window_pil(hwnd: int, *, crop_dwm: bool = True) -> Image.Image:
    """
    Capture a single window via Win32 PrintWindow(PW_RENDERFULLCONTENT) to include DWM/GPU surfaces even in background.
    When `crop_dwm=True` (default), trims invisible Win10/11 DWM shadow/resize borders using DWMWA_EXTENDED_FRAME_BOUNDS
    and stores the exact physical capture rectangle in `im.info["screen_bounds"] = [x, y, width, height]`.
    """
    rect = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(int(hwnd)), ctypes.byref(rect)):
        raise ctypes.WinError(ctypes.get_last_error())
    ext = _dwm_extended_frame_rect(int(hwnd)) if crop_dwm else None
    w = max(1, int(rect.right - rect.left))
    h = max(1, int(rect.bottom - rect.top))
    hdc_screen = user32.GetDC(None)
    if not hdc_screen:
        raise ctypes.WinError(ctypes.get_last_error())
    hdc_mem = None
    hbmp = None
    old_obj = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            raise ctypes.WinError(ctypes.get_last_error())
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
        if not hbmp:
            raise ctypes.WinError(ctypes.get_last_error())
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        ok = user32.PrintWindow(wintypes.HWND(int(hwnd)), hdc_mem, PW_RENDERFULLCONTENT)
        if not ok:
            ok = user32.PrintWindow(wintypes.HWND(int(hwnd)), hdc_mem, 0)
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
        if not lines:
            raise RuntimeError("PrintWindow GetDIBits returned 0 scanlines.")
        im = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
        sx, sy, sw, sh = int(rect.left), int(rect.top), int(w), int(h)
        if crop_dwm and ext is not None:
            er_l, er_t, er_r, er_b = ext
            il = max(0, er_l - int(rect.left))
            it = max(0, er_t - int(rect.top))
            ir = max(0, int(rect.right) - er_r)
            ib = max(0, int(rect.bottom) - er_b)
            cw = w - il - ir
            ch = h - it - ib
            if (il or it or ir or ib) and cw >= 32 and ch >= 32:
                im = im.crop((il, it, w - ir, h - ib))
                sx, sy, sw, sh = int(rect.left + il), int(rect.top + it), int(cw), int(ch)
        im.info["screen_bounds"] = [sx, sy, sw, sh]
        return im
    finally:
        if old_obj and hdc_mem:
            gdi32.SelectObject(hdc_mem, old_obj)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(None, hdc_screen)


def is_blank_window_frame(im: Image.Image) -> bool:
    """
    Detect an unpainted/solid-color GPU client area (e.g. background Chromium/Edge PrintWindow blank frame).
    Ignores the top titlebar strip (~64px), outer borders (16px), and DPI-scaled right scrollbars
    (max(24, w // 40)) so a painted titlebar or scrollbar over a solid blank GPU surface is accurately flagged.
    """
    w, h = im.size
    if w < 160 or h < 160:
        return False
    top = min(64, max(40, h // 10))
    margin = 16
    right_margin = max(24, w // 40)
    if w - margin - right_margin < 64 or h - top - margin < 64:
        return False
    client_l = im.crop((margin, top, w - right_margin, h - margin)).convert("L")
    hist = client_l.histogram()
    total = sum(hist)
    if total <= 0:
        return True
    peak = max(range(256), key=hist.__getitem__)
    lo = max(0, peak - 2)
    hi = min(256, peak + 3)
    dominant_ratio = sum(hist[lo:hi]) / float(total)
    return dominant_ratio >= 0.995


# ---------------------------------------------------------------------------
# Fast C-Speed Visual Diff Metrics (<3ms)
# ---------------------------------------------------------------------------
def image_diff_metrics(img_a: Image.Image, img_b: Image.Image, pixel_delta: int = 12) -> dict[str, float]:
    """
    Compare two PIL RGB images in native C via PIL ImageChops + histogram.
    Returns:
      - mad: mean absolute luminance difference (0.0 .. 255.0)
      - changed_ratio: fraction of pixels whose luminance changed by > pixel_delta (0.0 .. 1.0)
    """
    a = img_a.convert("L")
    b = img_b.convert("L")
    if a.size != b.size:
        b = b.resize(a.size, Image.Resampling.BILINEAR)
    # Downsample large frames to <= 480px width for sub-3ms diffing
    if a.width > 480:
        nh = max(1, int(round(a.height * (480.0 / a.width))))
        a = a.resize((480, nh), Image.Resampling.BILINEAR)
        b = b.resize((480, nh), Image.Resampling.BILINEAR)
    diff = ImageChops.difference(a, b)
    hist = diff.histogram()
    total = max(1, sum(hist))
    mad = sum(i * c for i, c in enumerate(hist)) / float(total)
    cutoff = max(1, min(255, int(pixel_delta) + 1))
    changed_ratio = sum(hist[cutoff:]) / float(total)
    return {
        "mad": round(mad, 3),
        "changed_ratio": round(changed_ratio, 5),
    }


# ---------------------------------------------------------------------------
# Cursor Shape, Caret Bounds & Point Inspection
# ---------------------------------------------------------------------------
_STANDARD_CURSORS: dict[int, str] = {
    32512: "arrow",
    32513: "ibeam",
    32514: "wait",
    32515: "cross",
    32516: "uparrow",
    32642: "sizenwse",
    32643: "sizenesw",
    32644: "sizewe",
    32645: "sizens",
    32646: "sizeall",
    32648: "no",
    32649: "hand",
    32650: "appstarting",
    32651: "help",
}
_CURSOR_HANDLE_MAP: dict[int, str] | None = None


def _get_cursor_handle_map() -> dict[int, str]:
    global _CURSOR_HANDLE_MAP
    if _CURSOR_HANDLE_MAP is None:
        mp: dict[int, str] = {}
        for idc, name in _STANDARD_CURSORS.items():
            h = user32.LoadCursorW(None, ctypes.c_void_p(idc))
            if h:
                mp[int(h)] = name
        _CURSOR_HANDLE_MAP = mp
    return _CURSOR_HANDLE_MAP


def get_cursor_info() -> dict[str, Any]:
    """Return current system cursor physical screen position, visibility, and semantic shape."""
    ci = _CURSORINFO()
    ci.cbSize = ctypes.sizeof(_CURSORINFO)
    if not user32.GetCursorInfo(ctypes.byref(ci)):
        return {"ok": False, "visible": False, "shape": "unknown", "x": 0, "y": 0}
    h = int(ci.hCursor) if ci.hCursor else 0
    shape = _get_cursor_handle_map().get(h, "custom" if h else "hidden")
    return {
        "ok": True,
        "visible": bool(ci.flags & CURSOR_SHOWING),
        "shape": shape,
        "x": int(ci.ptScreenPos.x),
        "y": int(ci.ptScreenPos.y),
        "handle": h,
    }


def get_active_caret_bounds() -> dict[str, Any] | None:
    """Return physical screen bounds of the active text Caret via Win32 GetGUIThreadInfo, if available."""
    fg = user32.GetForegroundWindow()
    if not fg:
        return None
    tid = user32.GetWindowThreadProcessId(fg, None)
    if not tid:
        return None
    gti = _GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
    if not user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
        return None
    if not gti.hwndCaret:
        return None
    rc = gti.rcCaret
    w = int(rc.right - rc.left)
    h = int(rc.bottom - rc.top)
    if w <= 0 and h <= 0:
        return None
    pt = wintypes.POINT(int(rc.left), int(rc.top))
    if not user32.ClientToScreen(gti.hwndCaret, ctypes.byref(pt)):
        return None
    cw = max(1, w)
    ch = max(1, h)
    return {
        "hwnd": int(gti.hwndCaret),
        "screen_bounds": [int(pt.x), int(pt.y), cw, ch],
        "screen_center": [int(pt.x + cw // 2), int(pt.y + ch // 2)],
    }


def _window_at_point(x: int, y: int) -> dict[str, Any] | None:
    hwnd = user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    if not hwnd:
        return None
    top = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
    title = ""
    n = user32.GetWindowTextLengthW(top)
    if n > 0:
        buf = ctypes.create_unicode_buffer(n + 2)
        user32.GetWindowTextW(top, buf, n + 2)
        title = buf.value
    cls_buf = ctypes.create_unicode_buffer(256)
    cls_n = user32.GetClassNameW(top, cls_buf, 256)
    cls_name = cls_buf.value if cls_n > 0 else ""
    return {
        "window_id": f"w-{int(top)}",
        "hwnd": int(top),
        "child_hwnd": int(hwnd),
        "title": title,
        "class_name": cls_name,
    }


def inspect_point(
    x: int | None = None,
    y: int | None = None,
    sample_radius: int = 0,
    include_caret: bool = True,
) -> dict[str, Any]:
    """
    Inspect pixel color (RGB/HEX/luminance), cursor shape, active caret bounds, and window
    at physical screen coordinate (x, y) (defaults to current mouse cursor position).
    """
    if not 0 <= sample_radius <= 10:
        raise ValueError("sample_radius must be between 0 and 10.")
    cursor = get_cursor_info()
    px = int(cursor["x"]) if x is None else int(x)
    py = int(cursor["y"]) if y is None else int(y)

    size = sample_radius * 2 + 1
    patch = capture_region_pil(px - sample_radius, py - sample_radius, size, size)
    raw = patch.tobytes()
    n_px = max(1, size * size)
    r = int(round(sum(raw[0::3]) / n_px))
    g = int(round(sum(raw[1::3]) / n_px))
    b = int(round(sum(raw[2::3]) / n_px))
    lum = round(0.2126 * r + 0.7152 * g + 0.0722 * b, 1)

    out: dict[str, Any] = {
        "ok": True,
        "point": [px, py],
        "sample_radius": sample_radius,
        "rgb": [r, g, b],
        "hex": f"#{r:02X}{g:02X}{b:02X}",
        "luminance": lum,
        "cursor": cursor,
        "window": _window_at_point(px, py),
    }
    if include_caret:
        out["caret"] = get_active_caret_bounds()
    return out


# ---------------------------------------------------------------------------
# Template / Icon Matching (OpenCV -> NumPy -> Pure-PIL Coarse-to-Fine NCC)
# ---------------------------------------------------------------------------
def _box_iou_xywh(a: list[int], b: list[int]) -> float:
    ax1, ay1, aw, ah = a
    bx1, by1, bw, bh = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax1 + aw, bx1 + bw), min(ay1 + ah, by1 + bh)
    iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    return inter / float(union) if union > 0 else 0.0


def _nms_matches(candidates: list[dict[str, Any]], max_results: int, iou_thresh: float = 0.35) -> list[dict[str, Any]]:
    candidates.sort(key=lambda m: m["score"], reverse=True)
    kept: list[dict[str, Any]] = []
    for cand in candidates:
        if any(_box_iou_xywh(cand["pixel_bounds"], k["pixel_bounds"]) > iou_thresh for k in kept):
            continue
        kept.append(cand)
        if len(kept) >= max_results:
            break
    return kept


def _exact_patch_ncc(
    hay_bytes: bytes,
    hay_w: int,
    ch: int,
    x: int,
    y: int,
    tpl_vals: list[float],
    tpl_offsets: list[tuple[int, int]],
    tpl_mean: float,
    tpl_norm: float,
) -> float:
    """Compute exact Zero-Mean Normalized Cross-Correlation (TM_CCOEFF_NORMED) at (x, y)."""
    if tpl_norm <= 1e-6:
        return 0.0
    vals: list[int] = []
    append = vals.append
    stride = hay_w * ch
    if ch == 1:
        for dx, dy in tpl_offsets:
            append(hay_bytes[(y + dy) * stride + (x + dx)])
    else:
        for dx, dy in tpl_offsets:
            idx = (y + dy) * stride + (x + dx) * 3
            append(hay_bytes[idx])
            append(hay_bytes[idx + 1])
            append(hay_bytes[idx + 2])
    n = len(vals)
    h_mean = sum(vals) / float(n)
    dot = 0.0
    h_ss = 0.0
    for hv, tv in zip(vals, tpl_vals):
        hd = hv - h_mean
        dot += hd * tv
        h_ss += hd * hd
    if h_ss <= 1e-6:
        return 0.0
    return dot / (math.sqrt(h_ss) * tpl_norm)


def _match_single_scale_pil(
    hay_im: Image.Image,
    tpl_im: Image.Image,
    threshold: float,
    max_results: int,
    grayscale: bool,
    alpha_mask: Image.Image | None,
) -> list[dict[str, Any]]:
    """
    Fast pure-PIL 3-stage coarse-to-fine Normalized Cross-Correlation (NCC) matcher.
    1) Coarse pyramid scan with high-contrast anchor pixels & early-abort SAD
    2) Local neighborhood refinement at 1x resolution
    3) Exact full-template Zero-Mean NCC + local hill-climb + NMS
    """
    hw, hh = hay_im.size
    tw, th = tpl_im.size
    if tw > hw or th > hh or tw < 2 or th < 2:
        return []

    mode = "L" if grayscale else "RGB"
    ch = 1 if grayscale else 3
    hay_l = hay_im.convert("L")
    tpl_l = tpl_im.convert("L")

    # Build valid pixel coordinates (respecting alpha mask if PNG template has transparency)
    mask_bytes = alpha_mask.tobytes() if alpha_mask is not None else None
    all_coords: list[tuple[int, int]] = []
    for dy in range(th):
        row_off = dy * tw
        for dx in range(tw):
            if mask_bytes is None or mask_bytes[row_off + dx] >= 128:
                all_coords.append((dx, dy))
    if len(all_coords) < 4:
        return []

    # Prepare exact full-template zero-mean vector at 1x resolution
    hay_exact_bytes = (hay_l if grayscale else hay_im.convert("RGB")).tobytes()
    tpl_exact_bytes = (tpl_l if grayscale else tpl_im.convert("RGB")).tobytes()
    # Cap exact evaluation coordinates to at most 1600 stratified points for huge templates (>40x40)
    if len(all_coords) > 1600:
        stride_c = max(1, len(all_coords) // 1600)
        eval_coords = all_coords[::stride_c]
    else:
        eval_coords = all_coords

    raw_tv: list[int] = []
    if ch == 1:
        for dx, dy in eval_coords:
            raw_tv.append(tpl_exact_bytes[dy * tw + dx])
    else:
        for dx, dy in eval_coords:
            idx = (dy * tw + dx) * 3
            raw_tv.extend((tpl_exact_bytes[idx], tpl_exact_bytes[idx + 1], tpl_exact_bytes[idx + 2]))
    t_mean = sum(raw_tv) / float(len(raw_tv))
    t_centered = [v - t_mean for v in raw_tv]
    t_norm = math.sqrt(sum(v * v for v in t_centered))
    if t_norm <= 1e-6:
        return []

    # Stage 1: Phase-invariant coarse grayscale pyramid scan
    min_dim = min(tw, th)
    if min_dim >= 64:
        pyr = 4
    elif min_dim >= 24:
        pyr = 2
    else:
        pyr = 1

    if pyr > 1 and alpha_mask is not None:
        # Prevent transparent (0,0,0) pixels from bleeding into opaque icon edges during downsampling
        # and restrict coarse anchors to interior opaque pixels immune to haystack background color.
        t_bytes_orig = tpl_l.tobytes()
        opaque_vals = [t_bytes_orig[i] for i, mv in enumerate(mask_bytes) if mv >= 128]
        fill_l = int(round(sum(opaque_vals) / float(len(opaque_vals)))) if opaque_vals else 128
        tpl_l_clean = Image.frombytes(
            "L", (tw, th), bytes(t_bytes_orig[i] if mask_bytes[i] >= 128 else fill_l for i in range(len(t_bytes_orig)))
        )
        eroded = alpha_mask.filter(ImageFilter.MinFilter(3))
        ctw = max(2, tw // pyr)
        cth = max(2, th // pyr)
        eroded_c = eroded.resize((ctw, cth), Image.Resampling.NEAREST).tobytes()
        if sum(1 for v in eroded_c if v >= 128) >= 8:
            chw = max(2, hw // pyr)
            chh = max(2, hh // pyr)
            c_hay = hay_l.resize((chw, chh), Image.Resampling.BILINEAR)
            c_tpl = tpl_l_clean.resize((ctw, cth), Image.Resampling.BILINEAR)
            c_mask = eroded_c
        else:
            pyr = 1
            chw, chh, ctw, cth = hw, hh, tw, th
            c_hay, c_tpl = hay_l, tpl_l
            c_mask = mask_bytes
    elif pyr > 1:
        chw = max(2, hw // pyr)
        chh = max(2, hh // pyr)
        ctw = max(2, tw // pyr)
        cth = max(2, th // pyr)
        c_hay = hay_l.resize((chw, chh), Image.Resampling.BILINEAR).filter(ImageFilter.BoxBlur(1))
        c_tpl = tpl_l.resize((ctw, cth), Image.Resampling.BILINEAR).filter(ImageFilter.BoxBlur(1))
        c_mask = None
    else:
        chw, chh, ctw, cth = hw, hh, tw, th
        c_hay, c_tpl = hay_l, tpl_l
        c_mask = mask_bytes

    ch_bytes = c_hay.tobytes()
    ct_bytes = c_tpl.tobytes()

    # Select spatially diverse anchors across a 4x4 grid (min + max pixel per cell) so
    # periodic patterns like hamburger icons (≡) sample EVERY bar & margin, never clustering on one bar.
    grid_x = min(4, max(2, ctw // 2))
    grid_y = min(4, max(2, cth // 2))
    cell_anchors: list[tuple[int, int, int]] = []
    seen_xy: set[tuple[int, int]] = set()
    for gy in range(grid_y):
        y0 = (gy * cth) // grid_y
        y1 = max(y0 + 1, ((gy + 1) * cth) // grid_y)
        for gx in range(grid_x):
            x0 = (gx * ctw) // grid_x
            x1 = max(x0 + 1, ((gx + 1) * ctw) // grid_x)
            lo_p = None
            hi_p = None
            for dy in range(y0, y1):
                ro = dy * ctw
                for dx in range(x0, x1):
                    if c_mask is not None and c_mask[ro + dx] < 128:
                        continue
                    v = ct_bytes[ro + dx]
                    if lo_p is None or v < lo_p[2]:
                        lo_p = (dx, dy, v)
                    if hi_p is None or v > hi_p[2]:
                        hi_p = (dx, dy, v)
            if hi_p and (hi_p[0], hi_p[1]) not in seen_xy:
                seen_xy.add((hi_p[0], hi_p[1]))
                cell_anchors.append(hi_p)
            if lo_p and (lo_p[0], lo_p[1]) not in seen_xy:
                seen_xy.add((lo_p[0], lo_p[1]))
                cell_anchors.append(lo_p)
    if len(cell_anchors) < 4:
        return []
    # Sort cell anchors by brightness so first two pairs (0,1) & (2,3) have maximum contrast
    cell_anchors.sort(key=lambda p: p[2])
    half = min(14, len(cell_anchors) // 2)
    dark_anc = cell_anchors[:half]
    bright_anc = list(reversed(cell_anchors[-half:]))
    anchors: list[tuple[int, int, int]] = []
    for b_p, d_p in zip(bright_anc, dark_anc):
        anchors.append(b_p)
        anchors.append(d_p)
    k_anc = len(anchors)
    anc_offs = [dy * chw + dx for dx, dy, _ in anchors]
    anc_vals = [v for _, _, v in anchors]
    anc_mean = sum(anc_vals) / float(k_anc)
    anc_rel = [v - anc_mean for v in anc_vals]
    anc_l1 = sum(abs(v) for v in anc_rel) or 1.0
    max_coarse_err = anc_l1 * max(0.55, (1.0 - threshold) * 4.5 + 0.45)

    scan_step = 2 if (chw * chh > 350_000 and ctw >= 12 and cth >= 12) else 1
    max_cx = chw - ctw
    max_cy = chh - cth
    coarse_hits: list[tuple[float, int, int]] = []

    a0_off, a1_off = anc_offs[0], anc_offs[1]
    a2_off, a3_off = anc_offs[2], anc_offs[3]
    d01 = anc_vals[0] - anc_vals[1]
    d23 = anc_vals[2] - anc_vals[3]
    pair_tol = max(10, int(abs(d01) * 0.48)) if abs(d01) >= 16 else 255
    pair_tol2 = max(10, int(abs(d23) * 0.48)) if abs(d23) >= 16 else 255

    for cy in range(0, max_cy + 1, scan_step):
        row_base = cy * chw
        for cx in range(0, max_cx + 1, scan_step):
            base = row_base + cx
            if abs((ch_bytes[base + a0_off] - ch_bytes[base + a1_off]) - d01) > pair_tol:
                continue
            if abs((ch_bytes[base + a2_off] - ch_bytes[base + a3_off]) - d23) > pair_tol2:
                continue
            s_sum = 0
            for off in anc_offs:
                s_sum += ch_bytes[base + off]
            s_mean = s_sum / float(k_anc)
            err = 0.0
            for off, rel_v in zip(anc_offs, anc_rel):
                err += abs((ch_bytes[base + off] - s_mean) - rel_v)
                if err > max_coarse_err:
                    break
            else:
                coarse_hits.append((err, cx, cy))

    if not coarse_hits:
        return []

    coarse_hits.sort(key=lambda t: t[0])
    min_sep_x = max(2, ctw // 6)
    min_sep_y = max(2, cth // 6)
    seeds: list[tuple[int, int]] = []
    for _, cx, cy in coarse_hits:
        if any(abs(cx - sx) < min_sep_x and abs(cy - sy) < min_sep_y for sx, sy in seeds):
            continue
        seeds.append((cx, cy))
        if len(seeds) >= 60:
            break

    # Stage 2 & 3: 1-pixel exhaustive refinement around each coarse seed using spatially-uniform + high-contrast subset
    max_x = hw - tw
    max_y = hh - th
    radius = max(2, pyr * scan_step)
    # Combine evenly-spaced pixels across the ENTIRE template (prevents corner-clustering on flat vector icons!)
    # with spatially-stratified min/max pixels (guarantees thin 1px strokes like ≡ are always included).
    tpl_l_bytes = tpl_l.tobytes()
    sub_set: list[tuple[int, int]] = []
    sub_seen: set[tuple[int, int]] = set()
    ev_n = len(eval_coords)
    if ev_n <= 72:
        sub_set = list(eval_coords)
    else:
        stride_ev = max(1, ev_n // 48)
        for pt in eval_coords[::stride_ev][:48]:
            sub_seen.add(pt)
            sub_set.append(pt)
        # Add min/max luminance pixel from a 4x4 spatial grid over eval_coords
        buckets: dict[tuple[int, int], list[tuple[int, int, int]]] = {}
        for dx, dy in eval_coords:
            key = ((dx * 4) // max(1, tw), (dy * 4) // max(1, th))
            buckets.setdefault(key, []).append((dx, dy, tpl_l_bytes[dy * tw + dx]))
        for pts in buckets.values():
            lo = min(pts, key=lambda p: p[2])
            hi = max(pts, key=lambda p: p[2])
            for p in (lo, hi):
                xy = (p[0], p[1])
                if xy not in sub_seen:
                    sub_seen.add(xy)
                    sub_set.append(xy)
    sub_coords = sub_set

    sub_raw: list[int] = []
    if ch == 1:
        for dx, dy in sub_coords:
            sub_raw.append(tpl_exact_bytes[dy * tw + dx])
    else:
        for dx, dy in sub_coords:
            idx = (dy * tw + dx) * 3
            sub_raw.extend((tpl_exact_bytes[idx], tpl_exact_bytes[idx + 1], tpl_exact_bytes[idx + 2]))
    sub_mean = sum(sub_raw) / float(len(sub_raw))
    sub_centered = [v - sub_mean for v in sub_raw]
    sub_norm = math.sqrt(sum(v * v for v in sub_centered))

    refined: list[dict[str, Any]] = []
    visited_exact: set[tuple[int, int]] = set()

    for scx, scy in seeds:
        fx0 = max(0, min(max_x, scx * pyr))
        fy0 = max(0, min(max_y, scy * pyr))
        best_sub = -1.0
        best_pt = (fx0, fy0)
        y_lo, y_hi = max(0, fy0 - radius), min(max_y, fy0 + radius)
        x_lo, x_hi = max(0, fx0 - radius), min(max_x, fx0 + radius)
        for fy in range(y_lo, y_hi + 1):
            for fx in range(x_lo, x_hi + 1):
                sc = _exact_patch_ncc(hay_exact_bytes, hw, ch, fx, fy, sub_centered, sub_coords, sub_mean, sub_norm)
                if sc > best_sub:
                    best_sub = sc
                    best_pt = (fx, fy)
        if best_sub < threshold - 0.15:
            continue

        # Full exact NCC around best_pt (3x3 fine peak check)
        bx, by = best_pt
        best_exact = -1.0
        best_exact_pt = (bx, by)
        for dy in (-1, 0, 1):
            ny = by + dy
            if not 0 <= ny <= max_y:
                continue
            for dx in (-1, 0, 1):
                nx = bx + dx
                if not 0 <= nx <= max_x:
                    continue
                if (nx, ny) in visited_exact:
                    continue
                visited_exact.add((nx, ny))
                sc = _exact_patch_ncc(hay_exact_bytes, hw, ch, nx, ny, t_centered, eval_coords, t_mean, t_norm)
                if sc > best_exact:
                    best_exact = sc
                    best_exact_pt = (nx, ny)
        if best_exact >= threshold:
            ex, ey = best_exact_pt
            refined.append(
                {
                    "score": round(float(best_exact), 4),
                    "pixel_bounds": [int(ex), int(ey), int(tw), int(th)],
                }
            )

    return _nms_matches(refined, max_results=max_results)


def _match_single_scale_cv2(
    hay_im: Image.Image,
    tpl_im: Image.Image,
    threshold: float,
    max_results: int,
    grayscale: bool,
    alpha_mask: Image.Image | None,
) -> list[dict[str, Any]]:
    tw, th = tpl_im.size
    hw, hh = hay_im.size
    if tw > hw or th > hh or tw < 2 or th < 2:
        return []
    h_arr = _np.array(hay_im.convert("L" if grayscale else "RGB"))
    t_arr = _np.array(tpl_im.convert("L" if grayscale else "RGB"))
    mask_arr = None
    if alpha_mask is not None:
        m = _np.array(alpha_mask)
        if not grayscale:
            mask_arr = _np.stack([m, m, m], axis=-1)
        else:
            mask_arr = m
    res = _cv2.matchTemplate(h_arr, t_arr, _cv2.TM_CCOEFF_NORMED, mask=mask_arr)
    ys, xs = _np.where(res >= threshold)
    cands = [
        {"score": round(float(res[y, x]), 4), "pixel_bounds": [int(x), int(y), int(tw), int(th)]}
        for y, x in zip(ys.tolist(), xs.tolist())
        if math.isfinite(float(res[y, x]))
    ]
    return _nms_matches(cands, max_results=max_results)


def find_template_in_image(
    haystack_im: Image.Image,
    template_path: str | Path,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    threshold: float = 0.85,
    scales: list[float] | None = None,
    grayscale: bool = False,
    max_results: int = 5,
) -> dict[str, Any]:
    """
    Find occurrences of a template icon/image inside `haystack_im` and map hits to physical screen coords.
    Supports optional multi-scale search (e.g. scales=[0.85, 1.0, 1.15]) and PNG alpha transparency masks.
    """
    t0 = time.perf_counter()
    tpl_p = Path(template_path)
    if not tpl_p.is_file():
        raise FileNotFoundError(f"Template image not found: {tpl_p}")
    if not 0.3 <= threshold <= 1.0:
        raise ValueError("threshold must be between 0.3 and 1.0.")
    if not 1 <= max_results <= 50:
        raise ValueError("max_results must be between 1 and 50.")

    raw_tpl = Image.open(tpl_p)
    has_alpha = raw_tpl.mode in ("RGBA", "LA") or (raw_tpl.mode == "P" and "transparency" in raw_tpl.info)
    base_alpha = None
    if has_alpha:
        rgba = raw_tpl.convert("RGBA")
        alpha_band = rgba.split()[3]
        # Only use alpha mask if image actually contains transparent pixels
        ext = alpha_band.getextrema()
        if ext and ext[0] < 128:
            base_alpha = alpha_band
        base_tpl = rgba.convert("RGB")
    else:
        base_tpl = raw_tpl.convert("RGB")

    scale_list = [float(s) for s in (scales or [1.0]) if 0.25 <= float(s) <= 3.0]
    if not scale_list:
        scale_list = [1.0]

    use_cv2 = (_cv2 is not None and _np is not None)
    engine = "opencv_ncc" if use_cv2 else "pil_pyramid_ncc"
    all_hits: list[dict[str, Any]] = []

    for sc in scale_list:
        if abs(sc - 1.0) < 1e-3:
            tpl_s = base_tpl
            alpha_s = base_alpha
        else:
            nw = max(2, int(round(base_tpl.width * sc)))
            nh = max(2, int(round(base_tpl.height * sc)))
            tpl_s = base_tpl.resize((nw, nh), Image.Resampling.LANCZOS)
            alpha_s = base_alpha.resize((nw, nh), Image.Resampling.NEAREST) if base_alpha is not None else None

        hits = (
            _match_single_scale_cv2(haystack_im, tpl_s, threshold, max_results, grayscale, alpha_s)
            if use_cv2
            else _match_single_scale_pil(haystack_im, tpl_s, threshold, max_results, grayscale, alpha_s)
        )
        for h in hits:
            h["scale"] = round(sc, 3)
            all_hits.append(h)

    final_hits = _nms_matches(all_hits, max_results=max_results)
    enriched: list[dict[str, Any]] = []
    for h in final_hits:
        px, py, pw, ph = h["pixel_bounds"]
        sx = origin_x + px / scale_x
        sy = origin_y + py / scale_y
        sw = pw / scale_x
        sh = ph / scale_y
        enriched.append(
            {
                "score": h["score"],
                "scale": h.get("scale", 1.0),
                "screen_center": [int(round(sx + sw / 2.0)), int(round(sy + sh / 2.0))],
                "screen_bounds": [int(round(sx)), int(round(sy)), int(round(sw)), int(round(sh))],
                "pixel_bounds": [int(px), int(py), int(pw), int(ph)],
            }
        )

    return {
        "ok": True,
        "engine": engine,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        "template_path": str(tpl_p.resolve()),
        "template_size": [base_tpl.width, base_tpl.height],
        "haystack_size": [haystack_im.width, haystack_im.height],
        "threshold": threshold,
        "match_count": len(enriched),
        "matches": enriched,
    }
