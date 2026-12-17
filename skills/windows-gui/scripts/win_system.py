"""
Native Windows 11 OS, Shell surface, headless notification, audio volume, display brightness,
virtual desktop, keep-awake, and process status helpers.

Fixes Chinese/localized Windows 11 shell surface limitations (system-tray-overflow chevron,
action-center / quick-settings, headless WinRT notifications) and adds rich OS controls.
"""

from __future__ import annotations

import ctypes
import fnmatch
from ctypes import wintypes
import json
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any, Callable

import desktop_scope as desktop
import ps_worker
import win32_input

SCRIPT_DIR = Path(__file__).resolve().parent
WIN_NOTIF_PS1 = SCRIPT_DIR / "win_notifications.ps1"

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
kernel32.SetThreadExecutionState.restype = wintypes.DWORD

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

_PS_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_OVERFLOW_CHEVRON_NAMES = (
    "显示隐藏的图标",
    "show hidden icons",
    "notification chevron",
    "通知 v 形",
    "隐藏的图标",
)

# Minimal C# COM interop for Windows Core Audio Master Volume (IAudioEndpointVolume)
_VOLUME_CSHARP = r"""
using System;
using System.Runtime.InteropServices;

namespace WinGuiAudio {
    [Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IAudioEndpointVolume {
        int RegisterControlChangeNotify(IntPtr pNotify);
        int UnregisterControlChangeNotify(IntPtr pNotify);
        int GetChannelCount(out uint pnChannelCount);
        int SetMasterVolumeLevel(float fLevelDB, ref Guid pguidEventContext);
        int SetMasterVolumeLevelScalar(float fLevel, ref Guid pguidEventContext);
        int GetMasterVolumeLevel(out float pfLevelDB);
        int GetMasterVolumeLevelScalar(out float pfLevel);
        int SetChannelVolumeLevel(uint nChannel, float fLevelDB, ref Guid pguidEventContext);
        int SetChannelVolumeLevelScalar(uint nChannel, float fLevel, ref Guid pguidEventContext);
        int GetChannelVolumeLevel(uint nChannel, out float pfLevelDB);
        int GetChannelVolumeLevelScalar(uint nChannel, out float pfLevel);
        int SetMute([MarshalAs(UnmanagedType.Bool)] bool bMute, ref Guid pguidEventContext);
        int GetMute([MarshalAs(UnmanagedType.Bool)] out bool pbMute);
    }

    [Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDevice {
        int Activate(ref Guid id, int clsCtx, IntPtr activationParams, [MarshalAs(UnmanagedType.IUnknown)] out object interfacePointer);
    }

    [Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IMMDeviceEnumerator {
        int EnumAudioEndpoints(int dataFlow, int stateMask, out IntPtr devices);
        int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice endpoint);
    }

    [ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")]
    class MMDeviceEnumeratorComObject {}

    public static class MasterVolume {
        private static IAudioEndpointVolume GetEndpoint() {
            var enumerator = (IMMDeviceEnumerator)(new MMDeviceEnumeratorComObject());
            IMMDevice dev;
            Marshal.ThrowExceptionForHR(enumerator.GetDefaultAudioEndpoint(0, 1, out dev));
            Guid iid = typeof(IAudioEndpointVolume).GUID;
            object obj;
            Marshal.ThrowExceptionForHR(dev.Activate(ref iid, 23, IntPtr.Zero, out obj));
            return (IAudioEndpointVolume)obj;
        }

        public static string GetState() { return ReadState(GetEndpoint()); }

        private static string ReadState(IAudioEndpointVolume ep) {
            float scalar;
            bool muted;
            Marshal.ThrowExceptionForHR(ep.GetMasterVolumeLevelScalar(out scalar));
            Marshal.ThrowExceptionForHR(ep.GetMute(out muted));
            return string.Format(System.Globalization.CultureInfo.InvariantCulture, "{0:F0}|{1}", Math.Round(scalar * 100.0), muted ? "true" : "false");
        }

        public static string SetState(int level, int muteFlag) {
            var ep = GetEndpoint();
            Guid ctx = Guid.Empty;
            if (level >= 0 && level <= 100) {
                Marshal.ThrowExceptionForHR(ep.SetMasterVolumeLevelScalar(level / 100.0f, ref ctx));
            }
            if (muteFlag == 0 || muteFlag == 1) {
                Marshal.ThrowExceptionForHR(ep.SetMute(muteFlag == 1, ref ctx));
            }
            return ReadState(ep);
        }
    }
}
"""


def _run_ps_json(ps_args: list[str], timeout: float = 15.0) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", *ps_args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            creationflags=_PS_CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"PowerShell command timed out after {timeout}s."}
    stdout = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    if not stdout:
        return {"ok": False, "error": stderr or f"PowerShell exited with code {proc.returncode}."}
    try:
        result = json.loads(stdout)
        if isinstance(result, dict) and type(result.get("ok")) is bool:
            return result
    except ValueError:
        pass
    return {"ok": False, "error": stdout[:400], "stderr": stderr[:400]}


def _run_ps_write(args: list[str], timeout: float) -> dict[str, Any]:
    res = _run_ps_json(args, timeout=timeout)
    if res.get("ok") or res.get("access_status") or res.get("error_code") in (
        "NOTIFICATIONS_NOT_READY", "NOTIFICATION_NOT_FOUND",
    ):
        return res
    return {**res, "error_code": "ACTION_UNCERTAIN", "do_not_retry": True}


def can_fallback(result: dict[str, Any], *, audio: bool = False) -> bool:
    """Only use another write path when the first provider never acted."""
    if result.get("ok") is not False or result.get("do_not_retry"):
        return False
    if audio:
        return result.get("error_code") in ("WORKER_NOT_STARTED", "AUDIO_NOT_READY")
    return (
        result.get("error_code") in ("WORKER_NOT_STARTED", "NOTIFICATIONS_NOT_READY") or
        result.get("access_status") in ("Denied", "Unspecified")
    )


# ---------------------------------------------------------------------------
# Headless WinRT Notifications (Zero-Flicker on Chinese & English Win11)
# ---------------------------------------------------------------------------
def list_notifications_headless(
    limit: int = 20,
    app: str | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    w_res = ps_worker.call(
        "notifications",
        {"action": "list", "limit": int(limit), "app_filter": app or "", "text_filter": text or ""},
        timeout=12.0,
    )
    if w_res.get("ok") or w_res.get("access_status"):
        return w_res
    if not WIN_NOTIF_PS1.is_file():
        return w_res
    args = ["-File", str(WIN_NOTIF_PS1), "-Action", "list", "-Limit", str(int(limit))]
    if app:
        args += ["-AppFilter", app]
    if text:
        args += ["-TextFilter", text]
    return _run_ps_json(args, timeout=15.0)


def require_notification_index(index: int | None) -> None:
    if type(index) is not int or not 1 <= index <= 0x7FFFFFFF:
        raise ValueError("Provide a positive, 1-based integer notification index.")


def dismiss_notification_headless(index: int | None = None, notification_id: int | None = None) -> dict[str, Any]:
    if notification_id is not None and (type(notification_id) is not int or not 0 < notification_id <= 0xFFFFFFFF):
        raise ValueError("notification_id must be a positive UInt32 or omitted.")
    if notification_id is None or index is not None:
        require_notification_index(index)
    w_res = ps_worker.call(
        "notifications",
        {
            "action": "dismiss",
            "index": index or 0,
            "notification_id": notification_id or 0,
        },
        timeout=12.0,
    )
    if not can_fallback(w_res) or w_res.get("access_status"):
        return w_res
    if not WIN_NOTIF_PS1.is_file():
        return w_res
    args = ["-File", str(WIN_NOTIF_PS1), "-Action", "dismiss"]
    if notification_id is not None:
        args += ["-NotificationId", str(notification_id)]
    else:
        args += ["-Index", str(index)]
    return _run_ps_write(args, timeout=15.0)


def dismiss_all_notifications_headless(app: str | None = None, text: str | None = None) -> dict[str, Any]:
    w_res = ps_worker.call(
        "notifications",
        {"action": "dismiss_all", "app_filter": app or "", "text_filter": text or ""},
        timeout=12.0,
    )
    if not can_fallback(w_res) or w_res.get("access_status"):
        return w_res
    if not WIN_NOTIF_PS1.is_file():
        return w_res
    args = ["-File", str(WIN_NOTIF_PS1), "-Action", "dismiss_all"]
    if app:
        args += ["-AppFilter", app]
    if text:
        args += ["-TextFilter", text]
    return _run_ps_write(args, timeout=15.0)


# ---------------------------------------------------------------------------
# Localized Windows 11 Shell Surface Opener
# ---------------------------------------------------------------------------
def _find_node_in_tree(node: Any, predicate: Callable[[dict], bool]) -> dict | None:
    if isinstance(node, list):
        for child in node:
            hit = _find_node_in_tree(child, predicate)
            if hit is not None:
                return hit
    elif isinstance(node, dict):
        if predicate(node):
            return node
        for child in node.get("children") or []:
            hit = _find_node_in_tree(child, predicate)
            if hit is not None:
                return hit
    return None


def open_shell_surface(surface: str, driver_fn: Callable[..., dict]) -> dict[str, Any]:
    """
    Open a Windows 11 shell surface reliably across both Chinese & English locales:
      - action-center: Win+N (Notification Center + Calendar)
      - quick-settings: Win+A (Wi-Fi / Bluetooth / Volume / Brightness)
      - system-tray-overflow: locates localized chevron ('显示隐藏的图标' / 'Show hidden icons')
        inside taskbar UIA tree and invokes it headlessly
      - start-menu / taskbar / system-tray: delegates to agent-desktop with clean hotkey fallback
    """
    s = surface.strip().lower()
    if s == "action-center":
        res = win32_input.press_key("win+n")
        if not res.get("ok"):
            return {**res, "surface": s}
        time.sleep(0.35)
        return {"ok": bool(res.get("ok")), "surface": "action-center", "method": "win32_hotkey_win_n", "press": res}

    if s == "quick-settings":
        res = win32_input.press_key("win+a")
        if not res.get("ok"):
            return {**res, "surface": s}
        time.sleep(0.35)
        return {"ok": bool(res.get("ok")), "surface": "quick-settings", "method": "win32_hotkey_win_a", "press": res}

    if s == "system-tray-overflow":
        # First inspect taskbar UIA tree for localized chevron button ('显示隐藏的图标' / 'Show hidden icons')
        snap = driver_fn("snapshot", "-i", "--compact", "--include-bounds", "--surface", "taskbar", "--max-depth", "10", "--timeout-ms", "4000")
        if snap.get("ok"):
            tree = (snap.get("data") or {}).get("tree")
            chevron = _find_node_in_tree(
                tree,
                lambda n: bool(n.get("ref_id"))
                and any(k in str(n.get("name") or "").casefold() for k in _OVERFLOW_CHEVRON_NAMES),
            )
            if chevron:
                click_res = driver_fn("click", chevron["ref_id"])
                if click_res.get("do_not_retry"):
                    return {**click_res, "surface": s}
                if click_res.get("ok"):
                    time.sleep(0.25)
                    return {
                        "ok": True,
                        "surface": "system-tray-overflow",
                        "method": "taskbar_uia_chevron",
                        "chevron": {"name": chevron.get("name"), "bounds": chevron.get("bounds")},
                        "click_result": click_res,
                    }
                # Fallback to physical click on chevron center
                b = chevron.get("bounds") or {}
                if b.get("width", 0) > 0 and b.get("height", 0) > 0:
                    cx = int(round(float(b["x"]) + float(b["width"]) / 2))
                    cy = int(round(float(b["y"]) + float(b["height"]) / 2))
                    mc = win32_input.mouse_click(cx, cy)
                    if not mc.get("ok"):
                        return {**mc, "surface": s}
                    time.sleep(0.25)
                    return {
                        "ok": bool(mc.get("ok")),
                        "surface": "system-tray-overflow",
                        "method": "taskbar_chevron_click",
                        "chevron": {"name": chevron.get("name"), "center": [cx, cy]},
                        "click_result": mc,
                    }
        # Last fallback: agent-desktop native command
        return driver_fn("--headed", "open-system-surface", "--surface", "system-tray-overflow")

    # start-menu, taskbar, system-tray
    res = driver_fn("--headed", "open-system-surface", "--surface", s)
    if res.get("ok") or res.get("do_not_retry"):
        return res
    if s == "start-menu":
        pr = win32_input.press_key("win")
        if not pr.get("ok"):
            return {**pr, "surface": s}
        time.sleep(0.30)
        return {"ok": bool(pr.get("ok")), "surface": "start-menu", "method": "win32_hotkey_win", "driver_error": res.get("error")}
    if s == "system-tray":
        pr = win32_input.press_key("win+b")
        if not pr.get("ok"):
            return {**pr, "surface": s}
        time.sleep(0.20)
        return {"ok": bool(pr.get("ok")), "surface": "system-tray", "method": "win32_hotkey_win_b", "driver_error": res.get("error")}
    return res


# ---------------------------------------------------------------------------
# System Audio Volume, Display Brightness, Virtual Desktops, Keep-Awake, Processes
# ---------------------------------------------------------------------------
def _audio_result(result: dict[str, Any], *, writing: bool = False) -> dict[str, Any]:
    if result.get("ok") is not False:
        return result
    # A setter may have failed after changing only the level or during readback.
    if writing and not result.get("do_not_retry"):
        result = {**result, "error_code": result.get("error_code") or "ACTION_UNCERTAIN",
                  "do_not_retry": True}
    # Older workers can only supply wrapped text.
    error = "".join(str(result.get("error", "")).split()).casefold()
    if result.get("hresult") == -2147023728 or "0x80070490" in error:
        return {**result, "error_code": result.get("error_code") or "AUDIO_ENDPOINT_NOT_FOUND",
                "error": "No default audio output endpoint (0x80070490). Check the Windows sound output device."}
    return result


def _audio_command(method: str) -> list[str]:
    return ["-Command", (
        "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        f"Add-Type -TypeDefinition @'\n{_VOLUME_CSHARP}\n'@; "
        "try { "
        f"$st = [WinGuiAudio.MasterVolume]::{method}.Split('|'); "
        "@{ok=$true; volume=[int]$st[0]; muted=($st[1] -eq 'true')} | ConvertTo-Json -Compress "
        "} catch { @{ok=$false; error=$_.Exception.Message; hresult=$_.Exception.GetBaseException().HResult} "
        "| ConvertTo-Json -Compress }"
    )]


def get_volume() -> dict[str, Any]:
    w_res = _audio_result(ps_worker.call("volume", {"op": "get"}, timeout=10.0))
    if w_res.get("ok") or w_res.get("error_code") == "AUDIO_ENDPOINT_NOT_FOUND":
        return w_res
    return _audio_result(_run_ps_json(_audio_command("GetState()"), timeout=12.0))


def set_volume(level: int | None = None, mute: bool | None = None) -> dict[str, Any]:
    if level is None and mute is None:
        raise ValueError("Provide level (0-100) and/or mute (True/False) for set_volume.")
    lvl = -1
    if level is not None:
        if not 0 <= int(level) <= 100:
            raise ValueError("Volume level must be between 0 and 100.")
        lvl = int(level)
    w_res = ps_worker.call("volume", {"op": "set", "level": level, "mute": mute}, timeout=10.0)
    if not can_fallback(w_res, audio=True):
        return _audio_result(w_res, writing=True)
    mflag = -1 if mute is None else (1 if mute else 0)
    cmd = _audio_command(f"SetState({lvl}, {mflag})")
    return _audio_result(_run_ps_write(cmd, timeout=12.0), writing=True)


class _DisplayDevice(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("name", wintypes.WCHAR * 32), ("description", wintypes.WCHAR * 128),
        ("flags", wintypes.DWORD), ("device_id", wintypes.WCHAR * 128), ("key", wintypes.WCHAR * 128),
    ]


class _PhysicalMonitor(ctypes.Structure):
    _fields_ = [("handle", wintypes.HANDLE), ("description", wintypes.WCHAR * 128)]


def _wmi_panel_id(device: str) -> str | None:
    """Translate a unique display interface name to the WMI InstanceName prefix."""
    enum = desktop._bind(desktop.user32, "EnumDisplayDevicesW", wintypes.BOOL,
                         wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(_DisplayDevice), wintypes.DWORD)
    item = _DisplayDevice()
    item.cb = ctypes.sizeof(item)
    if not enum(device, 0, ctypes.byref(item), 1):  # EDD_GET_DEVICE_INTERFACE_NAME
        return None
    parts = item.device_id.removeprefix("\\\\?\\").split("#")
    if len(parts) < 4 or parts[0].upper() != "DISPLAY" or enum(device, 1, ctypes.byref(item), 1):
        return None
    return "\\".join(parts[:3])


def _ddc_brightness(monitor: dict, level: int | None) -> dict[str, Any]:
    """Read or write MCCS VCP 0x10 on exactly one physical monitor."""
    failure = {"ok": False, "method": "ddc_ci", "monitor_index": monitor["index"],
               "error": "DDC/CI brightness unavailable. Check monitor settings or choose a different monitor_index."}
    try:
        hmon = int(monitor["id"].removeprefix("monitor-"))
        dx = ctypes.WinDLL("dxva2", use_last_error=True)
        dword_p = ctypes.POINTER(wintypes.DWORD)
        physical_p = ctypes.POINTER(_PhysicalMonitor)
        count = desktop._bind(dx, "GetNumberOfPhysicalMonitorsFromHMONITOR", wintypes.BOOL,
                              wintypes.HMONITOR, dword_p)
        acquire = desktop._bind(dx, "GetPhysicalMonitorsFromHMONITOR", wintypes.BOOL,
                                wintypes.HMONITOR, wintypes.DWORD, physical_p)
        destroy = desktop._bind(dx, "DestroyPhysicalMonitors", wintypes.BOOL, wintypes.DWORD, physical_p)
        read = desktop._bind(dx, "GetVCPFeatureAndVCPFeatureReply", wintypes.BOOL,
                             wintypes.HANDLE, wintypes.BYTE, dword_p, dword_p, dword_p)
        write = desktop._bind(dx, "SetVCPFeature", wintypes.BOOL, wintypes.HANDLE, wintypes.BYTE, wintypes.DWORD)
        size = wintypes.DWORD()
        if not count(hmon, ctypes.byref(size)) or size.value == 0:
            return failure
        if size.value != 1:
            return {**failure, "error_code": "MONITOR_AMBIGUOUS",
                    "error": "Multiple physical screens share this monitor_index. Cannot safely select a screen."}
        screens = (_PhysicalMonitor * 1)()
        if not acquire(hmon, 1, screens):
            return failure
        try:
            handle = screens[0].handle
            cur, maximum = wintypes.DWORD(), wintypes.DWORD()
            if (not read(handle, 0x10, None, ctypes.byref(cur), ctypes.byref(maximum))
                    or not maximum.value or cur.value > maximum.value):
                return failure
            value = cur.value
            if level is not None:
                value = (level * maximum.value + 50) // 100
                if not write(handle, 0x10, value):
                    return {**failure, "error": "DDC/CI brightness write failed."}
            return {"ok": True, "method": "ddc_ci", "monitor_index": monitor["index"],
                    "brightness": round(100 * value / maximum.value)}
        finally:
            destroy(1, screens)
    except (AttributeError, OSError, ValueError):
        return failure


def _brightness(level: int | None, monitor_index: int | None) -> dict[str, Any]:
    import vision_tools

    monitors = vision_tools.list_monitors()
    index = 0 if monitor_index is None else monitor_index
    if type(index) is not int or not 0 <= index < len(monitors):
        raise ValueError("Use a monitor_index returned by gui_system(action='list_monitors').")
    target = monitors[index]
    panel = _wmi_panel_id(target["device"]) if monitor_index is not None else None
    if monitor_index is None or panel:
        params = {"op": "get" if level is None else "set", "level": level, "instance": panel}
        result = ps_worker.call("brightness", params, timeout=10.0)
        if result.get("ok"):
            return {**result, **({"monitor_index": index} if monitor_index is not None else {})}
        # Do not replay a possibly completed WMI write against a different screen.
        if result.get("do_not_retry") or result.get("error_code") != "WMI_UNAVAILABLE":
            return result
    return _ddc_brightness(target, level)


def get_brightness(monitor_index: int | None = None) -> dict[str, Any]:
    return _brightness(None, monitor_index)


def set_brightness(level: int, monitor_index: int | None = None) -> dict[str, Any]:
    if not 0 <= int(level) <= 100:
        raise ValueError("Brightness level must be between 0 and 100.")
    return _brightness(int(level), monitor_index)


def switch_virtual_desktop(direction: str) -> dict[str, Any]:
    d = direction.strip().lower()
    mapping = {
        "left": "win+ctrl+left",
        "right": "win+ctrl+right",
        "new": "win+ctrl+d",
        "close": "win+ctrl+f4",
        "overview": "win+tab",
    }
    if d not in mapping:
        raise ValueError("direction must be one of: left, right, new, close, overview.")
    res = win32_input.press_key(mapping[d])
    if not res.get("ok"):
        return {**res, "action": "switch_desktop", "direction": d}
    return {"ok": bool(res.get("ok")), "action": "switch_desktop", "direction": d, "shortcut": mapping[d]}


class _KeepAwakeWorker:
    """
    Runs all `SetThreadExecutionState` calls on one dedicated persistent OS thread.
    Because `ES_CONTINUOUS` is strictly per-thread in Windows, executing `keep_awake(True)`
    and `keep_awake(False)` on arbitrary AnyIO threadpool workers would otherwise leak the
    active sleep prevention state on the original worker thread until process exit.
    Supports clean `shutdown()` so `importlib.reload(win_system)` never leaks threads or
    strands `ES_CONTINUOUS` on an unreachable worker thread.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._shutdown_token = object()
        self._queue: queue.Queue[tuple[Any, Any]] | None = None
        self._thread: threading.Thread | None = None
        self._last_flags: int | None = None

    def _ensure_started_locked(self) -> queue.Queue[tuple[Any, Any]]:
        if self._queue is not None and self._thread is not None and self._thread.is_alive():
            return self._queue
        q: queue.Queue[tuple[Any, Any]] = queue.Queue()
        shutdown_token = self._shutdown_token

        def _loop() -> None:
            tid = threading.get_ident()
            while True:
                cmd, payload = q.get()
                if cmd is shutdown_token:
                    clear_state = bool(payload)
                    if clear_state:
                        try:
                            kernel32.SetThreadExecutionState(ES_CONTINUOUS)
                        except Exception:
                            pass
                    return
                flags = int(cmd)
                reply_q = payload
                try:
                    prev = int(kernel32.SetThreadExecutionState(flags))
                except Exception:
                    prev = 0
                if prev:
                    with self._lock:
                        if self._queue is q:
                            self._last_flags = flags if flags != ES_CONTINUOUS else None
                reply_q.put((prev, tid))

        t = threading.Thread(target=_loop, name="windows-gui-keep-awake", daemon=True)
        t.start()
        self._queue = q
        self._thread = t
        return q

    def apply(self, flags: int) -> tuple[int, int]:
        reply_q: queue.Queue[tuple[int, int]] = queue.Queue(maxsize=1)
        with self._lock:
            q = self._ensure_started_locked()
            q.put((int(flags), reply_q))
        try:
            prev, tid = reply_q.get(timeout=5.0)
        except queue.Empty:
            return 0, 0
        return prev, tid

    def shutdown(self, clear_state: bool = True) -> int | None:
        with self._lock:
            q = self._queue
            t = self._thread
            prev_flags = self._last_flags
            shutdown_token = self._shutdown_token
            self._queue = None
            self._thread = None
            self._last_flags = None
        if q is not None and t is not None and t.is_alive():
            try:
                q.put((shutdown_token, bool(clear_state)))
                t.join(timeout=2.0)
            except Exception:
                pass
        return prev_flags


# Cleanly shut down any previous worker across `importlib.reload(win_system)` (e.g. via gui_recover)
# so the old OS thread releases `ES_CONTINUOUS` and exits instead of leaking.
_PREV_KEEP_AWAKE_WORKER = globals().get("_KEEP_AWAKE_WORKER")
_PREV_KEEP_AWAKE_FLAGS: int | None = None
if _PREV_KEEP_AWAKE_WORKER is not None and hasattr(_PREV_KEEP_AWAKE_WORKER, "shutdown"):
    try:
        _PREV_KEEP_AWAKE_FLAGS = _PREV_KEEP_AWAKE_WORKER.shutdown(clear_state=True)
    except Exception:
        _PREV_KEEP_AWAKE_FLAGS = None

_KEEP_AWAKE_WORKER = _KeepAwakeWorker()
if _PREV_KEEP_AWAKE_FLAGS and _PREV_KEEP_AWAKE_FLAGS != ES_CONTINUOUS:
    try:
        _KEEP_AWAKE_WORKER.apply(_PREV_KEEP_AWAKE_FLAGS)
    except Exception:
        pass


def shutdown_keep_awake(clear_state: bool = True) -> int | None:
    """Explicitly stop the keep-awake worker thread and optionally clear ES_CONTINUOUS."""
    return _KEEP_AWAKE_WORKER.shutdown(clear_state=clear_state)


def set_keep_awake(enabled: bool = True, keep_display: bool = True) -> dict[str, Any]:
    flags = ES_CONTINUOUS
    if enabled:
        flags |= ES_SYSTEM_REQUIRED
        if keep_display:
            flags |= ES_DISPLAY_REQUIRED
    prev, tid = _KEEP_AWAKE_WORKER.apply(flags)
    return {
        "ok": bool(prev),
        "action": "keep_awake",
        "enabled": bool(enabled),
        "keep_display": bool(keep_display) if enabled else False,
        "previous_state": hex(int(prev)),
        "worker_thread_id": int(tid),
    }


def list_explorer_windows(limit: int = 20) -> dict[str, Any]:
    """Return Explorer tabs and up to limit selected item paths per tab via the user's shell."""
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100.")
    return ps_worker.call_office("explorer_windows", {"limit": int(limit)}, timeout=5.0)


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("page_fault_count", wintypes.DWORD),
        ("peak_working_set", ctypes.c_size_t), ("working_set", ctypes.c_size_t),
        ("other_counters", ctypes.c_size_t * 6),
    ]


_process_memory = desktop._bind(kernel32, "K32GetProcessMemoryInfo", wintypes.BOOL,
                                wintypes.HANDLE, ctypes.POINTER(_ProcessMemoryCounters), wintypes.DWORD)
_wait_process = desktop._bind(kernel32, "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
_process_exit_code = desktop._bind(kernel32, "GetExitCodeProcess", wintypes.BOOL,
                                   wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))


def _working_set(pid: int) -> int | None:
    # Keep the limited-query fallback for processes denying SYNCHRONIZE.
    handle = desktop.open_process(0x101000, False, pid)
    can_wait = bool(handle)
    if not handle:
        handle = desktop.open_process(0x1000, False, pid)
    if not handle:
        return None
    try:
        memory = _ProcessMemoryCounters()
        memory.cb = ctypes.sizeof(memory)
        if not _process_memory(handle, ctypes.byref(memory), memory.cb):
            return None
        # Windows can still report residual pages for a terminated process.
        if can_wait:
            if _wait_process(handle, 0) != 258:  # WAIT_TIMEOUT
                return None
        else:
            status = wintypes.DWORD()
            # With only query access, exit code 259 is indistinguishable from STILL_ACTIVE.
            if not _process_exit_code(handle, ctypes.byref(status)) or status.value != 259:  # STILL_ACTIVE
                return None
        return int(memory.working_set)
    finally:
        desktop.close_handle(handle)


def list_processes(name: str | None = None, limit: int = 50) -> dict[str, Any]:
    """Enumerate once in-process. Protected or exiting processes have unknown memory."""
    if not 1 <= int(limit) <= 300:
        raise ValueError("limit must be between 1 and 300.")
    needle = (name or "").strip().casefold().removesuffix(".exe")
    try:
        rows = []
        for pid, _, exe in desktop.process_snapshot():
            stem = exe[:-4] if exe.lower().endswith(".exe") else exe
            if pid and (not needle or fnmatch.fnmatchcase(stem.casefold(), f"*{needle}*")):
                rows.append((pid, stem, _working_set(pid)))
        rows.sort(key=lambda row: -(row[2] if row[2] is not None else -1))
        titles = {}
        for window in desktop.visible_top_windows() if rows else ():
            if window.get("title"):
                titles.setdefault(window["pid"], window["title"])
        processes = [{"pid": pid, "name": stem,
                      "memory_mb": round(size / 1048576, 1) if size is not None else None,
                      "title": titles.get(pid, "")} for pid, stem, size in rows[:int(limit)]]
        return {"ok": True, "count": len(processes), "processes": processes}
    except OSError as exc:
        return {"ok": False, "error": f"Win32 process enumeration failed: {exc}"}
