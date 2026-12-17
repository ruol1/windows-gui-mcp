"""
Minimal pure-Win32 System Tray Icon for the persistent Streamable HTTP daemon (v2.2.0).

Zero external dependencies beyond Pillow & Win32 ctypes:
  - Runs ONLY in persistent `streamable-http` daemon mode (never clutters tray in Stdio mode)
  - Renders `assets/logo.png` into crisp active (color) and paused (grayscale) Win32 HICONs
  - Auto-recovers tray icon on Explorer restart (`TaskbarCreated` message)
  - Clean minimal right-click menu:
      - Status header (version, elevation, active/disabled)
      - 关闭 AI 控屏 / 开启 AI 控屏 (instant toggle without UAC or editor reconnect)
      - 物理甩鼠接管 (mouse_override toggle)
      - 单按 Esc 急停 / 双击 Esc 急停 / 关闭 Esc 急停 (radio group)
      - 查看操作审计日志 (opens state/audit.jsonl)
      - 退出后台服务 (clean NIM_DELETE + process exit)
"""

from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import threading
from typing import Callable

from PIL import Image, ImageDraw, ImageOps

import gui_audit
import gui_overlay

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_RBUTTONUP = 0x0205
WM_LBUTTONDBLCLK = 0x0203
WM_CONTEXTMENU = 0x007B
WM_APP = 0x8000
WM_TRAY_CALLBACK = WM_APP + 201
WM_TRAY_SYNC = WM_APP + 202
WM_TRAY_QUIT = WM_APP + 203

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002

NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

MF_STRING = 0x00000000
MF_GRAYED = 0x00000001
MF_CHECKED = 0x00000008
MF_POPUP = 0x00000010
MF_SEPARATOR = 0x00000800
MF_BYCOMMAND = 0x00000000
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

_TRAY_I18N: dict[str, dict[str, str]] = {
    "zh": {
        "elevated_short": "提权",
        "standard_short": "标准",
        "elevated_running": "提权运行中",
        "standard_running": "标准运行中",
        "tip_disabled": "AI 控屏已关闭",
        "tip_running": "运行中 ({elev} :{port})",
        "header_disabled": "Windows GUI MCP v{ver} · 已关闭控屏",
        "header_active": "● Windows GUI MCP v{ver} · {elev}",
        "enable_control": "开启 AI 控屏",
        "disable_control": "关闭 AI 控屏",
        "foreground": "前台展示操作",
        "background": "后台优先，仅必要时使用前台",
        "mouse_override": "物理甩鼠接管（前台操作 1.6 秒后生效）",
        "stop_submenu": "停止电脑操控",
        "esc_single": "单击 ESC",
        "esc_double": "双击 ESC",
        "esc_off": "无",
        "audit_log": "查看操作审计日志",
        "quit_daemon": "退出后台服务",
    },
    "en": {
        "elevated_short": "Elevated",
        "standard_short": "Standard",
        "elevated_running": "Elevated",
        "standard_running": "Standard",
        "tip_disabled": "AI Control Off",
        "tip_running": "Running ({elev} :{port})",
        "header_disabled": "Windows GUI MCP v{ver} · AI Control Off",
        "header_active": "● Windows GUI MCP v{ver} · {elev}",
        "enable_control": "Enable AI Control",
        "disable_control": "Disable AI Control",
        "foreground": "Show actions in foreground",
        "background": "Prefer background when available",
        "mouse_override": "Mouse takeover after 1.6s in foreground",
        "stop_submenu": "Stop Desktop Control",
        "esc_single": "Single Esc",
        "esc_double": "Double Esc",
        "esc_off": "None",
        "audit_log": "View Action Audit Log",
        "quit_daemon": "Exit Background Service",
    },
}


def get_tray_strings(lang: str | None = None) -> dict[str, str]:
    eff = lang or gui_overlay.detect_ui_lang()
    return _TRAY_I18N["zh"] if eff == "zh" else _TRAY_I18N["en"]

DIB_RGB_COLORS = 0
BI_RGB = 0

ID_TOGGLE_ENABLED = 1001
ID_TOGGLE_MOUSE_OVR = 1002
ID_ESC_SINGLE = 1003
ID_ESC_DOUBLE = 1004
ID_ESC_OFF = 1005
ID_OPEN_AUDIT = 1006
ID_QUIT_DAEMON = 1007
ID_BACKGROUND = 1008
ID_FOREGROUND = 1009

TIMER_POLL_ID = 91
TIMER_POLL_MS = 1200

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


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


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class _ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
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


kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
user32.UnregisterClassW.restype = wintypes.BOOL
user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT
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
user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.AppendMenuW.restype = wintypes.BOOL
user32.CheckMenuRadioItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.CheckMenuRadioItem.restype = wintypes.BOOL
user32.TrackPopupMenu.argtypes = [
    wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
]
user32.TrackPopupMenu.restype = wintypes.BOOL
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.DestroyMenu.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM]
user32.PostThreadMessageW.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
user32.KillTimer.restype = wintypes.BOOL
user32.CreateIconIndirect.argtypes = [ctypes.POINTER(_ICONINFO)]
user32.CreateIconIndirect.restype = wintypes.HICON
user32.DestroyIcon.argtypes = [wintypes.HICON]
user32.DestroyIcon.restype = wintypes.BOOL
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int

gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
gdi32.CreateBitmap.restype = wintypes.HBITMAP
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL

shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL


def _build_icon_image(logo_path: Path | None, disabled: bool = False, size: int = 32) -> Image.Image:
    if logo_path and logo_path.is_file():
        im = Image.open(logo_path).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    else:
        im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        d.rounded_rectangle([2, 2, size - 3, size - 3], radius=8, fill=(24, 24, 28, 255), outline=(234, 179, 8, 255), width=2)
        d.ellipse([size // 3, size // 3, size - size // 3, size - size // 3], fill=(248, 250, 252, 255))

    if disabled:
        # Desaturate + dim slightly + subtle amber dot to indicate AI control disabled
        r, g, b, a = im.split()
        gray = ImageOps.grayscale(Image.merge("RGB", (r, g, b)))
        gray = gray.point(lambda p: int(p * 0.65))
        im = Image.merge("RGBA", (gray, gray, gray, a))
        d = ImageDraw.Draw(im)
        br = max(5, size // 5)
        cx, cy = size - br - 1, size - br - 1
        d.ellipse([cx - br, cy - br, cx + br, cy + br], fill=(245, 158, 11, 255), outline=(24, 24, 28, 255), width=1)
    return im


def pil_to_hicon(img: Image.Image) -> int:
    """Convert a Pillow RGBA image into a native Win32 32-bit ARGB HICON."""
    rgba = img.convert("RGBA")
    w, h = rgba.size
    r, g, b, a = rgba.split()
    bgra = Image.merge("RGBA", (b, g, r, a)).tobytes()

    bmi = _BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # top-down DIB
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = BI_RGB
    bmi.bmiHeader.biSizeImage = len(bgra)

    screen_dc = user32.GetDC(None)
    bits = ctypes.c_void_p()
    hbm_color = gdi32.CreateDIBSection(screen_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
    user32.ReleaseDC(None, screen_dc)
    if not hbm_color or not bits.value:
        return 0
    ctypes.memmove(bits.value, bgra, len(bgra))

    hbm_mask = gdi32.CreateBitmap(w, h, 1, 1, None)
    ii = _ICONINFO(fIcon=True, xHotspot=0, yHotspot=0, hbmMask=hbm_mask, hbmColor=hbm_color)
    hicon = user32.CreateIconIndirect(ctypes.byref(ii))
    gdi32.DeleteObject(hbm_color)
    if hbm_mask:
        gdi32.DeleteObject(hbm_mask)
    return int(hicon or 0)


class TrayIconManager:
    def __init__(self):
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._tid: int = 0
        self._hwnd: int = 0
        self._logo_path: Path | None = None
        self._version: str = "2.2.0"
        self._is_elevated: bool = False
        self._port: int = 18765
        self._on_quit: Callable[[], None] | None = None
        self._icon_active: int = 0
        self._icon_disabled: int = 0
        self._last_disabled_state: bool | None = None
        self._nid_added: bool = False
        self._wndproc_ref = None
        self._class_name = f"AgyWinGuiTray_{os.getpid()}_{id(self):x}"
        self._wm_taskbar_created = int(user32.RegisterWindowMessageW("TaskbarCreated"))

    def start(
        self,
        *,
        logo_path: Path | None = None,
        version: str = "2.2.0",
        is_elevated: bool = False,
        port: int = 18765,
        on_quit: Callable[[], None] | None = None,
    ) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._logo_path = logo_path
            self._version = version
            self._is_elevated = is_elevated
            self._port = port
            self._on_quit = on_quit
            t = threading.Thread(target=self._loop, name="win-gui-tray", daemon=True)
            self._thread = t
            t.start()
        return True

    def stop(self) -> None:
        with self._lock:
            tid = self._tid
            t = self._thread
        if tid:
            try:
                user32.PostThreadMessageW(tid, WM_TRAY_QUIT, 0, 0)
            except Exception:
                pass
        if t and t.is_alive():
            t.join(timeout=1.5)
        with self._lock:
            self._thread = None
            self._tid = 0

    def _is_manually_disabled(self) -> bool:
        st = gui_overlay.status()
        return bool(st.get("paused") and st.get("pause_reason") == "manual_pause")

    def _tooltip_text(self, disabled: bool) -> str:
        tr = get_tray_strings()
        elev = tr["elevated_short"] if self._is_elevated else tr["standard_short"]
        state_str = tr["tip_disabled"] if disabled else tr["tip_running"].format(elev=elev, port=self._port)
        return f"Windows GUI MCP v{self._version} · {state_str}"[:127]

    def _sync_icon(self, force_add: bool = False) -> None:
        if not self._hwnd:
            return
        disabled = self._is_manually_disabled()
        if not force_add and self._nid_added and disabled == self._last_disabled_state:
            return
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY_CALLBACK
        nid.hIcon = self._icon_disabled if disabled else self._icon_active
        nid.szTip = self._tooltip_text(disabled)
        op = NIM_ADD if (force_add or not self._nid_added) else NIM_MODIFY
        if shell32.Shell_NotifyIconW(op, ctypes.byref(nid)):
            self._nid_added = True
            self._last_disabled_state = disabled

    def _remove_icon(self) -> None:
        if self._hwnd and self._nid_added:
            nid = _NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
            nid.hWnd = self._hwnd
            nid.uID = 1
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            self._nid_added = False

    def _open_audit_log(self) -> None:
        p = gui_audit.audit_log_path()
        if not p.is_file():
            try:
                p.write_text("", encoding="utf-8")
            except Exception:
                pass
        try:
            subprocess.Popen(["notepad.exe", str(p)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            try:
                os.startfile(str(p.parent))  # type: ignore[attr-defined]
            except Exception:
                pass

    def _show_context_menu(self) -> None:
        st = gui_overlay.status()
        tr = get_tray_strings()
        disabled = bool(st.get("paused") and st.get("pause_reason") == "manual_pause")
        mouse_ovr = bool(st.get("mouse_override"))
        cm = str(st.get("cancel_mode") or "esc")
        elev = tr["elevated_running"] if self._is_elevated else tr["standard_running"]
        header = (
            tr["header_disabled"].format(ver=self._version)
            if disabled
            else tr["header_active"].format(ver=self._version, elev=elev)
        )

        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        hsub = user32.CreatePopupMenu()
        try:
            user32.AppendMenuW(hmenu, MF_STRING | MF_GRAYED, 0, header)
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(
                hmenu,
                MF_STRING,
                ID_TOGGLE_ENABLED,
                tr["enable_control"] if disabled else tr["disable_control"],
            )
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, ID_BACKGROUND, tr["background"])
            user32.AppendMenuW(hmenu, MF_STRING, ID_FOREGROUND, tr["foreground"])
            selected = ID_FOREGROUND if st.get("default_execution_mode") == "foreground" else ID_BACKGROUND
            user32.CheckMenuRadioItem(hmenu, ID_BACKGROUND, ID_FOREGROUND, selected, MF_BYCOMMAND)
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(
                hmenu,
                MF_STRING | (MF_CHECKED if mouse_ovr else 0),
                ID_TOGGLE_MOUSE_OVR,
                tr["mouse_override"],
            )
            if hsub:
                user32.AppendMenuW(hsub, MF_STRING, ID_ESC_SINGLE, tr["esc_single"])
                user32.AppendMenuW(hsub, MF_STRING, ID_ESC_DOUBLE, tr["esc_double"])
                user32.AppendMenuW(hsub, MF_STRING, ID_ESC_OFF, tr["esc_off"])
                checked_id = (
                    ID_ESC_DOUBLE if cm == "double_esc" else (ID_ESC_OFF if cm == "off" else ID_ESC_SINGLE)
                )
                user32.CheckMenuRadioItem(hsub, ID_ESC_SINGLE, ID_ESC_OFF, checked_id, MF_BYCOMMAND)
                user32.AppendMenuW(hmenu, MF_POPUP, int(hsub), tr["stop_submenu"])
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, ID_OPEN_AUDIT, tr["audit_log"])
            user32.AppendMenuW(hmenu, MF_STRING, ID_QUIT_DAEMON, tr["quit_daemon"])

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(self._hwnd)
            cmd = user32.TrackPopupMenu(
                hmenu,
                TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                pt.x,
                pt.y,
                0,
                self._hwnd,
                None,
            )
            user32.PostMessageW(self._hwnd, WM_NULL, 0, 0)
            self._handle_menu_cmd(int(cmd))
        finally:
            # Destroying the parent popup menu also destroys any attached child submenus
            user32.DestroyMenu(hmenu)

    def _handle_menu_cmd(self, cmd: int) -> None:
        if cmd == ID_TOGGLE_ENABLED:
            if self._is_manually_disabled():
                gui_overlay.resume(by_user_hotkey=True)
            else:
                gui_overlay.trigger_cancel("manual_pause", release_inputs=True)
            self._sync_icon()
        elif cmd in (ID_BACKGROUND, ID_FOREGROUND):
            gui_overlay.configure(execution_mode="foreground" if cmd == ID_FOREGROUND else "background")
        elif cmd == ID_TOGGLE_MOUSE_OVR:
            cur = bool(gui_overlay.status().get("mouse_override"))
            gui_overlay.configure(mouse_override=not cur)
        elif cmd == ID_ESC_SINGLE:
            gui_overlay.configure(cancel_mode="esc")
        elif cmd == ID_ESC_DOUBLE:
            gui_overlay.configure(cancel_mode="double_esc")
        elif cmd == ID_ESC_OFF:
            gui_overlay.configure(cancel_mode="off")
        elif cmd == ID_OPEN_AUDIT:
            self._open_audit_log()
        elif cmd == ID_QUIT_DAEMON:
            self._remove_icon()
            cb = self._on_quit
            if cb is not None:
                threading.Thread(target=cb, daemon=True).start()
            else:
                os._exit(0)

    def _loop(self) -> None:
        self._tid = int(kernel32.GetCurrentThreadId())
        hinst = kernel32.GetModuleHandleW(None)

        self._icon_active = pil_to_hicon(_build_icon_image(self._logo_path, disabled=False, size=32))
        self._icon_disabled = pil_to_hicon(_build_icon_image(self._logo_path, disabled=True, size=32))

        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_TRAY_CALLBACK:
                ev = int(lparam) & 0xFFFF
                if ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._show_context_menu()
                elif ev == WM_LBUTTONDBLCLK:
                    # Double-click tray icon toggles AI control quickly
                    self._handle_menu_cmd(ID_TOGGLE_ENABLED)
                return 0
            if msg == self._wm_taskbar_created and self._wm_taskbar_created != 0:
                self._sync_icon(force_add=True)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_wndproc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = self._class_name
        reg = bool(user32.RegisterClassExW(ctypes.byref(wc)))

        self._hwnd = int(
            user32.CreateWindowExW(
                0, self._class_name, "AgyWinGuiTrayWindow", 0,
                0, 0, 0, 0, None, None, hinst, None,
            )
            or 0
        )
        if not self._hwnd:
            return

        self._sync_icon(force_add=True)
        user32.SetTimer(self._hwnd, TIMER_POLL_ID, TIMER_POLL_MS, None)

        msg = wintypes.MSG()
        while True:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret <= 0:
                break
            if msg.message == WM_TRAY_QUIT:
                break
            if msg.message == WM_TIMER and msg.wParam == TIMER_POLL_ID:
                self._sync_icon()
                continue
            if msg.message == WM_TRAY_SYNC:
                self._sync_icon()
                continue
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        try:
            user32.KillTimer(self._hwnd, TIMER_POLL_ID)
        except Exception:
            pass
        self._remove_icon()
        if self._hwnd:
            user32.DestroyWindow(self._hwnd)
            self._hwnd = 0
        if self._icon_active:
            user32.DestroyIcon(self._icon_active)
            self._icon_active = 0
        if self._icon_disabled:
            user32.DestroyIcon(self._icon_disabled)
            self._icon_disabled = 0
        if reg:
            user32.UnregisterClassW(self._class_name, hinst)
        self._tid = 0


_TRAY = TrayIconManager()
atexit.register(_TRAY.stop)


def start(**kwargs) -> bool:
    return _TRAY.start(**kwargs)


def stop() -> None:
    _TRAY.stop()
