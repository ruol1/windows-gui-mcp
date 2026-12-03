"""
Native Windows 11 OS, Shell surface, headless notification, audio volume, display brightness,
virtual desktop, keep-awake, and process status helpers.

Fixes Chinese/localized Windows 11 shell surface limitations (system-tray-overflow chevron,
action-center / quick-settings, headless WinRT notifications) and adds rich OS controls.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import subprocess
import time
from typing import Any, Callable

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

        public static string GetState() {
            var ep = GetEndpoint();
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
            return GetState();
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
        return json.loads(stdout)
    except ValueError:
        return {"ok": False, "error": stdout[:400], "stderr": stderr[:400]}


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


def dismiss_notification_headless(index: int | None = None, notification_id: int | None = None) -> dict[str, Any]:
    if (notification_id is None or int(notification_id) <= 0) and (index is None or int(index) < 1):
        raise ValueError("Provide 1-based index or notification_id.")
    w_res = ps_worker.call(
        "notifications",
        {
            "action": "dismiss",
            "index": int(index or 0),
            "notification_id": int(notification_id or 0),
        },
        timeout=12.0,
    )
    if w_res.get("ok") or w_res.get("access_status"):
        return w_res
    if not WIN_NOTIF_PS1.is_file():
        return w_res
    args = ["-File", str(WIN_NOTIF_PS1), "-Action", "dismiss"]
    if notification_id is not None and int(notification_id) > 0:
        args += ["-NotificationId", str(int(notification_id))]
    else:
        args += ["-Index", str(int(index))]
    return _run_ps_json(args, timeout=15.0)


def dismiss_all_notifications_headless(app: str | None = None, text: str | None = None) -> dict[str, Any]:
    w_res = ps_worker.call(
        "notifications",
        {"action": "dismiss_all", "app_filter": app or "", "text_filter": text or ""},
        timeout=12.0,
    )
    if w_res.get("ok") or w_res.get("access_status"):
        return w_res
    if not WIN_NOTIF_PS1.is_file():
        return w_res
    args = ["-File", str(WIN_NOTIF_PS1), "-Action", "dismiss_all"]
    if app:
        args += ["-AppFilter", app]
    if text:
        args += ["-TextFilter", text]
    return _run_ps_json(args, timeout=15.0)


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
        time.sleep(0.35)
        return {"ok": bool(res.get("ok")), "surface": "action-center", "method": "win32_hotkey_win_n", "press": res}

    if s == "quick-settings":
        res = win32_input.press_key("win+a")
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
    if res.get("ok"):
        return res
    if s == "start-menu":
        pr = win32_input.press_key("win")
        time.sleep(0.30)
        return {"ok": bool(pr.get("ok")), "surface": "start-menu", "method": "win32_hotkey_win", "driver_error": res.get("error")}
    if s == "system-tray":
        pr = win32_input.press_key("win+b")
        time.sleep(0.20)
        return {"ok": bool(pr.get("ok")), "surface": "system-tray", "method": "win32_hotkey_win_b", "driver_error": res.get("error")}
    return res


# ---------------------------------------------------------------------------
# System Audio Volume, Display Brightness, Virtual Desktops, Keep-Awake, Processes
# ---------------------------------------------------------------------------
def get_volume() -> dict[str, Any]:
    w_res = ps_worker.call("volume", {"op": "get"}, timeout=10.0)
    if w_res.get("ok"):
        return w_res
    cmd = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        f"Add-Type -TypeDefinition @'\n{_VOLUME_CSHARP}\n'@; "
        "$st = [WinGuiAudio.MasterVolume]::GetState().Split('|'); "
        "@{ ok=$true; volume=[int]$st[0]; muted=($st[1] -eq 'true') } | ConvertTo-Json -Compress"
    )
    return _run_ps_json(["-Command", cmd], timeout=12.0)


def set_volume(level: int | None = None, mute: bool | None = None) -> dict[str, Any]:
    if level is None and mute is None:
        raise ValueError("Provide level (0-100) and/or mute (True/False) for set_volume.")
    lvl = -1
    if level is not None:
        if not 0 <= int(level) <= 100:
            raise ValueError("Volume level must be between 0 and 100.")
        lvl = int(level)
    w_res = ps_worker.call("volume", {"op": "set", "level": level, "mute": mute}, timeout=10.0)
    if w_res.get("ok"):
        return w_res
    mflag = -1 if mute is None else (1 if mute else 0)
    cmd = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        f"Add-Type -TypeDefinition @'\n{_VOLUME_CSHARP}\n'@; "
        f"$st = [WinGuiAudio.MasterVolume]::SetState({lvl}, {mflag}).Split('|'); "
        "@{ ok=$true; volume=[int]$st[0]; muted=($st[1] -eq 'true') } | ConvertTo-Json -Compress"
    )
    return _run_ps_json(["-Command", cmd], timeout=12.0)


def get_brightness() -> dict[str, Any]:
    w_res = ps_worker.call("brightness", {"op": "get"}, timeout=10.0)
    if w_res.get("ok"):
        return w_res
    cmd = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        "try { $b = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness -ErrorAction Stop | Select-Object -First 1; "
        "@{ ok=$true; brightness=[int]$b.CurrentBrightness; levels=@($b.Level) } | ConvertTo-Json -Compress } "
        "catch { @{ ok=$false; error=$_.Exception.Message } | ConvertTo-Json -Compress }"
    )
    return _run_ps_json(["-Command", cmd], timeout=10.0)


def set_brightness(level: int) -> dict[str, Any]:
    if not 0 <= int(level) <= 100:
        raise ValueError("Brightness level must be between 0 and 100.")
    lvl = int(level)
    w_res = ps_worker.call("brightness", {"op": "set", "level": lvl}, timeout=10.0)
    if w_res.get("ok"):
        return w_res
    cmd = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        f"try {{ $m = Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods -ErrorAction Stop | Select-Object -First 1; "
        f"$null = Invoke-CimMethod -InputObject $m -MethodName WmiSetBrightness -Arguments @{{ Brightness=[byte]{lvl}; Timeout=[uint32]1 }}; "
        f"@{{ ok=$true; brightness={lvl} }} | ConvertTo-Json -Compress }} "
        "catch { @{ ok=$false; error=$_.Exception.Message } | ConvertTo-Json -Compress }"
    )
    return _run_ps_json(["-Command", cmd], timeout=10.0)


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
    return {"ok": bool(res.get("ok")), "action": "switch_desktop", "direction": d, "shortcut": mapping[d]}


def set_keep_awake(enabled: bool = True, keep_display: bool = True) -> dict[str, Any]:
    flags = ES_CONTINUOUS
    if enabled:
        flags |= ES_SYSTEM_REQUIRED
        if keep_display:
            flags |= ES_DISPLAY_REQUIRED
    prev = kernel32.SetThreadExecutionState(flags)
    return {
        "ok": bool(prev),
        "action": "keep_awake",
        "enabled": bool(enabled),
        "keep_display": bool(keep_display) if enabled else False,
        "previous_state": hex(int(prev)),
    }


def list_processes(name: str | None = None, limit: int = 50) -> dict[str, Any]:
    if not 1 <= int(limit) <= 300:
        raise ValueError("limit must be between 1 and 300.")
    w_res = ps_worker.call("processes", {"name": name or "", "limit": int(limit)}, timeout=10.0)
    if w_res.get("ok"):
        return w_res
    filt = (name or "").replace("'", "''").strip()
    where = f" | Where-Object {{ $_.ProcessName -like '*{filt}*' }}" if filt else ""
    cmd = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
        f"$procs = @(Get-Process -ErrorAction SilentlyContinue{where} | "
        "Sort-Object WorkingSet64 -Descending | "
        f"Select-Object -First {int(limit)} | ForEach-Object {{ "
        "[ordered]@{ pid=$_.Id; name=$_.ProcessName; memory_mb=[math]::Round($_.WorkingSet64/1MB,1); title=$_.MainWindowTitle } }); "
        "@{ ok=$true; count=$procs.Count; processes=$procs } | ConvertTo-Json -Depth 4 -Compress"
    )
    return _run_ps_json(["-Command", cmd], timeout=12.0)
