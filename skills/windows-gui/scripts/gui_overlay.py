"""
Human-Takeover UX & Safety Overlay Engine for Windows GUI MCP (v2.2.0).

Pure Win32 ctypes + Pillow (zero tkinter, zero PyQt, zero pynput/keyboard, zero NumPy):
  1. Capture-Invisible Visual HUD (`WDA_EXCLUDEFROMCAPTURE`):
     - Top-center matte obsidian glass status pill showing calm macro task title
       ("AI 控制中 | <task or friendly app> | [Esc] 停止") without noisy per-step flicker
     - Ultra-light 4-edge diffused screen glow aura (4 tiny strips, <150 KB total)
     - Dual-contrast expanding click/drag visual ripple at target coordinates (~280 ms, 30 fps)
     - 100% click-through (WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW)
     - 100% INVISIBLE to BitBlt/PrintWindow/OCR/icon-matching via SetWindowDisplayAffinity(0x11)
     - Auto-hides cleanly after idle timeout (no stale stuck overlay like Codex #46675)
  2. Hardware-Level Emergency Stop & Human Override (`WH_KEYBOARD_LL` + `WH_MOUSE_LL`):
     - Distinguishes physical user keys from AI-injected SendInput via `LLKHF_INJECTED == 0`
     - Timestamp-gated arming eliminates stale/ghost Esc cancellations (fixes Codex #60301)
     - Configurable `cancel_mode`: "esc" (default), "double_esc" (600ms, IME-friendly), or "off"
     - Optional physical mouse override (`LLMHF_INJECTED == 0` displacement >= threshold)
     - Hooks are ONLY installed while automation is active / within idle grace window (zero idle overhead)
  3. MCP Interruption Fence, Preferences Persistence & Auto Focus Restore:
     - Interrupts active `gui_batch` / `gui_wait` / `gui_drag` / `unicode_type` / smooth cursor glide in <1 ms
     - Automatically releases held modifiers/mouse buttons via `win32_input.release_all_inputs()`
     - Persists user preferences to `<state_dir>/preferences.json` across daemon restarts
     - Remembers original foreground HWND when an automation burst starts and restores focus on idle
       (never yanking focus back if the user pressed Esc or explicitly launched/focused an app)
"""

from __future__ import annotations

import atexit
from collections import deque
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

import vision_tools
import win32_input

# ---------------------------------------------------------------------------
# Win32 Constants & Exact x64/x86 ABI Types
# ---------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

HWND_TOPMOST = ctypes.c_void_p(-1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_HIDEWINDOW = 0x0080

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0
BI_RGB = 0

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_MOUSEMOVE = 0x0200
WM_TIMER = 0x0113
WM_QUIT = 0x0012
WM_APP = 0x8000
WM_APP_SYNC = WM_APP + 101
WM_APP_RIPPLE = WM_APP + 102
WM_APP_SHUTDOWN = WM_APP + 103

VK_ESCAPE = 0x1B
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_R = 0x52

LLKHF_INJECTED = 0x00000010
LLKHF_LOWER_IL_INJECTED = 0x00000002
LLMHF_INJECTED = 0x00000001
LLMHF_LOWER_IL_INJECTED = 0x00000002

TIMER_TICK_ID = 1
TIMER_TICK_MS = 33  # ~30 fps only while visible/animating

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_byte),
        ("BlendFlags", ctypes.c_byte),
        ("SourceConstantAlpha", ctypes.c_byte),
        ("AlphaFormat", ctypes.c_byte),
    ]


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


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


# Strict x64 prototypes
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.GetUserDefaultUILanguage.argtypes = []
kernel32.GetUserDefaultUILanguage.restype = wintypes.LANGID

user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
user32.UnregisterClassW.restype = wintypes.BOOL
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.UINT,
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
    ctypes.POINTER(wintypes.SIZE), wintypes.HDC, ctypes.POINTER(wintypes.POINT),
    wintypes.COLORREF, ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
]
user32.UpdateLayeredWindow.restype = wintypes.BOOL
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
user32.KillTimer.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, WPARAM, LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL


# ---------------------------------------------------------------------------
# Exceptions & Structured Payloads
# ---------------------------------------------------------------------------
class UserCancelledError(RuntimeError):
    """Raised immediately when the user cancels desktop control via Esc or mouse override."""

    def __init__(self, payload: dict[str, Any]):
        self.payload = dict(payload)
        super().__init__(str(payload.get("message") or "Cancelled by user."))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return max(lo, min(hi, int(raw.strip())))
    except ValueError:
        return default


def _env_str(name: str, default: str, allowed: tuple[str, ...]) -> str:
    raw = (os.getenv(name) or "").strip().lower()
    return raw if raw in allowed else default


def detect_ui_lang() -> str:
    """
    Detect UI language ('zh' or 'en') from WINDOWS_GUI_LANG env override or Windows UI language.
    Uses kernel32.GetUserDefaultUILanguage() (primary LANGID 0x04 == LANG_CHINESE).
    """
    override = (os.getenv("WINDOWS_GUI_LANG") or "").strip().lower()
    if override.startswith("zh"):
        return "zh"
    if override.startswith("en"):
        return "en"
    try:
        lang_id = int(kernel32.GetUserDefaultUILanguage() or 0)
        if (lang_id & 0x3FF) == 0x04:  # LANG_CHINESE (zh-CN / zh-TW / zh-HK / zh-SG)
            return "zh"
        return "en"
    except Exception:
        return "en"


def preferences_path() -> Path:
    base = os.environ.get("AGENT_DESKTOP_HOME") or os.environ.get("PLUGIN_DATA")
    if base:
        p = Path(base)
    else:
        p = Path.home() / ".gemini" / "config" / "plugins" / "windows-gui" / "state"
    p.mkdir(parents=True, exist_ok=True)
    return p / "preferences.json"


_APP_FRIENDLY_MAP_ZH: dict[str, str] = {
    "chrome": "操作 Chrome",
    "google chrome": "操作 Chrome",
    "msedge": "操作 Edge",
    "edge": "操作 Edge",
    "microsoft edge": "操作 Edge",
    "firefox": "操作 Firefox",
    "weixin": "操作微信",
    "wechat": "操作微信",
    "qq": "操作 QQ",
    "feishu": "操作飞书",
    "lark": "操作飞书",
    "dingtalk": "操作钉钉",
    "code": "操作 VS Code",
    "cursor": "操作 Cursor",
    "antigravity": "操作 Antigravity",
    "chatgpt": "操作 Codex",
    "codex": "操作 Codex",
    "taskmgr": "操作任务管理器",
    "notepad": "操作记事本",
    "explorer": "操作资源管理器",
    "systemsettings": "操作系统设置",
    "windowsterminal": "操作终端",
    "wt": "操作终端",
    "powershell": "操作终端",
    "pwsh": "操作终端",
    "cmd": "操作终端",
    "clash-verge": "操作 Clash Verge",
    "winword": "操作 Word",
    "excel": "操作 Excel",
    "powerpnt": "操作 PowerPoint",
    "wps": "操作 WPS",
    "calc": "操作计算器",
    "calculatorapp": "操作计算器",
    "mspaint": "操作画图",
    "obsidian": "操作 Obsidian",
    "notion": "操作 Notion",
    "slack": "操作 Slack",
    "discord": "操作 Discord",
    "telegram": "操作 Telegram",
    "spotify": "操作 Spotify",
    "cloudmusic": "操作网易云音乐",
    "qqmusic": "操作 QQ 音乐",
}

_APP_FRIENDLY_MAP_EN: dict[str, str] = {
    "chrome": "Chrome",
    "google chrome": "Chrome",
    "msedge": "Edge",
    "edge": "Edge",
    "microsoft edge": "Edge",
    "firefox": "Firefox",
    "weixin": "WeChat",
    "wechat": "WeChat",
    "qq": "QQ",
    "feishu": "Feishu",
    "lark": "Lark",
    "dingtalk": "DingTalk",
    "code": "VS Code",
    "cursor": "Cursor",
    "antigravity": "Antigravity",
    "chatgpt": "Codex",
    "codex": "Codex",
    "taskmgr": "Task Manager",
    "notepad": "Notepad",
    "explorer": "File Explorer",
    "systemsettings": "Settings",
    "windowsterminal": "Terminal",
    "wt": "Terminal",
    "powershell": "Terminal",
    "pwsh": "Terminal",
    "cmd": "Terminal",
    "clash-verge": "Clash Verge",
    "winword": "Word",
    "excel": "Excel",
    "powerpnt": "PowerPoint",
    "wps": "WPS",
    "calc": "Calculator",
    "calculatorapp": "Calculator",
    "mspaint": "Paint",
    "obsidian": "Obsidian",
    "notion": "Notion",
    "slack": "Slack",
    "discord": "Discord",
    "telegram": "Telegram",
    "spotify": "Spotify",
    "cloudmusic": "NetEase Music",
    "qqmusic": "QQ Music",
}

_IGNORED_APP_STEMS = {
    "python", "pythonw", "agent-desktop", "conhost", "dwm", "csrss", "svchost",
    "applicationframehost", "shellexperiencehost", "searchhost", "textinputhost",
}


def friendly_app_label(
    app_name: str | None = None,
    window_title: str | None = None,
    lang: str | None = None,
) -> str:
    """Map an app/process name (or fallback title) to a calm macro HUD label in the OS UI language."""
    eff_lang = lang or detect_ui_lang()
    fmap = _APP_FRIENDLY_MAP_ZH if eff_lang == "zh" else _APP_FRIENDLY_MAP_EN
    if app_name:
        raw = str(app_name).strip()
        stem = Path(raw).stem if ("\\" in raw or "/" in raw or raw.lower().endswith(".exe")) else raw
        low = stem.strip().lower()
        if low in fmap:
            return fmap[low]
        norm = low.replace(" ", "").replace("-", "").replace("_", "")
        for k, v in fmap.items():
            if k.replace(" ", "").replace("-", "").replace("_", "") == norm:
                return v
        if low and low not in _IGNORED_APP_STEMS and len(stem) <= 18:
            nice = stem.capitalize() if stem.isascii() and stem.islower() else stem
            return f"操作 {nice}" if eff_lang == "zh" else nice
    if window_title:
        tl = str(window_title).strip().lower()
        title_rules = (
            ("google chrome", "操作 Chrome", "Chrome"),
            ("microsoft edge", "操作 Edge", "Edge"),
            ("visual studio code", "操作 VS Code", "VS Code"),
            ("微信", "操作微信", "WeChat"),
            ("wechat", "操作微信", "WeChat"),
            ("任务管理器", "操作任务管理器", "Task Manager"),
            ("task manager", "操作任务管理器", "Task Manager"),
            ("记事本", "操作记事本", "Notepad"),
            ("notepad", "操作记事本", "Notepad"),
            ("设置", "操作系统设置", "Settings"),
            ("settings", "操作系统设置", "Settings"),
        )
        for k, v_zh, v_en in title_rules:
            if k in tl:
                return v_zh if eff_lang == "zh" else v_en
    return ""


# ---------------------------------------------------------------------------
# Fast Premultiplied BGRA Layered-Window Renderer (Pillow C-speed)
# ---------------------------------------------------------------------------
_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _get_font(size_px: int, bold: bool = False):
    key = ("bold" if bold else "reg", size_px)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    candidates = (
        ["msyhbd.ttc", "segoeuib.ttf", "arialbd.ttf"]
        if bold
        else ["msyh.ttc", "segoeui.ttf", "arial.ttf"]
    )
    fnt = None
    for name in candidates:
        p = fonts_dir / name
        if p.is_file():
            try:
                fnt = ImageFont.truetype(str(p), size_px)
                break
            except Exception:
                continue
    if fnt is None:
        fnt = ImageFont.load_default()
    _FONT_CACHE[key] = fnt
    return fnt


def _rgba_to_premul_bgra(img: Image.Image) -> bytes:
    """Convert PIL RGBA image into premultiplied BGRA bytes for UpdateLayeredWindow (C-speed)."""
    rgba = img if img.mode == "RGBA" else img.convert("RGBA")
    r, g, b, a = rgba.split()
    rp = ImageChops.multiply(r, a)
    gp = ImageChops.multiply(g, a)
    bp = ImageChops.multiply(b, a)
    return Image.merge("RGBA", (bp, gp, rp, a)).tobytes()


def _apply_layered_rgba(hwnd: int, img: Image.Image, x: int, y: int, global_alpha: int = 255) -> bool:
    """Blit an RGBA Pillow image onto a WS_EX_LAYERED HWND with per-pixel alpha."""
    if not hwnd:
        return False
    w, h = img.size
    if w <= 0 or h <= 0:
        return False
    bgra = _rgba_to_premul_bgra(img)

    bmi = _BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # top-down DIB
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    bmi.bmiHeader.biSizeImage = len(bgra)

    screen_dc = user32.GetDC(None)
    if not screen_dc:
        return False
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    if not mem_dc:
        user32.ReleaseDC(None, screen_dc)
        return False

    bits = ctypes.c_void_p()
    hbmp = gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
    if not hbmp or not bits.value:
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, screen_dc)
        return False

    old_obj = gdi32.SelectObject(mem_dc, hbmp)
    try:
        ctypes.memmove(bits.value, bgra, len(bgra))
        pt_dst = wintypes.POINT(int(x), int(y))
        sz = wintypes.SIZE(int(w), int(h))
        pt_src = wintypes.POINT(0, 0)
        blend = _BLENDFUNCTION(AC_SRC_OVER, 0, max(0, min(255, int(global_alpha))), AC_SRC_ALPHA)
        ok = bool(
            user32.UpdateLayeredWindow(
                hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )
        )
        return ok
    finally:
        gdi32.SelectObject(mem_dc, old_obj)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, screen_dc)


def _get_mono_font(size_px: int):
    key = ("mono", size_px)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    fnt = None
    for name in ("segoeuib.ttf", "consolab.ttf", "arialbd.ttf"):
        p = fonts_dir / name
        if p.is_file():
            try:
                fnt = ImageFont.truetype(str(p), size_px)
                break
            except Exception:
                continue
    if fnt is None:
        fnt = _get_font(size_px, bold=True)
    _FONT_CACHE[key] = fnt
    return fnt


def render_pill_image(
    state: str,
    action_text: str,
    cancel_mode: str = "esc",
    pulse_phase: float = 0.0,
    scale: float = 1.0,
    lang: str | None = None,
) -> Image.Image:
    """
    Render a sleek, Codex / macOS-inspired matte obsidian glass status pill (2x supersampled RGBA)
    with soft ambient drop shadow, hairline 1px translucent rim, typographic hierarchy, and sculpted Esc keycap.
    state: "active" | "paused" | "resumed"
    """
    ss = 2  # supersampling for ultra-crisp anti-aliasing
    sc = max(0.85, min(2.0, float(scale)))
    eff_lang = lang or detect_ui_lang()
    is_zh = eff_lang == "zh"
    font_main = _get_font(int(round(13.5 * sc * ss)), bold=True)
    font_sub = _get_font(int(round(12.5 * sc * ss)), bold=False)
    font_key = _get_mono_font(int(round(11 * sc * ss)))

    # Codex-inspired matte obsidian surface with crisp pre-blended elements (no alpha punch-through!)
    bg_rgba = (20, 20, 23, 236)
    rim_rgba = (64, 64, 72, 240)
    inner_top_rgba = (52, 52, 58, 236)
    main_fg = (247, 247, 249, 252)
    sub_fg = (168, 168, 178, 245)
    div_rgba = (58, 58, 66, 238)
    key_bg = (39, 39, 45, 244)
    key_rim = (76, 76, 86, 245)
    key_fg = (234, 234, 240, 250)

    primary_txt = "AI 控制中" if is_zh else "AI Controlling"
    secondary_txt = ""
    keycap_txt = ""
    suffix_txt = ""

    if state == "paused":
        primary_txt = "已关闭控屏" if is_zh else "AI Control Off"
        keycap_txt = "Ctrl+Alt+R"
        suffix_txt = "开启" if is_zh else "Enable"
        dot_core = (245, 158, 11, 255)
        dot_halo = (84, 58, 20, 240)
    elif state == "resumed":
        primary_txt = "已开启控屏" if is_zh else "AI Control On"
        dot_core = (52, 211, 153, 255)
        dot_halo = (24, 68, 54, 240)
    else:
        short = (action_text or "").strip()
        if len(short) > 22:
            short = short[:21] + "…"
        secondary_txt = short
        pulse = 0.50 + 0.50 * math.sin(pulse_phase)
        # Subtle breathing luminous pearl/warm-gold dot (pre-blended halo over obsidian)
        v_core = int(round(212 + 40 * pulse))
        v_halo = int(round(46 + 24 * pulse))
        dot_core = (v_core, v_core, min(255, v_core + 4), 255)
        dot_halo = (v_halo, v_halo, v_halo + 4, 240)
        if cancel_mode == "double_esc":
            keycap_txt = "Esc ×2"
            suffix_txt = "停止" if is_zh else "Stop"
        elif cancel_mode == "esc":
            keycap_txt = "Esc"
            suffix_txt = "停止" if is_zh else "Stop"

    tmp = Image.new("RGBA", (10, 10), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)

    def _measure(txt: str, fnt) -> tuple[int, int, int]:
        if not txt:
            return 0, 0, 0
        b = td.textbbox((0, 0), txt, font=fnt)
        return b[2] - b[0], b[3] - b[1], b[1]

    pw_t, ph_t, py_off = _measure(primary_txt, font_main)
    sw_t, sh_t, sy_off = _measure(secondary_txt, font_sub)
    kw_t, kh_t, ky_off = _measure(keycap_txt, font_key)
    fw_t, fh_t, fy_off = _measure(suffix_txt, font_sub)

    pad_x = int(round(16 * sc * ss))
    dot_r = int(round(3.8 * sc * ss))
    gap_sm = int(round(8 * sc * ss))
    gap_md = int(round(11 * sc * ss))
    key_px = int(round(7 * sc * ss))
    key_h = max(kh_t + int(round(7 * sc * ss)), int(round(20 * sc * ss)))
    key_w = (kw_t + key_px * 2) if keycap_txt else 0

    content_w = dot_r * 2 + gap_sm + pw_t
    if secondary_txt:
        content_w += gap_md + 2 + gap_md + sw_t
    if keycap_txt or suffix_txt:
        content_w += gap_md + 2 + gap_md
        if keycap_txt:
            content_w += key_w
        if suffix_txt:
            content_w += (int(round(6 * sc * ss)) if keycap_txt else 0) + fw_t

    pill_w = content_w + pad_x * 2
    pill_h = max(int(round(36 * sc * ss)), max(ph_t, key_h) + int(round(14 * sc * ss)))

    # Soft ambient drop shadow padding around pill
    sh_pad_x = int(round(14 * sc * ss))
    sh_pad_top = int(round(8 * sc * ss))
    sh_pad_bot = int(round(18 * sc * ss))
    canvas_w = pill_w + sh_pad_x * 2
    canvas_h = pill_h + sh_pad_top + sh_pad_bot

    px1, py1 = sh_pad_x, sh_pad_top
    px2, py2 = px1 + pill_w - 1, py1 + pill_h - 1
    radius = pill_h // 2

    # 1. Soft multi-layer shadow
    shadow = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    dy_sh = int(round(5 * sc * ss))
    sd.rounded_rectangle([px1, py1 + dy_sh, px2, py2 + dy_sh], radius=radius, fill=(0, 0, 0, 105))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=int(round(7 * sc * ss))))

    # 2. Pill body + subtle rim
    body = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(body)
    d.rounded_rectangle(
        [px1, py1, px2, py2],
        radius=radius,
        fill=bg_rgba,
        outline=rim_rgba,
        width=max(2, int(round(1.0 * sc * ss))),
    )
    # Subtle top glass specular highlight line
    inset = max(3, int(round(2 * sc * ss)))
    d.line(
        [(px1 + radius, py1 + inset), (px2 - radius, py1 + inset)],
        fill=inner_top_rgba,
        width=max(1, int(round(0.8 * sc * ss))),
    )

    cy = py1 + pill_h // 2
    cur_x = px1 + pad_x

    # Status breathing dot
    dot_cx = cur_x + dot_r
    halo_r = int(round(dot_r * 2.15))
    d.ellipse([dot_cx - halo_r, cy - halo_r, dot_cx + halo_r, cy + halo_r], fill=dot_halo)
    d.ellipse([dot_cx - dot_r, cy - dot_r, dot_cx + dot_r, cy + dot_r], fill=dot_core)
    cur_x = dot_cx + dot_r + gap_sm

    # Primary text
    d.text((cur_x, cy - ph_t // 2 - py_off), primary_txt, font=font_main, fill=main_fg)
    cur_x += pw_t

    div_h = int(round(13 * sc * ss))
    # Optional secondary action text
    if secondary_txt:
        cur_x += gap_md
        d.line([(cur_x, cy - div_h // 2), (cur_x, cy + div_h // 2)], fill=div_rgba, width=max(1, ss))
        cur_x += 2 + gap_md
        d.text((cur_x, cy - sh_t // 2 - sy_off), secondary_txt, font=font_sub, fill=sub_fg)
        cur_x += sw_t

    # Optional sculpted keycap + suffix
    if keycap_txt or suffix_txt:
        cur_x += gap_md
        d.line([(cur_x, cy - div_h // 2), (cur_x, cy + div_h // 2)], fill=div_rgba, width=max(1, ss))
        cur_x += 2 + gap_md
        if keycap_txt:
            ky1 = cy - key_h // 2
            ky2 = ky1 + key_h
            d.rounded_rectangle(
                [cur_x, ky1, cur_x + key_w, ky2],
                radius=int(round(5 * sc * ss)),
                fill=key_bg,
                outline=key_rim,
                width=max(1, int(round(0.9 * sc * ss))),
            )
            d.text((cur_x + key_px, cy - kh_t // 2 - ky_off), keycap_txt, font=font_key, fill=key_fg)
            cur_x += key_w + int(round(6 * sc * ss))
        if suffix_txt:
            d.text((cur_x, cy - fh_t // 2 - fy_off), suffix_txt, font=font_sub, fill=sub_fg)

    out = Image.alpha_composite(shadow, body)
    return out.resize((canvas_w // ss, canvas_h // ss), Image.Resampling.LANCZOS)


def render_border_strip(
    width: int,
    height: int,
    rgba: tuple[int, int, int, int],
    edge: str = "solid",
) -> Image.Image:
    """
    Create a sleek inward-diffused screen-edge glow strip (smooth quadratic alpha falloff)
    so the border feels like a subtle ambient aura instead of a harsh flat colored bar.
    edge: 'top' | 'bottom' | 'left' | 'right' | 'solid'
    """
    w = max(1, int(width))
    h = max(1, int(height))
    r, g, b, max_a = rgba
    if edge == "solid" or (edge in ("top", "bottom") and h <= 2) or (edge in ("left", "right") and w <= 2):
        return Image.new("RGBA", (w, h), rgba)

    if edge in ("top", "bottom"):
        # Build a 1xH vertical gradient column and stretch horizontally in C (blazing fast!)
        col = Image.new("RGBA", (1, h), (0, 0, 0, 0))
        px = col.load()
        for y in range(h):
            dist = y if edge == "top" else (h - 1 - y)
            t = dist / max(1.0, float(h - 1))
            # Crisp 1-2px luminous edge + smooth soft falloff
            a = int(round(max_a * ((1.0 - t) ** 2.2)))
            if dist <= 1:
                a = min(255, int(round(max_a * 1.15)))
            px[0, y] = (r, g, b, max(0, min(255, a)))
        return col.resize((w, h), Image.Resampling.NEAREST)

    # Build Wx1 horizontal gradient row and stretch vertically in C
    row = Image.new("RGBA", (w, 1), (0, 0, 0, 0))
    px = row.load()
    for x in range(w):
        dist = x if edge == "left" else (w - 1 - x)
        t = dist / max(1.0, float(w - 1))
        a = int(round(max_a * ((1.0 - t) ** 2.2)))
        if dist <= 1:
            a = min(255, int(round(max_a * 1.15)))
        px[x, 0] = (r, g, b, max(0, min(255, a)))
    return row.resize((w, h), Image.Resampling.NEAREST)


def render_ripple_image(size: int, progress: float, color_rgb: tuple[int, int, int] = (244, 244, 246)) -> Image.Image:
    """
    Render one frame (0.0 -> 1.0) of a refined dual-contrast expanding click ripple
    (subtle dark outer halo + crisp luminous inner ring, clean on both light & dark UIs).
    """
    ss = 2
    sz = max(32, int(size))
    img = Image.new("RGBA", (sz * ss, sz * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    p = max(0.0, min(1.0, float(progress)))
    ease = 1.0 - (1.0 - p) ** 2.2
    cx = cy = (sz * ss) // 2
    max_r = (sz * ss) // 2 - 5 * ss
    r = int(round(5 * ss + ease * (max_r - 5 * ss)))
    fade = 1.0 - p
    alpha_halo = int(round(135 * fade))
    alpha_ring = int(round(230 * fade))
    alpha_fill = int(round(28 * (fade ** 1.6)))
    stroke_outer = max(3, int(round((4.2 - 1.6 * p) * ss)))
    stroke_inner = max(2, int(round((2.2 - 0.8 * p) * ss)))
    if alpha_fill > 2:
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(24, 24, 27, alpha_fill))
    if alpha_halo > 2:
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(18, 18, 22, alpha_halo), width=stroke_outer)
    if alpha_ring > 2:
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(*color_rgb, alpha_ring), width=stroke_inner)
    return img.resize((sz, sz), Image.Resampling.LANCZOS)


# ---------------------------------------------------------------------------
# Overlay + Global Hardware Hook Controller
# ---------------------------------------------------------------------------
class SafetyOverlayManager:
    """
    Thread-safe singleton managing:
      - Capture-excluded floating status pill, 4-edge glow border, and click ripples
      - Hardware-only WH_KEYBOARD_LL (Esc / double_esc / Ctrl+Alt+R) & WH_MOUSE_LL (mouse override)
      - MCP pause/cancel fence with anti-auto-resume cooldown
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._ready_event = threading.Event()

        # Configurable runtime preferences (overridable via env, preferences.json, tray, or gui_control)
        self.hud_enabled: bool = _env_bool("WINDOWS_GUI_HUD", True)
        self.border_enabled: bool = _env_bool("WINDOWS_GUI_HUD_BORDER", True)
        self.click_ripple: bool = _env_bool("WINDOWS_GUI_CLICK_RIPPLE", True)
        self.smooth_cursor: bool = _env_bool("WINDOWS_GUI_SMOOTH_CURSOR", True)
        self.restore_focus: bool = _env_bool("WINDOWS_GUI_RESTORE_FOCUS", True)
        self.cancel_mode: str = _env_str("WINDOWS_GUI_CANCEL_MODE", "esc", ("esc", "double_esc", "off"))
        self.mouse_override: bool = _env_bool("WINDOWS_GUI_MOUSE_OVERRIDE", False)
        self.mouse_override_px: int = _env_int("WINDOWS_GUI_MOUSE_OVERRIDE_PX", 180, 60, 1000)
        self.idle_hide_ms: int = _env_int("WINDOWS_GUI_IDLE_HIDE_MS", 2200, 500, 30000)
        self.session_watchdog_s: float = max(
            0.4,
            min(180.0, float(os.getenv("WINDOWS_GUI_SESSION_WATCHDOG_S", "30.0") or 30.0)),
        )
        self.cancel_window_s: float = max(
            0.0,
            min(60.0, float(os.getenv("WINDOWS_GUI_CANCEL_WINDOW_S", "6.0") or 6.0)),
        )
        self.resume_cooldown_s: float = max(
            0.0,
            min(30.0, float(os.getenv("WINDOWS_GUI_RESUME_COOLDOWN_S", "2.0") or 2.0)),
        )

        # Execution / pause / continuous task-session / focus-restore state
        self._active_ops: int = 0
        self._active_mutating_ops: int = 0
        self._current_action: str = ""
        self._task_label: str = ""
        self._task_had_activity: bool = False
        self._app_caption: str = ""
        self._preview_label: str = ""
        self._session_active: bool = False
        self._session_last_touch: float = 0.0
        self._fade_out_until: float = 0.0
        self._fade_caption: str = ""
        self._origin_hwnd: int = 0
        self._suppress_restore: bool = False
        self._focus_restored: bool = False
        self._idle_restore_timer: threading.Timer | None = None
        self._focus_restore_callback: Callable[[int], bool] | None = None
        self._last_activity_ts: float = 0.0
        self._arm_ts: float = 0.0
        self._paused: bool = False
        self._pause_reason: str | None = None
        self._paused_at_mono: float = 0.0
        self._paused_at_wall: float = 0.0
        self._pause_expires_at: float = 0.0  # >0 = auto-resetting Esc/mouse window; 0 = persistent manual pause
        self._pause_banner_until: float = 0.0
        self._resumed_banner_until: float = 0.0
        self._esc_press_times: deque[float] = deque(maxlen=4)
        self._phys_mouse_samples: deque[tuple[float, int, int]] = deque(maxlen=64)
        self._on_cancel_callbacks: list[Callable[[str], None]] = []

        # UI thread & Win32 handles (owned exclusively by _ui_thread)
        self._ui_thread: threading.Thread | None = None
        self._ui_tid: int = 0
        self._pill_hwnd: int = 0
        self._border_hwnds: list[int] = []
        self._ripple_hwnd: int = 0
        self._kbd_hook: Any = None
        self._mouse_hook: Any = None
        self._wndproc_ref: Any = None
        self._kbd_proc_ref: Any = None
        self._mouse_proc_ref: Any = None
        self._hooks_armed: bool = False
        self._hud_visible: bool = False
        self._last_pill_sig: tuple[Any, ...] | None = None
        self._pulse_phase: float = 0.0
        self._ripple_queue: deque[tuple[int, int, tuple[int, int, int]]] = deque(maxlen=12)
        self._active_ripple: dict[str, Any] | None = None
        self._preview_until: float = 0.0
        self._capture_excluded: bool = False
        self._class_registered: bool = False
        self._class_name: str = f"AgyWinGuiOverlay_{os.getpid()}_{id(self):x}"
        self._shutdown_requested: bool = False

        self._load_preferences()

    def _load_preferences(self) -> None:
        """Load persisted user preferences (respecting explicit env var overrides)."""
        try:
            p = preferences_path()
            if not p.is_file():
                return
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
        except Exception:
            return
        env_map = {
            "hud_enabled": "WINDOWS_GUI_HUD",
            "border_enabled": "WINDOWS_GUI_HUD_BORDER",
            "click_ripple": "WINDOWS_GUI_CLICK_RIPPLE",
            "smooth_cursor": "WINDOWS_GUI_SMOOTH_CURSOR",
            "restore_focus": "WINDOWS_GUI_RESTORE_FOCUS",
            "cancel_mode": "WINDOWS_GUI_CANCEL_MODE",
            "mouse_override": "WINDOWS_GUI_MOUSE_OVERRIDE",
            "mouse_override_px": "WINDOWS_GUI_MOUSE_OVERRIDE_PX",
            "idle_hide_ms": "WINDOWS_GUI_IDLE_HIDE_MS",
            "session_watchdog_s": "WINDOWS_GUI_SESSION_WATCHDOG_S",
            "cancel_window_s": "WINDOWS_GUI_CANCEL_WINDOW_S",
            "resume_cooldown_s": "WINDOWS_GUI_RESUME_COOLDOWN_S",
        }
        with self._lock:
            for key, env_name in env_map.items():
                if env_name in os.environ or key not in data:
                    continue
                val = data[key]
                try:
                    if key in ("hud_enabled", "border_enabled", "click_ripple", "smooth_cursor", "restore_focus", "mouse_override"):
                        setattr(self, key, bool(val))
                    elif key == "cancel_mode" and str(val).strip().lower() in ("esc", "double_esc", "off"):
                        self.cancel_mode = str(val).strip().lower()
                    elif key == "mouse_override_px":
                        self.mouse_override_px = max(60, min(1000, int(val)))
                    elif key == "idle_hide_ms":
                        self.idle_hide_ms = max(500, min(30000, int(val)))
                    elif key == "session_watchdog_s":
                        self.session_watchdog_s = max(0.4, min(180.0, float(val)))
                    elif key == "cancel_window_s":
                        self.cancel_window_s = max(0.0, min(60.0, float(val)))
                    elif key == "resume_cooldown_s":
                        self.resume_cooldown_s = max(0.0, min(30.0, float(val)))
                except (TypeError, ValueError):
                    continue

    def _save_preferences(self) -> None:
        with self._lock:
            payload = {
                "hud_enabled": self.hud_enabled,
                "border_enabled": self.border_enabled,
                "click_ripple": self.click_ripple,
                "smooth_cursor": self.smooth_cursor,
                "restore_focus": self.restore_focus,
                "cancel_mode": self.cancel_mode,
                "mouse_override": self.mouse_override,
                "mouse_override_px": self.mouse_override_px,
                "idle_hide_ms": self.idle_hide_ms,
                "session_watchdog_s": self.session_watchdog_s,
                "cancel_window_s": self.cancel_window_s,
                "resume_cooldown_s": self.resume_cooldown_s,
            }
        try:
            p = preferences_path()
            p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Public Configuration & Status API
    # ------------------------------------------------------------------
    def register_on_cancel(self, cb: Callable[[str], None]) -> None:
        with self._lock:
            if cb not in self._on_cancel_callbacks:
                self._on_cancel_callbacks.append(cb)

    def register_focus_restorer(self, cb: Callable[[int], bool] | None) -> None:
        with self._lock:
            self._focus_restore_callback = cb

    def is_smooth_cursor(self) -> bool:
        return bool(self.smooth_cursor)

    def is_restore_focus(self) -> bool:
        return bool(self.restore_focus)

    def set_task(self, task: str | None) -> dict[str, Any]:
        """Set or clear the calm macro task title displayed on the floating HUD pill."""
        cleaned = (task or "").strip()
        if len(cleaned) > 32:
            cleaned = cleaned[:31] + "…"
        with self._lock:
            self._task_label = cleaned
            self._task_had_activity = False
            self._last_pill_sig = None
        self._notify_ui()
        return self.status()

    def current_task(self) -> str | None:
        with self._lock:
            return self._task_label or self._app_caption or None

    def set_app_hint(self, app_name: str | None = None, window_title: str | None = None) -> None:
        """Set a calm fallback app caption (used only when no explicit macro task title is set)."""
        lbl = friendly_app_label(app_name=app_name, window_title=window_title)
        if not lbl:
            return
        changed = False
        with self._lock:
            if lbl != self._app_caption:
                self._app_caption = lbl
                if not self._task_label:
                    self._last_pill_sig = None
                    changed = True
        if changed:
            self._notify_ui()

    def suppress_origin_focus_restore(self) -> None:
        with self._lock:
            self._suppress_restore = True

    def _is_own_overlay_hwnd(self, hwnd: int) -> bool:
        if not hwnd:
            return False
        return hwnd == self._pill_hwnd or hwnd == self._ripple_hwnd or hwnd in self._border_hwnds

    def _dispatch_focus_restore(self, target_hwnd: int, *, sync: bool = False) -> bool:
        if not target_hwnd:
            return False
        try:
            if not user32.IsWindow(target_hwnd) or not user32.IsWindowVisible(target_hwnd):
                return False
            if user32.IsIconic(target_hwnd):
                return False
            if int(user32.GetForegroundWindow() or 0) == target_hwnd:
                return False
        except Exception:
            return False
        cb = self._focus_restore_callback
        if cb is None:
            return False
        if sync:
            try:
                return bool(cb(target_hwnd))
            except Exception:
                return False

        def _worker():
            try:
                cb(target_hwnd)
            except Exception:
                pass

        threading.Thread(target=_worker, name="win-gui-focus-restore", daemon=True).start()
        return True

    def restore_origin_focus_now(self) -> bool:
        """Immediately restore focus to the pre-automation foreground window (if eligible and not cancelled)."""
        with self._lock:
            if self._paused or self._cancel_event.is_set() or self._suppress_restore:
                return False
            target = self._origin_hwnd
            if not target or self._focus_restored:
                return False
            self._focus_restored = True
            self._origin_hwnd = 0
            self._suppress_restore = False
        return self._dispatch_focus_restore(target, sync=True)

    def _maybe_finish_idle_burst_locked(self, now: float, *, paused: bool) -> int:
        """
        Called once a burst/session transitions to fully idle (active_ops == 0, grace/watchdog elapsed, not in preview).
        Clears burst task/app caption and returns origin HWND to restore focus to (or 0 if none/suppressed).
        """
        self._session_active = False
        self._session_last_touch = 0.0
        if self._task_had_activity:
            self._task_label = ""
            self._task_had_activity = False
        self._app_caption = ""
        target = 0
        if (
            self.restore_focus
            and not paused
            and not self._cancel_event.is_set()
            and not self._suppress_restore
            and self._origin_hwnd
            and not self._focus_restored
        ):
            target = self._origin_hwnd
            self._focus_restored = True
        self._origin_hwnd = 0
        self._suppress_restore = False
        return target

    def is_session_active(self) -> bool:
        with self._lock:
            return self._session_active

    def start_task(
        self,
        task: str | None = None,
        *,
        app_hint: str | None = None,
        suppress_focus_restore: bool = False,
    ) -> dict[str, Any]:
        """
        Begin a continuous multi-turn Task Session so the HUD pill, edge aura, Esc hook,
        and pre-automation origin window stay rock-steady across LLM thinking pauses until
        `end_task()` is called (auto-protected by `session_watchdog_s` safety timeout).
        """
        self.check_cancelled()
        started_ui = self._ensure_ui_started()
        with self._lock:
            now = time.monotonic()
            self._clear_expired_pause_locked(now)
            if self._paused or self._cancel_event.is_set():
                raise UserCancelledError(self._build_cancel_payload())
            was_inactive = (not self._session_active) and (self._active_ops == 0)
            if was_inactive:
                self._arm_ts = now
                self._esc_press_times.clear()
                self._phys_mouse_samples.clear()
                if not self._origin_hwnd and not self._suppress_restore:
                    try:
                        fg = int(user32.GetForegroundWindow() or 0)
                    except Exception:
                        fg = 0
                    if fg and not self._is_own_overlay_hwnd(fg):
                        self._origin_hwnd = fg
                        self._focus_restored = False
                self._suppress_restore = bool(suppress_focus_restore)
            elif suppress_focus_restore:
                self._suppress_restore = True
            self._session_active = True
            self._session_last_touch = now
            self._last_activity_ts = now
            self._fade_out_until = 0.0
            self._fade_caption = ""
            self._resumed_banner_until = 0.0
            if task is not None:
                cleaned = str(task).strip()
                if cleaned:
                    if len(cleaned) > 32:
                        cleaned = cleaned[:31] + "…"
                    self._task_label = cleaned
                    self._task_had_activity = True
            if app_hint:
                cleaned_app = str(app_hint).strip()
                if cleaned_app:
                    self._app_caption = cleaned_app[:24]
            self._last_pill_sig = None
        if started_ui:
            self._notify_ui()
        else:
            self._schedule_idle_restore_fallback()
        return self.status()

    def heartbeat(self) -> None:
        """
        Keep an already-active Task Session / HUD alive during read-only observe steps
        (e.g. gui_screenshot / gui_find / gui_ocr_find). Never pops up HUD when idle.
        """
        with self._lock:
            if not (self._session_active or self._hud_visible or self._active_ops > 0):
                return
            now = time.monotonic()
            self._last_activity_ts = now
            if self._session_active:
                self._session_last_touch = now

    def end_task(self, *, restore_focus: bool | None = None) -> dict[str, Any]:
        """
        End the active Task Session immediately: smoothly fade out the HUD (~350ms),
        unhook Esc once hidden, and restore focus to the user's pre-task window if eligible.
        """
        target_hwnd = 0
        with self._lock:
            now = time.monotonic()
            was_active = self._session_active
            if self._idle_restore_timer is not None:
                try:
                    self._idle_restore_timer.cancel()
                except Exception:
                    pass
                self._idle_restore_timer = None
            prev_caption = self._task_label or self._app_caption or ""
            self._session_active = False
            self._session_last_touch = 0.0
            if restore_focus is False:
                self._suppress_restore = True
            want_restore = self.restore_focus if restore_focus is None else bool(restore_focus)
            if (
                want_restore
                and not self._paused
                and not self._cancel_event.is_set()
                and not self._suppress_restore
                and self._origin_hwnd
                and not self._focus_restored
            ):
                target_hwnd = self._origin_hwnd
                self._focus_restored = True
            self._origin_hwnd = 0
            self._suppress_restore = False
            self._task_label = ""
            self._task_had_activity = False
            self._app_caption = ""
            self._last_activity_ts = 0.0
            if self._hud_visible and not self._paused:
                self._fade_caption = prev_caption
                self._fade_out_until = now + 0.35
            else:
                self._fade_caption = ""
                self._fade_out_until = 0.0
            self._last_pill_sig = None

        self._notify_ui()
        restored = self._dispatch_focus_restore(target_hwnd, sync=True) if target_hwnd else False
        return {"ok": True, "session_ended": was_active, "focus_restored": restored, **self.status()}

    def _schedule_idle_restore_fallback(self) -> None:
        """Fallback timer for auto focus restore / watchdog when the Win32 HUD UI thread is disabled."""
        with self._lock:
            if self._idle_restore_timer is not None:
                try:
                    self._idle_restore_timer.cancel()
                except Exception:
                    pass
                self._idle_restore_timer = None
            need_watchdog = self._session_active
            need_restore = self.restore_focus and bool(self._origin_hwnd) and (not self._suppress_restore)
            if not (need_watchdog or need_restore):
                return
            if need_watchdog:
                delay_s = max(0.05, self.session_watchdog_s + 0.05)
            else:
                delay_s = max(0.05, (self.idle_hide_ms + 80) / 1000.0)
            t = threading.Timer(delay_s, self._on_idle_restore_fallback)
            t.daemon = True
            self._idle_restore_timer = t
            t.start()

    def _on_idle_restore_fallback(self) -> None:
        target = 0
        reschedule = False
        now = time.monotonic()
        with self._lock:
            self._idle_restore_timer = None
            if self._active_ops > 0 or now < self._preview_until:
                return
            if self._session_active:
                if (now - self._session_last_touch) < self.session_watchdog_s:
                    reschedule = True
                else:
                    target = self._maybe_finish_idle_burst_locked(now, paused=self._paused)
            else:
                if self._last_activity_ts > 0.0 and (now - self._last_activity_ts) * 1000.0 < self.idle_hide_ms:
                    reschedule = True
                else:
                    target = self._maybe_finish_idle_burst_locked(now, paused=self._paused)
        if reschedule:
            self._schedule_idle_restore_fallback()
        elif target:
            self._dispatch_focus_restore(target, sync=False)

    def configure(
        self,
        *,
        hud_enabled: bool | None = None,
        border_enabled: bool | None = None,
        click_ripple: bool | None = None,
        smooth_cursor: bool | None = None,
        restore_focus: bool | None = None,
        cancel_mode: str | None = None,
        mouse_override: bool | None = None,
        mouse_override_px: int | None = None,
        idle_hide_ms: int | None = None,
        session_watchdog_s: float | None = None,
        cancel_window_s: float | None = None,
        resume_cooldown_s: float | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            if hud_enabled is not None:
                self.hud_enabled = bool(hud_enabled)
            if border_enabled is not None:
                self.border_enabled = bool(border_enabled)
            if click_ripple is not None:
                self.click_ripple = bool(click_ripple)
            if smooth_cursor is not None:
                self.smooth_cursor = bool(smooth_cursor)
            if restore_focus is not None:
                self.restore_focus = bool(restore_focus)
            if cancel_mode is not None:
                cm = str(cancel_mode).strip().lower()
                if cm not in ("esc", "double_esc", "off"):
                    raise ValueError("cancel_mode must be 'esc', 'double_esc', or 'off'.")
                self.cancel_mode = cm
            if mouse_override is not None:
                self.mouse_override = bool(mouse_override)
            if mouse_override_px is not None:
                self.mouse_override_px = max(60, min(1000, int(mouse_override_px)))
            if idle_hide_ms is not None:
                self.idle_hide_ms = max(500, min(30000, int(idle_hide_ms)))
            if session_watchdog_s is not None:
                self.session_watchdog_s = max(0.4, min(180.0, float(session_watchdog_s)))
            if cancel_window_s is not None:
                self.cancel_window_s = max(0.0, min(60.0, float(cancel_window_s)))
            if resume_cooldown_s is not None:
                self.resume_cooldown_s = max(0.0, min(30.0, float(resume_cooldown_s)))
            self._last_pill_sig = None
        if persist:
            self._save_preferences()
        self._notify_ui()
        return self.status()

    def _clear_expired_pause_locked(self, now: float | None = None) -> bool:
        """Auto-reset transient Esc/mouse cancel windows once `cancel_window_s` elapses."""
        if not self._paused:
            return False
        if self._pause_expires_at <= 0.0:
            return False  # Explicit manual pause stays locked until resumed
        t = time.monotonic() if now is None else now
        if t >= self._pause_expires_at:
            self._paused = False
            self._pause_reason = None
            self._paused_at_mono = 0.0
            self._pause_expires_at = 0.0
            self._pause_banner_until = 0.0
            self._esc_press_times.clear()
            self._phys_mouse_samples.clear()
            self._cancel_event.clear()
            self._last_pill_sig = None
            return True
        return False

    def status(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            self._clear_expired_pause_locked(now)
            paused_ago = round(now - self._paused_at_mono, 2) if self._paused and self._paused_at_mono > 0 else None
            expires_in = (
                round(max(0.0, self._pause_expires_at - now), 2)
                if self._paused and self._pause_expires_at > 0.0
                else None
            )
            cooldown_rem = (
                round(max(0.0, self.resume_cooldown_s - (now - self._paused_at_mono)), 2)
                if self._paused and self._paused_at_mono > 0
                else 0.0
            )
            return {
                "ok": True,
                "paused": self._paused,
                "pause_reason": self._pause_reason,
                "paused_seconds_ago": paused_ago,
                "pause_expires_in_s": expires_in,
                "resume_cooldown_remaining_s": cooldown_rem,
                "active_operations": self._active_ops,
                "session_active": self._session_active,
                "session_watchdog_s": self.session_watchdog_s,
                "task": self._task_label or self._app_caption or None,
                "task_explicit": self._task_label or None,
                "current_action": self._current_action or None,
                "hud_enabled": self.hud_enabled,
                "border_enabled": self.border_enabled,
                "click_ripple": self.click_ripple,
                "smooth_cursor": self.smooth_cursor,
                "restore_focus": self.restore_focus,
                "cancel_mode": self.cancel_mode,
                "mouse_override": self.mouse_override,
                "mouse_override_px": self.mouse_override_px,
                "idle_hide_ms": self.idle_hide_ms,
                "cancel_window_s": self.cancel_window_s,
                "resume_cooldown_s": self.resume_cooldown_s,
                "capture_excluded": self._capture_excluded,
                "hooks_armed": self._hooks_armed,
                "hud_visible": self._hud_visible,
                "ui_thread_alive": bool(self._ui_thread and self._ui_thread.is_alive()),
                "ui_lang": detect_ui_lang(),
                "preferences_path": str(preferences_path()),
            }

    # ------------------------------------------------------------------
    # Pause / Cancel / Resume Fence Logic
    # ------------------------------------------------------------------
    def _build_cancel_payload(self, reason: str | None = None) -> dict[str, Any]:
        r = reason or self._pause_reason or "esc"
        if r == "mouse_override":
            code = "USER_CANCELLED_MOUSE"
            human = "用户大幅移动了物理鼠标，已主动接管桌面控制。"
            en = "User moved the physical mouse to take over desktop control."
        elif r == "manual_pause":
            code = "USER_PAUSED"
            human = "桌面自动化已处于暂停状态。"
            en = "Desktop automation is currently paused."
        else:
            code = "USER_CANCELLED_ESC"
            human = "用户按下了物理 Esc 键，已立即取消桌面控制。"
            en = "User physically pressed Escape to cancel desktop control."
        return {
            "ok": False,
            "error_code": code,
            "user_interrupted": True,
            "paused": True,
            "do_not_retry": True,
            "reason": r,
            "error": f"{en} STOP all GUI actions immediately, do NOT retry, and ask the user how to proceed.",
            "message": f"{human} 请立即停止一切 GUI 操作，不要重试，向用户确认下一步指示。",
        }

    def trigger_cancel(self, reason: str = "esc", *, release_inputs: bool = True) -> dict[str, Any]:
        """
        Trigger immediate emergency stop.
        - Physical 'esc' / 'mouse_override': aborts active ops and guards against same-turn parallel/retry
          calls for `cancel_window_s` (default 6s), then automatically resets so future tasks run smoothly.
        - Explicit 'manual_pause': persists until resumed via gui_control(action='resume') or Ctrl+Alt+R.
        """
        callbacks: list[Callable[[str], None]] = []
        with self._lock:
            now = time.monotonic()
            is_manual = reason == "manual_pause"
            self._paused = True
            self._pause_reason = reason
            self._paused_at_mono = now
            self._paused_at_wall = time.time()
            self._pause_expires_at = 0.0 if is_manual else (now + self.cancel_window_s)
            # Codex-style instant dismiss on physical Esc/mouse cancel (no lingering amber banner)
            self._pause_banner_until = (now + 2.4) if is_manual else 0.0
            self._resumed_banner_until = 0.0
            # Terminate any active multi-turn session & never yank focus back after user takeover
            self._session_active = False
            self._session_last_touch = 0.0
            self._fade_out_until = 0.0
            self._fade_caption = ""
            self._task_label = ""
            self._task_had_activity = False
            self._app_caption = ""
            self._origin_hwnd = 0
            self._suppress_restore = True
            self._cancel_event.set()
            self._last_pill_sig = None
            callbacks = list(self._on_cancel_callbacks)
            payload = self._build_cancel_payload(reason)
            if not is_manual:
                payload["auto_reset_s"] = round(self.cancel_window_s, 2)

        # Release any stuck keys/mouse buttons off the hook thread
        if release_inputs:
            threading.Thread(target=self._cleanup_after_cancel, args=(reason, callbacks), daemon=True).start()
        elif callbacks:
            for cb in callbacks:
                try:
                    cb(reason)
                except Exception:
                    pass
        self._notify_ui()
        return payload

    def _cleanup_after_cancel(self, reason: str, callbacks: list[Callable[[str], None]]) -> None:
        try:
            win32_input.release_all_inputs()
        except Exception:
            pass
        for cb in callbacks:
            try:
                cb(reason)
            except Exception:
                pass

    def resume(self, *, by_user_hotkey: bool = False, force: bool = False) -> dict[str, Any]:
        """
        Clear the user-pause fence.
        Enforces `resume_cooldown_s` when called programmatically right after physical cancellation
        so a model cannot auto-resume in the exact same turn without waiting for user input.
        """
        with self._lock:
            self._clear_expired_pause_locked()
            if not self._paused:
                return {"ok": True, "resumed": False, "already_active": True, **self.status()}
            now = time.monotonic()
            elapsed = now - self._paused_at_mono
            if (
                not by_user_hotkey
                and not force
                and self._pause_reason in ("esc", "mouse_override")
                and elapsed < self.resume_cooldown_s
            ):
                rem = round(self.resume_cooldown_s - elapsed, 2)
                return {
                    "ok": False,
                    "error_code": "RESUME_COOLDOWN_ACTIVE",
                    "paused": True,
                    "do_not_retry": True,
                    "cooldown_remaining_s": rem,
                    "error": (
                        f"Cannot auto-resume {elapsed:.2f}s after physical user cancellation ({self._pause_reason}). "
                        "Stop and wait for the user's next instruction before calling gui_control(action='resume')."
                    ),
                }
            self._paused = False
            self._pause_reason = None
            self._paused_at_mono = 0.0
            self._pause_expires_at = 0.0
            self._pause_banner_until = 0.0
            self._resumed_banner_until = now + 1.6
            self._arm_ts = now
            self._esc_press_times.clear()
            self._phys_mouse_samples.clear()
            self._cancel_event.clear()
            self._last_pill_sig = None
        self._notify_ui()
        return {"ok": True, "resumed": True, "by_user_hotkey": by_user_hotkey, **self.status()}

    def is_paused(self) -> bool:
        with self._lock:
            self._clear_expired_pause_locked()
            return self._paused

    def is_cancelled(self) -> bool:
        with self._lock:
            self._clear_expired_pause_locked()
            return self._cancel_event.is_set()

    def check_cancelled(self) -> None:
        """Raise UserCancelledError immediately if user paused or within active Esc cancel window."""
        with self._lock:
            self._clear_expired_pause_locked()
            if self._paused or self._cancel_event.is_set():
                raise UserCancelledError(self._build_cancel_payload())

    def interruptible_sleep(self, seconds: float) -> None:
        """Sleep up to `seconds`, waking up in <1 ms if the user triggers Esc/mouse cancel."""
        dur = max(0.0, float(seconds))
        if dur <= 0.0:
            self.check_cancelled()
            return
        if self._cancel_event.wait(timeout=dur):
            self.check_cancelled()
        self.check_cancelled()

    # ------------------------------------------------------------------
    # Operation Scope & Visual Feedback
    # ------------------------------------------------------------------
    def _ensure_ui_started(self) -> bool:
        with self._lock:
            if self._shutdown_requested:
                return False
            if self._ui_thread is not None and self._ui_thread.is_alive():
                return True
            if not (self.hud_enabled or self.cancel_mode != "off" or self.mouse_override or self.click_ripple):
                return False
            self._ready_event.clear()
            t = threading.Thread(target=self._ui_loop, name="win-gui-safety-overlay", daemon=True)
            self._ui_thread = t
            t.start()
        return self._ready_event.wait(timeout=2.0)

    def _notify_ui(self) -> None:
        tid = self._ui_tid
        if tid:
            try:
                user32.PostThreadMessageW(tid, WM_APP_SYNC, 0, 0)
            except Exception:
                pass

    @contextmanager
    def operation(
        self,
        label: str = "",
        *,
        mutating: bool = True,
        show_hud: bool = True,
        task: str | None = None,
        app_hint: str | None = None,
        suppress_focus_restore: bool = False,
        keep_session: bool = False,
    ):
        """
        Context manager wrapping GUI tool calls:
          - Rejects immediately if paused by user (when mutating=True)
          - Starts HUD + arms physical Esc/mouse hooks while active
          - Displays calm macro task title or friendly app caption (never per-step micro flicker)
          - Supports continuous multi-turn Task Sessions (`keep_session=True` / `start_task` -> `end_task`)
          - Remembers pre-automation foreground HWND and auto-restores focus on idle / task end
        """
        if mutating:
            self.check_cancelled()

        started_ui = False
        if show_hud or (mutating and (self.cancel_mode != "off" or self.mouse_override)):
            started_ui = self._ensure_ui_started()

        with self._lock:
            now = time.monotonic()
            self._clear_expired_pause_locked(now)
            if mutating and (self._paused or self._cancel_event.is_set()):
                raise UserCancelledError(self._build_cancel_payload())
            was_idle = (not self._session_active) and (self._active_ops == 0) and (
                self._last_activity_ts <= 0.0 or (now - self._last_activity_ts) * 1000.0 > self.idle_hide_ms
            )
            self._active_ops += 1
            if mutating:
                self._active_mutating_ops += 1
            if was_idle:
                # Fresh arm timestamp prevents any prior Esc keypress from firing (Codex #60301 fix)
                self._arm_ts = now
                self._esc_press_times.clear()
                self._phys_mouse_samples.clear()
                if self._task_had_activity:
                    self._task_label = ""
                    self._task_had_activity = False
                self._app_caption = ""
                if self._idle_restore_timer is not None:
                    try:
                        self._idle_restore_timer.cancel()
                    except Exception:
                        pass
                    self._idle_restore_timer = None
            if mutating and (was_idle or (self._active_mutating_ops == 1 and not self._origin_hwnd and not self._suppress_restore)):
                try:
                    fg = int(user32.GetForegroundWindow() or 0)
                except Exception:
                    fg = 0
                if fg and not self._is_own_overlay_hwnd(fg):
                    self._origin_hwnd = fg
                    self._focus_restored = False
                self._suppress_restore = bool(suppress_focus_restore)
            elif suppress_focus_restore and not self._session_active:
                self._suppress_restore = True

            if mutating and keep_session:
                self._session_active = True
            if self._session_active:
                self._session_last_touch = now
            self._fade_out_until = 0.0
            self._fade_caption = ""

            if task is not None:
                cleaned_task = str(task).strip()
                if cleaned_task:
                    if len(cleaned_task) > 32:
                        cleaned_task = cleaned_task[:31] + "…"
                    self._task_label = cleaned_task
            if self._task_label:
                self._task_had_activity = True
            if app_hint:
                cleaned_app = str(app_hint).strip()
                if cleaned_app:
                    self._app_caption = cleaned_app[:24]
            if label and self._active_ops == 1:
                self._current_action = str(label)
            self._resumed_banner_until = 0.0
            self._last_activity_ts = now
            self._last_pill_sig = None

        if started_ui:
            self._notify_ui()
        try:
            yield
        finally:
            need_fallback_timer = False
            with self._lock:
                self._active_ops = max(0, self._active_ops - 1)
                if mutating:
                    self._active_mutating_ops = max(0, self._active_mutating_ops - 1)
                now_end = time.monotonic()
                self._last_activity_ts = now_end
                if self._session_active:
                    self._session_last_touch = now_end
                if self._active_ops == 0 and not started_ui and (
                    self._session_active or (self.restore_focus and self._origin_hwnd and not self._suppress_restore)
                ):
                    need_fallback_timer = True
            if started_ui:
                self._notify_ui()
            elif need_fallback_timer:
                self._schedule_idle_restore_fallback()

    def update_action(self, label: str) -> None:
        """Record diagnostic current action string without flickering the calm macro HUD pill."""
        with self._lock:
            self._current_action = str(label)
            self._last_activity_ts = time.monotonic()

    def show_click_ripple(self, x: int, y: int, button: str = "left") -> None:
        """Trigger a capture-excluded expanding click ripple at physical screen coordinates (x, y)."""
        if not self.click_ripple:
            return
        if not self._ensure_ui_started():
            return
        color = (244, 244, 246)  # crisp neutral white/graphite for left click
        b = str(button or "left").lower()
        if b == "right":
            color = (216, 180, 254)  # soft lavender for right-click
        elif b == "middle":
            color = (110, 231, 183)  # soft mint for middle
        elif b in ("x1", "x2"):
            color = (253, 211, 77)   # soft gold for side buttons
        with self._lock:
            self._ripple_queue.append((int(x), int(y), color))
            self._last_activity_ts = time.monotonic()
        tid = self._ui_tid
        if tid:
            try:
                user32.PostThreadMessageW(tid, WM_APP_RIPPLE, 0, 0)
            except Exception:
                pass

    def preview_hud(
        self,
        label: str | None = None,
        duration_ms: int = 1600,
        ripple_xy: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Briefly display the capture-excluded HUD pill, border, and optional click ripple for live verification."""
        ok = self._ensure_ui_started()
        if not ok:
            return {"ok": False, "error": "Overlay UI thread could not start (non-interactive desktop or disabled)."}
        dur = max(300, min(8000, int(duration_ms)))
        eff_label = (str(label).strip() if label is not None else "") or default_preview_label()
        with self._lock:
            now = time.monotonic()
            self._current_action = eff_label
            self._preview_label = eff_label
            self._arm_ts = now
            self._resumed_banner_until = 0.0
            self._preview_until = now + (dur / 1000.0)
            self._last_activity_ts = now
            self._last_pill_sig = None
        self._notify_ui()
        if ripple_xy is not None:
            self.show_click_ripple(ripple_xy[0], ripple_xy[1])
        return {"ok": True, "preview_ms": dur, **self.status()}

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown_requested = True
            tid = self._ui_tid
            if self._idle_restore_timer is not None:
                try:
                    self._idle_restore_timer.cancel()
                except Exception:
                    pass
                self._idle_restore_timer = None
        if tid:
            try:
                user32.PostThreadMessageW(tid, WM_APP_SHUTDOWN, 0, 0)
            except Exception:
                pass
        t = self._ui_thread
        if t and t.is_alive():
            t.join(timeout=1.5)
        with self._lock:
            self._ui_thread = None
            self._ui_tid = 0
            self._hooks_armed = False
            self._hud_visible = False
            self._shutdown_requested = False

    # ------------------------------------------------------------------
    # Win32 UI Thread Implementation (Windows + Low-Level Hooks)
    # ------------------------------------------------------------------
    def _create_overlay_hwnd(self, title: str) -> int:
        ex_style = WS_EX_TOPMOST | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_NOACTIVATE
        hinst = kernel32.GetModuleHandleW(None)
        hwnd = user32.CreateWindowExW(
            ex_style,
            self._class_name,
            title,
            WS_POPUP,
            0, 0, 1, 1,
            None, None, hinst, None,
        )
        if hwnd:
            excluded = bool(user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
            if excluded:
                self._capture_excluded = True
        return int(hwnd or 0)

    def _on_kbd_hook(self, nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0 and lParam and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
            try:
                kb = ctypes.cast(lParam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                injected = bool(kb.flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED))
                if not injected:
                    vk = int(kb.vkCode)
                    now = time.monotonic()
                    with self._lock:
                        self._clear_expired_pause_locked(now)
                    # Ctrl + Alt + R physical hotkey to resume from pause
                    if vk == VK_R and self._paused:
                        ctrl_down = bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
                        alt_down = bool(user32.GetAsyncKeyState(VK_MENU) & 0x8000)
                        if ctrl_down and alt_down:
                            self.resume(by_user_hotkey=True)
                    elif vk == VK_ESCAPE and not self._paused and self.cancel_mode != "off":
                        # Strict arm_ts check prevents stale/ghost Esc cancellation (Codex #60301)
                        should_watch = (
                            self._active_ops > 0
                            or self._session_active
                            or ((now - self._last_activity_ts) * 1000.0 <= self.idle_hide_ms)
                            or now < self._preview_until
                        )
                        if should_watch and now >= self._arm_ts:
                            if self.cancel_mode == "esc":
                                self.trigger_cancel("esc")
                            elif self.cancel_mode == "double_esc":
                                self._esc_press_times.append(now)
                                if len(self._esc_press_times) >= 2 and (
                                    self._esc_press_times[-1] - self._esc_press_times[-2] <= 0.60
                                ):
                                    self._esc_press_times.clear()
                                    self.trigger_cancel("esc")
            except Exception:
                pass
        return user32.CallNextHookEx(self._kbd_hook, nCode, wParam, lParam)

    def _on_mouse_hook(self, nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0 and lParam and wParam == WM_MOUSEMOVE:
            try:
                if self.mouse_override and not self._paused and self._active_mutating_ops > 0:
                    ms = ctypes.cast(lParam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                    injected = bool(ms.flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED))
                    if not injected:
                        now = time.monotonic()
                        if now >= self._arm_ts:
                            px, py = int(ms.pt.x), int(ms.pt.y)
                            self._phys_mouse_samples.append((now, px, py))
                            # Prune samples older than 500ms
                            while self._phys_mouse_samples and (now - self._phys_mouse_samples[0][0] > 0.50):
                                self._phys_mouse_samples.popleft()
                            if len(self._phys_mouse_samples) >= 2:
                                _, x0, y0 = self._phys_mouse_samples[0]
                                if math.hypot(px - x0, py - y0) >= self.mouse_override_px:
                                    self._phys_mouse_samples.clear()
                                    self.trigger_cancel("mouse_override")
            except Exception:
                pass
        return user32.CallNextHookEx(self._mouse_hook, nCode, wParam, lParam)

    def _sync_hooks(self, want_kbd: bool, want_mouse: bool) -> None:
        # Install/uninstall keyboard hook on demand so zero idle hook cost exists
        if want_kbd and not self._kbd_hook:
            self._kbd_proc_ref = HOOKPROC(self._on_kbd_hook)
            self._kbd_hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kbd_proc_ref, None, 0)
        elif not want_kbd and self._kbd_hook:
            user32.UnhookWindowsHookEx(self._kbd_hook)
            self._kbd_hook = None
            self._kbd_proc_ref = None

        if want_mouse and not self._mouse_hook:
            self._mouse_proc_ref = HOOKPROC(self._on_mouse_hook)
            self._mouse_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc_ref, None, 0)
        elif not want_mouse and self._mouse_hook:
            user32.UnhookWindowsHookEx(self._mouse_hook)
            self._mouse_hook = None
            self._mouse_proc_ref = None

        self._hooks_armed = bool(self._kbd_hook or self._mouse_hook)

    def _get_primary_monitor_rect(self) -> tuple[int, int, int, int, float]:
        try:
            mons = vision_tools.list_monitors()
            for m in mons:
                if m.get("is_primary"):
                    x, y, w, h = m["bounds"]
                    return int(x), int(y), int(w), int(h), max(1.0, min(2.0, w / 1920.0))
            if mons:
                x, y, w, h = mons[0]["bounds"]
                return int(x), int(y), int(w), int(h), max(1.0, min(2.0, w / 1920.0))
        except Exception:
            pass
        return 0, 0, 1920, 1080, 1.0

    def _show_topmost_noactivate(self, hwnd: int) -> None:
        if hwnd:
            user32.SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
            )

    def _hide_hud_windows(self) -> None:
        if self._pill_hwnd:
            user32.ShowWindow(self._pill_hwnd, SW_HIDE)
        for bh in self._border_hwnds:
            if bh:
                user32.ShowWindow(bh, SW_HIDE)
        self._hud_visible = False
        self._last_pill_sig = None

    def _update_visuals_tick(self) -> bool:
        """
        Sync HUD pill, 4-edge glow border, click ripples, and low-level hooks.
        Returns True if the 30fps timer should stay running, False if completely idle.
        """
        now = time.monotonic()
        restore_hwnd = 0
        with self._lock:
            self._clear_expired_pause_locked(now)
            active_ops = self._active_ops
            mutating_ops = self._active_mutating_ops
            paused = self._paused
            pause_reason = self._pause_reason
            pause_expires_at = self._pause_expires_at
            pause_until = self._pause_banner_until
            resumed_until = self._resumed_banner_until
            preview_until = self._preview_until
            fade_until = self._fade_out_until
            last_act = self._last_activity_ts
            idle_ms = self.idle_hide_ms
            in_preview = now < preview_until

            # Watchdog safety guard: auto-expire orphaned multi-turn session after session_watchdog_s of total silence
            if self._session_active and active_ops == 0 and (now - self._session_last_touch) >= self.session_watchdog_s:
                self._session_active = False
                self._session_last_touch = 0.0
                self._last_activity_ts = 0.0
                last_act = 0.0

            session_active = self._session_active
            within_grace = (not session_active) and (last_act > 0.0) and ((now - last_act) * 1000.0 <= idle_ms)
            in_fade_out = (not paused) and (not session_active) and (active_ops == 0) and (now < fade_until)
            if not in_preview and self._preview_label:
                self._preview_label = ""
            if not in_fade_out and self._fade_caption:
                self._fade_caption = ""
                self._fade_out_until = 0.0

            # Macro-level calm pill subtitle priority: preview > fade > explicit task > friendly app > minimal ""
            if in_preview:
                macro_caption = self._preview_label
            elif in_fade_out:
                macro_caption = self._fade_caption
            else:
                macro_caption = self._task_label or self._app_caption or ""

            hud_on = self.hud_enabled
            border_on = self.border_enabled
            cancel_mode = self.cancel_mode
            mouse_ovr = self.mouse_override
            if active_ops == 0 and not session_active and not within_grace and not in_preview and (
                self._origin_hwnd or self._task_had_activity or self._app_caption
            ):
                restore_hwnd = self._maybe_finish_idle_burst_locked(now, paused=paused)
            if self._active_ripple is None and self._ripple_queue:
                rx, ry, rcol = self._ripple_queue.popleft()
                self._active_ripple = {"x": rx, "y": ry, "color": rcol, "start": now, "dur": 0.28}

        if restore_hwnd:
            self._dispatch_focus_restore(restore_hwnd, sync=False)

        show_active = active_ops > 0 or session_active or within_grace or in_preview or in_fade_out
        show_paused_banner = paused and (now < pause_until)
        show_resumed_banner = (not paused) and (now < resumed_until)
        waiting_auto_reset = paused and (pause_expires_at > 0.0) and (now < pause_expires_at)

        # Hook arming: Esc stays armed across multi-turn thinking pauses, unhooks automatically once idle
        want_kbd = (cancel_mode != "off" and (active_ops > 0 or session_active or within_grace or in_preview)) or paused
        want_mouse = mouse_ovr and (not paused) and (mutating_ops > 0)
        self._sync_hooks(want_kbd=want_kbd, want_mouse=want_mouse)

        # Determine pill & border state
        pill_state: str | None = None
        pill_label = macro_caption
        if hud_on:
            if show_paused_banner:
                pill_state = "paused"
                pill_label = "manual_pause" if pause_reason == "manual_pause" else "esc"
            elif show_resumed_banner:
                pill_state = "resumed"
            elif (not paused) and show_active:
                pill_state = "active"

        if pill_state is not None:
            mx, my, mw, mh, sc = self._get_primary_monitor_rect()
            if pill_state == "active":
                # Slightly calmer breathing cadence during between-turn LLM thinking pauses
                step_phase = 0.18 if active_ops > 0 else 0.10
                self._pulse_phase = (self._pulse_phase + step_phase) % (2.0 * math.pi)
                # Quantize pulse into 8 discrete buckets to minimize bitmap rebuilds
                pulse_bucket = int(round(4.0 + 4.0 * math.sin(self._pulse_phase)))
            else:
                pulse_bucket = 0

            # Compute fade alpha near end of banner / grace / end_task fade-out
            alpha = 255
            if pill_state == "paused":
                rem = pause_until - now
                if rem < 0.45:
                    alpha = int(max(0, min(255, (rem / 0.45) * 255)))
            elif pill_state == "resumed":
                rem = resumed_until - now
                if rem < 0.40:
                    alpha = int(max(0, min(255, (rem / 0.40) * 255)))
            elif in_fade_out:
                rem_f = fade_until - now
                alpha = int(max(0, min(255, (rem_f / 0.35) * 255)))
            elif active_ops == 0 and not session_active and not in_preview and within_grace:
                rem_s = (idle_ms / 1000.0) - (now - last_act)
                if rem_s < 0.40:
                    alpha = int(max(0, min(255, (rem_s / 0.40) * 255)))

            ui_lang = detect_ui_lang()
            sig = (pill_state, pill_label, cancel_mode, pulse_bucket, alpha, mx, my, mw, mh, ui_lang)
            if sig != self._last_pill_sig and self._pill_hwnd:
                pill_img = render_pill_image(
                    state=pill_state,
                    action_text=pill_label,
                    cancel_mode=cancel_mode,
                    pulse_phase=self._pulse_phase,
                    scale=sc,
                    lang=ui_lang,
                )
                pw, ph = pill_img.size
                px = mx + (mw - pw) // 2
                py = my + int(round(6 * sc))
                _apply_layered_rgba(self._pill_hwnd, pill_img, px, py, global_alpha=alpha)
                self._show_topmost_noactivate(self._pill_hwnd)

                # Update 4 soft inward-diffused edge aura strips (Codex/macOS minimal glow)
                if border_on and len(self._border_hwnds) == 4:
                    glow_w = max(8, int(round(10 * sc)))
                    if pill_state == "paused":
                        bcol = (245, 158, 11, 120)
                    elif pill_state == "resumed":
                        bcol = (52, 211, 153, 105)
                    else:
                        # Subtle refined warm-amber/gold diffused screen aura (Codex Windows Computer Use style)
                        bcol = (234, 179, 8, 108)
                    edges = [
                        ("top", (mx, my, mw, glow_w)),
                        ("bottom", (mx, my + mh - glow_w, mw, glow_w)),
                        ("left", (mx, my, glow_w, mh)),
                        ("right", (mx + mw - glow_w, my, glow_w, mh)),
                    ]
                    for bh, (ename, (bx, by, bw, bht)) in zip(self._border_hwnds, edges):
                        strip = render_border_strip(bw, bht, bcol, edge=ename)
                        _apply_layered_rgba(bh, strip, bx, by, global_alpha=alpha)
                        self._show_topmost_noactivate(bh)
                else:
                    for bh in self._border_hwnds:
                        if bh:
                            user32.ShowWindow(bh, SW_HIDE)

                self._hud_visible = True
                self._last_pill_sig = sig
        else:
            if self._hud_visible:
                self._hide_hud_windows()

        # Update click ripple animation
        ripple_running = False
        if self._active_ripple and self._ripple_hwnd:
            rp = self._active_ripple
            prog = (now - rp["start"]) / rp["dur"]
            if prog >= 1.0:
                user32.ShowWindow(self._ripple_hwnd, SW_HIDE)
                self._active_ripple = None
                # Start next queued ripple immediately if any
                with self._lock:
                    if self._ripple_queue:
                        rx, ry, rcol = self._ripple_queue.popleft()
                        self._active_ripple = {"x": rx, "y": ry, "color": rcol, "start": now, "dur": 0.28}
                        ripple_running = True
            else:
                sz = 84
                rimg = render_ripple_image(sz, prog, rp["color"])
                _apply_layered_rgba(self._ripple_hwnd, rimg, rp["x"] - sz // 2, rp["y"] - sz // 2)
                self._show_topmost_noactivate(self._ripple_hwnd)
                ripple_running = True

        return bool(pill_state is not None or ripple_running or show_active or waiting_auto_reset)

    def _ui_loop(self) -> None:
        self._ui_tid = int(kernel32.GetCurrentThreadId())
        hinst = kernel32.GetModuleHandleW(None)

        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_TIMER and wparam == TIMER_TICK_ID:
                keep = self._update_visuals_tick()
                if not keep and self._pill_hwnd:
                    user32.KillTimer(self._pill_hwnd, TIMER_TICK_ID)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_wndproc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        self._class_registered = bool(atom)

        self._pill_hwnd = self._create_overlay_hwnd("AgyGuiStatusPill")
        self._border_hwnds = [self._create_overlay_hwnd(f"AgyGuiBorder_{i}") for i in range(4)]
        self._ripple_hwnd = self._create_overlay_hwnd("AgyGuiClickRipple")

        self._ready_event.set()
        if not self._pill_hwnd:
            return

        msg = wintypes.MSG()
        while True:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            if msg.message == WM_APP_SHUTDOWN:
                break
            if msg.message == WM_TIMER and msg.wParam == TIMER_TICK_ID:
                keep = self._update_visuals_tick()
                if not keep and self._pill_hwnd:
                    user32.KillTimer(self._pill_hwnd, TIMER_TICK_ID)
                continue
            if msg.message in (WM_APP_SYNC, WM_APP_RIPPLE):
                keep = self._update_visuals_tick()
                if keep:
                    user32.SetTimer(self._pill_hwnd, TIMER_TICK_ID, TIMER_TICK_MS, None)
                else:
                    user32.KillTimer(self._pill_hwnd, TIMER_TICK_ID)
                continue
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        # Clean teardown
        self._sync_hooks(want_kbd=False, want_mouse=False)
        try:
            user32.KillTimer(self._pill_hwnd, TIMER_TICK_ID)
        except Exception:
            pass
        for h in [self._pill_hwnd, self._ripple_hwnd, *self._border_hwnds]:
            if h:
                try:
                    user32.DestroyWindow(h)
                except Exception:
                    pass
        if self._class_registered:
            try:
                user32.UnregisterClassW(self._class_name, hinst)
            except Exception:
                pass
            self._class_registered = False
        self._pill_hwnd = 0
        self._ripple_hwnd = 0
        self._border_hwnds = []
        self._hud_visible = False
        self._ui_tid = 0


# ---------------------------------------------------------------------------
# Module-Level Singleton & Convenience Wrappers
# ---------------------------------------------------------------------------
_MANAGER = SafetyOverlayManager()
atexit.register(_MANAGER.shutdown)


def register_on_cancel(cb: Callable[[str], None]) -> None:
    _MANAGER.register_on_cancel(cb)


def register_focus_restorer(cb: Callable[[int], bool] | None) -> None:
    _MANAGER.register_focus_restorer(cb)


def is_smooth_cursor() -> bool:
    return _MANAGER.is_smooth_cursor()


def is_restore_focus() -> bool:
    return _MANAGER.is_restore_focus()


def set_task(task: str | None) -> dict[str, Any]:
    return _MANAGER.set_task(task)


def start_task(
    task: str | None = None,
    *,
    app_hint: str | None = None,
    suppress_focus_restore: bool = False,
) -> dict[str, Any]:
    return _MANAGER.start_task(task=task, app_hint=app_hint, suppress_focus_restore=suppress_focus_restore)


def end_task(*, restore_focus: bool | None = None) -> dict[str, Any]:
    return _MANAGER.end_task(restore_focus=restore_focus)


def heartbeat() -> None:
    _MANAGER.heartbeat()


def is_session_active() -> bool:
    return _MANAGER.is_session_active()


def current_task() -> str | None:
    return _MANAGER.current_task()


def set_app_hint(app_name: str | None = None, window_title: str | None = None) -> None:
    _MANAGER.set_app_hint(app_name=app_name, window_title=window_title)


def restore_origin_focus_now() -> bool:
    return _MANAGER.restore_origin_focus_now()


def suppress_origin_focus_restore() -> None:
    _MANAGER.suppress_origin_focus_restore()


def configure(**kwargs) -> dict[str, Any]:
    return _MANAGER.configure(**kwargs)


def status() -> dict[str, Any]:
    return _MANAGER.status()


def trigger_cancel(reason: str = "esc", *, release_inputs: bool = True) -> dict[str, Any]:
    return _MANAGER.trigger_cancel(reason, release_inputs=release_inputs)


def resume(*, by_user_hotkey: bool = False, force: bool = False) -> dict[str, Any]:
    return _MANAGER.resume(by_user_hotkey=by_user_hotkey, force=force)


def is_paused() -> bool:
    return _MANAGER.is_paused()


def is_cancelled() -> bool:
    return _MANAGER.is_cancelled()


def check_cancelled() -> None:
    _MANAGER.check_cancelled()


def interruptible_sleep(seconds: float) -> None:
    _MANAGER.interruptible_sleep(seconds)


def operation(
    label: str = "",
    *,
    mutating: bool = True,
    show_hud: bool = True,
    task: str | None = None,
    app_hint: str | None = None,
    suppress_focus_restore: bool = False,
    keep_session: bool = False,
):
    return _MANAGER.operation(
        label,
        mutating=mutating,
        show_hud=show_hud,
        task=task,
        app_hint=app_hint,
        suppress_focus_restore=suppress_focus_restore,
        keep_session=keep_session,
    )


def update_action(label: str) -> None:
    _MANAGER.update_action(label)


def show_click_ripple(x: int, y: int, button: str = "left") -> None:
    _MANAGER.show_click_ripple(x, y, button=button)


def default_preview_label(lang: str | None = None) -> str:
    eff_lang = lang or detect_ui_lang()
    return "HUD 预览测试" if eff_lang == "zh" else "HUD Preview"


def preview_hud(
    label: str | None = None,
    duration_ms: int = 1600,
    ripple_xy: tuple[int, int] | None = None,
) -> dict[str, Any]:
    return _MANAGER.preview_hud(label=label, duration_ms=duration_ms, ripple_xy=ripple_xy)


def shutdown() -> None:
    _MANAGER.shutdown()
