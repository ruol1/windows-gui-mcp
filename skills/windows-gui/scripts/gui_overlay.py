"""
Human-Takeover UX & Safety Overlay Engine for Windows GUI MCP (v2.2.0).

Pure Win32 ctypes + Pillow (zero tkinter, zero PyQt, zero pynput/keyboard, zero NumPy):
  1. Capture-Invisible Visual HUD (`WDA_EXCLUDEFROMCAPTURE`):
     - Top-center matte obsidian glass status pill showing calm macro task title
       ("AI 控制中 | <task or friendly app> | [Esc] 停止") without noisy per-step flicker
     - Ultra-light 4-edge diffused screen glow aura (4 tiny strips, <150 KB total)
     - Dual-contrast expanding click/drag visual ripple at target coordinates (~280 ms, 30 fps)
     - 100% click-through (WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW)
     - Requests capture exclusion for each HUD window and verifies the applied display affinity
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
from functools import wraps
import json
import math
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

import desktop_scope
import task_scope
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
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_CAPTUREEND = 0x0009
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_TIMER = 0x0113
WM_QUIT = 0x0012
WM_NCDESTROY = 0x0082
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

TIMER_TICK_MS = 33  # ~30 fps only while visible/animating

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)
WINEVENTPROC = ctypes.WINFUNCTYPE(
    None,
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD,
)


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
user32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowDisplayAffinity.restype = wintypes.BOOL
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
user32.SetWinEventHook.argtypes = [
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HMODULE,
    WINEVENTPROC,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
]
user32.SetWinEventHook.restype = ctypes.c_void_p
user32.UnhookWinEvent.argtypes = [ctypes.c_void_p]
user32.UnhookWinEvent.restype = wintypes.BOOL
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


class TargetChangedError(RuntimeError):
    """Do not continue an input sequence at a different destination."""
    def __init__(self):
        reason = "Input target changed. Check completed steps and specify the intended window."
        self.payload = {"ok": False, "error_code": "TARGET_CHANGED", "error": reason, "message": reason,
                        "do_not_retry": True, "retryable": False, "delivery": "not_sent"}
        super().__init__(reason)


class DesktopBusyError(RuntimeError):
    """Raised when another session currently holds the exclusive desktop control lease."""

    def __init__(self, payload: dict[str, Any]):
        self.payload = dict(payload)
        super().__init__(str(payload.get("message") or "Desktop control is busy."))


def normalize_session_id(session_id: str | None) -> str:
    s = str(session_id or "").strip()
    if not s:
        return "default"
    if len(s) > 64:
        return task_scope.session_key("local", s)
    return s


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


def focus_session_path() -> Path:
    return preferences_path().with_name("focus_session.json")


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
    font_badge = _get_font(int(round(11.0 * sc * ss)), bold=False)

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
    badge_bg = (18, 44, 58, 242)
    badge_rim = (46, 128, 168, 238)
    badge_fg = (125, 211, 252, 255)

    primary_txt = "AI 控制中" if is_zh else "AI Controlling"
    secondary_txt = ""
    badge_txt = ""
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
    elif state == "bg_toast":
        raw_lbl = (action_text or "").strip()
        parts = raw_lbl.split("|") if "|" in raw_lbl else []
        if len(parts) >= 2:
            kind_tag = parts[0].strip().lower()
            app_tag = parts[1].strip() or "Browser"
            detail_tag = parts[2].strip() if len(parts) >= 3 else ""
        else:
            kind_tag, app_tag, detail_tag = "browser", raw_lbl or "Chrome", ""
        if detail_tag:
            if len(detail_tag) > 18:
                detail_tag = detail_tag[:17] + "…"
            if kind_tag == "office":
                primary_txt = f"后台编辑中 · {app_tag}" if is_zh else f"Background · {app_tag}"
            else:
                primary_txt = f"后台运行中 · {app_tag}" if is_zh else f"Background · {app_tag}"
            secondary_txt = detail_tag
        else:
            if kind_tag == "office":
                primary_txt = f"AI 正在后台编辑 {app_tag}" if is_zh else f"AI editing {app_tag}"
            else:
                primary_txt = f"AI 正在后台操作 {app_tag}" if is_zh else f"AI working in {app_tag}"
            secondary_txt = ""
        badge_txt = "不影响当前使用" if is_zh else "Hands-free"
        dot_core = (56, 189, 248, 255)
        dot_halo = (18, 66, 90, 240)
    elif state == "thinking":
        short = (action_text or "").strip() or ("模型思考中…" if is_zh else "Thinking…")
        if len(short) > 30:
            short = short[:29] + "…"
        secondary_txt = short
        pulse = 0.50 + 0.50 * math.sin(pulse_phase)
        # Calm cool-slate/indigo breathing dot while waiting for LLM next turn
        r_c = int(round(138 + 26 * pulse))
        g_c = int(round(166 + 26 * pulse))
        b_c = int(round(226 + 24 * pulse))
        dot_core = (r_c, g_c, min(255, b_c), 255)
        dot_halo = (36, 44, 68, 238)
        if cancel_mode == "double_esc":
            keycap_txt = "Esc ×2"
            suffix_txt = "停止" if is_zh else "Stop"
        elif cancel_mode == "esc":
            keycap_txt = "Esc"
            suffix_txt = "停止" if is_zh else "Stop"
    else:
        short = (action_text or "").strip() or ("桌面自动化任务" if is_zh else "Desktop Task")
        if len(short) > 30:
            short = short[:29] + "…"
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
    bw_t, bh_t, by_off = _measure(badge_txt, font_badge)
    kw_t, kh_t, ky_off = _measure(keycap_txt, font_key)
    fw_t, fh_t, fy_off = _measure(suffix_txt, font_sub)

    pad_x = int(round(16 * sc * ss))
    dot_r = int(round(3.8 * sc * ss))
    gap_sm = int(round(8 * sc * ss))
    gap_md = int(round(11 * sc * ss))
    key_px = int(round(7 * sc * ss))
    key_h = max(kh_t + int(round(7 * sc * ss)), int(round(20 * sc * ss)))
    key_w = (kw_t + key_px * 2) if keycap_txt else 0
    badge_px = int(round(9 * sc * ss))
    badge_h = max(bh_t + int(round(8 * sc * ss)), int(round(21 * sc * ss)))
    badge_w = (bw_t + badge_px * 2) if badge_txt else 0

    content_w = dot_r * 2 + gap_sm + pw_t
    if secondary_txt:
        content_w += gap_md + 2 + gap_md + sw_t
    if badge_txt:
        content_w += gap_md + 2 + gap_md + badge_w
    if keycap_txt or suffix_txt:
        content_w += gap_md + 2 + gap_md
        if keycap_txt:
            content_w += key_w
        if suffix_txt:
            content_w += (int(round(6 * sc * ss)) if keycap_txt else 0) + fw_t

    pill_w = content_w + pad_x * 2
    pill_h = max(int(round(36 * sc * ss)), max(ph_t, key_h, badge_h) + int(round(14 * sc * ss)))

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

    # Optional tinted status badge chip (e.g. "不影响当前使用" / "Hands-free" in bg_toast)
    if badge_txt:
        cur_x += gap_md
        d.line([(cur_x, cy - div_h // 2), (cur_x, cy + div_h // 2)], fill=div_rgba, width=max(1, ss))
        cur_x += 2 + gap_md
        by1 = cy - badge_h // 2
        by2 = by1 + badge_h
        d.rounded_rectangle(
            [cur_x, by1, cur_x + badge_w, by2],
            radius=badge_h // 2,
            fill=badge_bg,
            outline=badge_rim,
            width=max(1, int(round(0.9 * sc * ss))),
        )
        d.text((cur_x + badge_px, cy - bh_t // 2 - by_off), badge_txt, font=font_badge, fill=badge_fg)
        cur_x += badge_w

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
class _CancelEvent(threading.Event):
    input_owner: str | None = None
    reason: str | None = None


# Keep in-flight calls bound to their original signal even on helper reload.
_request = globals().get("_request") or threading.local()


def _scoped_operation(method):
    @contextmanager
    @wraps(method)
    def scoped(self, *args, **kwargs):
        with self.cancellation_scope():
            yield from method(self, *args, **kwargs)
    return scoped


class SafetyOverlayManager:
    """
    Thread-safe singleton managing:
      - Capture-excluded floating status pill, 4-edge glow border, and click ripples
      - Hardware-only WH_KEYBOARD_LL (Esc / double_esc / Ctrl+Alt+R) & WH_MOUSE_LL (mouse override)
      - MCP pause/cancel fence with anti-auto-resume cooldown
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._lease_cond = threading.Condition(self._lock)
        self.tasks = task_scope.Book()
        self.execution_mode = _env_str("WINDOWS_GUI_EXECUTION_MODE", "background", ("background", "foreground"))
        self._cancel_event = _CancelEvent()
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
        self.orphan_listener_timeout_s: float = max(
            1.0,
            min(86400.0, float(os.getenv("WINDOWS_GUI_ORPHAN_LISTENER_TIMEOUT_S", "1800.0") or 1800.0)),
        )
        self.cancel_window_s: float = max(
            0.0,
            min(60.0, float(os.getenv("WINDOWS_GUI_CANCEL_WINDOW_S", "6.0") or 6.0)),
        )
        self.resume_cooldown_s: float = max(
            0.0,
            min(30.0, float(os.getenv("WINDOWS_GUI_RESUME_COOLDOWN_S", "2.0") or 2.0)),
        )
        self.lease_wait_ms: int = _env_int("WINDOWS_GUI_LEASE_WAIT_MS", 4000, 0, 30000)
        self.lease_ttl_s: float = max(
            0.5,
            min(300.0, float(os.getenv("WINDOWS_GUI_LEASE_TTL_S", "35.0") or 35.0)),
        )

        # Execution / pause / multi-session Desktop Lease & per-session dual-slot focus-restore state
        self._active_ops: int = 0
        self._reservations: dict[task_scope.Owner, int] = {}
        self._active_mutating_ops: int = 0
        self._current_action: str = ""
        self._preview_label: str = ""
        self._fade_out_until: float = 0.0
        self._fade_caption: str = ""
        self._last_snapshot_write_mono: float = 0.0
        self._sessions: dict[str, dict[str, Any]] = {}
        self._lease_holder: str | None = None
        self._lease_acquired_mono: float = 0.0
        self._lease_last_touch_mono: float = 0.0
        self._lease_active_ops: int = 0
        self._lease_waiters: list[dict[str, Any]] = []
        self._lease_seq: int = 0
        self._handoff_origin_profile: dict[str, Any] | None = None
        self._handoff_origin_expires: float = 0.0
        self._idle_restore_timer: threading.Timer | None = None
        self._orphan_listener_timer: threading.Timer | None = None
        self._focus_restore_callback: Callable[[int], bool] | None = None
        self._last_activity_ts: float = 0.0
        self._arm_ts: float = 0.0
        self._foreground_sid: str | None = None
        self._mouse_override_after = float("inf")
        self._foreground_epoch = 0
        self._returning = False
        self._cancel_watchers = 0
        self._paused: bool = False
        self._pause_reason: str | None = None
        self._paused_at_mono: float = 0.0
        self._pause_token = object()
        self._paused_at_wall: float = 0.0
        self._pause_expires_at: float = 0.0  # >0 = auto-resetting Esc/mouse window; 0 = persistent manual pause
        self._pause_banner_until: float = 0.0
        self._resumed_banner_until: float = 0.0
        self._bg_toast_start: float = 0.0
        self._bg_toast_until: float = 0.0
        self._bg_toast_fade_in_s: float = 0.25
        self._bg_toast_fade_out_s: float = 0.80
        self._bg_toast_label: str = ""
        self._bg_toast_last_shown: dict[str, float] = {}
        self._bg_toast_cooldown_s: float = max(
            0.0,
            min(300.0, float(os.getenv("WINDOWS_GUI_BG_TOAST_COOLDOWN_S", "30.0") or 30.0)),
        )
        self._cached_pill_key: tuple[Any, ...] | None = None
        self._cached_pill_img: Image.Image | None = None
        self._esc_down = False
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
        self._win_event_hook: Any = None
        self._capture_end_hook: Any = None
        self._wndproc_ref: Any = None
        self._kbd_proc_ref: Any = None
        self._mouse_proc_ref: Any = None
        self._win_event_proc_ref: Any = None
        self._hooks_armed: bool = False
        self._gap_listener_armed: bool = False
        self._hud_visible: bool = False
        self._painted = None
        self._step_ticket = None
        self._toast_ticket = None
        self._border_visible: bool = False
        self.thinking_delay_s: float = max(0.3, min(10.0, float(os.getenv("WINDOWS_GUI_THINKING_DELAY_S", "1.5") or 1.5)))
        self.border_idle_fade_s: float = max(1.0, min(60.0, float(os.getenv("WINDOWS_GUI_BORDER_IDLE_FADE_S", "9.0") or 9.0)))
        self._last_pill_sig: tuple[Any, ...] | None = None
        self._pulse_phase: float = 0.0
        self._ripple_queue: deque[tuple[int, int, tuple[int, int, int]]] = deque(maxlen=12)
        self._active_ripple: dict[str, Any] | None = None
        self._preview_until: float = 0.0
        self._capture_excluded: bool = False
        self._class_registered: bool = False
        self._class_name: str = f"AgyWinGuiOverlay_{os.getpid()}_{id(self):x}"
        self._successor = None
        self._shutdown_requested: bool = False

        self._load_preferences()
        self._load_focus_snapshot()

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
            "execution_mode": "WINDOWS_GUI_EXECUTION_MODE",
            "mouse_override": "WINDOWS_GUI_MOUSE_OVERRIDE",
            "mouse_override_px": "WINDOWS_GUI_MOUSE_OVERRIDE_PX",
            "idle_hide_ms": "WINDOWS_GUI_IDLE_HIDE_MS",
            "session_watchdog_s": "WINDOWS_GUI_SESSION_WATCHDOG_S",
            "orphan_listener_timeout_s": "WINDOWS_GUI_ORPHAN_LISTENER_TIMEOUT_S",
            "cancel_window_s": "WINDOWS_GUI_CANCEL_WINDOW_S",
            "resume_cooldown_s": "WINDOWS_GUI_RESUME_COOLDOWN_S",
            "lease_wait_ms": "WINDOWS_GUI_LEASE_WAIT_MS",
            "lease_ttl_s": "WINDOWS_GUI_LEASE_TTL_S",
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
                    elif key == "execution_mode" and val in ("background", "foreground"):
                        self.execution_mode = val
                    elif key == "mouse_override_px":
                        self.mouse_override_px = max(60, min(1000, int(val)))
                    elif key == "idle_hide_ms":
                        self.idle_hide_ms = max(500, min(30000, int(val)))
                    elif key == "session_watchdog_s":
                        self.session_watchdog_s = max(0.4, min(180.0, float(val)))
                    elif key == "orphan_listener_timeout_s":
                        self.orphan_listener_timeout_s = max(1.0, min(86400.0, float(val)))
                    elif key == "cancel_window_s":
                        self.cancel_window_s = max(0.0, min(60.0, float(val)))
                    elif key == "resume_cooldown_s":
                        self.resume_cooldown_s = max(0.0, min(30.0, float(val)))
                    elif key == "lease_wait_ms":
                        self.lease_wait_ms = max(0, min(30000, int(val)))
                    elif key == "lease_ttl_s":
                        self.lease_ttl_s = max(0.5, min(300.0, float(val)))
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
                "execution_mode": self.execution_mode,
                "mouse_override": self.mouse_override,
                "mouse_override_px": self.mouse_override_px,
                "idle_hide_ms": self.idle_hide_ms,
                "session_watchdog_s": self.session_watchdog_s,
                "orphan_listener_timeout_s": self.orphan_listener_timeout_s,
                "cancel_window_s": self.cancel_window_s,
                "resume_cooldown_s": self.resume_cooldown_s,
                "lease_wait_ms": self.lease_wait_ms,
                "lease_ttl_s": self.lease_ttl_s,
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

    # ------------------------------------------------------------------
    # Multi-Session Archive & Desktop Lease Core Helpers (call under _lock)
    # ------------------------------------------------------------------
    @staticmethod
    def _new_session_record(sid: str) -> dict[str, Any]:
        return {
            "session_id": sid,
            "task_label": "",
            "status_text": "",
            "task_had_activity": False,
            "app_caption": "",
            "session_active": False,
            "session_last_touch": 0.0,
            "big_task_active": False,
            "task_suspended": False,
            "handoff_mode": "external",
            "last_task_touch_mono": 0.0,
            "last_foreground_op_ts": 0.0,
            "origin_hwnd": 0,
            "initial_origin": None,
            "current_origin": None,
            "task_hwnds": {},  # HWND -> PID at registration, including windows subsequently closed
            "task_pids": set(),
            "op_start_input_tick": 0,
            "gap_baseline_input_tick": 0,
            "last_gap_user_input_tick": 0,
            "suppress_restore": False,
            "focus_restored": False,
            "last_activity_ts": 0.0,
        }

    def _get_session_locked(self, session_id: str | None = None, *, create: bool = False) -> dict[str, Any] | None:
        sid = normalize_session_id(session_id)
        rec = self._sessions.get(sid)
        if rec is None and create:
            rec = self._new_session_record(sid)
            self._sessions[sid] = rec
        return rec

    def _resolve_target_session_id_locked(self, session_id: str | None = None) -> str:
        if session_id is not None and str(session_id).strip():
            return normalize_session_id(session_id)
        if self._lease_holder:
            return self._lease_holder
        if "default" in self._sessions:
            return "default"
        if len(self._sessions) == 1:
            return next(iter(self._sessions.keys()))
        return "default"

    def _active_view_session_locked(self, session_id: str | None = None) -> dict[str, Any] | None:
        if session_id is not None and str(session_id).strip():
            return self._sessions.get(normalize_session_id(session_id))
        if self._lease_holder and self._lease_holder in self._sessions:
            return self._sessions[self._lease_holder]
        if "default" in self._sessions:
            return self._sessions["default"]
        if not self._sessions:
            return None
        return max(
            self._sessions.values(),
            key=lambda r: max(float(r.get("last_task_touch_mono") or 0.0), float(r.get("last_activity_ts") or 0.0)),
        )

    def _has_any_suspended_locked(self) -> bool:
        return any(bool(r["big_task_active"] and r["task_suspended"]) for r in self._sessions.values())

    def _has_any_session_active_locked(self) -> bool:
        return any(bool(r["session_active"] and not r["task_suspended"]) for r in self._sessions.values())

    def _clear_session_archive_locked(self, rec: dict[str, Any], *, keep_task_label: bool = False) -> None:
        rec["session_active"] = False
        rec["session_last_touch"] = 0.0
        rec["big_task_active"] = False
        rec["task_suspended"] = False
        rec.pop("suspended_owner", None)
        rec["origin_hwnd"] = 0
        rec["initial_origin"] = None
        rec["current_origin"] = None
        rec["task_hwnds"].clear()
        rec["task_pids"].clear()
        rec.pop("last_activated", None)
        rec.pop("user_reselected", None)
        rec["suppress_restore"] = False
        rec["app_caption"] = ""
        rec["status_text"] = ""
        rec["last_foreground_op_ts"] = 0.0
        rec["last_activity_ts"] = 0.0
        if not keep_task_label:
            rec["task_label"] = ""
            rec["task_had_activity"] = False

    def _prune_sessions_locked(self) -> None:
        stale = []
        for sid, rec in self._sessions.items():
            if sid == self._lease_holder:
                continue
            if (
                not rec["session_active"]
                and not rec["big_task_active"]
                and not rec["task_suspended"]
                and not rec["origin_hwnd"]
                and not rec["initial_origin"]
                and not rec["current_origin"]
                and not rec["task_label"]
                and not rec["app_caption"]
            ):
                stale.append(sid)
        for sid in stale:
            self._sessions.pop(sid, None)

    def _stash_handoff_origin_locked(self, rec: dict[str, Any], now: float) -> bool:
        """Preserve the user's pre-automation origin window across a direct lease handoff (zero flicker)."""
        if not self.restore_focus or rec["suppress_restore"] or rec["focus_restored"] or rec.get("user_reselected"):
            return False
        prof = rec["current_origin"] or rec["initial_origin"]
        if not isinstance(prof, dict) and rec["origin_hwnd"]:
            prof = {"hwnd": int(rec["origin_hwnd"]), "pid": 0, "proc_create_time": 0, "source": "initial"}
        if isinstance(prof, dict) and int(prof.get("hwnd") or 0) > 0:
            self._handoff_origin_profile = dict(prof, _source_activation=rec.get("last_activated"))
            self._handoff_origin_expires = now + 10.0
            rec["focus_restored"] = True
            return True
        return False

    def _consume_handoff_origin_locked(self, now: float, rec) -> dict[str, Any] | None:
        prof = self._handoff_origin_profile
        exp = self._handoff_origin_expires
        self._handoff_origin_profile = None
        self._handoff_origin_expires = 0.0
        if isinstance(prof, dict) and now <= exp and int(prof.get("hwnd") or 0) > 0:
            expected = prof.pop("_source_activation", None)
            if expected and all(expected) and tuple(expected) == self._foreground_identity():
                rec["last_activated"] = tuple(expected)
                return dict(prof)
        return None

    def _lease_status_locked(self, now: float | None = None) -> dict[str, Any]:
        t = time.monotonic() if now is None else now
        self._expire_stale_lease_locked(t)
        holder = self._lease_holder
        h_rec = self._sessions.get(holder) if holder else None
        held_s = round(max(0.0, t - self._lease_acquired_mono), 2) if holder and self._lease_acquired_mono > 0 else None
        idle_s = round(max(0.0, t - self._lease_last_touch_mono), 2) if holder and self._lease_last_touch_mono > 0 else None
        return {
            "available": holder is None,
            "holder_session_id": holder,
            "holder_task": (h_rec["task_label"] or h_rec["app_caption"] or None) if h_rec else None,
            "holder_session_active": bool(h_rec["session_active"]) if h_rec else False,
            "active_ops": self._lease_active_ops if holder else 0,
            "held_seconds": held_s,
            "idle_seconds": idle_s,
            "wait_ms": self.lease_wait_ms,
            "ttl_s": self.lease_ttl_s,
            "queue_length": len(self._lease_waiters),
            "queued_sessions": [w["session_id"] for w in self._lease_waiters],
        }

    def _build_busy_payload_locked(self, requester_sid: str, waited_ms: int) -> dict[str, Any]:
        now = time.monotonic()
        holder = self._lease_holder or "unknown"
        h_rec = self._sessions.get(holder)
        h_task = (h_rec["task_label"] or h_rec["app_caption"] or None) if h_rec else None
        held_s = round(max(0.0, now - self._lease_acquired_mono), 2) if self._lease_acquired_mono > 0 else 0.0
        task_note_en = f" (task: {h_task})" if h_task else ""
        task_note_zh = f"（任务：{h_task}）" if h_task else ""
        return {
            "ok": False,
            "error_code": "DESKTOP_BUSY",
            "desktop_busy": True,
            "retryable": True,
            "requester_session_id": requester_sid,
            "holder_session_id": holder,
            "holder_task": h_task,
            "holder_active_ops": self._lease_active_ops,
            "holder_session_active": bool(h_rec["session_active"]) if h_rec else False,
            "holder_held_seconds": held_s,
            "waited_ms": int(waited_ms),
            "queue_length": len(self._lease_waiters),
            "error": (
                f"Desktop control is currently held by session '{holder}'{task_note_en} for {held_s:.1f}s. "
                "Read-only inspection still works concurrently; retry shortly or wait until that session finishes or suspends."
            ),
            "message": (
                f"桌面控制权当前正被会话「{holder}」{task_note_zh}占用（已持续 {held_s:.1f}s）。"
                "只读查看仍可并发执行；请稍后重试或等待对方结束/挂起任务。"
            ),
        }

    def _release_inputs_locked(self, sid):
        # A one-shot operation with held input is a gesture across calls.
        # Do not hand the desktop over while an UP is still outstanding.
        if not win32_input.has_held_inputs(sid):
            return True
        return win32_input.release_session_inputs(sid)

    def _handoff_input_error(self, sid):
        if (self.tasks.current(sid) and win32_input.has_held_inputs(sid)
                and not win32_input.admission_current(sid)):
            return {"ok": False, "error_code": "INPUT_CHANGED", "do_not_retry": True,
                    "error": "Another request now holds input. Check it before handing off."}

    def _prepare_handoff_locked(self, sid):
        self.tasks.check()
        if self._lease_holder == sid and self._lease_active_ops:
            return self._build_busy_payload_locked(sid, waited_ms=0)
        if problem := self._handoff_input_error(sid):
            return problem
        if not self._release_inputs_locked(sid):
            return self._release_error()
        return None

    @staticmethod
    def _release_error():
        return {"ok": False, "error_code": "ACTION_UNCERTAIN", "do_not_retry": True,
                "error": "Input release was not confirmed."}

    def _reserved_locked(self, sid):
        return bool(self._reservations and self.tasks.lookup(sid) in self._reservations)

    @contextmanager
    def preserve_session(self, owner):
        """A request admitted during an explicit reservation is not idle time."""
        sid = owner.session
        with self._lock:
            rec = self._sessions.get(sid)
            preserve = bool(rec and rec["big_task_active"] and rec["session_active"]
                            and self._lease_holder == sid and not rec["task_suspended"])
            if preserve:
                # Expire *before* pinning. A late request cannot resurrect a dead task.
                self._expire_stale_lease_locked(time.monotonic())
                self.tasks.check(owner)
                self._reservations[owner] = self._reservations.get(owner, 0) + 1
        try:
            yield
        finally:
            if preserve:
                with self._lock:
                    self._reservations[owner] -= 1
                    if not self._reservations[owner]:
                        del self._reservations[owner]
                    if self._lease_holder == sid and self.tasks.lookup(sid) == owner:
                        rec["session_last_touch"] = self._lease_last_touch_mono = time.monotonic()

    def _expire_stale_lease_locked(self, now: float) -> bool:
        """Reclaim expired or yieldable desktop leases cleanly (never while holder has active_ops > 0)."""
        holder = self._lease_holder
        if holder is None or self._lease_active_ops > 0 or self._reserved_locked(holder):
            return False
        rec = self._sessions.get(holder)
        if rec is None or rec["task_suspended"]:
            if not self._release_inputs_locked(holder):
                return False
            self._lease_holder = None
            self._lease_acquired_mono = 0.0
            self._lease_last_touch_mono = 0.0
            self._lease_cond.notify_all()
            return True
        if win32_input.has_held_inputs(holder):
            rec["session_active"] = True
        if rec["session_active"]:
            eff_ttl = min(float(self.session_watchdog_s), float(self.lease_ttl_s))
            if (now - self._lease_last_touch_mono) >= eff_ttl:
                if not self._release_inputs_locked(holder):
                    return False
                if self._lease_waiters:
                    self._stash_handoff_origin_locked(rec, now)
                rec["session_active"] = False
                rec["session_last_touch"] = 0.0
                rec["last_activity_ts"] = 0.0
                self.tasks.end(self.tasks.lookup(holder), background=True)
                self._clear_session_archive_locked(rec)
                self._save_focus_snapshot_locked()
                self._lease_holder = None
                self._lease_acquired_mono = 0.0
                self._lease_last_touch_mono = 0.0
                self._prune_sessions_locked()
                self._lease_cond.notify_all()
                return True
            return False
        # One-shot mutating burst holder (not in multi-turn keep_session):
        # Immediately hand off if another session is waiting, or release once idle grace elapses.
        idle_elapsed_ms = (now - self._lease_last_touch_mono) * 1000.0
        if self._lease_waiters or idle_elapsed_ms >= self.idle_hide_ms:
            if self._lease_waiters:
                self._stash_handoff_origin_locked(rec, now)
                self._clear_session_archive_locked(rec)
                self._save_focus_snapshot_locked()
            self._lease_holder = None
            self._lease_acquired_mono = 0.0
            self._lease_last_touch_mono = 0.0
            self._prune_sessions_locked()
            self._lease_cond.notify_all()
            return True
        return False

    @contextmanager
    def cancellation_scope(self, admitted=None):
        """Nested calls share a one-shot signal. Resume creates a fresh signal for new requests."""
        if hasattr(_request, "cancel"):
            yield
            return
        with self._lock:
            self._clear_expired_pause_locked()
            _request.cancel = admitted if admitted is not None else self._cancel_event
        try:
            yield
        finally:
            del _request.cancel

    def _signal(self) -> _CancelEvent:
        return getattr(_request, "cancel", self._cancel_event)

    def _leave_foreground_locked(self):
        self._foreground_epoch += 1
        self._foreground_sid = None
        self._mouse_override_after = float("inf")
        self._phys_mouse_samples.clear()

    def begin_foreground(self, sid):
        with self._lock:
            if self._lease_holder != sid or self._paused:
                return
            observation = getattr(_request, "observation", None)
            if observation is not None:
                observation.setdefault("started", time.monotonic())
                if "ticket" not in observation:
                    observation["ticket"] = threading.Event()
                self._step_ticket = observation["ticket"]
            elif self._foreground_sid != sid or self._step_ticket is None:
                self._step_ticket = threading.Event()
            if self._foreground_sid != sid:
                self._foreground_sid = sid
                self._foreground_epoch += 1
                self._mouse_override_after = time.monotonic() + 1.600
                self._phys_mouse_samples.clear()

    def yield_temporary(self, sid, restore):
        """Finish an implicit burst without ending a named task or releasing held input."""
        with self._lock:
            rec = self._sessions.get(sid)
            if (self._lease_holder != sid or self._lease_active_ops or not rec
                    or rec["big_task_active"] or rec["task_suspended"] or win32_input.has_held_inputs(sid)):
                return None
            self.tasks.check()
            if restore is False:
                rec["suppress_restore"] = True
            hint, cur, initial, tick = self._maybe_finish_idle_burst_locked(
                time.monotonic(), paused=self._paused, sid=sid, restore=restore)
        if hint:
            target, reason = self._select_return_target(cur, initial, anti_collision_since_tick=tick)
            if not target:
                return False, reason
            if not self._return_still_valid(cur or initial):
                return False, "foreground_changed"
            ok = self._dispatch_focus_restore(target, sync=True, profiles=(cur, initial))
            return ok, reason if ok else "restore_failed"
        return False, "not_requested_or_no_origin"

    def _acquire_lease_locked(
        self,
        sid: str,
        *,
        wait_ms: int | None = None,
        task_hint: str | None = None,
    ) -> bool:
        """Acquire exclusive desktop write lease for `sid` (FIFO polite wait, wakes in <1ms on Esc)."""
        now = time.monotonic()
        self.check_cancelled()
        self.tasks.check()
        if self._returning:
            raise DesktopBusyError(self._build_busy_payload_locked(sid, waited_ms=0))
        self._expire_stale_lease_locked(now)
        self.tasks.check()
        if self._lease_holder is None:
            self._leave_foreground_locked()

        if self._lease_holder == sid:
            self._lease_last_touch_mono = now
            return True

        if self._lease_holder is None and (not self._lease_waiters or self._lease_waiters[0]["session_id"] == sid):
            self._lease_holder = sid
            self._lease_acquired_mono = now
            self._lease_last_touch_mono = now
            return True

        eff_wait_ms = self.lease_wait_ms if wait_ms is None else max(0, min(30000, int(wait_ms)))
        # Even when wait_ms == 0, an idle one-shot holder (not in keep_session, active_ops == 0)
        # should yield immediately to a new session instead of reporting false DESKTOP_BUSY!
        holder_rec = self._sessions.get(self._lease_holder) if self._lease_holder else None
        if (
            self._lease_holder is not None
            and self._lease_active_ops == 0
            and not win32_input.has_held_inputs(self._lease_holder)
            and (holder_rec is None or (not holder_rec["session_active"] and not holder_rec["task_suspended"]))
            and not self._lease_waiters
        ):
            if holder_rec is not None:
                self._stash_handoff_origin_locked(holder_rec, now)
                self._clear_session_archive_locked(holder_rec)
                self._save_focus_snapshot_locked()
            self._leave_foreground_locked()
            self._lease_holder = sid
            self._lease_acquired_mono = now
            self._lease_last_touch_mono = now
            self._prune_sessions_locked()
            return True

        if eff_wait_ms <= 0:
            raise DesktopBusyError(self._build_busy_payload_locked(sid, waited_ms=0))

        self._lease_seq += 1
        waiter = {
            "seq": self._lease_seq,
            "session_id": sid,
            "task": str(task_hint or "")[:40],
            "enqueued_at": now,
        }
        self._lease_waiters.append(waiter)
        # Re-check in case holder was idle one-shot and can hand off immediately now that waiter exists
        self._expire_stale_lease_locked(now)
        deadline = now + (eff_wait_ms / 1000.0)
        try:
            while True:
                now = time.monotonic()
                self.check_cancelled()
                self.tasks.check()
                self._expire_stale_lease_locked(now)
                self.tasks.check()
                if not self._returning and self._lease_holder is None and self._lease_waiters and self._lease_waiters[0]["seq"] == waiter["seq"]:
                    self._lease_waiters.pop(0)
                    self._leave_foreground_locked()
                    self._lease_holder = sid
                    self._lease_acquired_mono = now
                    self._lease_last_touch_mono = now
                    return True
                rem = deadline - now
                if rem <= 0:
                    waited = int(round((now - waiter["enqueued_at"]) * 1000.0))
                    raise DesktopBusyError(self._build_busy_payload_locked(sid, waited_ms=waited))
                self._lease_cond.wait(timeout=min(rem, 0.05))
        finally:
            self._lease_waiters = [w for w in self._lease_waiters if w["seq"] != waiter["seq"]]
            if self._lease_holder is None and self._lease_waiters:
                self._lease_cond.notify_all()

    def release_lease(self, session_id: str | None = None, *, force: bool = False) -> dict[str, Any]:
        """Explicitly release desktop control lease (without deleting suspended archives)."""
        released = False
        prev_holder = None
        with self._lock:
            now = time.monotonic()
            sid = self._resolve_target_session_id_locked(session_id)
            self.tasks.check()
            prev_holder = self._lease_holder
            if not force and (problem := self._handoff_input_error(sid)):
                return problem
            if self._lease_holder is None and not self._release_inputs_locked(sid):
                return self._release_error()
            if self._lease_holder is not None and (force or self._lease_holder == sid):
                if force or self._lease_active_ops == 0:
                    if not force and self.tasks.try_handoff(sid, retain=False) is None:
                        return {"ok": False, "error_code": "TASK_BUSY", "released": False,
                                "error": "Another request is still using this lease."}
                    if not self._release_inputs_locked(self._lease_holder):
                        return self._release_error()
                    rec = self._sessions.get(self._lease_holder)
                    if rec is not None and not rec["task_suspended"]:
                        rec["session_active"] = False
                        rec["session_last_touch"] = 0.0
                        self.tasks.detach(self._lease_holder)
                        if self._lease_waiters:
                            self._stash_handoff_origin_locked(rec, now)
                            self._clear_session_archive_locked(rec)
                    self._lease_holder = None
                    self._lease_acquired_mono = 0.0
                    self._lease_last_touch_mono = 0.0
                    if force:
                        self._lease_active_ops = 0
                    self._prune_sessions_locked()
                    self._lease_cond.notify_all()
                    released = True
        if released:
            self._notify_ui()
        return {"ok": True, "released": released, "previous_holder": prev_holder, **self.status(session_id=session_id)}

    def set_task(self, task: str | None, *, session_id: str | None = None) -> dict[str, Any]:
        """Set or clear the calm macro task title displayed on the floating HUD pill."""
        cleaned = (task or "").strip()
        if len(cleaned) > 32:
            cleaned = cleaned[:31] + "…"
        with self._lock:
            self.tasks.check()
            sid = self._resolve_target_session_id_locked(session_id)
            rec = self._get_session_locked(sid, create=bool(cleaned))
            if rec is not None:
                rec["task_label"] = cleaned
                rec["task_had_activity"] = False
            self._prune_sessions_locked()
            self._last_pill_sig = None
        self._notify_ui()
        return self.status(session_id=session_id)

    def set_status(self, status_text: str | None, *, session_id: str | None = None) -> dict[str, Any]:
        """Set or clear live dynamic sub-status text on the floating HUD pill (e.g. from gui.status(...) inside gui_script)."""
        cleaned = (status_text or "").strip()
        if len(cleaned) > 28:
            cleaned = cleaned[:27] + "…"
        with self._lock:
            self.tasks.check()
            sid = self._resolve_target_session_id_locked(session_id)
            rec = self._get_session_locked(sid, create=bool(cleaned))
            if rec is not None:
                rec["status_text"] = cleaned
                if cleaned:
                    now = time.monotonic()
                    rec["last_activity_ts"] = now
                    if rec["session_active"]:
                        rec["session_last_touch"] = now
                    if self._lease_holder == sid:
                        self._last_activity_ts = now
            self._last_pill_sig = None
        self._notify_ui()
        return self.status(session_id=session_id)

    @staticmethod
    def _clean_action_fallback(raw_action: str | None, is_zh: bool = True) -> str:
        s = (raw_action or "").strip()
        if not s:
            return "桌面自动化任务" if is_zh else "Desktop Task"
        if s.startswith("script:"):
            s = s[len("script:") :].strip()
        low = s.lower()
        mapping_zh = {
            "mouse_click": "点击桌面",
            "click": "点击控件",
            "press": "发送按键",
            "input": "输入文本",
            "smart_input": "输入文本",
            "drag": "拖拽操作",
            "scroll": "滚动窗口",
            "focus": "切换窗口",
            "launch": "启动应用",
            "handle_file_dialog": "选择文件",
        }
        if is_zh and low in mapping_zh:
            return mapping_zh[low]
        return s[:24]

    def current_task(self, session_id: str | None = None, *, include_app: bool = True) -> str | None:
        with self._lock:
            rec = self._active_view_session_locked(session_id)
            if rec is None:
                return None
            return rec["task_label"] or (rec["app_caption"] if include_app else None) or None

    def set_app_hint(
        self,
        app_name: str | None = None,
        window_title: str | None = None,
        *,
        session_id: str | None = None,
    ) -> None:
        """Set a calm fallback app caption (used only when no explicit macro task title is set)."""
        lbl = friendly_app_label(app_name=app_name, window_title=window_title)
        if not lbl:
            return
        changed = False
        with self._lock:
            sid = self._resolve_target_session_id_locked(session_id)
            if not self.tasks.valid_call(sid):
                return
            rec = self._get_session_locked(sid, create=True)
            assert rec is not None
            if lbl != rec["app_caption"]:
                rec["app_caption"] = lbl
                if not rec["task_label"]:
                    self._last_pill_sig = None
                    changed = True
        if changed:
            self._notify_ui()

    def suppress_origin_focus_restore(self, session_id: str | None = None) -> None:
        with self._lock:
            if self.is_cancelled():
                return
            sid = self._resolve_target_session_id_locked(session_id)
            if not self.tasks.valid_call(sid):
                return
            rec = self._get_session_locked(sid, create=True)
            assert rec is not None
            rec["suppress_restore"] = True

    def own_overlay_hwnds(self) -> set[int]:
        with self._lock:
            out: set[int] = set()
            if self._pill_hwnd:
                out.add(int(self._pill_hwnd))
            if self._ripple_hwnd:
                out.add(int(self._ripple_hwnd))
            for h in self._border_hwnds:
                if h:
                    out.add(int(h))
            return out

    def _is_own_overlay_hwnd(self, hwnd: int) -> bool:
        if not hwnd:
            return False
        return hwnd == self._pill_hwnd or hwnd == self._ripple_hwnd or hwnd in self._border_hwnds

    def register_task_window(
        self,
        hwnd_or_wid: int | str | None,
        pid: int | None = None,
        *,
        session_id: str | None = None,
    ) -> None:
        """Record a window/process operated or launched by AI as part of the target session's big task."""
        hwnd = 0
        if isinstance(hwnd_or_wid, str):
            raw = hwnd_or_wid.strip()
            if raw.startswith("w-"):
                try:
                    hwnd = int(raw[2:])
                except ValueError:
                    hwnd = 0
        elif isinstance(hwnd_or_wid, int) and hwnd_or_wid > 0:
            hwnd = int(hwnd_or_wid)

        pids_to_add: set[int] = set()
        windows: dict[int, int] = {}
        if pid is not None and int(pid) > 0:
            pids_to_add.add(int(pid))
            try:
                pids_to_add.update(desktop_scope.descendant_pids(int(pid)))
            except Exception:
                pass
        if hwnd:
            top = desktop_scope.normalize_top_level_hwnd(hwnd, exclude_hwnds=self.own_overlay_hwnds()) or hwnd
            w_pid = desktop_scope.window_pid(top)
            windows[int(top)] = w_pid
            if hwnd != top:
                windows[hwnd] = desktop_scope.window_pid(hwnd)
            if w_pid > 0:
                pids_to_add.add(w_pid)

        with self._lock:
            sid = self._resolve_target_session_id_locked(session_id)
            if not self.tasks.valid_call(sid):
                return
            rec = self._get_session_locked(sid, create=True)
            assert rec is not None
            rec["task_pids"].update(pids_to_add)
            registered = rec["task_hwnds"]
            for handle, owner_pid in windows.items():
                old = registered.get(handle)
                if old and not owner_pid:
                    continue
                registered[handle] = owner_pid
                if old and old != owner_pid and old not in registered.values():
                    rec["task_pids"].discard(old)

    def _capture_origin_profile_locked(self, hwnd: int, *, source: str = "initial") -> dict[str, Any] | None:
        if not hwnd:
            return None
        h = int(hwnd)
        if self._is_own_overlay_hwnd(h):
            return None
        own = self.own_overlay_hwnds()
        pid = desktop_scope.window_pid(h)
        if pid > 0:
            return desktop_scope.capture_window_profile(h, source=source, exclude_hwnds=own)
        # Synthetic/mocked HWND fallback (used by offline unit tests mocking gui_overlay.user32)
        try:
            if user32.IsWindow(h) and user32.IsWindowVisible(h):
                return {
                    "hwnd": h,
                    "window_id": f"w-{h}",
                    "pid": 0,
                    "proc_create_time": 0,
                    "app_name": "",
                    "exe_path": "",
                    "class_name": "",
                    "title": "",
                    "source": str(source),
                    "captured_at": round(time.time(), 3),
                }
        except Exception:
            pass
        return None

    def _validate_origin_profile(self, profile: dict[str, Any] | None) -> tuple[str, int]:
        if not isinstance(profile, dict):
            return "missing", 0
        hwnd = int(profile.get("hwnd") or 0)
        if not hwnd:
            return "missing", 0
        saved_pid = int(profile.get("pid") or 0)
        if saved_pid > 0:
            try:
                cur_fg = int(user32.GetForegroundWindow() or 0)
            except Exception:
                cur_fg = 0
            return desktop_scope.validate_window_profile(profile, current_fg_hwnd=cur_fg)
        # Synthetic/mocked HWND validation via gui_overlay.user32
        try:
            if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
                return "missing", 0
            if user32.IsIconic(hwnd):
                return "minimized", hwnd
            if int(user32.GetForegroundWindow() or 0) == hwnd:
                return "already_foreground", hwnd
            return "valid", hwnd
        except Exception:
            return "missing", 0

    def _is_task_window_locked(self, profile: dict[str, Any] | None, *, rec: dict[str, Any] | None = None) -> bool:
        if not isinstance(profile, dict):
            return False
        target_rec = rec if rec is not None else self._active_view_session_locked()
        if target_rec is None:
            return False
        hwnd = int(profile.get("hwnd") or 0)
        pid = int(profile.get("pid") or 0)
        task_hwnds = target_rec["task_hwnds"]
        task_pids = target_rec["task_pids"]
        if hwnd and hwnd in task_hwnds:
            return not pid or not task_hwnds[hwnd] or task_hwnds[hwnd] == pid
        if pid and pid in task_pids:
            # The profile already points at the owner. An independent sibling
            # stays independent even after the registered window has closed.
            return not hwnd or pid not in task_hwnds.values()
        if pid and task_pids:
            for tp in list(task_pids):
                try:
                    if pid in desktop_scope.descendant_pids(tp):
                        task_pids.add(pid)
                        return True
                except Exception:
                    continue
        return False

    @staticmethod
    def _compact_profile(profile: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(profile, dict) or not profile.get("hwnd"):
            return None
        return {
            "window_id": profile.get("window_id") or f"w-{int(profile['hwnd'])}",
            "app_name": profile.get("app_name") or None,
            "title": profile.get("title") or None,
            "source": profile.get("source") or "initial",
        }

    @staticmethod
    def _restore_captions(rec: dict[str, Any], saved: dict[str, Any]) -> None:
        # Older snapshots could store a launch URI's tail as the task.
        # Preserve the visible caption without promoting it to audit metadata.
        label = str(saved.get("task") or saved.get("task_label") or "")
        explicit = bool(saved.get("task_is_explicit"))
        rec["task_label"] = label if explicit else ""
        rec["app_caption"] = str(saved.get("app_caption") or "") if explicit or not label else label

    @staticmethod
    def _restore_task_windows(saved):
        # Old snapshots only contain a list of HWNDs.
        pids = saved.get("task_window_pids") or {}
        result = {}
        for h in saved.get("task_hwnds") or ():
            hwnd = int(h)
            if hwnd > 0:
                registered = pids.get(str(hwnd))
                result[hwnd] = int(registered) if registered is not None else desktop_scope.window_pid(hwnd)
        return result

    def _serialize_session_locked(self, rec: dict[str, Any]) -> dict[str, Any]:
        return {
            "session_id": rec["session_id"],
            "task": rec["task_label"] or "",
            "task_is_explicit": bool(rec["task_label"]),
            "app_caption": rec["app_caption"] or "",
            "big_task_active": bool(rec["big_task_active"]),
            "session_active": bool(rec["session_active"]),
            "task_suspended": bool(rec["task_suspended"]),
            "handoff_mode": rec["handoff_mode"],
            "initial_origin": dict(rec["initial_origin"]) if isinstance(rec["initial_origin"], dict) else None,
            "current_origin": dict(rec["current_origin"]) if isinstance(rec["current_origin"], dict) else None,
            "origin_hwnd": int(rec["origin_hwnd"] or 0),
            "task_hwnds": sorted(rec["task_hwnds"]),
            "task_window_pids": {str(h): pid for h, pid in rec["task_hwnds"].items()},
            "task_pids": sorted(rec["task_pids"]),
            "gap_baseline_input_tick": int(rec["gap_baseline_input_tick"] or 0),
            "last_gap_user_input_tick": int(rec["last_gap_user_input_tick"] or 0),
            "op_start_input_tick": int(rec["op_start_input_tick"] or 0),
            "suppress_restore": bool(rec["suppress_restore"]),
            "focus_restored": bool(rec["focus_restored"]),
        }

    def _save_focus_snapshot_locked(self) -> None:
        """Persist per-session dual-slot big-task snapshots at low-frequency lifecycle points."""
        try:
            p = focus_session_path()
            persist_sessions: dict[str, dict[str, Any]] = {}
            for sid, rec in self._sessions.items():
                if rec["big_task_active"] and (rec["initial_origin"] or rec["current_origin"]):
                    persist_sessions[sid] = self._serialize_session_locked(rec)
            if not persist_sessions:
                if p.is_file():
                    p.unlink(missing_ok=True)
                return
            primary_sid = (
                self._lease_holder
                if self._lease_holder in persist_sessions
                else ("default" if "default" in persist_sessions else next(iter(persist_sessions.keys())))
            )
            primary = persist_sessions[primary_sid]
            payload = {
                "schema_version": 2,
                "boot_epoch": desktop_scope.get_system_boot_epoch(),
                "saved_at": round(time.time(), 3),
                "primary_session_id": primary_sid,
                "sessions": persist_sessions,
                # Backward-compatible top-level mirror for primary session
                "task": primary["task"],
                "big_task_active": True,
                "task_suspended": primary["task_suspended"],
                "handoff_mode": primary["handoff_mode"],
                "initial_origin": primary["initial_origin"],
                "current_origin": primary["current_origin"],
                "task_hwnds": primary["task_hwnds"],
                "task_pids": primary["task_pids"],
            }
            p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            self._last_snapshot_write_mono = time.monotonic()
        except Exception:
            pass

    def _clear_focus_snapshot(self) -> None:
        try:
            p = focus_session_path()
            if p.is_file():
                p.unlink(missing_ok=True)
        except Exception:
            pass

    def _load_focus_snapshot(self) -> None:
        """Restore valid live per-session dual-slot archives across daemon restart (auto-invalidates across OS reboot)."""
        try:
            p = focus_session_path()
            if not p.is_file():
                return
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not data.get("big_task_active"):
                return
            cur_boot = desktop_scope.get_system_boot_epoch()
            saved_boot = int(data.get("boot_epoch") or 0)
            if cur_boot and saved_boot and abs(cur_boot - saved_boot) > 30:
                p.unlink(missing_ok=True)
                return
            saved_at = float(data.get("saved_at") or 0.0)
            if saved_at > 0 and (time.time() - saved_at) > self.orphan_listener_timeout_s:
                p.unlink(missing_ok=True)
                return

            raw_sessions = data.get("sessions")
            entries: dict[str, dict[str, Any]] = {}
            if isinstance(raw_sessions, dict) and raw_sessions:
                for sid, item in raw_sessions.items():
                    if isinstance(item, dict) and item.get("big_task_active"):
                        entries[normalize_session_id(sid)] = item
            else:
                entries["default"] = data

            loaded_any = False
            now = time.monotonic()
            base_tick = win32_input.get_system_last_input_tick()
            with self._lock:
                for sid, item in entries.items():
                    init_prof = item.get("initial_origin") if isinstance(item.get("initial_origin"), dict) else None
                    cur_prof = item.get("current_origin") if isinstance(item.get("current_origin"), dict) else None
                    st_cur, _ = self._validate_origin_profile(cur_prof)
                    st_init, _ = self._validate_origin_profile(init_prof)
                    if st_cur not in ("valid", "already_foreground") and st_init not in ("valid", "already_foreground"):
                        continue
                    rec = self._get_session_locked(sid, create=True)
                    assert rec is not None
                    rec["big_task_active"] = True
                    rec["task_suspended"] = bool(item.get("task_suspended", True))
                    hm = str(item.get("handoff_mode") or "external")
                    rec["handoff_mode"] = hm if hm in ("external", "user_assist") else "external"
                    rec["initial_origin"] = init_prof
                    rec["current_origin"] = cur_prof or init_prof
                    rec["origin_hwnd"] = int((rec["current_origin"] or {}).get("hwnd") or 0)
                    rec["task_hwnds"] = self._restore_task_windows(item)
                    rec["task_pids"] = {int(pid) for pid in (item.get("task_pids") or []) if int(pid) > 0}
                    self._restore_captions(rec, item)
                    rec["last_task_touch_mono"] = now
                    rec["gap_baseline_input_tick"] = base_tick
                    loaded_any = True
            if not loaded_any:
                p.unlink(missing_ok=True)
        except Exception:
            pass

    def export_session_state(self) -> dict[str, Any]:
        """Export live per-session dual-slot archives + lease holder so gui_recover hot-reload preserves them."""
        with self._lock:
            sessions_map = {sid: self._serialize_session_locked(rec) for sid, rec in self._sessions.items()}
            primary = self._active_view_session_locked()
            prim_s = self._serialize_session_locked(primary) if primary is not None else None
            return {
                "schema_version": 2,
                "lease_holder": self._lease_holder,
                "handoff_origin_profile": (
                    dict(self._handoff_origin_profile) if isinstance(self._handoff_origin_profile, dict) else None
                ),
                "sessions": sessions_map,
                # Backward-compatible top-level mirror
                "big_task_active": bool(prim_s["big_task_active"]) if prim_s else False,
                "session_active": bool(prim_s["session_active"]) if prim_s else False,
                "task_suspended": bool(prim_s["task_suspended"]) if prim_s else False,
                "handoff_mode": prim_s["handoff_mode"] if prim_s else "external",
                "task_label": prim_s["task"] if prim_s else "",
                "app_caption": prim_s["app_caption"] if prim_s else "",
                "initial_origin": prim_s["initial_origin"] if prim_s else None,
                "current_origin": prim_s["current_origin"] if prim_s else None,
                "origin_hwnd": prim_s["origin_hwnd"] if prim_s else 0,
                "task_hwnds": prim_s["task_hwnds"] if prim_s else [],
                "task_pids": prim_s["task_pids"] if prim_s else [],
                "gap_baseline_input_tick": prim_s["gap_baseline_input_tick"] if prim_s else 0,
                "last_gap_user_input_tick": prim_s["last_gap_user_input_tick"] if prim_s else 0,
                "op_start_input_tick": prim_s["op_start_input_tick"] if prim_s else 0,
                "suppress_restore": prim_s["suppress_restore"] if prim_s else False,
                "focus_restored": prim_s["focus_restored"] if prim_s else False,
            }

    def import_session_state(self, state: dict[str, Any] | None) -> bool:
        """Restore exported multi-session (or legacy v1) dual-slot archives right after gui_recover hot-reload."""
        if not isinstance(state, dict):
            return False
        raw_sessions = state.get("sessions")
        if isinstance(raw_sessions, dict) and raw_sessions:
            items = {normalize_session_id(k): v for k, v in raw_sessions.items() if isinstance(v, dict)}
        elif state.get("big_task_active") or state.get("origin_hwnd"):
            items = {"default": state}
        else:
            return False
        if not items:
            return False

        any_suspended = False
        now = time.monotonic()
        with self._lock:
            self._sessions.clear()
            for sid, s in items.items():
                if not (s.get("big_task_active") or s.get("origin_hwnd") or s.get("session_active")):
                    continue
                rec = self._new_session_record(sid)
                rec["big_task_active"] = bool(s.get("big_task_active"))
                rec["session_active"] = bool(s.get("session_active"))
                rec["task_suspended"] = bool(s.get("task_suspended"))
                hm = str(s.get("handoff_mode") or "external")
                rec["handoff_mode"] = hm if hm in ("external", "user_assist") else "external"
                self._restore_captions(rec, s)
                rec["initial_origin"] = dict(s["initial_origin"]) if isinstance(s.get("initial_origin"), dict) else None
                rec["current_origin"] = dict(s["current_origin"]) if isinstance(s.get("current_origin"), dict) else None
                rec["origin_hwnd"] = int(s.get("origin_hwnd") or (rec["current_origin"] or {}).get("hwnd") or 0)
                rec["task_hwnds"] = self._restore_task_windows(s)
                rec["task_pids"] = {int(pid) for pid in (s.get("task_pids") or []) if int(pid) > 0}
                rec["gap_baseline_input_tick"] = int(s.get("gap_baseline_input_tick") or 0)
                rec["last_gap_user_input_tick"] = int(s.get("last_gap_user_input_tick") or 0)
                rec["op_start_input_tick"] = int(s.get("op_start_input_tick") or 0)
                rec["suppress_restore"] = bool(s.get("suppress_restore"))
                rec["focus_restored"] = bool(s.get("focus_restored"))
                rec["last_task_touch_mono"] = now
                if rec["session_active"]:
                    rec["session_last_touch"] = now
                if rec["big_task_active"] and rec["task_suspended"]:
                    rec["suspended_owner"] = self.tasks.begin(sid, retain=True)
                    any_suspended = True
                self._sessions[sid] = rec

            lh = state.get("lease_holder")
            if isinstance(lh, str) and normalize_session_id(lh) in self._sessions:
                lsid = normalize_session_id(lh)
                if not self._sessions[lsid]["task_suspended"]:
                    self._lease_holder = lsid
                    self._lease_acquired_mono = now
                    self._lease_last_touch_mono = now
            ho = state.get("handoff_origin_profile")
            if isinstance(ho, dict) and int(ho.get("hwnd") or 0) > 0:
                self._handoff_origin_profile = dict(ho)
                self._handoff_origin_expires = now + 10.0

        if any_suspended:
            self._ensure_ui_started(for_gap_watcher=True)
            self._notify_ui()
            self._schedule_orphan_listener_timer()
        return bool(self._sessions)

    def _cancel_orphan_listener_timer_locked(self) -> None:
        if self._orphan_listener_timer is not None:
            try:
                self._orphan_listener_timer.cancel()
            except Exception:
                pass
            self._orphan_listener_timer = None

    def _schedule_orphan_listener_timer(self) -> None:
        with self._lock:
            self._cancel_orphan_listener_timer_locked()
            suspended = [r for r in self._sessions.values() if r["big_task_active"] and r["task_suspended"]]
            if not suspended:
                return
            now = time.monotonic()
            min_rem = min(
                max(0.05, float(self.orphan_listener_timeout_s) - max(0.0, now - float(r["last_task_touch_mono"] or now)))
                for r in suspended
            )
            delay_s = max(0.2, min_rem + 0.05)
            t = threading.Timer(delay_s, self._on_orphan_listener_timeout)
            t.daemon = True
            self._orphan_listener_timer = t
            t.start()

    def _on_orphan_listener_timeout(self) -> None:
        reschedule = False
        cleaned = False
        now = time.monotonic()
        with self._lock:
            self._orphan_listener_timer = None
            if self._active_ops > 0:
                reschedule = self._has_any_suspended_locked()
            else:
                for sid, rec in list(self._sessions.items()):
                    if not (rec["big_task_active"] and rec["task_suspended"]):
                        continue
                    elapsed = now - float(rec["last_task_touch_mono"] or now)
                    if elapsed >= self.orphan_listener_timeout_s:
                        # A name may have been reused since the handoff. A
                        # recovered on-disk archive has no live owner to end.
                        self.tasks.end(rec.get("suspended_owner"))
                        self._clear_session_archive_locked(rec)
                        cleaned = True
                if cleaned:
                    self._prune_sessions_locked()
                    self._save_focus_snapshot_locked()
                reschedule = self._has_any_suspended_locked()
        if reschedule:
            self._schedule_orphan_listener_timer()
        if cleaned:
            self._notify_ui()
            self.tasks.collect()

    def _track_gap_input_locked(self, rec, profile, last_tick):
        # Even a click in a handoff window consumes its input timestamp. A
        # subsequent programmatic popup must not inherit that click on resume.
        if last_tick:
            rec["last_gap_user_input_tick"] = last_tick
        if rec["handoff_mode"] == "user_assist" and self._is_task_window_locked(profile, rec=rec):
            return False
        # A verified choice during a suspended gap becomes the new return
        # target. Do not count that same event as a later conflicting input.
        if last_tick:
            rec["op_start_input_tick"] = last_tick
        rec.pop("user_reselected", None)
        rec["current_origin"] = dict(profile)
        rec["origin_hwnd"] = int(profile["hwnd"])
        rec["focus_restored"] = False
        return True

    def _reconcile_gap_user_activity_locked(
        self,
        rec: dict[str, Any],
        *,
        _force_real_input: bool | None = None,
    ) -> bool:
        """
        Before resuming AI control from a suspended gap, check whether real user input occurred
        since entering the gap and refresh `rec['current_origin']` if the foreground window is eligible.
        """
        if not rec["big_task_active"]:
            return False
        if _force_real_input is None:
            is_real, last_tick, _age = win32_input.has_real_user_input_since(
                rec["last_gap_user_input_tick"] or rec["gap_baseline_input_tick"],
                ai_grace_ms=120,
                max_age_ms=None,
            )
        else:
            is_real = bool(_force_real_input)
            last_tick = win32_input.get_tick_count()
        if not is_real:
            return False
        try:
            fg = int(user32.GetForegroundWindow() or 0)
        except Exception:
            fg = 0
        if not fg or self._is_own_overlay_hwnd(fg):
            return False
        prof = self._capture_origin_profile_locked(fg, source="user_gap")
        return bool(prof) and self._track_gap_input_locked(rec, prof, last_tick)

    def on_gap_foreground_event(self, fg_hwnd: int, *, _force_real_input: bool | None = None,
                                _event_tick: int | None = None) -> bool:
        """
        Event-driven gap foreground tracker (called by Win32 EVENT_SYSTEM_FOREGROUND while suspended).
        Updates `current_origin` in memory ONLY when real physical user input drove the window switch
        and no other session is actively holding the desktop lease.
        """
        if not fg_hwnd:
            return False
        with self._lock:
            if self._paused or self._is_own_overlay_hwnd(int(fg_hwnd)):
                return False
            if self._lease_holder is not None:
                # Remember an intervening user choice even if the user later
                # switches back or our next input supersedes GetLastInputInfo.
                rec = self._sessions.get(self._lease_holder)
                if rec:
                    real = _force_real_input
                    if real is None and rec.get("op_start_input_tick"):
                        real, tick, _ = win32_input.has_real_user_input_since(
                            rec["op_start_input_tick"], ai_grace_ms=120, max_age_ms=1200)
                        if _event_tick is not None and win32_input._tick_diff_ms(tick, _event_tick) > 0:
                            real = False
                    last = rec.get("last_activated")
                    if real and (not last or last[0] != fg_hwnd):
                        rec["user_reselected"] = True
                return False
            if self._active_ops > 0:
                return False
            suspended = [r for r in self._sessions.values() if r["big_task_active"] and r["task_suspended"]]
            if not suspended:
                return False
            prof = self._capture_origin_profile_locked(int(fg_hwnd), source="user_gap")
            updated_any = False
            for rec in suspended:
                if _force_real_input is None:
                    is_real, last_tick, _age = win32_input.has_real_user_input_since(
                        rec["last_gap_user_input_tick"] or rec["gap_baseline_input_tick"],
                        ai_grace_ms=120,
                        max_age_ms=1500,
                    )
                else:
                    is_real = bool(_force_real_input)
                    last_tick = win32_input.get_tick_count()
                if not is_real:
                    continue
                # Queued WinEvents may predate the latest input sample.
                if _event_tick is not None and win32_input._tick_diff_ms(last_tick, _event_tick) > 0:
                    # A release may follow activation while the callback is queued.
                    if int(user32.GetForegroundWindow() or 0) != int(fg_hwnd):
                        continue
                if not prof:
                    if rec["handoff_mode"] == "user_assist" and fg_hwnd in rec["task_hwnds"] and last_tick:
                        rec["last_gap_user_input_tick"] = last_tick
                    continue
                if self._track_gap_input_locked(rec, prof, last_tick):
                    updated_any = True
            return updated_any

    def _select_return_target(
        self,
        current_prof: dict[str, Any] | None,
        initial_prof: dict[str, Any] | None,
        *,
        anti_collision_since_tick: int = 0,
    ) -> tuple[int, str]:
        """
        Resolve dual-slot return target with full validation & anti-collision guard:
          1. Prefer `current_origin` (latest user-operated window).
             - already_foreground -> no-op
             - minimized -> respect user, NEVER pop up or fallback
             - missing/reused -> fallback to `initial_origin` (if alive, visible, not minimized)
          2. Pre-return anti-collision check: if user actively typed/clicked within last 800ms, yield.
        """
        target = 0
        reason = "no_origin"

        st_cur, h_cur = self._validate_origin_profile(current_prof)
        if st_cur == "already_foreground":
            return 0, "already_foreground"
        if st_cur == "minimized":
            return 0, "user_minimized"
        if st_cur == "valid":
            target = h_cur
            reason = "current_origin"
        elif st_cur in ("missing", "reused"):
            same_as_cur = (
                isinstance(initial_prof, dict)
                and isinstance(current_prof, dict)
                and int(initial_prof.get("hwnd") or 0) == int(current_prof.get("hwnd") or 0)
            )
            if initial_prof and not same_as_cur:
                st_init, h_init = self._validate_origin_profile(initial_prof)
                if st_init == "already_foreground":
                    return 0, "already_foreground"
                if st_init == "minimized":
                    return 0, "initial_minimized"
                if st_init == "valid":
                    target = h_init
                    reason = "fallback_initial_origin"
                else:
                    return 0, f"origin_{st_init}"
            else:
                return 0, f"origin_{st_cur}"

        if not target:
            return 0, reason

        # Pre-return anti-collision guard: never yank focus if the human is actively typing/clicking right now
        if anti_collision_since_tick:
            ms_real = win32_input.ms_since_last_real_user_input(since_tick=anti_collision_since_tick, ai_grace_ms=120)
            if ms_real is not None:
                return 0, "user_actively_typing" if ms_real < 800 else "user_selected_window"

        return target, reason

    @staticmethod
    def _foreground_identity():
        try:
            hwnd = int(user32.GetForegroundWindow() or 0)
            pid = desktop_scope.window_pid(hwnd) if hwnd else 0
            return hwnd, pid, desktop_scope.get_process_create_time(pid) if pid else 0
        except Exception:
            return 0, 0, 0

    def note_foreground(self, sid, hwnd):
        """Record an actual activation, never a window merely included in a read."""
        with self._lock:
            rec = self._sessions.get(sid)
            if self._lease_holder == sid and rec and self.tasks.valid_call(sid):
                observed = self._foreground_identity()
                rec["last_activated"] = observed if hwnd and observed[0] == hwnd else (0, 0, 0)

    def _guard_return_locked(self, rec, current, initial):
        # Carry a ticket in the *copies* used for return, never the saved origin.
        expected = None if rec.get("user_reselected") else rec.get("last_activated")
        ticket = (self._foreground_epoch, self._foreground_identity(), expected, rec.get("op_start_input_tick"))
        for profile in (current, initial):
            if profile:
                profile["_return_ticket"] = ticket

    def _return_still_valid(self, profile):
        guard = (profile or {}).get("_return_ticket")
        if not guard:
            return False
        epoch, captured, expected, since = guard
        return (epoch == self._foreground_epoch and self._lease_holder is None
                and self._foreground_identity() == captured
                and expected is not None and all(expected) and expected == captured
                and (not since or win32_input.ms_since_last_real_user_input(since_tick=since) is None))

    def _dispatch_focus_restore(self, target_hwnd: int, *, sync: bool = False, profiles=()) -> bool:
        if not target_hwnd or self.is_cancelled():
            return False
        cb = self._focus_restore_callback
        if cb is None:
            return False
        profile = next((p for p in profiles if p and p.get("hwnd") == target_hwnd), None)

        def restore():
            try:
                with self._lock:
                    if (self.is_cancelled() or self._returning or self._lease_holder is not None
                            or not self._return_still_valid(profile)):
                        return False
                    if (not profile or not profile.get("pid") or not profile.get("proc_create_time")
                            or self._validate_origin_profile(profile)[0] != "valid"
                            or desktop_scope.get_process_create_time(profile["pid"]) != profile["proc_create_time"]):
                        return False
                    if not self._return_still_valid(profile):
                        return False
                    self._returning = True
                reached = False

                def check():
                    nonlocal reached
                    with self._lock:
                        self.check_cancelled()
                        pid, created = profile["pid"], profile["proc_create_time"]
                        if (desktop_scope.window_pid(target_hwnd) != pid
                                or desktop_scope.get_process_create_time(pid) != created
                                or self._foreground_epoch != profile["_return_ticket"][0]
                                or self._lease_holder is not None or self._successor is not None):
                            raise TargetChangedError()
                        if self._foreground_identity() == (target_hwnd, pid, created):
                            reached = True
                        elif reached or not self._return_still_valid(profile):
                            raise TargetChangedError()

                previous = getattr(_request, "return_guard", None)
                _request.return_guard = check
                try:
                    return bool(cb(target_hwnd))
                finally:
                    _request.return_guard = previous
                    with self._lock:
                        self._returning = False
                        self._lease_cond.notify_all()
            except Exception:
                return False

        if sync:
            return restore()
        threading.Thread(target=restore, name="win-gui-focus-restore", daemon=True).start()
        return True

    def restore_origin_focus_now(self, session_id: str | None = None) -> bool:
        """Immediately restore focus to the session's resolved dual-slot origin window (if eligible)."""
        with self._lock:
            if self.is_cancelled():
                return False
            sid = self._resolve_target_session_id_locked(session_id)
            rec = self._sessions.get(sid)
            if not self.tasks.valid_call(sid) or self._lease_active_ops:
                return False
            if rec is None or rec["suppress_restore"] or rec["focus_restored"]:
                return False
            if self._lease_holder is not None and self._lease_holder != sid:
                return False
            if win32_input.has_held_inputs(sid):
                return False
            if self._lease_waiters:
                self._stash_handoff_origin_locked(rec, time.monotonic())
                self.tasks.detach(sid)
                self._clear_session_archive_locked(rec)
                if self._lease_holder == sid and self._lease_active_ops == 0:
                    self._lease_holder = None
                    self._lease_cond.notify_all()
                self._prune_sessions_locked()
                self._save_focus_snapshot_locked()
                return False
            cur_prof = dict(rec["current_origin"]) if isinstance(rec["current_origin"], dict) else None
            init_prof = dict(rec["initial_origin"]) if isinstance(rec["initial_origin"], dict) else None
            if cur_prof is None and rec["origin_hwnd"]:
                cur_prof = {"hwnd": rec["origin_hwnd"], "pid": 0, "proc_create_time": 0}
            since_tick = rec["op_start_input_tick"]
            if not cur_prof and not init_prof:
                return False
            self._guard_return_locked(rec, cur_prof, init_prof)
            rec["focus_restored"] = True
            self.tasks.detach(sid)
            self._clear_session_archive_locked(rec, keep_task_label=True)
            if self._lease_holder == sid and self._lease_active_ops == 0:
                self._lease_holder = None
                self._lease_acquired_mono = 0.0
                self._lease_last_touch_mono = 0.0
                self._lease_cond.notify_all()
            self._prune_sessions_locked()
            if not self._has_any_suspended_locked():
                self._cancel_orphan_listener_timer_locked()
            self._save_focus_snapshot_locked()
        target, _reason = self._select_return_target(cur_prof, init_prof, anti_collision_since_tick=since_tick)
        return self._dispatch_focus_restore(target, sync=True, profiles=(cur_prof, init_prof)) if target else False

    def _maybe_finish_idle_burst_locked(
        self,
        now: float,
        *,
        paused: bool,
        sid: str | None = None,
        restore: bool | None = None,
    ) -> tuple[int, dict[str, Any] | None, dict[str, Any] | None, int]:
        """
        Called once a non-suspended burst/session transitions to fully idle.
        Clears burst task/app caption, releases desktop lease, and returns
        (target_hint, cur_prof, init_prof, since_tick).
        Never clears or restores if the session is explicitly suspended (`task_suspended=True`),
        and skips focus restore if another session is queued waiting for the desktop.
        """
        target_sid = sid if sid is not None else self._lease_holder
        if target_sid is None:
            for k, r in self._sessions.items():
                if not r["task_suspended"] and (
                    r["origin_hwnd"] or r["current_origin"] or r["initial_origin"] or r["task_had_activity"] or r["app_caption"] or r["session_active"]
                ):
                    target_sid = k
                    break
        if target_sid is None:
            return 0, None, None, 0
        rec = self._sessions.get(target_sid)
        if rec is None or rec["task_suspended"] or not self._release_inputs_locked(target_sid):
            return 0, None, None, 0

        rec["session_active"] = False
        rec["session_last_touch"] = 0.0
        rec["big_task_active"] = False
        if rec["task_had_activity"]:
            rec["task_label"] = ""
            rec["task_had_activity"] = False
        rec["app_caption"] = ""

        cur_prof = None
        init_prof = None
        since_tick = rec["op_start_input_tick"]
        target_hint = 0

        if self._lease_waiters:
            # Hand off directly to queued session without flashing focus back to editor
            self._stash_handoff_origin_locked(rec, now)
        elif (
            (self.restore_focus if restore is None else restore)
            and not paused
            and not self._cancel_event.is_set()
            and not rec["suppress_restore"]
            and (rec["current_origin"] or rec["initial_origin"] or rec["origin_hwnd"])
            and not rec["focus_restored"]
        ):
            cur_prof = dict(rec["current_origin"]) if isinstance(rec["current_origin"], dict) else (
                {"hwnd": rec["origin_hwnd"], "pid": 0, "proc_create_time": 0} if rec["origin_hwnd"] else None
            )
            init_prof = dict(rec["initial_origin"]) if isinstance(rec["initial_origin"], dict) else None
            self._guard_return_locked(rec, cur_prof, init_prof)
            target_hint = int((cur_prof or init_prof or {}).get("hwnd") or 0)
            rec["focus_restored"] = True

        self._clear_session_archive_locked(rec, keep_task_label=bool(rec["task_label"] and not rec["task_had_activity"]))
        if self._lease_holder == target_sid and self._lease_active_ops == 0:
            self._lease_holder = None
            self._lease_acquired_mono = 0.0
            self._lease_last_touch_mono = 0.0
            self._lease_cond.notify_all()
        self._prune_sessions_locked()
        if not self._has_any_suspended_locked():
            self._cancel_orphan_listener_timer_locked()
        self._save_focus_snapshot_locked()
        return target_hint, cur_prof, init_prof, since_tick

    def is_session_active(self, session_id: str | None = None) -> bool:
        with self._lock:
            rec = self._active_view_session_locked(session_id)
            return bool(rec and rec["session_active"])

    def is_big_task_active(self, session_id: str | None = None) -> bool:
        with self._lock:
            rec = self._active_view_session_locked(session_id)
            return bool(rec and rec["big_task_active"])

    def start_task(
        self,
        task: str | None = None,
        *,
        app_hint: str | None = None,
        suppress_focus_restore: bool = False,
        handoff_mode: str | None = None,
        session_id: str | None = None,
        lease_wait_ms: int | None = None,
        execution_mode: str | None = None,
    ) -> dict[str, Any]:
        """
        Begin (or resume from suspended gap) a continuous multi-turn Big Task Session
        for `session_id`, acquiring the exclusive Desktop Lease and tracking a per-session
        dual-slot origin window archive until `suspend_task()` or `end_task()`.
        """
        self.check_cancelled()
        started_ui = self._ensure_ui_started()
        sid = normalize_session_id(session_id)
        with self._lock:
            self._acquire_lease_locked(sid, wait_ms=lease_wait_ms, task_hint=task)
            self.tasks.begin(sid, retain=True, mode=execution_mode)
            now = time.monotonic()
            rec = self._get_session_locked(sid, create=True)
            assert rec is not None
            was_suspended = rec["big_task_active"] and rec["task_suspended"]
            was_inactive = (not rec["session_active"]) and (self._lease_active_ops == 0)

            if was_suspended:
                self._reconcile_gap_user_activity_locked(rec)
                rec.pop("suspended_owner", None)
                rec["task_suspended"] = False
                rec["session_active"] = True
                rec["session_last_touch"] = now
                self._arm_ts = now
                self._esc_press_times.clear()
                self._phys_mouse_samples.clear()
                rec["op_start_input_tick"] = win32_input.get_system_last_input_tick()
            elif was_inactive:
                self._arm_ts = now
                self._esc_press_times.clear()
                self._phys_mouse_samples.clear()
                rec["task_hwnds"].clear()
                rec["task_pids"].clear()
                rec["initial_origin"] = None
                rec["current_origin"] = None
                rec["origin_hwnd"] = 0
                rec["focus_restored"] = False
                rec["op_start_input_tick"] = win32_input.get_system_last_input_tick()
                if not suppress_focus_restore:
                    prof = self._consume_handoff_origin_locked(now, rec)
                    if prof is None:
                        try:
                            fg = int(user32.GetForegroundWindow() or 0)
                        except Exception:
                            fg = 0
                        prof = self._capture_origin_profile_locked(fg, source="initial")
                    if prof:
                        rec["initial_origin"] = prof
                        rec["current_origin"] = dict(prof)
                        rec["origin_hwnd"] = int(prof["hwnd"])
                rec["suppress_restore"] = bool(suppress_focus_restore)
            elif suppress_focus_restore:
                rec["suppress_restore"] = True

            if handoff_mode in ("external", "user_assist"):
                rec["handoff_mode"] = handoff_mode
            rec["big_task_active"] = True
            rec["session_active"] = True
            rec["task_suspended"] = False
            rec["session_last_touch"] = now
            rec["last_task_touch_mono"] = now
            rec["last_foreground_op_ts"] = now
            rec["last_activity_ts"] = now
            self._lease_last_touch_mono = now
            self._last_activity_ts = now
            self._fade_out_until = 0.0
            self._fade_caption = ""
            self._resumed_banner_until = 0.0
            if task is not None:
                cleaned = str(task).strip()
                if cleaned:
                    if len(cleaned) > 32:
                        cleaned = cleaned[:31] + "…"
                    rec["task_label"] = cleaned
                    rec["task_had_activity"] = True
            if app_hint:
                cleaned_app = str(app_hint).strip()
                if cleaned_app:
                    rec["app_caption"] = cleaned_app[:24]
            self._last_pill_sig = None
            self._save_focus_snapshot_locked()
        self._notify_ui()
        if not started_ui:
            self._schedule_idle_restore_fallback()
        return self.status(session_id=sid)

    def suspend_task(
        self,
        task: str | None = None,
        *,
        handoff_mode: str = "external",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Transition `session_id`'s big task into a clean suspended wait gap:
          - Immediately releases the Desktop Lease so other sessions can work during the gap!
          - Smoothly fades out HUD & unhooks Esc when no other session takes over
          - Preserves this session's dual-slot origin archive independently of other sessions
          - Arms zero-polling Win32 EVENT_SYSTEM_FOREGROUND gap tracking while desktop is idle
        """
        hm = str(handoff_mode or "external").strip().lower()
        if hm not in ("external", "user_assist"):
            raise ValueError("handoff_mode must be 'external' or 'user_assist'.")
        self._ensure_ui_started(for_gap_watcher=True)
        with self._lock:
            if stopped := self.cancellation_payload():
                return stopped
            now = time.monotonic()
            sid = self._resolve_target_session_id_locked(session_id)
            self.tasks.check()
            if self._lease_holder == sid and self._lease_active_ops:
                return self._build_busy_payload_locked(sid, waited_ms=0)
            if problem := self._handoff_input_error(sid):
                return problem
            suspended_owner = self.tasks.try_handoff(sid, retain=True)
            if suspended_owner is None:
                return {"ok": False, "error_code": "TASK_BUSY", "task_suspended": False,
                        "error": "Another operation is running. Wait for it to finish before handing off."}
            if not self._release_inputs_locked(sid):
                return self._release_error()
            rec = self._get_session_locked(sid, create=True)
            assert rec is not None
            if self._idle_restore_timer is not None and self._lease_holder == sid:
                try:
                    self._idle_restore_timer.cancel()
                except Exception:
                    pass
                self._idle_restore_timer = None
            if not rec["big_task_active"] and not rec["initial_origin"] and not rec["current_origin"]:
                try:
                    fg = int(user32.GetForegroundWindow() or 0)
                except Exception:
                    fg = 0
                prof = self._capture_origin_profile_locked(fg, source="initial")
                if prof:
                    rec["initial_origin"] = prof
                    rec["current_origin"] = dict(prof)
                    rec["origin_hwnd"] = int(prof["hwnd"])
                    rec["focus_restored"] = False
            prev_caption = rec["task_label"] or rec["app_caption"] or ""
            if task is not None:
                cleaned = str(task).strip()
                if cleaned:
                    if len(cleaned) > 32:
                        cleaned = cleaned[:31] + "…"
                    rec["task_label"] = cleaned
                    rec["task_had_activity"] = True
            rec["big_task_active"] = True
            rec["session_active"] = False
            rec["session_last_touch"] = 0.0
            rec["suspended_owner"] = suspended_owner
            rec["task_suspended"] = True
            rec["handoff_mode"] = hm
            rec["last_task_touch_mono"] = now
            rec["last_activity_ts"] = 0.0
            sys_tick = win32_input.get_system_last_input_tick()
            ai_tick, _ = win32_input.last_ai_input_info()
            rec["gap_baseline_input_tick"] = sys_tick or ai_tick or win32_input.get_tick_count()
            if not rec["op_start_input_tick"]:
                rec["op_start_input_tick"] = rec["gap_baseline_input_tick"]
            rec["last_gap_user_input_tick"] = 0

            # Release desktop lease immediately so queued/other sessions can operate during the gap!
            was_holder = self._lease_holder == sid
            if was_holder:
                self._lease_holder = None
                self._lease_acquired_mono = 0.0
                self._lease_last_touch_mono = 0.0
                self._lease_active_ops = 0
                self._last_activity_ts = 0.0
                if self._hud_visible and not self._paused and not self._lease_waiters:
                    self._fade_caption = prev_caption
                    self._fade_out_until = now + 0.35
                else:
                    self._fade_caption = ""
                    self._fade_out_until = 0.0
                self._last_pill_sig = None
                self._lease_cond.notify_all()
            self._save_focus_snapshot_locked()
        self._notify_ui()
        self._schedule_orphan_listener_timer()
        return {"ok": True, "session_id": sid, "task_suspended": True, "handoff_mode": hm, "lease_released": was_holder, **self.status(session_id=sid)}

    def heartbeat(self, session_id: str | None = None) -> None:
        """
        Keep THIS session's active Task Session / suspended archive (and lease ONLY if it is the holder)
        alive during read-only observe steps. Never pops up HUD when idle, and never renews another session's lease.
        """
        resched_orphan = False
        with self._lock:
            now = time.monotonic()
            sid = self._resolve_target_session_id_locked(session_id) if session_id is None else normalize_session_id(session_id)
            rec = self._sessions.get(sid)
            if not self.tasks.valid_call(sid) or rec is None or win32_input.has_held_inputs(sid):
                return
            if not (rec["session_active"] or rec["big_task_active"] or self._lease_holder == sid):
                return
            if rec["big_task_active"]:
                rec["last_task_touch_mono"] = now
                if rec["task_suspended"]:
                    resched_orphan = True
                    if (now - self._last_snapshot_write_mono) >= 600.0:
                        self._save_focus_snapshot_locked()
            if rec["session_active"]:
                rec["session_last_touch"] = now
            if self._lease_holder == sid:
                self._lease_last_touch_mono = now
                if rec["session_active"] or self._hud_visible or self._active_ops > 0:
                    self._last_activity_ts = now
                    rec["last_activity_ts"] = now
        if resched_orphan:
            self._schedule_orphan_listener_timer()

    def end_task(
        self,
        *,
        restore_focus: bool | None = None,
        settle_ms: int = 0,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """
        End `session_id`'s Big Task Session: fade HUD (~350ms), release its Desktop Lease,
        clear its dual-slot archive, and restore focus once to its resolved return window
        (skipping focus restore and handing off origin cleanly if another session is queued).
        """
        cur_prof = None
        init_prof = None
        since_tick = 0
        want_restore_now = False
        skip_reason: str | None = None
        with self._lock:
            if stopped := self.cancellation_payload():
                return stopped
            now = time.monotonic()
            sid = self._resolve_target_session_id_locked(session_id)
            if problem := self._prepare_handoff_locked(sid):
                return problem
            self.tasks.end(self.tasks.lookup(sid))
            rec = self._sessions.get(sid)
            was_active = bool(rec and rec["session_active"])
            was_big = bool(rec and (rec["big_task_active"] or rec["session_active"] or rec["task_suspended"]))
            was_holder = self._lease_holder == sid

            if was_holder and self._idle_restore_timer is not None:
                try:
                    self._idle_restore_timer.cancel()
                except Exception:
                    pass
                self._idle_restore_timer = None

            prev_caption = (rec["task_label"] or rec["app_caption"] or "") if rec else ""
            if rec is not None:
                if rec["big_task_active"] and rec["task_suspended"]:
                    self._reconcile_gap_user_activity_locked(rec)
                if restore_focus is False:
                    rec["suppress_restore"] = True
                want_restore = self.restore_focus if restore_focus is None else bool(restore_focus)
                if self._lease_holder is not None and self._lease_holder != sid:
                    skip_reason = "desktop_held_by_other_session"
                elif was_holder and self._lease_waiters:
                    # Direct anti-flicker handoff to queued session
                    if want_restore and not self._paused and not self._cancel_event.is_set() and not rec["suppress_restore"]:
                        self._stash_handoff_origin_locked(rec, now)
                    skip_reason = "handed_off_to_queued_session"
                elif (
                    want_restore
                    and not self._paused
                    and not self._cancel_event.is_set()
                    and not rec["suppress_restore"]
                    and (rec["current_origin"] or rec["initial_origin"] or rec["origin_hwnd"])
                    and not rec["focus_restored"]
                ):
                    cur_prof = dict(rec["current_origin"]) if isinstance(rec["current_origin"], dict) else (
                        {"hwnd": rec["origin_hwnd"], "pid": 0, "proc_create_time": 0} if rec["origin_hwnd"] else None
                    )
                    init_prof = dict(rec["initial_origin"]) if isinstance(rec["initial_origin"], dict) else None
                    since_tick = rec["op_start_input_tick"] or rec["gap_baseline_input_tick"]
                    self._guard_return_locked(rec, cur_prof, init_prof)
                    want_restore_now = True
                    rec["focus_restored"] = True
                self._clear_session_archive_locked(rec)

            if was_holder:
                self._lease_holder = None
                self._lease_acquired_mono = 0.0
                self._lease_last_touch_mono = 0.0
                self._lease_active_ops = 0
                self._last_activity_ts = 0.0
                if self._hud_visible and not self._paused and not self._lease_waiters:
                    self._fade_caption = prev_caption
                    self._fade_out_until = now + 0.35
                else:
                    self._fade_caption = ""
                    self._fade_out_until = 0.0
                self._last_pill_sig = None
                self._lease_cond.notify_all()

            self._prune_sessions_locked()
            if not self._has_any_suspended_locked():
                self._cancel_orphan_listener_timer_locked()
            self._save_focus_snapshot_locked()

        self._notify_ui()

        restored = False
        restore_reason = skip_reason or ("suppressed_or_disabled" if not want_restore_now else "no_origin")
        restored_wid: str | None = None
        if want_restore_now:
            clamped_settle = max(0, min(1000, int(settle_ms or 0)))
            if clamped_settle > 0:
                try:
                    self.interruptible_sleep(clamped_settle / 1000.0)
                except UserCancelledError:
                    want_restore_now = False
                    restore_reason = "user_cancelled"
        if want_restore_now:
            target_hwnd, restore_reason = self._select_return_target(
                cur_prof, init_prof, anti_collision_since_tick=since_tick
            )
            if target_hwnd and not self._return_still_valid(cur_prof or init_prof):
                restore_reason = "foreground_changed"
            elif target_hwnd:
                restored = self._dispatch_focus_restore(target_hwnd, sync=True, profiles=(cur_prof, init_prof))
                if restored:
                    restored_wid = f"w-{target_hwnd}"
                else:
                    restore_reason = "focus_callback_failed"
        return {
            "ok": True,
            "session_id": sid,
            "session_ended": was_active or was_big,
            "big_task_ended": was_big,
            "focus_restored": restored,
            "focus_restore_reason": restore_reason,
            "restored_window_id": restored_wid,
            **self.status(session_id=sid),
        }

    def _schedule_idle_restore_fallback(self) -> None:
        """Fallback timer for auto focus restore / watchdog when the Win32 HUD UI thread is disabled."""
        with self._lock:
            if self._idle_restore_timer is not None:
                try:
                    self._idle_restore_timer.cancel()
                except Exception:
                    pass
                self._idle_restore_timer = None
            holder = self._lease_holder
            rec = self._sessions.get(holder) if holder else self._active_view_session_locked()
            if rec is None or rec["task_suspended"]:
                return
            need_watchdog = bool(rec["session_active"])
            need_restore = self.restore_focus and bool(rec["current_origin"] or rec["initial_origin"] or rec["origin_hwnd"]) and (not rec["suppress_restore"])
            if not (need_watchdog or need_restore):
                return
            if need_watchdog:
                delay_s = max(0.05, min(self.session_watchdog_s, self.lease_ttl_s) + 0.05)
            else:
                delay_s = max(0.05, (self.idle_hide_ms + 80) / 1000.0)
            t = threading.Timer(delay_s, self._on_idle_restore_fallback)
            t.daemon = True
            self._idle_restore_timer = t
            t.start()

    def _on_idle_restore_fallback(self) -> None:
        target_hint = 0
        cur_prof = None
        init_prof = None
        since_tick = 0
        reschedule = False
        now = time.monotonic()
        with self._lock:
            self._idle_restore_timer = None
            holder = self._lease_holder
            rec = self._sessions.get(holder) if holder else self._active_view_session_locked()
            if rec is None or rec["task_suspended"] or self._lease_active_ops:
                return
            sid = rec["session_id"]
            if rec["session_active"]:
                latest = float(rec["session_last_touch"] or 0.0)
                due = now - latest >= min(self.session_watchdog_s, self.lease_ttl_s)
            else:
                latest = float(rec["last_activity_ts"] or self._last_activity_ts or 0.0)
                due = not latest or (now - latest) * 1000.0 >= self.idle_hide_ms
            # Observers and previews may postpone focus restore, never a
            # physical release. Retry a failed release without replaying DOWN.
            if (not due or self._reserved_locked(sid) or not self._release_inputs_locked(sid)
                    or self._active_ops or now < self._preview_until):
                reschedule = True
            else:
                if rec["session_active"] or rec["big_task_active"]:
                    self.tasks.end(self.tasks.lookup(sid), background=True)
                target_hint, cur_prof, init_prof, since_tick = self._maybe_finish_idle_burst_locked(
                    now, paused=self._paused, sid=sid)
        if reschedule:
            self._schedule_idle_restore_fallback()
        elif target_hint:
            target, _reason = self._select_return_target(cur_prof, init_prof, anti_collision_since_tick=since_tick)
            if target:
                self._dispatch_focus_restore(target, sync=False, profiles=(cur_prof, init_prof))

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
        orphan_listener_timeout_s: float | None = None,
        cancel_window_s: float | None = None,
        resume_cooldown_s: float | None = None,
        lease_wait_ms: int | None = None,
        lease_ttl_s: float | None = None,
        persist: bool = True,
        execution_mode: str | None = None,
        mode_scope: str = "default",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.tasks.check()
            if execution_mode is not None:
                if execution_mode not in ("foreground", "background"):
                    raise ValueError("Use foreground or background.")
                sid = normalize_session_id(session_id)
                if mode_scope == "task":
                    self.tasks.begin(sid, mode=execution_mode)
                elif mode_scope == "session":
                    self.tasks.set_session_mode(sid, execution_mode)
                elif mode_scope == "default":
                    self.execution_mode = execution_mode
                else:
                    raise ValueError("Use task, session or default for mode_scope.")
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
                if not self.mouse_override:
                    self._phys_mouse_samples.clear()
            if mouse_override_px is not None:
                self.mouse_override_px = max(60, min(1000, int(mouse_override_px)))
            if idle_hide_ms is not None:
                self.idle_hide_ms = max(500, min(30000, int(idle_hide_ms)))
            if session_watchdog_s is not None:
                self.session_watchdog_s = max(0.4, min(180.0, float(session_watchdog_s)))
            if orphan_listener_timeout_s is not None:
                self.orphan_listener_timeout_s = max(1.0, min(86400.0, float(orphan_listener_timeout_s)))
            if cancel_window_s is not None:
                self.cancel_window_s = max(0.0, min(60.0, float(cancel_window_s)))
            if resume_cooldown_s is not None:
                self.resume_cooldown_s = max(0.0, min(30.0, float(resume_cooldown_s)))
            if lease_wait_ms is not None:
                self.lease_wait_ms = max(0, min(30000, int(lease_wait_ms)))
            if lease_ttl_s is not None:
                self.lease_ttl_s = max(0.5, min(300.0, float(lease_ttl_s)))
            self._last_pill_sig = None
        if persist and (mode_scope == "default" or any(value is not None for value in (
                hud_enabled, border_enabled, click_ripple, smooth_cursor, restore_focus, cancel_mode,
                mouse_override, mouse_override_px, idle_hide_ms, session_watchdog_s,
                orphan_listener_timeout_s, cancel_window_s, resume_cooldown_s, lease_wait_ms, lease_ttl_s))):
            self._save_preferences()
        self._notify_ui()
        return self.status(session_id=session_id)

    def _renew_cancel_signal_locked(self) -> bool:
        # The cleanup worker may still be queued. Do not let it release a
        # subsequent press, even if the resumed task reuses the same ID.
        owner = self._cancel_event.input_owner
        if owner is not None and not self._release_inputs_locked(owner):
            return False
        self._cancel_event = _CancelEvent()
        return True

    def _clear_expired_pause_locked(self, now: float | None = None) -> bool:
        """Auto-reset transient Esc/mouse cancel windows once `cancel_window_s` elapses."""
        if not self._paused:
            return False
        if self._pause_expires_at <= 0.0:
            return False  # Explicit manual pause stays locked until resumed
        t = time.monotonic() if now is None else now
        if t >= self._pause_expires_at:
            if not self._renew_cancel_signal_locked():
                self._pause_expires_at = t + 1.0
                return False
            self._paused = False
            self._pause_reason = None
            self._paused_at_mono = 0.0
            self._pause_expires_at = 0.0
            self._pause_banner_until = 0.0
            self._esc_press_times.clear()
            self._phys_mouse_samples.clear()
            self._last_pill_sig = None
            return True
        return False

    def status(self, session_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            self._clear_expired_pause_locked(now)
            lease_info = self._lease_status_locked(now)
            rec = self._active_view_session_locked(session_id)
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
            sessions_summary = [
                {
                    "session_id": r["session_id"],
                    "is_lease_holder": r["session_id"] == self._lease_holder,
                    "task": r["task_label"] or r["app_caption"] or None,
                    "session_active": bool(r["session_active"]),
                    "big_task_active": bool(r["big_task_active"]),
                    "task_suspended": bool(r["task_suspended"]),
                    "handoff_mode": r["handoff_mode"],
                    "initial_origin": self._compact_profile(r["initial_origin"]),
                    "current_origin": self._compact_profile(r["current_origin"]),
                }
                for r in self._sessions.values()
                if (
                    r["session_active"]
                    or r["big_task_active"]
                    or r["task_suspended"]
                    or r["session_id"] == self._lease_holder
                    or r["task_label"]
                )
            ]
            is_thinking = False
            border_active = False
            if rec is not None:
                sess_on = bool(rec["session_active"] and not rec["task_suspended"])
                last_a = float(rec.get("last_activity_ts") or self._last_activity_ts or 0.0)
                last_fg = float(rec.get("last_foreground_op_ts") or 0.0)
                is_thinking = bool(sess_on and self._active_ops == 0 and last_a > 0.0 and (now - last_a) >= self.thinking_delay_s)
                border_downgraded = bool(
                    sess_on
                    and self._active_mutating_ops == 0
                    and (
                        (last_fg > 0.0 and (now - last_fg) >= self.border_idle_fade_s)
                        or (last_fg <= 0.0 and last_a > 0.0 and (now - last_a) >= self.border_idle_fade_s)
                    )
                )
                border_active = bool(self.border_enabled and (self._active_mutating_ops > 0 or sess_on) and not self._paused and not border_downgraded)
            sid = rec["session_id"] if rec else normalize_session_id(session_id)
            owner = self.tasks.lookup(sid)
            mode, source = self.tasks.mode(sid, self.execution_mode)
            return {
                "ok": True,
                "task_generation": owner.generation if owner else None,
                "mode_scope": source,
                "default_execution_mode": self.execution_mode,
                "paused": self._paused,
                "pause_reason": self._pause_reason,
                "paused_seconds_ago": paused_ago,
                "pause_expires_in_s": expires_in,
                "resume_cooldown_remaining_s": cooldown_rem,
                "active_operations": self._active_ops,
                "session_id": (rec["session_id"] if rec is not None else normalize_session_id(session_id)),
                "session_active": bool(rec["session_active"]) if rec is not None else False,
                "big_task_active": bool(rec["big_task_active"]) if rec is not None else False,
                "task_suspended": bool(rec["task_suspended"]) if rec is not None else False,
                "handoff_mode": rec["handoff_mode"] if rec is not None else "external",
                "thinking": is_thinking,
                "border_active": border_active,
                "session_watchdog_s": self.session_watchdog_s,
                "orphan_listener_timeout_s": self.orphan_listener_timeout_s,
                "lease_wait_ms": self.lease_wait_ms,
                "lease_ttl_s": self.lease_ttl_s,
                "lease": lease_info,
                "sessions": sessions_summary,
                "task": (rec["task_label"] or rec["app_caption"] or None) if rec is not None else None,
                "task_explicit": (rec["task_label"] or None) if rec is not None else None,
                "status_text": (rec["status_text"] or None) if rec is not None else None,
                "current_action": self._current_action or None,
                "initial_origin": self._compact_profile(rec["initial_origin"]) if rec is not None else None,
                "current_origin": self._compact_profile(rec["current_origin"]) if rec is not None else None,
                "hud_enabled": self.hud_enabled,
                "border_enabled": self.border_enabled,
                "click_ripple": self.click_ripple,
                "smooth_cursor": self.smooth_cursor,
                "restore_focus": self.restore_focus,
                "cancel_mode": self.cancel_mode,
                "execution_mode": mode,
                "mouse_override": self.mouse_override,
                "mouse_override_px": self.mouse_override_px,
                "idle_hide_ms": self.idle_hide_ms,
                "cancel_window_s": self.cancel_window_s,
                "resume_cooldown_s": self.resume_cooldown_s,
                "capture_excluded": self._capture_excluded,
                "hooks_armed": self._hooks_armed,
                "gap_listener_armed": self._gap_listener_armed,
                "hud_visible": self._hud_visible,
                "ui_thread_alive": bool(self._ui_thread and self._ui_thread.is_alive()),
                "ui_lang": detect_ui_lang(),
                "preferences_path": str(preferences_path()),
            }

    # ------------------------------------------------------------------
    # Pause / Cancel / Resume Fence Logic
    # ------------------------------------------------------------------
    def _build_cancel_payload(self, reason: str | None = None) -> dict[str, Any]:
        if reason == "helper_reload":
            msg = "Desktop helpers reloaded. Inspect the target before continuing."
            return {"ok": False, "error_code": "HELPER_RELOADED", "reason": reason,
                    "do_not_retry": True, "error": msg, "message": msg}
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
        Trigger immediate emergency stop across ALL active & queued sessions:
        - Aborts active holder, clears desktop lease, wakes & aborts all queued waiters in <1 ms
        - Physical 'esc' / 'mouse_override': auto-resets after `cancel_window_s` (default 6s)
        - Explicit 'manual_pause': persists until resumed via gui_control(action='resume') or Ctrl+Alt+R
        """
        callbacks: list[Callable[[str], None]] = []
        with self._lock:
            if self._successor is not None:
                # A caller may have resolved the old bound method just before
                # the module swapped managers. Deliver the stop to the live one.
                return self._successor.trigger_cancel(reason, release_inputs=release_inputs)
            if self._paused and self._pause_reason == "manual_pause":
                reason = "manual_pause"
            now = time.monotonic()
            is_manual = reason == "manual_pause"
            self._paused = True
            self._pause_reason = reason
            self._paused_at_mono = now
            self._pause_token = object()
            self._paused_at_wall = time.time()
            self._pause_expires_at = 0.0 if is_manual else (now + self.cancel_window_s)
            self._pause_banner_until = (now + 2.4) if is_manual else 0.0
            self._resumed_banner_until = 0.0
            if self._idle_restore_timer is not None:
                try:
                    self._idle_restore_timer.cancel()
                except Exception:
                    pass
                self._idle_restore_timer = None
            self._cancel_orphan_listener_timer_locked()
            signal = self._cancel_event
            if release_inputs and self._lease_holder is not None:
                signal.input_owner = self._lease_holder
            if signal.reason in (None, "helper_reload") or is_manual:
                signal.reason = reason
            signal.set()
            self._lease_holder = None
            self._lease_acquired_mono = 0.0
            self._lease_last_touch_mono = 0.0
            self._lease_active_ops = 0
            self._handoff_origin_profile = None
            self._handoff_origin_expires = 0.0
            for rec in self._sessions.values():
                self._clear_session_archive_locked(rec)
                rec["suppress_restore"] = True
            self._sessions.clear()
            self._fade_out_until = 0.0
            self._fade_caption = ""
            self.tasks.expire(all_tasks=True)
            self._last_pill_sig = None
            self._save_focus_snapshot_locked()
            self._lease_cond.notify_all()
            callbacks = list(self._on_cancel_callbacks)
            payload = self._build_cancel_payload(reason)
            if not is_manual:
                payload["auto_reset_s"] = round(self.cancel_window_s, 2)

        # Release any stuck keys/mouse buttons off the hook thread
        if release_inputs:
            threading.Thread(target=self._cleanup_after_cancel, args=(reason, callbacks, signal), daemon=True).start()
        elif callbacks:
            for cb in callbacks:
                try:
                    cb(reason)
                except Exception:
                    pass
        self._notify_ui()
        return payload

    def _cleanup_after_cancel(self, reason: str, callbacks: list[Callable[[str], None]],
                              signal: _CancelEvent | None = None) -> None:
        def active():
            return self._successor is None and (signal is None or signal is self._cancel_event)

        try:
            win32_input.release_all_inputs(
                session_id=signal.input_owner if signal else None, active=active)
        except Exception:
            pass
        for cb in callbacks:
            if not active():
                break
            try:
                cb(reason)
            except Exception:
                pass
        self.tasks.collect()

    def resume(self, *, by_user_hotkey: bool = False, force: bool = False, expected=None) -> dict[str, Any]:
        """
        Clear the user-pause fence.
        Enforces `resume_cooldown_s` when called programmatically right after physical cancellation
        so a model cannot auto-resume in the exact same turn without waiting for user input.
        """
        with self._lock:
            self._clear_expired_pause_locked()
            if not self._paused:
                return {"ok": True, "resumed": False, "already_active": True, **self.status()}
            if expected is not None and expected is not self._pause_token:
                return {"ok": False, "resumed": False, "paused": True, "do_not_retry": True,
                        "error_code": "PAUSE_CHANGED",
                        "error": "A newer pause was requested. Wait for the user's next instruction."}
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
            if not self._renew_cancel_signal_locked():
                return {**self._release_error(), "paused": True, "resumed": False}
            self._paused = False
            self._pause_reason = None
            self._paused_at_mono = 0.0
            self._pause_expires_at = 0.0
            self._pause_banner_until = 0.0
            self._resumed_banner_until = now + 1.6
            self._arm_ts = now
            self._esc_press_times.clear()
            self._phys_mouse_samples.clear()
            self._last_pill_sig = None
            self._lease_cond.notify_all()
        self._notify_ui()
        return {"ok": True, "resumed": True, "by_user_hotkey": by_user_hotkey, **self.status()}

    def is_paused(self) -> bool:
        with self._lock:
            self._clear_expired_pause_locked()
            return self._paused

    def cancellation_payload(self) -> dict[str, Any] | None:
        with self._lock:
            self._clear_expired_pause_locked()
            ev = self._signal()
            if ev is not self._cancel_event:
                return self._build_cancel_payload(ev.reason or "helper_reload")
            if self._paused or ev.is_set():
                return self._build_cancel_payload(ev.reason)
            return None

    def is_cancelled(self) -> bool:
        # This is called from the script trace hook on every line. A hot
        # loop must not contend with the thread that signals cancellation.
        signal = self._signal()
        if signal is self._cancel_event and not self._paused and not signal.is_set():
            return False
        return self.cancellation_payload() is not None

    def check_cancelled(self) -> None:
        if stopped := self.cancellation_payload():
            raise UserCancelledError(stopped)

    def interruptible_sleep(self, seconds: float) -> None:
        """Sleep up to `seconds`, waking up in <1 ms if the user triggers Esc/mouse cancel."""
        dur = max(0.0, float(seconds))
        with self.cancellation_scope():
            self.check_cancelled()
            if dur > 0.0:
                self._signal().wait(timeout=dur)
                self.check_cancelled()

    # ------------------------------------------------------------------
    # Operation Scope & Visual Feedback
    # ------------------------------------------------------------------
    def _ensure_ui_started(self, *, for_gap_watcher: bool = False) -> bool:
        with self._lock:
            if self._shutdown_requested:
                return False
            t = self._ui_thread
            if t is None or not t.is_alive():
                want_gap = bool(for_gap_watcher and self.restore_focus)
                if not (want_gap or self.hud_enabled or self.cancel_mode != "off" or self.mouse_override or self.click_ripple):
                    return False
                self._ready_event.clear()
                t = threading.Thread(target=self._ui_loop, name="win-gui-safety-overlay", daemon=True)
                self._ui_thread = t
                t.start()
        if not self._ready_event.wait(timeout=2.0):
            return False
        with self._lock:
            return self._ui_thread is t and not self._shutdown_requested

    def _notify_ui(self) -> None:
        tid = self._ui_tid
        if tid:
            try:
                user32.PostThreadMessageW(tid, WM_APP_SYNC, 0, 0)
            except Exception:
                pass

    @_scoped_operation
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
        session_id: str | None = None,
        lease_wait_ms: int | None = None,
        foreground: bool = True,
    ):
        """
        Context manager wrapping GUI tool calls:
          - Read-only calls (`mutating=False`) run concurrently without acquiring/blocking on the Desktop Lease
          - Mutating calls (`mutating=True`) acquire the exclusive Desktop Lease for `session_id` (FIFO polite wait
            up to `lease_wait_ms`, raising `DesktopBusyError` on timeout or `UserCancelledError` immediately on Esc)
          - Maintains isolated per-session dual-slot focus-return archives (`initial_origin` + `current_origin`)
          - Seamlessly hands off lease & pre-automation origin to queued sessions on completion without focus flicker
        """
        sid = normalize_session_id(session_id)
        if mutating:
            self.check_cancelled()

        started_ui = False
        needs_ui = show_hud or (mutating and (self.cancel_mode != "off" or self.mouse_override))
        if needs_ui:
            started_ui = self._ensure_ui_started()

        if not mutating:
            # Read-only concurrent path: never blocks on desktop lease, never mutates another session's lease!
            with self._lock:
                self._active_ops += 1
                if self._lease_holder == sid and not win32_input.has_held_inputs(sid):
                    now_r = time.monotonic()
                    self._lease_last_touch_mono = now_r
                    self._last_activity_ts = now_r
            try:
                yield
            finally:
                with self._lock:
                    self._active_ops = max(0, self._active_ops - 1)
            return

        with self._lock:
            self._acquire_lease_locked(sid, wait_ms=lease_wait_ms, task_hint=task or app_hint or label)
            if keep_session:
                self.tasks.begin(sid, retain=True)
            now = time.monotonic()
            # Foreground takeover supersedes any lingering background-channel toast
            self._bg_toast_until = 0.0
            self._bg_toast_start = 0.0
            self._bg_toast_label = ""
            rec = self._get_session_locked(sid, create=True)
            assert rec is not None
            was_suspended = rec["big_task_active"] and rec["task_suspended"]
            was_idle = (
                (not rec["session_active"])
                and (not was_suspended)
                and (self._lease_active_ops == 0)
                and (rec["last_activity_ts"] <= 0.0 or (now - rec["last_activity_ts"]) * 1000.0 > self.idle_hide_ms)
            )
            next_mut_ops = self._active_mutating_ops + 1
            next_lease_ops = self._lease_active_ops + 1
            next_ops = self._active_ops + 1

            snapshot_dirty = False
            if was_suspended:
                self._reconcile_gap_user_activity_locked(rec)
                rec.pop("suspended_owner", None)
                rec["task_suspended"] = False
                rec["session_active"] = True
                rec["session_last_touch"] = now
                self._arm_ts = now
                self._esc_press_times.clear()
                self._phys_mouse_samples.clear()
                rec["op_start_input_tick"] = win32_input.get_system_last_input_tick()
                rec["last_task_touch_mono"] = now
                snapshot_dirty = True
                if suppress_focus_restore:
                    rec["suppress_restore"] = True
            else:
                if was_idle:
                    self._arm_ts = now
                    self._esc_press_times.clear()
                    self._phys_mouse_samples.clear()
                    if rec["task_had_activity"] and not rec["big_task_active"]:
                        rec["task_label"] = ""
                        rec["task_had_activity"] = False
                    rec["app_caption"] = ""
                    rec["status_text"] = ""
                    if self._idle_restore_timer is not None:
                        try:
                            self._idle_restore_timer.cancel()
                        except Exception:
                            pass
                        self._idle_restore_timer = None
                    if not rec["big_task_active"]:
                        rec["task_hwnds"].clear()
                        rec["task_pids"].clear()
                        rec["initial_origin"] = None
                        rec["current_origin"] = None
                        rec["origin_hwnd"] = 0
                        rec["focus_restored"] = False
                if (
                    was_idle
                    or (
                        next_lease_ops == 1
                        and not rec["current_origin"]
                        and not rec["initial_origin"]
                        and not rec["origin_hwnd"]
                        and not rec["suppress_restore"]
                    )
                ):
                    prof = self._consume_handoff_origin_locked(now, rec)
                    if prof is None:
                        try:
                            fg = int(user32.GetForegroundWindow() or 0)
                        except Exception:
                            fg = 0
                        prof = self._capture_origin_profile_locked(fg, source="initial")
                    if prof:
                        rec["initial_origin"] = prof
                        rec["current_origin"] = dict(prof)
                        rec["origin_hwnd"] = int(prof["hwnd"])
                        rec["focus_restored"] = False
                    rec["op_start_input_tick"] = win32_input.get_system_last_input_tick()
                    rec["suppress_restore"] = bool(suppress_focus_restore)
                elif suppress_focus_restore and not rec["session_active"] and not rec["big_task_active"]:
                    rec["suppress_restore"] = True

            if keep_session:
                rec["session_active"] = True
                rec["big_task_active"] = True
                rec["last_task_touch_mono"] = now
                snapshot_dirty = True
            if rec["session_active"]:
                rec["session_last_touch"] = now
            if rec["big_task_active"]:
                rec["last_task_touch_mono"] = now
            self._fade_out_until = 0.0
            self._fade_caption = ""

            if task is not None:
                cleaned_task = str(task).strip()
                if cleaned_task:
                    if len(cleaned_task) > 32:
                        cleaned_task = cleaned_task[:31] + "…"
                    rec["task_label"] = cleaned_task
            if rec["task_label"]:
                rec["task_had_activity"] = True
            if app_hint:
                cleaned_app = str(app_hint).strip()
                if cleaned_app:
                    rec["app_caption"] = cleaned_app[:24]
            if label and next_lease_ops == 1:
                self._current_action = str(label)
            self._resumed_banner_until = 0.0
            self._last_activity_ts = now
            rec["last_activity_ts"] = now
            rec["last_foreground_op_ts"] = now
            self._lease_last_touch_mono = now
            self._last_pill_sig = None
            if snapshot_dirty:
                self._save_focus_snapshot_locked()
            self._active_ops = next_ops
            self._active_mutating_ops = next_mut_ops
            self._lease_active_ops = next_lease_ops
            if foreground:
                self.begin_foreground(sid)

        if needs_ui:
            self._notify_ui()
        try:
            yield
        finally:
            need_fallback_timer = False
            with self._lock:
                self._active_ops = max(0, self._active_ops - 1)
                self._active_mutating_ops = max(0, self._active_mutating_ops - 1)
                # A cancelled call can finish after the same ID acquired a new lease.
                current = not self.is_cancelled()
                if current and self._lease_holder == sid:
                    self._lease_active_ops = max(0, self._lease_active_ops - 1)
                now_end = time.monotonic()
                rec = self._sessions.get(sid) if current else None
                if (rec is not None and self._lease_holder == sid and not self._lease_active_ops
                        and not rec["task_suspended"]):
                    if win32_input.has_held_inputs(sid):
                        rec["session_active"] = True
                        self.tasks.begin(sid, retain=True)
                    elif not rec["big_task_active"]:
                        self.tasks.detach(sid)
                        rec["session_active"] = False
                if rec is not None and not rec["task_suspended"]:
                    self._last_activity_ts = now_end
                    rec["last_activity_ts"] = now_end
                    rec["last_foreground_op_ts"] = now_end
                if rec is not None and rec["session_active"]:
                    rec["session_last_touch"] = now_end
                if rec is not None and rec["big_task_active"]:
                    rec["last_task_touch_mono"] = now_end
                if current and self._lease_holder == sid:
                    self._lease_last_touch_mono = now_end
                    # Immediate anti-flicker handoff when one-shot burst finishes and another session is queued!
                    if (
                        self._lease_active_ops == 0
                        and self._lease_waiters
                        and not win32_input.has_held_inputs(sid)
                        and (rec is None or not rec["session_active"])
                    ):
                        if rec is not None and not rec["task_suspended"]:
                            self._stash_handoff_origin_locked(rec, now_end)
                            self._clear_session_archive_locked(rec)
                            self._save_focus_snapshot_locked()
                        self._lease_holder = None
                        self._lease_acquired_mono = 0.0
                        self._lease_last_touch_mono = 0.0
                        self._prune_sessions_locked()
                        self._lease_cond.notify_all()
                if (
                    self._lease_active_ops == 0
                    and not started_ui
                    and rec is not None
                    and not rec["task_suspended"]
                    and self._lease_holder == sid
                    and (
                        rec["session_active"]
                        or (
                            self.restore_focus
                            and bool(rec["current_origin"] or rec["initial_origin"] or rec["origin_hwnd"])
                            and not rec["suppress_restore"]
                        )
                    )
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

    def notify_background_action(
        self,
        app_name: str,
        *,
        kind: str = "browser",
        detail: str | None = None,
        fade_in_ms: int = 250,
        hold_ms: int = 3250,
        fade_out_ms: int = 800,
        duration_ms: int | None = None,
        cooldown_s: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """
        Show a single calm, non-intrusive background toast pill (default 0.25s fade-in + 3.25s hold
        + 0.80s fade-out = 4.30s; cyan dot, no screen border, no Esc/mouse hooks, no Desktop Lease)
        so users aren't surprised if an open Chrome or Office window updates silently. Uses a sliding
        per-app cooldown so multi-step background workflows notify strictly ONCE at the start without
        ever flashing repeatedly.
        """
        app_clean = (app_name or "").strip() or ("Office" if kind == "office" else "Chrome")
        kind_clean = "office" if str(kind or "").strip().lower() == "office" else "browser"
        detail_clean = (detail or "").strip()[:28]
        key = f"{kind_clean}:{app_clean.casefold()}"
        now = time.monotonic()
        with self._lock:
            self._clear_expired_pause_locked(now)
            if not self.hud_enabled:
                return {"shown": False, "reason": "hud_disabled", "app": app_clean, "kind": kind_clean}
            if self._paused:
                return {"shown": False, "reason": "paused", "app": app_clean, "kind": kind_clean}
            holder_rec = self._sessions.get(self._lease_holder) if self._lease_holder else None
            desktop_active = (
                self._active_mutating_ops > 0
                or bool(holder_rec and holder_rec.get("session_active") and not holder_rec.get("task_suspended"))
                or (now < self._preview_until)
            )
            if desktop_active:
                self._bg_toast_last_shown[key] = now
                return {"shown": False, "reason": "desktop_hud_active", "app": app_clean, "kind": kind_clean}
            cd = self._bg_toast_cooldown_s if cooldown_s is None else max(0.0, float(cooldown_s))
            last_t = float(self._bg_toast_last_shown.get(key) or 0.0)
            if (not force) and last_t > 0.0 and (now - last_t) < cd:
                # Slide the window forward while the same continuous workflow is still active -> never mid-task flash!
                self._bg_toast_last_shown[key] = now
                return {"shown": False, "reason": "cooldown_active", "app": app_clean, "kind": kind_clean}
            fi_s = max(0.0, min(1.5, float(fade_in_ms) / 1000.0))
            fo_s = max(0.1, min(2.5, float(fade_out_ms) / 1000.0))
            if duration_ms is not None:
                dur_s = max(0.8, min(12.0, float(duration_ms) / 1000.0))
                if fi_s + fo_s > dur_s:
                    scale_f = dur_s / max(0.001, fi_s + fo_s)
                    fi_s *= scale_f
                    fo_s *= scale_f
                hold_s = max(0.0, dur_s - fi_s - fo_s)
            else:
                hold_s = max(0.3, min(10.0, float(hold_ms) / 1000.0))
                dur_s = fi_s + hold_s + fo_s
            self._bg_toast_label = f"{kind_clean}|{app_clean}|{detail_clean}" if detail_clean else f"{kind_clean}|{app_clean}"
            self._toast_ticket = threading.Event()
            observation = getattr(_request, "observation", None)
            if observation is not None:
                observation["toast"] = self._toast_ticket
            self._bg_toast_start = now
            self._bg_toast_fade_in_s = fi_s
            self._bg_toast_fade_out_s = fo_s
            self._bg_toast_until = now + dur_s
            self._bg_toast_last_shown[key] = now
        self._ensure_ui_started()
        self._notify_ui()
        return {
            "shown": True,
            "app": app_clean,
            "kind": kind_clean,
            "fade_in_ms": int(round(fi_s * 1000)),
            "hold_ms": int(round(hold_s * 1000)),
            "fade_out_ms": int(round(fo_s * 1000)),
            "duration_ms": int(round(dur_s * 1000)),
        }

    def reset_background_toast_cooldown(self) -> None:
        with self._lock:
            self._bg_toast_last_shown.clear()
            self._bg_toast_start = 0.0
            self._bg_toast_until = 0.0
            self._bg_toast_label = ""

    def preview_hud(
        self,
        label: str | None = None,
        duration_ms: int = 1600,
        ripple_xy: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Briefly display the capture-excluded HUD pill, border, and optional click ripple for live verification."""
        ok = self._ensure_ui_started()
        if not ok or not self._pill_hwnd:
            return {"ok": False, "error": "Overlay UI thread could not start (non-interactive desktop or disabled)."}
        dur = max(300, min(8000, int(duration_ms)))
        eff_label = (str(label).strip() if label is not None else "") or default_preview_label()
        with self._lock:
            now = time.monotonic()
            self._current_action = eff_label
            self._preview_label = eff_label
            self._arm_ts = now
            self._resumed_banner_until = 0.0
            self._bg_toast_until = 0.0
            self._bg_toast_start = 0.0
            self._bg_toast_label = ""
            self._preview_until = now + (dur / 1000.0)
            self._last_activity_ts = now
            self._last_pill_sig = None
        self._notify_ui()
        if ripple_xy is not None:
            self.show_click_ripple(ripple_xy[0], ripple_xy[1])
        return {"ok": True, "preview_ms": dur, **self.status()}

    def shutdown(self, *, retire: bool = False) -> None:
        with self._lock:
            if self._lease_holder is not None:
                self._release_inputs_locked(self._lease_holder)
            if retire:
                self.tasks.expire(all_tasks=True)
                # Wake sleeping and queued calls before the replacement manager
                # can grant leases. Preserve a pre-existing user's interruption.
                sig = self._cancel_event
                sig.reason = sig.reason or "helper_reload"
                sig.set()
                self._lease_cond.notify_all()
            self._shutdown_requested = True
            self._capture_excluded = False
            t, tid = self._ui_thread, self._ui_tid
            if self._idle_restore_timer is not None:
                try:
                    self._idle_restore_timer.cancel()
                except Exception:
                    pass
                self._idle_restore_timer = None
            self._cancel_orphan_listener_timer_locked()
        if tid:
            try:
                user32.PostThreadMessageW(tid, WM_APP_SHUTDOWN, 0, 0)
            except Exception:
                pass
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.5)
        with self._lock:
            # A timed-out worker retains ownership until its final cleanup.
            if t is not self._ui_thread or (t and t.is_alive()):
                return
            self._ui_thread = None
            self._ui_tid = 0
            self._hooks_armed = False
            self._gap_listener_armed = False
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
        return int(hwnd or 0)

    def _exclude_overlay_windows(self) -> bool:
        # A failed component must not prevent protecting the remaining windows.
        complete = True
        for hwnd in (self._pill_hwnd, *self._border_hwnds, self._ripple_hwnd):
            actual = wintypes.DWORD()
            try:
                if not (hwnd and user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
                        and user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(actual))
                        and actual.value == WDA_EXCLUDEFROMCAPTURE):
                    complete = False
            except OSError:
                complete = False
        return complete

    def _on_kbd_hook(self, nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0 and lParam and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN, WM_KEYUP, WM_SYSKEYUP):
            try:
                kb = ctypes.cast(lParam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                injected = bool(kb.flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED))
                if not injected:
                    vk = int(kb.vkCode)
                    down = wParam in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    if vk == VK_ESCAPE:
                        repeated = self._esc_down
                        self._esc_down = down
                    now = time.monotonic()
                    with self._lock:
                        self._clear_expired_pause_locked(now)
                    # Ctrl + Alt + R physical hotkey to resume from pause
                    if down and vk == VK_R and self._paused:
                        ctrl_down = bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
                        alt_down = bool(user32.GetAsyncKeyState(VK_MENU) & 0x8000)
                        if ctrl_down and alt_down:
                            self.resume(by_user_hotkey=True)
                    elif down and vk == VK_ESCAPE and not self._paused and self.cancel_mode != "off":
                        # Strict arm_ts check prevents stale/ghost Esc cancellation (Codex #60301)
                        with self._lock:
                            should_watch = (
                                self._active_ops > 0
                                or self._has_any_session_active_locked()
                                or (
                                    self._last_activity_ts > 0.0
                                    and ((now - self._last_activity_ts) * 1000.0 <= self.idle_hide_ms)
                                )
                                or now < self._preview_until
                            )
                        if (should_watch or self._cancel_watchers) and now >= self._arm_ts:
                            if self.cancel_mode == "esc":
                                self.trigger_cancel("esc")
                            elif self.cancel_mode == "double_esc" and not repeated:
                                self._esc_press_times.append(now)
                                if len(self._esc_press_times) >= 2 and (
                                    self._esc_press_times[-1] - self._esc_press_times[-2] <= 0.60
                                ):
                                    self._esc_press_times.clear()
                                    self.trigger_cancel("esc")
            except Exception:
                pass
        return user32.CallNextHookEx(self._kbd_hook, nCode, wParam, lParam)

    def _mouse_armed(self):
        return bool(self.mouse_override and not self._paused and self._foreground_sid
                    and self._lease_holder == self._foreground_sid
                    and (self._lease_active_ops or win32_input.has_held_button() or win32_input.has_held_keys()))

    def _on_mouse_hook(self, nCode: int, wParam: int, lParam: int) -> int:
        if nCode >= 0 and lParam and wParam == WM_MOUSEMOVE:
            try:
                if self._mouse_armed():
                    ms = ctypes.cast(lParam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                    injected = bool(ms.flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED))
                    if not injected:
                        now = time.monotonic()
                        if now >= self._mouse_override_after:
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

    def _on_gap_capture_end(self, hwnd: int, event_tick: int) -> None:
        # A control can release capture after activation, or without a change
        # of foreground. Consume that input only for its own assist session.
        with self._lock:
            if self._paused or self._active_ops > 0 or self._lease_holder is not None:
                return
            root = desktop_scope.normalize_top_level_hwnd(hwnd)
            if not root:
                return
            pid = desktop_scope.window_pid(root)
            for rec in self._sessions.values():
                if not (rec["big_task_active"] and rec["task_suspended"] and rec["handoff_mode"] == "user_assist"):
                    continue
                if root not in rec["task_hwnds"] and pid not in rec["task_pids"]:
                    continue
                if not self._is_task_window_locked({"hwnd": root, "pid": pid}, rec=rec):
                    continue
                real, tick, _ = win32_input.has_real_user_input_since(
                    rec["last_gap_user_input_tick"] or rec["gap_baseline_input_tick"],
                    ai_grace_ms=120, max_age_ms=1500,
                )
                # Never consume a newer click just because this WinEvent was queued.
                if real and tick and win32_input._tick_diff_ms(tick, event_tick) <= 0:
                    rec["last_gap_user_input_tick"] = tick

    def _on_win_event(
        self,
        hWinEventHook: Any,
        event: int,
        hwnd: int,
        idObject: int,
        idChild: int,
        dwEventThread: int,
        dwmsEventTime: int,
    ) -> None:
        try:
            if int(event) == EVENT_SYSTEM_FOREGROUND and hwnd:
                self.on_gap_foreground_event(int(hwnd), _event_tick=int(dwmsEventTime))
            elif int(event) == EVENT_SYSTEM_CAPTUREEND and hwnd:
                self._on_gap_capture_end(int(hwnd), int(dwmsEventTime))
        except Exception:
            pass

    def _sync_hooks(self, want_kbd: bool, want_mouse: bool, want_gap_watcher: bool = False) -> None:
        # Install/uninstall keyboard hook on demand so zero idle hook cost exists
        if want_kbd and not self._kbd_hook:
            self._kbd_proc_ref = HOOKPROC(self._on_kbd_hook)
            self._kbd_hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kbd_proc_ref, None, 0)
        elif not want_kbd and self._kbd_hook:
            user32.UnhookWindowsHookEx(self._kbd_hook)
            self._kbd_hook = None
            self._kbd_proc_ref = None
            self._esc_down = False
            self._esc_press_times.clear()

        if want_mouse and not self._mouse_hook:
            self._mouse_proc_ref = HOOKPROC(self._on_mouse_hook)
            self._mouse_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc_ref, None, 0)
        elif not want_mouse and self._mouse_hook:
            user32.UnhookWindowsHookEx(self._mouse_hook)
            self._mouse_hook = None
            self._mouse_proc_ref = None

        # Gap listeners do not intercept input. Both handles share one callback.
        want_release = False
        if want_gap_watcher:
            with self._lock:
                want_release = any(r["big_task_active"] and r["task_suspended"]
                                   and r["handoff_mode"] == "user_assist" for r in self._sessions.values())
        for attr, event, wanted in (
            ("_win_event_hook", EVENT_SYSTEM_FOREGROUND, want_gap_watcher),
            ("_capture_end_hook", EVENT_SYSTEM_CAPTUREEND, want_release),
        ):
            handle = getattr(self, attr)
            if wanted and not handle:
                try:
                    if self._win_event_proc_ref is None:
                        self._win_event_proc_ref = WINEVENTPROC(self._on_win_event)
                    setattr(self, attr, user32.SetWinEventHook(
                        event, event, None, self._win_event_proc_ref, 0, 0,
                        WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS,
                    ))
                except Exception:
                    pass
            elif not wanted and handle:
                try:
                    if user32.UnhookWinEvent(handle):
                        setattr(self, attr, None)
                except Exception:
                    pass
        if not self._win_event_hook and not self._capture_end_hook:
            self._win_event_proc_ref = None

        self._hooks_armed = bool(self._kbd_hook or self._mouse_hook)
        self._gap_listener_armed = bool(self._win_event_hook)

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
        Sync HUD pill, 4-edge glow border, click ripples, low-level safety hooks, and suspended-gap watcher.
        Returns True if the 30fps timer should stay running, False if completely idle (or quietly parked in gap wait).
        """
        now = time.monotonic()
        restore_hint = 0
        restore_cur = None
        restore_init = None
        restore_since = 0
        with self._lock:
            self._clear_expired_pause_locked(now)
            active_ops = self._active_mutating_ops
            mutating_ops = self._active_mutating_ops
            paused = self._paused
            pause_reason = self._pause_reason
            pause_expires_at = self._pause_expires_at
            pause_until = self._pause_banner_until
            resumed_until = self._resumed_banner_until
            preview_until = self._preview_until
            fade_until = self._fade_out_until
            bg_toast_start = self._bg_toast_start
            bg_toast_until = self._bg_toast_until
            bg_toast_fade_in_s = self._bg_toast_fade_in_s
            bg_toast_fade_out_s = self._bg_toast_fade_out_s
            bg_toast_label = self._bg_toast_label
            last_act = self._last_activity_ts
            idle_ms = self.idle_hide_ms
            in_preview = now < preview_until

            # Watchdog safety guard: auto-expire orphaned non-suspended multi-turn holder after watchdog/lease TTL
            holder_sid = self._lease_holder
            holder_rec = self._sessions.get(holder_sid) if holder_sid else None
            if (
                holder_rec is not None
                and holder_rec["session_active"]
                and not holder_rec["task_suspended"]
                and self._lease_active_ops == 0
                and not self._reserved_locked(holder_sid)
                and (now - float(holder_rec["session_last_touch"] or 0.0)) >= min(self.session_watchdog_s, self.lease_ttl_s)
            ):
                if not self._release_inputs_locked(holder_sid):
                    holder_rec["session_last_touch"] = now
                    return True
                holder_rec["session_active"] = False
                holder_rec["session_last_touch"] = 0.0
                holder_rec["last_activity_ts"] = 0.0
                self.tasks.end(self.tasks.lookup(holder_sid), background=True)
                self._last_activity_ts = 0.0
                last_act = 0.0

            # Also check any non-holder stale active session (defensive cleanup)
            if holder_rec is None:
                holder_rec = self._active_view_session_locked()

            session_active = bool(holder_rec and holder_rec["session_active"] and not holder_rec["task_suspended"])
            any_suspended = self._has_any_suspended_locked()
            holder_suspended = bool(holder_rec and holder_rec["task_suspended"]) and (self._lease_holder is None)
            within_grace = (
                (not session_active)
                and (not holder_suspended)
                and (last_act > 0.0)
                and ((now - last_act) * 1000.0 <= idle_ms)
            )
            in_fade_out = (not paused) and (not session_active) and (active_ops == 0) and (now < fade_until)
            if not in_preview and self._preview_label:
                self._preview_label = ""
            if not in_fade_out and self._fade_caption:
                self._fade_caption = ""
                self._fade_out_until = 0.0

            # Macro-level calm pill subtitle priority: preview > fade > active lease holder task/app > zero-blank fallback
            ui_lang_hint = detect_ui_lang()
            is_zh_hint = ui_lang_hint == "zh"
            last_fg_ts = float(holder_rec.get("last_foreground_op_ts") or 0.0) if holder_rec is not None else 0.0
            dyn_status = str(holder_rec.get("status_text") or "").strip() if holder_rec is not None else ""
            is_thinking = bool(
                (not paused)
                and session_active
                and active_ops == 0
                and (not in_preview)
                and (not in_fade_out)
                and last_act > 0.0
                and (now - last_act) >= self.thinking_delay_s
            )
            border_idle_downgraded = bool(
                session_active
                and mutating_ops == 0
                and (not in_preview)
                and (
                    (last_fg_ts > 0.0 and (now - last_fg_ts) >= self.border_idle_fade_s)
                    or (last_fg_ts <= 0.0 and last_act > 0.0 and (now - last_act) >= self.border_idle_fade_s)
                )
            )
            if in_preview:
                macro_caption = self._preview_label
            elif in_fade_out:
                macro_caption = self._fade_caption
            elif holder_rec is not None and not holder_suspended:
                base_cap = (
                    holder_rec["task_label"]
                    or holder_rec["app_caption"]
                    or self._clean_action_fallback(self._current_action, is_zh=is_zh_hint)
                )
                if is_thinking:
                    think_txt = "模型思考中…" if is_zh_hint else "Thinking…"
                    macro_caption = f"{base_cap[:14]} · {think_txt}" if base_cap else think_txt
                elif dyn_status and dyn_status != base_cap:
                    macro_caption = f"{base_cap[:14]} · {dyn_status[:14]}" if base_cap else dyn_status
                else:
                    macro_caption = base_cap
            else:
                macro_caption = self._clean_action_fallback(self._current_action, is_zh=is_zh_hint)

            hud_on = self.hud_enabled and bool(self._pill_hwnd)
            step_ticket, toast_ticket = self._step_ticket, self._toast_ticket
            border_on = self.border_enabled
            cancel_mode = self.cancel_mode
            mouse_ovr = self.mouse_override
            restore_on = self.restore_focus
            if (
                active_ops == 0
                and not session_active
                and not holder_suspended
                and not within_grace
                and not in_preview
                and holder_rec is not None
                and (
                    holder_rec["origin_hwnd"]
                    or holder_rec["current_origin"]
                    or holder_rec["initial_origin"]
                    or holder_rec["task_had_activity"]
                    or holder_rec["app_caption"]
                    or self._lease_holder is not None
                )
            ):
                restore_hint, restore_cur, restore_init, restore_since = self._maybe_finish_idle_burst_locked(
                    now, paused=paused, sid=holder_rec["session_id"]
                )
            lease_free = self._lease_holder is None
            if self._active_ripple is None and self._ripple_queue:
                rx, ry, rcol = self._ripple_queue.popleft()
                self._active_ripple = {"x": rx, "y": ry, "color": rcol, "start": now, "dur": 0.28}

        if restore_hint:
            target_hwnd, _reason = self._select_return_target(
                restore_cur, restore_init, anti_collision_since_tick=restore_since
            )
            if target_hwnd:
                self._dispatch_focus_restore(target_hwnd, sync=False, profiles=(restore_cur, restore_init))

        show_active = active_ops > 0 or session_active or within_grace or in_preview or in_fade_out
        show_paused_banner = paused and (now < pause_until)
        show_resumed_banner = (not paused) and (now < resumed_until)
        show_bg_toast = (not paused) and (not show_active) and (not show_paused_banner) and (not show_resumed_banner) and (now < bg_toast_until)
        waiting_auto_reset = paused and (pause_expires_at > 0.0) and (now < pause_expires_at)

        # Hook arming: Esc stays armed across active multi-turn pauses, unhooks when suspended or idle;
        # Background toasts never arm Esc/mouse hooks or grab Desktop Lease.
        # Also observe the lease holder to avoid overriding a later user choice.
        want_kbd = (cancel_mode != "off" and (
            active_ops > 0 or self._cancel_watchers or session_active or within_grace or in_preview)) or paused
        want_mouse = mouse_ovr and not paused and (mutating_ops > 0 or win32_input.has_held_button()
                                                   or win32_input.has_held_keys())
        want_gap_watcher = bool(restore_on and not paused and (not lease_free or (any_suspended and not active_ops)))
        self._sync_hooks(want_kbd=want_kbd, want_mouse=want_mouse, want_gap_watcher=want_gap_watcher)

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
                pill_state = "thinking" if is_thinking else "active"
            elif show_bg_toast:
                pill_state = "bg_toast"
                pill_label = bg_toast_label

        if pill_state is not None:
            mx, my, mw, mh, sc = self._get_primary_monitor_rect()
            if pill_state in ("active", "thinking"):
                # Slightly calmer breathing cadence during between-turn LLM thinking pauses
                step_phase = 0.18 if (active_ops > 0 and pill_state == "active") else 0.09
                self._pulse_phase = (self._pulse_phase + step_phase) % (2.0 * math.pi)
                # Quantize pulse into 8 discrete buckets to minimize bitmap rebuilds
                pulse_bucket = int(round(4.0 + 4.0 * math.sin(self._pulse_phase)))
            else:
                pulse_bucket = 0

            # Compute fade alpha (and subtle vertical slide for background toast)
            alpha = 255
            dy_offset = 0
            if pill_state == "paused":
                rem = pause_until - now
                if rem < 0.45:
                    alpha = int(max(0, min(255, (rem / 0.45) * 255)))
            elif pill_state == "resumed":
                rem = resumed_until - now
                if rem < 0.40:
                    alpha = int(max(0, min(255, (rem / 0.40) * 255)))
            elif pill_state == "bg_toast":
                elapsed_bg = max(0.0, now - bg_toast_start)
                rem_bg = max(0.0, bg_toast_until - now)
                if bg_toast_fade_in_s > 0.0 and elapsed_bg < bg_toast_fade_in_s:
                    p = elapsed_bg / bg_toast_fade_in_s
                    eased = 1.0 - (1.0 - p) ** 3  # smooth ease-out cubic fade-in
                    alpha = int(max(0, min(255, round(eased * 255))))
                    dy_offset = int(round((1.0 - eased) * -6.0 * sc))
                elif bg_toast_fade_out_s > 0.0 and rem_bg < bg_toast_fade_out_s:
                    p = 1.0 - (rem_bg / bg_toast_fade_out_s)  # 0 -> 1
                    eased = 1.0 - (p * p)  # smooth ease-in quadratic fade-out
                    alpha = int(max(0, min(255, round(eased * 255))))
                    dy_offset = int(round(p * -3.0 * sc))
            elif in_fade_out:
                rem_f = fade_until - now
                alpha = int(max(0, min(255, (rem_f / 0.35) * 255)))
            elif active_ops == 0 and not session_active and not in_preview and within_grace:
                rem_s = (idle_ms / 1000.0) - (now - last_act)
                if rem_s < 0.40:
                    alpha = int(max(0, min(255, (rem_s / 0.40) * 255)))

            ui_lang = detect_ui_lang()
            want_border = bool(border_on and pill_state != "bg_toast" and not border_idle_downgraded and len(self._border_hwnds) == 4 and all(self._border_hwnds))
            sig = (pill_state, pill_label, cancel_mode, pulse_bucket, alpha, dy_offset, want_border, mx, my, mw, mh, ui_lang)
            if sig != self._last_pill_sig and self._pill_hwnd:
                bmp_key = (pill_state, pill_label, cancel_mode, pulse_bucket, round(sc, 3), ui_lang)
                if bmp_key == self._cached_pill_key and self._cached_pill_img is not None:
                    pill_img = self._cached_pill_img
                else:
                    pill_img = render_pill_image(
                        state=pill_state,
                        action_text=pill_label,
                        cancel_mode=cancel_mode,
                        pulse_phase=self._pulse_phase,
                        scale=sc,
                        lang=ui_lang,
                    )
                    self._cached_pill_key = bmp_key
                    self._cached_pill_img = pill_img
                pw, ph = pill_img.size
                px = mx + (mw - pw) // 2
                py = my + int(round(6 * sc)) + dy_offset
                applied = _apply_layered_rgba(self._pill_hwnd, pill_img, px, py, global_alpha=alpha)
                self._show_topmost_noactivate(self._pill_hwnd)
                self._painted = None
                if applied and alpha > 0:
                    if pill_state == "bg_toast":
                        self._painted = toast_ticket
                    elif pill_state == "active" and not in_preview and not in_fade_out:
                        self._painted = step_ticket

                # Update 4 soft inward-diffused edge aura strips (omitted for calm background toast
                # and automatically faded out during keep_session idle/background-only turns >= border_idle_fade_s)
                if want_border:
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
                    self._border_visible = True
                else:
                    for bh in self._border_hwnds:
                        if bh:
                            user32.ShowWindow(bh, SW_HIDE)
                    self._border_visible = False

                self._hud_visible = True
                self._last_pill_sig = sig
                if self._painted is not None and not self._painted.is_set():
                    self._painted.set()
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

        return bool(pill_state is not None or ripple_running or show_active or show_bg_toast or waiting_auto_reset)

    def _ui_loop(self) -> None:
        self._ui_tid = int(kernel32.GetCurrentThreadId())
        hinst = kernel32.GetModuleHandleW(None)

        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_NCDESTROY:
                with self._lock:
                    if hwnd == self._pill_hwnd:
                        self._pill_hwnd = 0
                        self._hide_hud_windows()
                    elif hwnd == self._ripple_hwnd:
                        self._ripple_hwnd = 0
                    elif hwnd in self._border_hwnds:
                        self._border_hwnds[self._border_hwnds.index(hwnd)] = 0
                    self._capture_excluded = False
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

        try:
            excluded = self._exclude_overlay_windows()
            with self._lock:
                self._capture_excluded = excluded and not self._shutdown_requested and len(self.own_overlay_hwnds()) == 6
                self._ready_event.set()
                # A write may have started before the window thread had a message queue.
                if not self._shutdown_requested and (self._active_ops or self._lease_holder or self._has_any_suspended_locked()):
                    self._notify_ui()
            self._pump_messages()
        finally:
            self._capture_excluded = False
            self._destroy_overlay_windows()
            with self._lock:
                self._ui_thread = None
                self._shutdown_requested = False

    def _pump_messages(self) -> None:
        # The safety hooks and their timer outlive any individual HUD window.
        msg = wintypes.MSG()
        timer = 0
        try:
            while not self._shutdown_requested:
                if user32.GetMessageW(ctypes.byref(msg), None, 0, 0) <= 0 or msg.message == WM_APP_SHUTDOWN:
                    break
                tick = timer and msg.message == WM_TIMER and not msg.hWnd and msg.wParam == timer
                if tick or msg.message in (WM_APP_SYNC, WM_APP_RIPPLE):
                    keep = self._update_visuals_tick()
                    if keep and not timer:
                        timer = user32.SetTimer(None, 0, TIMER_TICK_MS, None)
                    elif not keep and timer:
                        user32.KillTimer(None, timer)
                        timer = 0
                    continue
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if timer:
                user32.KillTimer(None, timer)

    def _destroy_overlay_windows(self) -> None:
        self._sync_hooks(want_kbd=False, want_mouse=False, want_gap_watcher=False)
        for h in [self._pill_hwnd, self._ripple_hwnd, *self._border_hwnds]:
            if h:
                try:
                    user32.DestroyWindow(h)
                except Exception:
                    pass
        if self._class_registered:
            try:
                user32.UnregisterClassW(self._class_name, kernel32.GetModuleHandleW(None))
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


@contextmanager
def watch_cancellation():
    """Keep Esc independent of desktop ownership without showing an active HUD."""
    manager = _MANAGER
    if manager.cancel_mode == "off":
        yield
        return
    with manager._lock:
        manager._cancel_watchers += 1
    try:
        if manager._ensure_ui_started():
            manager._notify_ui()
        yield
    finally:
        with manager._lock:
            manager._cancel_watchers -= 1
        manager._notify_ui()


def execution_mode(sid):
    return _MANAGER.tasks.mode(sid, _MANAGER.execution_mode)[0]


def begin_foreground(sid):
    _MANAGER.begin_foreground(sid)


def foreground_identity():
    return _MANAGER._foreground_identity()


def note_foreground(sid, hwnd):
    _MANAGER.note_foreground(sid, hwnd)


@contextmanager
def observe_step():
    previous = getattr(_request, "observation", None)
    _request.observation = data = {}
    try:
        yield data
    finally:
        _request.observation = previous


def _paint_receipt(ticket):
    # Only explicit show requests wait briefly for the UI. Never sleep with
    # the overlay lock held, and never infer visibility from a queued toast.
    if (ticket is not None and _MANAGER.hud_enabled and _MANAGER._ui_thread
            and _MANAGER._ui_thread.is_alive() and not _MANAGER._signal().is_set()):
        ticket.wait(.100)
    with _MANAGER._lock:
        return bool(ticket is not None and _MANAGER._painted is ticket and _MANAGER._hud_visible
                    and _MANAGER._pill_hwnd and user32.IsWindowVisible(_MANAGER._pill_hwnd))


def presentation_visible(sid):
    with _MANAGER._lock:
        observation = getattr(_request, "observation", None)
        ticket = observation.get("ticket") if observation is not None else _MANAGER._step_ticket
        if _MANAGER._lease_holder != sid:
            return False
    return _paint_receipt(ticket)


def note_effect(reason):
    observation = getattr(_request, "observation", None)
    if observation is not None:
        observation["effect"] = reason


def toast_visible(ticket):
    return _paint_receipt(ticket)


def yield_temporary(sid, restore):
    return _MANAGER.yield_temporary(sid, restore)


def preserve_session(owner):
    return _MANAGER.preserve_session(owner)


def default_lease_wait_ms():
    return _MANAGER.lease_wait_ms


def task_book() -> task_scope.Book:
    return _MANAGER.tasks


def set_task(task: str | None, *, session_id: str | None = None) -> dict[str, Any]:
    return _MANAGER.set_task(task, session_id=session_id)


def set_status(status_text: str | None, *, session_id: str | None = None) -> dict[str, Any]:
    return _MANAGER.set_status(status_text, session_id=session_id)


def start_task(
    task: str | None = None,
    *,
    app_hint: str | None = None,
    suppress_focus_restore: bool = False,
    handoff_mode: str | None = None,
    session_id: str | None = None,
    lease_wait_ms: int | None = None,
    execution_mode: str | None = None,
) -> dict[str, Any]:
    return _MANAGER.start_task(
        task=task,
        execution_mode=execution_mode,
        app_hint=app_hint,
        suppress_focus_restore=suppress_focus_restore,
        handoff_mode=handoff_mode,
        session_id=session_id,
        lease_wait_ms=lease_wait_ms,
    )


def suspend_task(
    task: str | None = None,
    *,
    handoff_mode: str = "external",
    session_id: str | None = None,
) -> dict[str, Any]:
    return _MANAGER.suspend_task(task=task, handoff_mode=handoff_mode, session_id=session_id)


def end_task(
    *,
    restore_focus: bool | None = None,
    settle_ms: int = 0,
    session_id: str | None = None,
) -> dict[str, Any]:
    return _MANAGER.end_task(restore_focus=restore_focus, settle_ms=settle_ms, session_id=session_id)


def release_lease(session_id: str | None = None, *, force: bool = False) -> dict[str, Any]:
    return _MANAGER.release_lease(session_id=session_id, force=force)


def heartbeat(session_id: str | None = None) -> None:
    _MANAGER.heartbeat(session_id=session_id)


def is_session_active(session_id: str | None = None) -> bool:
    return _MANAGER.is_session_active(session_id=session_id)


def is_big_task_active(session_id: str | None = None) -> bool:
    return _MANAGER.is_big_task_active(session_id=session_id)


def own_overlay_hwnds() -> set[int]:
    return _MANAGER.own_overlay_hwnds()


def register_task_window(
    hwnd_or_wid: int | str | None,
    pid: int | None = None,
    *,
    session_id: str | None = None,
) -> None:
    _MANAGER.register_task_window(hwnd_or_wid, pid=pid, session_id=session_id)


def on_gap_foreground_event(hwnd: int, *, _force_real_input: bool | None = None) -> bool:
    return _MANAGER.on_gap_foreground_event(hwnd, _force_real_input=_force_real_input)


def export_session_state() -> dict[str, Any]:
    return _MANAGER.export_session_state()


def import_session_state(state: dict[str, Any] | None) -> bool:
    return _MANAGER.import_session_state(state)


def current_task(session_id: str | None = None, *, include_app: bool = True) -> str | None:
    return _MANAGER.current_task(session_id=session_id, include_app=include_app)


def set_app_hint(
    app_name: str | None = None,
    window_title: str | None = None,
    *,
    session_id: str | None = None,
) -> None:
    _MANAGER.set_app_hint(app_name=app_name, window_title=window_title, session_id=session_id)


def restore_origin_focus_now(session_id: str | None = None) -> bool:
    return _MANAGER.restore_origin_focus_now(session_id=session_id)


def suppress_origin_focus_restore(session_id: str | None = None) -> None:
    _MANAGER.suppress_origin_focus_restore(session_id=session_id)


def configure(**kwargs) -> dict[str, Any]:
    return _MANAGER.configure(**kwargs)


def status(session_id: str | None = None) -> dict[str, Any]:
    return _MANAGER.status(session_id=session_id)


def trigger_cancel(reason: str = "esc", *, release_inputs: bool = True) -> dict[str, Any]:
    return _MANAGER.trigger_cancel(reason, release_inputs=release_inputs)


def pause_token():
    # Compare by identity under the manager lock during resume. A repeated
    # manual pause may set the same event twice, even on one clock tick.
    return _MANAGER._pause_token


def resume(*, by_user_hotkey: bool = False, force: bool = False, expected=None) -> dict[str, Any]:
    return _MANAGER.resume(by_user_hotkey=by_user_hotkey, force=force, expected=expected)


def is_paused() -> bool:
    return _MANAGER.is_paused()


def cancellation_payload() -> dict[str, Any] | None:
    return _MANAGER.cancellation_payload()


def cancellation_scope(admitted=None):
    return _MANAGER.cancellation_scope(admitted)


def is_cancelled() -> bool:
    return _MANAGER.is_cancelled()


def input_signal() -> threading.Event:
    return _MANAGER._signal()


def check_admission(signal):
    """Reject a request queued before cancellation, resume or worker reload."""
    if signal is not _MANAGER._cancel_event:
        raise UserCancelledError(_MANAGER._build_cancel_payload(signal.reason or "helper_reload"))


def check_focus_return() -> None:
    """Keep the original foreground ticket live through every native activation."""
    check_input_signal()
    if check := getattr(_request, "return_guard", None):
        check()


def check_input_signal() -> None:
    """Read the request event without taking the manager lock from the input lock."""
    signal = _MANAGER._signal()
    if signal.is_set():
        raise UserCancelledError(_MANAGER._build_cancel_payload(signal.reason))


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
    session_id: str | None = None,
    lease_wait_ms: int | None = None,
    foreground: bool = True,
):
    return _MANAGER.operation(
        label,
        foreground=foreground,
        mutating=mutating,
        show_hud=show_hud,
        task=task,
        app_hint=app_hint,
        suppress_focus_restore=suppress_focus_restore,
        keep_session=keep_session,
        session_id=session_id,
        lease_wait_ms=lease_wait_ms,
    )


def update_action(label: str) -> None:
    _MANAGER.update_action(label)


def show_click_ripple(x: int, y: int, button: str = "left") -> None:
    _MANAGER.show_click_ripple(x, y, button=button)


def notify_background_action(
    app_name: str,
    *,
    kind: str = "browser",
    detail: str | None = None,
    fade_in_ms: int = 250,
    hold_ms: int = 3250,
    fade_out_ms: int = 800,
    duration_ms: int | None = None,
    cooldown_s: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    return _MANAGER.notify_background_action(
        app_name,
        kind=kind,
        detail=detail,
        fade_in_ms=fade_in_ms,
        hold_ms=hold_ms,
        fade_out_ms=fade_out_ms,
        duration_ms=duration_ms,
        cooldown_s=cooldown_s,
        force=force,
    )


def reset_background_toast_cooldown() -> None:
    _MANAGER.reset_background_toast_cooldown()


def default_preview_label(lang: str | None = None) -> str:
    eff_lang = lang or detect_ui_lang()
    return "HUD 预览测试" if eff_lang == "zh" else "HUD Preview"


def preview_hud(
    label: str | None = None,
    duration_ms: int = 1600,
    ripple_xy: tuple[int, int] | None = None,
) -> dict[str, Any]:
    return _MANAGER.preview_hud(label=label, duration_ms=duration_ms, ripple_xy=ripple_xy)


@contextmanager
def helper_reload():
    """Interrupt in-flight calls, and keep the old manager usable if reloading fails."""
    old = _MANAGER
    try:
        old.shutdown(retire=True)
        yield
    finally:
        with old._lock:
            if _MANAGER is not old:
                old._successor = _MANAGER
                if old._paused:
                    _MANAGER.trigger_cancel(old._pause_reason or "esc", release_inputs=False)
            else:
                if not old._paused and old._cancel_event.reason == "helper_reload":
                    old.release_lease(force=True)
                    old._cancel_event = _CancelEvent()


def shutdown() -> None:
    _MANAGER.shutdown()
