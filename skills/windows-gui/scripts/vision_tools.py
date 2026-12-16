"""
Fast Windows vision, template matching, frame diffing, point/cursor/caret inspection,
and multi-monitor utilities.

Designed for zero mandatory third-party dependencies beyond Pillow (PIL):
  - Fast Win32 GDI BitBlt screen/region capture (~15-30ms, multi-monitor safe).
  - PIL ImageChops + RGB grid visual change / stability metrics.
  - Multi-stage coarse-to-fine Normalized Cross-Correlation (NCC) icon/template matching
    (auto-accelerates with OpenCV/NumPy if present; blazing-fast pure-PIL fallback otherwise).
  - Win32 GetCursorInfo (cursor shape), GetGUIThreadInfo (caret bounds), pixel RGB/HEX,
    and EnumDisplayMonitors (multi-monitor physical geometry).
"""

from __future__ import annotations

import ctypes
import functools
import wgc_capture
import io
from ctypes import wintypes
import math
from pathlib import Path
import time
from typing import Any

from PIL import Image, ImageChops, ImageFilter, ImageStat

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
try:
    _get_dpi_for_monitor = ctypes.WinDLL("shcore").GetDpiForMonitor
    _get_dpi_for_monitor.argtypes = [wintypes.HMONITOR, ctypes.c_int,
                                     ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
    _get_dpi_for_monitor.restype = ctypes.c_long
except (OSError, AttributeError):
    _get_dpi_for_monitor = None


def _monitor_dpi(hmon: int | None) -> int:
    if hmon and _get_dpi_for_monitor:
        x, y = wintypes.UINT(), wintypes.UINT()
        try:
            if _get_dpi_for_monitor(hmon, 0, ctypes.byref(x), ctypes.byref(y)) == 0 and x.value:
                return int(x.value)  # MDT_EFFECTIVE_DPI
        except OSError:
            pass
    try:
        return int(user32.GetDpiForSystem() or 96)
    except (OSError, AttributeError):
        return 96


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
                    "dpi": _monitor_dpi(hmon),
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
                "dpi": _monitor_dpi(None),
                "device": "DISPLAY",
                "is_primary": True,
                "bounds": [int(vx), int(vy), int(vw), int(vh)],
                "work_area": [int(vx), int(vy), int(vw), int(vh)],
            }
        )
    for monitor in found:
        monitor["scale"] = monitor["dpi"] / 96.0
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
def encode_jpeg(image: Image.Image, quality: int = 85) -> bytes:
    """Encode a returned MCP image without a filesystem round trip."""
    with io.BytesIO() as stream:
        source = image if image.mode in ("RGB", "L") else image.convert("RGB")
        source.save(stream, format="JPEG", quality=quality)
        return stream.getvalue()


def _capture_gdi(w, h, draw) -> Image.Image:
    hdc_screen = user32.GetDC(None)
    if not hdc_screen:
        raise ctypes.WinError(ctypes.get_last_error())
    hdc_mem = None
    hbmp = None
    try:
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            raise ctypes.WinError(ctypes.get_last_error())
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
        if not hbmp:
            raise ctypes.WinError(ctypes.get_last_error())
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        if not old_obj:
            raise ctypes.WinError(ctypes.get_last_error())
        draw(hdc_screen, hdc_mem)
        # GetDIBits requires the bitmap to be deselected from the memory DC.
        if not gdi32.SelectObject(hdc_mem, old_obj):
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
        if lines != h:
            raise RuntimeError(f"GDI GetDIBits copied {lines} of {h} scanlines.")
        return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
    finally:
        if hdc_mem:
            gdi32.DeleteDC(hdc_mem)
        if hbmp:
            gdi32.DeleteObject(hbmp)
        user32.ReleaseDC(None, hdc_screen)


def capture_region_pil(x: int, y: int, width: int, height: int) -> Image.Image:
    """Capture an exact physical screen rectangle [x, y, width, height] via Win32 GDI BitBlt."""
    w = max(1, int(width))
    h = max(1, int(height))

    def draw(hdc_screen, hdc_mem):
        ok = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, int(x), int(y), SRCCOPY | CAPTUREBLT)
        if not ok:
            # Fallback without CAPTUREBLT if desktop composition rejects it
            ok = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, int(x), int(y), SRCCOPY)
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())

    return _capture_gdi(w, h, draw)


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


def _prefer_wgc(hwnd: int) -> bool:
    """A background GPU host may paint a stale, nonblank PrintWindow frame."""
    if wgc_capture.hdr_white(hwnd) is not None:
        return True
    if user32.GetForegroundWindow() == hwnd:
        return False
    name = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(wintypes.HWND(hwnd), name, 256)
    return name.value.startswith(("Chrome_WidgetWin", "ApplicationFrameWindow",
                                  "Windows.UI.", "WinUIDesktop", "HwndWrapper", "MozillaWindowClass",
                                  "UnityWndClass", "UnrealWindow", "SDL_"))


def _capture_wgc(hwnd: int) -> Image.Image | None:
    bounds = _dwm_extended_frame_rect(hwnd)
    result = wgc_capture.capture(hwnd)
    if not result.get("available"):
        return None
    im = result["image"]
    # GraphicsCaptureItem normally excludes the invisible resize borders. On
    # older builds compare both rectangles. Never stretch or guess after a move.
    rc = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
        return None
    if bounds != _dwm_extended_frame_rect(hwnd):
        return None
    raw = (rc.left, rc.top, rc.right, rc.bottom)
    x, y, right, bottom = bounds or raw
    if im.size != (right - x, bottom - y):
        if (im.size != (rc.right - rc.left, rc.bottom - rc.top)
                or x < rc.left or y < rc.top or right > rc.right or bottom > rc.bottom):
            return None
        im = im.crop((x - rc.left, y - rc.top, right - rc.left, bottom - rc.top))
    im.info["screen_bounds"] = [x, y, im.width, im.height]
    im.info["capture_engine"] = "wgc_hdr" if result.get("hdr") else "wgc"
    return im


def capture_window_pil(hwnd: int, *, crop_dwm: bool = True) -> Image.Image:
    """Read a window without activating it. Raw border-inclusive requests stay on GDI."""
    preferred = crop_dwm and _prefer_wgc(hwnd)
    wgc = None
    if preferred:
        wgc = _capture_wgc(hwnd)
        if wgc is not None and not is_blank_window_frame(wgc):
            return wgc
    try:
        im = _print_window_pil(hwnd, crop_dwm=crop_dwm)
    except (OSError, RuntimeError):
        if crop_dwm and not preferred:
            wgc = _capture_wgc(hwnd)
        if crop_dwm and wgc is not None:
            return wgc
        raise
    if crop_dwm and is_blank_window_frame(im):
        if not preferred:
            wgc = _capture_wgc(hwnd)
        if wgc is not None:
            return wgc
    im.info["capture_engine"] = "win32_printwindow_dwm" if crop_dwm else "win32_printwindow"
    return im


def _print_window_pil(hwnd: int, *, crop_dwm: bool = True) -> Image.Image:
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

    def draw(_screen, hdc_mem):
        ok = user32.PrintWindow(wintypes.HWND(int(hwnd)), hdc_mem, PW_RENDERFULLCONTENT)
        if not ok:
            ok = user32.PrintWindow(wintypes.HWND(int(hwnd)), hdc_mem, 0)
            if not ok:
                raise ctypes.WinError(ctypes.get_last_error())

    im = _capture_gdi(w, h, draw)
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


def is_blank_window_frame(im: Image.Image) -> bool:
    """
    Detect an unpainted/solid-color GPU client area (e.g. background Chromium/Edge PrintWindow blank frame).
    Ignores the top titlebar strip (~64px), outer borders (16px), and DPI-scaled right scrollbars
    (max(24, w // 40)) so a painted titlebar or scrollbar over a solid blank GPU surface is accurately flagged.
    """
    w, h = im.size
    if im.info.get("capture_engine") in ("wgc", "wgc_hdr"):
        # A real capture may be mostly empty except for a tiny indicator.
        # Exclude the frame, but retain sparse RGB changes inside the client.
        sample = im.crop((8, 64, w - 8, h - 8)) if min(w, h) >= 160 else im
        return all(hi - lo <= 2 for lo, hi in sample.getextrema())
    if w < 160 or h < 160:
        return all(hi - lo <= 2 for lo, hi in im.convert("RGB").getextrema())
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
# RGB visual diff metrics
# ---------------------------------------------------------------------------
def image_diff_metrics(img_a: Image.Image, img_b: Image.Image, pixel_delta: int = 12) -> dict[str, Any]:
    """RGB mean, exact changed-pixel bounds (xywh) and an 8 by 8 spatial summary."""
    a = img_a if img_a.mode == "RGB" else img_a.convert("RGB")
    b = img_b if img_b.mode == "RGB" else img_b.convert("RGB")
    if a.size != b.size:
        b = b.resize(a.size, Image.Resampling.BILINEAR)
    diff = ImageChops.difference(a, b)
    rect = diff.getbbox()
    empty = {"mad": 0.0, "changed_ratio": 0.0, "max_cell_ratio": 0.0, "max_cell_mad": 0.0,
             "changed_pixels": 0, "diff_bbox": None, "jitter": False, "local_change": False}
    if rect is None:
        return empty
    w, h = a.size
    n = max(1, w * h)
    x0, y0, x1, y1 = rect
    if rect != (0, 0, w, h):
        diff = diff.crop(rect)
    hist = diff.histogram()
    mad = sum((i % 256) * count for i, count in enumerate(hist)) / (3 * n)
    peak = _peak_rgb(diff)
    mask = peak.point([255 if i > pixel_delta else 0 for i in range(256)])
    bbox = mask.getbbox()
    if not bbox:
        return {**empty, "mad": round(mad, 5)}
    left, top, right, bottom = bbox
    bw, bh = right - left, bottom - top
    changed, cells = 0, 0
    indicator = False
    max_ratio = max_mad = 0.0
    # Aggregate only intersecting cells. Use native histograms before rounding:
    # a tiny spinner on a 4K display can disappear in an 8-bit thumbnail.
    for row in range(8):
        y, y2 = h * row // 8, h * (row + 1) // 8
        if y2 <= y0 + top or y >= y0 + bottom or y2 == y:
            continue
        for col in range(8):
            x, x2 = w * col // 8, w * (col + 1) // 8
            if x2 <= x0 + left or x >= x0 + right or x2 == x:
                continue
            clip = max(0, x - x0), max(0, y - y0), min(x1, x2) - x0, min(y1, y2) - y0
            counts = peak.crop(clip).histogram()
            count = sum(counts[max(0, int(pixel_delta) + 1):])
            if count:
                area = (x2 - x) * (y2 - y)
                cells += 1
                changed += count
                if not indicator and sum(counts[max(36, int(pixel_delta) + 1):]) >= 20:
                    local_box = mask.crop(clip).getbbox()
                    if local_box:
                        l, t, r, b = local_box
                        indicator = min(r - l, b - t) >= 3
                max_ratio = max(max_ratio, count / area)
                max_mad = max(max_mad, sum(i * k for i, k in enumerate(counts)) / area)
    # Thin spinners can lie exactly on four cell boundaries. Consider
    # neighboring changed columns together, independent of a distant caret.
    if not indicator and changed >= 24:
        strong = peak.point([0] * 36 + [255] * 220)
        for start, stop in _runs(strong.getprojection()[0], 3):
            if stop - start < 3:
                continue
            part = strong.crop((start, 0, stop, strong.height))
            if part.histogram()[255] >= 24:
                _, upper, _, lower = part.getbbox()
                if lower - upper >= 3:
                    indicator = True
                    break
    amplitude = peak.getextrema()[1]
    compact = max(bw, bh) <= 64
    jitter = compact and changed < n * .1 and (
        min(bw, bh) <= 2 or ((cells <= 4 or max(bw, bh) <= 20) and changed < 384 and amplitude < 36))
    local = not jitter and changed >= 24 and (indicator or max_ratio >= 0.005 or (compact and amplitude >= 36))
    return {"mad": round(mad, 5), "changed_ratio": round(changed / n, 8),
            "max_cell_ratio": round(max_ratio, 8), "max_cell_mad": round(max_mad, 5),
            "changed_pixels": changed, "diff_bbox": [x0 + left, y0 + top, bw, bh],
            "jitter": jitter, "local_change": local}


def visual_change(metrics: dict, threshold: float) -> bool:
    """Respect stricter caller thresholds, and suppress isolated caret flicker."""
    if threshold != 0.005:
        return metrics["changed_ratio"] >= threshold
    return not metrics.get("jitter") and (metrics["changed_ratio"] >= threshold
                                         or bool(metrics.get("local_change")))


def _runs(occupied, gap):
    """Inclusive start, exclusive end of adjacent nonempty columns."""
    start = end = None
    for col, present in enumerate(occupied):
        if present:
            if start is None:
                start = col
            elif col - end > gap:
                yield start, end
                start = col
            end = col + 1
    if start is not None:
        yield start, end


def _peak_rgb(image):
    red, green, blue = image.split()
    return ImageChops.lighter(ImageChops.lighter(red, green), blue)


def _local_edges(image):
    return _peak_rgb(ImageChops.difference(image.filter(ImageFilter.MaxFilter(3)),
                                           image.filter(ImageFilter.MinFilter(3))))


def hover_diff_bbox(before, after, x, y, *, regions=None):
    """Locate newly painted controls, excluding row tint, old text and isolated carets."""
    peak = _peak_rgb(ImageChops.difference(before, after))
    w, h = peak.size
    # A sidebar can occupy less than half the band. Identify the horizontal
    # extent of its tint and remove it separately on each scanline.
    mask = Image.new("L", (w, h))
    tint = Image.new("L", (w, h))
    for row in range(h):
        scan = peak.crop((0, row, w, row + 1))
        counts = scan.histogram()
        background = max(range(4, 256), key=counts.__getitem__)
        row_mask = scan.point([0] * 13 + [255] * 243)
        if counts[background] >= min(w, 48):
            support = scan.point([255 if abs(i - background) <= 2 else 0 for i in range(256)])
            tint.paste(support, (0, row))
            # The newly drawn ink may be exactly the OLD background (a white
            # glyph on a newly blue row). Compare against the new local fill.
            painted = after.crop((0, row, w, row + 1))
            for l, r in _runs(support.tobytes(), 40):
                if r - l < min(w, 48):
                    continue
                area = painted.crop((l, 0, r, 1))
                colors = area.getcolors(maxcolors=r - l)
                count, shade = max(colors)
                if count >= (r - l) // 3:
                    residual = _peak_rgb(ImageChops.difference(area, Image.new("RGB", area.size, shade)))
                    row_mask.paste(residual.point([0] * 13 + [255] * 243), (l, 0))
        mask.paste(row_mask, (0, row))
    mask.paste(0, (max(0, x - 12), max(0, y - 12), min(w, x + 13), min(h, y + 13)))
    scope = (0, w)
    density = tint.resize((w, 1), Image.Resampling.BOX).tobytes()
    for left, right in _runs((v >= 32 for v in density), 40):
        if right - left >= 48 and left - 12 <= x < right + 12:
            scope = max(0, left - 16), min(w, right + 16)
            break
    columns, _ = mask.getprojection()
    valid = []
    for start, stop in _runs(columns, 3):
        if stop <= scope[0] or start >= scope[1]:
            continue
        segment = mask.crop((start, 0, stop, h))
        l, top, r, bottom = segment.getbbox()
        if (r - l <= 2 and bottom - top > 6) or segment.histogram()[255] < 4:
            continue
        # A label gaining brightness has the same edges. Require new
        # contrast on previously flat pixels before returning a control.
        box = max(0, start - 2), max(0, top - 2), min(w, stop + 2), min(h, bottom + 2)
        old = _local_edges(before.crop(box)).point([0] * 6 + [255] * 250).filter(ImageFilter.MaxFilter(3))
        new = _local_edges(after.crop(box)).point([0] * 13 + [255] * 243)
        # Subpixel antialiasing can move a few threshold crossings even
        # when only text color changed. Require support from multiple edges.
        if ImageChops.subtract(new, old).histogram()[255] >= max(2, new.histogram()[255] * .1):
            valid.append((start + l, top, start + r, bottom))
    if not valid:
        return None
    if regions is not None:
        regions.extend((l, t, r - l, b - t) for l, t, r, b in valid)
    x0, y0 = min(r[0] for r in valid), min(r[1] for r in valid)
    return [x0, y0, max(r[2] for r in valid) - x0, max(r[3] for r in valid) - y0]


def monitor_at_point(x: int, y: int) -> list[int]:
    for monitor in list_monitors():
        # A virtual bounding box may contain gaps between real displays.
        if monitor.get("id") == "monitor-primary":
            raise ValueError("Physical monitor layout unavailable.")
        left, top, w, h = monitor["bounds"]
        if left <= x < left + w and top <= y < top + h:
            return [left, top, w, h]
    raise ValueError("The physical point is outside all visible monitors.")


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


def menu_owner(thread_id: int) -> int | None:
    """Return an HWND, 0 for no menu, or None for an indeterminate transition."""
    info = _GUITHREADINFO()
    info.cbSize = ctypes.sizeof(info)
    if not thread_id or not user32.GetGUIThreadInfo(thread_id, ctypes.byref(info)):
        return None
    # GUI_INMENUMODE | GUI_SYSTEMMENUMODE | GUI_POPUPMENUMODE
    if info.flags & (0x4 | 0x8 | 0x10):
        return info.hwndMenuOwner or None
    return None if info.hwndMenuOwner else 0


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


def check_sample_radius(radius: int) -> None:
    if type(radius) is not int or not 0 <= radius <= 10:
        raise ValueError("sample_radius must be an integer between 0 and 10.")


def inspect_point(
    x: int | None = None,
    y: int | None = None,
    sample_radius: int = 0,
    include_caret: bool = True,
    *,
    require_hover: bool = False,
) -> dict[str, Any]:
    """
    Inspect pixel color (RGB/HEX/luminance), cursor shape, active caret bounds, and window
    at physical screen coordinate (x, y) (defaults to current mouse cursor position).
    """
    check_sample_radius(sample_radius)
    cursor = get_cursor_info()
    if (x is None or y is None) and not cursor.get("ok"):
        raise ValueError("Cursor position unavailable. Supply x and y.")
    px = int(cursor["x"]) if x is None else int(x)
    py = int(cursor["y"]) if y is None else int(y)

    def check_hover(info):
        if not info.get("ok") or (info["x"], info["y"]) != (px, py):
            raise ValueError("Pointer is not at the requested point.")

    if require_hover:
        check_hover(cursor)

    mx, my, mw, mh = monitor_at_point(px, py)
    x0, y0 = max(mx, px - sample_radius), max(my, py - sample_radius)
    x1, y1 = min(mx + mw, px + sample_radius + 1), min(my + mh, py + sample_radius + 1)
    patch = capture_region_pil(x0, y0, x1 - x0, y1 - y0)
    raw = patch.tobytes()
    n_px = patch.width * patch.height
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
    if require_hover:
        check_hover(get_cursor_info())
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


def _center_channels(samples, ch):
    pixels = len(samples) // ch
    means = [sum(samples[i::ch]) / pixels for i in range(ch)]
    centered = [value - means[i % ch] for i, value in enumerate(samples)]
    return centered, math.sqrt(sum(v * v for v in centered))


def _exact_patch_ncc(
    hay_bytes: bytes,
    hay_w: int,
    ch: int,
    x: int,
    y: int,
    tpl_vals: list[float],
    tpl_offsets: list[tuple[int, int]],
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
    centered, norm = _center_channels(vals, ch)
    if norm <= 1e-6:
        return 0.0
    return sum(hv * tv for hv, tv in zip(centered, tpl_vals)) / (norm * tpl_norm)


@functools.lru_cache(maxsize=16)
def _template_pyramid(path: Path, mtime_ns: int, size: int):
    """Cache decoded pixels and a bounded set of scaled/coarse pyramid levels."""
    with Image.open(path) as source:
        rgba = source.convert("RGBA")
        base = rgba.convert("RGB")
        alpha = rgba.getchannel("A")
        low, high = alpha.getextrema()
        if low == high and low >= 128:
            alpha = None

    @functools.lru_cache(maxsize=6)
    def level(width, height):
        if (width, height) == base.size:
            tpl, mask = base, alpha
        else:
            # Premultiply before resizing so transparent RGB does not leak into thin strokes.
            tpl = (rgba.resize((width, height), Image.Resampling.LANCZOS).convert("RGB") if alpha
                   else base.resize((width, height), Image.Resampling.LANCZOS))
            mask = alpha.resize((width, height), Image.Resampling.NEAREST) if alpha else None
        return tpl, mask, _coarse_level(tpl, mask)

    return base.size, level


def _coarse_level(tpl, mask):
    gray = tpl.convert("L")
    w, h = gray.size
    pyr = 4 if min(w, h) >= 64 else 2 if min(w, h) >= 24 else 1
    dims = w // pyr, h // pyr
    if pyr == 1:
        return 1, gray, mask.tobytes() if mask else None
    if mask is None:
        return pyr, gray.resize(dims, Image.Resampling.BILINEAR).filter(ImageFilter.BoxBlur(1)), None
    # Keep transparent borders from bleeding into the coarse anchor samples.
    eroded = mask.filter(ImageFilter.MinFilter(3)).resize(dims, Image.Resampling.NEAREST)
    if sum(eroded.histogram()[128:]) < 8:
        return 1, gray, mask.tobytes()
    binary = mask.point([0] * 128 + [255] * 128)
    hist = gray.histogram(binary)
    mean = round(sum(i * n for i, n in enumerate(hist)) / max(1, sum(hist)))
    clean = Image.composite(gray, Image.new("L", gray.size, mean), binary)
    return pyr, clean.resize(dims, Image.Resampling.BILINEAR), eroded.tobytes()


def _match_silhouette(matcher, hay, template, mask, grayscale, threshold, limit):
    """For single ink on transparency, the alpha shape carries the contrast.

    Flat RGB has zero spatial variance. Include the transparent neighborhood
    in the correlation so an unrelated solid patch cannot match a '+' stroke.
    """
    if mask is None:
        return None
    low, high = mask.getextrema()
    cut = (low + high + 1) // 2
    shape = mask.point([0] * cut + [255] * (256 - cut))
    if not shape.getbbox() or not shape.histogram()[0]:
        return None
    channels = (template.convert("L"),) if grayscale else template.convert("RGB").split()
    colors = []
    for band in channels:
        hist = band.histogram(shape)
        values = [i for i, n in enumerate(hist) if n]
        if values[-1] - values[0] > 3:
            return None
        colors.append(max(values, key=hist.__getitem__))
    source = hay.convert("L" if grayscale else "RGB")
    fill = colors[0] if grayscale else tuple(colors)
    delta = ImageChops.difference(source, Image.new(source.mode, source.size, fill))
    if not grayscale:
        red, green, blue = delta.split()
        delta = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    similarity = ImageChops.invert(delta)
    if grayscale or max(colors) - min(colors) < 16:
        return matcher(similarity, mask, threshold, limit, True, None)

    # NCC alone can score the same outline in a different color as 1.0.
    # Permit about 30 degrees hue drift, independent of brightness.
    hue = Image.new("RGB", (1, 1), fill).convert("HSV").getpixel((0, 0))[0]
    hue_ok = [255 if min(abs(i - hue), 255 - abs(i - hue)) <= 21 else 0 for i in range(256)]
    if not any(mask.histogram()[1:255]):
        h, s, v = source.convert("HSV").split()
        # An almost black pixel can have high relative saturation but no usable hue.
        chroma = ImageChops.multiply(s, v).point([0] * 6 + [255] * 250)
        keep = ImageChops.darker(h.point(hue_ok), chroma)
        return matcher(ImageChops.darker(similarity, keep), shape, threshold, limit, True, None)

    # A blended pixel is a*ink+(1-a)*background. Solve for the ink using
    # two opacity bands; neither band needs to be entirely transparent.
    outside = ImageChops.invert(shape)
    a = ImageStat.Stat(mask, shape).mean[0] / 255
    b = ImageStat.Stat(mask, outside).mean[0] / 255
    w, h = mask.size

    def accept(x, y):
        tile = source.crop((x, y, x + w, y + h))
        light = ImageStat.Stat(tile, outside).mean
        solid = ImageStat.Stat(tile, shape).mean
        ink = tuple(max(0, min(255, round((f * (1-b) - g * (1-a)) / (a-b)))) for f, g in zip(solid, light))
        actual = Image.new("RGB", (1, 1), ink).convert("HSV").getpixel((0, 0))[0]
        return max(ink) - min(ink) >= 6 and hue_ok[actual]

    return matcher(similarity, mask, threshold, limit, True, None, accept=accept)


def _match_single_scale_numpy(hay_im, tpl_im, threshold, max_results, grayscale, alpha_mask, *, accept=None):
    """Tiled zero-mean NCC. FFT for large searches, strided views for small ROIs."""
    np = _np
    ink_hits = _match_silhouette(_match_single_scale_numpy, hay_im, tpl_im, alpha_mask, grayscale, threshold, max_results)
    if ink_hits is not None:
        return ink_hits
    tw, th = tpl_im.size
    cols, rows = hay_im.width - tw + 1, hay_im.height - th + 1
    if min(tw, th) < 2 or min(cols, rows) <= 0:
        return []
    mode = "L" if grayscale else "RGB"
    channels = 1 if grayscale else 3
    hay = np.asarray(hay_im.convert(mode)).reshape(hay_im.height, hay_im.width, channels)
    tpl = np.asarray(tpl_im.convert(mode), dtype=np.float64).reshape(th, tw, channels)
    mask = np.ones((th, tw)) if alpha_mask is None else (np.asarray(alpha_mask) >= 128).astype(np.float64)
    count = mask.sum()
    if count < 4:
        return []
    means = (tpl * mask[:, :, None]).sum(axis=(0, 1)) / count
    centered = (tpl - means) * mask[:, :, None]
    norm = np.linalg.norm(centered.ravel())
    if norm < 1e-6:
        return []
    # A tile needs only the valid correlation. Circular wrap affects the unused
    # edges, so we can pad each axis to the input length, not input + template.
    hits = []
    scores = np.empty((rows, cols), dtype=np.float32)
    small = rows * cols * th * tw * channels <= 16_000_000
    for y in range(0, rows, 512):
        for x in range(0, cols, 512):
            ny, nx = min(512, rows - y), min(512, cols - x)
            block = hay[y:y + ny + th - 1, x:x + nx + tw - 1].astype(np.float64)
            dims = block.shape[:2]

            def correlate(plane, kernel):
                if small and hasattr(np.lib.stride_tricks, "sliding_window_view"):
                    view = np.lib.stride_tricks.sliding_window_view(plane, (th, tw))
                    return np.einsum("ijkl,kl->ij", view, kernel, optimize=False)
                freq = np.fft.rfft2(plane)
                freq *= np.fft.rfft2(kernel, s=dims, axes=(0, 1)).conj()
                return np.fft.irfft2(freq, s=dims, axes=(0, 1))[:ny, :nx]

            def total(plane):
                if alpha_mask is not None:
                    return correlate(plane, mask)
                integral = np.pad(plane.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
                return (integral[th:, tw:] - integral[:-th, tw:]
                        - integral[th:, :-tw] + integral[:-th, :-tw])

            dot = sum(correlate(block[:, :, i], centered[:, :, i]) for i in range(channels))
            # RGB offsets are not spatial information. Constant colored
            # patches must have zero variance even when R, G and B differ.
            ss = total((block * block).sum(2))
            for i in range(channels):
                ss -= total(block[:, :, i]) ** 2 / count
            score = np.divide(dot, norm * np.sqrt(np.maximum(0, ss)),
                              out=np.zeros_like(dot), where=ss > 1e-5)
            scores[y:y + ny, x:x + nx] = np.where(score >= threshold - 1e-9, score, 0)
    # Suppress peaks globally. One tile's best hit may eliminate multiple
    # neighbors in the next tile, making its lower-ranked hits necessary.
    ranked = None
    if accept:
        peaks = np.flatnonzero(scores)
        ranked = iter(peaks[np.argsort(-scores.ravel()[peaks], kind="stable")])
    while len(hits) < max_results:
        pos = next(ranked, None) if ranked is not None else scores.argmax()
        if pos is None:
            break
        y, x = divmod(int(pos), cols)
        peak = float(scores[y, x])
        if accept and (not peak or not accept(x, y)):
            continue
        if not peak:
            break
        hits.append({"score": round(min(1.0, peak), 4), "pixel_bounds": [x, y, tw, th]})
        y0, y1 = max(0, y - th + 1), min(rows, y + th)
        x0, x1 = max(0, x - tw + 1), min(cols, x + tw)
        dy, dx = np.ogrid[y0:y1, x0:x1]
        intersection = (tw - np.abs(dx - x)) * (th - np.abs(dy - y))
        scores[y0:y1, x0:x1][intersection > .35 * (2 * th * tw - intersection)] = 0
    return hits


def _flat_matches(hay, size, color, threshold, max_results):
    """NCC has no spatial variance here. Rank constant patches by worst channel error."""
    tw, th = size
    hw, hh = hay.size
    if tw > hw or th > hh or min(size) < 2:
        return []
    if isinstance(color, int):
        error = ImageChops.difference(hay.convert("L"), Image.new("L", hay.size, color))
    else:
        r, g, b = ImageChops.difference(hay.convert("RGB"), Image.new("RGB", hay.size, color)).split()
        error = ImageChops.lighter(ImageChops.lighter(r, g), b)
    # Sliding maximum in O(log w + log h) native passes. Wrapping pixels
    # occur only outside the valid top-left anchor range cropped below.
    for x, y, length in ((1, 0, tw), (0, 1, th)):
        covered = 1
        while covered < length:
            step = min(covered, length - covered)
            error = ImageChops.lighter(error, ImageChops.offset(error, -x * step, -y * step))
            covered += step
    error = error.crop((0, 0, hw - tw + 1, hh - th + 1))
    hits = []
    while len(hits) < max_results:
        best = error.getextrema()[0]
        score = 1 - best / 255
        if score < threshold:
            break
        y, x = divmod(error.tobytes().index(best), error.width)
        hits.append(dict(score=round(score, 4), pixel_bounds=[x, y, tw, th]))
        error.paste(255, (x - tw // 2, y - th // 2, x + tw // 2 + 1, y + th // 2 + 1))
    return hits


def _match_single_scale_pil(
    hay_im: Image.Image,
    tpl_im: Image.Image,
    threshold: float,
    max_results: int,
    grayscale: bool,
    alpha_mask: Image.Image | None,
    coarse=None,
    *, accept=None,
) -> list[dict[str, Any]]:
    """
    Fast pure-PIL 3-stage coarse-to-fine Normalized Cross-Correlation (NCC) matcher.
    1) Coarse pyramid scan with high-contrast anchor pixels & normalized SAD
    2) Local neighborhood refinement at 1x resolution
    3) Exact full-template Zero-Mean NCC + local hill-climb + NMS
    """
    ink_hits = _match_silhouette(_match_single_scale_pil, hay_im, tpl_im, alpha_mask, grayscale, threshold, max_results)
    if ink_hits is not None:
        return ink_hits
    hw, hh = hay_im.size
    tw, th = tpl_im.size
    if tw > hw or th > hh or tw < 2 or th < 2:
        return []

    mode = "L" if grayscale else "RGB"
    ch = 1 if grayscale else 3
    hay_l = hay_im.convert("L")
    tpl_l = tpl_im.convert("L")
    if alpha_mask is None and not grayscale and all(lo == hi for lo, hi in tpl_im.getextrema()):
        return _flat_matches(hay_im, tpl_im.size, tpl_im.getpixel((0, 0)), threshold, max_results)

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
    t_centered, t_norm = _center_channels(raw_tv, ch)
    if t_norm <= 1e-6:
        return []

    pyr, c_tpl, c_mask = coarse or _coarse_level(tpl_im, alpha_mask)
    if c_mask is not None:
        opaque = Image.frombytes("L", c_tpl.size, c_mask).point([0] * 128 + [255] * 128)
        lo, hi = ImageStat.Stat(c_tpl, opaque).extrema[0]
    else:
        lo, hi = c_tpl.getextrema()
    if not grayscale and hi - lo < 4:
        # Red and green indicators may have exactly the same luma.
        ext = (ImageStat.Stat(tpl_im, alpha_mask.point([0] * 128 + [255] * 128)).extrema
               if alpha_mask else tpl_im.getextrema())
        channel = max(range(3), key=lambda i: ext[i][1] - ext[i][0])
        if ext[channel][1] - ext[channel][0] > hi - lo:
            hay_l = hay_im.convert("RGB").getchannel(channel)
            tpl_l = tpl_im.getchannel(channel)
            pyr, c_tpl, c_mask = 1, tpl_l, mask_bytes
    ctw, cth = c_tpl.size
    chw, chh = hw // pyr, hh // pyr
    c_hay = hay_l
    if pyr > 1:
        c_hay = hay_l.resize((chw, chh), Image.Resampling.BILINEAR)
        if c_mask is None:
            c_hay = c_hay.filter(ImageFilter.BoxBlur(1))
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

    # Normalize candidate contrast as well as brightness. A hover tint or
    # dimmed theme may reduce contrast by >50% without changing the icon.
    scan_step = 2 if pyr > 1 and chw * chh > 350_000 and min(ctw, cth) >= 12 else 1
    max_cx = chw - ctw
    max_cy = chh - cth
    coarse_hits: list[tuple[float, int, int]] = []
    a0_off, a1_off, a2_off, a3_off = anc_offs[:4]
    min_pair = 1 if anc_vals[0] > anc_vals[1] else -8
    min_pair2 = 1 if anc_vals[2] > anc_vals[3] else -8
    for cy in range(0, max_cy + 1, scan_step):
        row_base = cy * chw
        for cx in range(0, max_cx + 1, scan_step):
            base = row_base + cx
            if ch_bytes[base + a0_off] - ch_bytes[base + a1_off] < min_pair:
                continue
            if ch_bytes[base + a2_off] - ch_bytes[base + a3_off] < min_pair2:
                continue
            samples = [ch_bytes[base + off] for off in anc_offs]
            s_mean = sum(samples) / k_anc
            s_l1 = sum(abs(v - s_mean) for v in samples)
            if not s_l1:
                continue
            gain = anc_l1 / s_l1
            err = sum(abs((v - s_mean) * gain - rel) for v, rel in zip(samples, anc_rel))
            if err <= max_coarse_err:
                coarse_hits.append((err, cx, cy))

    if not coarse_hits:
        return []

    coarse_hits.sort(key=lambda t: t[0])
    min_sep_x = max(2, ctw // 6)
    min_sep_y = max(2, cth // 6)
    def seeds():
        # Local bins keep repeated same-shape icons from causing quadratic work.
        bins = {}
        for _, cx, cy in coarse_hits:
            bx, by = cx // min_sep_x, cy // min_sep_y
            if any(abs(cx - sx) < min_sep_x and abs(cy - sy) < min_sep_y
                   for i in (bx - 1, bx, bx + 1) for j in (by - 1, by, by + 1)
                   for sx, sy in bins.get((i, j), ())):
                continue
            bins[(bx, by)] = [(cx, cy)]
            yield cx, cy
            if len(bins) >= 60 and not accept:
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
    sub_centered, sub_norm = _center_channels(sub_raw, ch)

    refined: list[dict[str, Any]] = []
    visited_exact: set[tuple[int, int]] = set()

    for scx, scy in seeds():
        fx0 = max(0, min(max_x, scx * pyr))
        fy0 = max(0, min(max_y, scy * pyr))
        best_sub = -1.0
        best_pt = (fx0, fy0)
        y_lo, y_hi = max(0, fy0 - radius), min(max_y, fy0 + radius)
        x_lo, x_hi = max(0, fx0 - radius), min(max_x, fx0 + radius)
        for fy in range(y_lo, y_hi + 1):
            for fx in range(x_lo, x_hi + 1):
                sc = _exact_patch_ncc(hay_exact_bytes, hw, ch, fx, fy, sub_centered, sub_coords, sub_norm)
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
                sc = _exact_patch_ncc(hay_exact_bytes, hw, ch, nx, ny, t_centered, eval_coords, t_norm)
                if sc > best_exact:
                    best_exact = sc
                    best_exact_pt = (nx, ny)
        if best_exact >= threshold - 1e-9:
            ex, ey = best_exact_pt
            if accept and not accept(ex, ey):
                continue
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
    *, accept=None,
) -> list[dict[str, Any]]:
    ink_hits = _match_silhouette(_match_single_scale_cv2, hay_im, tpl_im, alpha_mask, grayscale, threshold, max_results)
    if ink_hits is not None:
        return ink_hits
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
        if math.isfinite(float(res[y, x])) and (not accept or accept(int(x), int(y)))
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

    path = tpl_p.resolve()
    stat = path.stat()
    base_size, level = _template_pyramid(path, stat.st_mtime_ns, stat.st_size)
    scale_list = [float(s) for s in (scales or [1.0]) if 0.25 <= float(s) <= 3.0]
    if not scale_list:
        scale_list = [1.0]

    engine = "pil_pyramid_ncc"
    if _np is not None:
        # Single-precision OpenCV scores for exact matches can be just below 1.
        engine = "opencv_ncc" if _cv2 is not None and threshold < .99999 else "numpy_ncc"
    all_hits: list[dict[str, Any]] = []

    for sc in dict.fromkeys(scale_list):
        dims = base_size if abs(sc - 1.0) < 1e-3 else tuple(max(2, round(n * sc)) for n in base_size)
        if dims[0] > haystack_im.width or dims[1] > haystack_im.height:
            continue
        tpl_s, alpha_s, coarse = level(*dims)
        args = (haystack_im, tpl_s, threshold, max_results, grayscale, alpha_s)
        if alpha_s is not None and not alpha_s.getbbox():
            continue
        flat_color = None
        if alpha_s is None:
            if grayscale:
                low, high = tpl_s.convert("L").getextrema()
                if low == high:
                    flat_color = low
            elif all(lo == hi for lo, hi in tpl_s.getextrema()):
                flat_color = tpl_s.getpixel((0, 0))
        if flat_color is not None:
            hits = _flat_matches(haystack_im, dims, flat_color, threshold, max_results)
        elif engine == "opencv_ncc":
            hits = _match_single_scale_cv2(*args)
        elif engine == "numpy_ncc":
            hits = _match_single_scale_numpy(*args)
        else:
            hits = _match_single_scale_pil(*args, coarse=coarse)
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
        "template_size": list(base_size),
        "haystack_size": [haystack_im.width, haystack_im.height],
        "threshold": threshold,
        "match_count": len(enriched),
        "matches": enriched,
    }
