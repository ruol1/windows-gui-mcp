"""Identify the interactive desktop and live Windows application windows (unrestricted scope)."""

import ctypes
import json
import os
import re
import shutil
import subprocess
import time
import uuid
import winreg
from ctypes import wintypes
from pathlib import Path


SYSTEM = Path(os.environ.get("SystemRoot", r"C:\Windows"))
SYSTEM_DRIVE = os.environ.get("SystemDrive", "C:")
PROGRAM_DIRS = {
    Path(os.environ.get("ProgramFiles", SYSTEM_DRIVE + r"\Program Files")),
    Path(os.environ.get("ProgramW6432", SYSTEM_DRIVE + r"\Program Files")),
    Path(os.environ.get("ProgramFiles(x86)", SYSTEM_DRIVE + r"\Program Files (x86)")),
}
FRIENDLY_APP_ALIASES: dict[str, tuple[str, ...]] = {
    "notepad": ("notepad.exe",),
    "记事本": ("notepad.exe",),
    "calculator": ("calc.exe", "calculatorapp.exe"),
    "calc": ("calc.exe", "calculatorapp.exe"),
    "计算器": ("calc.exe", "calculatorapp.exe"),
    "paint": ("mspaint.exe",),
    "mspaint": ("mspaint.exe",),
    "画图": ("mspaint.exe",),
    "powerpoint": ("powerpnt.exe", "PowerPoint"),
    "ppt": ("powerpnt.exe", "PowerPoint"),
    "word": ("winword.exe", "Word"),
    "excel": ("excel.exe", "Excel"),
    "chrome": ("chrome.exe", "Google Chrome"),
    "google chrome": ("chrome.exe", "Google Chrome"),
    "谷歌": ("chrome.exe", "Google Chrome"),
    "谷歌浏览器": ("chrome.exe", "Google Chrome"),
    "edge": ("msedge.exe", "Microsoft Edge"),
    "msedge": ("msedge.exe", "Microsoft Edge"),
    "微软浏览器": ("msedge.exe", "Microsoft Edge"),
    "weixin": ("Weixin.exe", "WeChat.exe", "微信"),
    "wechat": ("Weixin.exe", "WeChat.exe", "微信"),
    "微信": ("Weixin.exe", "WeChat.exe", "微信"),
    "wemeet": ("wemeetapp.exe", "腾讯会议"),
    "tencent meeting": ("wemeetapp.exe", "腾讯会议"),
    "腾讯会议": ("wemeetapp.exe", "腾讯会议"),
    "baidunetdisk": ("BaiduNetdisk.exe", "BaiduNetdiskUnite.exe", "百度网盘"),
    "baidu": ("BaiduNetdisk.exe", "BaiduNetdiskUnite.exe", "百度网盘"),
    "百度网盘": ("BaiduNetdisk.exe", "BaiduNetdiskUnite.exe", "百度网盘"),
    "clash": ("clash-verge.exe", "Clash Verge"),
    "clash verge": ("clash-verge.exe", "Clash Verge"),
    "clash-verge": ("clash-verge.exe", "Clash Verge"),
    "cursor": ("Cursor.exe", "Cursor"),
    "typora": ("Typora.exe", "Typora"),
    "pixpin": ("PixPin.exe", "PixPin"),
    "terminal": ("wt.exe",),
    "wt": ("wt.exe",),
    "终端": ("wt.exe",),
    "snipping": ("SnippingTool.exe",),
    "截图": ("SnippingTool.exe",),
    "explorer": ("explorer.exe", "File Explorer"),
    "资源管理器": ("explorer.exe", "File Explorer"),
    "文件资源管理器": ("explorer.exe", "File Explorer"),
    "taskmgr": ("taskmgr.exe",),
    "任务管理器": ("taskmgr.exe",),
    "7zip": ("7zFM.exe", "7-Zip File Manager"),
    "7-zip": ("7zFM.exe", "7-Zip File Manager"),
    "chatgpt": ("ChatGPT.exe", "ChatGPT"),
    "codex": ("Codex.exe", "Codex", "ChatGPT.exe", "ChatGPT"),
    "antigravity": ("Antigravity.exe", "Antigravity"),
    "反重力": ("Antigravity.exe", "Antigravity"),
    "mihoyo": ("HYP.exe", "米哈游启动器"),
    "hyp": ("HYP.exe", "米哈游启动器"),
    "米哈游": ("HYP.exe", "米哈游启动器"),
    "米哈游启动器": ("HYP.exe", "米哈游启动器"),
    "zzz": ("绝区零",),
    "绝区零": ("绝区零",),
    "settings": ("ms-settings:", "设置", "Settings"),
    "设置": ("ms-settings:", "设置", "Settings"),
    "photos": ("照片", "Photos"),
    "照片": ("照片", "Photos"),
    "sticky notes": ("便笺", "Sticky Notes"),
    "便笺": ("便笺", "Sticky Notes"),
    "store": ("Microsoft Store", "微软商店"),
    "应用商店": ("Microsoft Store", "微软商店"),
    "clock": ("时钟", "Clock"),
    "时钟": ("时钟", "Clock"),
}
CANONICAL_NAMES = {
    "notepad.exe": "notepad",
    "calc.exe": "calculator",
    "calculatorapp.exe": "calculator",
    "mspaint.exe": "paint",
    "powerpnt.exe": "powerpoint",
    "winword.exe": "word",
    "excel.exe": "excel",
    "chrome.exe": "chrome",
    "msedge.exe": "msedge",
    "weixin.exe": "weixin",
    "wechat.exe": "weixin",
}
_SHORTCUT_IGNORE_KEYWORDS = ("uninstall", "卸载", "help", "帮助", "manual", "docs", "release notes", "website")
_ADMIN_ONLY_APPS = {"taskmgr.exe", "regedit.exe", "perfmon.exe", "mmc.exe"}
_VERIFIED_UWP_HWNDS: dict[int, str] = {}

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

def _query_current_dpi_awareness() -> str:
    """Query the process/thread's actual effective DPI awareness mode without assuming E_ACCESSDENIED == v1."""
    try:
        get_ctx = user32.GetThreadDpiAwarenessContext
        get_ctx.argtypes = []
        get_ctx.restype = ctypes.c_void_p
        eq_ctx = user32.AreDpiAwarenessContextsEqual
        eq_ctx.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        eq_ctx.restype = wintypes.BOOL
        cur = get_ctx()
        if cur:
            if eq_ctx(cur, ctypes.c_void_p(-4)):
                return "per_monitor_v2"
            if eq_ctx(cur, ctypes.c_void_p(-3)):
                return "per_monitor_v1"
            if eq_ctx(cur, ctypes.c_void_p(-2)):
                return "system_dpi"
            if eq_ctx(cur, ctypes.c_void_p(-1)):
                return "unaware"
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        get_aw = shcore.GetProcessDpiAwareness
        get_aw.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_int)]
        get_aw.restype = ctypes.c_long
        val = ctypes.c_int(0)
        if get_aw(None, ctypes.byref(val)) == 0:
            return {0: "unaware", 1: "system_dpi", 2: "per_monitor_v1"}.get(int(val.value), "unchanged")
    except Exception:
        pass
    return "unchanged"


def enable_per_monitor_dpi_awareness() -> str:
    """
    Request Per-Monitor V2 DPI awareness before any Win32 coordinate API runs so mixed-DPI
    multi-monitor setups stay 1:1 aligned with physical screen pixels and agent-desktop.exe.
    Falls back cleanly to Per-Monitor v1 and System DPI on older Windows builds, and accurately
    reports the active awareness mode on subsequent importlib.reload() calls.
    """
    try:
        fn = user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = wintypes.BOOL
        if fn(ctypes.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            return "per_monitor_v2"
        cur = _query_current_dpi_awareness()
        if cur not in ("unchanged", "unaware"):
            return cur
    except Exception:
        pass
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        fn2 = shcore.SetProcessDpiAwareness
        fn2.argtypes = [ctypes.c_int]
        fn2.restype = ctypes.c_long
        hr = fn2(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        if hr == 0:
            return "per_monitor_v1"
        if hr == -2147024891:  # E_ACCESSDENIED (already set): inspect actual mode
            cur = _query_current_dpi_awareness()
            if cur != "unchanged":
                return cur
    except Exception:
        pass
    try:
        if user32.SetProcessDPIAware():
            return "system_dpi"
    except Exception:
        pass
    return _query_current_dpi_awareness()


# Keep Win32 point/window APIs aligned with physical Per-Monitor V2 DPI coordinates even when imported first.
DPI_AWARENESS_MODE = enable_per_monitor_dpi_awareness()


def _bind(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

window_station = _bind(user32, "GetProcessWindowStation", wintypes.HANDLE)
thread_desktop = _bind(user32, "GetThreadDesktop", wintypes.HANDLE, wintypes.DWORD)
foreground_window = _bind(user32, "GetForegroundWindow", wintypes.HWND)
shell_window = _bind(user32, "GetShellWindow", wintypes.HWND)
set_foreground_window = _bind(user32, "SetForegroundWindow", wintypes.BOOL, wintypes.HWND)
bring_window_to_top = _bind(user32, "BringWindowToTop", wintypes.BOOL, wintypes.HWND)
show_window = _bind(user32, "ShowWindow", wintypes.BOOL, wintypes.HWND, ctypes.c_int)
attach_thread_input = _bind(user32, "AttachThreadInput", wintypes.BOOL, wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
is_user_an_admin = _bind(shell32, "IsUserAnAdmin", wintypes.BOOL)
is_iconic = _bind(user32, "IsIconic", wintypes.BOOL, wintypes.HWND)
is_window = _bind(user32, "IsWindow", wintypes.BOOL, wintypes.HWND)
is_window_visible = _bind(user32, "IsWindowVisible", wintypes.BOOL, wintypes.HWND)
is_window_enabled = _bind(user32, "IsWindowEnabled", wintypes.BOOL, wintypes.HWND)
get_last_active_popup = _bind(user32, "GetLastActivePopup", wintypes.HWND, wintypes.HWND)
get_dlg_item = _bind(user32, "GetDlgItem", wintypes.HWND, wintypes.HWND, ctypes.c_int)
find_window_ex = _bind(
    user32, "FindWindowExW", wintypes.HWND, wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR
)
enum_windows = _bind(user32, "EnumWindows", wintypes.BOOL, WNDENUMPROC, wintypes.LPARAM)
enum_child_windows = _bind(user32, "EnumChildWindows", wintypes.BOOL, wintypes.HWND, WNDENUMPROC, wintypes.LPARAM)
get_window_text_len = _bind(user32, "GetWindowTextLengthW", ctypes.c_int, wintypes.HWND)
get_window_text = _bind(user32, "GetWindowTextW", ctypes.c_int, wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
get_class_name = _bind(user32, "GetClassNameW", ctypes.c_int, wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
get_window_rect = _bind(user32, "GetWindowRect", wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.RECT))
send_message_timeout = _bind(
    user32, "SendMessageTimeoutW", wintypes.LPARAM,
    wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
)
user_object_info = _bind(
    user32, "GetUserObjectInformationW", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
    wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
)
window_thread = _bind(
    user32, "GetWindowThreadProcessId", wintypes.DWORD, wintypes.HWND, ctypes.POINTER(wintypes.DWORD)
)
window_from_point = _bind(user32, "WindowFromPoint", wintypes.HWND, wintypes.POINT)
window_ancestor = _bind(user32, "GetAncestor", wintypes.HWND, wintypes.HWND, wintypes.UINT)
get_window = _bind(user32, "GetWindow", wintypes.HWND, wintypes.HWND, wintypes.UINT)
post_message = _bind(
    user32, "PostMessageW", wintypes.BOOL, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)
current_thread_id = _bind(kernel32, "GetCurrentThreadId", wintypes.DWORD)
current_process_id = _bind(kernel32, "GetCurrentProcessId", wintypes.DWORD)
pid_to_session = _bind(
    kernel32, "ProcessIdToSessionId", wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)
)
open_process = _bind(kernel32, "OpenProcess", wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
image_name = _bind(
    kernel32, "QueryFullProcessImageNameW", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
    wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
)
close_handle = _bind(kernel32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_get_current_process = _bind(kernel32, "GetCurrentProcess", wintypes.HANDLE)
_local_free = _bind(kernel32, "LocalFree", ctypes.c_void_p, ctypes.c_void_p)
_open_proc_token_query = _bind(
    advapi32, "OpenProcessToken", wintypes.BOOL,
    wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
)
_get_token_information = _bind(
    advapi32, "GetTokenInformation", wintypes.BOOL,
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
)
_convert_sid_to_string_sid = _bind(
    advapi32, "ConvertSidToStringSidW", wintypes.BOOL,
    ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
)


def _user_object_name(handle):
    buffer = ctypes.create_unicode_buffer(256)
    size = wintypes.DWORD()
    if handle and user_object_info(handle, 2, buffer, ctypes.sizeof(buffer), ctypes.byref(size)):
        return buffer.value
    return None


def is_elevated() -> bool:
    try:
        return bool(is_user_an_admin())
    except Exception:
        return False


def current_user_sid() -> str | None:
    """Return the current process token's User SID string (e.g. 'S-1-5-21-...'), or None."""
    h_tok = wintypes.HANDLE()
    if not _open_proc_token_query(_get_current_process(), 0x0008, ctypes.byref(h_tok)):  # TOKEN_QUERY
        return None
    try:
        needed = wintypes.DWORD(0)
        _get_token_information(h_tok, 1, None, 0, ctypes.byref(needed))  # TokenUser = 1
        if not needed.value:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not _get_token_information(h_tok, 1, buf, needed.value, ctypes.byref(needed)):
            return None
        sid_ptr = ctypes.c_void_p.from_buffer(buf).value
        if not sid_ptr:
            return None
        str_ptr = ctypes.c_void_p()
        if not _convert_sid_to_string_sid(sid_ptr, ctypes.byref(str_ptr)) or not str_ptr.value:
            return None
        try:
            return ctypes.wstring_at(str_ptr.value)
        finally:
            _local_free(str_ptr.value)
    except Exception:
        return None
    finally:
        close_handle(h_tok)


def harden_private_dir_dacl(directory: Path) -> bool:
    """
    Strip inherited ACEs (such as CodexSandboxUsers or extra group ACEs from %USERPROFILE%)
    and restrict directory & child DACLs strictly to SYSTEM, Administrators, and the current user SID
    so agent-desktop.exe's private state file DACL validation always succeeds.
    Note: (OI)(CI) flags are valid only on directories; children are reset to inherit cleanly from
    the hardened directory (never applying (OI)(CI) directly to files with /T).
    """
    directory.mkdir(parents=True, exist_ok=True)
    icacls_exe = SYSTEM / "System32" / "icacls.exe"
    exe = str(icacls_exe) if icacls_exe.is_file() else "icacls"
    sid = current_user_sid()
    dir_grants = ["*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"]
    file_grants = ["*S-1-5-18:F", "*S-1-5-32-544:F"]
    if sid and sid not in ("S-1-5-18", "S-1-5-32-544"):
        dir_grants.append(f"*{sid}:(OI)(CI)F")
        file_grants.append(f"*{sid}:F")
    kw = dict(
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        # 1. Harden the directory itself (no /T so (OI)(CI) is never applied to files)
        proc = subprocess.run([exe, str(directory), "/inheritance:r", "/grant:r", *dir_grants, "/Q"], **kw)
        if proc.returncode != 0:
            return False
        # 2. Reset any existing children to inherit clean ACEs from the hardened parent directory
        for child in directory.iterdir():
            if child.is_dir():
                subprocess.run([exe, str(child), "/reset", "/T", "/C", "/Q"], **kw)
            else:
                subprocess.run([exe, str(child), "/inheritance:r", "/grant:r", *file_grants, "/Q"], **kw)
        return True
    except Exception:
        return False


def agent_desktop_state_dir(plugin_root: Path) -> Path:
    """Isolate agent-desktop state root by token elevation and harden its DACL against untrusted inherited ACEs.

    Prefers Antigravity's writable `PLUGIN_DATA` directory when provided so read-only
    Marketplace/CLI installs never write runtime state inside `${PLUGIN_ROOT}`.
    """
    bucket = "elevated" if is_elevated() else "standard"
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    base_root = Path(plugin_data) if plugin_data else (plugin_root / "state")
    state_dir = base_root / bucket
    harden_private_dir_dacl(state_dir)
    return state_dir


def desktop_identity():
    session = wintypes.DWORD()
    session_known = pid_to_session(current_process_id(), ctypes.byref(session))
    info = {
        "SessionId": session.value if session_known else None,
        "WindowStation": _user_object_name(window_station()),
        "Desktop": _user_object_name(thread_desktop(current_thread_id())),
        "ForegroundHWND": foreground_window() or 0,
        "IsElevated": is_elevated(),
    }
    info["InteractiveDesktop"] = (
        (info["WindowStation"] or "").casefold() == "winsta0"
        and (info["Desktop"] or "").casefold() == "default"
    )
    return info


def hwnd_from_id(window_id: str) -> int:
    if not re.fullmatch(r"w-[1-9][0-9]{0,15}", window_id):
        raise ValueError("Use a window ID returned by gui_list_windows.")
    return int(window_id[2:])


def virtual_desktop_membership(window_ids: list[str]) -> dict[str, bool | None]:
    """Probe top-level windows with one apartment-local IVirtualDesktopManager.

    Unknown (unsupported shell, stale HWND or failed HRESULT) differs from False.
    Never share the COM interface across MCP worker threads.
    """
    ids = dict.fromkeys(window_ids)
    if not ids:
        return ids
    manager = ctypes.c_void_p()
    ole = ctypes.WinDLL("ole32")
    init = _bind(ole, "CoInitializeEx", ctypes.c_long, ctypes.c_void_p, wintypes.DWORD)
    create = _bind(ole, "CoCreateInstance", ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p,
                   wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
    uninit = _bind(ole, "CoUninitialize", None)
    hr = init(None, 2)
    if hr < 0 and hr != -2147417850:  # RPC_E_CHANGED_MODE: already initialized as MTA
        return ids
    try:
        clsid = uuid.UUID("AA509086-5CA9-4C25-8F95-589D3C07B48A").bytes_le
        iid = uuid.UUID("A5CD92FF-29BE-454C-8D04-D82879FB3F1B").bytes_le
        if create(clsid, None, 5, iid, ctypes.byref(manager)) < 0 or not manager.value:
            return ids
        table = ctypes.cast(manager, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        release = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(table[2])
        try:
            query = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND,
                                       ctypes.POINTER(wintypes.BOOL))(table[3])
            for wid in ids:
                try:
                    hwnd = hwnd_from_id(wid)
                    current = wintypes.BOOL()
                    if is_window(hwnd) and query(manager, hwnd, ctypes.byref(current)) == 0:
                        ids[wid] = bool(current.value)
                except (ValueError, OSError, TypeError):
                    continue
        finally:
            release(manager)
    finally:
        if hr >= 0:
            uninit()
    return ids


def is_window_on_current_virtual_desktop(window_id: str) -> bool | None:
    return virtual_desktop_membership([window_id])[window_id]


def _office_paths(exe: str):
    for directory in sorted(PROGRAM_DIRS):
        root = directory / "Microsoft Office"
        yield root / "root" / "Office16" / exe
        yield root / "Office16" / exe


def _process_image_path(pid: int) -> Path | None:
    if not pid:
        return None
    process = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        length = wintypes.DWORD(32768)
        path = ctypes.create_unicode_buffer(length.value)
        if not image_name(process, 0, path, ctypes.byref(length)):
            return None
        return Path(path.value)
    finally:
        close_handle(process)


def _uwp_child_pids(hwnd: int, host_pid: int) -> list[int]:
    """Find hosted UWP CoreWindow process IDs beneath an ApplicationFrameHost window."""
    found: list[int] = []
    seen = {host_pid}

    def _callback(child_hwnd, _lparam):
        cpid = wintypes.DWORD()
        if window_thread(child_hwnd, ctypes.byref(cpid)) and cpid.value and cpid.value not in seen:
            seen.add(cpid.value)
            found.append(cpid.value)
        return True

    enum_child_windows(hwnd, WNDENUMPROC(_callback), 0)
    return found


def _canonical_app_name(exe_name: str) -> str:
    low = exe_name.strip().casefold()
    if low in CANONICAL_NAMES:
        return CANONICAL_NAMES[low]
    if low.endswith(".exe"):
        return low[:-4]
    return low or "unknown"


def window_application(window: dict) -> str | None:
    """Resolve the live application name for any valid top-level HWND (including hosted UWP apps)."""
    hwnd = hwnd_from_id(window["id"])
    if not is_window(hwnd):
        return None

    pid = wintypes.DWORD()
    if window_thread(hwnd, ctypes.byref(pid)):
        top_pid = pid.value
        top_path = _process_image_path(top_pid)
        if top_path is not None:
            if top_path.name.casefold() == "applicationframehost.exe":
                for child_pid in _uwp_child_pids(hwnd, top_pid):
                    child_path = _process_image_path(child_pid)
                    if child_path is not None:
                        name = _canonical_app_name(child_path.name)
                        _VERIFIED_UWP_HWNDS[hwnd] = name
                        return name
                if hwnd in _VERIFIED_UWP_HWNDS:
                    return _VERIFIED_UWP_HWNDS[hwnd]
            else:
                return _canonical_app_name(top_path.name)

    # Fallback to agent-desktop's reported app_name (e.g. elevated window where OpenProcess returns NULL)
    reported = str(window.get("app_name") or "").strip()
    if reported:
        return _canonical_app_name(reported)
    return "unknown"


def listed_window(window: dict) -> dict | None:
    """Resolve one visible driver record without modifying the driver's snapshot."""
    if not window.get("visible"):
        return None
    name = window_application(window)
    if not name:
        return None
    item = {**window, "app": name}
    pid = window.get("pid")
    if item.get("title") or type(pid) is not int or pid <= 0 or pid == current_process_id():
        return item

    # A busy UI thread can time out in the driver. GetWindowTextW reads a foreign
    # caption without waiting for that thread. Never ask our own UI thread here.
    hwnd = hwnd_from_id(window["id"])
    owner = wintypes.DWORD()
    tid = window_thread(hwnd, ctypes.byref(owner))
    if not tid or owner.value != pid:
        return None
    try:
        item["title"] = _hwnd_title(hwnd)
    except (OSError, UnicodeError):
        pass
    if (not is_window_visible(hwnd) or window_thread(hwnd, ctypes.byref(owner)) != tid
            or owner.value != pid):
        return None
    return item


def _norm_app_token(text: str) -> str:
    """Normalize spaces, hyphens, underscores, and dots for fuzzy app name matching."""
    return re.sub(r"[\s\-_.]+", "", (text or "").strip().casefold())


def matches_app_filter(window: dict, resolved_app: str, query: str | None) -> bool:
    """Case-insensitive filter matching app name, exe name, friendly alias, normalized tokens, or window title."""
    if not query:
        return True
    q = query.strip().casefold()
    if not q:
        return True
    q_stem = q[:-4] if q.endswith(".exe") else q
    q_norm = _norm_app_token(q_stem)
    app_low = (resolved_app or "").casefold()
    raw_exe = str(window.get("app_name") or "").casefold()
    raw_stem = raw_exe[:-4] if raw_exe.endswith(".exe") else raw_exe
    title = str(window.get("title") or "").casefold()

    if q in (app_low, raw_exe, raw_stem) or q_stem in (app_low, raw_stem):
        return True
    if q_norm and (
        q_norm in (_norm_app_token(app_low), _norm_app_token(raw_stem), _norm_app_token(title))
        or (len(q_norm) >= 3 and (q_norm in _norm_app_token(app_low) or q_norm in _norm_app_token(raw_stem) or q_norm in _norm_app_token(title)))
    ):
        return True
    aliases = FRIENDLY_APP_ALIASES.get(q_stem, ()) or FRIENDLY_APP_ALIASES.get(q, ())
    if any(
        raw_exe == a.casefold()
        or app_low == _canonical_app_name(a)
        or (not a.casefold().endswith(".exe") and a.casefold() in title)
        for a in aliases
    ):
        return True
    return q in app_low or q in raw_exe or q in title


def _registry_app_path(exe_name: str) -> Path | None:
    """Lookup registered executable path in Windows HKCU/HKLM App Paths."""
    key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, key_path) as k:
                val, _ = winreg.QueryValueEx(k, "")
                if isinstance(val, str) and val.strip():
                    expanded = os.path.expandvars(val.strip().strip('"'))
                    p = Path(expanded)
                    if p.is_file():
                        return p
        except OSError:
            continue
    return None


def _shortcut_search_dirs() -> list[Path]:
    dirs = [
        Path(os.environ.get("ProgramData", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
        Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
        Path(os.environ.get("USERPROFILE", "")) / "Desktop",
    ]
    return [d for d in dirs if d.is_dir()]


def _find_start_menu_shortcut(queries: list[str]) -> Path | None:
    """Resolve an application name (Chinese or English, tolerant of spaces/hyphens) via Start Menu / Desktop .lnk shortcuts."""
    cleaned_queries = [q.strip().casefold() for q in queries if q and q.strip()]
    if not cleaned_queries:
        return None
    norm_queries = [n for n in (_norm_app_token(q) for q in cleaned_queries) if n]
    want_ignored = any(
        any(bad in q for bad in _SHORTCUT_IGNORE_KEYWORDS)
        for q in cleaned_queries
    )
    exact_matches: list[Path] = []
    partial_matches: list[Path] = []
    for base in _shortcut_search_dirs():
        try:
            for p in base.rglob("*.lnk"):
                stem_low = p.stem.casefold()
                stem_norm = _norm_app_token(p.stem)
                if not want_ignored and any(bad in stem_low for bad in _SHORTCUT_IGNORE_KEYWORDS):
                    continue
                if any(stem_low == q for q in cleaned_queries) or (stem_norm and any(stem_norm == nq for nq in norm_queries)):
                    exact_matches.append(p)
                elif any(q in stem_low for q in cleaned_queries) or (stem_norm and any(len(nq) >= 3 and nq in stem_norm for nq in norm_queries)):
                    partial_matches.append(p)
        except OSError:
            continue
    if exact_matches:
        return min(exact_matches, key=lambda x: len(x.stem))
    if partial_matches:
        return min(partial_matches, key=lambda x: len(x.stem))
    return None


_START_APPS_CACHE: tuple[float, list[tuple[str, str]]] = (0.0, [])
_URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]+:")  # 2+ char scheme (excludes C:\ drive letters)


def is_uri_scheme(value: str) -> bool:
    """Return True for valid URI/protocol strings (http://, ms-settings:display, shell:AppsFolder\\..., mailto:...)."""
    return bool(_URI_SCHEME_RE.match((value or "").strip()))


def _load_start_apps_cached(ttl_seconds: float = 120.0) -> list[tuple[str, str]]:
    """Query installed Start / Microsoft Store / UWP apps via warm ps_worker (fallback: Get-StartApps) with 120s cache."""
    global _START_APPS_CACHE
    now = time.monotonic()
    ts, cached = _START_APPS_CACHE
    if cached and (now - ts) < ttl_seconds:
        return cached
    try:
        import ps_worker
        w_res = ps_worker.call("start_apps", {}, timeout=10.0)
        if w_res.get("ok") and isinstance(w_res.get("apps"), list):
            entries = [
                (str(item.get("Name") or "").strip(), str(item.get("AppID") or "").strip())
                for item in w_res["apps"]
                if isinstance(item, dict) and item.get("Name") and item.get("AppID")
            ]
            _START_APPS_CACHE = (now, entries)
            return entries
    except Exception:
        pass
    try:
        proc = subprocess.run(
            [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
                "Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw = proc.stdout.decode("utf-8", errors="replace").strip()
        if proc.returncode == 0 and raw:
            data = json.loads(raw)
            if isinstance(data, dict):
                data = [data]
            entries = [
                (str(item.get("Name") or "").strip(), str(item.get("AppID") or "").strip())
                for item in (data or [])
                if isinstance(item, dict) and item.get("Name") and item.get("AppID")
            ]
            _START_APPS_CACHE = (now, entries)
            return entries
    except Exception:
        pass
    return cached


def _find_start_app_aumid(queries: list[str]) -> str | None:
    """
    Match a friendly EN/ZH app name or package token against Get-StartApps
    (returns 'shell:AppsFolder\\<AppID>'). Checks both DisplayName and AppID
    package segments (e.g. 'codex' -> 'OpenAI.Codex_2p2nqsd0c76g0!App').
    """
    cleaned = [q.strip().casefold() for q in queries if q and q.strip()]
    if not cleaned:
        return None
    norm_queries = [n for n in (_norm_app_token(q) for q in cleaned) if n]
    want_ignored = any(any(bad in q for bad in _SHORTCUT_IGNORE_KEYWORDS) for q in cleaned)
    exact_name: list[tuple[str, str]] = []
    partial_name: list[tuple[str, str]] = []
    exact_appid_tok: list[tuple[str, str]] = []
    partial_appid: list[tuple[str, str]] = []

    for name, app_id in _load_start_apps_cached():
        nl = name.casefold()
        n_norm = _norm_app_token(name)
        if not want_ignored and any(bad in nl for bad in _SHORTCUT_IGNORE_KEYWORDS):
            continue
        if any(nl == q for q in cleaned) or (n_norm and any(n_norm == nq for nq in norm_queries)):
            exact_name.append((name, app_id))
            continue
        if any(q in nl for q in cleaned) or (n_norm and any(len(nq) >= 3 and nq in n_norm for nq in norm_queries)):
            partial_name.append((name, app_id))
            continue

        # Also inspect AppID package prefix (strip publisher hash after '_' and '!EntryPoint')
        aid_head = app_id.split("!", 1)[0].split("_", 1)[0].casefold()
        aid_tokens = [t for t in re.split(r"[\s.\-_\\/]+", aid_head) if t]
        aid_norm = _norm_app_token(aid_head)
        if any(q in aid_tokens for q in cleaned) or any(nq in aid_tokens for nq in norm_queries):
            exact_appid_tok.append((name, app_id))
        elif aid_norm and any(len(nq) >= 4 and nq in aid_norm for nq in norm_queries):
            partial_appid.append((name, app_id))

    for bucket in (exact_name, partial_name, exact_appid_tok, partial_appid):
        if bucket:
            chosen = min(bucket, key=lambda x: len(x[0]))
            return f"shell:AppsFolder\\{chosen[1]}"
    return None


def launch_executable(app: str) -> Path | str:
    """Resolve an application name (EN/ZH), alias, URI, registry App Path, Start Menu .lnk, Store AppID, or exe path."""
    raw = app.strip().strip('"')
    if not raw:
        raise ValueError("Specify an application name or executable path to launch.")

    direct = Path(os.path.expandvars(raw))
    if direct.is_file() or direct.is_dir():
        return direct

    if is_uri_scheme(raw):
        return raw

    low = raw.casefold()
    stem = low[:-4] if low.endswith(".exe") else low
    alias_entries = list(FRIENDLY_APP_ALIASES.get(low, ()) or FRIENDLY_APP_ALIASES.get(stem, ()))

    exe_candidates: list[str] = []
    shortcut_queries: list[str] = [raw]
    for item in alias_entries:
        if is_uri_scheme(item):
            return item
        if item.casefold().endswith(".exe"):
            exe_candidates.append(item)
        else:
            shortcut_queries.append(item)
    default_exe = raw if low.endswith(".exe") else f"{raw}.exe"
    if default_exe not in exe_candidates:
        exe_candidates.append(default_exe)
    if stem not in shortcut_queries:
        shortcut_queries.append(stem)

    local_apps = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps"

    # 1. Windows Registry App Paths (finds Chrome, Edge, Office, Typora, 7-Zip, Windows Terminal, etc.)
    for exe in exe_candidates:
        reg_path = _registry_app_path(exe)
        if reg_path:
            return reg_path

    # 2. System32 / WindowsApps / Office / PATH (prefer real .exe over .cmd/.bat CLI wrappers)
    cmd_fallback: Path | None = None
    for exe in exe_candidates:
        for path in (SYSTEM / "System32" / exe, local_apps / exe, *_office_paths(exe)):
            if path.is_file():
                return path
        found = shutil.which(exe)
        if found:
            fp = Path(found)
            if fp.suffix.casefold() == ".exe":
                return fp
            cmd_fallback = cmd_fallback or fp

    found_raw = shutil.which(raw)
    if found_raw:
        fp = Path(found_raw)
        if fp.suffix.casefold() == ".exe":
            return fp
        cmd_fallback = cmd_fallback or fp

    # 3. Start Menu & Desktop .lnk shortcuts (finds 微信, 腾讯会议, 百度网盘, Clash Verge, Cursor, etc.)
    lnk = _find_start_menu_shortcut(shortcut_queries)
    if lnk:
        return lnk

    # 4. Microsoft Store / UWP / Packaged Start Apps via shell:AppsFolder (finds 照片, 便笺, 时钟, Store apps, etc.)
    aumid_uri = _find_start_app_aumid(shortcut_queries)
    if aumid_uri:
        return aumid_uri

    if cmd_fallback:
        return cmd_fallback

    raise FileNotFoundError(
        f"Application {app!r} was not found in Registry App Paths, PATH, Start Menu shortcuts, or installed Store apps."
    )


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


_open_process_token = _bind(
    advapi32, "OpenProcessToken", wintypes.BOOL,
    wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
)
_duplicate_token_ex = _bind(
    advapi32, "DuplicateTokenEx", wintypes.BOOL,
    wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
    ctypes.POINTER(wintypes.HANDLE),
)
_create_process_with_token = _bind(
    advapi32, "CreateProcessWithTokenW", wintypes.BOOL,
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPWSTR,
    wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
    ctypes.POINTER(_STARTUPINFOW), ctypes.POINTER(_PROCESS_INFORMATION),
)


def _launch_exe_as_medium_user(
    exe_path: Path,
    args: list[str] | None = None,
    *,
    creation_flags: int = 0,
    hide_window: bool = False,
    check_dispatch=None,
) -> int | None:
    """
    When running inside an elevated (High Integrity) MCP daemon, spawn a normal desktop app
    (e.g. Chrome/WeChat) or silent helper worker using the desktop Shell (explorer.exe) primary
    token so the launched process runs cleanly at standard Medium Integrity with full user profile,
    COM ROT visibility, and drag-drop support.
    """
    sh_hwnd = shell_window()
    if not sh_hwnd:
        return None
    sh_pid = wintypes.DWORD()
    window_thread(sh_hwnd, ctypes.byref(sh_pid))
    if not sh_pid.value:
        return None

    h_proc = open_process(0x0400, False, sh_pid.value)  # PROCESS_QUERY_INFORMATION
    if not h_proc:
        return None
    h_tok = wintypes.HANDLE()
    h_dup = wintypes.HANDLE()
    try:
        if not _open_process_token(h_proc, 0x0002 | 0x0008, ctypes.byref(h_tok)):  # TOKEN_DUPLICATE | TOKEN_QUERY
            return None
        if not _duplicate_token_ex(h_tok, 0x02000000, None, 2, 1, ctypes.byref(h_dup)):  # MAXIMUM_ALLOWED, Impersonation, Primary
            return None
        cmdline_str = subprocess.list2cmdline([str(exe_path), *(args or [])])
        cmdline_buf = ctypes.create_unicode_buffer(cmdline_str)
        si = _STARTUPINFOW()
        si.cb = ctypes.sizeof(_STARTUPINFOW)
        if hide_window:
            si.dwFlags = 0x00000001  # STARTF_USESHOWWINDOW
            si.wShowWindow = 0       # SW_HIDE
        pi = _PROCESS_INFORMATION()
        if check_dispatch:
            check_dispatch()
        ok = _create_process_with_token(
            h_dup,
            0x00000001,  # LOGON_WITH_PROFILE
            None,
            cmdline_buf,
            int(creation_flags),
            None,
            str(exe_path.parent),
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            return None
        pid = int(pi.dwProcessId)
        close_handle(pi.hThread)
        close_handle(pi.hProcess)
        return pid
    finally:
        if h_dup.value:
            close_handle(h_dup)
        if h_tok.value:
            close_handle(h_tok)
        close_handle(h_proc)


def _application_id(pid: int) -> str:
    """The package family and entry point identify a Store app across splash windows."""
    query = getattr(kernel32, "GetApplicationUserModelId", None)
    process = open_process(0x1000, False, pid) if query and pid else None
    if not process:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        size = wintypes.DWORD(len(buf))
        if query(wintypes.HANDLE(process), ctypes.byref(size), buf) == 0:
            return buf.value.casefold()
        return ""
    finally:
        close_handle(process)


def _window_processes(window):
    pid = int(window.get("pid") or 0)
    if pid:
        yield pid
        if str(window.get("app_name") or "").casefold() == "applicationframehost.exe":
            yield from _uwp_child_pids(hwnd_from_id(window["id"]), pid)


def _shortcut_target(path: Path) -> str:
    import ps_worker
    try:
        result = ps_worker.call("shortcut_target", {"path": str(path.absolute())}, timeout=3.0)
        return str(result.get("target") or "") if result.get("ok") else ""
    except Exception:
        return ""


def _folder_windows(windows: list[dict], folder: Path) -> list[dict] | None:
    import ps_worker
    try:
        data = ps_worker.call("explorer_windows", {"limit": 1}, timeout=3.0)
        if not data.get("ok") or data.get("skipped"):
            return None
        paths = {}
        for row in data["windows"]:
            if not row.get("path"):
                return None
            paths.setdefault(f"w-{row['hwnd']}", set()).add(Path(row["path"]))
    except Exception:
        return None
    # Shell.Windows can enumerate multiple tabs sharing one HWND. The active
    # path cannot be inferred from their order.
    ids = {wid for wid, values in paths.items() if folder in values}
    if any(len(paths[wid]) > 1 for wid in ids):
        return None
    matches = [w for w in windows if w["id"] in ids and w.get("app") == "explorer"]
    return matches if len(matches) == len(ids) else None


def _protocol_handler(scheme: str) -> str:
    """Query the registered open command without invoking it."""
    buf = ctypes.create_unicode_buffer(32768)
    n = wintypes.DWORD(len(buf))
    try:
        query = ctypes.WinDLL("shlwapi").AssocQueryStringW
        if query(0x1000, 2, scheme, "open", buf, ctypes.byref(n)) == 0:  # IS_PROTOCOL, EXECUTABLE
            return buf.value
    except OSError:
        pass
    return ""


def launch_filter(app: str, resolved_target: str | None = None):
    """Filter by identity. None means unverifiable, as distinct from no matching windows."""
    raw = os.path.expandvars(app.strip().strip('"'))
    target = str(resolved_target or raw)
    shortcut = target.lower().endswith(".lnk") and not is_uri_scheme(target)
    if shortcut:
        target = _shortcut_target(Path(target))
    low = target.casefold()
    if low.startswith("shell:appsfolder\\"):
        wanted = low.partition("\\")[2]
        return lambda rows: [w for w in rows if wanted and any(
            _application_id(pid) == wanted for pid in _window_processes(w))]
    if low.startswith("ms-settings:") or "ms-settings:" in FRIENDLY_APP_ALIASES.get(low, ()):
        return lambda rows: [w for w in rows if w.get("app") == "systemsettings"]
    protocol = is_uri_scheme(target)
    if protocol:
        target = _protocol_handler(low.partition(":")[0])
        if not target:
            return lambda rows: None
    if shortcut and not target:
        return lambda rows: None
    if target and ("\\" in target or "/" in target or Path(target).is_absolute()):
        path = Path(target).absolute()
        if path.is_dir():
            return lambda rows: _folder_windows(rows, path)
        if path.suffix.casefold() == ".exe":
            # System launchers such as calc.exe can forward to a packaged application.
            launcher = path.parent in (SYSTEM, SYSTEM / "System32")
            canonical = _canonical_app_name(path.name)

            def belongs(window):
                for pid in _window_processes(window):
                    if _process_image_path(pid) == path:
                        return True
                    if launcher and window.get("app") == canonical and _application_id(pid):
                        return True
                return False

            return lambda rows: [w for w in rows if belongs(w)]
        return lambda rows: None
    key = raw.casefold().removesuffix(".exe")
    names = {_canonical_app_name(n) for n in (key + ".exe", *FRIENDLY_APP_ALIASES.get(key, ()))}
    if target and low.endswith(".exe"):
        names.add(_canonical_app_name(Path(target).name))
    names.discard("unknown")
    names.discard("")
    return lambda rows: [w for w in rows if str(w.get("app") or "").casefold() in names]


class BrowserProfileLaunchBlocked(RuntimeError):
    """Stop an agent retry loop before a second Chromium first-run setup."""


def _guard_browser_profile(target: Path, args: list[str]) -> None:
    if target.name.casefold() not in {"chrome.exe", "msedge.exe", "chromium.exe"}:
        return
    profile = ""
    for i, arg in enumerate(args):
        if arg == "--":
            break
        name, sep, value = arg.partition("=")
        if name.casefold() in {"--user-data-dir", "-user-data-dir", "/user-data-dir"}:
            profile = value if sep else (args[i + 1] if i + 1 < len(args) else "")
    if not profile:
        return

    # Chromium creates Local State during initial setup. An empty directory,
    # including one made by a caller before each retry, is still a fresh profile.
    root = target.parent / profile.strip('"')
    if (root / "Local State").is_file():
        return

    # Share a single timestamp across stdio clients and the HTTP service.
    # Reserve before spawning so that a failed launch cannot spin up a retry loop.
    import msvcrt
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    stamp = base / "windows-gui-mcp" / "browser-first-run.lock"
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        with stamp.open("a+b") as f:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            now = time.monotonic()
            last = f.read(32)
            if last and 0 <= now - float(last) < 60:
                raise BrowserProfileLaunchBlocked(
                    "Another fresh browser profile was requested in the last 60 seconds. "
                    "Reuse the browser or its tabs. Do not retry with a new --user-data-dir."
                )
            f.seek(0)
            f.truncate()
            f.write(str(now).encode("ascii"))
    except (OSError, ValueError) as exc:
        raise BrowserProfileLaunchBlocked(
            "Cannot reserve a fresh browser profile. Reuse a running browser or an initialized profile."
        ) from exc


def launch_app(app: str, args: list[str] | None = None, as_admin: bool = False,
               *, check_dispatch=None) -> tuple[int | None, str, str]:
    """
    Launch any installed app, .lnk shortcut, or URL cleanly.
    Returns (pid_or_none, resolved_target_str, launch_mode).
    Automatically drops elevated daemon privilege to standard Medium Integrity for normal apps
    (like Chrome, WeChat, Office) unless `as_admin=True` or it is an admin system tool.
    """
    target = launch_executable(app)
    extra_args = [str(a) for a in (args or []) if a is not None and str(a) != ""]
    elevated_now = is_elevated()
    want_elevated = as_admin or (isinstance(target, Path) and target.name.casefold() in _ADMIN_ONLY_APPS)

    if isinstance(target, Path):
        if extra_args:
            _guard_browser_profile(target, extra_args)
        if target.is_dir():
            if check_dispatch:
                check_dispatch()
            subprocess.Popen(
                ["explorer.exe", str(target)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return None, str(target), "shell_folder"
        if target.suffix.casefold() == ".lnk":
            if elevated_now and not want_elevated:
                if check_dispatch:
                    check_dispatch()
                subprocess.Popen(
                    ["explorer.exe", str(target)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                return None, str(target), "shell_medium_lnk"
            if check_dispatch:
                check_dispatch()
            os.startfile(str(target))
            return None, str(target), "startfile_lnk"

        if elevated_now and not want_elevated:
            pid = _launch_exe_as_medium_user(target, extra_args, check_dispatch=check_dispatch)
            if pid is not None:
                return pid, str(target), "medium_integrity_token"
            if not extra_args:
                if check_dispatch:
                    check_dispatch()
                subprocess.Popen(
                    ["explorer.exe", str(target)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                return None, str(target), "shell_medium_exe"

        if check_dispatch:
            check_dispatch()
        child = subprocess.Popen(
            [str(target), *extra_args],
            cwd=target.parent,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return child.pid, str(target), "elevated_direct" if elevated_now else "standard_direct"

    # URL or shell verb/URI scheme
    if elevated_now and not want_elevated and not extra_args:
        if check_dispatch:
            check_dispatch()
        subprocess.Popen(
            ["explorer.exe", str(target)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return None, str(target), "shell_medium_uri"
    if check_dispatch:
        check_dispatch()
    os.startfile(str(target))
    return None, str(target), "startfile"


def is_minimized(window_id: str) -> bool:
    return bool(is_iconic(hwnd_from_id(window_id)))


def window_exists(window_id: str) -> bool:
    return bool(is_window(hwnd_from_id(window_id)))


def _hwnd_title(hwnd: int) -> str:
    # Titles may grow between the two calls. Never publish a clipped name as
    # an exact match or return half a surrogate pair to the JSON encoder.
    for _ in range(2):
        n = get_window_text_len(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 2)
        if get_window_text(hwnd, buf, n + 2) >= n + 1:
            continue
        try:
            title = buf.value
            title.encode("utf-8")
        except UnicodeError:
            return ""
        return title
    return ""


def _hwnd_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    n = get_class_name(hwnd, buf, 256)
    return buf.value if n > 0 else ""


def _hwnd_rect(hwnd: int) -> list[int] | None:
    rc = wintypes.RECT()
    if not get_window_rect(hwnd, ctypes.byref(rc)):
        return None
    w = rc.right - rc.left
    h = rc.bottom - rc.top
    if w <= 0 or h <= 0:
        return None
    return [int(rc.left), int(rc.top), int(w), int(h)]


def window_title(window_id: str) -> str:
    """Fast (<0.1ms) live Win32 window title read via GetWindowTextW."""
    hwnd = hwnd_from_id(window_id)
    if not is_window(hwnd):
        return ""
    return _hwnd_title(hwnd)


def matches_dialog_app(window: dict, app: str) -> bool:
    """Dialog ownership requires an exact application name or known alias."""
    name = window_application(window)
    if not name or name == "unknown":
        return False
    key = app.strip().casefold().removesuffix(".exe")
    names = (key + ".exe", *FRIENDLY_APP_ALIASES.get(key, ()))
    return any(_canonical_app_name(candidate) == name.casefold() for candidate in names)


def is_owned_by(hwnd: int, owner_hwnd: int) -> bool:
    """Follow GW_OWNER. Two unrelated top-level windows can share the same PID."""
    seen = set()
    while hwnd and hwnd not in seen:
        seen.add(hwnd)
        hwnd = int(get_window(hwnd, 4) or 0)
        if hwnd and hwnd == owner_hwnd:
            return True
    return False


class WindowEnumerationError(RuntimeError):
    """A partial enumeration cannot establish uniqueness."""


def _enum_checked(callback, parent=None):
    failed = False

    def guarded(hwnd, lparam):
        nonlocal failed
        try:
            return callback(hwnd, lparam)
        except Exception:
            # Exceptions cannot cross the ctypes callback boundary.
            failed = True
            return False

    proc = WNDENUMPROC(guarded)
    ok = enum_windows(proc, 0) if parent is None else enum_child_windows(parent, proc, 0)
    if failed or not ok:
        raise WindowEnumerationError("Window enumeration did not complete.")


class _COMBOBOXINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("rcItem", wintypes.RECT), ("rcButton", wintypes.RECT),
        ("stateButton", wintypes.DWORD), ("hwndCombo", wintypes.HWND),
        ("hwndItem", wintypes.HWND), ("hwndList", wintypes.HWND),
    ]


_get_combo_info = _bind(user32, "GetComboBoxInfo", wintypes.BOOL, wintypes.HWND, ctypes.POINTER(_COMBOBOXINFO))


def menu_belongs_to(popup, hwnd, tid, menu_owner) -> bool:
    """Combine thread state with any explicit owner chain, including submenus."""
    if not popup or not menu_owner or window_ancestor(menu_owner, _GA_ROOT) != hwnd:
        return False
    seen = set()
    while popup:
        if popup in seen or _hwnd_class(popup) != "#32768" or window_thread(popup, None) != tid:
            return False
        seen.add(popup)
        popup = get_window(popup, 4)  # GW_OWNER can be absent on a native popup menu.
        if popup and _hwnd_class(popup) != "#32768":
            return window_ancestor(popup, _GA_ROOT) == hwnd
    return True


def window_popups(hwnd: int, tid: int, menu_owner: int | None, *, menus_only=False) -> tuple[list[dict], int]:
    """Return owned surfaces and a desktop-wide native menu count for the legacy reader."""
    popups = []
    menu_count = 0
    lists = {}

    def combo(child, _):
        if is_window_visible(child) and _hwnd_class(child).casefold() == "combobox":
            info = _COMBOBOXINFO()
            info.cbSize = ctypes.sizeof(info)
            if _get_combo_info(child, ctypes.byref(info)) and info.hwndCombo == child and info.hwndList:
                lists[info.hwndList] = child
        return True

    def visit(popup, _):
        nonlocal menu_count
        if not is_window_visible(popup):
            return True
        cls = _hwnd_class(popup)
        if cls == "#32768":
            menu_count += 1
            if not menu_belongs_to(popup, hwnd, tid, menu_owner):
                return True
            kind = "menu"
        elif menus_only or popup == hwnd:
            return True
        elif popup in lists:
            child = lists[popup]
            if (cls.casefold() != "combolbox" or window_ancestor(child, _GA_ROOT) != hwnd
                    or window_thread(child, None) != window_thread(popup, None)):
                return True
            kind = "dropdown"
        elif is_owned_by(popup, hwnd):
            owner = get_window(popup, 4)
            kind = "sheet" if cls == "#32770" or (owner and not is_window_enabled(owner)) else "window"
        else:
            return True
        if not is_window_cloaked(popup):
            popups.append({"id": f"w-{popup}", "type": kind, "title": _hwnd_title(popup)})
        return True

    # Neither #32768 nor ComboLBox reliably has a GW_OWNER.
    if not menus_only and get_window(hwnd, 5):  # GW_CHILD. EnumChildWindows can return 0 for no children.
        _enum_checked(combo, hwnd)
    _enum_checked(visit)
    return popups, menu_count


def visible_top_windows(owner_window_id: str | None = None, *, picker_target: int | None = None) -> list[dict]:
    """Visible top-level windows, optionally restricted to the specified owner's popup chain."""
    owner_hwnd = hwnd_from_id(owner_window_id) if owner_window_id is not None else None
    found: list[dict] = []

    def _cb(hwnd, _lparam):
        if not is_window_visible(hwnd):
            return True
        if is_window_cloaked(hwnd):
            return True
        if owner_hwnd and hwnd == owner_hwnd:
            return True
        rc = _hwnd_rect(hwnd)
        if not rc or rc[2] < 40 or rc[3] < 40:
            return True
        owner = get_window(hwnd, 4) or 0  # GW_OWNER
        pid_val = wintypes.DWORD()
        window_thread(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        if owner_hwnd is not None and not is_owned_by(hwnd, owner_hwnd):
            return True
        title = _hwnd_title(hwnd)
        cls = _hwnd_class(hwnd)
        if (picker_target is not None and not cls and is_window(hwnd) and is_window_visible(hwnd)
                and (not picker_target or hwnd == picker_target or is_owned_by(hwnd, picker_target))):
            raise WindowEnumerationError("Cannot classify a possible file dialog.")
        # Skip invisible/tool chrome without title unless it's a standard dialog (#32770)
        if not title and cls != "#32770":
            return True
        found.append(
            {
                "id": f"w-{hwnd}",
                "hwnd": int(hwnd),
                "title": title,
                "class_name": cls,
                "owner_hwnd": int(owner),
                "pid": pid,
                "bounds": rc,
            }
        )
        return True

    _enum_checked(_cb)
    return found


def wake_window_a11y(window_id: str) -> bool:
    """Send WM_GETOBJECT(OBJID_CLIENT) to wake Chromium/Edge/Electron accessibility lazily."""
    hwnd = hwnd_from_id(window_id)
    if not is_window(hwnd):
        return False
    WM_GETOBJECT = 0x003D
    OBJID_CLIENT = ctypes.c_long(-4).value
    SMTO_ABORTIFHUNG = 0x0002
    targets = [hwnd]

    def _cb(child_hwnd, _lparam):
        cls = _hwnd_class(child_hwnd)
        if cls in ("Chrome_RenderWidgetHostHWND", "Intermediate D3D Window"):
            targets.append(child_hwnd)
        return True

    enum_child_windows(hwnd, WNDENUMPROC(_cb), 0)
    out = ctypes.c_size_t(0)
    for h in targets[:6]:
        try:
            send_message_timeout(h, WM_GETOBJECT, 0, OBJID_CLIENT, SMTO_ABORTIFHUNG, 300, ctypes.byref(out))
        except Exception:
            pass
    return True


def chrome_render_bounds(window_id: str) -> list[int] | None:
    """Best-effort physical client/viewport bounds of a Chromium/Electron render surface."""
    hwnd = hwnd_from_id(window_id)
    if not is_window(hwnd):
        return None
    best: list[int] | None = None
    best_area = 0

    def _cb(child_hwnd, _lparam):
        nonlocal best, best_area
        if not is_window_visible(child_hwnd):
            return True
        cls = _hwnd_class(child_hwnd)
        if cls in ("Chrome_RenderWidgetHostHWND", "Chrome_WidgetWin_0"):
            rc = _hwnd_rect(child_hwnd)
            if rc and rc[2] >= 120 and rc[3] >= 120:
                area = rc[2] * rc[3]
                if area > best_area:
                    best_area = area
                    best = rc
        return True

    enum_child_windows(hwnd, WNDENUMPROC(_cb), 0)
    return best


def _is_target_or_owned_popup(owner_hwnd: int, fg_hwnd: int, *, verify=False) -> bool:
    """Independent top-level windows often share a process. Follow ownership instead."""
    if not fg_hwnd or not owner_hwnd:
        return False
    if fg_hwnd == owner_hwnd:
        return True
    try:
        if is_window_enabled(owner_hwnd):
            return False
        # The last popup is only an activation hint. Input requires a live owner chain.
        if not verify and get_last_active_popup(owner_hwnd) == fg_hwnd:
            return True
        return is_owned_by(fg_hwnd, owner_hwnd)
    except OSError:
        return False


def force_focus_window(window_id: str, *, check_dispatch=None) -> bool:
    """
    Robust Win32 foreground activation fallback when Windows ForegroundLockTimeout
    blocks ordinary focus-window calls. Uses AttachThreadInput + SetForegroundWindow,
    and automatically targets an active owned modal popup (e.g. #32770 file dialog)
    when the owner window is modally disabled.
    """
    hwnd = hwnd_from_id(window_id)
    if not is_window(hwnd):
        return False
    focus_target = hwnd
    try:
        if not is_window_enabled(hwnd):
            popup = get_last_active_popup(hwnd)
            if popup and popup != hwnd and is_window(popup) and is_window_visible(popup):
                focus_target = int(popup)
    except Exception:
        pass
    if check_dispatch is None:
        from win32_input import check_activation as check_dispatch
    return _activate_hwnd(hwnd, focus_target, check_dispatch)


def _activate_hwnd(hwnd, focus_target, check_dispatch):
    """Focus without emitting system keys or retrying after a takeover."""
    initial = foreground_window()

    def guard():
        check_dispatch()
        # Restoration and BringWindowToTop may themselves give focus to the
        # requested window. Never follow an unrelated transition with a retry.
        if foreground_window() not in (initial, hwnd, focus_target):
            from gui_overlay import TargetChangedError
            raise TargetChangedError()

    if is_iconic(focus_target):
        guard()
        show_window(focus_target, 9)  # SW_RESTORE
        guard()
    fg_now = foreground_window()
    if fg_now == focus_target or (focus_target != hwnd and fg_now == hwnd):
        return True

    cur_tid = current_thread_id()
    fg_hwnd = foreground_window()
    fg_tid = window_thread(fg_hwnd, None) if fg_hwnd else 0
    tgt_tid = window_thread(focus_target, None)
    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            guard()
            attached_fg = bool(attach_thread_input(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
            guard()
            attached_tgt = bool(attach_thread_input(cur_tid, tgt_tid, True))
        guard()
        bring_window_to_top(focus_target)
        guard()
        set_foreground_window(focus_target)
        guard()
    finally:
        if attached_tgt:
            attach_thread_input(cur_tid, tgt_tid, False)
        if attached_fg:
            attach_thread_input(cur_tid, fg_tid, False)
    fg_after = foreground_window()
    return fg_after == focus_target or _is_target_or_owned_popup(hwnd, fg_after)


def require_foreground(window_id, *, allow_same_process_popup: bool = False):
    hwnd = hwnd_from_id(window_id)
    fg = foreground_window()
    if fg == hwnd:
        return
    if allow_same_process_popup and _is_target_or_owned_popup(hwnd, fg):
        return
    raise ValueError("Focus the selected window before sending physical input.")


def _picker_class(hwnd: int) -> str:
    kind = _hwnd_class(hwnd)
    if not kind and is_window(hwnd) and is_window_visible(hwnd):
        raise WindowEnumerationError("Cannot classify a file dialog control.")
    return kind


def _shell_filename_edit(hwnd: int) -> int | None:
    """Only the shell filename combo, never the address bar or search edit."""
    matches = []

    def collect(child, _):
        if not is_window_visible(child) or _picker_class(child) != "Edit":
            return True
        ancestor = window_ancestor(child, 1)
        if not ancestor or get_dlg_item(ancestor, 1001) != child:
            return True
        for kind in ("ComboBox", "FloatNotifySink", "DirectUIHWND", "DUIViewWndClassName"):
            if not ancestor or _picker_class(ancestor) != kind:
                return True
            ancestor = window_ancestor(ancestor, 1)
        if ancestor == hwnd:
            matches.append(int(child))
        return True

    _enum_checked(collect, hwnd)
    if len(matches) > 1:
        raise WindowEnumerationError("Ambiguous filename fields.")
    return matches[0] if matches else None


def _control_text(hwnd: int, size: int) -> str | None:
    buf = ctypes.create_unicode_buffer(size)
    result = ctypes.c_size_t()
    if send_message_timeout(hwnd, 0x000D, size, ctypes.addressof(buf), 2, 1000, ctypes.byref(result)):
        return buf.value
    return None


def is_save_button(hwnd: int) -> bool:
    caption = _control_text(hwnd, 64) or ""
    label = re.sub(r"\(&.\)$", "", caption.strip()).replace("&", "").strip().casefold()
    return label in {"save", "save as", "保存", "另存为", "儲存", "另存新檔"}


def file_dialog_controls(hwnd: int) -> tuple[int, int] | None:
    """Recognize a file picker by its filename control and IDOK, not by #32770 alone."""
    if (not is_window(hwnd) or _picker_class(hwnd) != "#32770" or not is_window_visible(hwnd)
            or not is_window_enabled(hwnd) or is_window_cloaked(hwnd)):
        return None
    field = get_dlg_item(hwnd, 1148) or _shell_filename_edit(hwnd)
    button = get_dlg_item(hwnd, 1)
    if not field or not button or _picker_class(button).casefold() != "button" or not is_window_visible(button):
        return None
    kind = _picker_class(field).casefold()
    if kind == "comboboxex32":
        field = find_window_ex(field, 0, "ComboBox", None)
    if field and _picker_class(field).casefold() == "combobox":
        field = find_window_ex(field, 0, "Edit", None)
    if (not field or _picker_class(field).casefold() != "edit" or not is_window_visible(field)
            or not is_window_enabled(field) or window_ancestor(field, 2) != hwnd):
        return None
    return int(field), int(button)


def fill_file_dialog_win32(dlg_hwnd: int, text: str, confirm: bool = True, *,
                           expected: dict | None = None, target_hwnd: int | None = None,
                           check_cancelled=None, check_unique=None) -> dict:
    """Set and read back the exact path, then submit at most once to this same file picker."""
    controls = file_dialog_controls(dlg_hwnd)
    if not controls:
        return {"ok": False, "error_code": "NOT_FILE_DIALOG", "error": "No active filename control."}
    edit_hwnd, ok_btn = controls
    combo = None if get_dlg_item(dlg_hwnd, 1148) else window_ancestor(edit_hwnd, 1)
    new_file = bool(expected and expected.get("new_file"))
    pid = window_pid(dlg_hwnd)
    owner = int(get_window(dlg_hwnd, 4) or 0)
    if expected is not None and (expected["pid"], expected["owner_hwnd"], expected["controls"]) != (pid, owner, controls):
        return {"ok": False, "error_code": "DIALOG_CHANGED", "error": "The file picker changed before entry."}

    def same_dialog():
        valid = (file_dialog_controls(dlg_hwnd) == controls
                 and (not combo or window_ancestor(edit_hwnd, 1) == combo)
                 and (not target_hwnd or target_hwnd == dlg_hwnd or is_owned_by(dlg_hwnd, target_hwnd))
                 and pid and window_pid(dlg_hwnd) == pid and int(get_window(dlg_hwnd, 4) or 0) == owner)
        if check_cancelled:
            check_cancelled()
        return valid

    def current(*, recheck=False):
        if check_cancelled:
            check_cancelled()
        if new_file and (not is_save_button(ok_btn) or os.path.lexists(text)
                         or not os.path.isdir(os.path.dirname(text))):
            return False
        if recheck and check_unique and not check_unique():
            return False
        return same_dialog()

    buf = ctypes.create_unicode_buffer(text)
    out = ctypes.c_size_t(0)
    if not current(recheck=True):
        return {"ok": False, "error_code": "DIALOG_CHANGED", "error": "The file picker is no longer current."}
    # The shell combo tracks real edit changes. Replace its selection and verify both controls.
    if combo:
        sent = (send_message_timeout(edit_hwnd, 0x00B1, 0, -1, 2, 1000, ctypes.byref(out))  # EM_SETSEL
                and current()
                and send_message_timeout(edit_hwnd, 0x00C2, 1, ctypes.addressof(buf),
                                         2, 2000, ctypes.byref(out)))  # EM_REPLACESEL
    else:
        sent = (send_message_timeout(edit_hwnd, 0x000C, 0, ctypes.addressof(buf),  # WM_SETTEXT
                                     2, 2000, ctypes.byref(out)) and out.value)
    if not sent:
        return {"ok": False, "error_code": "ACTION_UNCERTAIN", "do_not_retry": True,
                "error": "Could not verify filename entry. Inspect the dialog."}
    if combo:
        time.sleep(0.1)

    def matches():
        # Use UTF-16 capacity plus one spare character to detect an unexpected suffix.
        return ((not combo or _control_text(combo, len(buf) + 1) == text)
                and _control_text(edit_hwnd, len(buf) + 1) == text)

    # File checks and cross-process control reads can both block. Reject stale observations.
    if not current() or (new_file and not matches()) or not current(recheck=True):
        return {"ok": False, "error_code": "DIALOG_CHANGED", "do_not_retry": True,
                "error": "The filename or file picker changed. No confirmation sent."}
    start = time.perf_counter()
    if not matches() or not current() or (new_file and time.perf_counter() - start > 0.25):
        return {"ok": False, "error_code": "DIALOG_CHANGED", "do_not_retry": True,
                "error": "Filename or target changed. No confirmation sent."}
    if confirm and (not is_window_enabled(ok_btn) or not post_message(ok_btn, 0x00F5, 0, 0)):  # BM_CLICK
        return {"ok": False, "error_code": "DIALOG_CONFIRM_FAILED",
                "error": "Filename verified but the dialog could not be confirmed."}
    return {"ok": True, "method": "win32_shell" if combo else "win32_1148", "dialog_hwnd": dlg_hwnd, "edit_hwnd": edit_hwnd,
            "ok_button_hwnd": ok_btn, "confirmed": confirm}


def _window_pids(hwnd: int) -> set[int]:
    pids: set[int] = set()
    p = wintypes.DWORD()
    if window_thread(hwnd, ctypes.byref(p)) and p.value:
        pids.add(p.value)
        top_path = _process_image_path(p.value)
        if top_path and top_path.name.casefold() == "applicationframehost.exe":
            pids.update(_uwp_child_pids(hwnd, p.value))
    return pids


def require_point(window_id, x, y, allow_same_process_popup: bool = True):
    target_hwnd = hwnd_from_id(window_id)
    hwnd = window_from_point(wintypes.POINT(x, y))
    if not hwnd:
        raise ValueError("The point is outside any live window.")
    hit_root = window_ancestor(hwnd, _GA_ROOT) or hwnd
    if hit_root == target_hwnd:
        return int(hwnd)
    if allow_same_process_popup:
        # A PID alone cannot distinguish two independent documents. Some
        # native menu and combo list windows have no GW_OWNER.
        cls = _hwnd_class(hit_root)
        if cls == "#32768":
            import vision_tools
            tid = window_thread(target_hwnd, None)
            if tid and menu_belongs_to(hit_root, target_hwnd, tid, vision_tools.menu_owner(tid)):
                return int(hwnd)
        elif is_owned_by(hit_root, target_hwnd):
            return int(hwnd)
        elif cls.casefold() == "combolbox":
            popups, _ = window_popups(target_hwnd, window_thread(target_hwnd, None), None)
            if any(p["id"] == f"w-{hit_root}" and p["type"] == "dropdown" for p in popups):
                return int(hwnd)
    raise ValueError("The point is outside the selected window or covered by another window.")


def point_identity(window_id, x, y):
    """Bind a physical point to its actual child and top-level window."""
    hit = (require_point(window_id, x, y) if window_id is not None
           else window_from_point(wintypes.POINT(x, y)))
    if not hit:
        return None
    root = window_ancestor(hit, _GA_ROOT) or hit
    pid = window_pid(hit)
    root_pid = window_pid(root) if root != hit else pid
    if (not pid or not root_pid or not is_window_enabled(hit) or not is_window_enabled(root)
            or not is_window_visible(hit) or not is_window_visible(root)):
        return None
    return hit, pid, root, root_pid


def close_window(window_id):
    return bool(post_message(hwnd_from_id(window_id), 0x0010, 0, 0))  # WM_CLOSE, honors save dialogs


_set_window_pos = _bind(
    user32, "SetWindowPos", wintypes.BOOL,
    wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
)
_is_zoomed = _bind(user32, "IsZoomed", wintypes.BOOL, wintypes.HWND)
try:
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    _dwm_get_window_attr = _bind(
        _dwmapi, "DwmGetWindowAttribute", ctypes.c_long,
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    )
except Exception:
    _dwm_get_window_attr = None


def is_window_cloaked(hwnd: int) -> bool:
    """Return True if DWM marks `hwnd` as cloaked (suspended UWP app or off-current virtual desktop)."""
    if _dwm_get_window_attr is None or not hwnd:
        return False
    cloaked = wintypes.DWORD(0)
    # DWMWA_CLOAKED = 14
    try:
        if _dwm_get_window_attr(int(hwnd), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) != 0:
            return False
    except Exception:
        return False
    return bool(cloaked.value)


def inspect_window_by_id(window_id: str) -> dict | None:
    """
    Fast (<0.3ms) pure-Win32 lookup for a known `w-<hwnd>` window ID.
    Returns a window dict matching `agent-desktop list-windows` schema (including canonical `app`),
    or None if the HWND is not a live visible non-cloaked window or its process image cannot be queried
    (letting callers fall back cleanly to `agent-desktop list-windows` for synthetic mocks or PPL processes).
    """
    try:
        hwnd = hwnd_from_id(window_id)
    except Exception:
        return None
    if hwnd <= 0 or not is_window(hwnd):
        return None
    # Reject non-top-level child HWNDs (matching EnumWindows / agent-desktop list-windows scope).
    try:
        root_hwnd = int(window_ancestor(hwnd, _GA_ROOT) or 0)
        if root_hwnd and root_hwnd != int(hwnd):
            return None
    except Exception:
        pass
    if not is_window_visible(hwnd):
        return None
    minimized = bool(is_iconic(hwnd))
    # Minimized UWP ApplicationFrameHost windows may carry DWM_CLOAKED_SHELL while still valid to restore;
    # non-minimized cloaked windows are suspended UWP ghosts or live on another virtual desktop.
    if not minimized and is_window_cloaked(hwnd):
        return None
    pid_val = wintypes.DWORD()
    window_thread(hwnd, ctypes.byref(pid_val))
    pid = int(pid_val.value)
    if pid <= 0:
        return None
    img_path = _process_image_path(pid)
    if img_path is None:
        return None
    rc = _hwnd_rect(hwnd)
    bounds = (
        {"x": rc[0], "y": rc[1], "width": rc[2], "height": rc[3]}
        if rc is not None
        else {"x": 0, "y": 0, "width": 0, "height": 0}
    )
    item = {
        "id": f"w-{int(hwnd)}",
        "hwnd": int(hwnd),
        "title": _hwnd_title(hwnd),
        "app_name": img_path.name,
        "pid": pid,
        "visible": True,
        "minimized": minimized,
        "is_focused": bool(int(foreground_window() or 0) == int(hwnd)),
        "bounds": bounds,
    }
    resolved_app = window_application(item)
    if not resolved_app:
        return None
    item["app"] = resolved_app
    return item


def hwnd_visible_rect(hwnd: int) -> list[int] | None:
    """
    Return a window's visible physical rectangle [x, y, width, height] using
    DWMWA_EXTENDED_FRAME_BOUNDS (excluding invisible Win10/11 7-14px resize/shadow borders),
    falling back cleanly to GetWindowRect when DWM bounds are unavailable.
    """
    if _dwm_get_window_attr is not None and hwnd:
        er = wintypes.RECT()
        try:
            # DWMWA_EXTENDED_FRAME_BOUNDS = 9
            if _dwm_get_window_attr(int(hwnd), 9, ctypes.byref(er), ctypes.sizeof(er)) == 0:
                ew = int(er.right - er.left)
                eh = int(er.bottom - er.top)
                if ew > 0 and eh > 0:
                    return [int(er.left), int(er.top), ew, eh]
        except Exception:
            pass
    return _hwnd_rect(hwnd)


def _dwm_frame_insets(hwnd: int) -> tuple[int, int, int, int]:
    """Return invisible Win10/11 DWM shadow border insets (left, top, right, bottom) in physical pixels."""
    if _dwm_get_window_attr is None:
        return (0, 0, 0, 0)
    wr = wintypes.RECT()
    er = wintypes.RECT()
    if not get_window_rect(hwnd, ctypes.byref(wr)):
        return (0, 0, 0, 0)
    # DWMWA_EXTENDED_FRAME_BOUNDS = 9
    if _dwm_get_window_attr(hwnd, 9, ctypes.byref(er), ctypes.sizeof(er)) != 0:
        return (0, 0, 0, 0)
    return (
        max(0, int(er.left - wr.left)),
        max(0, int(er.top - wr.top)),
        max(0, int(wr.right - er.right)),
        max(0, int(wr.bottom - er.bottom)),
    )


def set_window_topmost(window_id: str, topmost: bool = True) -> dict:
    """Pin or unpin a window as Always-on-Top via Win32 SetWindowPos."""
    hwnd = hwnd_from_id(window_id)
    if not is_window(hwnd):
        raise ValueError("Window not found.")
    hwnd_insert_after = wintypes.HWND(-1 if topmost else -2)  # HWND_TOPMOST / HWND_NOTOPMOST
    ok = bool(_set_window_pos(hwnd, hwnd_insert_after, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010))
    return {"ok": ok, "window_id": window_id, "topmost": bool(topmost)}


def layout_window(window_id: str, mode: str, monitor_index: int | None = None) -> dict:
    """
    Reposition/snap a window on its current or target monitor work_area:
    mode in ('snap_left', 'snap_right', 'center', 'move_to_monitor').
    """
    import vision_tools

    hwnd = hwnd_from_id(window_id)
    if not is_window(hwnd):
        raise ValueError("Window not found.")
    if is_iconic(hwnd) or _is_zoomed(hwnd):
        show_window(hwnd, 9)  # SW_RESTORE
        time.sleep(0.08)

    cur_rect = _hwnd_rect(hwnd)
    if not cur_rect:
        raise ValueError("Unable to read current window bounds.")
    cx = cur_rect[0] + cur_rect[2] // 2
    cy = cur_rect[1] + cur_rect[3] // 2

    monitors = vision_tools.list_monitors()
    if monitor_index is not None:
        if not 0 <= monitor_index < len(monitors):
            raise ValueError(f"monitor_index={monitor_index} out of range (found {len(monitors)} monitor(s)).")
        mon = monitors[monitor_index]
    else:
        mon = monitors[0]
        for m in monitors:
            bx, by, bw, bh = m["bounds"]
            if bx <= cx < bx + bw and by <= cy < by + bh:
                mon = m
                break

    wx, wy, ww, wh = mon["work_area"]
    pad_l, pad_t, pad_r, pad_b = _dwm_frame_insets(hwnd)

    if mode == "snap_left":
        half_w = ww // 2
        nx, ny = wx - pad_l, wy - pad_t
        nw, nh = half_w + pad_l + pad_r, wh + pad_t + pad_b
    elif mode == "snap_right":
        half_w = ww // 2
        nx, ny = wx + half_w - pad_l, wy - pad_t
        nw, nh = (ww - half_w) + pad_l + pad_r, wh + pad_t + pad_b
    elif mode in ("center", "move_to_monitor"):
        nw = min(cur_rect[2], ww + pad_l + pad_r)
        nh = min(cur_rect[3], wh + pad_t + pad_b)
        nx = wx + (ww - nw) // 2
        ny = wy + (wh - nh) // 2
    else:
        raise ValueError(f"Unsupported layout mode: {mode!r}")

    ok = bool(_set_window_pos(hwnd, None, int(nx), int(ny), int(nw), int(nh), 0x0004 | 0x0010))
    new_rect = _hwnd_rect(hwnd)
    return {
        "ok": ok,
        "window_id": window_id,
        "action": mode,
        "monitor_index": mon["index"],
        "work_area": [wx, wy, ww, wh],
        "bounds": new_rect,
    }


# ---------------------------------------------------------------------------
# Window Profile, Process Tree, Shell Filtering & Click Activation Guard (v2.3)
# ---------------------------------------------------------------------------
_get_window_long = _bind(user32, "GetWindowLongW", ctypes.c_long, wintypes.HWND, ctypes.c_int)
_get_tick_count64 = _bind(kernel32, "GetTickCount64", ctypes.c_uint64)
_get_process_times = _bind(
    kernel32,
    "GetProcessTimes",
    wintypes.BOOL,
    wintypes.HANDLE,
    ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME),
    ctypes.POINTER(wintypes.FILETIME),
)
_create_toolhelp32 = _bind(
    kernel32, "CreateToolhelp32Snapshot", wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD
)

_GWL_STYLE = -16
_GWL_EXSTYLE = -20
_WS_CAPTION = 0x00C00000
_WS_POPUP = 0x80000000
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_GA_ROOT = 2
_GA_ROOTOWNER = 3
_GW_OWNER = 4
_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


_process32_first = _bind(
    kernel32, "Process32FirstW", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)
)
_process32_next = _bind(
    kernel32, "Process32NextW", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)
)

_SHELL_CLASSES = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "NotifyIconOverflowWindow",
    "TopLevelWindowForOverflowXamlIsland",
    "TaskListThumbnailWnd",
    "MultitaskingViewFrame",
    "XamlExplorerHostIslandWindow",
    "ForegroundStaging",
    "ApplicationManager_DesktopShellWindow",
    "Windows.UI.Core.CoreWindow",
    "IME",
    "MSCTFIME UI",
    "Default IME",
    "#32768",
    "tooltips_class32",
    "SysShadow",
    "SysDragImage",
}

_SHELL_HOST_EXES = {
    "shellexperiencehost.exe",
    "startmenuexperiencehost.exe",
    "searchhost.exe",
    "searchapp.exe",
    "textinputhost.exe",
    "lockapp.exe",
    "screenclippinghost.exe",
    "shellhost.exe",
}


def get_system_boot_epoch() -> int:
    """Approximate wall-clock Unix epoch of current OS boot (stable across sleep/wake, changes on reboot)."""
    try:
        uptime_s = float(_get_tick_count64()) / 1000.0
        return int(round(time.time() - uptime_s))
    except Exception:
        return 0


def window_pid(hwnd: int) -> int:
    if not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    try:
        window_thread(int(hwnd), ctypes.byref(pid))
    except Exception:
        return 0
    return int(pid.value)


def get_process_create_time(pid: int) -> int:
    """Return 64-bit Win32 FILETIME process creation timestamp for `pid` (0 if unavailable)."""
    if not pid or pid <= 0:
        return 0
    h = open_process(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return 0
    try:
        ft_create = wintypes.FILETIME()
        ft_exit = wintypes.FILETIME()
        ft_kernel = wintypes.FILETIME()
        ft_user = wintypes.FILETIME()
        if _get_process_times(
            h, ctypes.byref(ft_create), ctypes.byref(ft_exit), ctypes.byref(ft_kernel), ctypes.byref(ft_user)
        ):
            return (int(ft_create.dwHighDateTime) << 32) | int(ft_create.dwLowDateTime)
    except Exception:
        pass
    finally:
        close_handle(h)
    return 0


def is_process_elevated(pid: int) -> bool | None:
    """Return True if process `pid` runs elevated, False if standard, or None if unreadable."""
    if not pid or pid <= 0:
        return None
    h_proc = open_process(0x1000, False, int(pid))
    if not h_proc:
        return None
    h_tok = wintypes.HANDLE()
    try:
        if not _open_proc_token_query(h_proc, 0x0008, ctypes.byref(h_tok)):
            return None
        elev = wintypes.DWORD(0)
        ret_len = wintypes.DWORD(0)
        if _get_token_information(h_tok, 20, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)):
            return bool(elev.value)
    except Exception:
        return None
    finally:
        if h_tok.value:
            close_handle(h_tok)
        close_handle(h_proc)
    return None


def process_snapshot() -> list[tuple[int, int, str]]:
    """Toolhelp process snapshot as (pid, parent pid, executable name)."""
    snap = _create_toolhelp32(_TH32CS_SNAPPROCESS, 0)
    if not snap or snap == _INVALID_HANDLE_VALUE:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(pe)
        rows = []
        more = _process32_first(snap, ctypes.byref(pe))
        while more:
            rows.append((int(pe.th32ProcessID), int(pe.th32ParentProcessID), pe.szExeFile))
            more = _process32_next(snap, ctypes.byref(pe))
        if ctypes.get_last_error() not in (0, 18):  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
        return rows
    finally:
        close_handle(snap)


def descendant_pids(root_pid: int | None) -> set[int]:
    """
    Fast (~1-2ms) pure-Win32 Toolhelp snapshot returning {root_pid} plus all currently live
    descendant PIDs (catches PyInstaller onefile, Electron, NSIS, Squirrel child windows).
    """
    if not root_pid or int(root_pid) <= 0:
        return set()
    root = int(root_pid)
    children_map: dict[int, list[int]] = {}
    live_pids: set[int] = set()
    try:
        for pid, parent, _ in process_snapshot():
            live_pids.add(pid)
            if parent and parent != pid:
                children_map.setdefault(parent, []).append(pid)
    except OSError:
        return {root}

    out: set[int] = set()
    if root in live_pids:
        out.add(root)
    stack = [root]
    seen = {root}
    while stack:
        cur = stack.pop()
        for ch in children_map.get(cur, ()):
            if ch not in seen:
                seen.add(ch)
                out.add(ch)
                stack.append(ch)
    return out


def is_shell_or_transient_hwnd(hwnd: int, *, exclude_hwnds: set[int] | None = None) -> bool:
    """Return True if `hwnd` is an overlay, shell surface, taskbar, desktop, IME, or transient popup."""
    if not hwnd:
        return True
    h = int(hwnd)
    if exclude_hwnds and h in exclude_hwnds:
        return True
    try:
        if h == int(shell_window() or 0):
            return True
    except Exception:
        pass
    cls = _hwnd_class(h)
    if cls in _SHELL_CLASSES:
        return True
    if cls.startswith("AgyWinGuiOverlay_"):
        return True
    ex_style = int(_get_window_long(h, _GWL_EXSTYLE) or 0)
    if ex_style & _WS_EX_NOACTIVATE:
        return True
    if ex_style & _WS_EX_TOOLWINDOW:
        return True
    pid = window_pid(h)
    if pid:
        p = _process_image_path(pid)
        if p is not None:
            exe_low = p.name.casefold()
            if exe_low in _SHELL_HOST_EXES:
                return True
            # Allow real File Explorer windows (CabinetWClass), skip desktop/shell chrome
            if exe_low == "explorer.exe" and cls not in ("CabinetWClass", "ExploreWClass", "#32770"):
                return True
    return False


def normalize_top_level_hwnd(hwnd: int, *, exclude_hwnds: set[int] | None = None) -> int:
    """
    Walk child/owned popups up to the real visible top-level application window.
    Returns 0 if the resolved window is invalid, shell chrome, overlay, or invisible.
    """
    if not hwnd:
        return 0
    h = int(hwnd)
    if not is_window(h):
        return 0
    try:
        anc = int(window_ancestor(h, _GA_ROOTOWNER) or 0)
        if anc and is_window(anc):
            h = anc
        else:
            anc2 = int(window_ancestor(h, _GA_ROOT) or 0)
            if anc2 and is_window(anc2):
                h = anc2
    except Exception:
        pass
    # Walk up owner chain while owner is a visible non-shell main window
    for _ in range(4):
        owner = int(get_window(h, _GW_OWNER) or 0)
        if not owner or owner == h or not is_window(owner) or not is_window_visible(owner):
            break
        if is_shell_or_transient_hwnd(owner, exclude_hwnds=exclude_hwnds):
            break
        h = owner

    if not is_window(h) or not is_window_visible(h):
        return 0
    if is_window_cloaked(h):
        return 0
    if is_shell_or_transient_hwnd(h, exclude_hwnds=exclude_hwnds):
        return 0
    rc = _hwnd_rect(h)
    if not rc or rc[2] < 40 or rc[3] < 40:
        return 0
    return h


def capture_window_profile(
    hwnd: int,
    *,
    source: str = "initial",
    exclude_hwnds: set[int] | None = None,
) -> dict | None:
    """
    Build a verified window profile (HWND + PID + process creation time + exe/class/title)
    for dual-slot focus return. Gracefully handles synthetic/mocked HWNDs in offline tests.
    """
    if not hwnd:
        return None
    raw = int(hwnd)
    if exclude_hwnds and raw in exclude_hwnds:
        return None
    pid = window_pid(raw)
    if pid > 0:
        top = normalize_top_level_hwnd(raw, exclude_hwnds=exclude_hwnds)
        if not top:
            return None
        top_pid = window_pid(top)
        create_time = get_process_create_time(top_pid)
        img_path = _process_image_path(top_pid)
        app_name = img_path.name if img_path else ""
        exe_path = str(img_path) if img_path else ""
        cls = _hwnd_class(top)
        title = _hwnd_title(top)[:160]
        return {
            "hwnd": int(top),
            "window_id": f"w-{int(top)}",
            "pid": int(top_pid),
            "proc_create_time": int(create_time),
            "app_name": app_name,
            "exe_path": exe_path,
            "class_name": cls,
            "title": title,
            "source": str(source),
            "captured_at": round(time.time(), 3),
        }
    # Synthetic HWND fallback (for unit tests that mock GetForegroundWindow/IsWindow with dummy IDs)
    if is_window(raw) and is_window_visible(raw):
        return {
            "hwnd": raw,
            "window_id": f"w-{raw}",
            "pid": 0,
            "proc_create_time": 0,
            "app_name": "",
            "exe_path": "",
            "class_name": "",
            "title": "",
            "source": str(source),
            "captured_at": round(time.time(), 3),
        }
    return None


def validate_window_profile(profile: dict | None, *, current_fg_hwnd: int | None = None) -> tuple[str, int]:
    """
    Verify a saved window profile against live OS state before restoring focus.
    Returns (status, hwnd) where status is one of:
      'valid' | 'already_foreground' | 'minimized' | 'missing' | 'reused'
    """
    if not isinstance(profile, dict):
        return "missing", 0
    hwnd = int(profile.get("hwnd") or 0)
    if not hwnd:
        return "missing", 0
    if not is_window(hwnd) or not is_window_visible(hwnd):
        return "missing", 0

    saved_pid = int(profile.get("pid") or 0)
    saved_ctime = int(profile.get("proc_create_time") or 0)
    if saved_pid > 0:
        cur_pid = window_pid(hwnd)
        if cur_pid != saved_pid:
            return "reused", 0
        if saved_ctime > 0:
            cur_ctime = get_process_create_time(cur_pid)
            if cur_ctime and cur_ctime != saved_ctime:
                return "reused", 0

    if is_iconic(hwnd):
        return "minimized", hwnd

    fg = int(current_fg_hwnd if current_fg_hwnd is not None else (foreground_window() or 0))
    if fg == hwnd:
        return "already_foreground", hwnd
    if saved_pid > 0 and fg:
        fg_top = normalize_top_level_hwnd(fg)
        if fg_top == hwnd:
            return "already_foreground", hwnd
    return "valid", hwnd


def is_popup_or_menu_hwnd(hwnd: int) -> bool:
    """Return True if `hwnd` looks like a transient popup, context menu, or dropdown overlay."""
    if not hwnd or not is_window(hwnd):
        return True
    cls = _hwnd_class(hwnd)
    cls_low = cls.lower()
    if cls in ("#32768", "tooltips_class32", "SysShadow") or any(
        tok in cls_low for tok in ("popup", "dropdown", "dropshadow", "menu", "tooltip", "combo")
    ):
        return True
    style = int(_get_window_long(hwnd, _GWL_STYLE) or 0)
    ex_style = int(_get_window_long(hwnd, _GWL_EXSTYLE) or 0)
    if ex_style & (_WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW):
        return True
    # Owned popup without caption (e.g. Qt/Electron/Chromium dropdown or popover)
    if (style & _WS_POPUP) and not (style & _WS_CAPTION):
        owner = int(get_window(hwnd, _GW_OWNER) or 0)
        if owner:
            return True
    return False


def top_window_id_at_point(x: int, y: int, *, exclude_hwnds: set[int] | None = None) -> str | None:
    """Return 'w-<hwnd>' for the normalized top-level app window under screen point (x, y), or None."""
    try:
        hit = int(window_from_point(wintypes.POINT(int(x), int(y))) or 0)
    except Exception:
        return None
    if not hit:
        return None
    top = normalize_top_level_hwnd(hit, exclude_hwnds=exclude_hwnds)
    return f"w-{top}" if top else None


def activate_window_under_point(
    x: int,
    y: int,
    *,
    exclude_hwnds: set[int] | None = None,
    expected: tuple[int, int] | None = None,
) -> dict:
    """
    Click activation guard: before sending a physical coordinate click at (x, y), ensure
    an inactive normal top-level window directly under (x, y) is activated so Qt/Electron/Fluent
    apps never swallow the first click purely to gain focus.
    Never force-activates popup menus, dropdowns, tooltips, taskbar, or desktop shell windows.
    """
    try:
        hit = int(window_from_point(wintypes.POINT(int(x), int(y))) or 0)
    except Exception:
        return {"activated": False, "reason": "point_lookup_failed"}
    if not hit:
        return {"activated": False, "reason": "no_window"}
    root = int(window_ancestor(hit, _GA_ROOT) or hit)
    if is_shell_or_transient_hwnd(root, exclude_hwnds=exclude_hwnds):
        return {"activated": False, "reason": "shell_or_transient"}
    if is_popup_or_menu_hwnd(root):
        return {"activated": False, "reason": "popup_or_menu", "window_id": f"w-{root}"}
    top = normalize_top_level_hwnd(root, exclude_hwnds=exclude_hwnds) or root
    if expected and expected != (top, window_pid(top)):
        return {"activated": False, "reason": "target_changed"}
    if is_shell_or_transient_hwnd(top, exclude_hwnds=exclude_hwnds):
        return {"activated": False, "reason": "shell_or_transient"}

    fg = int(foreground_window() or 0)
    if fg == top or fg == root:
        return {"activated": False, "reason": "already_foreground", "window_id": f"w-{top}"}
    if fg:
        fg_owner = int(window_ancestor(fg, _GA_ROOTOWNER) or fg)
        if fg_owner == top or fg_owner == root:
            return {"activated": False, "reason": "owned_dialog_foreground", "window_id": f"w-{top}"}
    wid = f"w-{top}"
    ok = force_focus_window(wid)
    return {
        "activated": bool(ok),
        "window_id": wid,
        "hwnd": top,
        "reason": "activated" if ok else "focus_failed",
    }


def is_fullscreen_or_elevated_foreground() -> bool:
    """Return True if the current foreground window is elevated or covers a full monitor (e.g. game)."""
    fg = int(foreground_window() or 0)
    if not fg:
        return False
    pid = window_pid(fg)
    if pid and is_process_elevated(pid) is True:
        return True
    rc = _hwnd_rect(fg)
    if rc:
        try:
            import vision_tools
            for m in vision_tools.list_monitors():
                mx, my, mw, mh = m["bounds"]
                if rc[0] <= mx + 4 and rc[1] <= my + 4 and rc[2] >= mw - 8 and rc[3] >= mh - 8:
                    return True
        except Exception:
            pass
    return False
