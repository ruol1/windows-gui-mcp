"""Full-featured MCP tools for Windows desktop automation with built-in self-healing."""

import argparse
from collections import deque
import contextlib
import contextvars
import functools
import hmac
import importlib
import inspect
import json
import logging
import os
from pathlib import Path
import re
import site
import subprocess
import sys
import tempfile
import threading
import time
from typing import Annotated, Any, Literal

from pydantic import Field

SCRIPTS = Path(__file__).resolve().parent
_CANDIDATE_PLUGIN_ROOT = SCRIPTS.parent.parent.parent
if (_CANDIDATE_PLUGIN_ROOT / "plugin.json").is_file() or (_CANDIDATE_PLUGIN_ROOT / "skills").is_dir():
    PLUGIN_ROOT = _CANDIDATE_PLUGIN_ROOT
else:
    _local_app = os.environ.get("LOCALAPPDATA", "").strip()
    PLUGIN_ROOT = (Path(_local_app) if _local_app else (Path.home() / "AppData" / "Local")) / "windows-gui-mcp"
    PLUGIN_ROOT.mkdir(parents=True, exist_ok=True)
ASSETS_DIR = (
    (SCRIPTS.parent / "_assets")
    if (SCRIPTS.parent / "_assets" / "logo.png").is_file()
    else (PLUGIN_ROOT / "assets")
)
DEPENDENCIES = SCRIPTS / "mcp_deps"
if (DEPENDENCIES / "mcp").is_dir():
    site.addsitedir(str(DEPENDENCIES))  # Loads bundled wheels when present.
    sys.path.insert(0, str(DEPENDENCIES))

from mcp.server.fastmcp import FastMCP, Image
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import TextContent, ToolAnnotations
import anyio

import browser_ext_bridge
import cdp_bridge
import desktop_scope as desktop
os.environ["AGENT_DESKTOP_HOME"] = str(desktop.agent_desktop_state_dir(PLUGIN_ROOT))
import gui_assist
from gui_assist import AGENT_DESKTOP_EXE, WIN_OCR_PS1, WIN_UIA_TEXT_PS1
import gui_audit
import gui_overlay
import gui_script as gui_script_engine
import gui_tray
import ps_worker
import vision_tools
import win32_input
import win_office
import win_system


mcp = FastMCP(
    "windows-gui",
    instructions=(
        "Inspect and operate any Windows desktop application, popup menu, taskbar, "
        "system tray, notification center, OS controls (volume/brightness/virtual desktop/"
        "keep-awake/processes/monitors), rich clipboard (text/image/files/HTML/RTF), or "
        "optional local Chrome/Edge CDP debugging port on WinSta0\\Default. Use "
        "gui_screenshot for fast clean visuals (GDI BitBlt for screens and foreground windows "
        "with external zero-occlusion 4-edge margin rulers and one-call `center=[x, y]` zoom-and-refine "
        "for tiny unlabeled icons), gui_extract_text for read-only document/webpage "
        "text & links, gui_inspect_point for pixel/cursor/caret probing (and gui_find_image when a "
        "user supplies a template image or for repetitive/game loops), gui_snapshot/gui_find/gui_annotate for interactive control "
        "refs (8-snapshot LRU), gui_browser_cdp when a browser exposes --remote-debugging-port, "
        "gui_office for silent background Excel/Word/PowerPoint COM read/write (works on open unsaved docs without focus stealing or touching clipboard), "
        "gui_batch for fast sequential macros (with per-step on_error='continue' and $prev coordinate refs), "
        "gui_script for stateful sandboxed Python scripts with branching, loops, coordinate math, local filtering, and gui.office.*, "
        "and gui_control for the capture-excluded Safety HUD, continuous multi-turn task sessions "
        "(action='start_task'/'suspend_task'/'end_task'/'set_task'), dual-slot smart focus return "
        "that tracks real user window switches during suspended gaps, Esc emergency stop fence, "
        "and redacted audit_log. Prefer gui_batch (passing a concise macro `task` title, "
        "`keep_session=True` on intermediate turns, `suspend_task=True` when yielding the desktop "
        "to external apps/games/installers or user login/CAPTCHA, `ocr_click`/`wait_ocr_click` "
        "for direct OCR wait+click chaining, `screenshot_scope='auto'` for cropped window rulers, "
        "and `end_task=True` on the final turn). If any tool reports user interruption or do_not_retry=true, "
        "STOP immediately and ask the user how to proceed. For other GUI failures, call gui_recover."
    ),
    log_level="WARNING",
    json_response=True,
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*"],
        allowed_origins=[],
    ),
)

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

_orig_mcp_tool = mcp.tool


def _threadpool_mcp_tool(*t_args, **t_kwargs):
    """Wrap synchronous @mcp.tool handlers so FastMCP executes them in AnyIO worker threads.

    By default FastMCP invokes sync `def` tools directly on Uvicorn's asyncio event loop,
    which serializes concurrent HTTP requests (blocking read-only tools and preventing queued
    sessions from entering `_lease_waiters` while another session runs a blocking tool).
    Wrapping here keeps module-level tool functions synchronous (for internal calls from
    `gui_batch` and unit tests), propagates `_REQUEST_SESSION_ID` ContextVars automatically
    into worker threads, and unlocks true multi-session HTTP concurrency across all tools.
    """
    raw_register = _orig_mcp_tool(*t_args, **t_kwargs)

    def _decorator(fn):
        if inspect.iscoroutinefunction(fn):
            return raw_register(fn)

        @functools.wraps(fn)
        async def _async_worker(*args, **kwargs):
            return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))

        raw_register(_async_worker)
        return fn

    return _decorator


mcp.tool = _threadpool_mcp_tool  # type: ignore[method-assign]
lock = threading.RLock()          # Used exclusively for module hot-reloads in gui_recover
refs_lock = threading.RLock()     # Fine-grained lock guarding observed_refs & scope_snapshots
_NO_LOCK = contextlib.nullcontext()
_REQUEST_SESSION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "windows_gui_request_session_id", default=None
)
# ref -> {"scope_key", "pid", "expires", "name", "role", "native_id", "snapshot_id", "window_id"}
observed_refs: dict[str, dict[str, Any]] = {}
# scope_key -> deque of recent snapshot IDs (LRU so multiple find/snapshot/annotate calls don't wipe each other)
scope_snapshots: dict[str, deque[str]] = {}
MAX_SNAPSHOTS_PER_SCOPE = 8
active_children: set[subprocess.Popen] = set()
children_lock = threading.Lock()
REF_TTL_SECONDS = 300.0
CURRENT_TRANSPORT = "stdio"

Button = Literal["left", "right", "middle", "x1", "x2"]
PressAction = Literal["press", "down", "up"]
MouseAction = Literal["click", "down", "up", "move"]
InputMode = Literal["auto", "uia", "paste", "unicode_type"]
Direction = Literal["up", "down", "left", "right"]
WindowAction = Literal[
    "focus", "restore", "minimize", "maximize", "move", "resize", "launch", "close",
    "snap_left", "snap_right", "center", "move_to_monitor", "set_topmost",
]
SurfaceKind = Literal[
    "window", "focused", "menu", "sheet", "taskbar",
    "system-tray", "system-tray-overflow", "start-menu", "action-center",
]
GetProperty = Literal["text", "value", "title", "bounds", "role", "states"]
InteractAction = Literal["hover", "select", "expand", "collapse", "scroll_to", "clear"]
ClipboardAction = Literal[
    "get", "get_text", "set_text", "get_image", "set_image", "set_files",
    "get_html", "set_html", "get_rtf", "set_rtf", "clear",
]
SystemAction = Literal[
    "open_surface",
    "list_notifications",
    "dismiss_notification",
    "dismiss_all_notifications",
    "notification_action",
    "get_volume",
    "set_volume",
    "get_brightness",
    "set_brightness",
    "switch_desktop",
    "keep_awake",
    "list_processes",
    "list_monitors",
]
SystemSurface = Literal[
    "start-menu",
    "taskbar",
    "system-tray",
    "system-tray-overflow",
    "action-center",
    "quick-settings",
]
ControlAction = Literal[
    "status", "resume", "pause", "configure", "test_hud",
    "set_task", "start_task", "suspend_task", "end_task", "release_lease", "audit_log",
]
HandoffMode = Literal["external", "user_assist"]
ScreenshotScope = Literal["auto", "window", "screen"]
CancelMode = Literal["esc", "double_esc", "off"]
NavigateWaitUntil = Literal["load", "domcontentloaded", "none"]
CdpAction = Literal[
    "discover",
    "list_tabs",
    "new_tab",
    "activate_tab",
    "close_tab",
    "navigate",
    "query_selector",
    "click",
    "click_text",
    "fill",
    "select_option",
    "set_date",
    "snapshot_form",
    "wait_for",
    "set_files",
    "dismiss_dialog",
    "wake_tab",
    "release_wake",
    "get_text",
    "eval_js",
    "network_entries",
    "console_logs",
]
OfficeAction = Literal[
    "status",
    "list",
    "excel_list",
    "excel_read",
    "excel_write",
    "excel_format",
    "excel_save",
    "word_list",
    "word_read",
    "word_replace",
    "word_insert",
    "word_save",
    "ppt_list",
    "ppt_read",
    "ppt_write",
    "ppt_add_slide",
    "ppt_save",
]


def _python_cli_executable() -> str:
    """Resolve console python.exe even when the MCP daemon is hosted by headless pythonw.exe."""
    exe = Path(sys.executable)
    if exe.name.casefold() == "pythonw.exe":
        cli = exe.with_name("python.exe")
        if cli.is_file():
            return str(cli)
    return str(exe)


def _run_subprocess_json(cmd: list[str], timeout: float, label: str) -> dict:
    """Run a child process with tracked handle and guaranteed kill on timeout."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    with children_lock:
        active_children.add(proc)
    try:
        try:
            stdout_b, stderr_b = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
            return {
                "ok": False,
                "error": {
                    "code": "TIMEOUT",
                    "message": f"{label} timed out after {timeout}s and was terminated.",
                    "recoverable": True,
                    "recovery_action": "gui_recover",
                },
            }
    finally:
        with children_lock:
            active_children.discard(proc)

    stdout = stdout_b.decode("utf-8", errors="replace").strip()
    stderr = stderr_b.decode("utf-8", errors="replace").strip()
    if not stdout:
        return {
            "ok": False,
            "error": {
                "code": "EMPTY_OUTPUT",
                "message": stderr or f"{label} returned empty output (exit {proc.returncode}).",
                "returncode": proc.returncode,
                "recoverable": True,
            },
        }
    try:
        return json.loads(stdout)
    except ValueError:
        return {
            "ok": False,
            "error": {
                "code": "INVALID_JSON",
                "message": stdout[:400],
                "stderr": stderr[:400],
                "returncode": proc.returncode,
                "recoverable": True,
            },
        }


def _kill_tracked_children() -> int:
    killed = 0
    with children_lock:
        snapshot = list(active_children)
    for proc in snapshot:
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=2)
                killed += 1
            except Exception:
                pass
    return killed


def _restore_hwnd_focus(hwnd: int) -> bool:
    if not hwnd:
        return False
    try:
        return bool(desktop.force_focus_window(f"w-{int(hwnd)}"))
    except Exception:
        return False


gui_overlay.register_on_cancel(lambda _reason: _kill_tracked_children())
gui_overlay.register_focus_restorer(_restore_hwnd_focus)

_AUDIT_CTX = threading.local()


def _resolve_session_id(explicit: str | None = None) -> str:
    """Resolve effective session ID: explicit arg > nested batch/call context > HTTP header > 'default'."""
    if explicit is not None and str(explicit).strip():
        return gui_overlay.normalize_session_id(explicit)
    nested = getattr(_AUDIT_CTX, "session_id", None)
    if isinstance(nested, str) and nested.strip():
        return gui_overlay.normalize_session_id(nested)
    hdr_sid = _REQUEST_SESSION_ID.get()
    if isinstance(hdr_sid, str) and hdr_sid.strip():
        return gui_overlay.normalize_session_id(hdr_sid)
    return "default"


def _resolve_optional_session_id(explicit: str | None = None) -> str | None:
    """Return explicit/context/header session ID if known, else None (lets overlay pick active holder/default)."""
    if explicit is not None and str(explicit).strip():
        return gui_overlay.normalize_session_id(explicit)
    nested = getattr(_AUDIT_CTX, "session_id", None)
    if isinstance(nested, str) and nested.strip():
        return gui_overlay.normalize_session_id(nested)
    hdr_sid = _REQUEST_SESSION_ID.get()
    if isinstance(hdr_sid, str) and hdr_sid.strip():
        return gui_overlay.normalize_session_id(hdr_sid)
    return None


def _resolve_window_meta(window_id: str | None = None, app: str | None = None) -> tuple[str | None, str | None, str]:
    """Fast Win32-only lookup for (app_name, window_title, friendly_hud_caption) without shelling out."""
    app_name: str | None = None
    win_title: str | None = None
    if isinstance(window_id, str) and window_id.startswith("w-"):
        try:
            app_name = desktop.window_application({"id": window_id})
        except Exception:
            app_name = None
        try:
            win_title = desktop.window_title(window_id) or None
        except Exception:
            win_title = None
    if not app_name and isinstance(app, str) and app.strip():
        app_name = app.strip()
    hint = gui_overlay.friendly_app_label(app_name=app_name, window_title=win_title)
    return app_name, win_title, hint


def _extract_error_code(res: Any) -> str | None:
    if not isinstance(res, dict):
        return None
    if res.get("error_code"):
        return str(res["error_code"])
    err = res.get("error")
    if isinstance(err, dict) and err.get("code"):
        return str(err["code"])
    return None


def _run_guarded(
    label: str,
    fn,
    *,
    mutating: bool = True,
    show_hud: bool = True,
    suppress_focus_restore: bool = False,
    session_id: str | None = None,
    lease_wait_ms: int | None = None,
) -> dict:
    """Execute a GUI tool inside the capture-excluded HUD, Desktop Lease & Esc cancellation fence."""
    sid = _resolve_session_id(session_id)
    try:
        with gui_overlay.operation(
            label,
            mutating=mutating,
            show_hud=show_hud,
            suppress_focus_restore=suppress_focus_restore,
            session_id=sid,
            lease_wait_ms=lease_wait_ms,
        ):
            return fn()
    except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError) as exc:
        return dict(exc.payload)


def _safety_guard(
    label: str | Any,
    *,
    mutating: bool | Any = True,
    show_hud: bool | Any = None,
    suppress_focus_restore: bool | Any = False,
):
    """
    Decorator placed under @mcp.tool(...) that wraps tool execution in the
    capture-excluded HUD + Desktop Lease + Esc/mouse emergency stop fence + redacted audit log
    while preserving the exact FastMCP function signature and annotations.
    """
    def decorator(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            bound = sig.bind_partial(*args, **kwargs)
            bound.apply_defaults()
            ba = bound.arguments
            lbl = label(ba) if callable(label) else str(label)
            is_mut = bool(mutating(ba)) if callable(mutating) else bool(mutating)
            want_hud = is_mut if show_hud is None else (bool(show_hud(ba)) if callable(show_hud) else bool(show_hud))
            depth = getattr(_AUDIT_CTX, "depth", 0)
            prev_sid = getattr(_AUDIT_CTX, "session_id", None)
            sid = _resolve_session_id(ba.get("session_id"))
            lwait = ba.get("lease_wait_ms")
            wid = ba.get("window_id") or ba.get("paste_window_id")
            app_arg = ba.get("app")
            app_name, win_title, app_hint = _resolve_window_meta(wid, app_arg) if is_mut else (None, None, "")
            suppress_rf = (
                (bool(suppress_focus_restore(ba)) if callable(suppress_focus_restore) else bool(suppress_focus_restore))
                if depth == 0
                else False
            )
            t0 = time.perf_counter()
            if not is_mut:
                gui_overlay.heartbeat(session_id=sid)
            _AUDIT_CTX.depth = depth + 1
            _AUDIT_CTX.session_id = sid
            try:
                with gui_overlay.operation(
                    lbl,
                    mutating=is_mut,
                    show_hud=want_hud,
                    app_hint=app_hint or None,
                    suppress_focus_restore=suppress_rf,
                    session_id=sid,
                    lease_wait_ms=lwait,
                ):
                    if is_mut and isinstance(wid, str) and wid.startswith("w-"):
                        gui_overlay.register_task_window(wid, session_id=sid)
                    res = fn(*args, **kwargs)
                if is_mut and depth == 0:
                    ok_val = bool(res.get("ok", True)) if isinstance(res, dict) else True
                    gui_audit.record_action(
                        tool=fn.__name__,
                        session_id=sid,
                        task=gui_overlay.current_task(session_id=sid),
                        window_id=str(wid) if wid else None,
                        window_title=win_title,
                        app_name=app_name,
                        summary=gui_audit.redact_summary(fn.__name__, ba),
                        ok=ok_val,
                        error_code=None if ok_val else _extract_error_code(res),
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                return res
            except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError) as exc:
                if is_mut and depth == 0:
                    gui_audit.record_action(
                        tool=fn.__name__,
                        session_id=sid,
                        task=gui_overlay.current_task(session_id=sid),
                        window_id=str(wid) if wid else None,
                        window_title=win_title,
                        app_name=app_name,
                        summary=gui_audit.redact_summary(fn.__name__, ba),
                        ok=False,
                        error_code=str(exc.payload.get("error_code") or "USER_CANCELLED"),
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                return dict(exc.payload)
            finally:
                _AUDIT_CTX.depth = depth
                _AUDIT_CTX.session_id = prev_sid

        return wrapper

    return decorator


def _is_dacl_error(res: Any) -> bool:
    if not isinstance(res, dict) or res.get("ok"):
        return False
    err = res.get("error") or {}
    return str(err.get("code") or "").upper() == "INTERNAL" and "dacl" in str(err.get("message") or "").lower()


def _rewrite_driver_suggestions(res: Any) -> Any:
    """Translate raw agent-desktop CLI suggestions into actionable MCP tool calls."""
    if not isinstance(res, dict) or res.get("ok"):
        return res
    err = res.get("error")
    if isinstance(err, dict) and isinstance(err.get("suggestion"), str):
        sugg = err["suggestion"]
        sugg = re.sub(
            r"Run 'open-system-surface --surface ([a-z0-9-]+)'",
            r"Call gui_system(action='open_surface', surface='\1')",
            sugg,
        )
        err["suggestion"] = sugg
    return res


def _driver(*arguments, timeout: float = 30.0, retry_transient: bool = False) -> dict:
    if not AGENT_DESKTOP_EXE.is_file():
        return {
            "ok": False,
            "error": {
                "code": "MISSING_BINARY",
                "message": f"agent-desktop.exe not found at {AGENT_DESKTOP_EXE}",
                "recoverable": False,
            },
        }
    cmd = [str(AGENT_DESKTOP_EXE), *arguments]
    is_headed = "--headed" in arguments
    res = _run_subprocess_json(cmd, timeout=timeout, label=f"agent-desktop {arguments[0] if arguments else ''}")
    if _is_dacl_error(res):
        ad_home = os.environ.get("AGENT_DESKTOP_HOME")
        if ad_home and desktop.harden_private_dir_dacl(Path(ad_home)):
            res = _run_subprocess_json(cmd, timeout=timeout, label=f"agent-desktop {arguments[0] if arguments else ''}")
    if retry_transient and not res.get("ok"):
        time.sleep(0.25)
        res = _run_subprocess_json(cmd, timeout=timeout, label=f"agent-desktop {arguments[0] if arguments else ''}")
    if is_headed and isinstance(res, dict) and res.get("ok"):
        win32_input.mark_ai_input()
    return _rewrite_driver_suggestions(res)


def _helper(*arguments, timeout: float = 45.0, retry_transient: bool = False) -> dict:
    """
    Execute a gui_assist subcommand directly in-process (zero python.exe cold start
    and shares the warm persistent PowerShell worker). Falls back to subprocess only
    if invoke_inprocess is unavailable.
    """
    argv = [str(a) for a in arguments]
    if hasattr(gui_assist, "invoke_inprocess"):
        res = gui_assist.invoke_inprocess(argv)
        if retry_transient and not res.get("ok"):
            time.sleep(0.25)
            res = gui_assist.invoke_inprocess(argv)
        return res
    cmd = [_python_cli_executable(), "-X", "utf8", str(SCRIPTS / "gui_assist.py"), *argv]
    res = _run_subprocess_json(cmd, timeout=timeout, label=f"gui_assist {argv[0] if argv else ''}")
    if retry_transient and not res.get("ok"):
        time.sleep(0.25)
        res = _run_subprocess_json(cmd, timeout=timeout, label=f"gui_assist {argv[0] if argv else ''}")
    return res


def _windows(result):
    data = result.get("data") or []
    return data.get("windows", []) if isinstance(data, dict) else data


def _require_desktop():
    info = desktop.desktop_identity()
    if not info["InteractiveDesktop"]:
        desk = info.get("Desktop") or "unknown"
        if str(desk).lower().startswith("exebox-"):
            hint = "MCP process is isolated inside an exebox sandbox; switch to Streamable HTTP transport on WinSta0\\Default."
        else:
            hint = "Desktop may be locked or showing a UAC/secure prompt. Unlock Windows or dismiss UAC, then call gui_recover."
        raise ValueError(f"Interactive WinSta0\\Default required (current: {desk}). {hint}")


def _list_live_windows(app: str | None = None) -> tuple[bool, list[dict], dict | None]:
    result = _driver("list-windows", retry_transient=True)
    if not result.get("ok"):
        return False, [], result.get("error")
    targets = []
    for window in _windows(result):
        if not window.get("visible"):
            continue
        name = desktop.window_application(window)
        if not name:
            continue
        if desktop.matches_app_filter(window, name, app):
            targets.append({**window, "app": name})
    return True, targets, None


def _window(window_id: str, auto_restore: bool = False):
    _require_desktop()
    hwnd = desktop.hwnd_from_id(window_id)
    fast = desktop.inspect_window_by_id(window_id)
    if fast is not None:
        if auto_restore and (fast.get("minimized") or desktop.is_minimized(window_id)):
            gui_overlay.check_cancelled()
            restored = False
            try:
                desktop.show_window(hwnd, 9)  # SW_RESTORE
                gui_overlay.interruptible_sleep(0.18)
                restored = not desktop.is_minimized(window_id)
            except gui_overlay.UserCancelledError:
                raise
            except Exception:
                restored = False
            if not restored:
                gui_overlay.check_cancelled()
                _driver("restore", "--window-id", window_id)
                gui_overlay.interruptible_sleep(0.25)
                restored = not desktop.is_minimized(window_id)
            rc = desktop._hwnd_rect(hwnd)
            if rc is not None:
                fast["bounds"] = {"x": rc[0], "y": rc[1], "width": rc[2], "height": rc[3]}
            fast = {**fast, "minimized": not restored, "_auto_restored": bool(restored)}
        return fast

    result = _driver("list-windows", retry_transient=True)
    if not result.get("ok"):
        raise RuntimeError("Could not enumerate desktop windows. Call gui_recover to diagnose.")
    for item in _windows(result):
        if item.get("id") == window_id and item.get("visible"):
            name = desktop.window_application(item)
            if not name:
                continue
            item = {**item, "app": name}
            if auto_restore and (item.get("minimized") or desktop.is_minimized(window_id)):
                gui_overlay.check_cancelled()
                _driver("restore", "--window-id", window_id)
                gui_overlay.interruptible_sleep(0.25)
                restored = not desktop.is_minimized(window_id)
                item = {**item, "minimized": not restored, "_auto_restored": bool(restored)}
            return item
    raise ValueError(
        "Window not found. Call gui_list_windows or gui_recover(app=...) to locate a live window."
    )


def _ensure_foreground(window_id: str, *, allow_same_process_popup: bool = False) -> bool:
    """Automatically restore and focus the target window before physical input (fast Win32 path first). Returns True if auto-focused."""
    auto_focused = False
    hwnd = desktop.hwnd_from_id(window_id)
    gui_overlay.register_task_window(window_id)
    if allow_same_process_popup and desktop._is_same_process_or_owned_popup(hwnd, desktop.foreground_window()):
        return False
    if desktop.is_minimized(window_id):
        if desktop.force_focus_window(window_id):
            time.sleep(0.12)
            auto_focused = True
        else:
            _driver("restore", "--window-id", window_id)
            time.sleep(0.22)
            auto_focused = True
    fg = desktop.foreground_window()
    if fg != hwnd and not (allow_same_process_popup and desktop._is_same_process_or_owned_popup(hwnd, fg)):
        # Fast direct Win32 activation (~3ms; works cleanly even over elevated/fullscreen games or modal dialogs)
        if desktop.force_focus_window(window_id):
            time.sleep(0.06)
            auto_focused = True
    fg = desktop.foreground_window()
    if fg != hwnd and not (allow_same_process_popup and desktop._is_same_process_or_owned_popup(hwnd, fg)):
        _driver("focus-window", "--window-id", window_id)
        time.sleep(0.16)
        fg = desktop.foreground_window()
        if fg == hwnd or (allow_same_process_popup and desktop._is_same_process_or_owned_popup(hwnd, fg)):
            auto_focused = True
        elif desktop.force_focus_window(window_id):
            time.sleep(0.10)
            auto_focused = True
    desktop.require_foreground(window_id, allow_same_process_popup=allow_same_process_popup)
    return auto_focused


def _launch_app_process(
    app: str,
    args: list[str] | None = None,
    as_admin: bool = False,
) -> tuple[int | None, str, str]:
    return desktop.launch_app(app, args=args, as_admin=as_admin)


def _prune_zero_bounds(node) -> tuple[dict | None, int]:
    """Filter out hidden/zero-sized leaf ghost controls (e.g. Chrome hidden duplicate buttons)."""
    if not isinstance(node, dict):
        return node, 0
    removed = 0
    raw_children = node.get("children")
    if isinstance(raw_children, list):
        kept = []
        for child in raw_children:
            pruned, c_rem = _prune_zero_bounds(child)
            removed += c_rem
            if pruned is not None:
                kept.append(pruned)
        node["children"] = kept
    has_children = bool(node.get("children"))
    b = node.get("bounds")
    if not has_children and isinstance(b, dict):
        if float(b.get("width", 0)) <= 1.0 or float(b.get("height", 0)) <= 1.0:
            return None, removed + 1
    return node, removed


def _extract_snapshot_id(result: dict, tree: Any) -> str | None:
    if isinstance(result, dict):
        if sid := result.get("snapshot_id"):
            return str(sid)
        data = result.get("data")
        if isinstance(data, dict) and data.get("snapshot_id"):
            return str(data["snapshot_id"])
    # Fallback: parse from first @<sid>:eN ref encountered
    stack = [tree]
    while stack:
        cur = stack.pop()
        if isinstance(cur, list):
            stack.extend(cur[:20])
        elif isinstance(cur, dict):
            ref = cur.get("ref_id")
            if isinstance(ref, str) and ":" in ref:
                return ref.split(":", 1)[0].lstrip("@")
            for k in ("children", "matches", "elements", "nodes", "items"):
                if k in cur and cur[k]:
                    stack.append(cur[k])
    return None


def _record_refs(
    result,
    scope_key: str,
    pid: int | None,
    tree,
    replace_scope: bool = False,
    window_id: str | None = None,
):
    """
    Cache refs in a per-scope snapshot LRU (up to MAX_SNAPSHOTS_PER_SCOPE snapshots per window)
    so consecutive gui_find / gui_snapshot / gui_annotate calls never overwrite each other.
    """
    with refs_lock:
        now = time.monotonic()
        # Prune expired refs or refs from a restarted process under the same scope
        for ref, meta in list(observed_refs.items()):
            if meta["expires"] < now:
                del observed_refs[ref]
            elif meta["scope_key"] == scope_key and pid is not None and meta["pid"] is not None and meta["pid"] != pid:
                del observed_refs[ref]
            elif replace_scope and meta["scope_key"] == scope_key:
                del observed_refs[ref]

        if not result.get("ok"):
            return

        snap_id = _extract_snapshot_id(result, tree) or f"s_{int(now * 1000)}"
        ring = scope_snapshots.setdefault(scope_key, deque())
        if snap_id in ring:
            ring.remove(snap_id)
        ring.append(snap_id)
        while len(ring) > MAX_SNAPSHOTS_PER_SCOPE:
            evicted_sid = ring.popleft()
            for ref, meta in list(observed_refs.items()):
                if meta["scope_key"] == scope_key and meta["snapshot_id"] == evicted_sid:
                    del observed_refs[ref]

        resolved_wid = window_id or (scope_key if scope_key.startswith("w-") else None)

        def walk(node):
            if isinstance(node, list):
                for child in node:
                    walk(child)
            elif isinstance(node, dict):
                name = str(node.get("name") or node.get("title") or "")
                role = str(node.get("role") or "")
                raw_nid = node.get("native_id") or node.get("automation_id")
                if isinstance(raw_nid, dict):
                    nid = str(raw_nid.get("value") or "") or None
                elif isinstance(raw_nid, str) and raw_nid:
                    nid = raw_nid
                else:
                    nid = None
                if ref := node.get("ref_id"):
                    ref_sid = ref.split(":", 1)[0].lstrip("@") if ":" in ref else snap_id
                    observed_refs[ref] = {
                        "scope_key": scope_key,
                        "pid": pid,
                        "expires": now + REF_TTL_SECONDS,
                        "name": name,
                        "role": role,
                        "native_id": nid,
                        "snapshot_id": ref_sid,
                        "window_id": resolved_wid,
                    }
                for key in ("children", "match", "matches", "elements", "nodes", "items"):
                    if key in node:
                        walk(node.get(key))

        walk(tree)
        while len(observed_refs) > 8192:
            observed_refs.pop(next(iter(observed_refs)))


def _require_ref(ref: str, window: dict | None = None) -> dict[str, Any]:
    with refs_lock:
        entry = observed_refs.get(ref)
        if entry is None or entry["expires"] < time.monotonic():
            raise ValueError(
                "Stale or unknown ref. Call gui_find, gui_snapshot, or gui_annotate (or gui_recover) to refresh refs."
            )
        if window is not None and entry["pid"] is not None:
            if entry["scope_key"] != window["id"] or entry["pid"] != window["pid"]:
                raise ValueError(
                    "Ref belongs to a different window or expired process. Call gui_find or gui_snapshot on this window."
                )
        return dict(entry)


def _call_ref_driver(ref: str, window: dict | None, build_cmd, retry_transient: bool = False) -> dict:
    """
    Execute an agent-desktop ref command. If agent-desktop evicted an older snapshot from its own
    cache (REF_NOT_FOUND / STALE_REF) while our LRU still has locator metadata (native_id / role+name),
    transparently re-locate via `find --exact` and retry once.
    """
    meta = _require_ref(ref, window)
    res = _driver(*build_cmd(ref), retry_transient=retry_transient)
    err_code = (res.get("error") or {}).get("code") if isinstance(res, dict) else None
    if not res.get("ok") and err_code in ("REF_NOT_FOUND", "STALE_REF"):
        wid = (window["id"] if window else None) or meta.get("window_id")
        nid = meta.get("native_id")
        role = meta.get("role")
        name = meta.get("name")
        if wid and (nid or (role and name)):
            find_cmd = ["find", "--window-id", wid, "--timeout-ms", "10000"]
            if nid:
                find_cmd += ["--native-id", nid]
            else:
                find_cmd += ["--role", role, "--name", name, "--exact"]
            found = _driver(*find_cmd, timeout=18.0)
            matches = (found.get("data") or {}).get("matches") or [] if found.get("ok") else []
            live_refs = [m for m in matches if m.get("ref_id")]
            if len(live_refs) == 1:
                new_ref = live_refs[0]["ref_id"]
                _record_refs(found, wid, window["pid"] if window else meta.get("pid"), found.get("data"), window_id=wid)
                res = _driver(*build_cmd(new_ref), retry_transient=retry_transient)
                if isinstance(res, dict):
                    res["ref_auto_refreshed"] = {"from": ref, "to": new_ref}
    return res


def _point_click(
    window_id: str | None,
    x: int,
    y: int,
    button: Button,
    count: int,
    *,
    ensure_active: bool = True,
):
    if count not in (1, 2, 3):
        raise ValueError("Click count must be 1, 2, or 3.")
    gui_overlay.check_cancelled()
    activated_wid: str | None = None
    if window_id is not None:
        _ensure_foreground(window_id)
        desktop.require_point(window_id, x, y, allow_same_process_popup=True)
    else:
        excl = gui_overlay.own_overlay_hwnds()
        if ensure_active:
            act_info = desktop.activate_window_under_point(int(x), int(y), exclude_hwnds=excl)
            if act_info.get("window_id"):
                gui_overlay.register_task_window(act_info["window_id"])
            if act_info.get("activated"):
                activated_wid = act_info.get("window_id")
                gui_overlay.interruptible_sleep(0.06)
        else:
            wid_pt = desktop.top_window_id_at_point(int(x), int(y), exclude_hwnds=excl)
            if wid_pt:
                gui_overlay.register_task_window(wid_pt)
    if gui_overlay.is_smooth_cursor():
        win32_input.mouse_glide_to(
            int(x), int(y), duration_ms=200, settle_ms=200, cancel_check=gui_overlay.check_cancelled
        )
    gui_overlay.show_click_ripple(int(x), int(y), button=button)
    res = _driver("--headed", "mouse-click", f"--xy={x},{y}", "--button", button, "--count", str(count))
    if activated_wid and isinstance(res, dict):
        res["activated_window_id"] = activated_wid
    return res


@mcp.tool(annotations=READ)
def gui_doctor() -> dict:
    """Report the server's desktop, elevation status, transport, driver version, DPI, OCR, UIA snapshot, and safety HUD health."""
    with _NO_LOCK:
        info = desktop.desktop_identity()
        health = _helper("doctor", retry_transient=True)
        listing = _driver("list-windows", retry_transient=True)
        snap_probe = _driver(
            "snapshot", "--surface", "focused", "--max-depth", "1", "--timeout-ms", "3000",
            timeout=10.0,
        )
        snap_ok = bool(snap_probe.get("ok"))
        displays = health.get("displays") or []
        info.update(
            Transport=CURRENT_TRANSPORT,
            PID=os.getpid(),
            StateDir=os.environ.get("AGENT_DESKTOP_HOME"),
            AgentDesktopVersion=health.get("agent_desktop_version"),
            Displays=[{**monitor, "dpi": round(96 * monitor.get("scale", 1))} for monitor in displays],
            OCRLanguages=health.get("ocr_languages") or [],
            PowerShellWorker=ps_worker.status(),
            OfficeWorker=ps_worker.office_status(),
            OfficeSuites=win_office.installed_office_suites(),
            BrowserExtension=browser_ext_bridge.quick_status(),
            SafetyOverlay=gui_overlay.status(),
            AuditLogPath=str(gui_audit.audit_log_path()),
            ListWindowsOK=bool(listing.get("ok")),
            SnapshotOK=snap_ok,
            WindowCount=len(_windows(listing)),
            Passed=bool(info["InteractiveDesktop"] and health.get("ok") and _windows(listing) and snap_ok),
        )
        if not listing.get("ok"):
            info["ListWindowsError"] = listing.get("error")
        if not snap_ok:
            info["SnapshotError"] = snap_probe.get("error")
        if not health.get("ok"):
            info["DoctorError"] = health.get("error", "Driver health check failed.")
        return info


@mcp.tool(annotations=WRITE)
def gui_control(
    action: ControlAction = "status",
    task: str | None = None,
    handoff_mode: HandoffMode = "external",
    session_id: str | None = None,
    lease_wait_ms: int | None = None,
    lease_ttl_s: float | None = None,
    hud_enabled: bool | None = None,
    border_enabled: bool | None = None,
    click_ripple: bool | None = None,
    smooth_cursor: bool | None = None,
    restore_focus: bool | None = None,
    cancel_mode: CancelMode | None = None,
    mouse_override: bool | None = None,
    mouse_override_px: int | None = None,
    idle_hide_ms: int | None = None,
    session_watchdog_s: float | None = None,
    orphan_listener_timeout_s: float | None = None,
    cancel_window_s: float | None = None,
    resume_cooldown_s: float | None = None,
    settle_ms: int = 0,
    label: str | None = None,
    duration_ms: int = 1600,
    x: int | None = None,
    y: int | None = None,
    limit: int = 30,
) -> dict:
    """
    Inspect, configure, pause, resume, manage multi-session Desktop Lease & continuous task sessions,
    inspect redacted audit logs, or preview the Safety HUD:
    - action='status': report pause/cancel state, Desktop Lease holder/queue, per-session dual-slot archives, HUD visibility, capture exclusion, and persisted preferences.
    - action='start_task': start (or resume from suspended gap) a continuous multi-turn desktop session (`task="..."`, optional `session_id`, `lease_wait_ms`) with exclusive Desktop Lease & per-session dual-slot origin tracking.
    - action='suspend_task': yield the desktop cleanly during long external waits (installers, games, builds) or user handoff (`handoff_mode='external'|'user_assist'`);
      immediately releases the Desktop Lease so other sessions can work, hides HUD, unhooks Esc, preserves this session's dual-slot archive, and tracks real user window switches during the gap.
    - action='end_task': finish this session's big task immediately, smoothly fading out the HUD (~350ms), releasing its Desktop Lease, and restoring focus once to `current_origin`
      (handing off cleanly without flicker if another session is queued; pass `restore_focus=False` to stay, optional `settle_ms`).
    - action='release_lease': release this session's Desktop Lease immediately without dropping suspended archives.
    - action='set_task': update (or clear when `task=""`) the calm macro task title on the HUD pill.
    - action='resume': resume desktop control immediately (enforces short anti-auto-resume cooldown right after Esc).
    - action='pause': disable AI desktop control persistently until re-enabled via tray menu, gui_control(action='resume'), or Ctrl+Alt+R.
    - action='configure': live-update & persist `hud_enabled`, `border_enabled`, `click_ripple`, `smooth_cursor` (default True),
      `restore_focus` (default True), `cancel_mode` ('esc'|'double_esc'|'off'), `mouse_override`, `mouse_override_px` (60–1000),
      `idle_hide_ms`, `session_watchdog_s` (default 30.0s), `orphan_listener_timeout_s` (default 1800.0s), `cancel_window_s`,
      `resume_cooldown_s`, `lease_wait_ms` (default 4000ms), and `lease_ttl_s` (default 35.0s).
    - action='audit_log': read the most recent `limit` (1–200) privacy-redacted action audit entries from `<state_dir>/audit.jsonl`.
    - action='test_hud': preview the capture-excluded status pill, screen border, and optional click ripple at (x, y).
    """
    opt_sid = _resolve_optional_session_id(session_id)
    if action == "status":
        return gui_overlay.status(session_id=opt_sid)
    if action == "set_task":
        return gui_overlay.set_task(task, session_id=opt_sid)
    if action == "start_task":
        try:
            return gui_overlay.start_task(
                task=task,
                handoff_mode=handoff_mode,
                session_id=_resolve_session_id(session_id),
                lease_wait_ms=lease_wait_ms,
            )
        except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError) as exc:
            return dict(exc.payload)
    if action == "suspend_task":
        return gui_overlay.suspend_task(task=task, handoff_mode=handoff_mode, session_id=opt_sid)
    if action == "end_task":
        _best_effort_release_browser_wake()
        return gui_overlay.end_task(restore_focus=restore_focus, settle_ms=settle_ms, session_id=opt_sid)
    if action == "release_lease":
        return gui_overlay.release_lease(session_id=opt_sid)
    if action == "audit_log":
        return gui_audit.read_recent(limit=limit)
    if action == "resume":
        return gui_overlay.resume()
    if action == "pause":
        return gui_overlay.trigger_cancel("manual_pause", release_inputs=True)
    if action == "configure":
        return gui_overlay.configure(
            hud_enabled=hud_enabled,
            border_enabled=border_enabled,
            click_ripple=click_ripple,
            smooth_cursor=smooth_cursor,
            restore_focus=restore_focus,
            cancel_mode=cancel_mode,
            mouse_override=mouse_override,
            mouse_override_px=mouse_override_px,
            idle_hide_ms=idle_hide_ms,
            session_watchdog_s=session_watchdog_s,
            orphan_listener_timeout_s=orphan_listener_timeout_s,
            cancel_window_s=cancel_window_s,
            resume_cooldown_s=resume_cooldown_s,
            lease_wait_ms=lease_wait_ms,
            lease_ttl_s=lease_ttl_s,
        )
    if action == "test_hud":
        ripple_xy = (int(x), int(y)) if (x is not None and y is not None) else None
        return gui_overlay.preview_hud(label=label, duration_ms=duration_ms, ripple_xy=ripple_xy)
    raise ValueError(f"Unsupported gui_control action: {action}")


@mcp.tool(annotations=WRITE)
def gui_recover(
    window_id: str | None = None,
    app: str | None = None,
    relaunch: bool = False,
    reload_scope: bool = True,
) -> dict:
    """
    Self-heal the GUI pipeline when operations fail: kills stuck child helpers,
    clears stale refs, optionally hot-reloads desktop_scope, diagnoses lock/UAC/sandbox
    state, restores/focuses the target window, or relaunches a closed app.
    """
    with lock:
        actions: list[str] = []

        killed = _kill_tracked_children()
        if killed:
            actions.append(f"killed_{killed}_stuck_helpers")

        try:
            if ps_worker.reset():
                actions.append("recycled_ps_worker")
        except Exception as exc:
            actions.append(f"recycle_ps_worker_failed:{exc}")

        try:
            cleaned_tmp = gui_assist.cleanup_temp_files(max_age_seconds=60)
            if cleaned_tmp:
                actions.append(f"cleaned_{cleaned_tmp}_temp_files")
        except Exception as exc:
            actions.append(f"cleanup_temp_failed:{exc}")

        with refs_lock:
            cleared = len(observed_refs)
            observed_refs.clear()
            scope_snapshots.clear()
        if cleared:
            actions.append(f"cleared_{cleared}_cached_refs")

        if reload_scope:
            try:
                importlib.reload(ps_worker)
                actions.append("reloaded_ps_worker")
            except Exception as exc:
                actions.append(f"reload_ps_worker_failed:{exc}")
            try:
                importlib.reload(desktop)
                os.environ["AGENT_DESKTOP_HOME"] = str(desktop.agent_desktop_state_dir(PLUGIN_ROOT))
                actions.append("reloaded_desktop_scope")
            except Exception as exc:
                actions.append(f"reload_desktop_scope_failed:{exc}")
            try:
                importlib.reload(gui_assist)
                actions.append("reloaded_gui_assist")
            except Exception as exc:
                actions.append(f"reload_gui_assist_failed:{exc}")
            try:
                importlib.reload(win32_input)
                actions.append("reloaded_win32_input")
            except Exception as exc:
                actions.append(f"reload_win32_input_failed:{exc}")
            try:
                importlib.reload(vision_tools)
                actions.append("reloaded_vision_tools")
            except Exception as exc:
                actions.append(f"reload_vision_tools_failed:{exc}")
            try:
                importlib.reload(win_system)
                actions.append("reloaded_win_system")
            except Exception as exc:
                actions.append(f"reload_win_system_failed:{exc}")
            try:
                importlib.reload(win_office)
                actions.append("reloaded_win_office")
            except Exception as exc:
                actions.append(f"reload_win_office_failed:{exc}")
            try:
                importlib.reload(cdp_bridge)
                actions.append("reloaded_cdp_bridge")
            except Exception as exc:
                actions.append(f"reload_cdp_bridge_failed:{exc}")
            try:
                importlib.reload(browser_ext_bridge)
                actions.append("reloaded_browser_ext_bridge")
            except Exception as exc:
                actions.append(f"reload_browser_ext_bridge_failed:{exc}")
            try:
                importlib.reload(gui_audit)
                actions.append("reloaded_gui_audit")
            except Exception as exc:
                actions.append(f"reload_gui_audit_failed:{exc}")
            try:
                importlib.reload(gui_script_engine)
                actions.append("reloaded_gui_script")
            except Exception as exc:
                actions.append(f"reload_gui_script_failed:{exc}")
            try:
                was_paused = gui_overlay.is_paused()
                prev_reason = gui_overlay.status().get("pause_reason")
                saved_session = (
                    gui_overlay.export_session_state()
                    if hasattr(gui_overlay, "export_session_state")
                    else None
                )
                gui_overlay.shutdown()
                importlib.reload(gui_overlay)
                gui_overlay.register_on_cancel(lambda _reason: _kill_tracked_children())
                gui_overlay.register_focus_restorer(_restore_hwnd_focus)
                if was_paused:
                    gui_overlay.trigger_cancel(prev_reason or "esc", release_inputs=False)
                elif saved_session and hasattr(gui_overlay, "import_session_state"):
                    if gui_overlay.import_session_state(saved_session):
                        actions.append("preserved_focus_session")
                actions.append("reloaded_gui_overlay")
            except Exception as exc:
                actions.append(f"reload_gui_overlay_failed:{exc}")

        try:
            state_dir = desktop.agent_desktop_state_dir(PLUGIN_ROOT)
            os.environ["AGENT_DESKTOP_HOME"] = str(state_dir)
            if desktop.harden_private_dir_dacl(state_dir):
                actions.append("hardened_state_dir_dacl")
        except Exception as exc:
            actions.append(f"harden_state_dir_failed:{exc}")

        missing = []
        if not AGENT_DESKTOP_EXE.is_file():
            missing.append(str(AGENT_DESKTOP_EXE))
        if not WIN_OCR_PS1.is_file():
            missing.append(str(WIN_OCR_PS1))
        if not WIN_UIA_TEXT_PS1.is_file():
            missing.append(str(WIN_UIA_TEXT_PS1))
        if missing:
            return {
                "ok": False,
                "status": "blocked",
                "diagnosis": "missing_driver",
                "missing_files": missing,
                "actions_taken": actions,
                "user_action_required": True,
                "next_step": "Restore missing plugin files (check Windows Defender quarantine if agent-desktop.exe disappeared).",
            }

        desk = desktop.desktop_identity()
        if not desk["InteractiveDesktop"]:
            desk_name = str(desk.get("Desktop") or "")
            if desk_name.lower().startswith("exebox-"):
                return {
                    "ok": False,
                    "status": "blocked",
                    "diagnosis": "sandbox_isolated",
                    "desktop": desk,
                    "actions_taken": actions,
                    "user_action_required": True,
                    "next_step": (
                        "MCP server is running inside an exebox sandbox. Start mcp_server.py "
                        "--transport streamable-http --host 127.0.0.1 --port 18765 from WinSta0\\Default "
                        "and point mcp_config.json to http://127.0.0.1:18765/mcp."
                    ),
                }
            return {
                "ok": False,
                "status": "blocked",
                "diagnosis": "locked_or_secure_desktop",
                "desktop": desk,
                "actions_taken": actions,
                "user_action_required": True,
                "next_step": "Windows desktop appears locked or showing a UAC prompt. Unlock/dismiss it, then call gui_recover again.",
            }

        health = _helper("doctor", retry_transient=True)
        list_ok, live_wins, list_err = _list_live_windows(app=app)
        snap_probe = _driver(
            "snapshot", "--surface", "focused", "--max-depth", "1", "--timeout-ms", "3000",
            timeout=10.0,
        )
        if not health.get("ok") or not list_ok or not snap_probe.get("ok"):
            return {
                "ok": False,
                "status": "blocked",
                "diagnosis": "driver_enumeration_failed" if (not health.get("ok") or not list_ok) else "snapshot_driver_failed",
                "desktop": desk,
                "doctor": health,
                "list_error": list_err,
                "snapshot_error": None if snap_probe.get("ok") else snap_probe.get("error"),
                "actions_taken": actions,
                "user_action_required": False,
                "next_step": (
                    "If retrying gui_recover still fails, restart Scheduled Task AntigravityWindowsGuiMcp "
                    "(Start-ScheduledTask -TaskName AntigravityWindowsGuiMcp) and refresh windows-gui_desktop."
                    if CURRENT_TRANSPORT == "streamable-http"
                    else "If retrying gui_recover still fails, restart windows-gui_desktop in Antigravity MCP Servers."
                ),
            }

        target_window = None
        if window_id:
            all_ok, all_live, _ = _list_live_windows(app=None)
            match = next((w for w in all_live if w.get("id") == window_id), None) if all_ok else None
            if match:
                if match.get("minimized") or desktop.is_minimized(window_id):
                    if not desktop.force_focus_window(window_id):
                        _driver("restore", "--window-id", window_id)
                        time.sleep(0.25)
                    actions.append(f"restored_{window_id}")
                if desktop.foreground_window() != desktop.hwnd_from_id(window_id):
                    if desktop.force_focus_window(window_id):
                        actions.append(f"force_focused_{window_id}")
                    else:
                        _driver("focus-window", "--window-id", window_id)
                        time.sleep(0.18)
                        if desktop.foreground_window() != desktop.hwnd_from_id(window_id) and desktop.force_focus_window(window_id):
                            actions.append(f"force_focused_{window_id}")
                        else:
                            actions.append(f"focused_{window_id}")
                else:
                    actions.append(f"focused_{window_id}")
                _, refreshed, _ = _list_live_windows(app=None)
                target_window = next((w for w in refreshed if w.get("id") == window_id), match)
            else:
                actions.append(f"window_not_found_{window_id}")

        if target_window is None and app is not None:
            if live_wins:
                target_window = live_wins[0]
                wid = target_window["id"]
                if target_window.get("minimized") or desktop.is_minimized(wid):
                    _driver("restore", "--window-id", wid)
                    time.sleep(0.25)
                    actions.append(f"restored_{wid}")
                    _, refreshed, _ = _list_live_windows(app=app)
                    target_window = next((w for w in refreshed if w.get("id") == wid), target_window)
            elif relaunch:
                _, before_all_r, _ = _list_live_windows(app=None)
                before_all_r_ids = {w["id"] for w in before_all_r}
                r_pid, resolved_target, launch_mode = _launch_app_process(app)
                actions.append(f"relaunched_{app}({launch_mode})")
                r_desc_pids: set[int] = {int(r_pid)} if r_pid else set()
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    time.sleep(0.35)
                    _, after_all_r, _ = _list_live_windows(app=None)
                    found = [w for w in after_all_r if desktop.matches_app_filter(w, str(w.get("app") or ""), app)]
                    if found:
                        target_window = found[0]
                        live_wins = found
                        break
                    if r_pid is not None:
                        r_desc_pids.update(desktop.descendant_pids(r_pid))
                        pid_hits = [
                            w for w in after_all_r
                            if w["id"] not in before_all_r_ids and int(w.get("pid") or 0) in r_desc_pids
                        ]
                        if pid_hits:
                            target_window = pid_hits[0]
                            live_wins = pid_hits
                            break

        return {
            "ok": True,
            "status": "recovered",
            "diagnosis": "healthy",
            "transport": CURRENT_TRANSPORT,
            "is_elevated": desk.get("IsElevated", False),
            "actions_taken": actions,
            "desktop": desk,
            "agent_desktop_version": health.get("agent_desktop_version"),
            "ocr_languages": health.get("ocr_languages") or [],
            "ps_worker": ps_worker.status(),
            "window": target_window,
            "windows": live_wins,
            "next_step": (
                f"Call gui_snapshot(window_id='{target_window['id']}') to obtain fresh refs."
                if target_window
                else "GUI pipeline is healthy. Call gui_list_windows to pick a window."
            ),
        }


def _build_global_context(
    targets: list[dict],
    *,
    include_cdp: bool = True,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Assemble a fast, compact global desktop state overview in one call."""
    fg_window: dict[str, Any] | None = None
    try:
        raw_fg = desktop.foreground_window()
        fg_h = desktop.normalize_top_level_hwnd(raw_fg, exclude_hwnds=gui_overlay.own_overlay_hwnds()) or raw_fg
        if fg_h:
            fg_wid = f"w-{int(fg_h)}"
            hit = next((w for w in targets if w.get("id") == fg_wid), None)
            if hit is not None:
                fg_window = {
                    "window_id": fg_wid,
                    "app": hit.get("app"),
                    "title": hit.get("title"),
                    "pid": hit.get("pid"),
                    "minimized": bool(hit.get("minimized", False)),
                }
            else:
                prof = desktop.capture_window_profile(int(fg_h), source="foreground", exclude_hwnds=gui_overlay.own_overlay_hwnds())
                if prof:
                    fg_window = {
                        "window_id": prof.get("window_id") or fg_wid,
                        "app": prof.get("app_name") or None,
                        "title": prof.get("title") or None,
                        "pid": prof.get("pid") or None,
                        "minimized": False,
                    }
    except Exception:
        fg_window = None

    try:
        desk = desktop.desktop_identity()
        desk_summary = {
            "is_elevated": bool(desk.get("IsElevated", False)),
            "interactive": bool(desk.get("InteractiveDesktop", False)),
            "transport": CURRENT_TRANSPORT,
        }
    except Exception:
        desk_summary = {"is_elevated": False, "interactive": True, "transport": CURRENT_TRANSPORT}

    ov = gui_overlay.status(session_id=session_id)
    # Compact session status (keep full overlay config in gui_control(action='status'))
    session_summary: dict[str, Any] = {
        "session_id": ov.get("session_id"),
        "paused": bool(ov.get("paused")),
        "session_active": bool(ov.get("session_active")),
    }
    if ov.get("task"):
        session_summary["task"] = ov.get("task")
    if ov.get("pause_reason"):
        session_summary["pause_reason"] = ov.get("pause_reason")
    if ov.get("big_task_active"):
        session_summary["big_task_active"] = True
    if ov.get("task_suspended"):
        session_summary["task_suspended"] = True
        session_summary["handoff_mode"] = ov.get("handoff_mode")

    raw_lease = ov.get("lease") or {}
    lease_summary: dict[str, Any] = {"available": bool(raw_lease.get("available", True))}
    if not lease_summary["available"]:
        lease_summary["holder_session_id"] = raw_lease.get("holder_session_id")
        if raw_lease.get("holder_task"):
            lease_summary["holder_task"] = raw_lease.get("holder_task")
    if int(raw_lease.get("queue_length") or 0) > 0:
        lease_summary["queue_length"] = int(raw_lease["queue_length"])

    channels: dict[str, Any] = {}
    ext_st: dict[str, Any] = {"connected": False, "browser": None, "extension_version": None, "tab_count": 0, "tabs": []}
    try:
        ext_st = browser_ext_bridge.quick_status()
    except Exception:
        pass
    # Omit duplicate tab array from browser_extension; keep single compact tab list under browser_cdp
    channels["browser_extension"] = {
        "connected": bool(ext_st.get("connected")),
        "browser": ext_st.get("browser"),
        "extension_version": ext_st.get("extension_version"),
        "tab_count": int(ext_st.get("tab_count") or 0),
    }

    if include_cdp:
        if ext_st.get("connected"):
            channels["browser_cdp"] = {
                "available": True,
                "bridge": "extension",
                "port": None,
                "tab_count": int(ext_st.get("tab_count") or 0),
                "tabs": list(ext_st.get("tabs") or [])[:20],
            }
        else:
            try:
                cdp_res = cdp_bridge.discover(timeout=0.08, fast_probe=True)
                if cdp_res.get("ok"):
                    raw_tabs = cdp_res.get("tabs") or []
                    compact_tabs = []
                    for t in raw_tabs[:20]:
                        raw_u = str(t.get("url") or "")
                        clean_u, u_trunc = browser_ext_bridge.compact_tab_url(raw_u, max_len=120)
                        t_entry: dict[str, Any] = {
                            "id": t.get("id"),
                            "title": str(t.get("title") or "")[:60],
                            "url": clean_u,
                        }
                        if u_trunc and len(raw_u) > 120:
                            t_entry["url_truncated"] = True
                        compact_tabs.append(t_entry)
                    channels["browser_cdp"] = {
                        "available": True,
                        "bridge": "cdp",
                        "port": cdp_res.get("port"),
                        "tab_count": len(raw_tabs),
                        "tabs": compact_tabs,
                    }
                else:
                    channels["browser_cdp"] = {"available": False, "port": None, "tab_count": 0, "tabs": []}
            except Exception:
                channels["browser_cdp"] = {"available": False, "port": None, "tab_count": 0, "tabs": []}

    try:
        channels["office"] = win_office.quick_overview(targets)
    except Exception:
        channels["office"] = {"available": False, "running": False, "excel": [], "word": [], "powerpoint": []}

    out_ctx: dict[str, Any] = {
        "foreground_window": fg_window,
        "window_count": len(targets),
        "desktop": desk_summary,
        "lease": lease_summary,
        "session": session_summary,
        "channels": channels,
    }
    active_sessions = ov.get("sessions") or []
    if active_sessions:
        out_ctx["sessions"] = active_sessions
    return out_ctx


@mcp.tool(annotations=READ)
def gui_list_windows(
    app: str | None = None,
    include_context: bool = True,
    include_cdp: bool = True,
    session_id: str | None = None,
) -> dict:
    """
    List live visible Windows desktop windows (optional case-insensitive app/title filter)
    and, when `include_context=True` (default), return a 1-call global desktop state overview:
    active foreground window, elevation/transport summary, Desktop Lease holder & wait queue,
    per-session dual-slot focus return state, fast-probed browser CDP tabs (<=80ms when closed),
    and native Office COM status (`channels.office`, <1ms when no Office window is open; lists
    live open Excel/Word/PowerPoint docs when open).
    Runs concurrently without blocking behind active mutating sessions.
    """
    opt_sid = _resolve_optional_session_id(session_id)
    gui_overlay.heartbeat(session_id=opt_sid)
    _require_desktop()
    ok, all_targets, err = _list_live_windows(app=None)
    if not ok:
        return {"ok": False, "error": err, "recovery_hint": "Call gui_recover to diagnose and recover."}
    targets = (
        [w for w in all_targets if desktop.matches_app_filter(w, str(w.get("app") or ""), app)]
        if app
        else all_targets
    )
    out: dict[str, Any] = {"ok": True, "windows": targets}
    if include_context:
        out.update(_build_global_context(all_targets, include_cdp=include_cdp, session_id=opt_sid))
    return out


@mcp.tool(annotations=WRITE)
@_safety_guard(
    lambda a: f"窗口 {a.get('action') or ''}".strip(),
    suppress_focus_restore=lambda a: str(a.get("action") or "") in ("launch", "focus"),
)
def gui_window_action(
    action: WindowAction,
    window_id: str | None = None,
    app: str | None = None,
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
    url: str | None = None,
    args: list[str] | None = None,
    as_admin: bool = False,
    wait_ms: int = 8000,
    monitor_index: int | None = None,
    topmost: bool = True,
    session_id: str | None = None,
    lease_wait_ms: int | None = None,
) -> dict:
    """
    Launch any installed app (resolves EN/ZH names, Windows Registry App Paths, Start Menu .lnk shortcuts,
    Microsoft Store / UWP apps via shell:AppsFolder, and URIs like ms-settings:display; launches normal
    apps at standard Medium Integrity unless `as_admin=True`), or manage an existing window:
    focus/restore/minimize/maximize/move/resize/close/snap_left/snap_right/center/move_to_monitor/set_topmost.
    """
    with _NO_LOCK:
        _require_desktop()
        if action == "launch":
            if app is None or window_id is not None:
                raise ValueError("Specify an app name/path/URL and no window_id when launching.")
            if not 500 <= wait_ms <= 30000:
                raise ValueError("wait_ms must be between 500 and 30000.")
            raw_launch_args = list(args or [])
            launch_args: list[str] = []
            for a in raw_launch_args:
                if str(a).strip().lower() == "--no-occlusion":
                    for flag in _CHROMIUM_NO_OCCLUSION_ARGS:
                        if flag not in launch_args:
                            launch_args.append(flag)
                else:
                    launch_args.append(a)
            if url:
                launch_args.append(url)
            _, before_all, _ = _list_live_windows(app=None)
            before = [w for w in before_all if desktop.matches_app_filter(w, str(w.get("app") or ""), app)]
            before_ids = {w["id"] for w in before}
            before_all_ids = {w["id"] for w in before_all}
            try:
                pid, resolved_target, launch_mode = _launch_app_process(app, args=launch_args, as_admin=as_admin)
            except desktop.BrowserProfileLaunchBlocked as exc:
                return {
                    "ok": False, "app": app, "window": None, "window_id": None,
                    "error_code": "BROWSER_PROFILE_LAUNCH_BLOCKED", "error": str(exc),
                    "do_not_retry": True,
                }
            except FileNotFoundError as exc:
                return {
                    "ok": False,
                    "app": app,
                    "error": str(exc),
                    "window": None,
                    "window_id": None,
                }

            is_uri_or_uwp = desktop.is_uri_scheme(str(resolved_target)) or launch_mode in ("shell_medium_uri", "startfile", "shell_folder")
            resolved_stem = ""
            if resolved_target and not is_uri_or_uwp:
                try:
                    resolved_stem = Path(str(resolved_target)).stem.casefold()
                except Exception:
                    resolved_stem = ""
            desc_pids: set[int] = {int(pid)} if pid else set()
            extended_once = False
            discovered = None
            deadline = time.monotonic() + (wait_ms / 1000.0)
            reuse_existing_deadline = time.monotonic() + 1.2 if (before_ids and (url or launch_args)) else None
            while True:
                time.sleep(0.3)
                _, after_all, _ = _list_live_windows(app=None)
                after = [w for w in after_all if desktop.matches_app_filter(w, str(w.get("app") or ""), app)]
                new_wins = [w for w in after if w["id"] not in before_ids]
                if new_wins:
                    discovered = new_wins[0]
                    break
                if after and not before_ids:
                    discovered = after[0]
                    break

                # Track descendant process tree (handles PyInstaller/onefile/launcher bootstrappers)
                if pid is not None:
                    cur_desc = desktop.descendant_pids(pid)
                    desc_pids.update(cur_desc)
                if is_uri_or_uwp or pid is None or desc_pids or resolved_stem:
                    new_any = [w for w in after_all if w["id"] not in before_all_ids]
                    if new_any:
                        if desc_pids:
                            pid_hits = [w for w in new_any if int(w.get("pid") or 0) in desc_pids]
                            if pid_hits:
                                focused_hits = [w for w in pid_hits if w.get("is_focused")]
                                discovered = focused_hits[0] if focused_hits else pid_hits[0]
                                break
                        if resolved_stem and len(resolved_stem) >= 3:
                            stem_hits = [
                                w for w in new_any
                                if resolved_stem in str(w.get("app") or "").casefold()
                                or resolved_stem in str(w.get("title") or "").casefold()
                            ]
                            if stem_hits:
                                focused_hits = [w for w in stem_hits if w.get("is_focused")]
                                discovered = focused_hits[0] if focused_hits else stem_hits[0]
                                break
                        if is_uri_or_uwp or pid is None:
                            focused_new = [w for w in new_any if w.get("is_focused")]
                            discovered = focused_new[0] if focused_new else new_any[0]
                            break

                if reuse_existing_deadline and time.monotonic() >= reuse_existing_deadline and after:
                    discovered = after[0]
                    break

                if time.monotonic() >= deadline:
                    # Cold-start patience: if a launcher/bootstrapper spawned live child processes, grant one +4s extension
                    if not extended_once and pid is not None:
                        live_desc = desktop.descendant_pids(pid)
                        desc_pids.update(live_desc)
                        if len(live_desc - {int(pid)}) > 0:
                            extended_once = True
                            deadline = time.monotonic() + 4.0
                            continue
                    break

            if discovered is None and before:
                discovered = before[0]
            if pid is not None:
                gui_overlay.register_task_window(None, pid=pid)
            for cpid in desc_pids:
                gui_overlay.register_task_window(None, pid=cpid)
            if discovered and discovered.get("id"):
                gui_overlay.register_task_window(discovered["id"], pid=discovered.get("pid"))
            out_launch: dict[str, Any] = {
                "ok": True,
                "app": app,
                "resolved_target": resolved_target,
                "launch_mode": launch_mode,
                "pid": pid,
                "child_pids": sorted(p for p in desc_pids if pid is None or p != int(pid)),
                "window": discovered,
                "window_id": discovered["id"] if discovered else None,
            }
            if extended_once:
                out_launch["extended_wait"] = True
            return out_launch
        if window_id is None:
            raise ValueError("Specify a window_id returned by gui_list_windows.")
        _window(window_id, auto_restore=(action in ("focus", "move", "resize", "snap_left", "snap_right", "center", "move_to_monitor")))
        if action == "close":
            return {"ok": desktop.close_window(window_id), "window_id": window_id}
        if action in ("snap_left", "snap_right", "center", "move_to_monitor"):
            if action == "move_to_monitor" and monitor_index is None:
                raise ValueError("Specify monitor_index (0, 1, ...) for action='move_to_monitor'.")
            return desktop.layout_window(window_id, action, monitor_index=monitor_index)
        if action == "set_topmost":
            return desktop.set_window_topmost(window_id, topmost=topmost)
        if action == "move":
            if x is None or y is None:
                raise ValueError("Specify both x and y for action='move'.")
            return _driver("move-window", "--window-id", window_id, f"--x={x}", f"--y={y}")
        if action == "resize":
            if width is None or height is None or width <= 0 or height <= 0:
                raise ValueError("Specify positive width and height for action='resize'.")
            return _driver("resize-window", "--window-id", window_id, f"--width={width}", f"--height={height}")
        if action == "focus":
            hwnd = desktop.hwnd_from_id(window_id)
            gui_overlay.register_task_window(window_id)
            if desktop.foreground_window() == hwnd:
                return {"ok": True, "window_id": window_id, "method": "already_foreground"}
            if desktop.force_focus_window(window_id):
                return {"ok": True, "window_id": window_id, "method": "win32_force_focus"}
            res = _driver("focus-window", "--window-id", window_id)
            if res.get("ok") and desktop.foreground_window() == hwnd:
                return res
            if desktop.force_focus_window(window_id):
                return {"ok": True, "window_id": window_id, "method": "win32_force_focus_retry"}
            return res
        return _driver(action, "--window-id", window_id)


@mcp.tool(annotations=READ)
def gui_snapshot(
    window_id: str | None = None,
    max_depth: int = 10,
    surface: SurfaceKind = "window",
    force_electron_a11y: bool = False,
    timeout_ms: int = 5000,
    include_zero_bounds: bool = False,
) -> dict:
    """
    Read compact interactive UIA nodes with refs and physical bounds.
    Supports window or shell/popup surfaces (menu, sheet, focused, taskbar, system-tray, etc.),
    Electron/Chromium a11y activation, auto-restore of minimized windows, and 0x0 ghost-control filtering.
    """
    if not 1 <= max_depth <= 15:
        raise ValueError("max_depth must be between 1 and 15.")
    if not 500 <= timeout_ms <= 30000:
        raise ValueError("timeout_ms must be between 500 and 30000.")
    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK:
        _require_desktop()
        window = None
        cmd = ["snapshot", "-i", "--compact", "--include-bounds", "--max-depth", str(max_depth), "--timeout-ms", str(timeout_ms)]
        if surface != "window":
            cmd += ["--surface", surface]
        if window_id is not None:
            try:
                window = _window(window_id, auto_restore=(surface == "window"))
            except gui_overlay.UserCancelledError as exc:
                return dict(exc.payload)
            cmd += ["--window-id", window_id]
        elif surface == "window":
            raise ValueError("Specify window_id when surface='window', or pass surface='focused'/'menu'/'taskbar'/etc.")
        if force_electron_a11y:
            cmd.append("--force-electron-a11y")

        result = _driver(*cmd, timeout=max(30.0, timeout_ms / 1000.0 + 10.0), retry_transient=True)
        tree = (result.get("data") or {}).get("tree")
        filtered_count = 0
        if result.get("ok") and not include_zero_bounds and isinstance(tree, dict):
            tree, filtered_count = _prune_zero_bounds(tree)
            if tree is not None:
                result["data"]["tree"] = tree
        scope_key = window["id"] if window else f"surface:{surface}"
        _record_refs(result, scope_key, window["pid"] if window else None, tree, window_id=window["id"] if window else None)
        if window and window.get("_auto_restored"):
            result["auto_restored"] = True
        if filtered_count:
            result["filtered_zero_bounds_count"] = filtered_count
        return result


def _format_region_arg(region: list[int] | None) -> str | None:
    if region is None:
        return None
    if len(region) != 4:
        raise ValueError("region must be [x, y, width, height] in physical screen pixels.")
    rx, ry, rw, rh = [int(v) for v in region]
    if rw <= 0 or rh <= 0:
        raise ValueError("region width and height must be positive.")
    return f"{rx},{ry},{rw},{rh}"


def _format_center_arg(center: list[int] | None) -> str | None:
    if center is None:
        return None
    if len(center) != 2:
        raise ValueError("center must be [x, y] in physical screen pixels.")
    cx, cy = [int(round(float(v))) for v in center]
    return f"{cx},{cy}"


def _capture_screenshot_bytes(
    window_id: str | None = None,
    screen: bool = False,
    region: list[int] | None = None,
    center: list[int] | None = None,
    crop_width: int = 400,
    crop_height: int = 260,
    zoom: float | None = None,
    max_width: int | None = None,
    quality: int = 85,
    grid: bool | None = None,
    grid_lines: bool = True,
    monitor_index: int = 0,
) -> tuple[dict[str, Any], bytes | None]:
    if region is not None and center is not None:
        raise ValueError("Specify either region or center, not both.")
    if not 64 <= int(crop_width) <= 1920:
        raise ValueError("crop_width must be between 64 and 1920.")
    if not 64 <= int(crop_height) <= 1440:
        raise ValueError("crop_height must be between 64 and 1440.")
    if zoom is not None and not 1.0 <= float(zoom) <= 4.0:
        raise ValueError("zoom must be between 1.0 and 4.0.")
    if not 40 <= quality <= 95:
        raise ValueError("quality must be between 40 and 95.")
    if max_width is not None and not 320 <= max_width <= 3840:
        raise ValueError("max_width must be between 320 and 3840.")
    if monitor_index < 0:
        raise ValueError("monitor_index must be >= 0.")
    region_str = _format_region_arg(region)
    center_str = _format_center_arg(center)
    with tempfile.TemporaryDirectory(prefix="windows-gui-shot-") as tmp:
        use_screen = screen or window_id is None
        window = None if use_screen else _window(window_id, auto_restore=True)
        image = Path(tmp) / "shot.jpg"
        cmd = ["screenshot", "--out", str(image), "--quality", str(quality)]
        if use_screen:
            cmd += ["--screen", "--screen-index", str(monitor_index)]
        else:
            cmd += ["--window-id", window_id]
        if region_str:
            cmd.append(f"--region={region_str}")
        if center_str:
            cmd += [
                f"--center={center_str}",
                "--crop-width",
                str(int(crop_width)),
                "--crop-height",
                str(int(crop_height)),
            ]
        if zoom is not None:
            cmd += ["--zoom", str(float(zoom))]
        if max_width is not None:
            cmd += ["--max-width", str(max_width)]
        if grid is True:
            cmd.append("--grid")
        elif grid is False:
            cmd.append("--no-grid")
        if not grid_lines:
            cmd.append("--no-grid-lines")
        result = _helper(*cmd, retry_transient=True)
        result.pop("image_path", None)
        if window and window.get("_auto_restored"):
            result["auto_restored"] = True
        if not result.get("ok") or not image.is_file():
            return result, None
        return result, image.read_bytes()


@mcp.tool(annotations=READ, structured_output=False)
def gui_screenshot(
    window_id: str | None = None,
    screen: bool = False,
    region: list[int] | None = None,
    center: list[int] | None = None,
    crop_width: int = 400,
    crop_height: int = 260,
    zoom: float | None = None,
    max_width: int | None = None,
    quality: int = 85,
    grid: bool | None = None,
    grid_lines: bool = True,
    monitor_index: int = 0,
) -> list:
    """
    Fast, clean raw screenshot without UIA snapshot, OCR, or colored annotation boxes.
    Returns tiny JSON metadata + inline JPEG image.
    - **Center-point Zoom-and-Refine (preferred for tiny unlabeled icons & `D1/D2` dense clusters)**:
      pass `center=[x, y]` (defaults to `400×260` crop @ `2.0×` zoom with clean edge clamping,
      ~10–30 ms Win32 GDI BitBlt, and external zero-occlusion 4-edge margin ruler `grid=True`;
      override `crop_width`, `crop_height`, `zoom=2.5..4.0` for tighter micro-zoom).
    - **External zero-occlusion margin ruler (`grid=True`)**: expands dark coordinate bars outside
      all 4 edges so 0 UI pixels are hidden by labels/ticks; pass `grid_lines=False` to omit even
      the ultra-faint ~11% internal reference hairlines.
    - Also supports explicit `region=[x, y, w, h]`, `monitor_index` (0=primary, 1=secondary...),
      `zoom` (1.0-4.0), `max_width` (320-3840), and JPEG `quality` (40-95).
    """
    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK:
        _require_desktop()
        try:
            result, jpeg_bytes = _capture_screenshot_bytes(
                window_id=window_id,
                screen=screen,
                region=region,
                center=center,
                crop_width=crop_width,
                crop_height=crop_height,
                zoom=zoom,
                max_width=max_width,
                quality=quality,
                grid=grid,
                grid_lines=grid_lines,
                monitor_index=monitor_index,
            )
        except gui_overlay.UserCancelledError as exc:
            return [TextContent(type="text", text=json.dumps(exc.payload, ensure_ascii=False))]
        if jpeg_bytes is None:
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
        return [
            TextContent(type="text", text=json.dumps(result, ensure_ascii=False)),
            Image(data=jpeg_bytes, format="jpeg").to_image_content(),
        ]


@mcp.tool(annotations=READ)
def gui_extract_text(
    window_id: str,
    include_links: bool = True,
    include_chrome: bool = False,
    scroll_pages: int = 1,
    scroll_amount: int = 6,
    scroll_delay_ms: int = 350,
    ocr_fallback: bool = True,
    force_electron_a11y: bool = False,
    max_chars: int = 30000,
) -> dict:
    """
    Extract clean readable text and hyperlinks from a window or webpage without touching the clipboard.
    Uses native Windows UIA TextPattern + document tree first (auto-waking Chromium/Edge/Electron a11y
    when needed), with automatic WinRT OCR fallback cropped to the Document viewport (excluding browser
    sidebars/toolbars when `include_chrome=False`) and optional multi-screen auto-scroll stitching.
    """
    if not 1 <= scroll_pages <= 10:
        raise ValueError("scroll_pages must be between 1 and 10.")
    if not 1 <= scroll_amount <= 30:
        raise ValueError("scroll_amount must be between 1 and 30.")
    if not 50 <= scroll_delay_ms <= 3000:
        raise ValueError("scroll_delay_ms must be between 50 and 3000.")
    if not 500 <= max_chars <= 200000:
        raise ValueError("max_chars must be between 500 and 200000.")

    t0 = time.perf_counter()
    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK:
        _require_desktop()
        try:
            window = _window(window_id, auto_restore=True)
        except gui_overlay.UserCancelledError as exc:
            return dict(exc.payload)
        hwnd = desktop.hwnd_from_id(window_id)
        app_low = str(window.get("app") or "").casefold()
        is_chromium = any(k in app_low for k in ("chrome", "msedge", "edge", "electron", "code", "antigravity", "chatgpt", "weixin"))
        a11y_woken = False

        def wake_chromium_a11y():
            nonlocal a11y_woken
            desktop.wake_window_a11y(window_id)
            _driver(
                "snapshot", "--window-id", window_id,
                "--max-depth", "2", "--force-electron-a11y", "--timeout-ms", "3000",
                timeout=10.0,
            )
            a11y_woken = True

        if force_electron_a11y:
            wake_chromium_a11y()
            time.sleep(0.25)

        def _uia_has_text(res: dict) -> bool:
            if not res.get("ok"):
                return False
            txt = (res.get("text") or "").strip()
            if res.get("method") == "uia_text_pattern":
                return len(txt) >= 1
            return len(txt) >= 10

        doc_bounds_cached: list[int] | None = None

        def extract_once(use_ocr_only: bool = False) -> dict:
            nonlocal doc_bounds_cached
            if not use_ocr_only:
                uia = gui_assist.run_win_uia_text(
                    hwnd,
                    max_chars=max_chars,
                    include_links=include_links,
                    include_chrome=include_chrome,
                )
                if isinstance(uia.get("document_bounds"), list) and len(uia["document_bounds"]) == 4:
                    doc_bounds_cached = [int(v) for v in uia["document_bounds"]]
                if _uia_has_text(uia) and not (is_chromium and not include_chrome and uia.get("scope") != "document" and not a11y_woken):
                    return uia
                # Retry once after waking Chromium/Edge/Electron renderer accessibility
                if is_chromium and not a11y_woken:
                    wake_chromium_a11y()
                    time.sleep(0.35)
                    uia2 = gui_assist.run_win_uia_text(
                        hwnd,
                        max_chars=max_chars,
                        include_links=include_links,
                        include_chrome=include_chrome,
                    )
                    if isinstance(uia2.get("document_bounds"), list) and len(uia2["document_bounds"]) == 4:
                        doc_bounds_cached = [int(v) for v in uia2["document_bounds"]]
                    if _uia_has_text(uia2):
                        return uia2
                    uia = uia2 if uia2.get("ok") else uia
                if _uia_has_text(uia):
                    return uia
                if not ocr_fallback:
                    return uia

            # Fallback to WinRT OCR; when include_chrome=False, crop strictly to the Document / Render viewport
            ocr_cmd = ["ocr-find", "--window-id", window_id, "--lang", "both", "--dedup-overlap"]
            ocr_cropped = False
            if not include_chrome:
                crop_box = doc_bounds_cached or desktop.chrome_render_bounds(window_id)
                if crop_box and len(crop_box) == 4 and crop_box[2] >= 80 and crop_box[3] >= 80:
                    doc_bounds_cached = crop_box
                    ocr_cmd.append(f"--region={crop_box[0]},{crop_box[1]},{crop_box[2]},{crop_box[3]}")
                    ocr_cropped = True
            ocr_res = _helper(*ocr_cmd, retry_transient=True)
            if not ocr_res.get("ok"):
                return {"ok": False, "method": "ocr_fallback", "error": ocr_res.get("error")}
            lines = [m.get("text", "").strip() for m in (ocr_res.get("matches") or []) if m.get("text", "").strip()]
            txt = "\n".join(lines)
            return {
                "ok": True,
                "method": "ocr_fallback",
                "scope": "document" if ocr_cropped else "window",
                "ocr_cropped_to_document": ocr_cropped,
                "document_bounds": doc_bounds_cached,
                "window_title": window.get("title") or "",
                "text": txt,
                "links": [],
                "ocr_lang": ocr_res.get("lang"),
            }

        first = extract_once(use_ocr_only=False)
        if not first.get("ok"):
            return {
                "ok": False,
                "window_id": window_id,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                "error": first.get("error") or "Text extraction failed.",
            }

        method = first.get("method", "uia_tree")
        use_ocr_mode = (method == "ocr_fallback")
        pages: list[str] = [first.get("text") or ""]
        all_links: list[dict[str, str]] = []
        seen_links: set[tuple[str, str]] = set()

        def collect_links(items):
            for lk in items or []:
                if isinstance(lk, dict):
                    key = (str(lk.get("text") or ""), str(lk.get("url") or ""))
                    if (key[0] or key[1]) and key not in seen_links:
                        seen_links.add(key)
                        all_links.append({"text": key[0], "url": key[1]})

        collect_links(first.get("links"))

        reached_end = False
        any_truncated = bool(first.get("truncated"))
        if scroll_pages > 1:
            _ensure_foreground(window_id)
            for _ in range(scroll_pages - 1):
                gui_scroll(direction="down", amount=scroll_amount, window_id=window_id)
                time.sleep(scroll_delay_ms / 1000.0)
                nxt = extract_once(use_ocr_only=use_ocr_mode)
                if not nxt.get("ok"):
                    break
                if nxt.get("truncated"):
                    any_truncated = True
                collect_links(nxt.get("links"))
                pages.append(nxt.get("text") or "")
                _, added_lines = gui_assist.stitch_text_pages(pages)
                if added_lines == 0:
                    reached_end = True
                    break

        if len(pages) == 1:
            merged_text = pages[0]
            total_chars = max(len(merged_text), int(first.get("total_chars") or 0))
        else:
            merged_text, _ = gui_assist.stitch_text_pages(pages)
            total_chars = len(merged_text)

        truncated = any_truncated or (len(merged_text) > max_chars)
        if len(merged_text) > max_chars:
            merged_text = merged_text[:max_chars]

        out = {
            "ok": True,
            "method": method,
            "scope": first.get("scope", "window"),
            "window_id": window_id,
            "window_title": first.get("window_title") or window.get("title"),
            "pages_captured": len(pages),
            "reached_end": reached_end,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "char_count": len(merged_text),
            "total_chars": total_chars,
            "truncated": truncated,
            "text": merged_text,
            "link_count": len(all_links),
            "links": all_links if include_links else [],
            "auto_restored": bool(window.get("_auto_restored")),
        }
        if doc_bounds_cached:
            out["document_bounds"] = doc_bounds_cached
        if method == "ocr_fallback":
            out["ocr_cropped_to_document"] = bool(first.get("ocr_cropped_to_document"))
        if a11y_woken:
            out["a11y_auto_activated"] = True
        return out


@mcp.tool(annotations=READ, structured_output=False)
def gui_annotate(
    window_id: str | None = None,
    ocr: bool = False,
    grid: bool = True,
    grid_lines: bool = False,
    screen: bool = False,
    region: list[int] | None = None,
    zoom: float = 1.0,
    max_width: int | None = None,
    draw_boxes: bool = True,
    include_elements: bool = True,
    monitor_index: int = 0,
    lang: Literal["zh-Hans-CN", "en-US", "both"] = "zh-Hans-CN",
) -> list:
    """
    Return a zero-occlusion adaptive annotated image + deduplicated UIA/OCR coordinate map:
    - Automatically deduplicates overlapping UIA wrappers (true IoU >= 0.75 while protecting SplitButtons).
    - Marks normal/edge controls with thin 4-corner L-brackets and collision-free outer badges (0% icon occlusion).
    - Automatically groups congested 2D icon grids (`D1`, `D2`...) into clean dashed cluster frames with
      ready-to-use `dense_clusters[*].zoom_params` for `gui_screenshot(center=...)` (zero stickers or crossing lines).
    - Always frames the output with the external zero-occlusion 4-edge coordinate ruler by default (`grid=True`,
      `grid_lines=False`, zero interior lines) so both `D1/D2` clusters and UIA-omitted custom controls can be
      read directly off the outer ruler or zoomed in 1 call. Pass `grid=False` or `draw_boxes=False` to disable.
    For fastest clean visuals without UIA/OCR, prefer `gui_screenshot`.
    """
    if not 1.0 <= zoom <= 4.0:
        raise ValueError("zoom must be between 1.0 and 4.0.")
    if max_width is not None and not 320 <= max_width <= 3840:
        raise ValueError("max_width must be between 320 and 3840.")
    if monitor_index < 0:
        raise ValueError("monitor_index must be >= 0.")
    region_str = _format_region_arg(region)
    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK, tempfile.TemporaryDirectory(prefix="windows-gui-mcp-") as tmp:
        _require_desktop()
        use_screen = screen or window_id is None
        try:
            window = None if use_screen else _window(window_id, auto_restore=True)
        except gui_overlay.UserCancelledError as exc:
            return [TextContent(type="text", text=json.dumps(exc.payload, ensure_ascii=False))]
        image = Path(tmp) / "marked.jpg"
        cmd = ["annotate", "--out", str(image), "--lang", str(lang)]
        if use_screen:
            cmd += ["--screen", "--screen-index", str(monitor_index)]
        else:
            cmd += ["--window-id", window_id]
        if ocr:
            cmd.append("--ocr")
        if grid:
            cmd.append("--grid")
        else:
            cmd.append("--no-grid")
        if grid_lines:
            cmd.append("--grid-lines")
        else:
            cmd.append("--no-grid-lines")
        if region_str:
            cmd.append(f"--region={region_str}")
        if zoom != 1.0:
            cmd += ["--zoom", str(zoom)]
        if max_width is not None:
            cmd += ["--max-width", str(max_width)]
        if not draw_boxes:
            cmd.append("--no-draw-boxes")
        result = _helper(*cmd, retry_transient=True)
        result.pop("image_path", None)
        if window and window.get("_auto_restored"):
            result["auto_restored"] = True
        if not result.get("ok") or not image.is_file():
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
        if window:
            _record_refs(result, window["id"], window["pid"], result.get("uia_elements", []), window_id=window["id"])
        if not include_elements:
            result.pop("uia_elements", None)
            result.pop("ocr_elements", None)
        return [
            TextContent(type="text", text=json.dumps(result, ensure_ascii=False)),
            Image(data=image.read_bytes(), format="jpeg").to_image_content(),
        ]


@mcp.tool(annotations=WRITE)
@_safety_guard(lambda a: f"OCR 点击: {str(a.get('query') or '')[:14]}", mutating=lambda a: bool(a.get("click")))
def gui_ocr_find(
    query: str,
    window_id: str | None = None,
    lang: Literal["zh-Hans-CN", "en-US", "both"] = "both",
    click: bool = False,
    index: int = 0,
    screen: bool = False,
    region: list[int] | None = None,
    monitor_index: int = 0,
) -> dict:
    """Find Chinese or English text (with automatic fuzzy fallback) in a window, full screen/monitor, or physical region=[x,y,w,h]."""
    if not query.strip() or len(query) > 250:
        raise ValueError("Provide 1–250 characters of text to find.")
    if monitor_index < 0:
        raise ValueError("monitor_index must be >= 0.")
    region_str = _format_region_arg(region)
    with _NO_LOCK:
        _require_desktop()
        use_screen = screen or window_id is None
        if not use_screen:
            _window(window_id, auto_restore=True)
        cmd = ["ocr-find", f"--query={query}", "--lang", lang]
        if index > 0:
            cmd += ["--index", str(index)]
        if use_screen:
            cmd += ["--screen", "--screen-index", str(monitor_index)]
        else:
            cmd += ["--window-id", window_id]
        if region_str:
            cmd.append(f"--region={region_str}")
        result = _helper(*cmd, retry_transient=True)
        if click and result.get("ok"):
            matches = result.get("matches") or []
            if not 0 <= index < len(matches):
                result["ok"] = False
                result["error"] = (
                    f"No OCR match found for {query!r}."
                    if not matches
                    else f"OCR match index {index} out of range (found {len(matches)} match(es))."
                )
                return result
            x, y = matches[index]["screen_center"]
            target_wid = None if use_screen else window_id
            if target_wid:
                _window(target_wid, auto_restore=True)
            result["click_result"] = _point_click(target_wid, x, y, "left", 1)
        return result


def _resolve_capture_rect(
    window_id: str | None = None,
    screen: bool = False,
    region: list[int] | None = None,
    monitor_index: int = 0,
) -> tuple[int, int, int, int]:
    """Resolve physical screen rectangle [x, y, w, h] for GDI frame capture."""
    if region is not None:
        if len(region) != 4:
            raise ValueError("region must be [x, y, width, height] in physical screen pixels.")
        rx, ry, rw, rh = [int(v) for v in region]
        if rw <= 0 or rh <= 0:
            raise ValueError("region width and height must be positive.")
        return rx, ry, rw, rh
    if window_id and not screen:
        hwnd = desktop.hwnd_from_id(window_id)
        rect = desktop._hwnd_rect(hwnd)
        if rect:
            return rect[0], rect[1], rect[2], rect[3]
        win = _window(window_id, auto_restore=True)
        b = win.get("bounds") or {}
        return int(round(float(b["x"]))), int(round(float(b["y"]))), max(1, int(round(float(b["width"])))), max(1, int(round(float(b["height"]))))
    mx, my, mw, mh = vision_tools.monitor_bounds(monitor_index)
    return mx, my, mw, mh


@mcp.tool(annotations=WRITE)
@_safety_guard("图标匹配点击", mutating=lambda a: bool(a.get("click")))
def gui_find_image(
    template_path: str,
    window_id: str | None = None,
    screen: bool = False,
    monitor_index: int = 0,
    region: list[int] | None = None,
    threshold: float = 0.85,
    scales: list[float] | None = None,
    grayscale: bool = False,
    max_results: int = 5,
    click: bool = False,
    button: Button = "left",
    count: int = 1,
    modifiers: list[str] | None = None,
    index: int = 0,
) -> dict:
    """
    Locate a user-provided template image or recurring automation asset (PNG/JPG/BMP/WEBP,
    supports PNG alpha mask & multi-scale search) inside a window, monitor, or physical
    region=[x,y,w,h] via Normalized Cross-Correlation (NCC).
    For unfamiliar unlabeled small icons without an existing template, prefer
    `gui_screenshot(center=[x, y])` (2.5x zoom-and-refine with external zero-occlusion ruler)
    instead of cropping ad-hoc templates. Reserve `gui_find_image` for user-supplied templates
    or high-frequency repetitive / game automation loops.
    Pass `click=True` to click the matched center immediately.
    """
    if monitor_index < 0:
        raise ValueError("monitor_index must be >= 0.")
    with _NO_LOCK:
        _require_desktop()
        use_screen = screen or window_id is None
        if not use_screen and window_id:
            _window(window_id, auto_restore=True)
            _ensure_foreground(window_id)
        rx, ry, rw, rh = _resolve_capture_rect(
            window_id=window_id, screen=use_screen, region=region, monitor_index=monitor_index
        )
        hay_im = vision_tools.capture_region_pil(rx, ry, rw, rh)
        result = vision_tools.find_template_in_image(
            hay_im,
            template_path=template_path,
            origin_x=float(rx),
            origin_y=float(ry),
            scale_x=1.0,
            scale_y=1.0,
            threshold=threshold,
            scales=scales,
            grayscale=grayscale,
            max_results=max_results,
        )
        result["search_bounds"] = [rx, ry, rw, rh]
        if click and result.get("ok"):
            matches = result.get("matches") or []
            if not 0 <= index < len(matches):
                result["ok"] = False
                result["error"] = (
                    f"No template match found for {template_path!r} (threshold={threshold})."
                    if not matches
                    else f"Template match index {index} out of range (found {len(matches)} match(es))."
                )
                return result
            cx, cy = matches[index]["screen_center"]
            target_wid = None if use_screen else window_id
            if modifiers or button in ("x1", "x2"):
                activated_wid: str | None = None
                if target_wid:
                    _ensure_foreground(target_wid)
                    desktop.require_point(target_wid, cx, cy, allow_same_process_popup=True)
                else:
                    act_info = desktop.activate_window_under_point(
                        int(cx), int(cy), exclude_hwnds=gui_overlay.own_overlay_hwnds()
                    )
                    if act_info.get("window_id"):
                        gui_overlay.register_task_window(act_info["window_id"])
                    if act_info.get("activated"):
                        activated_wid = act_info.get("window_id")
                        gui_overlay.interruptible_sleep(0.06)
                if gui_overlay.is_smooth_cursor():
                    win32_input.mouse_glide_to(
                        int(cx), int(cy), duration_ms=200, settle_ms=200, cancel_check=gui_overlay.check_cancelled
                    )
                gui_overlay.show_click_ripple(int(cx), int(cy), button=button)
                clk = win32_input.mouse_click(
                    cx, cy, button=button, count=count, modifiers=modifiers, cancel_check=gui_overlay.check_cancelled
                )
                if activated_wid and isinstance(clk, dict):
                    clk["activated_window_id"] = activated_wid
                result["click_result"] = clk
            else:
                result["click_result"] = _point_click(target_wid, cx, cy, button, count)
        return result


@mcp.tool(annotations=READ)
@_safety_guard(
    "像素探针",
    mutating=lambda a: bool(a.get("move_to") and a.get("x") is not None and a.get("y") is not None),
)
def gui_inspect_point(
    x: int | None = None,
    y: int | None = None,
    sample_radius: int = 0,
    include_caret: bool = True,
    move_to: bool = False,
) -> dict:
    """
    Inspect pixel color (RGB/HEX/luminance), current system cursor shape (arrow/hand/ibeam/wait/...),
    active text caret bounds, and window under physical screen coordinate (x, y) (or current cursor pos).
    Set `move_to=True` with `(x, y)` to hover that point briefly first so the app updates its cursor shape.
    """
    with _NO_LOCK:
        _require_desktop()
        if move_to and x is not None and y is not None:
            win32_input.mouse_move(int(x), int(y))
            time.sleep(0.05)
        return vision_tools.inspect_point(
            x=x, y=y, sample_radius=sample_radius, include_caret=include_caret
        )


@mcp.tool(annotations=WRITE)
@_safety_guard("语义点击")
def gui_click(ref: str, window_id: str | None = None) -> dict:
    """Invoke any control by ref without moving the mouse (supports both window and menu/tray surface refs)."""
    with _NO_LOCK:
        _require_desktop()
        window = _window(window_id, auto_restore=True) if window_id else None
        return _call_ref_driver(ref, window, lambda r: ("click", r))


@mcp.tool(annotations=WRITE)
@_safety_guard("切换勾选")
def gui_check(ref: str, checked: bool = True, window_id: str | None = None) -> dict:
    """Set a checkbox or switch to the requested state using a fresh ref."""
    with _NO_LOCK:
        _require_desktop()
        window = _window(window_id, auto_restore=True) if window_id else None
        verb = "check" if checked else "uncheck"
        return _call_ref_driver(ref, window, lambda r: (verb, r))


@mcp.tool(annotations=WRITE)
@_safety_guard(lambda a: f"按键 {str(a.get('key') or '')[:16]}")
def gui_press(
    key: str,
    window_id: str | None = None,
    force: bool = False,
    action: PressAction = "press",
    repeat: int = 1,
    hold_ms: int = 0,
    ensure_active: bool = True,
    session_id: str | None = None,
    lease_wait_ms: int | None = None,
) -> dict:
    """
    Send any key or shortcut combo to a window or active foreground via agent-desktop or full Win32 SendInput.
    Supports ALL keyboard keys including OEM punctuation (=, +, -, /, ., ,, ;, ', [, ], \\, `), Numpad,
    PrintScreen, Insert, Apps/Menu, F1-F24, Media/Volume keys, key repeat, hold_ms, and independent
    action='down'/'up' key hold-and-release.
    When `window_id` is specified and `ensure_active=True` (default), automatically restores and focuses
    the target window (or its active owned modal popup such as a #32770 file dialog) before sending the key.
    """
    cleaned = key.strip()
    if not cleaned or len(cleaned) > 64:
        raise ValueError("Provide a valid key or shortcut combo (e.g. 'return', 'ctrl+c', 'ctrl++', 'shift+=').")
    with _NO_LOCK:
        _require_desktop()
        auto_focused = False
        popup_active = False
        if window_id is not None:
            if ensure_active:
                _window(window_id, auto_restore=True)
                auto_focused = _ensure_foreground(window_id, allow_same_process_popup=True)
            else:
                desktop.require_foreground(window_id, allow_same_process_popup=True)
            popup_active = desktop.foreground_window() != desktop.hwnd_from_id(window_id)

        use_win32 = (
            popup_active
            or action != "press"
            or repeat != 1
            or hold_ms > 0
            or not win32_input.is_basic_agent_desktop_combo(cleaned)
        )
        if use_win32:
            if action == "down":
                res = win32_input.key_down(cleaned)
            elif action == "up":
                res = win32_input.key_up(cleaned)
            else:
                res = win32_input.press_key(cleaned, repeat=repeat, hold_ms=hold_ms)
            if auto_focused and isinstance(res, dict):
                res["auto_focused"] = True
            if popup_active and isinstance(res, dict):
                res["popup_focused"] = True
            return res

        extra = ["--force"] if force else []
        if window_id is None:
            res = _driver("--headed", "press", *extra, cleaned)
        else:
            res = _driver("--headed", "press", "--window-id", window_id, *extra, cleaned)
            if not res.get("ok") and (res.get("error") or {}).get("code") == "APP_NOT_FOUND":
                desktop.require_foreground(window_id, allow_same_process_popup=True)
                res = _driver("--headed", "press", *extra, cleaned)
        if (
            not res.get("ok")
            and (res.get("error") or {}).get("code") == "INVALID_ARGS"
            and "unknown key" in str((res.get("error") or {}).get("message") or "").lower()
        ):
            res = win32_input.press_key(cleaned, repeat=repeat, hold_ms=hold_ms)
        if auto_focused and isinstance(res, dict):
            res["auto_focused"] = True
        return res


@mcp.tool(annotations=WRITE)
@_safety_guard(lambda a: f"鼠标 {a.get('action') or 'click'}")
def gui_mouse_click(
    x: int,
    y: int,
    window_id: str | None = None,
    button: Button = "left",
    count: int = 1,
    modifiers: list[str] | None = None,
    action: MouseAction = "click",
    ensure_active: bool = True,
    session_id: str | None = None,
    lease_wait_ms: int | None = None,
) -> dict:
    """
    Operate physical mouse pointer at screen coordinate (x, y).
    Supports left/right/middle/x1/x2 buttons, click count 1-3, optional modifier chords
    (e.g. modifiers=['shift'] or ['ctrl'] for range/multi-select), and independent
    action='click' | 'down' | 'up' | 'move'.
    When `window_id` is omitted and `ensure_active=True` (default), automatically activates an
    inactive normal top-level window under `(x, y)` before clicking (excluding popups/menus/shell)
    so Qt/Fluent/Electron apps never swallow the first click.
    """
    with _NO_LOCK:
        _require_desktop()
        if window_id is not None:
            _window(window_id, auto_restore=True)
        if action == "click" and not modifiers and button in ("left", "right", "middle"):
            return _point_click(window_id, x, y, button, count, ensure_active=ensure_active)

        activated_wid: str | None = None
        if window_id is not None:
            _ensure_foreground(window_id)
            if action in ("click", "down"):
                desktop.require_point(window_id, x, y, allow_same_process_popup=True)
        elif action in ("click", "down"):
            excl = gui_overlay.own_overlay_hwnds()
            if ensure_active:
                act_info = desktop.activate_window_under_point(int(x), int(y), exclude_hwnds=excl)
                if act_info.get("window_id"):
                    gui_overlay.register_task_window(act_info["window_id"])
                if act_info.get("activated"):
                    activated_wid = act_info.get("window_id")
                    gui_overlay.interruptible_sleep(0.06)
            else:
                wid_pt = desktop.top_window_id_at_point(int(x), int(y), exclude_hwnds=excl)
                if wid_pt:
                    gui_overlay.register_task_window(wid_pt)
        if action == "move":
            if gui_overlay.is_smooth_cursor():
                win32_input.mouse_glide_to(int(x), int(y), duration_ms=200, settle_ms=0, cancel_check=gui_overlay.check_cancelled)
            return win32_input.mouse_move(x, y)
        if action == "down":
            if gui_overlay.is_smooth_cursor():
                win32_input.mouse_glide_to(int(x), int(y), duration_ms=200, settle_ms=200, cancel_check=gui_overlay.check_cancelled)
            gui_overlay.show_click_ripple(int(x), int(y), button=button)
            res_d = win32_input.mouse_down(x, y, button=button, modifiers=modifiers)
            if activated_wid and isinstance(res_d, dict):
                res_d["activated_window_id"] = activated_wid
            return res_d
        if action == "up":
            return win32_input.mouse_up(x, y, button=button, modifiers=modifiers)
        if gui_overlay.is_smooth_cursor():
            win32_input.mouse_glide_to(int(x), int(y), duration_ms=200, settle_ms=200, cancel_check=gui_overlay.check_cancelled)
        gui_overlay.show_click_ripple(int(x), int(y), button=button)
        res_c = win32_input.mouse_click(
            x, y, button=button, count=count, modifiers=modifiers, cancel_check=gui_overlay.check_cancelled
        )
        if activated_wid and isinstance(res_c, dict):
            res_c["activated_window_id"] = activated_wid
        return res_c


@mcp.tool(annotations=WRITE)
@_safety_guard(lambda a: f"滚动 {a.get('direction') or 'down'}")
def gui_scroll(
    direction: Direction = "down",
    amount: int = 3,
    window_id: str | None = None,
    ref: str | None = None,
    x: int | None = None,
    y: int | None = None,
    modifiers: list[str] | None = None,
) -> dict:
    """
    Scroll a UIA ref semantically, or scroll the mouse wheel at (x, y) / target window center.
    Pass `modifiers=['ctrl']` for zoom or `modifiers=['shift']` for horizontal scroll.
    """
    if not 1 <= amount <= 50:
        raise ValueError("amount must be between 1 and 50.")
    with _NO_LOCK:
        _require_desktop()
        if ref is not None and not modifiers:
            window = _window(window_id, auto_restore=True) if window_id else None
            _require_ref(ref, window)
            return _driver("scroll", ref, "--direction", direction, "--amount", str(amount))

        if x is None or y is None:
            if window_id is None:
                raise ValueError("Provide ref, or x/y coordinates, or window_id to scroll at window center.")
            win = _window(window_id, auto_restore=True)
            b = win.get("bounds") or {}
            x = int(round(float(b.get("x", 0)) + float(b.get("width", 0)) / 2))
            y = int(round(float(b.get("y", 0)) + float(b.get("height", 0)) / 2))

        if window_id is not None:
            _window(window_id, auto_restore=True)
            _ensure_foreground(window_id)

        dx, dy = 0, 0
        if direction == "up":
            dy = amount
        elif direction == "down":
            dy = -amount
        elif direction == "right":
            dx = amount
        elif direction == "left":
            dx = -amount
        if modifiers:
            return win32_input.mouse_wheel(x, y, dx=dx, dy=dy, modifiers=modifiers)
        cmd = ["--headed", "mouse-wheel", f"--x={x}", f"--y={y}", f"--dy={dy}"]
        if dx != 0:
            cmd.append(f"--dx={dx}")
        return _driver(*cmd)


def _resolve_ref_center(ref: str, window: dict | None) -> tuple[int, int]:
    _require_ref(ref, window)
    res = _call_ref_driver(ref, window, lambda r: ("get", r, "--property", "bounds"))
    b = (res.get("data") or {}).get("value") if res.get("ok") else None
    if not isinstance(b, dict) or b.get("width", 0) <= 0:
        raise ValueError(f"Could not resolve physical bounds for ref {ref!r}.")
    return int(round(float(b["x"]) + float(b["width"]) / 2)), int(round(float(b["y"]) + float(b["height"]) / 2))


@mcp.tool(annotations=WRITE)
@_safety_guard("拖拽")
def gui_drag(
    from_x: int | None = None,
    from_y: int | None = None,
    to_x: int | None = None,
    to_y: int | None = None,
    from_ref: str | None = None,
    to_ref: str | None = None,
    window_id: str | None = None,
    duration_ms: int = 300,
    path: list[list[int]] | None = None,
    button: Button = "left",
    modifiers: list[str] | None = None,
) -> dict:
    """
    Drag from one ref or screen coordinate to another, OR along a multi-point polyline `path=[[x1,y1], [x2,y2], ...]`.
    Supports custom `button` (left/right/middle) and `modifiers` (e.g. ['ctrl'] copy-drag or ['shift'] constrained draw).
    """
    if not 50 <= duration_ms <= 10000:
        raise ValueError("duration_ms must be between 50 and 10000.")
    with _NO_LOCK:
        _require_desktop()
        window = _window(window_id, auto_restore=True) if window_id else None
        if window_id:
            _ensure_foreground(window_id)

        if path is not None or button != "left" or modifiers:
            if path is not None:
                if len(path) < 2 or any(not isinstance(pt, (list, tuple)) or len(pt) != 2 for pt in path):
                    raise ValueError("path must be a list of at least 2 [x, y] coordinate pairs.")
                pts = [(int(pt[0]), int(pt[1])) for pt in path]
            else:
                if from_ref is not None:
                    p0 = _resolve_ref_center(from_ref, window)
                elif from_x is not None and from_y is not None:
                    p0 = (int(from_x), int(from_y))
                else:
                    raise ValueError("Provide path, or from_ref / (from_x, from_y).")
                if to_ref is not None:
                    p1 = _resolve_ref_center(to_ref, window)
                elif to_x is not None and to_y is not None:
                    p1 = (int(to_x), int(to_y))
                else:
                    raise ValueError("Provide path, or to_ref / (to_x, to_y).")
                pts = [p0, p1]
            if gui_overlay.is_smooth_cursor():
                win32_input.mouse_glide_to(pts[0][0], pts[0][1], duration_ms=200, settle_ms=200, cancel_check=gui_overlay.check_cancelled)
            gui_overlay.show_click_ripple(pts[0][0], pts[0][1], button=button)
            res = win32_input.mouse_drag_path(
                pts,
                duration_ms=duration_ms,
                button=button,
                modifiers=modifiers,
                cancel_check=gui_overlay.check_cancelled,
            )
            gui_overlay.show_click_ripple(pts[-1][0], pts[-1][1], button=button)
            return res

        cmd = ["--headed", "drag", "--duration", str(min(5000, duration_ms)), "--timeout-ms", str(max(5000, duration_ms + 3000))]
        if from_ref is not None:
            _require_ref(from_ref, window)
            cmd += ["--from", from_ref]
        elif from_x is not None and from_y is not None:
            if gui_overlay.is_smooth_cursor():
                win32_input.mouse_glide_to(int(from_x), int(from_y), duration_ms=200, settle_ms=200, cancel_check=gui_overlay.check_cancelled)
            cmd += [f"--from-xy={from_x},{from_y}"]
        else:
            raise ValueError("Provide either from_ref or both from_x and from_y.")

        if to_ref is not None:
            _require_ref(to_ref, window)
            cmd += ["--to", to_ref]
        elif to_x is not None and to_y is not None:
            cmd += [f"--to-xy={to_x},{to_y}"]
        else:
            raise ValueError("Provide either to_ref or both to_x and to_y.")
        return _driver(*cmd)


def _gui_wait_impl(
    ms: int | None = None,
    text: str | None = None,
    window_title: str | None = None,
    app: str | None = None,
    menu: bool = False,
    menu_closed: bool = False,
    timeout_ms: int = 10000,
    window_id: str | None = None,
    screen: bool = False,
    title_changed: bool = False,
    previous_title: str | None = None,
    title_contains: str | None = None,
    element_appear: bool = False,
    element_gone: bool = False,
    role: str | None = None,
    name: str | None = None,
    native_id: str | None = None,
    exact: bool = False,
    dialog_appear: bool = False,
    ocr_appear: str | None = None,
    ocr_gone: str | None = None,
    visual_changed: bool = False,
    visual_stable: bool = False,
    region: list[int] | None = None,
    monitor_index: int = 0,
    change_threshold: float = 0.005,
    stable_ms: int = 600,
    lang: Literal["zh-Hans-CN", "en-US", "both"] = "both",
    _baseline_title: str | None = None,
    _baseline_window_ids: set[str] | None = None,
    _baseline_frame: Any = None,
    _ocr_index: int = 0,
) -> dict:
    if not 100 <= timeout_ms <= 30000:
        raise ValueError("timeout_ms must be between 100 and 30000.")
    if not 0.0001 <= change_threshold <= 1.0:
        raise ValueError("change_threshold must be between 0.0001 and 1.0.")
    if not 100 <= stable_ms <= 15000:
        raise ValueError("stable_ms must be between 100 and 15000.")
    t0 = time.perf_counter()
    deadline = time.monotonic() + timeout_ms / 1000.0
    cap_wid = None if screen else window_id
    cap_screen = bool(screen or cap_wid is None)

    with _NO_LOCK:
        _require_desktop()
        gui_overlay.check_cancelled()
        if ms is not None:
            if not 0 <= ms <= 30000:
                raise ValueError("ms must be between 0 and 30000.")
            gui_overlay.interruptible_sleep(ms / 1000.0)
            return {"ok": True, "condition": "ms", "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}

        if visual_changed:
            rx, ry, rw, rh = _resolve_capture_rect(
                window_id=cap_wid, screen=cap_screen, region=region, monitor_index=monitor_index
            )
            base_img = _baseline_frame if _baseline_frame is not None else vision_tools.capture_region_pil(rx, ry, rw, rh)
            last_metrics = {"mad": 0.0, "changed_ratio": 0.0}
            while True:
                gui_overlay.interruptible_sleep(0.12)
                cur_img = vision_tools.capture_region_pil(rx, ry, rw, rh)
                last_metrics = vision_tools.image_diff_metrics(base_img, cur_img)
                if last_metrics["changed_ratio"] >= change_threshold:
                    return {
                        "ok": True,
                        "condition": "visual_changed",
                        "bounds": [rx, ry, rw, rh],
                        **last_metrics,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                if time.monotonic() >= deadline:
                    return {
                        "ok": False,
                        "condition": "visual_changed",
                        "bounds": [rx, ry, rw, rh],
                        "threshold": change_threshold,
                        **last_metrics,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": f"Screen region did not change (>= {change_threshold}) within {timeout_ms}ms.",
                    }

        if visual_stable:
            rx, ry, rw, rh = _resolve_capture_rect(
                window_id=cap_wid, screen=cap_screen, region=region, monitor_index=monitor_index
            )
            prev_img = vision_tools.capture_region_pil(rx, ry, rw, rh)
            stable_since = time.monotonic()
            last_metrics = {"mad": 0.0, "changed_ratio": 0.0}
            while True:
                gui_overlay.interruptible_sleep(0.12)
                cur_img = vision_tools.capture_region_pil(rx, ry, rw, rh)
                last_metrics = vision_tools.image_diff_metrics(prev_img, cur_img)
                now = time.monotonic()
                if last_metrics["changed_ratio"] >= change_threshold:
                    stable_since = now
                    prev_img = cur_img
                elif (now - stable_since) * 1000.0 >= stable_ms:
                    return {
                        "ok": True,
                        "condition": "visual_stable",
                        "bounds": [rx, ry, rw, rh],
                        "stable_ms": round((now - stable_since) * 1000.0, 1),
                        **last_metrics,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                if now >= deadline:
                    return {
                        "ok": False,
                        "condition": "visual_stable",
                        "bounds": [rx, ry, rw, rh],
                        "threshold": change_threshold,
                        **last_metrics,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": f"Screen region did not stabilize for {stable_ms}ms within {timeout_ms}ms.",
                    }

        if ocr_appear or ocr_gone:
            query_str = (ocr_appear or ocr_gone or "").strip()
            if not query_str:
                raise ValueError("Provide a non-empty text query for ocr_appear / ocr_gone.")
            cond = "ocr_appear" if ocr_appear else "ocr_gone"
            target_idx = max(0, int(_ocr_index or 0)) if ocr_appear else 0
            last_error = None
            while True:
                gui_overlay.check_cancelled()
                ocr_res = gui_ocr_find(
                    query=query_str,
                    window_id=cap_wid,
                    lang=lang,
                    click=False,
                    index=target_idx,
                    screen=cap_screen,
                    region=region,
                    monitor_index=monitor_index,
                )
                if ocr_res.get("ok"):
                    matches = ocr_res.get("matches") or []
                    if ocr_appear and len(matches) > target_idx:
                        chosen_m = matches[target_idx]
                        return {
                            "ok": True,
                            "condition": cond,
                            "query": query_str,
                            "match_count": len(matches),
                            "match": chosen_m,
                            "matches": matches,
                            "screen_center": chosen_m.get("screen_center"),
                            "screen_bounds": chosen_m.get("screen_bounds"),
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        }
                    if ocr_gone and not matches:
                        return {
                            "ok": True,
                            "condition": cond,
                            "query": query_str,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        }
                else:
                    if isinstance(ocr_res, dict) and ocr_res.get("user_interrupted"):
                        return ocr_res
                    last_error = ocr_res.get("error")
                if time.monotonic() >= deadline:
                    out_err: dict[str, Any] = {
                        "ok": False,
                        "condition": cond,
                        "query": query_str,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": f"Condition '{cond}' for {query_str!r} not satisfied within {timeout_ms}ms.",
                    }
                    if last_error:
                        out_err["last_error"] = last_error
                    return out_err
                gui_overlay.interruptible_sleep(0.30)

        if title_changed:
            if not window_id:
                raise ValueError("title_changed=True requires window_id.")
            prev = previous_title if previous_title is not None else (
                _baseline_title if _baseline_title is not None else desktop.window_title(window_id)
            )
            while True:
                gui_overlay.check_cancelled()
                cur = desktop.window_title(window_id)
                if cur and cur != prev:
                    return {
                        "ok": True,
                        "condition": "title_changed",
                        "window_id": window_id,
                        "previous_title": prev,
                        "title": cur,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                if time.monotonic() >= deadline:
                    return {
                        "ok": False,
                        "condition": "title_changed",
                        "window_id": window_id,
                        "previous_title": prev,
                        "current_title": cur,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": f"Window title did not change within {timeout_ms}ms.",
                    }
                gui_overlay.interruptible_sleep(0.12)

        if title_contains:
            if not window_id:
                raise ValueError("title_contains requires window_id.")
            needle = title_contains.casefold()
            while True:
                gui_overlay.check_cancelled()
                cur = desktop.window_title(window_id)
                if needle in cur.casefold():
                    return {
                        "ok": True,
                        "condition": "title_contains",
                        "window_id": window_id,
                        "title": cur,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                if time.monotonic() >= deadline:
                    return {
                        "ok": False,
                        "condition": "title_contains",
                        "window_id": window_id,
                        "expected": title_contains,
                        "current_title": cur,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": f"Window title did not contain {title_contains!r} within {timeout_ms}ms.",
                    }
                gui_overlay.interruptible_sleep(0.12)

        if dialog_appear:
            base_ids = set(_baseline_window_ids) if _baseline_window_ids is not None else {
                w["id"] for w in desktop.visible_top_windows()
            }
            needle = window_title.casefold() if window_title else None
            while True:
                gui_overlay.check_cancelled()
                # Check owned/same-PID popups first; if window_title specified, also check all visible windows
                candidates = desktop.visible_top_windows(owner_window_id=window_id)
                if needle:
                    seen_ids = {w["id"] for w in candidates}
                    for w in desktop.visible_top_windows():
                        if w["id"] not in seen_ids:
                            candidates.append(w)
                for w in candidates:
                    if w["id"] == window_id:
                        continue
                    if needle and needle not in (w.get("title") or "").casefold():
                        continue
                    if w["id"] not in base_ids or (needle and w.get("class_name") == "#32770"):
                        return {
                            "ok": True,
                            "condition": "dialog_appear",
                            "window_id": w["id"],
                            "title": w["title"],
                            "dialog": w,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        }
                if time.monotonic() >= deadline:
                    return {
                        "ok": False,
                        "condition": "dialog_appear",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": f"No matching dialog appeared within {timeout_ms}ms.",
                    }
                gui_overlay.interruptible_sleep(0.15)

        if element_appear or element_gone:
            if not any(v for v in (role, name, text, native_id)):
                raise ValueError("element_appear/element_gone requires at least one of: role, name, text, native_id.")
            cond = "element_appear" if element_appear else "element_gone"
            last_error = None
            any_ok = False
            while True:
                gui_overlay.check_cancelled()
                rem_ms = max(1500, min(12000, int((deadline - time.monotonic()) * 1000)))
                found = gui_find(
                    window_id=window_id,
                    app=app,
                    role=role,
                    name=name,
                    text=text,
                    native_id=native_id,
                    exact=exact,
                    region=region,
                    ocr_fallback=(False if element_gone else None),
                    timeout_ms=rem_ms,
                )
                if found.get("ok"):
                    any_ok = True
                    matches = (found.get("data") or {}).get("matches") or []
                    if element_appear and matches:
                        return {
                            "ok": True,
                            "condition": cond,
                            "match_count": len(matches),
                            "match": matches[0],
                            "ref_id": matches[0].get("ref_id"),
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        }
                    if element_gone and not matches:
                        return {
                            "ok": True,
                            "condition": cond,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        }
                else:
                    if isinstance(found, dict) and found.get("user_interrupted"):
                        return found
                    last_error = found.get("error")
                    err_code = str((last_error or {}).get("code") or "").upper() if isinstance(last_error, dict) else ""
                    if err_code in ("MISSING_BINARY", "INTERNAL"):
                        return {
                            "ok": False,
                            "condition": cond,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                            "error": f"UIA driver error while waiting for '{cond}': {(last_error or {}).get('message', last_error)}",
                            "driver_error": last_error,
                        }
                if time.monotonic() >= deadline:
                    out_err: dict[str, Any] = {
                        "ok": False,
                        "condition": cond,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": f"Condition '{cond}' not satisfied within {timeout_ms}ms.",
                    }
                    if last_error is not None and not any_ok:
                        out_err["last_error"] = last_error
                    return out_err
                gui_overlay.interruptible_sleep(0.25)

        cmd = ["wait"]
        if text:
            cmd += ["--text", text]
        elif window_title:
            cmd += ["--window", window_title]
        elif menu:
            cmd.append("--menu")
        elif menu_closed:
            cmd.append("--menu-closed")
        else:
            raise ValueError(
                "Specify one of: ms, title_changed=True, title_contains, dialog_appear=True, "
                "element_appear=True, element_gone=True, ocr_appear, ocr_gone, visual_changed=True, "
                "visual_stable=True, text, window_title, menu=True, or menu_closed=True."
            )
        if app:
            cmd += ["--app", app]
        cmd += ["--timeout", str(timeout_ms)]
        return _driver(*cmd, timeout=max(15.0, timeout_ms / 1000.0 + 5.0))


@mcp.tool(annotations=READ)
@_safety_guard("等待条件", mutating=False, show_hud=False)
def gui_wait(
    ms: int | None = None,
    text: str | None = None,
    window_title: str | None = None,
    app: str | None = None,
    menu: bool = False,
    menu_closed: bool = False,
    timeout_ms: int = 10000,
    window_id: str | None = None,
    screen: bool = False,
    title_changed: bool = False,
    previous_title: str | None = None,
    title_contains: str | None = None,
    element_appear: bool = False,
    element_gone: bool = False,
    role: str | None = None,
    name: str | None = None,
    native_id: str | None = None,
    exact: bool = False,
    dialog_appear: bool = False,
    ocr_appear: str | None = None,
    ocr_gone: str | None = None,
    visual_changed: bool = False,
    visual_stable: bool = False,
    region: list[int] | None = None,
    monitor_index: int = 0,
    change_threshold: float = 0.005,
    stable_ms: int = 600,
    lang: Literal["zh-Hans-CN", "en-US", "both"] = "both",
) -> dict:
    """
    Wait for a fixed duration (`ms`) OR smart UI/visual conditions (eliminating blind sleeps):
    - `title_changed=True` (+ `window_id`): waits via fast Win32 polling until window title changes.
    - `title_contains="..."` (+ `window_id`): waits until window title contains a substring.
    - `dialog_appear=True` (+ optional `window_id` / `window_title`): waits for a modal dialog / file picker.
    - `element_appear=True` / `element_gone=True` (+ `window_id`/`app` and `name`/`role`/`native_id`/`text`): polls UIA.
    - `ocr_appear="..."` / `ocr_gone="..."` (+ optional `screen=True` / `window_id` / `region`): polls WinRT OCR (ideal for WinUI in-window ContentDialogs, canvas, or games).
    - `visual_changed=True` / `visual_stable=True` (+ optional `screen=True` / `window_id` / `region`): fast GDI BitBlt diff.
    - Legacy driver waits: `text`, `window_title`, `menu=True`, `menu_closed=True`.
    """
    return _gui_wait_impl(
        ms=ms,
        text=text,
        window_title=window_title,
        app=app,
        menu=menu,
        menu_closed=menu_closed,
        timeout_ms=timeout_ms,
        window_id=window_id,
        screen=screen,
        title_changed=title_changed,
        previous_title=previous_title,
        title_contains=title_contains,
        element_appear=element_appear,
        element_gone=element_gone,
        role=role,
        name=name,
        native_id=native_id,
        exact=exact,
        dialog_appear=dialog_appear,
        ocr_appear=ocr_appear,
        ocr_gone=ocr_gone,
        visual_changed=visual_changed,
        visual_stable=visual_stable,
        region=region,
        monitor_index=monitor_index,
        change_threshold=change_threshold,
        stable_ms=stable_ms,
        lang=lang,
    )


def _normalize_existing_file_paths(
    file_path: str | None = None,
    file_paths: list[str] | str | None = None,
) -> tuple[list[str], dict[str, Any] | None]:
    raw_items: list[str] = []
    if isinstance(file_paths, str) and file_paths.strip():
        raw_items.append(file_paths.strip())
    elif isinstance(file_paths, list):
        raw_items.extend(str(x).strip() for x in file_paths if str(x).strip())
    if isinstance(file_path, str) and file_path.strip():
        raw_items.append(file_path.strip())
    if not raw_items:
        return [], {"ok": False, "error_code": "INVALID_ARGS", "error": "Provide file_path or non-empty file_paths."}
    resolved: list[str] = []
    missing: list[str] = []
    for item in raw_items:
        p = Path(item).expanduser()
        if not p.is_file():
            missing.append(item)
        else:
            resolved.append(str(p.resolve()))
    if missing:
        return [], {
            "ok": False,
            "error_code": "FILE_NOT_FOUND",
            "missing_files": missing,
            "error": f"File(s) not found on disk: {missing}",
        }
    return resolved, None


def _handle_file_dialog_impl(
    file_path: str | None = None,
    file_paths: list[str] | str | None = None,
    window_id: str | None = None,
    timeout_ms: int = 5000,
    confirm: bool = True,
) -> dict[str, Any]:
    """
    Atomic Windows #32770 File Open / Save dialog handler (fallback when browser set_files isn't used
    or for native desktop apps). Waits for #32770, writes the path directly into control ID 1148
    (zero clipboard touch), clicks IDOK (control ID 1), and verifies dialog dismissal.
    """
    t0 = time.perf_counter()
    resolved, err = _normalize_existing_file_paths(file_path=file_path, file_paths=file_paths)
    if err is not None:
        return err

    if len(resolved) == 1:
        input_text = resolved[0]
    else:
        parents = {str(Path(p).parent) for p in resolved}
        if len(parents) == 1:
            input_text = " ".join(f'"{Path(p).name}"' for p in resolved)
        else:
            input_text = " ".join(f'"{p}"' for p in resolved)

    wait_cap = max(500, min(30000, int(timeout_ms or 5000)))
    deadline = time.monotonic() + wait_cap / 1000.0
    dlg: dict[str, Any] | None = None

    with _NO_LOCK:
        _require_desktop()
        while True:
            gui_overlay.check_cancelled()
            candidates = desktop.visible_top_windows(owner_window_id=window_id) if window_id else []
            if not candidates:
                candidates = desktop.visible_top_windows()
            else:
                seen_ids = {w["id"] for w in candidates}
                for w in desktop.visible_top_windows():
                    if w["id"] not in seen_ids:
                        candidates.append(w)
            for w in candidates:
                if w.get("class_name") == "#32770":
                    dlg = w
                    break
            if dlg is not None:
                break
            if time.monotonic() >= deadline:
                return {
                    "ok": False,
                    "error_code": "DIALOG_NOT_FOUND",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "error": f"No Windows #32770 File Open/Save dialog appeared within {wait_cap}ms.",
                }
            gui_overlay.interruptible_sleep(0.12)

        dlg_hwnd = int(dlg["hwnd"])
        dlg_id = str(dlg["id"])
        dlg_title = str(dlg.get("title") or "")

        # Path A: Direct Win32 control ID 1148 WM_SETTEXT + IDOK BM_CLICK (fast, zero clipboard touch)
        fill_res = desktop.fill_file_dialog_win32(dlg_hwnd, input_text, confirm=confirm)
        method = str(fill_res.get("method") or "win32_1148")

        if not fill_res.get("ok"):
            # Path B: Fallback via focus + Alt+N + lossless clipboard paste + Enter
            method = "alt_n_paste_fallback"
            desktop.force_focus_window(dlg_id)
            gui_overlay.interruptible_sleep(0.08)
            win32_input.press_key("alt+n")
            gui_overlay.interruptible_sleep(0.08)
            _gui_smart_input_impl(
                text=input_text,
                window_id=dlg_id,
                mode="paste",
                allow_paste=True,
                clear=True,
                press_enter=bool(confirm),
                restore_clipboard=True,
            )

        closed = False
        if confirm:
            close_deadline = time.monotonic() + 3.0
            while time.monotonic() < close_deadline:
                if not desktop.is_window(dlg_hwnd) or not desktop.is_window_visible(dlg_hwnd):
                    closed = True
                    break
                gui_overlay.interruptible_sleep(0.08)
            # If BM_CLICK left dialog open (e.g. directory navigation or focus needed), send Enter once
            if not closed and desktop.is_window(dlg_hwnd) and desktop.is_window_visible(dlg_hwnd):
                desktop.force_focus_window(dlg_id)
                win32_input.press_key("enter")
                close_deadline2 = time.monotonic() + 2.0
                while time.monotonic() < close_deadline2:
                    if not desktop.is_window(dlg_hwnd) or not desktop.is_window_visible(dlg_hwnd):
                        closed = True
                        break
                    gui_overlay.interruptible_sleep(0.08)

        return {
            "ok": True if (not confirm or closed) else False,
            "dialog_id": dlg_id,
            "dialog_title": dlg_title,
            "method": method,
            "files": [Path(p).name for p in resolved],
            "file_count": len(resolved),
            "closed": closed,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            **(
                {}
                if (not confirm or closed)
                else {"error": "File dialog remained open after submitting path (check path validity or modal overwrite prompt)."}
            ),
        }


def _gui_smart_input_impl(
    text: str,
    window_id: str | None = None,
    ref: str | None = None,
    x: int | None = None,
    y: int | None = None,
    allow_paste: bool = False,
    clear: bool = False,
    press_enter: bool = False,
    restore_clipboard: bool = True,
    mode: InputMode = "auto",
    char_delay_ms: int = 0,
    _skip_clipboard_backup: bool = False,
    _paste_delay_ms: int | None = None,
) -> dict:
    if not text or len(text) > 16000 or "\x00" in text:
        raise ValueError("Provide 1–16000 Unicode characters without a null character.")
    if not 0 <= char_delay_ms <= 500:
        raise ValueError("char_delay_ms must be between 0 and 500.")
    with _NO_LOCK:
        _require_desktop()
        window = _window(window_id, auto_restore=True) if window_id else None
        args = ["smart-input", "--mode", mode]
        if mode == "unicode_type" and char_delay_ms > 0:
            args += ["--char-delay-ms", str(char_delay_ms)]
        if window_id:
            args += ["--window-id", window_id]
        focused_mode = False
        if ref is not None and x is None and y is None:
            _require_ref(ref, window)
            args += ["--ref", ref]
        elif ref is None and x is not None and y is not None and (allow_paste or mode in ("paste", "unicode_type")):
            if window_id:
                _ensure_foreground(window_id)
                desktop.require_point(window_id, x, y, allow_same_process_popup=True)
            if gui_overlay.is_smooth_cursor():
                win32_input.mouse_glide_to(int(x), int(y), duration_ms=200, settle_ms=200, cancel_check=gui_overlay.check_cancelled)
            gui_overlay.show_click_ripple(int(x), int(y), button="left")
            args += [f"--xy={x},{y}"]
        elif ref is None and x is None and y is None:
            focused_mode = True
            if window_id:
                _ensure_foreground(window_id)
            args += ["--focused"]
            if mode != "unicode_type":
                args.append("--headed-fallback")
        else:
            raise ValueError(
                "Provide a ref, or (x, y) with allow_paste=True / mode='unicode_type', "
                "or omit ref/x/y to input into the currently focused element."
            )
        if mode == "paste":
            args.append("--force-paste")
            if window_id:
                _ensure_foreground(window_id)
            if "--headed-fallback" not in args:
                args.append("--headed-fallback")
        elif mode == "unicode_type":
            if window_id:
                _ensure_foreground(window_id)
        elif not focused_mode and (allow_paste or press_enter):
            if window_id and allow_paste:
                _ensure_foreground(window_id)
            if allow_paste:
                args.append("--headed-fallback")
        if clear:
            args.append("--clear")
        if press_enter:
            if window_id:
                _ensure_foreground(window_id)
            if mode != "unicode_type" and "--headed-fallback" not in args:
                args.append("--headed-fallback")
            args.append("--enter")
        if mode != "unicode_type":
            if _skip_clipboard_backup or not restore_clipboard:
                args.append("--no-clipboard-backup")
                delay = _paste_delay_ms if _paste_delay_ms is not None else 80
                args += ["--paste-delay-ms", str(delay)]
            elif _paste_delay_ms is not None:
                args += ["--paste-delay-ms", str(_paste_delay_ms)]

        use_text_file = len(text) > 400 or "\n" in text or "\r" in text or text.startswith("-")
        if use_text_file:
            with tempfile.TemporaryDirectory(prefix="windows-gui-txt-") as tmp:
                tf = Path(tmp) / "input.txt"
                tf.write_text(text, encoding="utf-8")
                return _helper(*args, "--text-file", str(tf))
        return _helper(*args, f"--text={text}")


@mcp.tool(annotations=WRITE)
@_safety_guard("输入文本")
def gui_smart_input(
    text: str,
    window_id: str | None = None,
    ref: str | None = None,
    x: int | None = None,
    y: int | None = None,
    allow_paste: bool = False,
    clear: bool = False,
    press_enter: bool = False,
    restore_clipboard: bool = True,
    mode: InputMode = "auto",
    char_delay_ms: int = 0,
    session_id: str | None = None,
    lease_wait_ms: int | None = None,
) -> dict:
    """
    Enter Unicode/Chinese/Emoji text reliably:
    - mode='auto' (default): tries headless UIA `set-value` first with `ref`; falls back to lossless clipboard Ctrl+V when `allow_paste=True`.
    - mode='uia': strictly headless UIA `set-value` (never touches clipboard).
    - mode='paste': lossless clipboard backup -> Ctrl+V -> restore.
    - mode='unicode_type': direct Win32 SendInput KEYEVENTF_UNICODE typing (zero clipboard touch; works in password fields, RDP, terminals, and games that block Ctrl+V).
    - Omit `ref` and `(x, y)` to type/paste directly into the currently focused caret.
    """
    return _gui_smart_input_impl(
        text=text,
        window_id=window_id,
        ref=ref,
        x=x,
        y=y,
        allow_paste=allow_paste,
        clear=clear,
        press_enter=press_enter,
        restore_clipboard=restore_clipboard,
        mode=mode,
        char_delay_ms=char_delay_ms,
    )


_HEAVY_ELECTRON_APPS = frozenset(
    {
        "antigravity",
        "code",
        "cursor",
        "windsurf",
        "electron",
        "slack",
        "discord",
        "notion",
        "obsidian",
        "feishu",
        "lark",
        "teams",
        "ms-teams",
        "wechat",
        "weixin",
    }
)

_GUI_SCRIPT_OPTION_KEYS = frozenset(
    {
        "restore_focus",
        "lease_wait_ms",
        "max_actions",
        "handoff_mode",
        "inspect_vars",
        "reset",
        "suspend_task",
    }
)


def _extract_url_host(url_str: str | None) -> str:
    if not url_str or not isinstance(url_str, str):
        return ""
    try:
        from urllib.parse import urlparse

        host = (urlparse(url_str).hostname or "").strip()
        return host
    except Exception:
        return ""


def _resolve_fallback_task(
    task: str | None,
    *,
    app_hint: str | None = None,
    url: str | None = None,
    default: str = "桌面自动化任务",
) -> str:
    cleaned = str(task or "").strip()
    if cleaned:
        return cleaned
    host = _extract_url_host(url)
    if host:
        return f"操作浏览器 · {host}"
    ah = str(app_hint or "").strip()
    if ah:
        return ah
    return default


def _is_heavy_electron_target(window: dict[str, Any] | None, app: str | None) -> bool:
    candidates: list[str] = []
    if isinstance(app, str) and app.strip():
        candidates.append(app.strip().lower())
    if isinstance(window, dict):
        for k in ("app", "process", "process_name", "title"):
            v = window.get(k)
            if isinstance(v, str) and v.strip():
                candidates.append(v.strip().lower())
    for raw in candidates:
        base = raw.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
        if base.endswith(".exe"):
            base = base[:-4]
        if base in _HEAVY_ELECTRON_APPS:
            return True
        if any(tok in base for tok in ("antigravity", "electron", "vscode", "cursor", "windsurf")):
            return True
    return False


def _bounds_overlaps_region(bounds: Any, region: list[int] | None, *, allow_missing: bool = False) -> bool:
    if not region or len(region) != 4:
        return True
    rx, ry, rw, rh = [float(v) for v in region]
    rx2, ry2 = rx + rw, ry + rh
    bx = by = bw = bh = None
    if isinstance(bounds, dict):
        try:
            bx = float(bounds.get("x", bounds.get("left")))
            by = float(bounds.get("y", bounds.get("top")))
            if "width" in bounds or "w" in bounds:
                bw = float(bounds.get("width", bounds.get("w", 0)))
            elif "right" in bounds:
                bw = float(bounds["right"]) - bx
            else:
                bw = 0.0
            if "height" in bounds or "h" in bounds:
                bh = float(bounds.get("height", bounds.get("h", 0)))
            elif "bottom" in bounds:
                bh = float(bounds["bottom"]) - by
            else:
                bh = 0.0
        except (TypeError, ValueError):
            return bool(allow_missing)
    elif isinstance(bounds, (list, tuple)) and len(bounds) >= 4:
        try:
            bx, by, bw, bh = [float(v) for v in bounds[:4]]
        except (TypeError, ValueError):
            return bool(allow_missing)
    else:
        return bool(allow_missing)
    if bw <= 0 or bh <= 0:
        cx, cy = bx, by
        return rx <= cx <= rx2 and ry <= cy <= ry2
    bx2, by2 = bx + bw, by + bh
    return not (bx2 < rx or bx > rx2 or by2 < ry or by > ry2)


def _hydrate_bounds_from_refmap(matches: list[Any]) -> int:
    """
    Fast (<0.5ms, zero-subprocess) bounds hydration from agent-desktop's on-disk
    `%AGENT_DESKTOP_HOME%/snapshots/<sid>/refmap.json` for interactive refs returned by `find`.
    Returns the number of matches hydrated with bounds.
    """
    ad_home = os.environ.get("AGENT_DESKTOP_HOME", "").strip()
    if not ad_home:
        return 0
    snaps_root = Path(ad_home) / "snapshots"
    if not snaps_root.is_dir():
        return 0
    refmap_cache: dict[str, dict[str, Any] | None] = {}
    hydrated = 0
    for m in matches:
        if not isinstance(m, dict) or m.get("bounds") is not None:
            continue
        ref = str(m.get("ref_id") or "").strip()
        if not ref or ":" not in ref:
            continue
        sid_part, local_part = ref.split(":", 1)
        sid = sid_part.lstrip("@").strip()
        if not sid or not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
            continue
        if sid not in refmap_cache:
            rm_path = snaps_root / sid / "refmap.json"
            inner: dict[str, Any] | None = None
            try:
                if rm_path.is_file():
                    raw = json.loads(rm_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("inner"), dict):
                        inner = raw["inner"]
            except Exception:
                inner = None
            refmap_cache[sid] = inner
        inner_map = refmap_cache.get(sid)
        if not inner_map:
            continue
        short_key = f"@{local_part.lstrip('@')}"
        entry = inner_map.get(short_key) or inner_map.get(ref)
        if isinstance(entry, dict) and isinstance(entry.get("bounds"), (dict, list, tuple)):
            m["bounds"] = entry["bounds"]
            hydrated += 1
    return hydrated


def _walk_snapshot_matches(
    node: Any,
    *,
    role: str | None,
    name: str | None,
    text: str | None,
    value: str | None,
    description: str | None,
    native_id: str | None,
    exact: bool,
    region: list[int] | None,
    limit: int,
    out: list[dict[str, Any]],
) -> None:
    if not isinstance(node, dict) or (limit > 0 and len(out) >= limit):
        return

    def _str_match(hay: Any, needle: str | None) -> bool:
        if needle is None:
            return True
        hs = str(hay or "").strip()
        ns = str(needle).strip()
        if exact:
            return hs.casefold() == ns.casefold()
        return ns.casefold() in hs.casefold()

    n_role = str(node.get("role") or "")
    n_name = str(node.get("name") or "")
    n_val = str(node.get("value") or "")
    n_desc = str(node.get("description") or "")
    n_nid = ""
    for _nid_key in ("native_id", "automation_id"):
        _raw_nid = node.get(_nid_key)
        _unwrapped = str(_raw_nid.get("value") or "") if isinstance(_raw_nid, dict) else str(_raw_nid or "")
        if _unwrapped:
            n_nid = _unwrapped
            break
    n_text = " ".join(p for p in (n_name, n_val, n_desc) if p)

    matched = (
        _str_match(n_role, role)
        and _str_match(n_name, name)
        and _str_match(n_val, value)
        and _str_match(n_desc, description)
        and _str_match(n_nid, native_id)
        and (
            text is None
            or _str_match(n_name, text)
            or _str_match(n_val, text)
            or _str_match(n_text, text)
        )
        and _bounds_overlaps_region(node.get("bounds"), region)
    )
    if matched and (node.get("ref_id") or n_name or n_role):
        entry = {
            k: node[k]
            for k in ("ref_id", "role", "name", "value", "description", "native_id", "bounds", "states")
            if k in node and node[k] is not None
        }
        out.append(entry)
        if limit > 0 and len(out) >= limit:
            return

    children = node.get("children")
    if isinstance(children, list):
        for ch in children:
            _walk_snapshot_matches(
                ch,
                role=role,
                name=name,
                text=text,
                value=value,
                description=description,
                native_id=native_id,
                exact=exact,
                region=region,
                limit=limit,
                out=out,
            )
            if limit > 0 and len(out) >= limit:
                return


@mcp.tool(annotations=READ)
def gui_find(
    window_id: str | None = None,
    app: str | None = None,
    role: str | None = None,
    name: str | None = None,
    text: str | None = None,
    value: str | None = None,
    description: str | None = None,
    native_id: str | None = None,
    exact: bool = False,
    root: str | None = None,
    region: Annotated[
        list[int] | None,
        Field(description="Optional [x, y, width, height] physical screen region to filter matches and speed up OCR fallback."),
    ] = None,
    max_depth: Annotated[
        int | None,
        Field(description="Optional UIA tree depth limit (1-20) for fast pruned search on deep Electron/WebView2 windows."),
    ] = None,
    ocr_fallback: Annotated[
        bool | None,
        Field(
            description=(
                "Optional fast local OCR fallback when UIA misses or times out on `name`/`text`. "
                "None (default) auto-enables on heavy Electron apps (Antigravity/VS Code/Cursor/Feishu/etc.) with short UIA timeout."
            )
        ),
    ] = None,
    timeout_ms: int = 12000,
    limit: int = 50,
    first: bool = False,
) -> dict:
    """
    Find specific UIA controls without dumping the entire tree.
    Supports `region=[x,y,w,h]` pruning, `max_depth` depth-pruned snapshot search, and automatic
    short-timeout UIA -> local OCR fallback on heavy Electron windows (`ocr_fallback=None` auto-enables).
    Registers matched refs into the per-window snapshot LRU.
    """
    if not any(v for v in (role, name, text, value, description, native_id)):
        raise ValueError("Specify at least one filter: role, name, text, value, description, or native_id.")
    if not 1000 <= timeout_ms <= 60000:
        raise ValueError("timeout_ms must be between 1000 and 60000.")
    if not 0 <= limit <= 200:
        raise ValueError("limit must be between 0 and 200.")
    if max_depth is not None and not 1 <= int(max_depth) <= 20:
        raise ValueError("max_depth must be between 1 and 20.")
    if region is not None:
        _format_region_arg(region)

    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK:
        _require_desktop()
        try:
            window = _window(window_id, auto_restore=True) if window_id else None
        except gui_overlay.UserCancelledError as exc:
            return dict(exc.payload)
        is_heavy_electron = _is_heavy_electron_target(window, app)
        ocr_query = (name or text or "").strip()
        auto_ocr = (
            ocr_fallback is None
            and is_heavy_electron
            and bool(ocr_query)
            and not any((native_id, value, description))
        )
        use_ocr_fallback = bool(ocr_fallback is True or auto_ocr)
        eff_timeout_ms = (
            min(int(timeout_ms), 2500)
            if (auto_ocr and int(timeout_ms) == 12000)
            else int(timeout_ms)
        )
        eff_limit = 1 if first else int(limit)

        def _try_ocr_fallback(fallback_reason: str) -> dict | None:
            if not use_ocr_fallback or not ocr_query:
                return None
            try:
                ocr_res = gui_ocr_find(
                    query=ocr_query,
                    window_id=window_id,
                    lang="both",
                    click=False,
                    screen=(window_id is None),
                    region=region,
                )
            except Exception:
                return None
            if not isinstance(ocr_res, dict) or not ocr_res.get("ok"):
                return None
            raw_ocr = ocr_res.get("matches") or []
            if exact:
                q_low = ocr_query.casefold()
                raw_ocr = [m for m in raw_ocr if str(m.get("text") or "").strip().casefold() == q_low]
            if not raw_ocr:
                return None
            if eff_limit > 0:
                raw_ocr = raw_ocr[:eff_limit]
            converted: list[dict[str, Any]] = []
            for m in raw_ocr:
                sb = m.get("screen_bounds") or [0, 0, 0, 0]
                sc = m.get("screen_center") or [0, 0]
                converted.append(
                    {
                        "name": m.get("text") or ocr_query,
                        "text": m.get("text") or ocr_query,
                        "role": "ocr_text",
                        "screen_center": sc,
                        "screen_bounds": sb,
                        "bounds": {
                            "x": int(sb[0]),
                            "y": int(sb[1]),
                            "width": int(sb[2]),
                            "height": int(sb[3]),
                        }
                        if isinstance(sb, (list, tuple)) and len(sb) >= 4
                        else None,
                        "source": "ocr_fallback",
                    }
                )
            out: dict[str, Any] = {
                "ok": True,
                "search_mode": "ocr_fallback",
                "fallback_reason": fallback_reason,
                "electron_accelerated": is_heavy_electron,
                "matches": converted,
                "data": {
                    "matches": converted,
                    "match": converted[0],
                    "count": len(converted),
                },
            }
            if window and window.get("_auto_restored"):
                out["auto_restored"] = True
            return out

        # Fast path 1: depth-pruned snapshot search when `max_depth` is specified
        if max_depth is not None and window_id:
            snap_cmd = [
                "snapshot",
                "--compact",
                "--include-bounds",
                "--max-depth",
                str(int(max_depth)),
                "--timeout-ms",
                str(eff_timeout_ms),
                "--window-id",
                window_id,
            ]
            snap_res = _driver(*snap_cmd, timeout=max(8.0, eff_timeout_ms / 1000.0 + 4.0), retry_transient=True)
            tree = (snap_res.get("data") or {}).get("tree") if isinstance(snap_res, dict) else None
            matches: list[dict[str, Any]] = []
            if isinstance(snap_res, dict) and snap_res.get("ok") and isinstance(tree, dict):
                _walk_snapshot_matches(
                    tree,
                    role=role,
                    name=name,
                    text=text,
                    value=value,
                    description=description,
                    native_id=native_id,
                    exact=exact,
                    region=region,
                    limit=eff_limit,
                    out=matches,
                )
            if matches:
                scope_key = window["id"] if window else f"find:{app or 'any'}"
                _record_refs(
                    snap_res,
                    scope_key,
                    window["pid"] if window else None,
                    {"matches": matches},
                    window_id=window["id"] if window else None,
                )
                out_dp: dict[str, Any] = {
                    "ok": True,
                    "search_mode": "uia_depth_pruned",
                    "max_depth": int(max_depth),
                    "data": {
                        "matches": matches,
                        "match": matches[0],
                        "count": len(matches),
                    },
                }
                if window and window.get("_auto_restored"):
                    out_dp["auto_restored"] = True
                return out_dp
            fb = _try_ocr_fallback("depth_pruned_no_match")
            if fb is not None:
                return fb
            return {
                "ok": bool(snap_res.get("ok")) if isinstance(snap_res, dict) else False,
                "search_mode": "uia_depth_pruned",
                "max_depth": int(max_depth),
                "data": {"matches": [], "count": 0},
            }

        # Standard UIA `find` path (with Electron short timeout + region filter + OCR fallback)
        cmd = ["find", "--timeout-ms", str(eff_timeout_ms)]
        if window_id:
            cmd += ["--window-id", window_id]
        if app:
            cmd += ["--app", app]
        if role:
            cmd += ["--role", role]
        if name:
            cmd += ["--name", name]
        if text:
            cmd += ["--text", text]
        if value:
            cmd += ["--value", value]
        if description:
            cmd += ["--description", description]
        if native_id:
            cmd += ["--native-id", native_id]
        if exact:
            cmd.append("--exact")
        if root:
            cmd += ["--root", root]
        if first and region is None:
            cmd.append("--first")
        elif region is None and limit != 50:
            cmd += ["--limit", str(limit)]
        elif region is not None and (limit == 0 or limit > 50):
            cmd += ["--limit", str(limit)]

        find_deadline = time.monotonic() + (eff_timeout_ms / 1000.0)
        uia_failed_reason = None
        try:
            result = _driver(*cmd, timeout=max(8.0, eff_timeout_ms / 1000.0 + 4.0), retry_transient=not auto_ocr)
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
            uia_failed_reason = "uia_timeout_or_error"

        # Strict region filtering on UIA matches:
        # 1) Zero-subprocess <0.5ms hydration from agent-desktop refmap.json (works at depth 25+, with --root & app=...)
        # 2) Bounded, cancellable, deadline-aware `get --property bounds` fallback only for refs still lacking bounds
        data_obj = result.get("data") if isinstance(result, dict) else None
        raw_matches: list[Any] = []
        if isinstance(data_obj, dict):
            if isinstance(data_obj.get("matches"), list):
                raw_matches = list(data_obj["matches"])
            elif isinstance(data_obj.get("match"), dict):
                raw_matches = [data_obj["match"]]
        if region is not None and raw_matches:
            _hydrate_bounds_from_refmap(raw_matches)
            already_overlapping = sum(
                1
                for m in raw_matches
                if isinstance(m, dict) and _bounds_overlaps_region(m.get("bounds"), region)
            )
            missing_bounds = [
                m
                for m in raw_matches
                if isinstance(m, dict) and m.get("bounds") is None and m.get("ref_id")
            ]
            max_get_calls = 12
            if missing_bounds and not (eff_limit > 0 and already_overlapping >= eff_limit):
                for m in missing_bounds[:max_get_calls]:
                    if eff_limit > 0 and already_overlapping >= eff_limit:
                        break
                    try:
                        gui_overlay.check_cancelled()
                    except gui_overlay.UserCancelledError as exc:
                        return dict(exc.payload)
                    rem_s = find_deadline - time.monotonic()
                    if rem_s <= 0.15:
                        break
                    try:
                        b_res = _driver(
                            "get",
                            str(m["ref_id"]),
                            "--property",
                            "bounds",
                            timeout=min(6.0, max(1.0, rem_s)),
                            retry_transient=False,
                        )
                    except Exception:
                        b_res = None
                    if isinstance(b_res, dict) and b_res.get("ok"):
                        b_data = b_res.get("data")
                        b_val = (
                            (b_data.get("value") if isinstance(b_data, dict) else None)
                            or (b_data.get("bounds") if isinstance(b_data, dict) else None)
                            or b_res.get("bounds")
                        )
                        if isinstance(b_val, (dict, list, tuple)):
                            m["bounds"] = b_val
                            if _bounds_overlaps_region(b_val, region):
                                already_overlapping += 1
            filtered_m = [
                m
                for m in raw_matches
                if isinstance(m, dict) and _bounds_overlaps_region(m.get("bounds"), region)
            ]
            if eff_limit > 0 and len(filtered_m) > eff_limit:
                filtered_m = filtered_m[:eff_limit]
            if isinstance(data_obj, dict):
                data_obj["matches"] = filtered_m
                data_obj["count"] = len(filtered_m)
                if filtered_m:
                    data_obj["match"] = filtered_m[0]
                else:
                    data_obj.pop("match", None)
            raw_matches = filtered_m

        if (not isinstance(result, dict) or not result.get("ok") or not raw_matches) and use_ocr_fallback:
            fb = _try_ocr_fallback(uia_failed_reason or "uia_no_match")
            if fb is not None:
                return fb

        scope_key = window["id"] if window else f"find:{app or 'any'}"
        _record_refs(
            result,
            scope_key,
            window["pid"] if window else None,
            result.get("data") if isinstance(result, dict) else None,
            window_id=window["id"] if window else None,
        )
        if window and window.get("_auto_restored") and isinstance(result, dict):
            result["auto_restored"] = True
        return result


@mcp.tool(annotations=READ)
def gui_get(
    ref: str,
    property: GetProperty = "text",
    window_id: str | None = None,
) -> dict:
    """Read a single UIA property (text, value, title, bounds, role, states) from an observed ref."""
    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK:
        _require_desktop()
        try:
            window = _window(window_id, auto_restore=True) if window_id else None
        except gui_overlay.UserCancelledError as exc:
            return dict(exc.payload)
        return _call_ref_driver(ref, window, lambda r: ("get", r, "--property", property), retry_transient=True)


@mcp.tool(annotations=WRITE)
@_safety_guard(lambda a: f"交互 {a.get('action') or ''}")
def gui_interact(
    action: InteractAction,
    ref: str | None = None,
    window_id: str | None = None,
    value: str | None = None,
    x: int | None = None,
    y: int | None = None,
    timeout_ms: int = 5000,
) -> dict:
    """
    Semantic & pointer control interactions:
    - hover: move pointer over a ref or physical (x, y) to trigger tooltips / hover menus
    - select: pick an item/option by `value` on a ComboBox/List/Tab ref
    - expand / collapse: open or close a tree node, dropdown, or accordion ref
    - scroll_to: scroll a ref into view inside its container
    - clear: clear text in an input ref via UIA
    """
    if not 500 <= timeout_ms <= 30000:
        raise ValueError("timeout_ms must be between 500 and 30000.")
    with _NO_LOCK:
        _require_desktop()
        window = _window(window_id, auto_restore=True) if window_id else None
        if action == "hover":
            if ref is not None:
                if window_id:
                    _ensure_foreground(window_id)
                return _call_ref_driver(ref, window, lambda r: ("--headed", "hover", r))
            if x is not None and y is not None:
                if window_id:
                    _ensure_foreground(window_id)
                    desktop.require_point(window_id, x, y, allow_same_process_popup=True)
                if gui_overlay.is_smooth_cursor():
                    win32_input.mouse_glide_to(int(x), int(y), duration_ms=200, settle_ms=0, cancel_check=gui_overlay.check_cancelled)
                return _driver("--headed", "hover", f"--xy={x},{y}")
            raise ValueError("action='hover' requires either ref or both x and y.")

        if ref is None:
            raise ValueError(f"action='{action}' requires an observed ref.")
        if action == "select":
            if value is None:
                raise ValueError("action='select' requires a value string to select.")
            return _call_ref_driver(ref, window, lambda r: ("select", r, value, "--timeout-ms", str(timeout_ms)))
        verb = "scroll-to" if action == "scroll_to" else action
        return _call_ref_driver(ref, window, lambda r: (verb, r, "--timeout-ms", str(timeout_ms)))


@mcp.tool(annotations=WRITE)
@_safety_guard(
    lambda a: f"剪贴板 {a.get('action') or ''}",
    mutating=lambda a: str(a.get("action") or "") not in ("get", "get_text", "get_image", "get_html", "get_rtf"),
)
def gui_clipboard(
    action: ClipboardAction,
    text: str | None = None,
    file_path: str | None = None,
    file_paths: list[str] | None = None,
    save_path: str | None = None,
    html: str | None = None,
    rtf: str | None = None,
    paste_window_id: str | None = None,
    paste_x: int | None = None,
    paste_y: int | None = None,
) -> dict:
    """
    Read or write the Windows clipboard:
    - Text: `get`, `get_text`, `set_text`
    - Images: `get_image` (reads PNG/CF_DIBV5/CF_DIB and optionally saves to `save_path`), `set_image`
    - Files: `set_files` (`CF_HDROP`)
    - Rich Text: `get_html`, `set_html` (`CF_HTML` + plain-text fallback), `get_rtf`, `set_rtf`
    - Clear: `clear`
    Supports optional immediate Ctrl+V paste into `paste_window_id` (optionally clicking paste_x/paste_y first).
    """
    with _NO_LOCK:
        _require_desktop()
        if action == "get":
            return {"ok": True, "action": "get", **gui_assist.clipboard_get_info()}
        if action == "get_text":
            return {"ok": True, "action": "get_text", "text": gui_assist.clipboard_get_text()}
        if action == "get_image":
            img_res = gui_assist.clipboard_get_image(save_path=save_path or file_path)
            img_res.pop("_png_bytes", None)
            return {"action": "get_image", **img_res}
        if action == "get_html":
            h = gui_assist.clipboard_get_html()
            return {"ok": True, "action": "get_html", "has_html": h is not None, **(h or {"fragment": None, "raw": None})}
        if action == "get_rtf":
            r = gui_assist.clipboard_get_rtf()
            return {"ok": True, "action": "get_rtf", "has_rtf": r is not None, "rtf": r}
        if action == "clear":
            gui_assist.clipboard_clear()
            return {"ok": True, "action": "clear"}

        payload: dict[str, Any] = {"ok": True, "action": action}
        if action == "set_text":
            if text is None or "\x00" in text:
                raise ValueError("Provide a valid Unicode string for action='set_text'.")
            gui_assist.clipboard_write_text(text)
            payload["length"] = len(text)
        elif action == "set_image":
            if not file_path:
                raise ValueError("Provide file_path (PNG/JPG/BMP/WEBP) for action='set_image'.")
            gui_assist.clipboard_set_image(file_path)
            payload["file_path"] = str(Path(file_path).resolve())
        elif action == "set_files":
            paths = list(file_paths or [])
            if file_path:
                paths.insert(0, file_path)
            if not paths:
                raise ValueError("Provide file_paths (or file_path) for action='set_files'.")
            gui_assist.clipboard_set_files(paths)
            payload["files"] = [str(Path(p).resolve()) for p in paths]
        elif action == "set_html":
            if not html or "\x00" in html:
                raise ValueError("Provide non-empty HTML string in `html` for action='set_html'.")
            gui_assist.clipboard_set_html(html, text=text)
            payload["html_length"] = len(html)
        elif action == "set_rtf":
            if not rtf or "\x00" in rtf:
                raise ValueError("Provide non-empty RTF string in `rtf` for action='set_rtf'.")
            gui_assist.clipboard_set_rtf(rtf, text=text)
            payload["rtf_length"] = len(rtf)
        else:
            raise ValueError(f"Unsupported clipboard action: {action}")

        if paste_window_id is not None:
            _window(paste_window_id, auto_restore=True)
            _ensure_foreground(paste_window_id)
            if paste_x is not None and paste_y is not None:
                click_res = _point_click(paste_window_id, paste_x, paste_y, "left", 1)
                payload["click_result"] = click_res
                time.sleep(0.08)
            paste_res = gui_press("ctrl+v", window_id=paste_window_id)
            payload["pasted"] = bool(paste_res.get("ok"))
            payload["paste_result"] = paste_res
            payload["ok"] = bool(paste_res.get("ok"))
        return payload


def _pop_sub_action(step: dict[str, Any], specific_key: str, valid_names: str) -> str:
    for k in ("sub_action", "subaction", specific_key, "op"):
        val = step.pop(k, None)
        if val:
            return str(val).strip()
    raise ValueError(
        f"Missing sub-action for nested batch step. Pass `sub_action` or `{specific_key}` "
        f"(or use a flattened action name directly). Valid values: {valid_names}."
    )


def _resolve_batch_locator(step: dict[str, Any], is_input: bool = False) -> dict[str, Any] | None:
    """
    Allow gui_batch element actions (click/check/hover/select/expand/collapse/scroll_to/clear/smart_input/get)
    to omit `ref` and target directly via `name` / `role` / `native_id` / `description` / `target_text`
    (plus `text` for non-input actions). Resolves via gui_find and injects `step['ref']`.
    """
    if step.get("ref") is not None:
        return None
    loc_keys = ("name", "role", "native_id", "description", "target_text") + (() if is_input else ("text",))
    if not any(step.get(k) for k in loc_keys):
        return None
    name = step.pop("name", None)
    role = step.pop("role", None)
    native_id = step.pop("native_id", None)
    description = step.pop("description", None)
    target_text = step.pop("target_text", None)
    if not is_input:
        target_text = target_text or step.pop("text", None)
    exact = bool(step.pop("exact", False))
    match_index = int(step.pop("match_index", 0) or 0)
    app_filter = step.pop("app", None)
    found = gui_find(
        window_id=step.get("window_id"),
        app=app_filter,
        role=role,
        name=name,
        text=target_text,
        description=description,
        native_id=native_id,
        exact=exact,
    )
    if not found.get("ok"):
        raise ValueError(f"Auto-locator gui_find failed: {found.get('error')}")
    matches = [m for m in ((found.get("data") or {}).get("matches") or []) if m.get("ref_id")]
    if not 0 <= match_index < len(matches):
        raise ValueError(
            f"Auto-locator found {len(matches)} interactive match(es) for "
            f"role={role!r}, name={name!r}, native_id={native_id!r}; match_index={match_index} out of range."
        )
    chosen = matches[match_index]
    step["ref"] = chosen["ref_id"]
    loc_info: dict[str, Any] = {
        "ref_id": chosen["ref_id"],
        "name": chosen.get("name"),
        "role": chosen.get("role"),
    }
    if chosen.get("bounds") is not None:
        loc_info["bounds"] = chosen.get("bounds")
    if chosen.get("screen_center") is not None:
        loc_info["screen_center"] = chosen.get("screen_center")
    return loc_info


_PREV_COORD_RE = re.compile(r"^\$prev(?:\.(x|y))?(?:\s*([+-])\s*(\d+))?$", re.IGNORECASE)


def _resolve_prev_coord_value(raw_val: Any, axis: str, prev_xy: tuple[int, int] | None) -> tuple[Any, bool]:
    """Resolve '$prev', '$prev.x', '$prev.x + 80', '$prev.y - 20' coordinate expressions."""
    if not isinstance(raw_val, str):
        return raw_val, False
    text = raw_val.strip()
    if not text.lower().startswith("$prev"):
        return raw_val, False
    m = _PREV_COORD_RE.match(text)
    if not m:
        raise ValueError(
            f"Invalid $prev coordinate expression {raw_val!r}. "
            "Use '$prev.x', '$prev.y', '$prev.x + 80', '$prev.y - 20', or '$prev'."
        )
    if prev_xy is None:
        raise ValueError(f"Cannot resolve {raw_val!r}: no previous step produced a coordinate.")
    explicit_axis = (m.group(1) or axis).lower()
    base = prev_xy[0] if explicit_axis == "x" else prev_xy[1]
    sign = m.group(2)
    delta = int(m.group(3)) if m.group(3) else 0
    if sign == "-":
        delta = -delta
    return int(base + delta), True


def _resolve_batch_prev_refs(
    step: dict[str, Any],
    act: str,
    prev_xy: tuple[int, int] | None,
    prev_ref: str | None,
    resolve_ref_xy: Any = None,
) -> tuple[bool, tuple[int, int] | None]:
    """Substitute `$prev` coordinate/ref expressions and optional offset_x/offset_y into a batch step."""
    used_prev = False
    if isinstance(step.get("ref"), str) and step["ref"].strip().lower() == "$prev":
        if not prev_ref:
            raise ValueError("Cannot resolve ref='$prev': no previous step produced an element ref.")
        step["ref"] = prev_ref
        used_prev = True

    def _need_xy() -> tuple[int, int] | None:
        nonlocal prev_xy
        if prev_xy is None and prev_ref and callable(resolve_ref_xy):
            prev_xy = resolve_ref_xy(prev_ref)
        return prev_xy

    def _resolve_pair_val(val: Any, pair_key: str) -> tuple[int, int, bool]:
        if isinstance(val, str) and val.strip().lower() == "$prev":
            eff_xy = _need_xy()
            if eff_xy is None:
                raise ValueError(f"Cannot resolve {pair_key}='$prev': no previous step produced a coordinate.")
            return eff_xy[0], eff_xy[1], True
        if isinstance(val, (list, tuple)) and len(val) == 2:
            eff_xy = _need_xy() if any(isinstance(v, str) and v.strip().lower().startswith("$prev") for v in val) else prev_xy
            vx, u1 = _resolve_prev_coord_value(val[0], "x", eff_xy)
            vy, u2 = _resolve_prev_coord_value(val[1], "y", eff_xy)
            return int(vx), int(vy), (u1 or u2)
        if isinstance(val, dict) and "x" in val and "y" in val:
            raw_x, raw_y = val["x"], val["y"]
            eff_xy = _need_xy() if any(isinstance(v, str) and v.strip().lower().startswith("$prev") for v in (raw_x, raw_y)) else prev_xy
            vx, u1 = _resolve_prev_coord_value(raw_x, "x", eff_xy)
            vy, u2 = _resolve_prev_coord_value(raw_y, "y", eff_xy)
            return int(vx), int(vy), (u1 or u2)
        raise ValueError(f"Unsupported {pair_key} value {val!r}; expected '$prev', [x, y], or {{'x': ..., 'y': ...}}.")

    if act == "drag":
        for start_key in ("at", "xy", "from", "start"):
            if start_key in step:
                sx, sy, did = _resolve_pair_val(step.pop(start_key), start_key)
                step.setdefault("from_x", sx)
                step.setdefault("from_y", sy)
                used_prev = used_prev or did
        for end_key in ("to", "end"):
            if end_key in step:
                ex, ey, did = _resolve_pair_val(step.pop(end_key), end_key)
                step.setdefault("to_x", ex)
                step.setdefault("to_y", ey)
                used_prev = used_prev or did
    else:
        for pair_key in ("at", "xy"):
            if pair_key in step:
                px, py, did = _resolve_pair_val(step.pop(pair_key), pair_key)
                step.setdefault("x", px)
                step.setdefault("y", py)
                used_prev = used_prev or did

    for key, axis in (
        ("x", "x"),
        ("y", "y"),
        ("from_x", "x"),
        ("from_y", "y"),
        ("to_x", "x"),
        ("to_y", "y"),
    ):
        if key in step and isinstance(step[key], str) and step[key].strip().lower().startswith("$prev"):
            eff_xy = _need_xy()
            resolved, did = _resolve_prev_coord_value(step[key], axis, eff_xy)
            step[key] = resolved
            used_prev = used_prev or did

    # Apply convenience offset_x / offset_y on coordinate actions (ocr_click/wait_ocr_click handle their own)
    if act not in ("ocr_click", "wait_ocr_click") and ("offset_x" in step or "offset_y" in step):
        ox = int(step.pop("offset_x", 0) or 0)
        oy = int(step.pop("offset_y", 0) or 0)
        if step.get("x") is not None and step.get("y") is not None:
            step["x"] = int(step["x"]) + ox
            step["y"] = int(step["y"]) + oy
        elif act == "drag" and step.get("to_x") is not None and step.get("to_y") is not None:
            step["to_x"] = int(step["to_x"]) + ox
            step["to_y"] = int(step["to_y"]) + oy

    return used_prev, prev_xy


def _extract_xy_from_mapping(obj: Any) -> tuple[int, int] | None:
    if not isinstance(obj, dict):
        return None
    cx, cy, _, _ = gui_script_engine._extract_xy_wh(obj)
    if cx is not None and cy is not None:
        return (cx, cy)
    if isinstance(obj.get("x"), (int, float)) and isinstance(obj.get("y"), (int, float)):
        return (int(round(float(obj["x"]))), int(round(float(obj["y"]))))
    return None


def _extract_batch_prev_state(
    act: str,
    step: dict[str, Any],
    res: Any,
    located: dict[str, Any] | None,
) -> tuple[tuple[int, int] | None, str | None]:
    """Extract (prev_xy, prev_ref) from a successful gui_batch step for downstream `$prev` references."""
    xy: tuple[int, int] | None = None
    ref: str | None = None

    if isinstance(located, dict):
        if isinstance(located.get("ref_id"), str) and located["ref_id"]:
            ref = located["ref_id"]
        xy = _extract_xy_from_mapping(located)

    if isinstance(res, dict):
        if xy is None:
            xy = _extract_xy_from_mapping(res)
        if ref is None and isinstance(res.get("ref_id"), str) and res["ref_id"]:
            ref = res["ref_id"]
        # Check match / element / matches / data.matches / data.bounds
        for k in ("match", "element"):
            sub = res.get(k)
            if isinstance(sub, dict):
                if xy is None:
                    xy = _extract_xy_from_mapping(sub)
                if ref is None and isinstance(sub.get("ref_id"), str) and sub["ref_id"]:
                    ref = sub["ref_id"]
        matches = gui_script_engine._extract_matches(res)
        if matches:
            idx = int(step.get("index", 0) or 0)
            chosen = matches[idx] if 0 <= idx < len(matches) else matches[0]
            if isinstance(chosen, dict):
                if xy is None:
                    xy = _extract_xy_from_mapping(chosen)
                if ref is None and isinstance(chosen.get("ref_id"), str) and chosen["ref_id"]:
                    ref = chosen["ref_id"]
        if xy is None and isinstance(res.get("data"), dict):
            xy = _extract_xy_from_mapping(res["data"])

    if xy is None:
        if act == "drag" and isinstance(step.get("to_x"), (int, float)) and isinstance(step.get("to_y"), (int, float)):
            xy = (int(round(float(step["to_x"]))), int(round(float(step["to_y"]))))
        elif isinstance(step.get("x"), (int, float)) and isinstance(step.get("y"), (int, float)):
            xy = (int(round(float(step["x"]))), int(round(float(step["y"]))))

    return xy, ref


@mcp.tool(annotations=WRITE, structured_output=False)
def gui_batch(
    steps: list[dict[str, Any]],
    task: Annotated[
        str,
        Field(
            description=(
                "Required 2-8 word summary of the current user goal displayed live on the top HUD pill "
                "(e.g. '填写表单提交', '批量整理文件'). Never leave blank."
            )
        ),
    ],
    stop_on_error: bool = True,
    restore_clipboard: bool = True,
    screenshot_after: bool = False,
    screenshot_window_id: str | None = None,
    screenshot_scope: ScreenshotScope = "auto",
    screenshot_max_width: int | None = 1440,
    screenshot_grid: bool = False,
    restore_focus: Annotated[
        bool | None,
        Field(description="Override focus return at batch end: True=restore immediately, False=stay on target window, None=auto."),
    ] = None,
    keep_session: Annotated[
        bool,
        Field(
            description=(
                "Set True ONLY on intermediate turns of a multi-turn task when more GUI turns will follow "
                "(holds Desktop Lease & HUD across thinking gaps). Leave False for one-shot tasks."
            )
        ),
    ] = False,
    suspend_task: Annotated[
        bool,
        Field(
            description=(
                "Set True when yielding the desktop to long external apps/installers or user login/CAPTCHA "
                "(releases Desktop Lease immediately while preserving focus-return archive)."
            )
        ),
    ] = False,
    handoff_mode: Annotated[
        HandoffMode,
        Field(description="Used with suspend_task=True: 'external' (app/installer runs) or 'user_assist' (user login/CAPTCHA)."),
    ] = "external",
    end_task: Annotated[
        bool,
        Field(
            description=(
                "Set True on the final turn of a multi-turn task to immediately release the Desktop Lease, "
                "fade out the HUD, and restore user focus."
            )
        ),
    ] = False,
    session_id: Annotated[
        str | None,
        Field(description="Session ID for Desktop Lease ownership and focus-return isolation."),
    ] = None,
    lease_wait_ms: Annotated[
        int | None,
        Field(description="Max ms to wait politely in FIFO queue if another session holds Desktop Lease (default 4000ms)."),
    ] = None,
) -> list:
    """
    Execute 1-25 sequential GUI actions in a single MCP call (3-5x faster), optionally returning inline JPEG screenshots!

    Key power features:
    - Multi-session Desktop Lease & isolated focus return: pass optional `session_id` (or let HTTP headers identify the
      conversation) and optional `lease_wait_ms` (default 4000ms polite FIFO wait). Read-only tools run concurrently while
      mutating operations never collide across sessions; `suspend_task=True` releases the lease during long gaps and
      `end_task=True` hands off cleanly without focus flicker when another session is queued.
    - Continuous multi-turn Big Task Session (zero HUD flicker & smart dual-slot focus return):
      pass a concise macro `task` title (e.g. `"新建 GitHub 仓库"`), `keep_session=True` on intermediate turns,
      `suspend_task=True` (with `handoff_mode='external'|'user_assist'`) when yielding the desktop to long external
      programs/games/installers or user login/CAPTCHA (hides HUD, unhooks Esc, tracks real user window switches during the gap),
      and `end_task=True` on the final turn (or `gui_control(action='end_task')`) to fade out cleanly and restore focus once.
    - Smart auto focus restore: remembers dual-slot origin windows (`initial_origin` + `current_origin`) and returns cleanly
      once idle/ended (pass `restore_focus=True` to restore immediately at batch end, or `restore_focus=False` to stay).
    - Native OCR wait+click chaining inside steps: `{"action": "ocr_click", "query": "保存"}` or
      `{"action": "wait_ocr_click", "query": "开始校准", "timeout_ms": 10000, "offset_x": 0, "offset_y": 0}`
      (supports `window_id`, `screen`, `region`, `lang`, `index`, `button`, `count`, `modifiers`, `ensure_active`).
    - Inline screenshot step OR trailing capture (`screenshot_after=True`): with `screenshot_scope='auto'` (default),
      auto-crops cleanly to the operated window (`screenshot_window_id` > `last_window_id` > `last_interacted_window_id`)
      using fast GDI BitBlt when foreground + crisp 4-edge full-screen physical coordinate rulers (`screenshot_grid=True`).
      Pass `screenshot_scope='screen'` for full-monitor capture.
    - Smart conditional waits (no blind delay_ms): `{"action": "wait", "title_changed": true, "window_id": "..."}`,
      `{"action": "wait", "dialog_appear": true, "window_id": "..."}`,
      `{"action": "wait", "element_appear": true, "name": "重新加载", "window_id": "..."}`, `ocr_appear`/`ocr_gone` (supports `screen: true`), `visual_changed`/`visual_stable`.
    - Atomic Windows file dialog handler: `{"action": "handle_file_dialog", "file_path": "C:\\path\\resume.pdf", "timeout_ms": 5000}`
      (waits for `#32770`, writes directly into control ID `1148` with zero clipboard touch, confirms & verifies dismissal).
    - Merged clipboard backup/restore: when a batch contains 2+ `smart_input` steps, backs up the clipboard ONCE before the batch
      and restores ONCE after (skipping per-step overhead; preserves user copies if `restore_clipboard=False` or a step runs `ctrl+c`).
    - Per-step error tolerance & `$prev` coordinate chaining (v2.4.0-r3):
      - Add `"on_error": "continue"` (or `"ignore"`) on optional steps (e.g. dismissing a popup that may not appear)
        so failures do not abort the batch (reported via `continued_on_error: true` and `ignored_errors`); physical `Esc`
        still aborts immediately.
      - Reference the previous successful step's coordinates via `"$prev.x"`, `"$prev.y"`, `"$prev.x + 80"`, `"$prev.y - 20"`,
        `"at": "$prev"` with optional `offset_x`/`offset_y`, `"from": "$prev"` / `"to": {"x": "$prev.x + 120", "y": "$prev.y"}`
        (or `from_x`/`from_y`/`to_x`/`to_y`) on `drag`, or `"ref": "$prev"` (works on `mouse_click`, `drag`, `scroll`,
        `smart_input`, `inspect_point`, etc.).
    - Direct auto-locators on element actions (`click`, `check`, `hover`, `select`, `expand`, `collapse`, `scroll_to`, `clear`, `smart_input`, `get`):
      omit `ref` and pass `window_id` + `name`/`role`/`native_id`/`exact`/`match_index`.
    - Flattened clipboard & system actions (no `sub_action` needed):
      `clipboard_get`, `clipboard_get_text`, `clipboard_set_text`, `clipboard_set_image`, `clipboard_set_files`, `clipboard_clear`,
      `open_surface`, `list_notifications`, `dismiss_notification`, `dismiss_all_notifications`, `notification_action`, `extract_text`.
    """
    if not steps or len(steps) > 25:
        raise ValueError("Provide between 1 and 25 steps for gui_batch.")
    sid = _resolve_session_id(session_id)
    if gui_overlay.is_paused():
        try:
            gui_overlay.check_cancelled()
        except gui_overlay.UserCancelledError as exc:
            gui_audit.record_action(
                tool="gui_batch",
                session_id=sid,
                task=(task or gui_overlay.current_task(session_id=sid)),
                summary=f"steps={len(steps)} blocked",
                ok=False,
                error_code=str(exc.payload.get("error_code") or "USER_CANCELLED"),
                elapsed_ms=0.0,
            )
            return [TextContent(type="text", text=json.dumps(exc.payload, ensure_ascii=False))]
    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    captured_images: list[Any] = []
    all_ok = True
    cancelled_payload: dict[str, Any] | None = None
    step_action_names: list[str] = []
    focus_restored_immediate: bool | None = None
    focus_restore_reason: str | None = None
    restored_window_id: str | None = None
    session_ended_flag: bool | None = None
    task_suspended_flag: bool | None = None

    CLIPBOARD_FLAT = {
        "clipboard_get": "get",
        "clipboard_get_text": "get_text",
        "clipboard_set_text": "set_text",
        "clipboard_get_image": "get_image",
        "clipboard_set_image": "set_image",
        "clipboard_set_files": "set_files",
        "clipboard_get_html": "get_html",
        "clipboard_set_html": "set_html",
        "clipboard_get_rtf": "get_rtf",
        "clipboard_set_rtf": "set_rtf",
        "clipboard_clear": "clear",
    }
    SYSTEM_FLAT = {
        "open_surface",
        "list_notifications",
        "dismiss_notification",
        "dismiss_all_notifications",
        "notification_action",
        "get_volume",
        "set_volume",
        "get_brightness",
        "set_brightness",
        "switch_desktop",
        "keep_awake",
        "list_processes",
        "list_monitors",
    }

    input_step_count = sum(
        1
        for s in steps
        if isinstance(s, dict)
        and str(s.get("action") or "").strip().lower() in ("smart_input", "input")
        and str(s.get("mode") or "auto").strip().lower() not in ("uia", "unicode_type")
    )
    merge_clipboard = (input_step_count >= 2) or (not restore_clipboard and input_step_count >= 1)
    batch_clip_backup: dict[int, bytes] | None = None
    batch_clip_restored: bool | None = None
    user_mutated_clipboard = False
    last_window_id: str | None = None
    last_interacted_window_id: str | None = None
    prev_xy: tuple[int, int] | None = None
    prev_ref: str | None = None
    ignored_errors = 0
    baseline_titles: dict[str, str] = {}
    baseline_top_ids: set[str] = set()
    _LOCATOR_KEYS = ("name", "role", "native_id", "description", "target_text")
    _REQUIRE_WID_ACTIONS = {
        "extract_text", "close", "focus", "restore", "minimize", "maximize", "move", "resize",
        "snap_left", "snap_right", "center", "move_to_monitor", "set_topmost",
    }

    # Infer calm fallback app caption & whether batch only opens/arranges windows (read-only metadata)
    first_wid = None
    first_app = None
    declared_actions: list[str] = []
    for s in steps:
        if isinstance(s, dict):
            a_name = str(s.get("action") or "").strip().lower()
            if a_name:
                declared_actions.append(a_name)
            if first_wid is None:
                w_cand = s.get("window_id") or s.get("paste_window_id")
                if isinstance(w_cand, str) and w_cand.startswith("w-"):
                    first_wid = w_cand
            if first_app is None and isinstance(s.get("app"), str) and s.get("app").strip():
                first_app = s.get("app").strip()
    batch_app_name, batch_win_title, batch_app_hint = _resolve_window_meta(first_wid, first_app)
    eff_task = _resolve_fallback_task(task, app_hint=batch_app_hint, default="桌面批量任务")
    _KEEP_OPEN_ACTIONS = {
        "launch", "focus", "restore", "maximize", "snap_left", "snap_right",
        "center", "move_to_monitor", "set_topmost", "wait", "screenshot",
    }
    only_window_open = bool(declared_actions) and all(a in _KEEP_OPEN_ACTIONS for a in declared_actions)
    suppress_batch_restore = (restore_focus is False) or (
        restore_focus is None
        and only_window_open
        and (not keep_session)
        and (not suspend_task)
        and (not end_task)
        and (not gui_overlay.is_session_active(session_id=sid))
        and (not gui_overlay.is_big_task_active(session_id=sid))
    )

    screenshot_after_meta = None
    prev_audit_depth = getattr(_AUDIT_CTX, "depth", 0)
    prev_audit_sid = getattr(_AUDIT_CTX, "session_id", None)
    _batch_op = None
    lease_acquired = False

    with _NO_LOCK:
        _AUDIT_CTX.depth = prev_audit_depth + 1
        _AUDIT_CTX.session_id = sid
        try:
            # Acquire exclusive Desktop Lease FIRST (before touching clipboard, baselines, or foreground!)
            _batch_op = gui_overlay.operation(
                f"gui_batch({len(steps)})",
                mutating=True,
                show_hud=True,
                task=eff_task,
                app_hint=batch_app_hint or None,
                suppress_focus_restore=suppress_batch_restore,
                keep_session=bool(keep_session or suspend_task or end_task),
                session_id=sid,
                lease_wait_ms=lease_wait_ms,
            )
            _batch_op.__enter__()
            lease_acquired = True

            _require_desktop()
            # Pre-batch baselines for smart conditional waits (title_changed / dialog_appear)
            for s in steps:
                if isinstance(s, dict):
                    wid = s.get("window_id") or s.get("paste_window_id")
                    if isinstance(wid, str) and wid.startswith("w-") and wid not in baseline_titles:
                        try:
                            baseline_titles[wid] = desktop.window_title(wid)
                        except Exception:
                            pass
            try:
                baseline_top_ids = {w["id"] for w in desktop.visible_top_windows()}
            except Exception:
                baseline_top_ids = set()

            # Pre-batch visual baselines for any `wait(visual_changed=True)` step
            baseline_frames: dict[tuple[str | None, tuple[int, ...] | None, int], Any] = {}
            for s in steps:
                if isinstance(s, dict) and str(s.get("action") or "").strip().lower() == "wait" and s.get("visual_changed"):
                    w_key = s.get("window_id") if isinstance(s.get("window_id"), str) and str(s.get("window_id")).startswith("w-") else None
                    r_key = tuple(int(v) for v in s["region"]) if isinstance(s.get("region"), list) and len(s["region"]) == 4 else None
                    m_key = int(s.get("monitor_index", 0) or 0)
                    fkey = (w_key, r_key, m_key)
                    if fkey not in baseline_frames:
                        try:
                            rx, ry, rw, rh = _resolve_capture_rect(
                                window_id=w_key, screen=(w_key is None), region=list(r_key) if r_key else None, monitor_index=m_key
                            )
                            baseline_frames[fkey] = vision_tools.capture_region_pil(rx, ry, rw, rh)
                        except Exception:
                            pass

            # Single merged lossless clipboard backup if multiple smart_input steps exist and restore_clipboard=True
            if merge_clipboard and restore_clipboard:
                try:
                    batch_clip_backup, _ = gui_assist.clipboard_backup()
                except Exception:
                    merge_clipboard = False
                    batch_clip_backup = None

            for idx, raw_step in enumerate(steps):
                gui_overlay.check_cancelled()
                if not isinstance(raw_step, dict) or not raw_step.get("action"):
                    err = "Each batch step must be an object with an 'action' field."
                    results.append({"index": idx, "action": None, "ok": False, "error": err})
                    all_ok = False
                    if stop_on_error:
                        break
                    continue

                step = dict(raw_step)
                act = str(step.pop("action")).strip().lower()
                step_action_names.append(act)
                delay_ms = step.pop("delay_ms", 0)
                raw_on_error = step.pop("on_error", None)
                step_on_error: str | None = None
                if raw_on_error is not None:
                    step_on_error = str(raw_on_error).strip().lower()
                    if step_on_error not in ("stop", "continue", "ignore"):
                        err = f"Invalid step on_error={raw_on_error!r}; expected 'stop', 'continue', or 'ignore'."
                        results.append({"index": idx, "action": act, "ok": False, "error": err})
                        all_ok = False
                        if stop_on_error:
                            break
                        continue

                # Resolve explicit "$last" placeholders to last_window_id
                if step.get("window_id") == "$last" and last_window_id:
                    step["window_id"] = last_window_id
                if step.get("paste_window_id") == "$last" and last_window_id:
                    step["paste_window_id"] = last_window_id

                # Auto-propagate last_window_id to window-scoped steps that omit window_id
                if last_window_id and not step.get("window_id"):
                    if act in _REQUIRE_WID_ACTIONS:
                        step["window_id"] = last_window_id
                    elif act == "window_action" and str(step.get("sub_action") or step.get("window_action") or step.get("op") or "").strip().lower() != "launch":
                        step["window_id"] = last_window_id
                    elif act in ("find", "click", "check", "interact", "hover", "select", "expand", "collapse", "scroll_to", "clear", "get") and not step.get("ref") and any(step.get(k) for k in _LOCATOR_KEYS):
                        step["window_id"] = last_window_id
                    elif act in ("smart_input", "input", "type_unicode") and not step.get("ref") and any(step.get(k) for k in _LOCATOR_KEYS):
                        step["window_id"] = last_window_id
                    elif act == "scroll" and not step.get("ref") and step.get("x") is None and step.get("y") is None:
                        step["window_id"] = last_window_id
                    elif act == "wait" and (step.get("title_changed") or step.get("title_contains") or step.get("dialog_appear") or step.get("element_appear") or step.get("element_gone") or step.get("ocr_appear") or step.get("ocr_gone") or step.get("visual_changed") or step.get("visual_stable")):
                        step["window_id"] = last_window_id

                step_wid = step.get("window_id") or step.get("paste_window_id")
                if isinstance(step_wid, str) and step_wid.startswith("w-"):
                    last_window_id = step_wid
                    gui_overlay.register_task_window(step_wid)
                located = None
                used_prev = False

                def _lazy_ref_xy(ref_id: str) -> tuple[int, int] | None:
                    try:
                        b_res = gui_get(ref=ref_id, property="bounds", window_id=last_window_id)
                        if isinstance(b_res, dict) and b_res.get("ok"):
                            return _extract_xy_from_mapping(b_res.get("data"))
                    except Exception:
                        return None
                    return None

                try:
                    used_prev, prev_xy = _resolve_batch_prev_refs(
                        step, act, prev_xy, prev_ref, resolve_ref_xy=_lazy_ref_xy
                    )
                    if act == "click":
                        located = _resolve_batch_locator(step)
                        res = gui_click(**step)
                    elif act == "check":
                        located = _resolve_batch_locator(step)
                        res = gui_check(**step)
                    elif act == "interact":
                        sub = _pop_sub_action(step, "interact_action", "hover|select|expand|collapse|scroll_to|clear")
                        located = _resolve_batch_locator(step)
                        res = gui_interact(action=sub, **step)
                    elif act in ("hover", "select", "expand", "collapse", "scroll_to", "clear"):
                        located = _resolve_batch_locator(step)
                        res = gui_interact(action=act, **step)
                    elif act in ("smart_input", "input"):
                        located = _resolve_batch_locator(step, is_input=True)
                        step_mode = str(step.get("mode") or "auto").strip().lower()
                        step_restore = step.pop("restore_clipboard", restore_clipboard)
                        if step_mode not in ("uia", "unicode_type") and not step_restore:
                            user_mutated_clipboard = True
                        skip_bkp = (step_mode in ("uia", "unicode_type")) or merge_clipboard or (not step_restore)
                        res = _gui_smart_input_impl(
                            **step,
                            restore_clipboard=step_restore,
                            _skip_clipboard_backup=skip_bkp,
                            _paste_delay_ms=80 if skip_bkp else None,
                        )
                    elif act == "type_unicode":
                        located = _resolve_batch_locator(step, is_input=True)
                        step.pop("mode", None)
                        res = _gui_smart_input_impl(mode="unicode_type", **step)
                    elif act == "press":
                        key_low = str(step.get("key") or "").strip().lower()
                        if key_low in ("ctrl+c", "ctrl+x", "ctrl+insert"):
                            user_mutated_clipboard = True
                        res = gui_press(**step)
                    elif act == "key_down":
                        res = gui_press(action="down", **step)
                    elif act == "key_up":
                        res = gui_press(action="up", **step)
                    elif act == "mouse_click":
                        res = gui_mouse_click(**step)
                        if isinstance(res, dict):
                            pt_wid = res.get("activated_window_id") or step.get("window_id")
                            if not pt_wid and step.get("x") is not None and step.get("y") is not None:
                                pt_wid = desktop.top_window_id_at_point(
                                    int(step["x"]), int(step["y"]), exclude_hwnds=gui_overlay.own_overlay_hwnds()
                                )
                            if isinstance(pt_wid, str) and pt_wid.startswith("w-"):
                                last_interacted_window_id = pt_wid
                                gui_overlay.register_task_window(pt_wid)
                    elif act == "mouse_down":
                        res = gui_mouse_click(action="down", **step)
                        if isinstance(res, dict):
                            pt_wid = res.get("activated_window_id") or step.get("window_id")
                            if not pt_wid and step.get("x") is not None and step.get("y") is not None:
                                pt_wid = desktop.top_window_id_at_point(
                                    int(step["x"]), int(step["y"]), exclude_hwnds=gui_overlay.own_overlay_hwnds()
                                )
                            if isinstance(pt_wid, str) and pt_wid.startswith("w-"):
                                last_interacted_window_id = pt_wid
                                gui_overlay.register_task_window(pt_wid)
                    elif act == "mouse_up":
                        res = gui_mouse_click(action="up", **step)
                    elif act == "mouse_move":
                        res = gui_mouse_click(action="move", **step)
                    elif act in ("ocr_click", "wait_ocr_click"):
                        q_ocr = str(step.get("query") or step.get("text") or "").strip()
                        if not q_ocr:
                            raise ValueError(f"{act} requires a non-empty 'query' string.")
                        use_scr_ocr = bool(step.get("screen", False))
                        ocr_wid = None if use_scr_ocr else (step.get("window_id") or (None if step.get("region") else last_window_id))
                        if ocr_wid is None:
                            use_scr_ocr = True
                        ocr_lang = step.get("lang", "both")
                        ocr_reg = step.get("region")
                        ocr_mon = int(step.get("monitor_index", 0) or 0)
                        ocr_idx = int(step.get("index", 0) or 0)
                        default_tmo = 10000 if act == "wait_ocr_click" else 0
                        ocr_tmo = int(step.get("timeout_ms", default_tmo) or 0)
                        ocr_btn = step.get("button", "left")
                        ocr_cnt = int(step.get("count", 1) or 1)
                        ocr_mods = step.get("modifiers")
                        off_x = int(step.get("offset_x", 0) or 0)
                        off_y = int(step.get("offset_y", 0) or 0)
                        ocr_ens = bool(step.get("ensure_active", True))
                        wait_ms_taken = None
                        if ocr_tmo > 0:
                            w_res = _gui_wait_impl(
                                ocr_appear=q_ocr,
                                window_id=None if use_scr_ocr else ocr_wid,
                                timeout_ms=ocr_tmo,
                                lang=ocr_lang,
                                region=ocr_reg,
                                monitor_index=ocr_mon,
                                _ocr_index=max(0, ocr_idx),
                            )
                            if not w_res.get("ok"):
                                res = w_res
                            else:
                                wait_ms_taken = w_res.get("elapsed_ms")
                                ocr_matches = w_res.get("matches") or ([w_res["match"]] if w_res.get("match") else [])
                                if not 0 <= ocr_idx < len(ocr_matches):
                                    res = {
                                        "ok": False,
                                        "query": q_ocr,
                                        "match_count": len(ocr_matches),
                                        "error": f"OCR match index {ocr_idx} out of range (found {len(ocr_matches)} match(es)).",
                                    }
                                else:
                                    chosen_m = ocr_matches[ocr_idx]
                                    cx = int(chosen_m["screen_center"][0]) + off_x
                                    cy = int(chosen_m["screen_center"][1]) + off_y
                                    click_res = gui_mouse_click(
                                        x=cx,
                                        y=cy,
                                        window_id=None if use_scr_ocr else ocr_wid,
                                        button=ocr_btn,
                                        count=ocr_cnt,
                                        modifiers=ocr_mods,
                                        action="click",
                                        ensure_active=ocr_ens,
                                    )
                                    pt_wid = (click_res.get("activated_window_id") if isinstance(click_res, dict) else None) or ocr_wid
                                    if not pt_wid:
                                        pt_wid = desktop.top_window_id_at_point(cx, cy, exclude_hwnds=gui_overlay.own_overlay_hwnds())
                                    if isinstance(pt_wid, str) and pt_wid.startswith("w-"):
                                        last_interacted_window_id = pt_wid
                                        gui_overlay.register_task_window(pt_wid)
                                    res = {
                                        "ok": bool(click_res.get("ok", True)) if isinstance(click_res, dict) else True,
                                        "query": q_ocr,
                                        "match": chosen_m,
                                        "match_count": len(ocr_matches),
                                        "clicked_xy": [cx, cy],
                                        "wait_elapsed_ms": wait_ms_taken,
                                        "click_result": click_res,
                                    }
                        else:
                            f_res = gui_ocr_find(
                                query=q_ocr,
                                window_id=None if use_scr_ocr else ocr_wid,
                                lang=ocr_lang,
                                click=False,
                                index=max(0, ocr_idx),
                                screen=use_scr_ocr,
                                region=ocr_reg,
                                monitor_index=ocr_mon,
                            )
                            if not f_res.get("ok"):
                                res = f_res
                            else:
                                ocr_matches = f_res.get("matches") or []
                                if not 0 <= ocr_idx < len(ocr_matches):
                                    res = {
                                        "ok": False,
                                        "query": q_ocr,
                                        "match_count": len(ocr_matches),
                                        "error": (
                                            f"No OCR match found for {q_ocr!r}."
                                            if not ocr_matches
                                            else f"OCR match index {ocr_idx} out of range (found {len(ocr_matches)} match(es))."
                                        ),
                                    }
                                else:
                                    chosen_m = ocr_matches[ocr_idx]
                                    cx = int(chosen_m["screen_center"][0]) + off_x
                                    cy = int(chosen_m["screen_center"][1]) + off_y
                                    click_res = gui_mouse_click(
                                        x=cx,
                                        y=cy,
                                        window_id=None if use_scr_ocr else ocr_wid,
                                        button=ocr_btn,
                                        count=ocr_cnt,
                                        modifiers=ocr_mods,
                                        action="click",
                                        ensure_active=ocr_ens,
                                    )
                                    pt_wid = (click_res.get("activated_window_id") if isinstance(click_res, dict) else None) or ocr_wid
                                    if not pt_wid:
                                        pt_wid = desktop.top_window_id_at_point(cx, cy, exclude_hwnds=gui_overlay.own_overlay_hwnds())
                                    if isinstance(pt_wid, str) and pt_wid.startswith("w-"):
                                        last_interacted_window_id = pt_wid
                                        gui_overlay.register_task_window(pt_wid)
                                    res = {
                                        "ok": bool(click_res.get("ok", True)) if isinstance(click_res, dict) else True,
                                        "query": q_ocr,
                                        "match": chosen_m,
                                        "match_count": len(ocr_matches),
                                        "clicked_xy": [cx, cy],
                                        "click_result": click_res,
                                    }
                    elif act == "scroll":
                        res = gui_scroll(**step)
                    elif act == "drag":
                        res = gui_drag(**step)
                    elif act == "wait":
                        wid_for_wait = None if step.get("screen") else (step.get("window_id") or last_window_id)
                        if step.get("title_changed") and not step.get("window_id") and wid_for_wait:
                            step["window_id"] = wid_for_wait
                        r_val = step.get("region")
                        fkey = (
                            None
                            if step.get("screen")
                            else (step.get("window_id") if isinstance(step.get("window_id"), str) and str(step.get("window_id")).startswith("w-") else None),
                            tuple(int(v) for v in r_val) if isinstance(r_val, list) and len(r_val) == 4 else None,
                            int(step.get("monitor_index", 0) or 0),
                        )
                        res = _gui_wait_impl(
                            **step,
                            _baseline_title=baseline_titles.get(wid_for_wait) if wid_for_wait else None,
                            _baseline_window_ids=baseline_top_ids,
                            _baseline_frame=baseline_frames.get(fkey),
                        )
                        if res.get("ok") and res.get("condition") == "title_changed" and res.get("window_id"):
                            baseline_titles[res["window_id"]] = res.get("title") or ""
                        if res.get("ok") and res.get("condition") == "dialog_appear" and res.get("window_id"):
                            baseline_top_ids.add(res["window_id"])
                            last_window_id = res["window_id"]
                    elif act == "handle_file_dialog":
                        if "window_id" not in step and last_window_id:
                            step["window_id"] = last_window_id
                        res = _handle_file_dialog_impl(**step)
                    elif act == "window_action":
                        sub = _pop_sub_action(
                            step,
                            "window_action",
                            "focus|restore|minimize|maximize|move|resize|launch|close|snap_left|snap_right|center|move_to_monitor|set_topmost",
                        )
                        res = gui_window_action(action=sub, **step)
                        if sub == "launch" and isinstance(res, dict) and res.get("window_id"):
                            last_window_id = res["window_id"]
                            baseline_titles[last_window_id] = desktop.window_title(last_window_id)
                            gui_overlay.set_app_hint(app_name=res.get("app") or step.get("app"), window_title=baseline_titles[last_window_id])
                    elif act in (
                        "focus", "restore", "minimize", "maximize", "move", "resize", "launch", "close",
                        "snap_left", "snap_right", "center", "move_to_monitor", "set_topmost",
                    ):
                        res = gui_window_action(action=act, **step)
                        if act == "launch" and isinstance(res, dict) and res.get("window_id"):
                            last_window_id = res["window_id"]
                            baseline_titles[last_window_id] = desktop.window_title(last_window_id)
                            gui_overlay.set_app_hint(app_name=res.get("app") or step.get("app"), window_title=baseline_titles[last_window_id])
                    elif act in CLIPBOARD_FLAT:
                        sub = CLIPBOARD_FLAT[act]
                        if sub in ("set_text", "set_image", "set_files", "set_html", "set_rtf", "clear"):
                            user_mutated_clipboard = True
                        res = gui_clipboard(action=sub, **step)
                    elif act == "clipboard":
                        sub = _pop_sub_action(
                            step,
                            "clipboard_action",
                            "get|get_text|set_text|get_image|set_image|set_files|get_html|set_html|get_rtf|set_rtf|clear",
                        )
                        if sub in ("set_text", "set_image", "set_files", "set_html", "set_rtf", "clear"):
                            user_mutated_clipboard = True
                        res = gui_clipboard(action=sub, **step)
                    elif act in SYSTEM_FLAT:
                        res = gui_system(action=act, **step)
                    elif act == "system":
                        sub = _pop_sub_action(
                            step,
                            "system_action",
                            "open_surface|list_notifications|dismiss_notification|dismiss_all_notifications|notification_action|get_volume|set_volume|get_brightness|set_brightness|switch_desktop|keep_awake|list_processes|list_monitors",
                        )
                        res = gui_system(action=sub, **step)
                    elif act == "get":
                        located = _resolve_batch_locator(step)
                        res = gui_get(**step)
                    elif act == "find":
                        res = gui_find(**step)
                    elif act == "find_image":
                        if "window_id" not in step and not step.get("screen") and last_window_id:
                            step["window_id"] = last_window_id
                        res = gui_find_image(**step)
                        if step.get("click") and isinstance(res, dict) and res.get("ok"):
                            cr = res.get("click_result") or {}
                            pt_wid = (cr.get("activated_window_id") if isinstance(cr, dict) else None) or step.get("window_id")
                            if not pt_wid:
                                ms = res.get("matches") or []
                                c_idx = int(step.get("index", 0) or 0)
                                if 0 <= c_idx < len(ms) and ms[c_idx].get("screen_center"):
                                    mx_c, my_c = ms[c_idx]["screen_center"]
                                    pt_wid = desktop.top_window_id_at_point(
                                        int(mx_c), int(my_c), exclude_hwnds=gui_overlay.own_overlay_hwnds()
                                    )
                            if isinstance(pt_wid, str) and pt_wid.startswith("w-"):
                                last_interacted_window_id = pt_wid
                                gui_overlay.register_task_window(pt_wid)
                    elif act == "ocr_find":
                        if "window_id" not in step and not step.get("screen") and last_window_id:
                            step["window_id"] = last_window_id
                        res = gui_ocr_find(**step)
                        if step.get("click") and isinstance(res, dict) and res.get("ok"):
                            cr = res.get("click_result") or {}
                            pt_wid = (cr.get("activated_window_id") if isinstance(cr, dict) else None) or step.get("window_id")
                            if not pt_wid:
                                ms = res.get("matches") or []
                                c_idx = int(step.get("index", 0) or 0)
                                if 0 <= c_idx < len(ms) and ms[c_idx].get("screen_center"):
                                    mx_c, my_c = ms[c_idx]["screen_center"]
                                    pt_wid = desktop.top_window_id_at_point(int(mx_c), int(my_c), exclude_hwnds=gui_overlay.own_overlay_hwnds())
                            if isinstance(pt_wid, str) and pt_wid.startswith("w-"):
                                last_interacted_window_id = pt_wid
                                gui_overlay.register_task_window(pt_wid)
                    elif act == "inspect_point":
                        res = gui_inspect_point(**step)
                    elif act == "extract_text":
                        res = gui_extract_text(**step)
                    elif act == "screenshot":
                        if (
                            "window_id" not in step
                            and not step.get("screen")
                            and not step.get("center")
                            and (last_window_id or last_interacted_window_id)
                        ):
                            step["window_id"] = last_window_id or last_interacted_window_id
                        if (
                            "max_width" not in step
                            and not step.get("region")
                            and not step.get("center")
                            and step.get("zoom") in (None, 1.0)
                        ):
                            step["max_width"] = 1440
                        meta, jpeg_bytes = _capture_screenshot_bytes(**step)
                        if jpeg_bytes is not None:
                            meta["image_index"] = len(captured_images)
                            captured_images.append(Image(data=jpeg_bytes, format="jpeg").to_image_content())
                        res = meta
                    else:
                        raise ValueError(f"Unsupported gui_batch action: {act}")

                    step_ok = bool(res.get("ok", True)) if isinstance(res, dict) else True
                    entry: dict[str, Any] = {"index": idx, "action": act, "ok": step_ok, "result": res}
                    if located:
                        entry["located"] = located
                    if used_prev:
                        entry["prev_resolved"] = True
                    if isinstance(res, dict) and res.get("user_interrupted"):
                        results.append(entry)
                        all_ok = False
                        cancelled_payload = dict(res)
                        break
                    if step_ok:
                        new_xy, new_ref = _extract_batch_prev_state(act, step, res, located)
                        if new_xy is not None:
                            prev_xy = new_xy
                        elif new_ref is not None and new_ref != prev_ref:
                            prev_xy = None
                        if new_ref is not None:
                            prev_ref = new_ref
                        results.append(entry)
                    else:
                        if step_on_error in ("continue", "ignore"):
                            entry["continued_on_error"] = True
                            ignored_errors += 1
                            results.append(entry)
                        elif step_on_error == "stop":
                            results.append(entry)
                            all_ok = False
                            break
                        else:
                            results.append(entry)
                            all_ok = False
                            if stop_on_error:
                                break
                except gui_overlay.UserCancelledError:
                    raise
                except Exception as exc:
                    err_entry: dict[str, Any] = {"index": idx, "action": act, "ok": False, "error": str(exc)}
                    if step_on_error in ("continue", "ignore"):
                        err_entry["continued_on_error"] = True
                        ignored_errors += 1
                        results.append(err_entry)
                    elif step_on_error == "stop":
                        results.append(err_entry)
                        all_ok = False
                        break
                    else:
                        results.append(err_entry)
                        all_ok = False
                        if stop_on_error:
                            break

                if delay_ms:
                    clamped = max(0, min(5000, int(delay_ms)))
                    if clamped > 0:
                        gui_overlay.interruptible_sleep(clamped / 1000.0)

            # Capture trailing screenshot WHILE this session still holds the Desktop Lease!
            if screenshot_after and cancelled_payload is None:
                try:
                    if screenshot_scope == "screen":
                        shot_wid = None
                    else:
                        shot_wid = screenshot_window_id or last_window_id or last_interacted_window_id
                        if shot_wid is None and screenshot_scope == "window":
                            fg_h = desktop.normalize_top_level_hwnd(desktop.foreground_window())
                            if fg_h and not desktop.is_shell_or_transient_hwnd(fg_h, exclude_hwnds=gui_overlay.own_overlay_hwnds()):
                                shot_wid = f"w-{fg_h}"
                    meta, jpeg_bytes = _capture_screenshot_bytes(
                        window_id=shot_wid,
                        screen=(shot_wid is None),
                        max_width=screenshot_max_width,
                        grid=screenshot_grid,
                    )
                    if jpeg_bytes is not None:
                        meta["image_index"] = len(captured_images)
                        captured_images.append(Image(data=jpeg_bytes, format="jpeg").to_image_content())
                    screenshot_after_meta = meta
                except gui_overlay.UserCancelledError:
                    raise
                except Exception as exc:
                    screenshot_after_meta = {"ok": False, "error": str(exc)}
        except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError) as exc:
            all_ok = False
            cancelled_payload = dict(exc.payload)
        finally:
            _AUDIT_CTX.depth = prev_audit_depth
            _AUDIT_CTX.session_id = prev_audit_sid
            if batch_clip_backup is not None and restore_clipboard and not user_mutated_clipboard:
                try:
                    with gui_assist._open_clipboard():
                        gui_assist._replace_open_clipboard(batch_clip_backup)
                    batch_clip_restored = True
                except Exception:
                    batch_clip_restored = False
            if _batch_op is not None and lease_acquired:
                try:
                    _batch_op.__exit__(None, None, None)
                except Exception:
                    pass

        if end_task and cancelled_payload is None:
            _best_effort_release_browser_wake()
        if lease_acquired and end_task and cancelled_payload is None:
            settle = 250 if gui_overlay.status(session_id=sid).get("hud_enabled") else 0
            end_res = gui_overlay.end_task(restore_focus=restore_focus, settle_ms=settle, session_id=sid)
            session_ended_flag = True
            focus_restored_immediate = bool(end_res.get("focus_restored"))
            focus_restore_reason = end_res.get("focus_restore_reason")
            restored_window_id = end_res.get("restored_window_id")
        elif lease_acquired and suspend_task and cancelled_payload is None:
            susp_res = gui_overlay.suspend_task(task=task, handoff_mode=handoff_mode, session_id=sid)
            task_suspended_flag = bool(susp_res.get("task_suspended", True))
        elif lease_acquired and restore_focus is True and cancelled_payload is None:
            focus_restored_immediate = gui_overlay.restore_origin_focus_now(session_id=sid)
        elif lease_acquired and restore_focus is False:
            gui_overlay.suppress_origin_focus_restore(session_id=sid)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    if prev_audit_depth == 0:
        end_wid = last_window_id or last_interacted_window_id or first_wid
        a_name, w_title, _ = _resolve_window_meta(end_wid, batch_app_name)
        acts_brief = ",".join(step_action_names[:8]) + ("…" if len(step_action_names) > 8 else "")
        err_code = (
            str(cancelled_payload.get("error_code"))
            if isinstance(cancelled_payload, dict) and cancelled_payload.get("error_code")
            else (None if all_ok else "BATCH_STEP_FAILED")
        )
        gui_audit.record_action(
            tool="gui_batch",
            session_id=sid,
            task=(task or gui_overlay.current_task(session_id=sid)),
            window_id=end_wid,
            window_title=w_title or batch_win_title,
            app_name=a_name or batch_app_name,
            summary=f"steps={len(steps)} completed={len(results)} actions=[{acts_brief}]",
            ok=all_ok,
            error_code=err_code,
            elapsed_ms=elapsed_ms,
        )

    summary: dict[str, Any] = {
        "ok": all_ok,
        "session_id": sid,
        "completed": len(results),
        "total": len(steps),
        "elapsed_ms": elapsed_ms,
        "results": results,
    }
    if ignored_errors > 0:
        summary["ignored_errors"] = ignored_errors
    if session_ended_flag is not None:
        summary["session_ended"] = session_ended_flag
    if task_suspended_flag is not None:
        summary["task_suspended"] = task_suspended_flag
        summary["handoff_mode"] = handoff_mode
    if focus_restored_immediate is not None:
        summary["focus_restored"] = focus_restored_immediate
    if focus_restore_reason is not None:
        summary["focus_restore_reason"] = focus_restore_reason
    if restored_window_id is not None:
        summary["restored_window_id"] = restored_window_id
    if cancelled_payload is not None:
        for k in (
            "error_code", "user_interrupted", "paused", "do_not_retry", "reason",
            "desktop_busy", "retryable", "holder_session_id", "holder_task",
            "holder_active_ops", "holder_session_active", "holder_held_seconds",
            "waited_ms", "queue_length", "error", "message",
        ):
            if k in cancelled_payload:
                summary[k] = cancelled_payload[k]
    if merge_clipboard:
        summary["clipboard_merged"] = True
        summary["clipboard_restored"] = batch_clip_restored
        if user_mutated_clipboard:
            summary["clipboard_preserved_batch_copy"] = True
    if screenshot_after_meta is not None:
        summary["screenshot_after"] = screenshot_after_meta
    if captured_images:
        summary["image_count"] = len(captured_images)

    return [TextContent(type="text", text=json.dumps(summary, ensure_ascii=False)), *captured_images]


def _script_screenshot_raw(**kwargs) -> tuple[dict[str, Any], Any]:
    meta, jpeg_bytes = _capture_screenshot_bytes(**kwargs)
    img_content = Image(data=jpeg_bytes, format="jpeg").to_image_content() if jpeg_bytes is not None else None
    return meta, img_content


def _script_annotate_raw(**kwargs) -> tuple[dict[str, Any], Any]:
    raw_list = gui_annotate(**kwargs)
    meta: dict[str, Any] = {"ok": False}
    img_content = None
    if isinstance(raw_list, list) and raw_list:
        first = raw_list[0]
        if hasattr(first, "text"):
            try:
                meta = json.loads(first.text)
            except ValueError:
                meta = {"ok": False, "raw": str(first.text)[:300]}
        elif isinstance(first, dict):
            meta = first
        if len(raw_list) > 1:
            img_content = raw_list[1]
    return meta, img_content


def _build_script_bindings() -> dict[str, Any]:
    """Resolve current tool callables dynamically (supports unit-test monkeypatching & hot-reload)."""
    return {
        "list_windows": gui_list_windows,
        "window_action": gui_window_action,
        "snapshot": gui_snapshot,
        "find": gui_find,
        "get": gui_get,
        "extract_text": gui_extract_text,
        "ocr_find": gui_ocr_find,
        "find_image": gui_find_image,
        "inspect_point": gui_inspect_point,
        "click": gui_click,
        "check": gui_check,
        "interact": gui_interact,
        "mouse_click": gui_mouse_click,
        "press": gui_press,
        "smart_input": gui_smart_input,
        "scroll": gui_scroll,
        "drag": gui_drag,
        "wait": gui_wait,
        "wait_impl": _gui_wait_impl,
        "handle_file_dialog": _handle_file_dialog_impl,
        "clipboard": gui_clipboard,
        "system": gui_system,
        "cdp": gui_browser_cdp,
        "office": gui_office,
        "screenshot_raw": _script_screenshot_raw,
        "annotate_raw": _script_annotate_raw,
    }


@mcp.tool(annotations=WRITE, structured_output=False)
def gui_script(
    code: Annotated[
        str,
        Field(
            description=(
                "Restricted Python code to run in this session's persistent namespace. "
                "End with top-level `return <json_value>` to return compact structured results. "
                "Pass `''` only when using `options={'inspect_vars': True}` or `options={'reset': True}`."
            )
        ),
    ],
    task: Annotated[
        str,
        Field(
            description=(
                "Required 2-8 word summary of the current user goal displayed live on the top HUD pill "
                "(e.g. '投递字节算法岗', '填写导出表格', '检查网页表单'). Never leave blank."
            )
        ),
    ],
    session_id: Annotated[
        str | None,
        Field(description="Session namespace & Desktop Lease ID (reuse the same ID across turns to share variables)."),
    ] = None,
    keep_session: Annotated[
        bool,
        Field(
            description=(
                "Set True ONLY on intermediate turns of a multi-turn task when more GUI turns will follow "
                "(holds Desktop Lease & HUD across thinking gaps; auto-switches pill to thinking state after 1.5s "
                "and fades out the full-screen border aura after 9s of foreground idle). Leave False for one-shot tasks."
            )
        ),
    ] = False,
    end_task: Annotated[
        bool,
        Field(
            description=(
                "Set True on the final turn of a multi-turn task to immediately release the Desktop Lease, "
                "fade out the HUD, and restore user focus."
            )
        ),
    ] = False,
    timeout_s: Annotated[
        float,
        Field(description="Hard execution timeout in seconds (default 30.0, max 120.0)."),
    ] = 30.0,
    options: Annotated[
        dict[str, Any] | None,
        Field(
            description=(
                "Optional low-frequency settings dict. Allowed keys: "
                "restore_focus (bool|None), lease_wait_ms (int), max_actions (int, 1-200, default 60), "
                "handoff_mode ('external'|'user_assist'), inspect_vars (bool, with code=''), "
                "reset (bool), suspend_task (bool)."
            )
        ),
    ] = None,
) -> list:
    """
    Execute stateful, sandboxed Python automation code in one turn with automatic per-session variable persistence.

    Best practice: always pass a concise 2-8 word `task` (displayed live on the top HUD pill), combine inspection,
    fallback branches (`gui.find_one(...) or gui.ocr_one(...)`), loops, and actions into ONE script, and return
    compact JSON via `return {...}`. Use `gui.set_task("...")` / `gui.status("...")` mid-script to refresh the HUD pill.

    Injected `gui` facade (every call returns a dict-like `GuiResult` supporting both `r["k"]` and `r.k`):
    - Live HUD: `gui.set_task("...")`, `gui.status("...")` (non-mutating, updates top pill live without taking Desktop Lease)
    - Windows: `gui.windows(app=None) -> list[.id,.title,.app,.bounds]`, `gui.list_windows(app=None)`,
      `gui.launch(app) -> .window_id`, `gui.focus(wid)`, `gui.close(wid)`, `gui.window_action(action, wid, ...)`
    - Read/Find: `gui.extract_text(wid) -> .text,.links`,
      `gui.find_one(wid, name=..., role=..., native_id=..., region=..., max_depth=..., ocr_fallback=...) -> .ref/.x/.y | None`,
      `gui.find(wid, ...) -> .matches`, `gui.ocr_one(query, wid) -> .x/.y/.text | None`, `gui.ocr_find(query, wid) -> .matches`,
      `gui.get(ref_or_elem, property="text"|"bounds") -> .value`, `gui.snapshot(wid)`,
      `gui.screenshot(wid, center=..., region=..., zoom=...)`, `gui.annotate(wid, region=..., zoom=...)`, `gui.inspect_point(x, y)`
    - Act: `gui.click(elem_or_ref | x, y | name=..., window_id=wid)`, `gui.mouse_click(x, y, wid)`,
      `gui.ocr_click(query, wid, offset_x=0, offset_y=0, timeout_ms=0)`, `gui.check(elem_or_ref, checked=True)`,
      `gui.input(text, window_id=wid, ref=..., clear=False, press_enter=False)`, `gui.press(key, wid)`,
      `gui.scroll(direction, amount=3, window_id=wid)`, `gui.drag(from_x, from_y, to_x, to_y, window_id=wid)`,
      `gui.wait(ms=..., ocr_appear=..., screen=True, element_appear=...)`, `gui.handle_file_dialog(file_path=...)`, `gui.sleep(sec)`
    - Browser (background Extension/CDP, zero Desktop Lease unless `activate_tab(..., focus_window=True)`):
      `gui.cdp(action, ...)` accepts forgiving aliases (`js`->`expression`, `files`/`file_path`->`file_paths`, `option`->`option_text`, `wait`->`wait_until`):
      - `gui.cdp("navigate", tab_id=tid, url="https://...", wait_until="domcontentloaded", force=True)`
      - `gui.cdp("select_option", tab_id=tid, label="期望城市", option_text=["北京", "上海"], multiple=True)`
      - `gui.cdp("eval_js", tab_id=tid, js="(async () => { ... })()", timeout_ms=8000)`
      - Also supports `snapshot_form`, `fill`, `click`/`click_text` (returns `opened_tabs`), `set_date`, `wait_for`, `set_files`, `dismiss_dialog`.
    - Misc: `gui.clipboard_get()`, `gui.clipboard_set(text)`, `gui.system(action, ...)`
    - Office (background COM, zero focus steal / clipboard touch): `gui.office.status()`,
      `gui.office.excel_read(...) -> .values (2D list), .rows (int), .formulas`,
      `gui.office.excel_write/format/save(...)`, `gui.office.word_read/replace/insert/save(...)`,
      `gui.office.ppt_read/write/add_slide/save(...)`

    Guardrails: allows safe builtins + `re`/`json`/`math`/`time`/`datetime`/`collections`/`itertools`
    (blocks `os`/`subprocess`/`open`/`eval`/`exec`/underscore escapes); enforces `timeout_s`, `max_actions`,
    <10ms physical `Esc` abort, lazy Desktop Lease on first foreground mutating call, and redacted `audit.jsonl` logging.
    """
    opts: dict[str, Any] = {}
    if options is not None:
        if not isinstance(options, dict):
            raise ValueError("`options` must be a dict/object when provided.")
        unknown_opts = set(options.keys()) - _GUI_SCRIPT_OPTION_KEYS
        if unknown_opts:
            raise ValueError(
                f"Unknown gui_script options key(s): {sorted(unknown_opts)}. "
                f"Allowed keys: {sorted(_GUI_SCRIPT_OPTION_KEYS)}."
            )
        opts = dict(options)

    reset = bool(opts.get("reset", False))
    inspect_vars = bool(opts.get("inspect_vars", False))
    max_actions = int(opts.get("max_actions", 60))
    if not 1 <= max_actions <= 200:
        raise ValueError("options.max_actions must be between 1 and 200.")
    restore_focus = opts.get("restore_focus", None)
    if restore_focus is not None and not isinstance(restore_focus, bool):
        raise ValueError("options.restore_focus must be a boolean or None.")
    suspend_task = bool(opts.get("suspend_task", False))
    handoff_mode = str(opts.get("handoff_mode", "external"))
    if handoff_mode not in ("external", "user_assist"):
        raise ValueError("options.handoff_mode must be 'external' or 'user_assist'.")
    lease_wait_ms = opts.get("lease_wait_ms", None)
    if lease_wait_ms is not None:
        lease_wait_ms = int(lease_wait_ms)

    sid = _resolve_session_id(session_id)
    has_code = isinstance(code, str) and bool(code.strip())
    raw_task = str(task or "").strip()

    if not has_code:
        if reset:
            res = gui_script_engine.reset_session(sid)
            if inspect_vars:
                res["var_count"] = 0
            return [TextContent(type="text", text=json.dumps(res, ensure_ascii=False))]
        if inspect_vars:
            res = gui_script_engine.get_session_vars(sid)
            return [TextContent(type="text", text=json.dumps(res, ensure_ascii=False))]
        raise ValueError("Provide Python `code` to execute, or pass `options={'inspect_vars': True}` / `options={'reset': True}`.")

    if gui_overlay.is_paused():
        try:
            gui_overlay.check_cancelled()
        except gui_overlay.UserCancelledError as exc:
            gui_audit.record_action(
                tool="gui_script",
                session_id=sid,
                task=(raw_task or gui_overlay.current_task(session_id=sid)),
                summary=f"code_len={len(code)} blocked",
                ok=False,
                error_code=str(exc.payload.get("error_code") or "USER_CANCELLED"),
                elapsed_ms=0.0,
            )
            return [TextContent(type="text", text=json.dumps(exc.payload, ensure_ascii=False))]

    # Record task title on the session without grabbing foreground Desktop Lease so calm background
    # pills and audit logs always show the user's goal even for pure background CDP/Office scripts.
    if raw_task:
        gui_overlay.set_task(raw_task, session_id=sid)

    prev_audit_depth = getattr(_AUDIT_CTX, "depth", 0)
    prev_audit_sid = getattr(_AUDIT_CTX, "session_id", None)
    lease_op = None
    lease_acquired = False
    focus_restored_immediate: bool | None = None
    focus_restore_reason: str | None = None
    restored_window_id: str | None = None
    session_ended_flag: bool | None = None
    task_suspended_flag: bool | None = None

    def _ensure_mutating_lease(label: str, wid: str | None, app_name: str | None) -> None:
        nonlocal lease_op, lease_acquired
        if lease_acquired:
            if wid:
                gui_overlay.register_task_window(wid, session_id=sid)
            return
        _, _, app_hint = _resolve_window_meta(wid, app_name)
        eff_lease_task = _resolve_fallback_task(
            raw_task or gui_overlay.current_task(session_id=sid),
            app_hint=app_hint,
            default="桌面脚本任务",
        )
        lease_op = gui_overlay.operation(
            label,
            mutating=True,
            show_hud=True,
            task=eff_lease_task,
            app_hint=app_hint or None,
            suppress_focus_restore=(restore_focus is False),
            keep_session=bool(keep_session or suspend_task or end_task),
            session_id=sid,
            lease_wait_ms=lease_wait_ms,
        )
        lease_op.__enter__()
        lease_acquired = True
        if wid:
            gui_overlay.register_task_window(wid, session_id=sid)

    prev_escalate = getattr(_AUDIT_CTX, "on_escalate_mutating", None)
    escalated_mutating_count = 0

    def _escalate_mutating(label: str, wid: str | None, app_name: str | None) -> None:
        nonlocal escalated_mutating_count
        _ensure_mutating_lease(label, wid, app_name)
        escalated_mutating_count += 1

    with _NO_LOCK:
        _AUDIT_CTX.depth = prev_audit_depth + 1
        _AUDIT_CTX.session_id = sid
        _AUDIT_CTX.on_escalate_mutating = _escalate_mutating
        try:
            exec_res = gui_script_engine.execute_script(
                code=code,
                session_id=sid,
                bindings=_build_script_bindings(),
                reset=reset,
                timeout_s=timeout_s,
                max_actions=max_actions,
                on_before_mutating=_ensure_mutating_lease,
            )
            if escalated_mutating_count:
                exec_res["mutating_count"] = int(exec_res.get("mutating_count", 0)) + escalated_mutating_count
        finally:
            _AUDIT_CTX.depth = prev_audit_depth
            _AUDIT_CTX.session_id = prev_audit_sid
            _AUDIT_CTX.on_escalate_mutating = prev_escalate
            if lease_op is not None and lease_acquired:
                try:
                    lease_op.__exit__(None, None, None)
                except Exception:
                    pass

        cancelled_payload = exec_res.get("cancelled_payload")
        if cancelled_payload is None:
            if end_task:
                _best_effort_release_browser_wake()
            if end_task and (lease_acquired or gui_overlay.is_session_active(session_id=sid) or gui_overlay.is_big_task_active(session_id=sid)):
                settle = 250 if gui_overlay.status(session_id=sid).get("hud_enabled") else 0
                end_res = gui_overlay.end_task(restore_focus=restore_focus, settle_ms=settle, session_id=sid)
                session_ended_flag = True
                focus_restored_immediate = bool(end_res.get("focus_restored"))
                focus_restore_reason = end_res.get("focus_restore_reason")
                restored_window_id = end_res.get("restored_window_id")
            elif suspend_task and (lease_acquired or gui_overlay.is_session_active(session_id=sid) or gui_overlay.is_big_task_active(session_id=sid)):
                susp_res = gui_overlay.suspend_task(task=task, handoff_mode=handoff_mode, session_id=sid)
                task_suspended_flag = bool(susp_res.get("task_suspended", True))
            elif lease_acquired and restore_focus is True:
                focus_restored_immediate = gui_overlay.restore_origin_focus_now(session_id=sid)
            elif lease_acquired and restore_focus is False:
                gui_overlay.suppress_origin_focus_restore(session_id=sid)

    action_names = exec_res.get("action_names") or []
    if prev_audit_depth == 0:
        end_wid = exec_res.get("last_window_id")
        end_app = exec_res.get("last_app")
        a_name, w_title, _ = _resolve_window_meta(end_wid, end_app)
        calls_brief = ",".join(action_names[:8]) + ("…" if len(action_names) > 8 else "")
        audit_summary = (
            f"code_len={len(code)} actions={exec_res.get('action_count', 0)} "
            f"mutating={exec_res.get('mutating_count', 0)}"
            + (f" calls=[{calls_brief}]" if calls_brief else "")
        )
        gui_audit.record_action(
            tool="gui_script",
            session_id=sid,
            task=(task or gui_overlay.current_task(session_id=sid)),
            window_id=end_wid,
            window_title=w_title,
            app_name=a_name or end_app,
            summary=audit_summary,
            ok=bool(exec_res.get("ok")),
            error_code=exec_res.get("error_code"),
            elapsed_ms=exec_res.get("elapsed_ms"),
        )

    attached_images = exec_res.get("attached_images") or []
    summary: dict[str, Any] = {
        "ok": bool(exec_res.get("ok")),
        "session_id": sid,
        "result": exec_res.get("result"),
        "action_count": int(exec_res.get("action_count", 0)),
        "mutating_count": int(exec_res.get("mutating_count", 0)),
        "vars": exec_res.get("vars") or {},
        "elapsed_ms": exec_res.get("elapsed_ms"),
    }
    if exec_res.get("stdout"):
        summary["stdout"] = exec_res["stdout"]
    if exec_res.get("reset"):
        summary["reset"] = True
    if not summary["ok"]:
        summary["error_code"] = exec_res.get("error_code") or "SCRIPT_RUNTIME_ERROR"
        summary["error"] = exec_res.get("error") or "Script execution failed."
    if session_ended_flag is not None:
        summary["session_ended"] = session_ended_flag
    if task_suspended_flag is not None:
        summary["task_suspended"] = task_suspended_flag
        summary["handoff_mode"] = handoff_mode
    if focus_restored_immediate is not None:
        summary["focus_restored"] = focus_restored_immediate
    if focus_restore_reason is not None:
        summary["focus_restore_reason"] = focus_restore_reason
    if restored_window_id is not None:
        summary["restored_window_id"] = restored_window_id
    cancelled_payload = exec_res.get("cancelled_payload")
    if isinstance(cancelled_payload, dict):
        for k in (
            "error_code", "user_interrupted", "paused", "do_not_retry", "reason",
            "desktop_busy", "retryable", "holder_session_id", "holder_task",
            "holder_active_ops", "holder_session_active", "holder_held_seconds",
            "waited_ms", "queue_length", "message",
        ):
            if k in cancelled_payload:
                summary[k] = cancelled_payload[k]
    if attached_images:
        summary["image_count"] = len(attached_images)

    return [TextContent(type="text", text=json.dumps(summary, ensure_ascii=False)), *attached_images]


@mcp.tool(annotations=WRITE)
@_safety_guard(
    lambda a: f"系统 {a.get('action') or ''}",
    mutating=lambda a: str(a.get("action") or "") not in (
        "list_notifications", "get_volume", "get_brightness", "list_processes", "list_monitors",
    ),
)
def gui_system(
    action: SystemAction,
    surface: SystemSurface | None = None,
    app: str | None = None,
    text: str | None = None,
    index: int | None = None,
    action_name: str | None = None,
    expected_app: str | None = None,
    expected_title: str | None = None,
    limit: int = 20,
    level: int | None = None,
    mute: bool | None = None,
    direction: str | None = None,
    enabled: bool = True,
    keep_display: bool = True,
    name: str | None = None,
    notification_id: int | None = None,
) -> dict:
    """
    Operate Windows 11 shell surfaces, headless notifications, and OS controls:
    - `open_surface`: open start-menu, taskbar, system-tray, system-tray-overflow (localized ZH/EN), action-center (Win+N), or quick-settings (Win+A).
    - `list_notifications` / `dismiss_notification` / `dismiss_all_notifications`: headless WinRT UserNotificationListener (zero UI flicker; auto-fallback to driver).
    - `notification_action`: invoke a button/action on a notification by 1-based index.
    - `get_volume` / `set_volume(level=0..100, mute=bool)`: Core Audio master volume & mute.
    - `get_brightness` / `set_brightness(level=0..100)`: WMI internal display brightness.
    - `switch_desktop(direction='left'|'right'|'new'|'close'|'overview')`: Windows virtual desktop switching.
    - `keep_awake(enabled=True/False, keep_display=True)`: prevent/allow system sleep via SetThreadExecutionState.
    - `list_processes(name=..., limit=50)`: read-only process status & memory snapshot.
    - `list_monitors`: physical geometry & work_area for all connected displays.
    """
    with _NO_LOCK:
        _require_desktop()
        if action == "open_surface":
            if not surface:
                raise ValueError("Specify surface ('start-menu', 'taskbar', 'system-tray', 'system-tray-overflow', 'action-center', 'quick-settings').")
            return win_system.open_shell_surface(surface, _driver)

        if action == "list_notifications":
            if not 1 <= limit <= 100:
                raise ValueError("limit must be between 1 and 100.")
            headless = win_system.list_notifications_headless(limit=limit, app=app, text=text)
            if headless.get("ok"):
                return headless
            cmd = ["--headed", "list-notifications", "--limit", str(limit)]
            if app:
                cmd += ["--app", app]
            if text:
                cmd += ["--text", text]

            def _headed_list_notifications() -> dict:
                res = _driver(*cmd, retry_transient=True)
                if not res.get("ok"):
                    res["headless_attempt"] = headless
                return res

            t0_h = time.perf_counter()
            cur_depth = getattr(_AUDIT_CTX, "depth", 0)
            cur_sid = getattr(_AUDIT_CTX, "session_id", None) or _resolve_session_id(None)
            escalator = getattr(_AUDIT_CTX, "on_escalate_mutating", None)
            if callable(escalator):
                try:
                    escalator("系统 list_notifications", None, app)
                except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError) as exc:
                    headed_res = dict(exc.payload)
                    return headed_res
            headed_res = _run_guarded(
                "系统 list_notifications",
                _headed_list_notifications,
                mutating=True,
                show_hud=True,
                suppress_focus_restore=False,
                session_id=cur_sid,
            )
            if cur_depth <= 1:
                ok_val = bool(headed_res.get("ok", True)) if isinstance(headed_res, dict) else True
                base_sum = gui_audit.redact_summary(
                    "gui_system",
                    {"action": "list_notifications", "app": app, "limit": limit},
                )
                gui_audit.record_action(
                    tool="gui_system",
                    session_id=cur_sid,
                    task=gui_overlay.current_task(session_id=cur_sid),
                    window_id=None,
                    window_title=None,
                    app_name=app,
                    summary=f"{base_sum} (headed_fallback)" if base_sum else "action=list_notifications (headed_fallback)",
                    ok=ok_val,
                    error_code=None if ok_val else _extract_error_code(headed_res),
                    elapsed_ms=(time.perf_counter() - t0_h) * 1000.0,
                )
            return headed_res

        if action == "dismiss_notification":
            if (index is None or index < 1) and (notification_id is None or notification_id <= 0):
                raise ValueError("Specify 1-based notification index >= 1 (or notification_id).")
            if not expected_app and not expected_title:
                headless = win_system.dismiss_notification_headless(index=index, notification_id=notification_id)
                if headless.get("ok"):
                    return headless
            if index is None or index < 1:
                raise ValueError("Specify 1-based notification index >= 1 for UI fallback.")
            cmd = ["--headed", "dismiss-notification", str(index)]
            if expected_app:
                cmd += ["--expected-app", expected_app]
            if expected_title:
                cmd += ["--expected-title", expected_title]
            return _driver(*cmd)

        if action == "dismiss_all_notifications":
            headless = win_system.dismiss_all_notifications_headless(app=app, text=text)
            if headless.get("ok"):
                return headless
            cmd = ["--headed", "dismiss-all-notifications"]
            if app:
                cmd += ["--app", app]
            return _driver(*cmd)

        if action == "notification_action":
            if index is None or index < 1 or not action_name:
                raise ValueError("Specify 1-based index >= 1 and action_name.")
            cmd = ["--headed", "notification-action", str(index), action_name]
            if expected_app:
                cmd += ["--expected-app", expected_app]
            if expected_title:
                cmd += ["--expected-title", expected_title]
            return _driver(*cmd)

        if action == "get_volume":
            return win_system.get_volume()
        if action == "set_volume":
            return win_system.set_volume(level=level, mute=mute)
        if action == "get_brightness":
            return win_system.get_brightness()
        if action == "set_brightness":
            if level is None:
                raise ValueError("Specify level (0-100) for action='set_brightness'.")
            return win_system.set_brightness(level=level)
        if action == "switch_desktop":
            if not direction:
                raise ValueError("Specify direction ('left', 'right', 'new', 'close', 'overview') for action='switch_desktop'.")
            return win_system.switch_virtual_desktop(direction)
        if action == "keep_awake":
            return win_system.set_keep_awake(enabled=enabled, keep_display=keep_display)
        if action == "list_processes":
            return win_system.list_processes(name=name or app, limit=limit)
        if action == "list_monitors":
            mons = vision_tools.list_monitors()
            return {"ok": True, "count": len(mons), "monitors": mons}

        raise ValueError(f"Unsupported gui_system action: {action}")


_CHROMIUM_NO_OCCLUSION_ARGS = (
    "--disable-features=CalculateNativeWinOcclusion",
    "--disable-backgrounding-occluded-windows",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
)

_BROWSER_WRITE_ACTIONS = frozenset(
    {
        "new_tab",
        "activate_tab",
        "close_tab",
        "navigate",
        "click",
        "click_text",
        "fill",
        "select_option",
        "set_date",
        "set_files",
        "dismiss_dialog",
        "wake_tab",
        "release_wake",
        "eval_js",
    }
)


def _best_effort_release_browser_wake() -> None:
    """Silently stop any active background wake_tab session so Chrome's debug bar vanishes immediately on end_task."""
    try:
        cdp_bridge.release_wake_all_silent()
    except Exception:
        pass
    try:
        if browser_ext_bridge.is_connected():
            browser_ext_bridge.call("release_wake", {}, timeout_s=0.4)
    except Exception:
        pass


def _extract_candidate_bounds(win: dict[str, Any]) -> tuple[float, float, float, float] | None:
    b = win.get("bounds")
    if isinstance(b, dict):
        try:
            x = float(b.get("x", b.get("left")))
            y = float(b.get("y", b.get("top")))
            w = float(b.get("width", b.get("w")))
            h = float(b.get("height", b.get("h")))
            return (x, y, w, h)
        except (TypeError, ValueError):
            return None
    if isinstance(b, (list, tuple)) and len(b) >= 4:
        try:
            return (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
        except (TypeError, ValueError):
            return None
    return None


def _find_browser_window_id(
    browser_label: str,
    *,
    tab_title: str | None = None,
    window_bounds: dict[str, Any] | None = None,
) -> str | None:
    """
    Locate the best matching OS top-level window for Chrome/Edge using 3-tier disambiguation:
      1) Case-insensitive title prefix/substring match against `tab_title` (OS window title
         updates immediately to "<tab_title> - Google Chrome / Microsoft Edge" after activate_tab)
      2) DPI-aware bounds proximity against `window_bounds` from chrome.windows.get
      3) Fallback to already-focused browser window, then first visible window.
    """
    app_hint = "msedge" if "edge" in str(browser_label or "").lower() else "chrome"
    candidates: list[dict[str, Any]] = []
    try:
        ok_w, wins, _ = _list_live_windows(app=app_hint)
        if ok_w and wins:
            candidates = [w for w in wins if isinstance(w, dict) and w.get("id")]
    except Exception:
        candidates = []

    if not candidates:
        try:
            raw_top = desktop.visible_top_windows()
            preferred: list[dict[str, Any]] = []
            generic: list[dict[str, Any]] = []
            want_tok = "edge" if app_hint == "msedge" else "chrome"
            for w in raw_top:
                cls = str(w.get("class_name") or "")
                ttl = str(w.get("title") or "")
                if not cls.startswith("Chrome_WidgetWin") or not ttl:
                    continue
                if want_tok in ttl.lower():
                    preferred.append(w)
                elif "chrome" in ttl.lower() or "edge" in ttl.lower():
                    generic.append(w)
            candidates = preferred or generic
        except Exception:
            candidates = []

    if not candidates:
        return None

    pool = list(candidates)

    # Tier 1: title match (prefix preferred over substring)
    needle = str(tab_title or "").strip().casefold()
    if needle:
        prefix_hits = [w for w in pool if str(w.get("title") or "").strip().casefold().startswith(needle)]
        if prefix_hits:
            pool = prefix_hits
        else:
            sub_hits = [w for w in pool if needle in str(w.get("title") or "").casefold()]
            if sub_hits:
                pool = sub_hits

    if len(pool) == 1:
        return str(pool[0].get("id") or "") or None

    # Tier 2: DPI-aware bounds proximity when multiple candidates remain
    if isinstance(window_bounds, dict):
        try:
            el = float(window_bounds["left"])
            et = float(window_bounds["top"])
            ew = float(window_bounds["width"])
            eh = float(window_bounds["height"])
            scales = (1.0, 1.25, 1.5, 1.75, 2.0)
            scored: list[tuple[float, dict[str, Any]]] = []
            for w in pool:
                cb = _extract_candidate_bounds(w)
                if cb is None:
                    continue
                cx, cy, cw, ch = cb
                best_dist = min(
                    abs(cx - el * s) + abs(cy - et * s) + abs(cw - ew * s) + abs(ch - eh * s)
                    for s in scales
                )
                scored.append((best_dist, w))
            if scored:
                scored.sort(key=lambda pair: pair[0])
                return str(scored[0][1].get("id") or "") or None
        except (KeyError, TypeError, ValueError):
            pass

    # Tier 3: prefer focused browser window, else first candidate
    fg_match = next((w for w in pool if w.get("is_focused")), None)
    return str((fg_match or pool[0]).get("id") or "") or None


def _focus_browser_window_win32(
    browser_label: str,
    *,
    tab_title: str | None = None,
    window_bounds: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Bring the target Chrome/Edge OS window to the foreground via elevated Win32
    `desktop.force_focus_window` (bypasses Windows ForegroundLockTimeout) and verify
    against actual `desktop.foreground_window()`.
    """
    target_wid = _find_browser_window_id(
        browser_label,
        tab_title=tab_title,
        window_bounds=window_bounds,
    )
    if not target_wid:
        return {
            "focused": False,
            "window_id": None,
            "focus_method": None,
            "focus_warning": "browser_window_not_found",
        }

    target_hwnd = desktop.hwnd_from_id(target_wid)
    try:
        fg_now = int(desktop.foreground_window() or 0)
    except Exception:
        fg_now = 0
    try:
        is_min = bool(desktop.is_minimized(target_wid))
    except Exception:
        is_min = False

    if target_hwnd and fg_now == target_hwnd and not is_min:
        return {
            "focused": True,
            "window_id": target_wid,
            "focus_method": "already_foreground",
            "focus_warning": None,
        }

    ok_focus = False
    try:
        ok_focus = bool(desktop.force_focus_window(target_wid))
    except Exception:
        ok_focus = False

    if ok_focus:
        return {
            "focused": True,
            "window_id": target_wid,
            "focus_method": "win32_force_focus",
            "focus_warning": None,
        }
    return {
        "focused": False,
        "window_id": target_wid,
        "focus_method": None,
        "focus_warning": "win32_force_focus_failed",
    }


def _apply_activate_tab_focus_win32(
    res: dict[str, Any],
    *,
    browser_label: str,
    tab_id: str | None,
    tab_title_hint: str | None,
    port: int | None,
    via_extension: bool,
    sid: str | None,
) -> dict[str, Any]:
    """
    For `activate_tab(..., focus_window=True)`, elevate focus via Win32 `force_focus_window`
    so Windows ForegroundLockTimeout never silently blocks bringing Chrome/Edge to the front,
    then wait briefly (~60-250ms) for Chromium's `document.hidden` to flip false on http(s) tabs.
    Always preserves `ok=True, activated=True` if tab activation itself succeeded.
    """
    if not isinstance(res, dict) or not res.get("ok"):
        return res

    eff_title = str(res.get("tab_title") or tab_title_hint or "").strip() or None
    w_bounds = res.get("window_bounds") if isinstance(res.get("window_bounds"), dict) else None
    f_res = _focus_browser_window_win32(
        browser_label,
        tab_title=eff_title,
        window_bounds=w_bounds,
    )
    res["window_focused"] = bool(f_res["focused"])
    res["window_id"] = f_res.get("window_id")
    res["focus_method"] = f_res.get("focus_method")
    if f_res.get("focus_warning"):
        res["focus_warning"] = f_res["focus_warning"]

    if f_res["focused"] and f_res.get("window_id"):
        try:
            gui_overlay.register_task_window(f_res["window_id"], session_id=sid)
        except Exception:
            pass

    # Wait briefly for Chromium compositor to flip document.hidden true -> false after force_focus
    t_url = str(res.get("tab_url") or "")
    if f_res.get("focus_method") == "win32_force_focus" and t_url.lower().startswith(("http://", "https://")):
        eff_tid = str(res.get("tab_id") or tab_id or "")
        deadline = time.monotonic() + 0.26
        last_hidden: bool | None = None
        for attempt in range(3):
            gui_overlay.interruptible_sleep(0.06 if attempt == 0 else 0.07)
            if via_extension:
                try:
                    p_res = browser_ext_bridge.call(
                        "probe_hidden",
                        {"tab_id": eff_tid, "timeout_ms": 250},
                        timeout_s=0.6,
                    )
                    if isinstance(p_res, dict) and p_res.get("ok") and "tab_hidden" in p_res:
                        last_hidden = bool(p_res["tab_hidden"])
                        if not last_hidden:
                            break
                    else:
                        # Older/mocked extension without probe_hidden -> brief settle only
                        break
                except Exception:
                    break
            else:
                try:
                    ev = cdp_bridge.eval_js(
                        "Boolean(document.hidden)",
                        port=port,
                        tab_id=eff_tid or None,
                        await_promise=False,
                        timeout_ms=500,
                    )
                    if isinstance(ev, dict) and ev.get("ok") and isinstance(ev.get("value"), bool):
                        last_hidden = bool(ev["value"])
                        if not last_hidden:
                            break
                    else:
                        break
                except Exception:
                    break
            if time.monotonic() >= deadline:
                break
        if last_hidden is not None:
            res["tab_hidden"] = last_hidden
    return res


def _dismiss_browser_dialog_win32_fallback(
    browser_label: str = "Chrome",
    tab_id: str | None = None,
    accept: bool = True,
    prompt_text: str | None = None,
    reason: str = "extension_timeout",
) -> dict[str, Any]:
    """
    Fast (100-300ms) Win32 native fallback when chrome.debugger is blocked by an already-open
    synchronous JS modal dialog (alert/confirm/prompt/beforeunload):
      1) Best-effort activate target tab (browser-process API, does not block on renderer)
      2) Focus the browser window via Win32 force_focus_window
      3) Type prompt_text (if any) and press Enter (accept=True) or Escape (accept=False)
      4) Restore previous foreground window if it was a different app.
    """
    t0 = time.perf_counter()
    orig_fg = 0
    try:
        orig_fg = int(desktop.foreground_window() or 0)
    except Exception:
        orig_fg = 0

    act_title: str | None = None
    act_bounds: dict[str, Any] | None = None
    if tab_id and browser_ext_bridge.is_connected():
        try:
            act_res = browser_ext_bridge.call("activate_tab", {"tab_id": str(tab_id)}, timeout_s=1.2)
            if isinstance(act_res, dict):
                act_title = str(act_res.get("tab_title") or "").strip() or None
                if isinstance(act_res.get("window_bounds"), dict):
                    act_bounds = act_res["window_bounds"]
        except Exception:
            pass

    target_wid = _find_browser_window_id(
        browser_label,
        tab_title=act_title,
        window_bounds=act_bounds,
    )

    if not target_wid:
        return {
            "ok": False,
            "bridge": "win32_fallback",
            "error_code": "BROWSER_WINDOW_NOT_FOUND",
            "fallback_reason": reason,
            "error": f"Could not find a visible {browser_label} window for Win32 dialog dismiss fallback.",
        }

    if not desktop.force_focus_window(target_wid):
        return {
            "ok": False,
            "bridge": "win32_fallback",
            "window_id": target_wid,
            "fallback_reason": reason,
            "error": f"Failed to focus {browser_label} window {target_wid} to dismiss native dialog.",
        }

    gui_overlay.interruptible_sleep(0.08)
    if prompt_text is not None and accept:
        win32_input.type_unicode(str(prompt_text))
        gui_overlay.interruptible_sleep(0.06)

    key_name = "enter" if accept else "escape"
    key_res = win32_input.press_key(key_name)
    gui_overlay.interruptible_sleep(0.12)

    # Verify via fast liveness probe that the tab is now genuinely unblocked
    verified_unblocked: bool | None = None
    if tab_id and browser_ext_bridge.is_connected():
        try:
            p_res = browser_ext_bridge.call(
                "probe_blocked",
                {"tab_id": str(tab_id), "timeout_ms": 800},
                timeout_s=1.8,
            )
            if isinstance(p_res, dict) and p_res.get("ok"):
                verified_unblocked = not bool(p_res.get("blocked"))
        except Exception:
            verified_unblocked = None

    target_hwnd = desktop.hwnd_from_id(target_wid)
    restored_focus = False
    if orig_fg and orig_fg != target_hwnd:
        try:
            if desktop.is_window(orig_fg) and desktop.is_window_visible(orig_fg) and not desktop.is_iconic(orig_fg):
                restored_focus = bool(desktop.force_focus_window(f"w-{orig_fg}"))
        except Exception:
            pass

    key_ok = bool(key_res.get("ok", True)) if isinstance(key_res, dict) else True
    out: dict[str, Any] = {
        "ok": key_ok and (verified_unblocked is not False),
        "bridge": "win32_fallback",
        "method": "win32_key_dismiss",
        "dismissed": key_ok and (verified_unblocked is not False),
        "accept": bool(accept),
        "key": key_name,
        "window_id": target_wid,
        "tab_id": tab_id,
        "focus_restored": restored_focus,
        "fallback_reason": reason,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
    }
    if verified_unblocked is not None:
        out["verified_unblocked"] = verified_unblocked
        if not verified_unblocked:
            out["error_code"] = "DIALOG_STILL_BLOCKING"
            out["error"] = "Sent Win32 dismiss key, but the browser tab still appears blocked by a dialog (another dialog may have opened)."
    return out


def _should_win32_fallback_dismiss(res: dict[str, Any]) -> bool:
    if not isinstance(res, dict) or res.get("ok"):
        return False
    # Explicit liveness probe result takes precedence (zero false keypresses on unblocked tabs!)
    if res.get("dialog_blocking") is True:
        return True
    if res.get("dialog_blocking") is False:
        return False
    code = str(res.get("error_code") or "").upper()
    if code in ("PREEXISTING_BROWSER_DIALOG", "DISMISS_DIALOG_TIMEOUT", "EXTENSION_TIMEOUT", "EXTENSION_PERMISSION_MISSING"):
        return True
    if code == "NO_DIALOG":
        return False
    err_low = str(res.get("error") or "").lower()
    if "no dialog is showing" in err_low:
        return False
    return "timed out" in err_low or "timeout" in err_low


@mcp.tool(annotations=WRITE)
def gui_browser_cdp(
    action: CdpAction,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
    url: str | None = None,
    selector: str | None = None,
    label: str | None = None,
    text: str | list[str] | None = None,
    option_text: str | list[str] | None = None,
    multiple: bool = False,
    text_gone: str | None = None,
    url_contains: str | None = None,
    expression: str | None = None,
    file_paths: list[str] | str | None = None,
    index: int = 0,
    exact: bool = False,
    clear: bool = True,
    press_enter: bool = False,
    blur: bool | None = None,
    force: bool = False,
    focus_window: bool = False,
    accept: bool = True,
    prompt_text: str | None = None,
    include_links: bool = True,
    max_chars: int = 30000,
    limit: int = 30,
    wait_load: bool = True,
    wait_until: NavigateWaitUntil | None = None,
    await_promise: bool = True,
    duration_ms: int = 400,
    timeout_ms: int = 15000,
) -> dict:
    """
    Optional hybrid Chrome/Edge browser bridge (zero-restart Manifest V3 extension OR CDP debugging port, loopback-only).
    PREFER THIS BEFORE `gui_screenshot` whenever `gui_list_windows` reports `channels.browser_extension.connected`
    or `channels.browser_cdp.available` (pass the returned `tab_id` directly — no need to call `discover` again).
    Supports SPA form primitives (`snapshot_form`, `click`/`click_text` with real user activation + `opened_tabs`,
    React/Vue-compatible `fill`, custom/native dropdown `select_option`, readonly date picker `set_date`, `wait_for`,
    background `set_files` upload, `navigate(wait_until='domcontentloaded', force=True)`, `dismiss_dialog`,
    `wake_tab` / `release_wake` (pure background render wake for occluded Chrome tabs without stealing focus),
    async Promise `eval_js` with `PAGE_NAVIGATED` fast-fail, and `tab_hidden` occlusion throttling detection).
    Chain multi-step browser flows in one turn via `gui_script` (`gui.cdp(action, ...)`).
    When neither extension nor CDP is active, returns `cdp_available=False` cleanly for UIA/OCR fallback.
    SAFETY: NEVER use this tool to solve CAPTCHAs, fill passwords/2FA, or click final payment/checkout confirmation buttons.
    """
    # Validate action-specific required arguments before routing
    if action == "activate_tab" and not tab_id:
        raise ValueError("Specify tab_id for action='activate_tab'.")
    if action == "close_tab" and not tab_id:
        raise ValueError("Specify tab_id for action='close_tab'.")
    if action == "navigate" and not url:
        raise ValueError("Specify url for action='navigate'.")
    if action == "query_selector" and not selector:
        raise ValueError("Specify CSS selector for action='query_selector'.")
    if action == "click" and not selector:
        raise ValueError("Specify CSS selector for action='click'.")
    if action == "click_text" and not (isinstance(text, str) and text.strip()):
        raise ValueError("Specify non-empty text for action='click_text'.")
    if action == "fill" and (not selector or text is None):
        raise ValueError("Specify CSS selector and text for action='fill'.")
    if action == "select_option":
        if not (selector or (label and str(label).strip())):
            raise ValueError("Specify selector or label for action='select_option'.")
        eff_opt = option_text if option_text is not None else text
        if eff_opt is None or (isinstance(eff_opt, str) and not eff_opt.strip()) or (isinstance(eff_opt, list) and not eff_opt):
            raise ValueError("Specify option_text (string or list of strings) for action='select_option'.")
    if action == "set_date":
        if not (selector or (label and str(label).strip())):
            raise ValueError("Specify selector or label for action='set_date'.")
        if text is None or (isinstance(text, str) and not text.strip()) or (isinstance(text, list) and not text):
            raise ValueError("Specify text (e.g. '2025-09' or ['2025-09', '2026-06']) for action='set_date'.")
    if action == "eval_js" and not expression:
        raise ValueError("Specify JS expression for action='eval_js'.")
    if action == "wait_for" and not any((selector, text, text_gone, url_contains)):
        raise ValueError("Specify at least one of selector, text, text_gone, or url_contains for action='wait_for'.")

    resolved_files: list[str] | None = None
    if action == "set_files":
        resolved_files, f_err = _normalize_existing_file_paths(file_paths=file_paths)
        if f_err is not None:
            return f_err

    t0 = time.perf_counter()
    is_write = str(action) in _BROWSER_WRITE_ACTIONS
    sid = _resolve_optional_session_id(None)
    if is_write:
        try:
            gui_overlay.check_cancelled()
        except gui_overlay.UserCancelledError as exc:
            return dict(exc.payload)

    bg_detail = gui_overlay.current_task(session_id=sid) or _extract_url_host(url or tab_url) or None

    def _finalize_browser_res(res: dict[str, Any], browser_label: str, *, already_notified: bool = False) -> dict[str, Any]:
        if is_write:
            ok_val = bool(res.get("ok")) if isinstance(res, dict) else False
            if ok_val and not already_notified and not (action == "activate_tab" and focus_window):
                det = bg_detail or _extract_url_host(res.get("url") if isinstance(res, dict) else None) or None
                gui_overlay.notify_background_action(browser_label, kind="browser", detail=det)
            gui_audit.record_action(
                tool="gui_browser_cdp",
                session_id=sid,
                task=gui_overlay.current_task(session_id=sid),
                app_name=browser_label.lower(),
                summary=gui_audit.redact_summary(
                    "gui_browser_cdp",
                    {
                        "action": action,
                        "url": url,
                        "selector": selector,
                        "label": label,
                        "text": text,
                        "option_text": option_text,
                        "tab_id": tab_id,
                        "file_paths": resolved_files,
                        "prompt_text": prompt_text,
                    },
                ),
                ok=ok_val,
                error_code=None if ok_val else _extract_error_code(res),
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )
        return res

    with _NO_LOCK:
        # Handle `wait_for` via fast, Esc-interruptible polling over Extension or Direct CDP
        if action == "wait_for":
            cap_ms = max(200, min(30000, int(timeout_ms or 10000)))
            deadline = time.monotonic() + cap_ms / 1000.0
            last_probe: dict[str, Any] = {}
            while True:
                gui_overlay.check_cancelled()
                if port is None and browser_ext_bridge.is_connected():
                    probe = browser_ext_bridge.call(
                        "wait_for_probe",
                        {
                            k: v
                            for k, v in {
                                "tab_id": tab_id,
                                "tab_url": tab_url,
                                "tab_title": tab_title,
                                "selector": selector,
                                "text": text,
                                "text_gone": text_gone,
                                "url_contains": url_contains,
                            }.items()
                            if v is not None
                        },
                        timeout_s=4.5,
                    )
                    if probe.get("extension_connected") is False:
                        probe = cdp_bridge.wait_for_probe(
                            selector=selector,
                            text=text if isinstance(text, str) else None,
                            text_gone=text_gone,
                            url_contains=url_contains,
                            port=port,
                            tab_id=tab_id,
                            tab_url=tab_url,
                            tab_title=tab_title,
                        )
                else:
                    probe = cdp_bridge.wait_for_probe(
                        selector=selector,
                        text=text if isinstance(text, str) else None,
                        text_gone=text_gone,
                        url_contains=url_contains,
                        port=port,
                        tab_id=tab_id,
                        tab_url=tab_url,
                        tab_title=tab_title,
                    )
                last_probe = probe if isinstance(probe, dict) else {}
                if last_probe.get("error_code") == "BLOCKED_BY_BROWSER_DIALOG":
                    return last_probe
                if last_probe.get("cdp_available") is False and last_probe.get("extension_connected") is not True:
                    return last_probe
                if last_probe.get("ok") and last_probe.get("matched"):
                    last_probe["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                    return last_probe
                if time.monotonic() >= deadline:
                    tab_hidden = bool(last_probe.get("tab_hidden", False))
                    timeout_res: dict[str, Any] = {
                        "ok": False,
                        "timed_out": True,
                        "error_code": "WAIT_TIMEOUT",
                        "bridge": last_probe.get("bridge"),
                        "tab_id": last_probe.get("tab_id") or tab_id,
                        "url": last_probe.get("url"),
                        "title": last_probe.get("title"),
                        "tab_hidden": tab_hidden,
                        "last_state": {
                            k: last_probe.get(k)
                            for k in ("selector_matched", "text_matched", "text_gone_matched", "url_matched")
                            if k in last_probe
                        },
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": f"Browser wait_for condition not satisfied within {cap_ms}ms.",
                    }
                    if tab_hidden:
                        timeout_res["hint"] = "tab_occluded_throttled"
                    return timeout_res
                gui_overlay.interruptible_sleep(0.15)

        # Priority 1: Optional zero-restart Chrome/Edge extension (when connected & no explicit CDP port requested)
        if port is None and browser_ext_bridge.is_connected():
            ext_browser = str(browser_ext_bridge.quick_status().get("browser") or "Chrome")
            if is_write and not (action == "activate_tab" and focus_window):
                gui_overlay.notify_background_action(ext_browser, kind="browser", detail=bg_detail)
            ext_params = {
                "tab_id": tab_id,
                "tab_url": tab_url,
                "tab_title": tab_title,
                "url": url,
                "selector": selector,
                "label": label,
                "text": text,
                "option_text": option_text,
                "multiple": multiple,
                "expression": expression,
                "file_paths": resolved_files,
                "index": index,
                "exact": exact,
                "clear": clear,
                "press_enter": press_enter,
                "blur": blur,
                "force": force,
                "focus_window": focus_window,
                "accept": accept,
                "prompt_text": prompt_text,
                "include_links": include_links,
                "max_chars": max_chars,
                "limit": limit,
                "wait_load": wait_load,
                "wait_until": wait_until,
                "await_promise": await_promise,
                "duration_ms": duration_ms,
                "timeout_ms": timeout_ms,
            }
            if action == "dismiss_dialog":
                ext_timeout_s = min(4.0, max(3.2, float(timeout_ms) / 1000.0))
            elif action == "wake_tab":
                ext_timeout_s = 6.0
            elif action == "release_wake":
                ext_timeout_s = 2.0
            else:
                ext_timeout_s = max(3.5, min(32.0, float(timeout_ms) / 1000.0 + 2.0))
            ext_res = browser_ext_bridge.call(
                action,
                {k: v for k, v in ext_params.items() if v is not None},
                timeout_s=ext_timeout_s,
            )
            if action == "dismiss_dialog" and not ext_res.get("ok"):
                # Backward-compatible safety probe if an older/mocked extension returned 'No dialog is showing'
                # without running the built-in 800ms liveness check itself
                if ext_res.get("dialog_blocking") is None and "no dialog is showing" in str(ext_res.get("error") or "").lower():
                    p_chk = browser_ext_bridge.call(
                        "probe_blocked",
                        {
                            k: v
                            for k, v in {
                                "tab_id": tab_id or ext_res.get("tab_id"),
                                "tab_url": tab_url,
                                "tab_title": tab_title,
                                "timeout_ms": 800,
                            }.items()
                            if v is not None
                        },
                        timeout_s=1.8,
                    )
                    if isinstance(p_chk, dict) and p_chk.get("ok"):
                        ext_res["dialog_blocking"] = bool(p_chk.get("blocked"))
                        if p_chk.get("blocked"):
                            ext_res["error_code"] = "PREEXISTING_BROWSER_DIALOG"
                        else:
                            ext_res["error_code"] = "NO_DIALOG"
                if _should_win32_fallback_dismiss(ext_res):
                    fb_res = _dismiss_browser_dialog_win32_fallback(
                        browser_label=ext_browser,
                        tab_id=tab_id or ext_res.get("tab_id"),
                        accept=accept,
                        prompt_text=prompt_text,
                        reason=str(ext_res.get("error_code") or "extension_timeout"),
                    )
                    return _finalize_browser_res(fb_res, ext_browser, already_notified=True)
            if ext_res.get("extension_connected") is not False:
                if action == "activate_tab" and focus_window and ext_res.get("ok"):
                    ext_res = _apply_activate_tab_focus_win32(
                        ext_res,
                        browser_label=ext_browser,
                        tab_id=tab_id,
                        tab_title_hint=tab_title,
                        port=None,
                        via_extension=True,
                        sid=sid,
                    )
                return _finalize_browser_res(ext_res, ext_browser, already_notified=True)

        # Priority 2: Standard loopback CDP (--remote-debugging-port)
        if action == "discover":
            res = cdp_bridge.discover(port=port)
            if isinstance(res, dict):
                res.setdefault("extension_connected", browser_ext_bridge.is_connected())
            return res
        if action == "list_tabs":
            return cdp_bridge.list_tabs(port=port, tab_url=tab_url, tab_title=tab_title)
        if action == "new_tab":
            return _finalize_browser_res(cdp_bridge.new_tab(url=url or "about:blank", port=port), "Chrome")
        if action == "activate_tab":
            act_cdp = cdp_bridge.activate_tab(tab_id=tab_id, port=port, focus_window=focus_window)
            if focus_window and act_cdp.get("ok"):
                act_cdp = _apply_activate_tab_focus_win32(
                    act_cdp,
                    browser_label="Chrome",
                    tab_id=tab_id,
                    tab_title_hint=tab_title,
                    port=port,
                    via_extension=False,
                    sid=sid,
                )
            return _finalize_browser_res(act_cdp, "Chrome")
        if action == "close_tab":
            return _finalize_browser_res(cdp_bridge.close_tab(tab_id=tab_id, port=port), "Chrome")
        if action == "navigate":
            return _finalize_browser_res(
                cdp_bridge.navigate(
                    url=url,
                    port=port,
                    tab_id=tab_id,
                    tab_url=tab_url,
                    tab_title=tab_title,
                    wait_load=wait_load,
                    wait_until=wait_until,
                    force=force,
                    timeout_ms=timeout_ms,
                ),
                "Chrome",
            )
        if action == "dismiss_dialog":
            cdp_dis = cdp_bridge.dismiss_dialog(
                accept=accept,
                prompt_text=prompt_text,
                port=port,
                tab_id=tab_id,
                tab_url=tab_url,
                tab_title=tab_title,
            )
            if _should_win32_fallback_dismiss(cdp_dis):
                cdp_dis = _dismiss_browser_dialog_win32_fallback(
                    browser_label="Chrome",
                    tab_id=tab_id,
                    accept=accept,
                    prompt_text=prompt_text,
                    reason=str(cdp_dis.get("error_code") or "cdp_timeout"),
                )
            return _finalize_browser_res(cdp_dis, "Chrome")
        if action == "set_files":
            return _finalize_browser_res(
                cdp_bridge.set_files(
                    file_paths=resolved_files or [],
                    selector=selector or 'input[type="file"]',
                    index=index,
                    port=port,
                    tab_id=tab_id,
                    tab_url=tab_url,
                    tab_title=tab_title,
                ),
                "Chrome",
            )
        if action == "query_selector":
            return cdp_bridge.query_selector(
                selector=selector,
                limit=limit,
                port=port,
                tab_id=tab_id,
                tab_url=tab_url,
                tab_title=tab_title,
            )
        if action == "click":
            return _finalize_browser_res(
                cdp_bridge.click_selector(
                    selector=selector,
                    index=index,
                    port=port,
                    tab_id=tab_id,
                    tab_url=tab_url,
                    tab_title=tab_title,
                ),
                "Chrome",
            )
        if action == "click_text":
            return _finalize_browser_res(
                cdp_bridge.click_text(
                    text=text if isinstance(text, str) else "",
                    exact=exact,
                    index=index,
                    selector=selector,
                    port=port,
                    tab_id=tab_id,
                    tab_url=tab_url,
                    tab_title=tab_title,
                ),
                "Chrome",
            )
        if action == "fill":
            return _finalize_browser_res(
                cdp_bridge.fill_selector(
                    selector=selector,
                    text=text if isinstance(text, str) else str(text),
                    clear=clear,
                    press_enter=press_enter,
                    index=index,
                    blur=blur,
                    port=port,
                    tab_id=tab_id,
                    tab_url=tab_url,
                    tab_title=tab_title,
                ),
                "Chrome",
            )
        if action == "select_option":
            eff_opt_val = option_text if option_text is not None else (text if text is not None else "")
            return _finalize_browser_res(
                cdp_bridge.select_option(
                    option_text=eff_opt_val,
                    selector=selector,
                    label=label,
                    multiple=multiple,
                    exact=exact,
                    index=index,
                    port=port,
                    tab_id=tab_id,
                    tab_url=tab_url,
                    tab_title=tab_title,
                ),
                "Chrome",
            )
        if action == "set_date":
            return _finalize_browser_res(
                cdp_bridge.set_date(
                    text=text if text is not None else "",
                    selector=selector,
                    label=label,
                    index=index,
                    press_enter=press_enter if press_enter else True,
                    port=port,
                    tab_id=tab_id,
                    tab_url=tab_url,
                    tab_title=tab_title,
                ),
                "Chrome",
            )
        if action == "snapshot_form":
            return cdp_bridge.snapshot_form(
                selector=selector,
                limit=limit,
                port=port,
                tab_id=tab_id,
                tab_url=tab_url,
                tab_title=tab_title,
            )
        if action == "get_text":
            return cdp_bridge.get_text(
                selector=selector,
                include_links=include_links,
                max_chars=max_chars,
                port=port,
                tab_id=tab_id,
                tab_url=tab_url,
                tab_title=tab_title,
            )
        if action == "eval_js":
            return _finalize_browser_res(
                cdp_bridge.eval_js(
                    expression=expression,
                    port=port,
                    tab_id=tab_id,
                    tab_url=tab_url,
                    tab_title=tab_title,
                    await_promise=await_promise,
                    timeout_ms=timeout_ms,
                ),
                "Chrome",
            )
        if action == "network_entries":
            return cdp_bridge.network_entries(
                limit=limit,
                port=port,
                tab_id=tab_id,
                tab_url=tab_url,
                tab_title=tab_title,
            )
        if action == "wake_tab":
            return _finalize_browser_res(
                cdp_bridge.wake_tab(
                    port=port,
                    tab_id=tab_id,
                    tab_url=tab_url,
                    tab_title=tab_title,
                    timeout_ms=timeout_ms,
                ),
                "Chrome",
            )
        if action == "release_wake":
            return _finalize_browser_res(
                cdp_bridge.release_wake(tab_id=tab_id, port=port),
                "Chrome",
            )
        if action == "console_logs":
            return cdp_bridge.console_logs(
                duration_ms=duration_ms,
                port=port,
                tab_id=tab_id,
                tab_url=tab_url,
                tab_title=tab_title,
            )
        raise ValueError(f"Unsupported gui_browser_cdp action: {action}")


@mcp.tool(annotations=WRITE)
def gui_office(
    action: Annotated[
        OfficeAction,
        Field(
            description=(
                "Office COM action: 'status'|'list', Excel ('excel_list'|'excel_read'|'excel_write'|'excel_format'|'excel_save'), "
                "Word ('word_list'|'word_read'|'word_replace'|'word_insert'|'word_save'), or "
                "PowerPoint ('ppt_list'|'ppt_read'|'ppt_write'|'ppt_add_slide'|'ppt_save')."
            )
        ),
    ] = "status",
    file_path: Annotated[
        str | None,
        Field(description="Optional disk path to open silently in background (writes auto-save & close when visible=False). Omit to attach to an already-open Office window."),
    ] = None,
    name: Annotated[
        str | None,
        Field(description="Open workbook / document / presentation name substring filter (omit for active open doc)."),
    ] = None,
    sheet: Annotated[
        str | None,
        Field(description="Excel: worksheet name (e.g. 'Q4') or 1-based index string; omit for active sheet."),
    ] = None,
    range: Annotated[
        str | None,
        Field(description="Excel: A1 cell/range (e.g. 'A1:D5', 'D2:D4'). Required for excel_write & excel_format; omit on excel_read for UsedRange."),
    ] = None,
    values: Annotated[
        list[Any] | None,
        Field(description="2D/1D array for excel_write cells (e.g. [['A', 1], ['B', '=B1*2']]) OR word_insert table rows."),
    ] = None,
    text: Annotated[
        str | None,
        Field(description="Text payload for word_insert paragraph, ppt_write new text, or ppt_add_slide body."),
    ] = None,
    slide_index: Annotated[
        int | None,
        Field(description="PowerPoint: 1-based slide index (required for ppt_write; omit on ppt_read for all slides)."),
    ] = None,
    options: Annotated[
        dict[str, Any] | None,
        Field(
            description=(
                "Action-specific options dict: "
                "excel_read{include_formulas, max_rows, max_cols, value_mode:'typed'|'raw'|'formatted', start_row, visible_only}; "
                "excel_write{create_sheet, autofit}; "
                "excel_format{bold, italic, font_size, font_color:'#RRGGBB', bg_color:'#RRGGBB', number_format, autofit} (at least 1 required); "
                "word_read{include_tables, max_paragraphs, max_chars, start_paragraph}; "
                "word_replace{find_text, replace_text, match_case, replace_all} (find_text & replace_text required); "
                "word_insert{position:'start'|'end'|'after_text'|'before_text', anchor_text, style, table_data, bold_header}; "
                "ppt_read{start_slide, max_slides}; "
                "ppt_write{target:'title'|'body'|'notes', shape_index, shape_name, find_text, replace_text}; "
                "ppt_add_slide{title, body, notes, layout, position}."
            )
        ),
    ] = None,
    save_as: Annotated[
        str | None,
        Field(description="Absolute target path to Save As immediately (required when saving a brand-new never-saved document)."),
    ] = None,
    visible: Annotated[
        bool,
        Field(description="False (default): silent background mode (auto-saves & closes on-demand files). True: show visibly on screen."),
    ] = False,
    timeout_s: float | None = None,
    session_id: str | None = None,
) -> dict:
    """
    Native Windows Office background structured channel (Excel / Word / PowerPoint via COM).

    Operates directly on open (including unsaved!) or on-demand Office documents silently in the
    background — zero screenshots, zero mouse/keyboard movement, zero foreground focus stealing,
    zero clipboard modification, and does not block concurrent GUI sessions.
    Lifecycle: already-open desktop windows stay open & unsaved until explicit `*_save` or `save_as`;
    closed disk files opened via `file_path` (with `visible=False`) auto-save on writes and close cleanly.
    """
    t0 = time.perf_counter()
    sid = _resolve_optional_session_id(session_id)
    try:
        gui_overlay.check_cancelled()
    except gui_overlay.UserCancelledError as exc:
        return dict(exc.payload)

    params: dict[str, Any] = {
        "file_path": file_path,
        "name": name,
        "sheet": sheet,
        "range": range,
        "values": values,
        "text": text,
        "slide_index": slide_index,
        "options": options,
        "save_as": save_as,
        "visible": visible,
    }
    res = win_office.execute(action, params, timeout=timeout_s)
    is_write = str(action).strip().lower() in win_office.OFFICE_WRITE_ACTIONS
    if is_write:
        audit_args = dict(params)
        if isinstance(options, dict):
            audit_args.update(options)
        audit_args.pop("options", None)
        audit_args["action"] = action
        ok_val = bool(res.get("ok")) if isinstance(res, dict) else False
        app_tag = (
            "excel" if str(action).startswith("excel_")
            else "word" if str(action).startswith("word_")
            else "powerpoint" if str(action).startswith("ppt_")
            else "office"
        )
        if ok_val and (file_path is None or visible):
            office_display = (
                "Excel" if app_tag == "excel"
                else "Word" if app_tag == "word"
                else "PowerPoint" if app_tag == "powerpoint"
                else "Office"
            )
            office_det = gui_overlay.current_task(session_id=sid) or name or None
            gui_overlay.notify_background_action(office_display, kind="office", detail=office_det)
        gui_audit.record_action(
            tool="gui_office",
            session_id=sid,
            task=gui_overlay.current_task(session_id=sid),
            app_name=app_tag,
            summary=gui_audit.redact_summary("gui_office", audit_args),
            ok=ok_val,
            error_code=None if ok_val else _extract_error_code(res),
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
    return res


def _ensure_stdio_for_pythonw(log_path: Path):
    """Redirect None stdout/stderr under headless pythonw.exe so uvicorn & argparse never fail on isatty()."""
    if sys.stdout is None or sys.stderr is None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(log_path, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh


def _build_http_app(token: str):
    """Build the authenticated loopback ASGI app serving `/mcp` and optional `/ext/*` bridge endpoints."""
    from starlette.datastructures import Headers
    from starlette.requests import Request
    from starlette.responses import JSONResponse, Response

    app = mcp.streamable_http_app()
    authorization = "Bearer " + token

    async def authenticated(scope, receive, send):
        sid_token = None
        if scope["type"] == "http":
            client_ip = (scope.get("client") or ("", 0))[0]
            if client_ip != "127.0.0.1":
                await Response(status_code=403)(scope, receive, send)
                return

            headers = Headers(scope=scope)
            path = str(scope.get("path") or "")
            origin = headers.get("origin") or ""

            if path.startswith("/ext/"):
                if not browser_ext_bridge.is_allowed_extension_origin(origin):
                    await Response(status_code=403)(scope, receive, send)
                    return
                cors_headers = (
                    {
                        "Access-Control-Allow-Origin": origin,
                        "Access-Control-Allow-Headers": "Authorization, Content-Type",
                        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    }
                    if origin
                    else {}
                )
                if scope.get("method") == "OPTIONS":
                    await Response(status_code=204, headers=cors_headers)(scope, receive, send)
                    return
                supplied = headers.get("authorization", "").encode("utf-8")
                if not hmac.compare_digest(supplied, authorization.encode("ascii")):
                    await Response(status_code=401, headers={"WWW-Authenticate": "Bearer", **cors_headers})(scope, receive, send)
                    return

                req = Request(scope, receive)
                if path == "/ext/status":
                    await JSONResponse(browser_ext_bridge.quick_status(), headers=cors_headers)(scope, receive, send)
                    return
                if path == "/ext/disconnect":
                    await JSONResponse(browser_ext_bridge.handle_disconnect(), headers=cors_headers)(scope, receive, send)
                    return
                if path == "/ext/poll":
                    body_obj: dict[str, Any] = {}
                    if scope.get("method") == "POST":
                        try:
                            raw = await req.body()
                            if raw:
                                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                                if isinstance(parsed, dict):
                                    body_obj = parsed
                        except Exception:
                            body_obj = {}
                    wait_ms = body_obj.get("wait_ms")
                    if wait_ms is None:
                        try:
                            wait_ms = int(req.query_params.get("wait_ms", "20000"))
                        except ValueError:
                            wait_ms = 20000
                    res = await anyio.to_thread.run_sync(
                        functools.partial(
                            browser_ext_bridge.handle_poll,
                            client_info=body_obj.get("client_info") if isinstance(body_obj.get("client_info"), dict) else None,
                            wait_ms=int(wait_ms),
                        )
                    )
                    await JSONResponse(res, headers=cors_headers)(scope, receive, send)
                    return
                if path == "/ext/reply":
                    try:
                        raw = await req.body()
                        body_obj = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
                    except Exception:
                        await JSONResponse({"ok": False, "error": "Invalid JSON body."}, status_code=400, headers=cors_headers)(scope, receive, send)
                        return
                    res = browser_ext_bridge.handle_reply(
                        str(body_obj.get("id") or ""),
                        body_obj.get("result"),
                        tabs=body_obj.get("tabs") if isinstance(body_obj.get("tabs"), list) else None,
                    )
                    await JSONResponse(res, headers=cors_headers)(scope, receive, send)
                    return
                await JSONResponse({"ok": False, "error": f"Unknown extension endpoint: {path}"}, status_code=404, headers=cors_headers)(scope, receive, send)
                return

            if origin:
                await Response(status_code=403)(scope, receive, send)
                return
            supplied = headers.get("authorization", "").encode("utf-8")
            if not hmac.compare_digest(supplied, authorization.encode("ascii")):
                await Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
                return
            req_sid = (
                headers.get("x-session-id")
                or headers.get("x-antigravity-conversation-id")
                or headers.get("x-conversation-id")
                or headers.get("mcp-session-id")
                or headers.get("x-client-session-id")
            )
            if req_sid and req_sid.strip():
                sid_token = _REQUEST_SESSION_ID.set(gui_overlay.normalize_session_id(req_sid))
        try:
            await app(scope, receive, send)
        finally:
            if sid_token is not None:
                _REQUEST_SESSION_ID.reset(sid_token)

    return authenticated


def _run_http(host: str, port: int, token: str):
    _ensure_stdio_for_pythonw(PLUGIN_ROOT / "http_server.log")
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    tray_disabled = os.getenv("WINDOWS_GUI_NO_TRAY", "").strip().lower() in ("1", "true", "yes")
    if not tray_disabled:
        try:
            manifest_ver = "2.6.4"
            try:
                manifest_ver = str(json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8")).get("version") or manifest_ver)
            except Exception:
                pass
            gui_tray.start(
                logo_path=ASSETS_DIR / "logo.png",
                version=manifest_ver,
                is_elevated=desktop.is_elevated(),
                port=port,
                on_quit=lambda: os._exit(0),
            )
        except Exception:
            pass

    import uvicorn

    authenticated = _build_http_app(token)
    uvicorn.run(
        authenticated, host=host, port=port, log_level="warning", access_log=False,
        proxy_headers=False, server_header=False, use_colors=False,
    )


def _self_test() -> int:
    """Verify local runtime, binary presence, launch paths, and desktop identity."""
    launch_checks = {}
    for app_name in ("notepad", "calculator", "paint"):
        try:
            launch_checks[app_name] = str(desktop.launch_executable(app_name))
        except Exception as exc:
            launch_checks[app_name] = f"MISSING: {exc}"
    health = _helper("doctor")
    payload = {
        "ok": bool(health.get("ok")) and AGENT_DESKTOP_EXE.is_file() and WIN_OCR_PS1.is_file(),
        "desktop": desktop.desktop_identity(),
        "python_cli": _python_cli_executable(),
        "agent_desktop_exe": str(AGENT_DESKTOP_EXE),
        "agent_desktop_exists": AGENT_DESKTOP_EXE.is_file(),
        "win_ocr_exists": WIN_OCR_PS1.is_file(),
        "launch_checks": launch_checks,
        "doctor": health,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["ok"] else 1


def main():
    global CURRENT_TRANSPORT
    _ensure_stdio_for_pythonw(PLUGIN_ROOT / "http_server.log")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--token-file", type=Path, help="Read the HTTP bearer token from a user-only file.")
    parser.add_argument("--self-test", action="store_true", help="Print local health diagnostics and exit.")
    args = parser.parse_args()
    CURRENT_TRANSPORT = args.transport
    if args.self_test:
        raise SystemExit(_self_test())
    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535.")
    token = args.token_file.read_text(encoding="ascii").strip() if args.token_file else os.getenv("WINDOWS_GUI_HTTP_TOKEN", "")
    if not token.isascii() or len(token) < 32 or not all(c.isalnum() or c in "-_" for c in token):
        parser.error("Streamable HTTP requires a random URL-safe bearer token of at least 32 characters.")
    if not desktop.desktop_identity()["InteractiveDesktop"]:
        parser.error("Start the HTTP service from the signed-in user's WinSta0\\Default desktop.")
    _run_http(args.host, args.port, token)


if __name__ == "__main__":
    main()
