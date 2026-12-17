"""Full-featured MCP tools for Windows desktop automation with built-in self-healing."""

import argparse
import asyncio
from collections import deque
import contextlib
import contextvars
from dataclasses import dataclass
import ctypes
import copy
import functools
import hmac
import importlib
import inspect
import itertools
import json
import logging
import os
from pathlib import Path
import re
import site
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Annotated, Any, Literal, NamedTuple, get_args, get_origin

if __name__ == "__main__" and any(arg.partition("=")[0] == "--token-file" for arg in sys.argv[1:]):
    from release_runtime import start_installed

    start_installed(Path(__file__).resolve().parents[3])

from pydantic import Field
from PIL import Image as PILImage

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
from mcp.server.fastmcp.utilities.func_metadata import FuncMetadata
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
import task_scope
import gui_script as gui_script_engine
import gui_tray
import ps_worker
import uia3_bridge
import vision_tools
import win32_input
import win_office
import win_system


class _GuiFuncMetadata(FuncMetadata):
    """Preserve optional text, choices and constrained scalars for validation."""

    def pre_parse_json(self, data):
        # FastMCP decodes strings for non-str annotations, including str | None.
        # A literal "null" must never fall back to the active window or sheet.
        fields = self.arg_model.model_fields
        literal = {}
        for key, value in data.items():
            if not isinstance(value, str) or key not in fields:
                continue
            variants = get_args(fields[key].annotation)
            if str not in variants and not any(get_origin(t) in (Literal, Annotated) for t in variants):
                continue
            # CDP shares one text field across actions. Only multi-value
            # actions accept a serialized list. A fill or label is literal.
            if value.lstrip().startswith("[") and any(get_origin(t) is list for t in variants):
                if key != "text" or data.get("action") in ("select_option", "set_date"):
                    continue
            literal[key] = value
        if not literal:
            return super().pre_parse_json(data)
        rest = {k: v for k, v in data.items() if k not in literal}
        return super().pre_parse_json(rest) | literal


def _check_drag_arguments(args):
    targets = ("window_id", "from_x", "from_y", "to_x", "to_y", "from_ref", "to_ref", "path")
    if any(args.get(k, 0) is None for k in targets):
        raise ValueError("Omit unused drag targets instead of passing null.")


class _GuiMCP(FastMCP):
    """Reject misspelled lookup filters before FastMCP can silently drop them."""

    def add_tool(self, fn, *args, **kwargs):
        super().add_tool(fn, *args, **kwargs)
        name = (args[0] if args else kwargs.get("name")) or fn.__name__
        tool = self._tool_manager.get_tool(name)
        tool.fn_metadata = _GuiFuncMetadata(**vars(tool.fn_metadata))

    _lookup_examples = {
        "gui_find": '{"role":"button","name":"Open","state":"enabled"}',
        "gui_get": '{"ref":"@s123:e1","property":"enabled"}',
        "gui_click": '{"ref":"@u123"}',
        "gui_interact": '{"action":"select","ref":"@u123","value":"Row 42"}',
        "gui_smart_input": '{"ref":"@u123","text":"Draft","mode":"uia"}',
        "gui_scroll": '{"ref":"@u123","direction":"down","amount":2}',
        "gui_drag": '{"from_ref":"@u123","to_ref":"@u124"}',
        "gui_press": '{"window_id":"w-123","key":"ctrl+s"}',
        "gui_mouse_click": '{"window_id":"w-123","x":100,"y":160}',
        "gui_inspect_point": '{"x":100,"y":160}',
        "gui_ocr_find": '{"query":"Save","window_id":"w-123"}',
        "gui_clipboard": '{"action":"get_text"}',
        "gui_wait": '{"window_id":"w-123","element_appear":true,"name":"Saved"}',
        "gui_snapshot": '{"window_id":"w-123","skeleton":true,"format":"compact"}',
        "gui_system": '{"action":"get_brightness","monitor_index":1}',
        "gui_office": '{"action":"excel_read","options":{"instance_pid":123,"include_comments":true}}',
        "gui_browser_cdp": '{"action":"list_tabs","port":9222}',
    }

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            # Pydantic repeats every parameter name as a display title. Strip only
            # generated labels in the published copy, keeping validation intact.
            schema = tool.inputSchema.copy()
            if schema.get("title") == f"{tool.name}Arguments":
                del schema["title"]
            if "properties" in schema:
                fields = schema["properties"].copy()
                for name, field in fields.items():
                    if isinstance(field, dict) and field.get("title") == name.replace("_", " ").title():
                        fields[name] = field.copy()
                        del fields[name]["title"]
                schema["properties"] = fields
            if tool.name in self._lookup_examples:
                schema["additionalProperties"] = False
            tool.inputSchema = schema
        return tools

    async def call_tool(self, name, arguments):
        rejected = None
        if name in ("gui_press", "gui_mouse_click") and isinstance(arguments, dict):
            explicit = arguments.get("session_id")
            action = arguments.get("action")
            if ((explicit is None or isinstance(explicit, str)) and isinstance(action, str)
                    and action.strip().casefold() == "up"):
                rejected = win32_input.capture_release(
                    _resolve_session_id(explicit), name.removeprefix("gui_"), arguments)
        try:
            return await self._checked_call(name, arguments)
        except Exception as exc:
            if rejected and rejected(mark_only=True):
                raise ValueError("Invalid UP. Input is still held. Stop other actions and release it "
                                 "with a valid UP or end_task.") from exc
            raise

    async def _checked_call(self, name, arguments):
        if name in self._lookup_examples and arguments:
            fields = inspect.signature(globals()[name]).parameters
            if any(k not in fields for k in arguments):
                raise ValueError(
                    f"Unknown parameter for {name}. Use these keys: {', '.join(fields)}. "
                    f"Example with sample values: {self._lookup_examples[name]}. "
                    "Substitute the actual target or observed ref."
                )
            if name == "gui_office" and "slide_index" in arguments:
                # FastMCP can turn "null" into None and True into the first page.
                index = arguments["slide_index"]
                if index is not None or arguments.get("action") == "ppt_write":
                    arguments = {**arguments, "slide_index": win_office.validate_slide_index(index)}
            if name == "gui_scroll" and any(arguments.get(k, 0) is None for k in ("window_id", "ref", "x", "y")):
                raise ValueError("Omit unused scroll targets instead of passing null.")
            if name == "gui_drag":
                _check_drag_arguments(arguments)
            if name == "gui_ocr_find" and arguments.get("click") and arguments.get("window_id", 0) is None:
                raise ValueError("Omit window_id for screen OCR.")
            if name == "gui_clipboard":
                gui_script_engine.check_paste_args(arguments)
            if name == "gui_mouse_click":
                _check_mouse_args(arguments)
            if name == "gui_inspect_point":
                _point_is_hover(arguments)
            if name == "gui_press":
                if arguments.get("window_id", 0) is None:
                    raise ValueError("Omit window_id instead of passing null.")
                for key, kind in (("repeat", int), ("hold_ms", int), ("ensure_active", bool), ("force", bool)):
                    if key in arguments and type(arguments[key]) is not kind:
                        raise ValueError(f"{key} must be {kind.__name__}.")
        return await super().call_tool(name, arguments)


mcp = _GuiMCP(
    "windows-gui",
    instructions=(
        "Windows desktop. Start with gui_list_windows. Prefer gui_browser_cdp for web pages, "
        "gui_office for documents, then UIA or visual tools. Keep the same window_id or tab_id. "
        "Stop on user interruption or do_not_retry. Hand passwords, CAPTCHA, 2FA, UAC and final payments to the user."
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
_RESUME_TOKEN = contextvars.ContextVar("resume_pause_token", default=None)


class _Admission(NamedTuple):
    book: task_scope.Book
    owner: task_scope.Owner
    signal: threading.Event
    budget: tuple | None
    ticket: object
    inputs: tuple | None


def _prepare_request(fn, params, args, kwargs, queued=None):
    call = functools.partial(_invoke_task_tool, fn, params, args, kwargs, queued=queued)
    if fn.__name__ != "gui_control" or params.get("action") != "resume":
        return call
    pause = gui_overlay.pause_token()

    def resume_request():
        token = _RESUME_TOKEN.set(pause)
        try:
            return call()
        finally:
            _RESUME_TOKEN.reset(token)
    return resume_request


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

        signature = inspect.signature(fn)

        @functools.wraps(fn)
        def scoped(*args, **kwargs):
            bound = signature.bind_partial(*args, **kwargs)
            return _prepare_request(fn, bound.arguments, args, kwargs)()

        @functools.wraps(fn)
        async def _async_worker(*args, **kwargs):
            bound = signature.bind_partial(*args, **kwargs)
            params = bound.arguments
            # Bind before waiting for a worker. An old queue entry cannot use
            # a replacement session, a resumed stop signal or a fresh deadline.
            budget = (gui_script_engine.script_budget(params.get("timeout_s", 30.0))
                      if fn.__name__ == "gui_script" else None)
            control = fn.__name__ == "gui_control" and params.get("action", "status") in (
                "pause", "resume", "status", "test_hud", "audit_log")
            queued = None
            if not control:
                signal = gui_overlay.input_signal()
                book = gui_overlay.task_book()
                book.expire()
                owner, ticket = book.admit(_resolve_session_id(params.get("session_id")))
                inputs = (win32_input.capture_inputs(owner.session, nonblocking=True) if fn.__name__ in (
                    "gui_press", "gui_mouse_click", "gui_smart_input", "gui_batch", "gui_script",
                    "gui_drag", "gui_scroll", "gui_clipboard", "gui_control", "gui_window_action",
                    "gui_click", "gui_interact", "gui_recover", "gui_system") else None)
                queued = _Admission(book, owner, signal, budget, ticket, inputs)
            return await anyio.to_thread.run_sync(
                _prepare_request(fn, params, args, kwargs, queued=queued))

        raw_register(_async_worker)
        return scoped

    return _decorator


mcp.tool = _threadpool_mcp_tool  # type: ignore[method-assign]
lock = threading.RLock()          # Used exclusively for module hot-reloads in gui_recover
refs_lock = threading.RLock()     # Fine-grained lock guarding observed_refs & scope_snapshots
_NO_LOCK = contextlib.nullcontext()

# Sessions can have concurrent requests. A second key cannot borrow a chord's
# modifiers. Emergency release is independent and never waits for this slot.
_KEY_SEQUENCE = threading.RLock()  # A public tool may invoke a checked input helper.


@contextlib.contextmanager
def _key_sequence():
    acquired = _KEY_SEQUENCE.acquire(blocking=False)
    try:
        yield acquired and win32_input.claim_input()
    finally:
        if acquired:
            _KEY_SEQUENCE.release()
_REQUEST_SESSION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "windows_gui_request_session_id", default=None
)
# ref -> {"scope_key", "pid", "expires", "name", "role", "native_id", "snapshot_id", "window_id"}
_REQUEST_CLIENT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "windows_gui_request_client", default=None
)

observed_refs: dict[str, dict[str, Any]] = {}
# scope_key -> deque of recent snapshot IDs (LRU so multiple find/snapshot/annotate calls don't wipe each other)
scope_snapshots: dict[str, deque[str]] = {}
MAX_SNAPSHOTS_PER_SCOPE = 8
active_children: dict[subprocess.Popen, tuple[task_scope.Owner | None, threading.Event]] = {}
children_lock = threading.Lock()
REF_TTL_SECONDS = 300.0
# A new MCP process must not start reissuing old @u refs in the same order.
_uia_refs = itertools.count(int.from_bytes(os.urandom(4), "big") + 1)
_legacy_wait = contextvars.ContextVar("legacy_wait", default=False)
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
GetProperty = Literal["text", "value", "title", "bounds", "role", "states",
                      "visible", "enabled", "checked", "focused", "expanded", "selected"]
_STATE_PROBES = frozenset({"visible", "enabled", "checked", "focused", "expanded", "selected"})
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
    "explorer_windows",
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
    "snapshot_page",
    "extract_tables",
    "scroll_collect",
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
    "outlook_list",
    "outlook_read",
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
    gui_script_engine.check_dispatch_deadline()
    if len(cmd) > 1 and cmd[1] in ("restore", "focus-window"):
        # This is also the final gate after a permission repair.
        _check_activation()
    elif not getattr(_AUDIT_CTX, "recovering", False):
        win32_input.check_request()
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    signal = gui_overlay.input_signal()
    with children_lock:
        active_children[proc] = (gui_overlay.task_book().current(), signal)
    try:
        try:
            if signal.is_set() and not getattr(_AUDIT_CTX, "recovering", False):
                proc.kill()
                proc.wait(timeout=3)
                gui_overlay.check_input_signal()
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
            active_children.pop(proc, None)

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
        reply = json.loads(stdout)
        if not isinstance(reply, dict):
            raise ValueError("Expected a driver response object.")
        return reply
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
    # A cancellation callback can run after a new task acquired the desktop.
    # Check the signal captured by each child, never just its session name.
    owner = gui_overlay.task_book().current()
    with children_lock:
        snapshot = [p for p, (task, signal) in active_children.items()
                    if signal.is_set() or (task is not None and task == owner)]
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
        return bool(desktop.force_focus_window(f"w-{int(hwnd)}", check_dispatch=gui_overlay.check_focus_return))
    except Exception:
        return False


gui_overlay.register_on_cancel(lambda _reason: _kill_tracked_children())
gui_overlay.register_focus_restorer(_restore_hwnd_focus)

_AUDIT_CTX = threading.local()
_dispatch_lock = threading.Lock()
_running_tools = 0
_reloading = False


def _continuation(explicit):
    value = str(explicit or "").strip()
    return value if re.fullmatch("wgq-[0-9a-f]{32}", value) else _REQUEST_SESSION_ID.get()


def _resolve_session_id(explicit: str | None = None) -> str:
    nested = getattr(_AUDIT_CTX, "session_id", None)
    current = gui_overlay.task_book().current()
    if not explicit and (nested or current):
        return nested or current.session
    header = _REQUEST_SESSION_ID.get()
    client = _REQUEST_CLIENT.get()
    label = str(explicit or "").strip() or header or "default"
    if client is None:
        return gui_overlay.normalize_session_id(label)
    if not client:
        if current and label == current.session:
            return current.session
        return task_scope.session_key("stateless", _continuation(explicit))
    return task_scope.session_key(client, label)


def _resolve_optional_session_id(explicit: str | None = None) -> str | None:
    return _resolve_session_id(explicit)


def _public_task_status(result, sid):
    """A stateless caller must not receive another caller's continuation handle."""
    if not isinstance(result, dict) or _REQUEST_CLIENT.get() is None:
        return result
    result = dict(result)
    if result.get("session_id") not in (None, sid):
        for key in ("task", "task_explicit", "status_text", "current_action", "task_generation",
                    "initial_origin", "current_origin", "mode_scope", "execution_mode", "handoff_mode",
                    "session_active", "big_task_active", "task_suspended", "thinking"):
            result.pop(key, None)
    if "sessions" in result:
        result["sessions"] = [_public_task_status(r, sid) for r in result["sessions"]
                              if isinstance(r, dict) and r.get("session_id") == sid]
    if result.get("current_action") and (result.get("lease") or {}).get("holder_session_id") != sid:
        result["current_action"] = None
    for field in ("session_id", "holder_session_id", "previous_holder"):
        if result.get(field) not in (None, sid):
            result[field] = "other"
    if isinstance(result.get("lease"), dict):
        result["lease"] = _public_task_status(result["lease"], sid)
    if isinstance(result.get("session"), dict):
        result["session"] = _public_task_status(result["session"], sid)
    if "queued_sessions" in result:
        result["queued_sessions"] = [s for s in result["queued_sessions"] if s == sid]
    if result.get("holder_session_id") == "other":
        result.pop("holder_task", None)
        if result.get("desktop_busy"):
            result["message"] = result["error"] = (
                "Desktop busy. Earlier steps ran. Check results before resuming unsent work."
                if result.get("partial_execution") else "Desktop busy. Another task is active.")
    if result.get("desktop_busy") and isinstance(result.get("results"), list):
        result["results"] = [_public_task_status(r, sid) if isinstance(r, dict)
                             and r.get("desktop_busy") else r for r in result["results"]]
    if "queue" in result and isinstance(result["queue"], list):
        result["queue"] = [_public_task_status(r, sid) for r in result["queue"]]
    return result


def _invoke_task_tool(fn, params, args, kwargs, *, queued=None):
    """Drain before helper reset, never reset another in-flight request."""
    global _running_tools, _reloading
    if fn.__name__ == "gui_control" and params.get("action") in ("pause", "status"):
        return _dispatch_task_tool(fn, params, args, kwargs, queued=queued)
    recovering = fn.__name__ == "gui_recover"
    with _dispatch_lock:
        if _reloading or (recovering and _running_tools):
            return {"ok": False, "error_code": "HELPERS_BUSY", "retryable": True,
                    "error": "Helper restart would interrupt an active request."}
        _running_tools += 1
        if recovering:
            _reloading = _AUDIT_CTX.recovering = True
    try:
        return _dispatch_task_tool(fn, params, args, kwargs, queued=queued)
    finally:
        with _dispatch_lock:
            _running_tools -= 1
            if recovering:
                _reloading = _AUDIT_CTX.recovering = False


def _dispatch_task_tool(fn, params, args, kwargs, *, queued=None):
    budget = queued.budget if queued else (gui_script_engine.script_budget(params.get("timeout_s", 30.0))
                                       if fn.__name__ == "gui_script" else None)
    book = gui_overlay.task_book()
    explicit = params.get("session_id")
    sid = _resolve_session_id(explicit)
    nested = book.current()
    control = fn.__name__ == "gui_control"
    action = params.get("action", "status") if control else None
    anonymous = _REQUEST_CLIENT.get() == ""

    def publish(result):
        # Only the server's envelope is rewritten. Script output and image
        # attachments are user data, not task identifiers.
        if (_REQUEST_CLIENT.get() is not None and not nested and isinstance(result, list)
                and result and isinstance(result[0], TextContent)
                and fn.__name__ in ("gui_batch", "gui_script", "gui_screenshot", "gui_annotate")):
            summary = json.loads(result[0].text)
            return [TextContent(type="text", text=json.dumps(publish(summary), ensure_ascii=False)),
                    *result[1:]]
        if fn.__name__ in ("gui_control", "gui_list_windows") or (
                isinstance(result, dict) and result.get("desktop_busy")):
            result = _public_task_status(result, sid)
        if anonymous and not nested and isinstance(result, dict):
            alias = _continuation(explicit)
            if result.get("session_id") == sid or (control and result.get("ok")) or win32_input.has_held_inputs(sid):
                result = {**result, "session_id": alias}
            if isinstance(result.get("session"), dict) and result["session"].get("session_id") == sid:
                result["session"]["session_id"] = alias
        return result

    def failure(payload):
        result = publish(dict(payload))
        if fn.__name__ in ("gui_batch", "gui_script", "gui_screenshot", "gui_annotate"):
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
        return result

    if control and action in ("pause", "resume", "status", "test_hud", "audit_log"):
        return publish(fn(*args, **kwargs))
    if control and action in ("end_task", "release_lease", "suspend_task"):
        if anonymous and _continuation(explicit) == _REQUEST_SESSION_ID.get():
            return {"ok": False, "error_code": "SESSION_ID_REQUIRED", "do_not_retry": True,
                    "error": "Use the session_id returned by this task."}
    if nested and nested.session != sid:
        return {"ok": False, "error_code": "SESSION_MISMATCH", "do_not_retry": True}
    try:
        one_shot = (anonymous and not explicit and fn.__name__ not in ("gui_batch", "gui_script")
                    and not (control and (action == "set_task" or
                             action == "configure" and params.get("mode_scope") == "task")))
        if queued:
            gui_overlay.check_admission(queued.signal)
            if queued.book is not book:
                raise task_scope.Expired()
        with book.call(sid, temporary=one_shot, admitted=queued.owner if queued else None,
                       ticket=queued.ticket if queued else None) as owner:
            if control and params.get("task_generation") not in (None, owner.generation):
                raise task_scope.Expired()
            watch = not nested and fn.__name__ in ("gui_batch", "gui_script", "gui_wait")
            script_scope = (gui_script_engine.use_namespace(book, owner, budget=budget) if budget
                            else contextlib.nullcontext())
            signal = (gui_overlay.cancellation_scope(queued.signal if queued else None)
                      if fn.__name__ != "gui_recover" or not params.get("reload_scope", True)
                      else contextlib.nullcontext())
            pin = gui_overlay.preserve_session(owner) if not nested and not control else contextlib.nullcontext()
            with signal, pin, (gui_overlay.watch_cancellation() if watch else contextlib.nullcontext()), script_scope, \
                    win32_input.input_request(sid, lambda: getattr(_AUDIT_CTX, "key_scope", None), _check_input_edge,
                                              admitted=queued.inputs if queued else None,
                                              check_activation=_check_activation):
                if queued:
                    gui_overlay.check_admission(queued.signal)
                    if not win32_input.admission_current(sid):
                        return failure({"ok": False, "do_not_retry": True, "error_code": "INPUT_CHANGED",
                                        "error": "Held input changed while queued. Check the current task state."})
                if nested or control or fn.__name__ in ("gui_batch", "gui_script"):
                    result = fn(*args, **kwargs)
                else:
                    result = _run_single_step(fn, args, kwargs, sid)
                return publish(result)
    except (gui_overlay.DesktopBusyError, gui_overlay.UserCancelledError, gui_overlay.TargetChangedError) as exc:
        return failure(exc.payload)
    except gui_script_engine.ScriptTimeoutError as exc:
        if budget is None:
            raise
        return failure({"ok": False, "error_code": "SCRIPT_TIMEOUT", "error": str(exc), "do_not_retry": True,
                        "action_count": 0, "mutating_count": 0,
                        "elapsed_ms": round((time.perf_counter() - budget[1]) * 1000, 1)})
    except task_scope.Expired:
        return failure(_task_stopped())


def _task_stopped(*, partial=False):
    return {**(gui_overlay.cancellation_payload() or {
        "ok": False, "error_code": "TASK_ENDED", "do_not_retry": True, "retryable": False,
        "error": "Task ended or handed off. Verify outstanding results before continuing."}),
        **({"partial_execution": True} if partial else {})}


def _presentation_seen(sid):
    try:
        return gui_overlay.presentation_visible(sid)
    except Exception:
        return False


def _return_desktop(sid, restore):
    # A presentation/restore failure must never turn a completed action into
    # a request to send it again.
    try:
        return gui_overlay.yield_temporary(sid, restore)
    except task_scope.Expired:
        return False, "task_ended"
    except Exception:
        return False, "restore_failed"


def _run_single_step(fn, args, kwargs, sid):
    mode = gui_overlay.execution_mode(sid)
    with gui_overlay.observe_step() as observed:
        try:
            result = fn(*args, **kwargs)
        finally:
            start = observed.get("started")
            if start is not None:
                elapsed = round((time.monotonic() - start) * 1000, 1)
                visible = mode == "foreground" and _presentation_seen(sid)
                returned = _return_desktop(sid, None)
        if start is None:
            return result
        parts = None
        if isinstance(result, list) and result and isinstance(result[0], TextContent):
            parts = result
            try:
                result = json.loads(result[0].text)
            except ValueError:
                return parts
        if not isinstance(result, dict):
            return parts or result
        if (mode == "foreground" or result.get("auto_focused") or observed.get("effect")
                or not result.get("ok") or returned and returned[1] == "restore_failed"):
            info = {"mode": mode, "path": "foreground", "foreground_segments": 1,
                    "reasons": [observed.get("effect") or fn.__name__], "foreground_ms": elapsed}
            if mode == "foreground":
                info["presentation"] = "visible" if visible else "unconfirmed"
            if returned is not None:
                info.update(focus_restored=returned[0], focus_restore_reason=returned[1])
            result = {**result, "execution": info}
            if parts:
                return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False)), *parts[1:]]
        return parts or result


def _show_structured_result(res, sid, app, kind, action, detail, *, notify=True):
    presenting = gui_overlay.execution_mode(sid) == "foreground"
    if not presenting and not notify:
        return
    try:
        if not presenting:
            gui_overlay.notify_background_action(app, kind=kind, detail=detail)
            return
        with gui_overlay.observe_step() as observation:
            shown = gui_overlay.notify_background_action(
                app, kind=kind, detail=action.replace("_", " ") + " ✓", force=True,
                fade_in_ms=0, duration_ms=1600)
            state = "unconfirmed" if shown.get("shown") else "unavailable"
            if gui_overlay.toast_visible(observation.get("toast")):
                state = "visible"
    except Exception:
        state = "unavailable"
    if presenting:
        res["execution"] = {"mode": "foreground", "path": kind, "presentation": state,
                            "foreground_segments": 0, "foreground_ms": 0}
        scope = getattr(_AUDIT_CTX, "segments", None)
        if scope is not None:
            counts = scope.notifications
            counts[state] = counts.get(state, 0) + 1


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
        with _perception_write(mutating), gui_overlay.operation(
            label,
            mutating=mutating,
            show_hud=show_hud,
            suppress_focus_restore=suppress_focus_restore,
            session_id=sid,
            lease_wait_ms=lease_wait_ms,
        ):
            with (_key_sequence() if mutating else contextlib.nullcontext(True)) as ready:
                if not ready or (mutating and win32_input.held_button()):
                    return _button_busy()
                return fn()
    except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError) as exc:
        return dict(exc.payload)


# Cache only read observations. Never retain a lease, session or action target.
_OBSERVATION_TTL = 0.250
_observation_lock = threading.RLock()
_observations: dict[str, tuple[Any, float, Any]] = {}
_observation_pending: dict[str, object] = {}
_observation_epoch = 0
_observation_writers = 0
_observation_fg = None


def _invalidate_observations(writer_delta: int = 0) -> None:
    global _observation_epoch, _observation_writers
    with _observation_lock:
        _observations.clear()
        _observation_pending.clear()
        _observation_epoch += 1
        _observation_writers += writer_delta


@contextlib.contextmanager
def _perception_write(mutating=True):
    if mutating:
        _invalidate_observations(1)
    try:
        yield
    finally:
        if mutating:
            _invalidate_observations(-1)


def _invalidates_perception(predicate=None):
    """For mutating tools with their own safety/session handling."""
    def decorate(fn):
        sig = inspect.signature(fn)

        @functools.wraps(fn)
        def guarded(*args, **kwargs):
            changed = predicate is None or predicate(sig.bind_partial(*args, **kwargs).arguments)
            with gui_overlay.cancellation_scope(), _perception_write(changed):
                return fn(*args, **kwargs)

        return guarded
    return decorate


def _observation_stamp():
    global _observation_fg
    try:
        fg = desktop.foreground_window()
    except OSError:
        _invalidate_observations()
        return None
    if fg != _observation_fg:
        _observation_fg = fg
        _invalidate_observations()
    return None if _observation_writers else _observation_epoch


def _observe(slot, key, probe, valid=bool):
    with _observation_lock:
        epoch = _observation_stamp()
        hit = _observations.get(slot)
        start = time.monotonic()
        if epoch is not None and hit and hit[0] == key and start < hit[1]:
            return copy.deepcopy(hit[2])
        token = _observation_pending[slot] = object()
    result = probe()
    with _observation_lock:
        expires = start + _OBSERVATION_TTL
        if (epoch is not None and epoch == _observation_stamp() and valid(result)
                and _observation_pending.get(slot) is token and time.monotonic() < expires):
            _observations[slot] = (key, expires, copy.deepcopy(result))
    return result


def _recipient_state(sid):
    book = gui_overlay.task_book()
    owner = book.current(sid)
    return book.data(owner) if owner else {}


def _require_recipient(expected):
    if expected is not None and (not all(expected) or gui_overlay.foreground_identity() != expected):
        raise gui_overlay.TargetChangedError()


def _release_lost_drag(entry, exc):
    if not win32_input.release_held(entry) and isinstance(exc, gui_overlay.TargetChangedError):
        message = "The drag target changed and button release could not be confirmed."
        exc.payload.update(error_code="ACTION_UNCERTAIN", delivery="unknown", error=message, message=message)


def _held_recipient(sid, wid=None, *, may_switch=False, allow_modal=False):
    """Never move an in-progress key or button sequence onto another target."""
    if not win32_input.has_held_inputs(sid):
        return None
    if not win32_input.admission_current(sid):
        raise gui_overlay.DesktopBusyError({
            "ok": False, "error_code": "INPUT_CHANGED", "do_not_retry": True, "retryable": False,
            "error": "Held input changed during this request. Check the current task state."})
    if code := win32_input.input_blocked(sid):
        raise gui_overlay.DesktopBusyError({
            "ok": False, "error_code": code, "do_not_retry": True, "retryable": False,
            "error": ("Another request is still using this input." if code == "KEY_BUSY" else
                      "A previous release is unconfirmed. Complete the release or end this task first.")})
    entry = win32_input.held_button()
    try:
        expected = _recipient_state(sid).get("input_recipient")
        if not expected or (may_switch and not wid):
            raise gui_overlay.TargetChangedError()
        _require_recipient(expected)
        if wid:
            try:
                owner = desktop.hwnd_from_id(wid)
            except (TypeError, ValueError, OSError) as exc:
                raise gui_overlay.TargetChangedError() from exc
            if owner != expected[0] and not (allow_modal and
                    desktop._is_target_or_owned_popup(owner, expected[0], verify=True)):
                raise gui_overlay.TargetChangedError()
        return expected
    except gui_overlay.TargetChangedError as exc:
        # Reject a lost drag in place. Release only that precise button object
        # and its own modifiers, never a separately held key or a successor.
        if entry is not None and entry.session_id == sid and gui_overlay.task_book().valid_call(sid):
            _release_lost_drag(entry, exc)
        raise


@contextlib.contextmanager
def _guard_recipient(tool, params, sid, wid):
    """An implicit continuation cannot inherit an intervening user focus change."""
    previous = getattr(_AUDIT_CTX, "recipient", None)
    releasing = tool in ("gui_press", "gui_mouse_click") and params.get("action") == "up"
    sensitive = tool in ("gui_press", "gui_mouse_click", "gui_smart_input", "gui_drag", "gui_scroll")
    held = None if releasing else _held_recipient(sid, wid, may_switch=tool == "gui_window_action",
                                                  allow_modal=tool == "gui_press")
    if held and params.get("ref") and tool in ("gui_smart_input", "gui_click", "gui_check", "gui_interact", "gui_scroll"):
        meta = _require_ref(params["ref"])
        if ((meta.get("window_id") or meta.get("scope_key")) != f"w-{held[0]}"
                or meta.get("pid") != held[1]):
            raise gui_overlay.TargetChangedError()
    if releasing or not (sensitive or held):
        yield
        return
    state = _recipient_state(sid)
    expected = held or (state.get("input_recipient") if not wid else None)
    # _held_recipient already checked the held identity. Later checks for
    # a split drag run inside gui_mouse_click's release-on-error block.
    if not held:
        _require_recipient(expected)
    current = gui_overlay.foreground_identity() if not wid and not held else None
    if not wid and expected is None:
        implicit_caret = (tool == "gui_smart_input" and not params.get("ref")
                          and params.get("x") is None and params.get("y") is None)
        if tool == "gui_press" or implicit_caret:
            if not (current and all(current)):
                raise gui_overlay.TargetChangedError()
            segments = getattr(_AUDIT_CTX, "segments", None)
            if segments and segments.receiver is not None and segments.receiver != current:
                raise gui_overlay.TargetChangedError()
        if current and all(current):
            expected = current
    _AUDIT_CTX.recipient = expected
    try:
        yield
    finally:
        _AUDIT_CTX.recipient = previous
        if current and (win32_input.has_held_inputs(sid) or gui_overlay.is_big_task_active(session_id=sid)):
            state.setdefault("input_recipient", current)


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
                segments = getattr(_AUDIT_CTX, "segments", None)
                if is_mut and segments is not None:
                    releasing = ba.get("action") == "up" and fn.__name__ in ("gui_press", "gui_mouse_click")
                    segments.begin("release" if releasing else fn.__name__, wid, app_name)
                activating = (_activation(wid) if is_mut and wid and ba.get("action") != "up"
                              else contextlib.nullcontext())
                with activating, _perception_write(is_mut), gui_overlay.operation(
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
                    with (_key_sequence() if is_mut else contextlib.nullcontext(True)) as ready:
                        if not ready:
                            res = {"ok": False, "error_code": "KEY_BUSY", "do_not_retry": True,
                                   "count": 0, "error": "An input sequence is already in progress."}
                        elif is_mut and fn.__name__ != "gui_mouse_click" and win32_input.held_button():
                            res = _button_busy()
                        else:
                            with (_guard_recipient(fn.__name__, ba, sid, wid) if is_mut
                                  else contextlib.nullcontext()):
                                gui_script_engine.check_dispatch_deadline()
                                # Invalid release arguments can surface before the native
                                # UP path. A single tool needs the same fence as a batch.
                                abort_release = win32_input.capture_release(
                                    sid, fn.__name__.removeprefix("gui_"), ba)
                                try:
                                    res = fn(*args, **kwargs)
                                    if (segments and isinstance(res, dict) and res.get("ok")
                                            and (fn.__name__ == "gui_click"
                                                 or fn.__name__ == "gui_mouse_click" and ba["action"] == "click"
                                                 or fn.__name__ == "gui_window_action" and ba["action"] == "focus"
                                                 and segments.field and wid != segments.field.window_id)):
                                        segments.field = None
                                except (TypeError, ValueError, OverflowError, ctypes.ArgumentError):
                                    if not abort_release:
                                        raise
                                    res = abort_release()
                if is_mut and depth == 0:
                    ok_val = bool(res.get("ok", True)) if isinstance(res, dict) else True
                    gui_audit.record_action(
                        tool=fn.__name__,
                        session_id=sid,
                        task=gui_overlay.current_task(session_id=sid, include_app=False),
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
                        task=gui_overlay.current_task(session_id=sid, include_app=False),
                        window_id=str(wid) if wid else None,
                        window_title=win_title,
                        app_name=app_name,
                        summary=gui_audit.redact_summary(fn.__name__, ba),
                        ok=False,
                        error_code=str(exc.payload.get("error_code") or "USER_CANCELLED"),
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                return dict(exc.payload)
            except (gui_overlay.TargetChangedError, task_scope.Expired, gui_script_engine.ScriptTimeoutError):
                raise
            except Exception as exc:
                # A failed focus is a broken input precondition, including when
                # enumeration fails or the requested window has already closed.
                if fn.__name__ == "gui_window_action" and ba.get("action") == "focus":
                    raise gui_overlay.TargetChangedError() from exc
                raise
            finally:
                _AUDIT_CTX.depth = depth
                _AUDIT_CTX.session_id = prev_sid

        return wrapper

    return decorator


def _is_dacl_error(res: Any) -> bool:
    if not isinstance(res, dict) or res.get("ok"):
        return False
    err = res.get("error") or {}
    return isinstance(err, dict) and str(err.get("code") or "").upper() == "INTERNAL" and "dacl" in str(err.get("message") or "").lower()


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


def _driver(*arguments, timeout: float = 30.0, retry_transient: bool = False, allow_repair: bool = True) -> dict:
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
    if _legacy_wait.get():
        # Permission repair and retries have independent timeouts, outside the wait budget.
        return _rewrite_driver_suggestions(res)
    if allow_repair and _is_dacl_error(res):
        ad_home = os.environ.get("AGENT_DESKTOP_HOME")
        if ad_home and desktop.harden_private_dir_dacl(Path(ad_home)):
            res = _run_subprocess_json(cmd, timeout=timeout, label=f"agent-desktop {arguments[0] if arguments else ''}")
    if retry_transient and not res.get("ok"):
        time.sleep(0.25)
        res = _run_subprocess_json(cmd, timeout=timeout, label=f"agent-desktop {arguments[0] if arguments else ''}")
    if is_headed and isinstance(res, dict) and res.get("ok"):
        win32_input.mark_ai_input()
    return _rewrite_driver_suggestions(res)


def _notification_write(cmd: list[str]) -> dict:
    result = _driver(*cmd)
    if isinstance(result, dict) and type(result.get("ok")) is bool:
        err = result.get("error")
        if not isinstance(err, dict) or err.get("code") not in ("TIMEOUT", "EMPTY_OUTPUT", "INVALID_JSON"):
            return result
    return {"ok": False, "do_not_retry": True, "error_code": "ACTION_UNCERTAIN",
            "error": {"code": "ACTION_UNCERTAIN", "recoverable": False,
                      "message": "Check notifications before retrying."}}


def _helper(*arguments, timeout: float = 45.0, retry_transient: bool = False) -> dict:
    """
    Execute a gui_assist subcommand directly in-process (zero python.exe cold start
    and shares the warm persistent PowerShell worker). Falls back to subprocess only
    if invoke_inprocess is unavailable.
    """
    argv = [str(a) for a in arguments]

    def invoke():
        gui_script_engine.check_dispatch_deadline()
        if hasattr(gui_assist, "invoke_inprocess"):
            return gui_assist.invoke_inprocess(argv)
        cmd = [_python_cli_executable(), "-X", "utf8", str(SCRIPTS / "gui_assist.py"), *argv]
        return _run_subprocess_json(cmd, timeout=timeout, label=f"gui_assist {argv[0] if argv else ''}")

    result = invoke()
    if retry_transient and not result.get("ok") and result.get("error_code") != "INVALID_REGION":
        time.sleep(0.25)
        result = invoke()
    return result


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


def _enumerate_live_windows() -> tuple[bool, list[dict], dict | None]:
    result = _driver("list-windows", retry_transient=True)
    if not result.get("ok"):
        return False, [], result.get("error")
    targets = []
    for window in _windows(result):
        item = desktop.listed_window(window)
        if item is not None:
            targets.append(item)
    try:
        membership = desktop.virtual_desktop_membership([w["id"] for w in targets if w.get("id")])
    except (OSError, AttributeError):
        membership = {}
    for w in targets:
        w["on_current_virtual_desktop"] = membership.get(w.get("id"))
    return True, targets, None


def _list_live_windows(app: str | None = None) -> tuple[bool, list[dict], dict | None]:
    ok, targets, err = _observe("windows", _driver, _enumerate_live_windows, lambda result: result[0])
    if app:
        targets = [w for w in targets if desktop.matches_app_filter(w, w["app"], app)]
    return ok, targets, err


@contextlib.contextmanager
def _foreground_effect(reason, window_id, *, stay=False):
    sid = _resolve_session_id()
    segments = getattr(_AUDIT_CTX, "segments", None)
    if segments is not None:
        segments.begin(reason, window_id)
    activation = _activation(window_id) if window_id else contextlib.nullcontext()
    with activation, gui_overlay.operation(reason, session_id=sid, show_hud=True, mutating=True,
                                            suppress_focus_restore=stay, lease_wait_ms=0):
        gui_overlay.check_cancelled()
        gui_overlay.task_book().check()
        gui_script_engine.check_dispatch_deadline()
        _held_recipient(sid, window_id, may_switch=True)
        if window_id:
            gui_overlay.register_task_window(window_id, session_id=sid)
        gui_overlay.note_effect(reason)
        yield


def _window(window_id: str, auto_restore: bool = False):
    _require_desktop()
    hwnd = desktop.hwnd_from_id(window_id)
    fast = desktop.inspect_window_by_id(window_id)
    if fast is not None:
        if auto_restore and (fast.get("minimized") or desktop.is_minimized(window_id)):
            with _foreground_effect("restore", window_id):
                gui_overlay.check_cancelled()
                _invalidate_observations()
                restored = False
                _check_activation()
                try:
                    desktop.show_window(hwnd, 9)  # SW_RESTORE
                    _check_activation()
                    gui_overlay.interruptible_sleep(0.18)
                    restored = not desktop.is_minimized(window_id)
                except OSError:
                    restored = False
                _check_activation()
                if not restored:
                    gui_overlay.check_cancelled()
                    _invalidate_observations()
                    _activate_driver("restore", window_id)
                    gui_overlay.interruptible_sleep(0.25)
                    restored = not desktop.is_minimized(window_id)
                if restored:
                    gui_overlay.note_foreground(_resolve_session_id(), hwnd)
            rc = desktop._hwnd_rect(hwnd)
            if rc is not None:
                fast["bounds"] = {"x": rc[0], "y": rc[1], "width": rc[2], "height": rc[3]}
            _invalidate_observations()
            fast = {**fast, "minimized": not restored, "_auto_restored": bool(restored)}
        return fast

    result = _driver("list-windows", retry_transient=True)
    if not result.get("ok"):
        raise RuntimeError("Could not enumerate desktop windows. Call gui_recover to diagnose.")
    for item in _windows(result):
        if item.get("id") == window_id:
            item = desktop.listed_window(item)
            if item is None:
                continue
            if auto_restore and (item.get("minimized") or desktop.is_minimized(window_id)):
                with _foreground_effect("restore", window_id):
                    gui_overlay.check_cancelled()
                    _invalidate_observations()
                    _activate_driver("restore", window_id)
                    gui_overlay.interruptible_sleep(0.25)
                    restored = not desktop.is_minimized(window_id)
                    _invalidate_observations()
                    if restored:
                        gui_overlay.note_foreground(_resolve_session_id(), hwnd)
                item = {**item, "minimized": not restored, "_auto_restored": bool(restored)}
            return item
    raise ValueError(
        "Window not found. Call gui_list_windows or gui_recover(app=...) to locate a live window."
    )


def _note_recipient(hwnd, *, expected=None):
    sid = _resolve_session_id()
    held = _held_recipient(sid)
    seen = gui_overlay.foreground_identity()
    if (expected is not None and seen != expected) or (held and (held != seen or hwnd != held[0])):
        raise gui_overlay.TargetChangedError()
    gui_overlay.note_foreground(sid, hwnd)
    if hasattr(gui_assist, "input_context"):
        gui_assist.bind_input_window(hwnd, seen)
    if hwnd and seen[0] == hwnd and all(seen):
        _recipient_state(sid)["input_recipient"] = seen
        if getattr(_AUDIT_CTX, "recipient", None) is not None:
            _AUDIT_CTX.recipient = seen
    segments = getattr(_AUDIT_CTX, "segments", None)
    if segments is not None:
        segments.note_receiver(hwnd)


def _ensure_foreground(window_id: str, *, allow_same_process_popup: bool = False) -> bool:
    if _held_recipient(_resolve_session_id(), window_id, allow_modal=allow_same_process_popup):
        return False  # A held sequence may continue at its original modal, never reactivate.
    with _foreground_effect("focus", window_id):
        _check_activation()
        changed = _activate_target(window_id, allow_same_process_popup=allow_same_process_popup)
        _check_activation()
        hwnd = desktop.hwnd_from_id(window_id)
        actual = desktop.foreground_window()
        if actual != hwnd and not (allow_same_process_popup and actual
                                  and desktop._is_target_or_owned_popup(hwnd, actual, verify=True)):
            raise gui_overlay.TargetChangedError()
        _note_recipient(actual)
        return changed


def _check_dispatch():
    gui_overlay.check_cancelled()
    gui_overlay.task_book().check()
    gui_script_engine.check_dispatch_deadline()


@contextlib.contextmanager
def _activation(window_id, *, initial=None):
    """Carry the original foreground through lookup, restore, settling and fallback."""
    previous = getattr(_AUDIT_CTX, "activation", None)
    if previous and previous[0] == window_id:
        yield
        return
    origin = desktop.foreground_window() if initial is None else initial
    reached = False

    def check():
        nonlocal reached
        current = desktop.foreground_window()
        if current == origin and not reached:
            return
        hwnd = desktop.hwnd_from_id(window_id)
        if current == hwnd or (current and desktop._is_target_or_owned_popup(hwnd, current, verify=True)):
            reached = True
        else:
            raise gui_overlay.TargetChangedError()

    _AUDIT_CTX.activation = (window_id, check)
    try:
        yield
    finally:
        _AUDIT_CTX.activation = previous


def _check_activation():
    _check_dispatch()
    if active := getattr(_AUDIT_CTX, "activation", None):
        active[1]()


def _activate_driver(action, window_id):
    _check_activation()
    result = _driver(action, "--window-id", window_id)
    _check_activation()
    return result


def _focus_if_current(window_id):
    _check_activation()
    focused = desktop.force_focus_window(window_id)
    _check_activation()
    return focused


def _activate_target(window_id: str, *, allow_same_process_popup: bool = False) -> bool:
    """Automatically restore and focus the target window before physical input (fast Win32 path first). Returns True if auto-focused."""
    auto_focused = False
    hwnd = desktop.hwnd_from_id(window_id)
    gui_overlay.register_task_window(window_id)
    if allow_same_process_popup and desktop._is_target_or_owned_popup(hwnd, desktop.foreground_window()):
        return False
    if desktop.is_minimized(window_id):
        if _focus_if_current(window_id):
            time.sleep(0.12)
            auto_focused = True
        else:
            _activate_driver("restore", window_id)
            time.sleep(0.22)
            auto_focused = True
    fg = desktop.foreground_window()
    if fg != hwnd and not (allow_same_process_popup and desktop._is_target_or_owned_popup(hwnd, fg)):
        # Fast direct Win32 activation (~3ms; works cleanly even over elevated/fullscreen games or modal dialogs)
        if _focus_if_current(window_id):
            time.sleep(0.06)
            auto_focused = True
    fg = desktop.foreground_window()
    if fg != hwnd and not (allow_same_process_popup and desktop._is_target_or_owned_popup(hwnd, fg)):
        _activate_driver("focus-window", window_id)
        time.sleep(0.16)
        fg = desktop.foreground_window()
        if fg == hwnd or (allow_same_process_popup and desktop._is_target_or_owned_popup(hwnd, fg)):
            auto_focused = True
        elif _focus_if_current(window_id):
            time.sleep(0.10)
            auto_focused = True
    _check_activation()
    desktop.require_foreground(window_id, allow_same_process_popup=allow_same_process_popup)
    return auto_focused


def _launch_app_process(
    app: str,
    args: list[str] | None = None,
    as_admin: bool = False,
) -> tuple[int | None, str, str]:
    return desktop.launch_app(app, args=args, as_admin=as_admin, check_dispatch=_check_dispatch)


def _wait_for_launch(app, resolved, pid, before, wait_ms, *, reuse=False):
    """Prefer the new process tree. Require the same window and process across two polls."""
    root_created = desktop.get_process_create_time(pid) if pid else 0
    match = desktop.launch_filter(app, resolved)
    def identity(w):
        return w["id"], w.get("pid")

    known = {identity(w) for w in before}
    focused_before = {identity(w) for w in before if w.get("is_focused")}
    old_titles = {identity(w): w.get("title") for w in before}
    descendants = {pid} if pid else set()
    tracked = {}
    deadline = time.monotonic() + wait_ms / 1000
    previous = set()
    extended = False
    while True:
        gui_overlay.check_cancelled()
        time.sleep(.25)
        ok, rows, _ = _list_live_windows(app=None)
        branch = desktop.descendant_pids(pid) if pid else set()
        if not root_created or (pid in branch and desktop.get_process_create_time(pid) != root_created):
            branch.clear()  # Numeric process IDs can be reused.
        live = set()
        for child in branch:
            created = desktop.get_process_create_time(child)
            if root_created and created < root_created:
                continue
            if child in tracked and tracked[child] != created:
                continue
            tracked[child] = created
            live.add(child)
        descendants.update(live)
        # Retain verified children after their intermediate launcher exits.
        for w in rows:
            p = w.get("pid")
            if p not in live and tracked.get(p) and desktop.get_process_create_time(p) == tracked[p]:
                live.add(p)
        own = [w for w in rows if w.get("pid") in live and identity(w) not in known] if ok else []
        # A broker may hand off to another process. Timeout alone is never evidence of reuse.
        candidates = own or ((match(rows) or []) if ok and not live else [])
        new = [w for w in candidates if identity(w) not in known]
        pool = new or [w for w in candidates if w.get("is_focused") and
                       (identity(w) not in focused_before or (reuse and w.get("title") != old_titles.get(identity(w))))]
        stable = [w for w in pool if identity(w) in previous]
        previous = {identity(w) for w in pool}
        if stable:
            focused = [w for w in stable if w.get("is_focused")]
            if len(pool) == 1 or len(focused) == 1:
                return (focused or stable)[0], descendants, extended

        now = time.monotonic()
        if now >= deadline:
            if not extended and pid and live - {pid}:
                extended = True
                deadline = now + 4.0
                continue
            return None, descendants, extended


def _ghost_bounds(bounds: Any) -> bool:
    """Keep unknown geometry. Some providers use edges, others use width and height."""
    try:
        if isinstance(bounds, dict):
            width = bounds.get("width", bounds.get("w"))
            height = bounds.get("height", bounds.get("h"))
            if width is None and "right" in bounds and "left" in bounds:
                width = float(bounds["right"]) - float(bounds["left"])
            if height is None and "bottom" in bounds and "top" in bounds:
                height = float(bounds["bottom"]) - float(bounds["top"])
        elif isinstance(bounds, (list, tuple)) and len(bounds) == 4:
            width, height = bounds[2:]
        else:
            return False
        return any(float(x) <= 1.0 for x in (width, height) if x is not None)
    except (TypeError, ValueError):
        return False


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
    count = node.get("children_count")
    has_children = bool(node.get("children")) or (isinstance(count, int) and count > 0)
    b = node.get("bounds")
    if not has_children and _ghost_bounds(b):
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
    root_depth: int = 0,
    constrained: bool = False,
    menu=None,
):
    """
    Cache refs in a per-scope snapshot LRU (up to MAX_SNAPSHOTS_PER_SCOPE snapshots per window)
    so consecutive gui_find / gui_snapshot / gui_annotate calls never overwrite each other.
    """
    if menu and result.get("ok"):
        menu.check(legacy=result.get("engine") != "uia3")
        result["window_id"] = menu.popup.id
    with refs_lock:
        now = time.monotonic()
        # Prune expired refs or refs from a restarted process under the same scope
        for ref, meta in list(observed_refs.items()):
            if meta["expires"] < now:
                del observed_refs[ref]
            elif meta["scope_key"] == scope_key and pid is not None and meta["pid"] is not None and meta["pid"] != pid:
                del observed_refs[ref]
            elif (menu and meta["scope_key"] == scope_key and meta.get("menu")
                  and meta["menu"].identity != menu.identity):
                del observed_refs[ref]
            elif replace_scope and meta["scope_key"] == scope_key:
                del observed_refs[ref]

        if not result.get("ok"):
            return

        native = result.get("engine") == "uia3"
        owner = menu.identity if menu else None
        known = {v["uia_key"]: k for k, v in observed_refs.items()
                 if v.get("uia_key") and v["scope_key"] == scope_key
                 and (v["menu"].identity if v.get("menu") else None) == owner} if native else {}
        # Native references do not pin a disk snapshot. Keep them together in one slot.
        snap_id = "uia3" if native else (_extract_snapshot_id(result, tree) or f"s_{int(now * 1000)}")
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

        def walk(node, depth):
            if isinstance(node, list):
                for child in node:
                    walk(child, depth)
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
                key = node.pop("_uia_key", None) if native else None
                if key:
                    if key not in known:
                        known[key] = f"@u{next(_uia_refs)}"
                    node["ref_id"] = known[key]
                    observed_refs.pop(node["ref_id"], None)
                if ref := node.get("ref_id"):
                    ref_sid = ref.split(":", 1)[0].lstrip("@") if ":" in ref else snap_id
                    # Driver find paths include all ancestors, even when --root is used.
                    path = node.get("path")
                    observed_refs[ref] = {
                        "depth": len(path) if isinstance(path, list) else node.get("depth", depth),
                        "constrained": constrained,
                        "scope_key": scope_key,
                        "pid": pid,
                        "expires": now + REF_TTL_SECONDS,
                        "name": name,
                        "role": role,
                        "native_id": nid,
                        "snapshot_id": ref_sid,
                        "window_id": resolved_wid,
                    }
                    if menu:
                        observed_refs[ref]["menu"] = menu
                    if key:
                        observed_refs[ref].update(uia_key=key, bounds=copy.copy(node.get("bounds")))
                    states = gui_assist.control_states(node.get("states"))
                    if node.get("is_password") or "secure" in states or "password" in states:
                        observed_refs[ref]["secure"] = True
                for key in ("children", "match", "matches", "elements", "nodes", "items"):
                    if key in node:
                        walk(node.get(key), depth + (key == "children"))

        walk(tree, root_depth)
        while len(observed_refs) > 8192:
            observed_refs.pop(next(iter(observed_refs)))


def _require_ref(ref: str, window: dict | None = None) -> dict[str, Any]:
    with refs_lock:
        entry = observed_refs.get(ref)
        # Compact trees show @u123. Accept an omitted sigil only for a
        # known UIA3 key. Never infer a ref from a number, label or position.
        if entry is None and isinstance(ref, str) and re.fullmatch(r"u[0-9]+", ref):
            native = observed_refs.get("@" + ref)
            if native and native.get("uia_key"):
                entry = native
        if entry is None or entry["expires"] < time.monotonic():
            raise ValueError(
                "Stale or unknown ref. Call gui_find, gui_snapshot, or gui_annotate (or gui_recover) to refresh refs."
            )
        if window is not None and entry["pid"] is not None:
            if entry["scope_key"] != window["id"] or entry["pid"] != window["pid"]:
                raise ValueError(
                    "Ref belongs to a different window or expired process. Call gui_find or gui_snapshot on this window."
                )
        checked = dict(entry)
    if checked.get("menu"):
        checked["menu"].check(legacy=not checked.get("uia_key"))
    return checked


def _resolve_root(root: str | None, window_id: str | None) -> tuple[dict, str | None]:
    """Validate before any restore, then recheck the live process after resolving the window."""
    if root is None:
        return {}, window_id
    meta = _require_ref(root)
    owner = meta.get("window_id")
    if window_id and owner and window_id != owner:
        raise ValueError("Ref belongs to a different window. Refresh the root on this window.")
    window_id = window_id or owner
    if window_id and meta.get("pid") is not None:
        # HWNDs can be reused. Never restore a different process while
        # validating an expired root that belonged to a minimized window.
        _require_ref(root, _window(window_id, auto_restore=False))
    return meta, window_id


def _check_control_strings(**fields):
    # Batch dictionaries and gui_script bypass the public Pydantic schemas.
    for name, value in fields.items():
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{name} must be a nonempty string or omitted.")


def _check_control_flags(**fields):
    for name, value in fields.items():
        if type(value) is not bool:
            raise ValueError(f"{name} must be true or false.")


def _uia3_request(op, window, meta=None, *, surface=None, app=None, mutating=False, **params):
    """Only route a live, explicitly scoped top-level window. Preserve all legacy surfaces."""
    if (not window or not window.get("hwnd") or surface not in (None, "window")
            or (meta and not meta.get("uia_key")) or _legacy_wait.get() or not uia3_bridge.enabled()):
        return None
    if app and not desktop.matches_app_filter(window, window.get("app", ""), app):
        return None
    hwnd, pid = window["hwnd"], window["pid"]
    if desktop.window_pid(hwnd) != pid:
        return _stale_uia3()
    try:
        if meta and meta.get("uia_key"):
            # A hint only narrows the candidate set after the COM cache was evicted.
            # Rebinding still requires the original, full ancestry + RuntimeId digest.
            params.update(hint_id=meta.get("native_id"), hint_name=meta.get("name"))
        if mutating:
            _check_dispatch()
            limit = params.get("timeout_ms", 5000)
            left = gui_script_engine.bounded_delay(limit / 1000)
            if left < limit / 1000:
                params["timeout_ms"] = max(1, int(left * 1000))
            _check_dispatch()
        out = uia3_bridge.call(op, hwnd=hwnd, pid=pid, key=(meta or {}).get("uia_key"),
                               mutating=mutating, **params)
        if (mutating and isinstance(out, dict) and isinstance(out.get("error"), dict)
                and out["error"].get("code") == "ACTION_UNCERTAIN"):
            return {**out, "do_not_retry": True}
        return out
    except (gui_overlay.UserCancelledError, gui_overlay.TargetChangedError):
        raise
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {"ok": False, "do_not_retry": True, "error": {"code": "ACTION_UNCERTAIN",
                "message": "Inspect the window before retrying."}} if mutating else None


def _stale_uia3():
    return {"ok": False, "error": {"code": "STALE_REF",
            "message": "Cannot verify the original control. Refresh via gui_find or gui_snapshot."}}


def _legacy_uia3_ref(meta):
    """Never hand an @u token to the legacy driver or rebind by label/position alone."""
    wid, nid = meta.get("window_id"), meta.get("native_id")
    if not wid or not nid or meta.get("secure") or not meta.get("bounds") or meta.get("constrained"):
        return None
    if desktop.window_pid(desktop.hwnd_from_id(wid)) != meta.get("pid"):
        return None
    found = _driver("find", "--window-id", wid, "--native-id", nid, "--exact", "--limit", "2")
    data = (found.get("data") or {}) if found.get("ok") else {}
    matches = data.get("matches") or []
    if len(matches) != 1 or data.get("truncated"):
        return None
    match = matches[0]
    if (not match.get("ref_id") or match.get("name", "") != meta["name"] or match.get("role") != meta["role"]
            or "secure" in (match.get("states") or [])):
        return None
    bounds = _driver("get", match["ref_id"], "--property", "bounds")
    if not bounds.get("ok") or (bounds.get("data") or {}).get("value") != meta["bounds"]:
        return None
    return match["ref_id"]


def _verify_uia_point(window, meta, x, y, *, foreground=True):
    gui_overlay.check_cancelled()
    desktop.require_point(window["id"], x, y, allow_same_process_popup=False)
    verified = _uia3_request("hit-test", window, meta, x=x, y=y)
    if not verified or not verified.get("ok") or not (verified.get("data") or {}).get("verified"):
        raise ValueError("STALE_REF: the target moved or is covered. Refresh with gui_find.")
    if foreground:
        if meta.get("menu"):
            meta["menu"].require_active()
        else:
            desktop.require_foreground(window["id"])
    gui_overlay.check_cancelled()


def _native_ref(ref, window, meta, cmd, *, fallback=True):
    """Normalize the small existing ref-command vocabulary, including script/batch calls."""
    wid = meta["window_id"]
    window = window or desktop.inspect_window_by_id(wid)
    if not window or window["pid"] != meta["pid"]:
        return _stale_uia3()
    op = cmd[0] if cmd[0] != "--headed" else cmd[1]
    if op not in ("get", "is", "click", "check", "uncheck", "hover", "scroll", "scroll-to", "select",
                  "expand", "collapse", "clear", "set-value", "focus"):
        raise ValueError("Unrecognized control operation.")
    params = {}
    if op in ("is", "get"):
        params["property"] = cmd[3]
    elif op in ("select", "set-value"):
        params["value"] = cmd[2]
    elif op == "scroll":
        params.update(direction=cmd[3], amount=int(cmd[5]))
    elif op == "hover":
        if meta.get("menu"):
            meta["menu"].require_active()
        else:
            _ensure_foreground(wid)
        x, y = _resolve_ref_center(ref, window)
        _verify_uia_point(window, meta, x, y)
        _guard_held_point(x, y)
        _check_input()
        return _driver("--headed", "hover", f"--xy={x},{y}", allow_repair=not meta.get("menu"))
    if len(cmd) >= 4 and cmd[-2] == "--timeout-ms":
        params["timeout_ms"] = int(cmd[-1])
    result = _uia3_request(op, window, meta, mutating=op not in ("is", "get"), **params)
    if result is None:
        # Even exact AutomationId + bounds cannot prove record identity after a row is recycled.
        old = _legacy_uia3_ref(meta) if fallback and op in ("get", "is") else None
        if old:
            gui_overlay.check_cancelled()
            return _driver(cmd[0], old, *cmd[2:])
        return _stale_uia3()
    if result.get("ok"):
        data = result["data"]
        if ref.startswith("u"):
            ref = "@" + ref
        data["ref"] = ref
        if op == "click" and data.get("pointer"):
            if meta.get("menu"):
                meta["menu"].require_active()
                x, y = _resolve_ref_center(ref, window)

                def still_on_item():
                    _verify_uia_point(window, meta, x, y)
                    return win32_input.get_cursor_pos() == (x, y)

                _verify_uia_point(window, meta, x, y)
                return _point_click(wid, x, y, "left", 1, before_press=still_on_item)
            _ensure_foreground(wid)
            x, y = _resolve_ref_center(ref, window)
            return _point_click(wid, x, y, "left", 1, verify=lambda: _verify_uia_point(window, meta, x, y))
        if result.pop("refreshed", False):
            result["ref_auto_refreshed"] = {"from": ref, "to": ref}
    return result


def _call_ref_driver(ref: str, window: dict | None, build_cmd, retry_transient: bool = False) -> dict:
    """
    Execute an agent-desktop ref command. If agent-desktop evicted an older snapshot from its own
    cache (REF_NOT_FOUND / STALE_REF) while our LRU still has locator metadata (native_id / role+name),
    transparently re-locate via `find --exact` and retry once.
    """
    meta = _require_ref(ref, window)
    cmd = build_cmd(ref)
    menu = meta.get("menu")
    if menu:
        if cmd[0] == "--headed" and not meta.get("uia_key"):
            menu.require_active()
        res = (_native_ref(ref, window, meta, cmd, fallback=False) if meta.get("uia_key")
               else _driver(*cmd, allow_repair=False))
        if cmd[0] in ("get", "is"):
            menu.check(legacy=not meta.get("uia_key"))
        return res
    if meta.get("uia_key"):
        return _native_ref(ref, window, meta, cmd)
    res = _driver(*cmd, retry_transient=retry_transient)
    # Whole-window lookup cannot preserve a menu, subtree or state constraint.
    # A different control may have the same name even if it is the only match.
    if meta.get("constrained") or not isinstance(res, dict):
        return res
    error = res.get("error")
    err_code = error.get("code") if isinstance(error, dict) else res.get("error_code")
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


def _check_input_edge():
    gui_overlay.check_input_signal()
    _require_recipient(getattr(_AUDIT_CTX, "recipient", None))
    segments = getattr(_AUDIT_CTX, "segments", None)
    if segments is not None:
        segments.verify_receiver()
    gui_overlay.task_book().check()
    gui_script_engine.check_input_deadline()
    if hasattr(gui_assist, "input_context"):
        gui_assist.verify_bound_focus()


def _check_input():
    gui_overlay.check_cancelled()
    gui_overlay.task_book().check()
    _require_recipient(getattr(_AUDIT_CTX, "recipient", None))
    segments = getattr(_AUDIT_CTX, "segments", None)
    if segments is not None:
        segments.verify_receiver()
    gui_script_engine.check_input_deadline()
    if hasattr(gui_assist, "input_context"):
        gui_assist.verify_input_window()


def _check_mouse_args(args):
    if args.get("window_id", 0) is None:
        raise ValueError("Omit window_id instead of passing null.")
    if any(type(args.get(k, 0)) is not int for k in ("x", "y", "count")):
        raise ValueError("x, y and count must be integers.")
    if type(args.get("ensure_active", True)) is not bool:
        raise ValueError("ensure_active must be boolean.")


def _changed_click():
    return {"ok": False, "error_code": "TARGET_CHANGED", "count": 0, "error": "No enabled click target at this point."}


def _button_busy():
    return {"ok": False, "error_code": "BUTTON_BUSY", "do_not_retry": True,
            "error": "Another mouse gesture is still in progress."}


def _pointer_helper(fn):
    """Batch and script helpers can also run without a public tool wrapper."""
    @functools.wraps(fn)
    def guarded(*args, **kwargs):
        with _key_sequence() as ready:
            if not ready or win32_input.held_button():
                error = _button_busy()
                return (error, None) if fn.__name__ == "_hover_reveal" else error
            return fn(*args, **kwargs)
    return guarded


def _guard_held_point(x, y):
    held = _held_recipient(_resolve_session_id())
    if held:
        hit = desktop.point_identity(None, x, y)
        if not hit or hit[2:] != held[:2]:
            raise gui_overlay.TargetChangedError()
    return held


def _position_held_button(target, window_id, x, y):
    """Move only while the last cursor, owner and foreground still belong to the gesture."""
    _check_input()
    if not target:
        return False
    wid = target["window_id"]
    if window_id is not None and window_id != wid:
        return False

    def valid():
        return (desktop.foreground_window() == target["foreground"] and
                (wid is None or (desktop.window_pid(target["owner"]) == target["pid"]
                                 and desktop.is_window_enabled(target["owner"]))))
    try:
        last = target["xy"]
        if (win32_input.get_cursor_pos() != last or not valid()
                or desktop.point_identity(wid, *last) != target["identity"]):
            return False
        dest = target["identity"] if (x, y) == last else desktop.point_identity(wid, x, y)
        if not dest or not valid():
            return False
        if not win32_input.move_held(target, x, y, _check_input_edge):
            return False
        if (win32_input.get_cursor_pos() != (x, y) or not valid()
                or desktop.point_identity(wid, x, y) != dest):
            return False
        target.update(xy=(x, y), identity=dest)
        return True
    except gui_overlay.UserCancelledError:
        raise
    except (ValueError, OSError, RuntimeError):
        return False


def _point_click(
    window_id: str | None,
    x: int,
    y: int,
    button: Button,
    count: int,
    *,
    ensure_active: bool = True,
    verify=None,
    before_press=None,
    modifiers=None,
    hold=False,
):
    if type(count) is not int or count not in (1, 2, 3):
        raise ValueError("Click count must be 1, 2, or 3.")
    _check_input()
    activated_wid = None
    with _key_sequence() as acquired:
        if not acquired:
            return {"ok": False, "error_code": "KEY_BUSY", "do_not_retry": True,
                    "count": 0, "error": "A key sequence is already in progress."}
        if win32_input.held_button():
            return _button_busy()
        held_target = _guard_held_point(x, y)
        check_hover = verify is not None or before_press is not None
        if verify is not None:
            _ensure_foreground(window_id)
            desktop.require_point(window_id, x, y)

            def before_press():
                verify()
                return win32_input.get_cursor_pos() == (x, y)
        elif before_press is None:
            if window_id is not None:
                owner = desktop.hwnd_from_id(window_id)
                owner_pid = desktop.window_pid(owner)
                if not owner_pid or not desktop.is_window_enabled(owner):
                    return _changed_click()
                if ensure_active:
                    _ensure_foreground(window_id, allow_same_process_popup=True)
                target = desktop.point_identity(window_id, x, y)
                if not target or desktop.window_pid(owner) != owner_pid:
                    return _changed_click()
            else:
                before_lookup = desktop.foreground_window()
                target = desktop.point_identity(None, x, y)
                if target is None:
                    return _changed_click()
                excl = gui_overlay.own_overlay_hwnds()
                if held_target:
                    if target[2:] != held_target[:2]:
                        raise gui_overlay.TargetChangedError()
                    initial_fg = held_target[0]
                elif ensure_active:
                    _check_input()
                    with _activation(f"w-{target[2]}", initial=before_lookup):
                        _check_activation()
                        info = desktop.activate_window_under_point(x, y, exclude_hwnds=excl, expected=target[2:])
                        _check_activation()
                    if info.get("reason") == "target_changed":
                        raise gui_overlay.TargetChangedError()
                    if info.get("reason") in ("no_window", "focus_failed"):
                        return _changed_click()
                    initial_fg = desktop.foreground_window()
                    if info.get("reason") in ("activated", "already_foreground") and initial_fg not in (
                            target[2], desktop.hwnd_from_id(info["window_id"])):
                        return _changed_click()
                    if info.get("window_id"):
                        gui_overlay.register_task_window(info["window_id"])
                    if initial_fg == target[2] or (info.get("window_id") and
                            initial_fg == desktop.hwnd_from_id(info["window_id"])):
                        _note_recipient(initial_fg)
                    if info.get("activated"):
                        activated_wid = info.get("window_id")
                        gui_overlay.interruptible_sleep(.06)
                else:
                    wid = desktop.top_window_id_at_point(x, y, exclude_hwnds=excl)
                    if wid:
                        gui_overlay.register_task_window(wid)

            def before_press():
                try:
                    if window_id is not None:
                        if desktop.window_pid(owner) != owner_pid or not desktop.is_window_enabled(owner):
                            return False
                        if ensure_active:
                            desktop.require_foreground(window_id, allow_same_process_popup=True)
                    elif ensure_active and desktop.foreground_window() != initial_fg:
                        return False
                    return bool(desktop.point_identity(window_id, x, y) == target
                                and win32_input.get_cursor_pos() == (x, y))
                except gui_overlay.UserCancelledError:
                    raise
                except (ValueError, OSError, RuntimeError):
                    return False

        if hold and not ensure_active:
            original = gui_overlay.foreground_identity()
            if not all(original) or original[:2] != target[2:]:
                raise gui_overlay.TargetChangedError()
            _AUDIT_CTX.recipient = original

        _check_input()
        if gui_overlay.is_smooth_cursor():
            win32_input.mouse_glide_to(x, y, duration_ms=200, settle_ms=200, cancel_check=_check_input)
        else:
            win32_input.mouse_move(x, y)
            if check_hover:
                gui_overlay.interruptible_sleep(.06)
        args = dict(button=button, modifiers=modifiers, cancel_check=_check_input,
                    verify_positioned=before_press, session_id=_resolve_session_id(),
                    scope=getattr(_AUDIT_CTX, "key_scope", None))
        if hold:
            info = dict(window_id=window_id, xy=(x, y), identity=target, button=button,
                        owner=owner if window_id else None, pid=owner_pid if window_id else None,
                        foreground=desktop.foreground_window())
            res = win32_input.mouse_down(x, y, target=info, check_edge=_check_input_edge, **args)
            if res.get("ok") and not ensure_active:
                _recipient_state(args["session_id"])["input_recipient"] = original
        else:
            res = win32_input.mouse_click(x, y, count=count, check_edge=_check_input_edge, **args)
        if res.get("ok"):
            gui_overlay.show_click_ripple(x, y, button=button)
        if activated_wid:
            res["activated_window_id"] = activated_wid
        return res


def _with_click(result, click, field="click_result"):
    result[field] = click
    if not click.get("ok"):
        result.update({key: click[key] for key in (
            "error", "error_code", "do_not_retry", "user_interrupted", "paused", "reason", "message",
            "partial_input_possible"
        ) if key in click})
        result["ok"] = False
    return result


@mcp.tool(annotations=READ)
def gui_doctor(session_id: str | None = None) -> dict:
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
            SafetyOverlay=_public_task_status(gui_overlay.status(session_id=_resolve_session_id()), _resolve_session_id()),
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
@_invalidates_perception(lambda a: a.get("action", "status") != "status")
def gui_control(
    action: Annotated[
        ControlAction,
        Field(description="set_task sets title/mode without holding the desktop. start_task takes control "
              "or continues suspend_task. resume only clears a global pause with user permission."),
    ] = "status",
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
    execution_mode: Literal["background", "foreground"] | None = None,
    mode_scope: Literal["task", "session", "default"] | None = None,
    task_generation: Annotated[int | None, Field(description="For delayed control, use the generation from start_task.")] = None,
) -> dict:
    """Manage user control, desktop sessions and the HUD. status reports pause, lease, queue, focus and preferences.
    set_task sets the title and execution_mode without taking control. start_task holds the desktop.
    suspend_task releases control for
    external waits or user_assist, retaining focus history. Resume the same session with start_task.
    end_task releases control and normally restores focus once. release_lease keeps suspended history.
    pause stops active and queued work until resumed. Never resume a user interruption without permission.
    Reuse the returned session_id on every step, including end_task. For task-only execution_mode
    use set_task or configure with mode_scope=task. Only the default mode persists.
    Background minimizes desktop use. Foreground requests visible steps. start_task overrides this task.
    test_hud previews the overlay. audit_log reads recent redacted actions."""
    opt_sid = _resolve_session_id(session_id)
    if execution_mode is not None and execution_mode not in ("background", "foreground"):
        raise ValueError("Use background or foreground.")
    if execution_mode is not None and action not in ("start_task", "configure", "set_task"):
        raise ValueError("Set execution_mode with start_task, set_task or configure.")
    if mode_scope and (not execution_mode or (action != "configure" and mode_scope != "task")):
        raise ValueError("Use configure with execution_mode to set the session or default mode.")
    if action == "status":
        return gui_overlay.status(session_id=opt_sid)
    if action == "set_task":
        if execution_mode is not None:
            opt_sid = _resolve_session_id(session_id)
            gui_overlay.configure(execution_mode=execution_mode, mode_scope="task", session_id=opt_sid, persist=False)
        return gui_overlay.set_task(task, session_id=opt_sid)
    if action == "start_task":
        try:
            return gui_overlay.start_task(
                task=task,
                execution_mode=execution_mode,
                handoff_mode=handoff_mode,
                session_id=_resolve_session_id(session_id),
                lease_wait_ms=lease_wait_ms,
            )
        except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError) as exc:
            return dict(exc.payload)
    if action == "suspend_task":
        result = gui_overlay.suspend_task(task=task, handoff_mode=handoff_mode, session_id=opt_sid)
        if result.get("task_suspended") and result.get("ok"):
            result["next_action"] = "start_task"
        return result
    if action == "end_task":
        _best_effort_release_browser_wake()
        return gui_overlay.end_task(restore_focus=restore_focus, settle_ms=settle_ms, session_id=opt_sid)
    if action == "release_lease":
        return gui_overlay.release_lease(session_id=opt_sid)
    if action == "audit_log":
        return gui_audit.read_recent(limit=limit)
    if action == "resume":
        if session_id or task_generation is not None or gui_overlay.status(session_id=opt_sid).get("task_suspended"):
            return {"ok": False, "error_code": "USE_START_TASK",
                    "error": "To continue a suspended task use start_task with the same session_id. "
                             "Global resume requires user permission and no task arguments.",
                    "next_action": "start_task"}
        return gui_overlay.resume(expected=_RESUME_TOKEN.get())
    if action == "pause":
        if task_generation is not None:
            return {"ok": False, "error_code": "GLOBAL_ACTION", "do_not_retry": True,
                    "error": "pause is global. To hand off one task use suspend_task with its session_id."}
        return gui_overlay.trigger_cancel("manual_pause", release_inputs=True)
    if action == "configure":
        return gui_overlay.configure(
            session_id=opt_sid,
            execution_mode=execution_mode,
            mode_scope=mode_scope or "default",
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


def _prune_snapshot_history() -> int:
    """Keep recent or active agent-desktop snapshots. Never recursively delete a tree."""
    data = os.environ.get("PLUGIN_DATA", "").strip()
    base = Path(data) if data else PLUGIN_ROOT / "state"
    now = time.time()
    with refs_lock:
        in_use = {entry.get("snapshot_id") for entry in observed_refs.values()
                  if entry.get("expires", 0) > time.monotonic()}

    def ordinary_directory(path):
        info = path.lstat()
        return (stat.S_ISDIR(info.st_mode)
                and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)

    def stamp(path):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return None
        return max(info.st_mtime, info.st_atime)

    removed = 0
    for name in ("standard", "elevated"):
        root = base / name / "snapshots"
        try:
            if not all(ordinary_directory(p) for p in (base, root.parent, root)):
                continue
            boundary = root.resolve(strict=True)
            entries = list(root.iterdir())
        except (OSError, RuntimeError):
            continue
        candidates = []
        for folder in entries:
            try:
                if not re.fullmatch(r"s[A-Za-z0-9_-]+", folder.name) or not ordinary_directory(folder):
                    continue
                refmap = folder / "refmap.json"
                accessed = stamp(refmap)
                if accessed is not None:
                    candidates.append((max(accessed, folder.stat().st_mtime), folder))
            except OSError:
                continue
        # Per integrity bucket. Under low churn even an old ref can still be useful.
        for used, folder in sorted(candidates, reverse=True)[16:]:
            if used >= now - 86400 or folder.name in in_use:
                continue
            try:
                refmap = folder / "refmap.json"
                if (not ordinary_directory(folder) or refmap.resolve(strict=True) != boundary / folder.name / "refmap.json"
                        or list(folder.iterdir()) != [refmap]):
                    continue
                current = stamp(refmap)
                if current is None or current > used or folder.stat().st_mtime > used:
                    continue
                refmap.unlink()
                folder.rmdir()
                removed += 1
            except (OSError, RuntimeError):
                # A concurrent capture, read lock, or a different integrity level.
                continue
    return removed


@mcp.tool(annotations=WRITE)
@_invalidates_perception()
def gui_recover(
    window_id: str | None = None,
    app: str | None = None,
    relaunch: bool = False,
    reload_scope: bool = True,
    session_id: str | None = None,
) -> dict:
    """Recover stalled desktop helpers and clear stale refs. reload_scope refreshes helper modules.
    An explicit target may be restored or relaunched. Never retry an uncertain write or recover a user stop."""
    if gui_overlay.task_book().has_other_reservations(_resolve_session_id()):
        return {"ok": False, "error_code": "HELPERS_BUSY", "retryable": True,
                "error": "Cannot reset helpers while a different task retains desktop control."}
    if app is not None and not app.strip():
        raise ValueError("Provide an application name or omit app.")
    if window_id is not None:
        desktop.hwnd_from_id(window_id)
    with lock, _key_sequence() as ready, contextlib.ExitStack() as checks:
        admitted = gui_overlay.input_signal()
        if not ready or win32_input.held_button() or win32_input.has_held_keys():
            return {"ok": False, "error_code": "KEY_BUSY", "do_not_retry": True,
                    "error": "Finish the pending input before reloading helpers."}
        actions: list[str] = []

        if not reload_scope and uia3_bridge.reset():
            actions.append("recycled_uia3_worker")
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

        removed = _prune_snapshot_history()
        if removed:
            actions.append(f"cleaned_{removed}_expired_snapshots")

        with refs_lock:
            cleared = len(observed_refs)
            observed_refs.clear()
            scope_snapshots.clear()
        if cleared:
            actions.append(f"cleared_{cleared}_cached_refs")

        if reload_scope:
            try:
                if uia3_bridge.reload_worker():
                    actions.append("recycled_uia3_worker")
                actions.append("reloaded_uia3_bridge")
            except Exception as exc:
                actions.append(f"reload_uia3_failed:{exc}")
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
                importlib.reload(vision_tools.wgc_capture)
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
                importlib.reload(win_office.openxml_reader)
                importlib.reload(win_office)
                actions.append("reloaded_win_office")
            except Exception as exc:
                actions.append(f"reload_win_office_failed:{exc}")
            try:
                cdp_bridge.clear_connections()
                importlib.reload(cdp_bridge)
                actions.append("reloaded_cdp_bridge")
            except Exception as exc:
                actions.append(f"reload_cdp_bridge_failed:{exc}")
            try:
                browser_ext_bridge.reset()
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
                saved_session = (
                    gui_overlay.export_session_state()
                    if hasattr(gui_overlay, "export_session_state")
                    else None
                )
                with gui_overlay.helper_reload():
                    importlib.reload(gui_overlay)
                gui_overlay.register_on_cancel(lambda _reason: _kill_tracked_children())
                gui_overlay.register_focus_restorer(_restore_hwnd_focus)
                if not gui_overlay.is_paused() and saved_session and hasattr(gui_overlay, "import_session_state"):
                    if gui_overlay.import_session_state(saved_session):
                        actions.append("preserved_focus_session")
                actions.append("reloaded_gui_overlay")
            except Exception as exc:
                actions.append(f"reload_gui_overlay_failed:{exc}")

        # A helper reload deliberately retires the previous cancellation event.
        # Keep any actual stop that preceded it and pin the new signal across
        # preflight, app resolution and all foreground dispatches.
        if reload_scope:
            checks.enter_context(gui_overlay.cancellation_scope(
                None if admitted.reason == "helper_reload" else admitted))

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
        list_ok, live_wins, list_err = _list_live_windows(app=None)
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

        # Only diagnostics may run without a live input request.
        _AUDIT_CTX.recovering = False
        before_recovery = live_wins
        problem = None
        relaunched = False
        recovery_match = None
        if app:
            resolved = None
            if relaunch and not desktop.is_uri_scheme(app):
                try:
                    resolved = desktop.launch_executable(app)
                except FileNotFoundError:
                    pass
            recovery_match = desktop.launch_filter(app, str(resolved) if resolved else None)
            live_wins = recovery_match(before_recovery)
            if live_wins is None:
                problem = "TARGET_UNVERIFIED"
                live_wins = []

        target_window = None
        if window_id and not problem:
            target_window = next((w for w in live_wins if w["id"] == window_id), None)
            if not target_window:
                if any(w["id"] == window_id for w in before_recovery):
                    problem = "TARGET_MISMATCH"
                else:
                    actions.append(f"window_not_found_{window_id}")
                    if live_wins and app:
                        problem = "TARGET_NOT_FOUND"
        elif app and not problem:
            if len(live_wins) == 1:
                target_window = live_wins[0]
            elif live_wins:
                problem = "AMBIGUOUS_TARGET"

        if not target_window and app and relaunch and not problem:
            with _foreground_effect("relaunch", None, stay=True):
                _check_dispatch()
                try:
                    r_pid, resolved_target, launch_mode = _launch_app_process(app)
                except FileNotFoundError:
                    problem = "TARGET_NOT_FOUND"
                else:
                    relaunched = True
                    actions.append(f"relaunched_{app}({launch_mode})")
                    target_window, _, _ = _wait_for_launch(app, resolved_target, r_pid, before_recovery, 8000)
                    live_wins = [target_window] if target_window else []
                    if not target_window:
                        problem = "WINDOW_NOT_READY"

        if target_window:
            wid = target_window["id"]
            minimized = target_window.get("minimized") or desktop.is_minimized(wid)
            with (_foreground_effect("recover", wid, stay=True) if minimized or window_id
                  else contextlib.nullcontext()):
                if minimized:
                    if not window_id or not _focus_if_current(wid):
                        _check_dispatch()
                        _activate_driver("restore", wid)
                        time.sleep(0.25)
                if window_id:
                    if desktop.foreground_window() != desktop.hwnd_from_id(wid):
                        if not _focus_if_current(wid):
                            _check_dispatch()
                            _activate_driver("focus-window", wid)
                            time.sleep(0.18)
                            if desktop.foreground_window() != desktop.hwnd_from_id(wid):
                                _focus_if_current(wid)
                    if desktop.foreground_window() == desktop.hwnd_from_id(wid):
                        actions.append(f"focused_{wid}")
            _invalidate_observations()
            listed, refreshed, _ = _list_live_windows(app=None)
            live_wins = refreshed if listed else []
            if relaunched:
                live_wins = [w for w in live_wins if w["id"] == wid]
            elif recovery_match:
                live_wins = recovery_match(live_wins) or []
            pid = target_window.get("pid")
            target_window = next((w for w in live_wins if w["id"] == wid and w.get("pid") == pid), None)
            if not target_window:
                problem = "TARGET_LOST"
            elif target_window.get("minimized") or desktop.is_minimized(wid):
                problem = "RESTORE_FAILED"
            elif window_id and desktop.foreground_window() != desktop.hwnd_from_id(wid):
                problem = "FOCUS_FAILED"
            elif minimized:
                actions.append(f"restored_{wid}")
        elif (window_id or app) and not problem:
            problem = "TARGET_NOT_FOUND"

        return {
            "ok": problem is None,
            "status": "recovered" if not problem else "target_unavailable",
            **({"error_code": problem, "error": "Check app and window_id against the current window list."} if problem else {}),
            **({"do_not_retry": True} if relaunched and problem else {}),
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


def _window_app_key(window: dict) -> str:
    return str(window.get("app") or window.get("process_name") or "").rsplit("\\", 1)[-1].casefold().removesuffix(".exe")


def _window_profile(window: dict, elevations: dict[int, bool | None]) -> dict:
    """Cheap routing hints only. Never walk the accessibility tree to list windows."""
    name = _window_app_key(window)
    zero = bool(window.get("zero_uia", name in {"weixin", "wechat", "wechatappex"}))
    if name in {"chrome", "msedge", "brave", "vivaldi", "opera", "chromium"}:
        channel = "browser"
    elif name == "explorer":
        channel = "explorer"
    elif win_office.has_open_office_window([{"app": name}]):
        channel = "office"
    else:
        channel = "vision" if zero else "uia"
    pid = int(window.get("pid") or 0)
    if pid and pid not in elevations:
        try:
            elevations[pid] = desktop.is_process_elevated(pid)
        except OSError:
            elevations[pid] = None
    return {"recommended_channel": channel, "zero_uia": zero,
            "heavy_electron": _is_heavy_electron_target({"app": name}, None), "is_elevated": elevations.get(pid)}


def _overview_tab(tab: dict) -> dict:
    original = str(tab.get("url") or "")
    url, truncated = browser_ext_bridge.compact_tab_url(original.split("#", 1)[0], max_len=120)
    title = str(tab.get("title") or "").strip()
    if re.match(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*://|(?:[\w-]+\.)+[\w-]+[/?#])", title):
        # Extension titles may already be cut off before an authority's '@'.
        # Derive URL-like titles from the sanitized, complete tab URL only.
        title = url
    result = {**tab, "url": url, "title": title[:60]}
    if truncated or "#" in original:
        result["url_truncated"] = True
    return result


def _direct_cdp_overview() -> dict:
    try:
        info = cdp_bridge.discover(timeout=0.08, fast_probe=True)
        if info.get("ok"):
            raw = info.get("tabs") or []
            tabs = [_overview_tab({key: tab.get(key) for key in ("id", "url", "title")}) for tab in raw[:20]]
            result = {"available": True, "bridge": "cdp", "port": info.get("port"), "tab_count": len(raw), "tabs": tabs}
            if len(info.get("endpoints") or []) > 1:
                result["endpoints"] = [
                    {"port": ep.get("port"), "browser": str(ep.get("browser") or "")[:60],
                     "tab_count": ep.get("page_count", len(ep.get("tabs") or []))}
                    for ep in info["endpoints"]
                ]
            return result
    except Exception:
        pass
    return {"available": False, "port": None, "tab_count": 0, "tabs": []}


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

    target_key = tuple((w.get("id"), w.get("pid"), w.get("app"), w.get("title")) for w in targets)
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
        "clients": ext_st.get("clients") or [],
    }

    if include_cdp:
        direct = _observe("cdp", cdp_bridge.discover, _direct_cdp_overview)
        if ext_st.get("connected"):
            channels["browser_cdp"] = {
                "available": True,
                "bridge": "extension",
                "port": None,
                "tab_count": int(ext_st.get("tab_count") or 0),
                "tabs": [_overview_tab(t) for t in list(ext_st.get("tabs") or [])[:20]],
            }
            if direct["available"]:
                channels["direct_cdp"] = direct
        else:
            channels["browser_cdp"] = direct

    if any(_window_app_key(window) == "explorer" for window in targets):
        try:
            result = _observe("explorer", (target_key, win_system.list_explorer_windows),
                              lambda: win_system.list_explorer_windows(limit=1), lambda res: res.get("ok"))
            channels["explorer"] = {
                "available": bool(result.get("ok")), "count": result.get("count", 0),
                "windows": [{k: row.get(k) for k in ("hwnd", "path", "selected_count")}
                            for row in (result.get("windows") or [])[:10]],
            }
        except Exception:
            channels["explorer"] = {"available": False, "count": 0, "windows": []}

    try:
        channels["office"] = _observe("office", (target_key, win_office.quick_overview),
                                      lambda: win_office.quick_overview(targets))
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
    """List windows by app or title, including IDs and recommended channels. The default overview includes
    foreground, desktop, lease, sessions, Office and browser tabs. Pass tabs[].id as tab_id.
    Use include_context=false for a minimal list. on_current_virtual_desktop can be unknown."""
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
    elevations: dict[int, bool | None] = {}
    out: dict[str, Any] = {"ok": True, "windows": [
        {**w, "profile": _window_profile(w, elevations)} for w in targets
    ]}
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
    """Launch by app name, shortcut or URI, or manage one window by window_id. Launch uses standard
    privileges by default. Use physical screen coordinates and a monitor_index from gui_system."""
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
            listed, before_all, _ = _list_live_windows(app=None)
            if not listed:
                return {"ok": False, "error": "Cannot enumerate windows before launch.", "window_id": None}
            _check_dispatch()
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

            discovered, desc_pids, extended_once = _wait_for_launch(
                app, resolved_target, pid, before_all, wait_ms, reuse=bool(url or launch_args)
            )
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
            if discovered is None:
                out_launch["window_pending"] = True
            if extended_once:
                out_launch["extended_wait"] = True
            if discovered and discovered.get("id"):
                _note_recipient(desktop.hwnd_from_id(discovered["id"]))
            return out_launch
        if window_id is None:
            raise ValueError("Specify a window_id returned by gui_list_windows.")
        _window(window_id, auto_restore=(action in ("focus", "move", "resize", "snap_left", "snap_right", "center", "move_to_monitor")))
        _check_dispatch()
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

            def focused(method, result=None):
                _check_activation()
                actual = desktop.foreground_window()
                if actual != hwnd and not (actual and desktop._is_target_or_owned_popup(hwnd, actual, verify=True)):
                    return None
                _note_recipient(actual)
                return {**(result or {}), "ok": True, "window_id": window_id, "method": method}

            if confirmed := focused("already_foreground"):
                return confirmed
            _focus_if_current(window_id)
            if confirmed := focused("win32_force_focus"):
                return confirmed
            result = _activate_driver("focus-window", window_id)
            if confirmed := focused("focus-window", result if result.get("ok") else None):
                return confirmed
            _focus_if_current(window_id)
            if confirmed := focused("win32_force_focus_retry"):
                return confirmed
            # A follow-up implicit key must never fall back to the previous app.
            raise gui_overlay.TargetChangedError()
        return _driver(action, "--window-id", window_id)


_CHROMIUM_APPS = (
    "chrome", "msedge", "edge", "electron", "code", "antigravity", "chatgpt", "weixin",
    "cursor", "windsurf", "slack", "discord", "notion", "obsidian", "feishu", "lark",
    "teams", "webview2", "msedgewebview2", "tauri",
)


def _is_chromium(window: dict) -> bool:
    names = (str(window.get(k) or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()
             for k in ("app", "process", "process_name"))
    return any(token in name for name in names for token in _CHROMIUM_APPS)


def _wake_window_a11y(window_id: str, timeout_s: float = 1.2) -> bool:
    """Request accessibility, then poll for an enabled document within one shared deadline."""
    end = time.monotonic() + min(1.2, timeout_s)
    done = threading.Event()
    stop = threading.Event()
    ready = False

    def probe() -> None:
        nonlocal ready
        try:
            desktop.wake_window_a11y(window_id)
            delay = .04
            while not stop.is_set() and time.monotonic() < end:
                remaining = end - time.monotonic()
                if gui_assist.uia_document_ready(desktop.hwnd_from_id(window_id), max(1, int(remaining * 1000))):
                    ready = True
                    return
                stop.wait(min(delay, max(0, end - time.monotonic())))
                delay = min(.16, delay * 1.6)
        except (OSError, ValueError, RuntimeError):
            pass  # Readiness is advisory. The caller can still try the normal read.
        finally:
            done.set()

    gui_overlay.check_cancelled()
    threading.Thread(target=probe, daemon=True, name="uia-ready").start()
    try:
        while time.monotonic() < end and not done.wait(min(.05, max(0, end - time.monotonic()))):
            gui_overlay.check_cancelled()
        return ready
    finally:
        stop.set()


def _compact_snapshot(tree: Any) -> tuple[str, int]:
    """One line per retained node. All action refs remain fully qualified."""
    rows: list[str] = []
    ref_count = 0
    # JSON leaves these Unicode separators literal when ensure_ascii=False.
    separators = str.maketrans({c: f"\\u{ord(c):04x}" for c in "\x85\u2028\u2029"})

    def walk(node: Any, depth: int) -> None:
        nonlocal ref_count
        if not isinstance(node, dict):
            return
        parts = []
        if node.get("ref_id"):
            parts.append(str(node["ref_id"]))
            ref_count += 1
        parts.append(str(node.get("role") or "node"))
        states = gui_assist.control_states(node.get("states"))
        name = node.get("name") or node.get("title") or ""
        if name:
            parts.append(json.dumps(str(name), ensure_ascii=False))
        value = node.get("value")
        secure = node.get("is_password") or "secure" in states or "password" in states
        if not secure and value not in (None, "", name):
            parts.append("=" + json.dumps(str(value), ensure_ascii=False))
        if node.get("read_only_ref"):
            states = [*states, "read_only_ref"]
        if states:
            parts.append("[" + ",".join(map(str, states)) + "]")
        if not name and node.get("native_id"):
            native = node["native_id"]
            key = native.get("value") if isinstance(native, dict) else native
            if key:
                parts.append("id=" + json.dumps(str(key), ensure_ascii=False))
        rect = _extract_candidate_bounds(node)
        if rect:
            parts.append("(" + ",".join(str(round(v)) for v in rect) + ")")
        children = node.get("children") or []
        count = node.get("children_count")
        if isinstance(count, int) and count > len(children):
            parts.append(f"+{count - len(children)}")
        rows.append("  " * depth + " ".join(parts).translate(separators))
        for child in children:
            walk(child, depth + 1)

    walk(tree, 0)
    return "\n".join(rows), ref_count


@mcp.tool(annotations=READ)
def gui_snapshot(
    window_id: str | None = None,
    max_depth: int = 10,
    surface: SurfaceKind = "window",
    force_electron_a11y: bool = False,
    timeout_ms: int = 5000,
    include_zero_bounds: bool = False,
    skeleton: bool = False,
    root: str | None = None,
    format: Literal["full", "compact"] = "full",
    interactive: bool = True,
    session_id: str | None = None,
) -> dict:
    """Read a UIA tree. Window snapshots require window_id or root. Reuse window_id after each action.
    Start with skeleton=true and format="compact" for data.tree. Set interactive=false for static labels.
    Use a returned ref_id as root for one subtree. For a menu use its returned window_id.
    Bounds use physical pixels. Never act on read_only_ref nodes. max_depth 1–15."""
    _check_control_flags(interactive=interactive, skeleton=skeleton, include_zero_bounds=include_zero_bounds)
    if format not in ("full", "compact"):
        raise ValueError("format must be full or compact.")
    if not 1 <= max_depth <= 15:
        raise ValueError("max_depth must be between 1 and 15.")
    if not 500 <= timeout_ms <= 30000:
        raise ValueError("timeout_ms must be between 500 and 30000.")
    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK:
        _require_desktop()
        window = None
        cmd = ["snapshot", "-i", "--compact", "--include-bounds", "--max-depth", str(max_depth), "--timeout-ms", str(timeout_ms)]
        if not interactive:
            cmd.remove("-i")
        if skeleton:
            cmd.append("--skeleton")
        menu = _menu_scope(surface, window_id, None, root)
        if menu:
            window_id, surface = menu.popup.id, "menu"
        meta, window_id = _resolve_root(root, window_id)
        if root is not None:
            cmd += ["--root", root]
        if surface != "window":
            cmd += ["--surface", surface]
        if window_id is not None:
            try:
                window = menu.popup.window if menu else _window(window_id, auto_restore=(surface == "window"))
            except gui_overlay.UserCancelledError as exc:
                return dict(exc.payload)
            if root is not None:
                _require_ref(root, window)
            cmd += ["--window-id", menu.owner.id if menu else window_id]
        elif surface == "window" and root is None:
            raise ValueError("Specify window_id when surface='window', or pass surface='focused'/'menu'/'taskbar'/etc.")
        if force_electron_a11y:
            if window_id:
                _wake_window_a11y(window_id, timeout_ms / 1000.0)
            cmd.append("--force-electron-a11y")

        try:
            result = _uia3_request("snapshot", window, meta, surface="window" if menu else surface, interactive=interactive,
                                   max_depth=max_depth, timeout_ms=timeout_ms, skeleton=skeleton)
        except gui_overlay.UserCancelledError as exc:
            return dict(exc.payload)
        if result is None:
            if meta.get("uia_key"):
                # A root authorizes new writable descendants. Never translate it by label.
                return _stale_uia3()
            if menu:
                menu.check(legacy=True)
            result = _driver(*cmd, timeout=max(30.0, timeout_ms / 1000.0 + 10.0), retry_transient=not menu,
                             **({"allow_repair": False} if menu else {}))
        tree = (result.get("data") or {}).get("tree")
        filtered_count = 0
        if result.get("ok") and not include_zero_bounds and isinstance(tree, dict):
            tree, filtered_count = _prune_zero_bounds(tree)
            result["data"]["tree"] = tree
        scope_key = window["id"] if window else (meta["scope_key"] if root is not None else f"surface:{surface}")
        _record_refs(result, scope_key, window["pid"] if window else meta.get("pid"), tree,
                     window_id=window_id, root_depth=meta.get("depth", 0),
                     menu=menu or meta.get("menu"), constrained=root is not None or surface != "window")
        if result.get("ok") and filtered_count and format == "full":
            def count_refs(node):
                if not isinstance(node, dict):
                    return 0
                return int(bool(node.get("ref_id"))) + sum(count_refs(c) for c in node.get("children") or ())
            result["data"]["ref_count"] = count_refs(tree)
        if result.get("ok") and format == "compact":
            data = result["data"]
            data["tree"], data["ref_count"] = _compact_snapshot(tree)
            data["format"] = "compact"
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


def _take_jpeg(result: dict) -> bytes | None:
    data = result.pop("_jpeg_bytes", None)
    encoded = result.pop("_jpeg_base64", None)
    result.pop("image_path", None)
    if not result.get("ok"):
        return None
    if encoded:
        import base64
        data = base64.b64decode(encoded, validate=True)
    if not data:
        result.update(ok=False, error="Capture returned no JPEG data.")
        return None
    return data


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
    if max_width not in (None, 0) and not 320 <= max_width <= 3840:
        raise ValueError("max_width must be 0 (native) or between 320 and 3840.")
    if monitor_index < 0:
        raise ValueError("monitor_index must be >= 0.")
    region_str = _format_region_arg(region)
    center_str = _format_center_arg(center)
    use_screen = screen or window_id is None
    window = None if use_screen else _window(window_id, auto_restore=True)
    cmd = ["screenshot", "--out", ":memory:", "--quality", str(quality)]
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
    if window and window.get("_auto_restored"):
        result["auto_restored"] = True
    return result, _take_jpeg(result)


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
    session_id: str | None = None,
) -> list:
    """JPEG with physical coordinates. Full views default to ≤1440 px including ruler.
    For native screen pixels use screen=true, max_width=0 (1×).
    Use region=[x,y,w,h] or center=[x,y] (400×260 at 2×). grid=true adds a ruler
    (default with center). grid_lines=false hides inner lines. zoom 1–4, quality 40–95."""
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
    max_links: int = 100,
    session_id: str | None = None,
) -> dict:
    """Read text, headings, tables and links from a window via UIA with optional OCR fallback.
    Browser chrome is excluded by default. scroll_pages>1 can move the document and merge overlaps.
    Check truncated. max_links caps distinct links (0 disables them). Does not use the clipboard."""
    if not 1 <= scroll_pages <= 10:
        raise ValueError("scroll_pages must be between 1 and 10.")
    if not 1 <= scroll_amount <= 30:
        raise ValueError("scroll_amount must be between 1 and 30.")
    if not 50 <= scroll_delay_ms <= 3000:
        raise ValueError("scroll_delay_ms must be between 50 and 3000.")
    if not 500 <= max_chars <= 200000:
        raise ValueError("max_chars must be between 500 and 200000.")
    if not 0 <= max_links <= 5000:
        raise ValueError("max_links must be between 0 and 5000.")
    include_links = include_links and max_links > 0

    t0 = time.perf_counter()
    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK:
        _require_desktop()
        try:
            window = _window(window_id, auto_restore=True)
        except gui_overlay.UserCancelledError as exc:
            return dict(exc.payload)
        hwnd = desktop.hwnd_from_id(window_id)
        is_chromium = _is_chromium(window)
        a11y_woken = force_electron_a11y
        if a11y_woken:
            _wake_window_a11y(window_id)

        def _uia_has_text(res: dict) -> bool:
            if not res.get("ok") or res.get("document_pending"):
                return False
            txt = (res.get("text") or "").strip()
            if res.get("method") == "uia_text_pattern" or res.get("has_document_text") or (
                res.get("scope") == "document" and res.get("document_pending") is False
            ):
                return len(txt) >= 1
            return len(txt) >= 10

        doc_bounds_cached: list[int] | None = None
        viewport = _extract_candidate_bounds(window)

        def refresh_viewport() -> None:
            nonlocal viewport, doc_bounds_cached
            current = _window(window_id, auto_restore=False)
            if current.get("pid") != window.get("pid"):
                raise ValueError("The original window process has changed.")
            bounds = _extract_candidate_bounds(current)
            if bounds != viewport:
                doc_bounds_cached = None
                viewport = bounds

        def remember_bounds(uia: dict) -> None:
            nonlocal doc_bounds_cached
            doc_bounds_cached = None
            bounds = uia.get("document_bounds")
            if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
                return
            try:
                x, y, width, height = (int(v) for v in bounds)
            except (ValueError, TypeError, OverflowError):
                return
            if width <= 1 or height <= 1:
                return
            win = viewport
            if win and win[2] > 0 and win[3] > 0:
                # A Document can extend beyond the viewport. Never send a
                # wheel event over a neighbouring application.
                x2, y2 = min(x + width, int(win[0] + win[2])), min(y + height, int(win[1] + win[3]))
                x, y = max(x, int(win[0])), max(y, int(win[1]))
                width, height = x2 - x, y2 - y
            if width > 1 and height > 1:
                doc_bounds_cached = [x, y, width, height]

        def extract_once(use_ocr_only: bool = False) -> dict:
            nonlocal doc_bounds_cached, a11y_woken
            partial = None
            if not use_ocr_only:
                uia = gui_assist.run_win_uia_text(
                    hwnd,
                    max_chars=max_chars,
                    include_links=include_links,
                    include_chrome=include_chrome,
                )
                remember_bounds(uia)
                needs_document = not include_chrome and uia.get("scope") != "document"
                if _uia_has_text(uia) and not (is_chromium and not a11y_woken and needs_document):
                    return uia
                # Retry once after waking Chromium/Edge/Electron renderer accessibility
                if is_chromium and not a11y_woken and not gui_assist.uia_budget_exhausted(uia):
                    _wake_window_a11y(window_id)
                    a11y_woken = True
                    uia2 = gui_assist.run_win_uia_text(
                        hwnd,
                        max_chars=max_chars,
                        include_links=include_links,
                        include_chrome=include_chrome,
                    )
                    remember_bounds(uia2)
                    if _uia_has_text(uia2):
                        return uia2
                    if not uia.get("ok") or (uia2.get("ok") and (
                        (uia2.get("text") or "").strip() or uia2.get("document_pending")
                    )):
                        uia = uia2
                if _uia_has_text(uia):
                    return uia
                if not ocr_fallback:
                    return uia
                if uia.get("ok") and ((uia.get("text") or "").strip() or uia.get("links") or
                                      uia.get("document_pending")):
                    partial = uia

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
                if partial:
                    return partial
                return {"ok": False, "method": "ocr_fallback", "error": ocr_res.get("error")}
            lines = [m.get("text", "").strip() for m in (ocr_res.get("matches") or []) if m.get("text", "").strip()]
            txt = "\n".join(lines)
            if partial and (not txt or (
                partial.get("document_pending") and txt.strip() == (partial.get("text") or "").strip()
            )):
                return partial
            return {
                "ok": True,
                "method": "ocr_fallback",
                "scope": "document" if ocr_cropped else "window",
                "ocr_cropped_to_document": ocr_cropped,
                "document_bounds": doc_bounds_cached,
                "window_title": window.get("title") or "",
                "text": txt,
                "links": partial.get("links", []) if partial else [],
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
            if not include_links:
                return
            for lk in items or []:
                if isinstance(lk, dict):
                    key = (str(lk.get("text") or ""), str(lk.get("url") or ""))
                    if (key[0] or key[1]) and key not in seen_links:
                        seen_links.add(key)
                        if len(all_links) < max_links:
                            all_links.append({"text": key[0], "url": key[1]})

        collect_links(first.get("links"))

        def is_complete(doc):
            return bool(doc.get("method") == "uia_text_pattern" and doc.get("scope") == "document"
                        and doc.get("full_document") and not doc.get("truncated") and not doc.get("budget_hit"))

        def should_stop(res):
            return (res.get("user_interrupted") or res.get("desktop_busy") or res.get("do_not_retry")
                    or res.get("error_code") in ("USER_CANCELLED", "DESKTOP_BUSY"))

        captures = [first]
        complete = first if is_complete(first) else None
        reached_end = scroll_pages > 1 and complete is not None
        scroll_error = None
        if scroll_pages > 1 and not complete:
            # gui_scroll acquires the desktop lease and focuses the window itself.
            try:
                for _ in range(scroll_pages - 1):
                    gui_overlay.check_cancelled()
                    refresh_viewport()
                    point = {}
                    if doc_bounds_cached:
                        x, y, width, height = doc_bounds_cached
                        point = {"x": x + width // 2, "y": y + height // 2}
                    moved = gui_scroll(direction="down", amount=scroll_amount, window_id=window_id, **point)
                    if isinstance(moved, dict) and moved.get("ok") is False:
                        if should_stop(moved):
                            return moved
                        scroll_error = moved.get("error") or "Scroll did not complete."
                        break
                    time.sleep(scroll_delay_ms / 1000.0)
                    gui_overlay.check_cancelled()
                    refresh_viewport()
                    nxt = extract_once(use_ocr_only=use_ocr_mode)
                    if not nxt.get("ok"):
                        if should_stop(nxt):
                            return nxt
                        scroll_error = nxt.get("error") or "Could not read the next page."
                        break
                    captures.append(nxt)
                    collect_links(nxt.get("links"))
                    pages.append(nxt.get("text") or "")
                    if is_complete(nxt):
                        complete = nxt
                        reached_end = True
                        break
                    ocr_pair = captures[-2].get("method") == nxt.get("method") == "ocr_fallback"
                    if gui_assist.repeated_text_view(pages[-2], pages[-1], ocr=ocr_pair):
                        reached_end = True
                        break
            except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError) as exc:
                return dict(exc.payload)
            except (ValueError, RuntimeError) as exc:
                doc_bounds_cached = None
                scroll_error = str(exc) or "The scroll target is no longer available."

        source = complete or first
        method = source.get("method", method)
        if len(pages) == 1 or complete:
            merged_text = source.get("text") or ""
            total_chars = max(len(merged_text), int(source.get("total_chars") or 0))
        else:
            merged_text, _ = gui_assist.stitch_text_pages(
                pages, ocr=all(doc.get("method") == "ocr_fallback" for doc in captures)
            )
            total_chars = len(merged_text)

        truncated = (not complete and any(doc.get("truncated") for doc in captures)) or len(merged_text) > max_chars
        if len(merged_text) > max_chars:
            merged_text = merged_text[:max_chars]

        out = {
            "ok": True,
            "method": method,
            "scope": source.get("scope", "window"),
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
            "total_links": len(seen_links),
            "links_truncated": len(seen_links) > len(all_links),
            "links": all_links,
            "auto_restored": bool(window.get("_auto_restored")),
        }
        if complete is first and scroll_pages > 1:
            out["scroll_skipped"] = "full_document"
        if scroll_error:
            out["scroll_error"] = scroll_error
        if not complete and any(doc.get("document_pending") for doc in captures):
            out["document_pending"] = True
        for key in ("engine", "link_strategy", "fallback_reason"):
            if key in source:
                out[key] = source[key]
        if any("full_document" in doc for doc in captures):
            out["full_document"] = complete is not None and not truncated
        for key in ("tables_truncated", "budget_hit"):
            if any(key in doc for doc in captures):
                out[key] = any(bool(doc.get(key)) for doc in captures)
        for key in ("nodes_visited", "table_count", "heading_count"):
            if any(key in doc for doc in captures):
                out[key] = sum(int(doc.get(key) or 0) for doc in captures)
        if len(captures) > 1 and ("table_count" in out or "heading_count" in out):
            out["structure_counts_scope"] = "sum_of_captures"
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
    compact: bool = False,
    session_id: str | None = None,
) -> list:
    """JPEG with UIA/OCR labels and physical coordinates. compact=true shortens metadata.
    Use dense_clusters[].zoom_params with gui_screenshot. Defaults grid=true (outer ruler),
    grid_lines=false (no inner lines). draw_boxes=false hides boxes. max_width=0 for uncapped width."""
    if not 1.0 <= zoom <= 4.0:
        raise ValueError("zoom must be between 1.0 and 4.0.")
    if max_width not in (None, 0) and not 320 <= max_width <= 3840:
        raise ValueError("max_width must be 0 (native) or between 320 and 3840.")
    if monitor_index < 0:
        raise ValueError("monitor_index must be >= 0.")
    region_str = _format_region_arg(region)
    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK:
        _require_desktop()
        use_screen = screen or window_id is None
        menu = None if use_screen else _menu_scope(None, window_id, None, None)
        try:
            window = None if use_screen else menu.popup.window if menu else _window(window_id, auto_restore=True)
        except gui_overlay.UserCancelledError as exc:
            return [TextContent(type="text", text=json.dumps(exc.payload, ensure_ascii=False))]
        cmd = ["annotate", "--out", ":memory:", "--lang", str(lang)]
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
        if menu:
            menu.check(legacy=True)
        result = _helper(*cmd, retry_transient=not menu)
        if menu:
            menu.check(legacy=True)
        if window and window.get("_auto_restored"):
            result["auto_restored"] = True
        jpeg = _take_jpeg(result)
        if jpeg is None:
            return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
        if window:
            _record_refs(result, window["id"], window["pid"], result.get("uia_elements", []),
                         window_id=window["id"], menu=menu, constrained=bool(menu))
        if not include_elements:
            result.pop("uia_elements", None)
            result.pop("ocr_elements", None)
        elif compact:
            keys = ("id", "ref_id", "role", "name", "text", "screen_center", "cluster_id", "label_omitted", "label_drawn")
            for key in ("uia_elements", "ocr_elements"):
                result[key] = [{k: it[k] for k in keys if it.get(k) not in (None, "")}
                               for it in result.get(key, [])]
            result["compact"] = True
        return [
            TextContent(type="text", text=json.dumps(result, ensure_ascii=False)),
            Image(data=jpeg, format="jpeg").to_image_content(),
        ]


@mcp.tool(annotations=WRITE)
@_safety_guard(lambda a: f"OCR 点击: {str(a.get('query') or '')[:14]}", mutating=lambda a: bool(a.get("click")))
def gui_ocr_find(
    query: str,
    window_id: str | None = None,
    lang: Literal["zh-Hans-CN", "en-US", "both"] = "both",
    click: Annotated[bool, Field(strict=True)] = False,
    index: Annotated[int, Field(strict=True)] = 0,
    screen: Annotated[bool, Field(strict=True)] = False,
    region: list[int] | None = None,
    monitor_index: Annotated[int, Field(strict=True)] = 0,
    session_id: str | None = None,
) -> dict:
    """Find Chinese or English text (with automatic fuzzy fallback) in a window, full screen/monitor, or physical region=[x,y,w,h]."""
    if type(click) is not bool or type(screen) is not bool or type(index) is not int or type(monitor_index) is not int:
        raise ValueError("Use boolean click/screen and integer OCR indices.")
    if click and screen and window_id is not None:
        raise ValueError("Choose a window or screen for OCR clicks.")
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
            _with_click(result, _point_click(target_wid, x, y, "left", 1))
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


def _image_screen_windows():
    """Z-order and rectangles only. No titles or accessibility trees for screen clicks."""
    windows = []
    excluded = gui_overlay.own_overlay_hwnds()

    def collect(hwnd, _):
        if hwnd not in excluded and desktop.is_window_visible(hwnd) and not desktop.is_window_cloaked(hwnd):
            rect = desktop._hwnd_rect(hwnd)
            if rect:
                windows.append((hwnd, desktop.window_pid(hwnd), rect))
        return True

    desktop.enum_windows(desktop.WNDENUMPROC(collect), 0)
    return windows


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
    session_id: str | None = None,
) -> dict:
    """Locate a supplied image template with optional alpha mask and multiscale search.
    Background window search does not focus. click=true activates, searches visible pixels and clicks
    the indexed match. For an unfamiliar tiny icon use gui_screenshot with center instead."""
    if monitor_index < 0:
        raise ValueError("monitor_index must be >= 0.")
    if window_id is not None and not window_id.strip():
        raise ValueError("window_id cannot be blank.")
    with _NO_LOCK:
        _require_desktop()
        use_screen = screen or window_id is None
        capture_engine = "win32_gdi"
        if not use_screen and window_id and not click:
            _window(window_id, auto_restore=False)
            hay_im = vision_tools.capture_window_pil(desktop.hwnd_from_id(window_id))
            rx, ry, rw, rh = hay_im.info["screen_bounds"]
            capture_engine = hay_im.info.get("capture_engine", "window")
            if region is not None:
                x, y, width, height = _resolve_capture_rect(region=region)
                left, top = max(rx, x), max(ry, y)
                right, bottom = min(rx + rw, x + width), min(ry + rh, y + height)
                if left >= right or top >= bottom:
                    raise ValueError("region does not intersect the target window.")
                hay_im = hay_im.crop((left - rx, top - ry, right - rx, bottom - ry))
                rx, ry, rw, rh = left, top, right - left, bottom - top
        else:
            if not use_screen and window_id:
                _window(window_id, auto_restore=True)
                _ensure_foreground(window_id)
                hwnd = desktop.hwnd_from_id(window_id)
                frame = desktop._hwnd_rect(hwnd)
            rx, ry, rw, rh = _resolve_capture_rect(
                window_id=window_id, screen=use_screen, region=region, monitor_index=monitor_index
            )
            if click:
                focused = desktop.foreground_window()
                if use_screen:
                    stack = _image_screen_windows()
                try:
                    template_stat = Path(template_path).stat()
                except FileNotFoundError:
                    raise FileNotFoundError(f"Template image not found: {template_path}") from None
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
        result["capture_engine"] = capture_engine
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
            hit = matches[index]
            cx, cy = hit["screen_center"]
            x, y, w, h = hit["screen_bounds"]
            original = hay_im.crop((x - rx, y - ry, x - rx + w, y - ry + h))
            target_wid = None if use_screen else window_id
            if use_screen:
                def covering(windows):
                    return [(handle, pid, bounds) for handle, pid, bounds in windows
                            for left, top, width, height in (bounds,)
                            if left <= cx < left + width and top <= cy < top + height]

                same_stack = covering(stack) == covering(_image_screen_windows())
                # Keep the physical root, not its owner. A popup can have the
                # same owner and identical pixels but a different recipient.
                leaf = desktop.window_from_point(desktop.wintypes.POINT(cx, cy))
                hwnd = (desktop.window_ancestor(leaf, 2) or leaf) if leaf else None
                frame = desktop._hwnd_rect(hwnd) if hwnd else None
            nonactivating = use_screen and hwnd and (
                desktop.is_shell_or_transient_hwnd(hwnd) or desktop.is_popup_or_menu_hwnd(hwnd))
            selected = [s for s in (scales or [1.0]) if round(s, 3) == hit["scale"]] or [hit["scale"]]

            if not hwnd or (use_screen and not same_stack) or desktop.foreground_window() != focused:
                gui_overlay.check_cancelled()
                result.update(ok=False, error_code="TARGET_CHANGED", error="Window changed during image search.")
                return result

            def still_matches():
                # Recheck only the selected rectangle after hover and modifiers.
                # Accept a tint change if the same template still matches in place.
                try:
                    if not frame or desktop._hwnd_rect(hwnd) != frame:
                        return False
                    current = vision_tools.capture_region_pil(x, y, w, h)
                    if current != original:
                        latest = Path(template_path).stat()
                        if (latest.st_ino, latest.st_mtime_ns, latest.st_size) != (
                                template_stat.st_ino, template_stat.st_mtime_ns, template_stat.st_size):
                            return False
                        for scale in selected:
                            checked = vision_tools.find_template_in_image(
                                current, template_path, scales=[scale], threshold=threshold,
                                grayscale=grayscale, max_results=1)
                            if any(m["pixel_bounds"] == [0, 0, w, h] for m in checked["matches"]):
                                break
                        else:
                            return False
                    if nonactivating:
                        if desktop.foreground_window() != focused:
                            return False
                    else:
                        desktop.require_foreground(f"w-{hwnd}")
                    desktop.require_point(f"w-{hwnd}", cx, cy, allow_same_process_popup=False)
                    return win32_input.get_cursor_pos() == (cx, cy)
                except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError):
                    raise
                except (OSError, ValueError, RuntimeError):
                    return False

            clicked = _point_click(target_wid, cx, cy, button, count, modifiers=modifiers, before_press=still_matches)
            result["click_result"] = clicked
            if not clicked.get("ok"):
                result.update(ok=False, error=clicked["error"], error_code=clicked["error_code"],
                              do_not_retry=clicked.get("do_not_retry", False))
        return result


def _point_is_hover(args):
    # Check before MCP coercion and before taking the desktop lease in nested calls.
    if any(v is not None and type(v) is not int for v in (args.get("x"), args.get("y"))):
        raise ValueError("Point coordinates must be integers.")
    move = args.get("move_to", False)
    if type(move) is not bool or type(args.get("include_caret", True)) is not bool:
        raise ValueError("move_to and include_caret must be boolean.")
    if move and (args.get("x") is None or args.get("y") is None):
        raise ValueError("move_to requires both x and y.")
    vision_tools.check_sample_radius(args.get("sample_radius", 0))
    return move


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
@_safety_guard("像素探针", mutating=_point_is_hover)
def gui_inspect_point(
    x: int | None = None,
    y: int | None = None,
    sample_radius: int = 0,
    include_caret: bool = True,
    move_to: bool = False,
    session_id: str | None = None,
) -> dict:
    """Read color and window at physical x,y (default current pointer), plus live cursor and caret.
    Only move_to=true moves the pointer and requires both coordinates. sample_radius is 0–10 pixels."""
    with _NO_LOCK:
        _require_desktop()
        if not move_to:
            return vision_tools.inspect_point(x=x, y=y, sample_radius=sample_radius, include_caret=include_caret)
        vision_tools.monitor_at_point(x, y)
        _guard_held_point(x, y)
        _check_input()
        try:
            win32_input.mouse_move(x, y, before_send=_check_input_edge)
            gui_overlay.interruptible_sleep(0.05)
            _check_input()
            result = vision_tools.inspect_point(x=x, y=y, sample_radius=sample_radius,
                                                include_caret=include_caret, require_hover=True)
            _check_input()
            return result
        except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError):
            raise
        except Exception as exc:
            return {"ok": False, "error_code": "ACTION_UNCERTAIN", "do_not_retry": True,
                    "error": f"Hover not confirmed: {exc}"}


@mcp.tool(annotations=WRITE)
@_safety_guard("语义点击")
def gui_click(ref: str, window_id: str | None = None, session_id: str | None = None) -> dict:
    """Click a specific control once using its exact ref_id as ref. Prefer this over coordinate clicks."""
    with _NO_LOCK:
        _require_desktop()
        window = _window(window_id, auto_restore=True) if window_id else None
        return _call_ref_driver(ref, window, lambda r: ("click", r))


@mcp.tool(annotations=WRITE)
@_safety_guard("切换勾选")
def gui_check(ref: str, checked: bool = True, window_id: str | None = None, session_id: str | None = None) -> dict:
    """Set a checkbox or switch to the requested state using a fresh ref."""
    _check_control_flags(checked=checked)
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
    """Press a key or chord (ctrl+s) repeat times, holding each for hold_ms.
    window_id activates the window or its modal. Set ensure_active=false to require existing focus.
    Pair down with up for a single key."""
    win32_input.validate_key_action(key, action, repeat, hold_ms)
    if type(ensure_active) is not bool or type(force) is not bool:
        raise ValueError("ensure_active and force must be boolean.")
    cleaned = key.strip()
    with _key_sequence() as acquired:
        if not acquired:
            return {"ok": False, "error_code": "KEY_BUSY", "do_not_retry": True,
                    "count": 0, "error": "A key sequence is already in progress."}
        _require_desktop()
        sid = _resolve_session_id(session_id)
        if action == "up":
            return win32_input.key_up(cleaned, session_id=sid,
                                      scope=getattr(_AUDIT_CTX, "key_scope", None))

        _check_input()
        segments = getattr(_AUDIT_CTX, "segments", None)
        field = segments.field if segments else None
        if field and window_id and field.window_id and window_id != field.window_id:
            field = None
        if field:
            field.check()
        auto_focused = popup_active = False
        verify = None
        if window_id is not None:
            owner = desktop.hwnd_from_id(window_id)
            owner_pid = desktop.window_pid(owner)
            if ensure_active:
                _window(window_id, auto_restore=True)
                auto_focused = _ensure_foreground(window_id, allow_same_process_popup=True)
            else:
                desktop.require_foreground(window_id, allow_same_process_popup=True)
            target = desktop.foreground_window()
            target_pid = desktop.window_pid(target)
            popup_active = target != owner
            if not ensure_active:
                _note_recipient(target)

            def verify():
                return bool(owner_pid and target_pid
                            and desktop.window_pid(owner) == owner_pid
                            and desktop.window_pid(target) == target_pid
                            and desktop.is_window_visible(target) and desktop.is_window_enabled(target)
                            and desktop._is_target_or_owned_popup(owner, target, verify=True)
                            and desktop.foreground_window() == target)

        check_edge = _check_input_edge
        if field:
            window_ok = verify

            def verify():
                return (not window_ok or window_ok()) and field.check()

            def check_edge():
                _check_input_edge()
                field.check(edge=True)

        _check_input()
        if action == "down":
            if verify and not verify():
                return {"ok": False, "error_code": "TARGET_CHANGED", "do_not_retry": True,
                        "count": 0, "error": "Key target changed."}
            res = win32_input.key_down(cleaned, session_id=sid, check_edge=check_edge,
                                       scope=getattr(_AUDIT_CTX, "key_scope", None))
        else:
            # Even a basic chord needs a tracked owner if a partial SendInput or
            # cancellation interrupts modifier release.
            res = win32_input.press_key(cleaned, repeat=repeat, hold_ms=hold_ms,
                                        cancel_check=_check_input, verify_target=verify, session_id=sid,
                                        check_edge=check_edge,
                                        scope=getattr(_AUDIT_CTX, "key_scope", None))
        if segments and res.get("ok") and (field is None or (
                action == "press" and cleaned.lower().split("+")[-1] in ("enter", "return", "tab", "esc", "escape"))):
            segments.field = None
        if auto_focused:
            res["auto_focused"] = True
        if popup_active:
            res["popup_focused"] = True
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
    """Use physical screen x,y. Supports click count 1–3, modifiers and separate move/down/up.
    ensure_active normally activates the target window before clicking."""
    _check_mouse_args(dict(x=x, y=y, count=count, ensure_active=ensure_active))
    if action not in ("click", "down", "up", "move") or button not in ("left", "right", "middle", "x1", "x2"):
        raise ValueError("Invalid mouse action or button.")
    if modifiers is not None:
        if not isinstance(modifiers, (tuple, list)) or any(not isinstance(k, str) or not k.strip() for k in modifiers):
            raise ValueError("Use a list of modifier keys.")
        win32_input.resolve_modifier_vks(modifiers)
    if action != "click" and count != 1:
        raise ValueError("Only click supports count > 1.")
    _require_desktop()
    if action in ("click", "down"):
        if win32_input.held_button():
            return _button_busy()
        if window_id is not None:
            _window(window_id, auto_restore=ensure_active)
        return _point_click(window_id, x, y, button, count, ensure_active=ensure_active,
                            modifiers=modifiers, hold=action == "down")

    with _key_sequence() as acquired:
        if not acquired:
            return _button_busy()
        sid = _resolve_session_id(session_id)
        if action == "up":
            return win32_input.mouse_up(x, y, button=button, modifiers=modifiers, session_id=sid,
                                        position=lambda t: _position_held_button(t, window_id, x, y))

        held = win32_input.held_button()
        if held:
            if held.session_id != sid:
                return _button_busy()
            try:
                positioned = _position_held_button(held.target, window_id, x, y)
            except BaseException as exc:
                _release_lost_drag(held, exc)
                raise
            if not positioned:
                clean = win32_input.release_held(held)
                return {"ok": False, "error_code": "TARGET_CHANGED" if clean else "ACTION_UNCERTAIN", "do_not_retry": True,
                        "delivery": "not_sent" if clean else "unknown",
                        "error": "The gesture could not continue safely."}
            return {"ok": True, "engine": "win32_sendinput", "action": "mouse_move", "x": x, "y": y}
        if window_id is not None:
            _window(window_id, auto_restore=ensure_active)
            if ensure_active:
                _ensure_foreground(window_id)
        _guard_held_point(x, y)
        _check_input()
        if gui_overlay.is_smooth_cursor():
            win32_input.mouse_glide_to(x, y, duration_ms=200, settle_ms=0, cancel_check=_check_input)
        _check_input()
        return win32_input.mouse_move(x, y)


@mcp.tool(annotations=WRITE)
@_safety_guard(lambda a: f"滚动 {a.get('direction') or 'down'}")
def gui_scroll(
    direction: Direction = "down",
    amount: Annotated[int, Field(strict=True)] = 3,
    window_id: str | None = None,
    ref: str | None = None,
    x: Annotated[int, Field(strict=True)] | None = None,
    y: Annotated[int, Field(strict=True)] | None = None,
    modifiers: list[str] | None = None,
    session_id: str | None = None,
) -> dict:
    """Scroll a ref, physical x,y or window center. Use ctrl for zoom or shift for horizontal scroll."""
    _check_control_strings(window_id=window_id, ref=ref)
    if direction not in get_args(Direction):
        raise ValueError("direction must be up, down, left or right.")
    if type(amount) is not int or not 1 <= amount <= 50:
        raise ValueError("amount must be an integer between 1 and 50.")
    if x is not None or y is not None:
        if ref is not None or type(x) is not int or type(y) is not int:
            raise ValueError("Choose one ref or both integer coordinates x and y.")
    elif ref is None and window_id is None:
        raise ValueError("Provide ref, x/y coordinates or window_id for the window center.")
    if modifiers is not None:
        if not isinstance(modifiers, list) or any(not isinstance(k, str) or not k.strip() for k in modifiers):
            raise ValueError("modifiers must be a list of key names.")
        win32_input.resolve_modifier_vks(modifiers)

    with _NO_LOCK:
        _require_desktop()
        meta = None
        if ref is not None:
            if not modifiers:
                window = _window(window_id, auto_restore=True) if window_id else None
                return _call_ref_driver(ref, window, lambda r: ("scroll", r, "--direction", direction, "--amount", str(amount)))

            # A modified wheel is physical input. Require a verifiable live ref, never a name match.
            meta = _require_ref(ref)
            if window_id and meta.get("window_id") != window_id:
                raise ValueError("Ref belongs to a different window.")
            window_id = meta.get("window_id")
            if not window_id or not meta.get("pid") or not meta.get("uia_key"):
                raise ValueError("Modified wheel needs a live UIA ref or physical x and y.")
            window = _window(window_id, auto_restore=False)
            meta = _require_ref(ref, window)
            if meta.get("secure"):
                return {"ok": False, "error": {"code": "PROTECTED_CONTROL"}}
            if meta.get("menu"):
                meta["menu"].require_active()
            else:
                _ensure_foreground(window_id)
            result = _uia3_request("get", window, meta, property="bounds")
            data = result.get("data") if result and result.get("ok") else None
            box = _region_bounds(data.get("value")) if isinstance(data, dict) else None
            if not box or box[2] < 1 or box[3] < 1:
                return _stale_uia3()
            x, y = (int((box[i] + box[i + 2] / 2) // 1) for i in (0, 1))
            desktop.require_point(window_id, x, y, allow_same_process_popup=False)
        elif window_id is not None:
            window = _window(window_id, auto_restore=True)
            _ensure_foreground(window_id)
            if x is None:
                rect = _extract_candidate_bounds(window)
                if not rect or rect[2] <= 0 or rect[3] <= 0:
                    raise ValueError("Cannot scroll at the center of an unavailable window.")
                x = int(round(rect[0] + rect[2] / 2))
                y = int(round(rect[1] + rect[3] / 2))
            desktop.require_point(window_id, x, y, allow_same_process_popup=True)

        _guard_held_point(x, y)
        dx, dy = {"up": (0, amount), "down": (0, -amount),
                  "right": (amount, 0), "left": (-amount, 0)}[direction]
        if modifiers:
            def verify():
                try:
                    if meta is not None:
                        if _require_ref(ref, window).get("uia_key") != meta["uia_key"]:
                            return False
                        _verify_uia_point(window, meta, x, y)
                    elif window_id is not None:
                        if not window.get("pid") or desktop.window_pid(window["hwnd"]) != window["pid"]:
                            return False
                        desktop.require_foreground(window_id)
                        desktop.require_point(window_id, x, y, allow_same_process_popup=True)
                    return win32_input.get_cursor_pos() == (x, y)
                except gui_overlay.UserCancelledError:
                    raise
                except (OSError, ValueError, RuntimeError):
                    return False

            return win32_input.mouse_wheel(x, y, dx=dx, dy=dy, modifiers=modifiers,
                                           cancel_check=_check_input, verify_positioned=verify,
                                           check_edge=_check_input_edge, session_id=_resolve_session_id(),
                                           scope=getattr(_AUDIT_CTX, "key_scope", None))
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


def _drag_ref_point(ref, owner, meta):
    # Never re-find a stale endpoint by label, or use UIA3 refs on the old driver.
    if meta.get("uia_key"):
        result = _uia3_request("get", owner, meta, property="bounds")
        data = result.get("data") if result and result.get("ok") else None
    else:
        def read(prop):
            response = _driver("get", ref, "--property", prop, allow_repair=False, timeout=2.0)
            info = response.get("data") if isinstance(response, dict) and response.get("ok") is True else None
            if not isinstance(info, dict) or info.get("ref") != ref or info.get("property") != prop:
                raise ValueError("Cannot verify the original drag control.")
            return info
        states = read("states").get("value")
        if (not isinstance(states, (list, dict))
                or any(k in gui_assist.control_states(states) for k in ("disabled", "secure", "password", "offscreen"))):
            raise ValueError("Cannot drag a protected or unavailable control.")
        data = read("bounds")
        if data.get("live") is not True:
            raise ValueError("Cannot drag using cached bounds.")
    box = _region_bounds(data.get("value")) if isinstance(data, dict) else None
    if not box or box[2] < 1 or box[3] < 1:
        raise ValueError("Cannot verify drag bounds. Refresh the ref.")
    return int((box[0] + box[2] / 2) // 1), int((box[1] + box[3] / 2) // 1)


_DragCoordinate = Annotated[int, Field(strict=True)]


@mcp.tool(annotations=WRITE)
@_safety_guard("拖拽")
def gui_drag(
    from_x: _DragCoordinate | None = None,
    from_y: _DragCoordinate | None = None,
    to_x: _DragCoordinate | None = None,
    to_y: _DragCoordinate | None = None,
    from_ref: str | None = None,
    to_ref: str | None = None,
    window_id: str | None = None,
    duration_ms: Annotated[int, Field(strict=True)] = 300,
    path: list[list[_DragCoordinate]] | None = None,
    button: Button = "left",
    modifiers: list[str] | None = None,
    session_id: str | None = None,
) -> dict:
    """Drag between refs or physical x,y pairs, or supply only a polyline path [[x,y],...].
    Use window_id to scope both ends to one window."""
    _check_control_strings(window_id=window_id, from_ref=from_ref, to_ref=to_ref)
    if type(duration_ms) is not int or not 50 <= duration_ms <= 10000:
        raise ValueError("duration_ms must be an integer between 50 and 10000.")
    if button not in get_args(Button):
        raise ValueError("Choose left, right, middle, x1 or x2.")
    if modifiers is not None:
        if not isinstance(modifiers, list) or any(not isinstance(k, str) or not k.strip() for k in modifiers):
            raise ValueError("modifiers must be a list of key names.")
        win32_input.resolve_modifier_vks(modifiers)

    ends = [(from_ref, from_x, from_y), (to_ref, to_x, to_y)]
    if path is not None:
        if any(v is not None for end in ends for v in end):
            raise ValueError("Choose either path or separate drag endpoints.")
        if (not isinstance(path, list) or not 2 <= len(path) <= 200
                or any(not isinstance(pt, (list, tuple)) or len(pt) != 2
                       or any(type(v) is not int for v in pt) for pt in path)):
            raise ValueError("path must contain 2 to 200 integer [x, y] pairs.")
        pts = [tuple(pt) for pt in path]
    else:
        for ref, x, y in ends:
            if not ((ref is not None and x is None and y is None)
                    or (ref is None and type(x) is int and type(y) is int)):
                raise ValueError("Use one ref or both integer coordinates for each drag endpoint.")
        pts = [(from_x, from_y), (to_x, to_y)]

    with _NO_LOCK:
        _require_desktop()
        window = _window(window_id, auto_restore=False) if window_id else None
        controls = {}
        for i, (ref, _, _) in enumerate(ends):
            if ref is None:
                continue
            meta = _require_ref(ref, window)
            if meta.get("secure"):
                return {"ok": False, "error": {"code": "PROTECTED_CONTROL"}}
            wid = meta.get("window_id")
            if not wid or (window_id and wid != window_id) or not meta.get("pid"):
                return _stale_uia3()
            owner = window or desktop.inspect_window_by_id(wid)
            if not owner or owner["pid"] != meta["pid"]:
                return _stale_uia3()
            controls[i] = (ref, owner, meta)
        if window_id:
            _ensure_foreground(window_id)
        for i, (ref, owner, meta) in controls.items():
            pts[i] = _drag_ref_point(ref, owner, meta)

        monitors = [m["bounds"] for m in vision_tools.list_monitors()]
        for x, y in pts:
            if not any(left <= x < left + w and top <= y < top + h for left, top, w, h in monitors):
                raise ValueError("Each drag point must be on a visible monitor.")

        def verify(i, point, *, hit):
            owner = controls[i][1] if i in controls else window
            if not owner:
                return
            if not owner.get("pid") or desktop.window_pid(owner["hwnd"]) != owner["pid"]:
                raise ValueError("The drag window changed.")
            if i in controls:
                ref, _, meta = controls[i]
                live = _require_ref(ref, owner)
                if (live.get("secure") or live.get("uia_key") != meta.get("uia_key")
                        or live.get("window_id") != meta["window_id"]):
                    raise ValueError("The drag target changed.")
                if hit and meta.get("uia_key"):
                    _verify_uia_point(owner, meta, *point, foreground=i == 0)
                    return
                if meta.get("menu"):
                    meta["menu"].require_active()
                if hit and _drag_ref_point(ref, owner, meta) != point:
                    raise ValueError("The drag target moved.")
            desktop.require_point(owner["id"], *point, allow_same_process_popup=False)
            if hit and i == 0:
                desktop.require_foreground(owner["id"])

        def ready(destination=False):
            try:
                verify(1, pts[-1], hit=True)
                if not destination:
                    verify(0, pts[0], hit=True)
                return win32_input.get_cursor_pos() == pts[-1 if destination else 0]
            except gui_overlay.UserCancelledError:
                raise
            except Exception:
                # A malformed provider receipt cannot make an in-flight drag safe to retry.
                return False

        verify(0, pts[0], hit=False)
        verify(1, pts[-1], hit=False)
        gui_overlay.check_cancelled()
        smooth = gui_overlay.is_smooth_cursor()
        if win32_input.has_held_inputs(_resolve_session_id()):
            for point in pts:
                _guard_held_point(*point)
        _check_input()
        if smooth:
            win32_input.mouse_glide_to(*pts[0], duration_ms=200, settle_ms=200, cancel_check=_check_input)
        elif controls:
            win32_input.mouse_move(*pts[0])
            gui_overlay.interruptible_sleep(.06)
        if controls:
            verify(0, pts[0], hit=True)
            verify(1, pts[-1], hit=True)
        gui_overlay.show_click_ripple(*pts[0], button=button)
        result = win32_input.mouse_drag_path(
            pts, duration_ms=duration_ms, button=button, modifiers=modifiers,
            cancel_check=_check_input, already_positioned=smooth or bool(controls),
            check_edge=_check_input_edge, session_id=_resolve_session_id(),
            scope=getattr(_AUDIT_CTX, "key_scope", None),
            verify_positioned=ready, verify_destination=lambda: ready(True),
        )
        if result.get("ok"):
            gui_overlay.show_click_ripple(*pts[-1], button=button)
        return result


def _visual_key(spec, wid):
    region = spec.get("region")
    rect = tuple(int(v) for v in region) if isinstance(region, (tuple, list)) and len(region) == 4 else None
    if rect or spec.get("screen") or not isinstance(wid, str) or not wid.startswith("w-"):
        wid = None
    monitor = int(spec.get("monitor_index", 0) or 0) if not wid and not rect else 0
    return wid, rect, monitor


@contextlib.contextmanager
def _wait_keyboard():
    """Wake the existing Esc hook even for a first, lease-free, read-only wait."""
    manager = gui_overlay._MANAGER
    armed = manager.cancel_mode != "off" and manager._ensure_ui_started()
    if armed:
        manager._notify_ui()
    try:
        yield
    finally:
        if armed:
            manager._notify_ui()


class _WindowTarget:
    """Pin the window for the duration of a read-only operation, without restoring or enumerating apps."""

    def __init__(self, window_id, app):
        self.id = window_id
        self.hwnd = desktop.hwnd_from_id(window_id)
        self.tid = desktop.window_thread(self.hwnd, None)
        self.window = desktop.inspect_window_by_id(window_id)
        if app and self.window and not desktop.matches_app_filter(self.window, self.window.get("app", ""), app):
            raise ValueError("The specified window_id does not match app.")

    def current(self):
        return (self.window and self.tid and self.tid == desktop.window_thread(self.hwnd, None)
                and self.window["pid"] == desktop.window_pid(self.hwnd) and desktop.is_window_visible(self.hwnd)
                and desktop.window_ancestor(self.hwnd, 2) == self.hwnd
                and (desktop.is_iconic(self.hwnd) or not desktop.is_window_cloaked(self.hwnd)))

    def stale(self, condition, t0):
        return dict(ok=False, condition=condition, window_id=self.id, error_code="STALE_WINDOW",
                    error="Target closed or changed.", elapsed_ms=round((time.perf_counter() - t0) * 1000, 1))


def _expire_menus(window_id, keep=(), *, missing=False):
    """A confirmed close must not let a recycled handle revive old references."""
    with refs_lock:
        for token, meta in list(observed_refs.items()):
            menu = meta.get("menu")
            if menu and ((menu.owner.id == window_id and menu.popup.id not in keep)
                         or (missing and menu.popup.id == window_id)):
                del observed_refs[token]


def _window_surfaces(window_id, app):
    target = _WindowTarget(window_id, app)
    if not target.current():
        _expire_menus(window_id, missing=True)
        raise ValueError("Window not found. Refresh gui_list_windows.")
    owner = vision_tools.menu_owner(target.tid)
    rows, _ = desktop.window_popups(target.hwnd, target.tid, owner)
    if not target.current():
        raise ValueError("Target window changed during enumeration.")
    menus = {row["id"] for row in rows if row["type"] == "menu"}
    current = vision_tools.menu_owner(target.tid)
    if any(not desktop.menu_belongs_to(desktop.hwnd_from_id(wid), target.hwnd, target.tid, current) for wid in menus):
        _expire_menus(window_id)
        raise ValueError("Menu owner changed. Refresh list-surfaces.")
    _expire_menus(window_id, menus)
    main = dict(id=window_id, type="window", title=target.window["title"])
    return dict(ok=True, command="list-surfaces", data=dict(pid=target.window["pid"], surfaces=[main, *rows]))


def _menu_root(tid):
    owner = vision_tools.menu_owner(tid)
    return desktop.window_ancestor(owner, 2) if owner else None


class _MenuScope:
    """Bind a native menu to its owner even if a sibling shares the GUI thread."""

    def __init__(self, window_id, app):
        source = _WindowTarget(window_id, None)
        if not source.current():
            _expire_menus(window_id, missing=True)
            raise ValueError("Stale window. Refresh gui_list_windows.")
        if desktop._hwnd_class(source.hwnd) == "#32768":
            owner = _menu_root(source.tid)
            if not owner:
                _expire_menus(window_id, missing=True)
                raise ValueError("Cannot verify menu owner. Refresh list-surfaces.")
            self.popup, self.owner = source, _WindowTarget(f"w-{owner}", None)
        else:
            self.owner = source
            rows, _ = self._menus()
            _expire_menus(window_id, {row["id"] for row in rows})
            if len(rows) != 1:
                raise ValueError("Expected one menu for this window. Use list-surfaces to check popup IDs.")
            self.popup = _WindowTarget(rows[0]["id"], None)
        self.check()
        if app and not desktop.matches_app_filter(self.owner.window, self.owner.window.get("app", ""), app):
            raise ValueError("The specified window_id does not match app.")
        self.identity = (self.owner.hwnd, self.owner.tid, self.owner.window["pid"])

    def _menus(self):
        owner = self.owner
        return desktop.window_popups(owner.hwnd, owner.tid, vision_tools.menu_owner(owner.tid), menus_only=True)

    def check(self, legacy=False):
        if legacy:
            rows, count = self._menus()
            if count != 1 or len(rows) != 1 or rows[0]["id"] != self.popup.id:
                self._expire()
        if (not self.owner.current() or not self.popup.current() or not desktop.menu_belongs_to(
                self.popup.hwnd, self.owner.hwnd, self.owner.tid, vision_tools.menu_owner(self.owner.tid))):
            self._expire()

    def require_active(self):
        self.check()
        # Native menus normally leave their owner in the foreground. Activating
        # the popup can dismiss it before the pointer reaches the item.
        desktop.require_foreground(self.owner.id)

    def _expire(self):
        _expire_menus(self.owner.id)
        raise ValueError("Stale or ambiguous menu. Refresh list-surfaces.")


def _menu_scope(surface, window_id, app, root):
    if surface not in (None, "window", "menu"):
        return None
    if root and window_id is None:
        window_id = _require_ref(root).get("window_id")
    if window_id is None:
        return None
    if surface != "menu":
        cls = desktop._hwnd_class(desktop.hwnd_from_id(window_id))
        if not cls:
            _expire_menus(window_id, missing=True)
        if cls != "#32768":
            return None
    return _MenuScope(window_id, app)


def _wait_element(t0, deadline, timeout_ms, target, app, appear, *, menu=None, text_only=False, **filters):
    cond = "text" if text_only else "element_appear" if appear else "element_gone"
    if not any(filters[k] for k in ("role", "name", "text", "native_id")):
        raise ValueError("element_appear/element_gone requires at least one of: role, name, text, native_id.")
    _format_region_arg(filters["region"])
    window_id = target.id if target else None
    live = target.window if target else None
    if target:
        app = None  # Already validated. Do not let the legacy driver select another window by app.

    def remaining():
        return max(0, int((deadline - time.monotonic()) * 1000))

    def finish(ok, **fields):
        if menu:
            menu.check()
        if target:
            if not target.current():
                return target.stale(cond, t0)
            fields["window_id"] = window_id
        return {"ok": ok, "condition": cond, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1), **fields}

    def matched(response, hits, **fields):
        result = finish(True, **fields)
        if result["ok"] and appear:
            if target:
                _record_refs(response, window_id, live["pid"], hits, window_id=window_id,
                             menu=menu, constrained=bool(menu) or filters["region"] is not None)
            result.update(match_count=len(hits), match=hits[0], ref_id=hits[0].get("ref_id"))
        return result

    last_error = None
    evidence = {}
    gui_overlay.check_cancelled()
    if target and not target.current():
        return target.stale(cond, t0)
    if remaining():
        result = _uia3_request("wait", live, app=app, gone=not appear, timeout_ms=max(1, remaining()), **filters)
        gui_overlay.check_cancelled()
        if result is not None:
            if not result["ok"]:
                return finish(False, error=result.get("error"))
            evidence.update(engine="uia3", checks=result.get("checks", 0))
            if result["satisfied"] and time.monotonic() <= deadline:
                return matched(result, result["data"]["matches"], **evidence)
            return finish(False, error=f"Condition '{cond}' not satisfied within {timeout_ms}ms.", **evidence)

    while remaining():
        gui_overlay.check_cancelled()
        if target and not target.current():
            return target.stale(cond, t0)
        rem_ms = min(12000, remaining())
        if not rem_ms:
            break
        # A visible overlay can put a different app's text in a screen OCR result.
        token = _legacy_wait.set((deadline, live, menu))
        try:
            found = gui_find(window_id=window_id, app=app, **filters,
                             ocr_fallback=None if appear and not target else False, timeout_ms=rem_ms)
        finally:
            _legacy_wait.reset(token)
        gui_overlay.check_cancelled()
        if found.get("user_interrupted"):
            return found
        if target and not target.current():
            return target.stale(cond, t0)
        if time.monotonic() > deadline:
            break
        if found.get("ok"):
            data = found.get("data") or {}
            hits = data.get("matches")
            if (appear and hits) or (not appear and hits == [] and not (data.get("incomplete") or data.get("truncated"))):
                return matched(found, hits, engine=found.get("search_mode", "legacy"))
        else:
            last_error = found.get("error")
            code = str(last_error.get("code") or "").upper() if isinstance(last_error, dict) else ""
            if code in ("MISSING_BINARY", "INTERNAL"):
                return finish(False, error=f"UIA driver error while waiting for '{cond}'.", driver_error=last_error)
        if remaining():
            gui_overlay.interruptible_sleep(min(.25, remaining() / 1000))
    if last_error:
        evidence["last_error"] = last_error
    return finish(False, error=f"Condition '{cond}' not satisfied within {timeout_ms}ms.", **evidence)


def _wait_window_state(t0, deadline, timeout_ms, target, condition, expected):
    """Observe a single window, including when its GUI thread serves several roots."""
    window_id = target.id
    if not target.current():
        return target.stale(condition, t0)
    hwnd, tid = target.hwnd, target.tid
    menu = condition in ("menu", "menu_closed")
    popup = _MenuScope(window_id, None) if menu and desktop._hwnd_class(hwnd) == "#32768" else None
    observed_open = None
    changed = condition == "title_changed"
    if changed and expected is None:
        expected = target.window["title"]
    fields = {"condition": condition, "window_id": window_id}
    if changed:
        fields["previous_title"] = expected
    while True:
        gui_overlay.check_cancelled()
        closed = popup is not None and not desktop.is_window_visible(hwnd)
        if popup:
            if closed:
                _expire_menus(window_id, missing=True)
            else:
                popup.check()
            matched = closed == (condition == "menu_closed")
        elif menu:
            owner = vision_tools.menu_owner(tid)
            root = (desktop.window_ancestor(owner, 2) or None) if owner else owner
            if root is not None and root != hwnd and observed_open is not False:
                _expire_menus(window_id)
            observed_open = root == hwnd if root is not None else None
            matched = observed_open == (condition == "menu")
        else:
            title = desktop.window_title(window_id)
            matched = bool(title) and (title != expected if changed else expected.casefold() in title.casefold())
        gui_overlay.check_cancelled()
        fields["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        if not (closed and matched) and not target.current():
            return target.stale(condition, t0)
        left = deadline - time.monotonic()
        if matched and left >= 0:
            if not menu:
                fields["title"] = title
            return dict(fields, ok=True)
        if left <= 0:
            if not menu:
                fields["current_title"] = title
                if not changed:
                    fields["expected"] = expected
            return dict(fields, ok=False, error_code="TIMEOUT",
                        error=f"Condition '{condition}' not satisfied within {timeout_ms}ms.")
        gui_overlay.interruptible_sleep(min(.08, max(.001, left / 2)))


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
    _check_control_flags(element_appear=element_appear, element_gone=element_gone, dialog_appear=dialog_appear,
                         title_changed=title_changed, menu=menu, menu_closed=menu_closed, exact=exact)
    _check_control_strings(window_id=window_id, window_title=window_title, title_contains=title_contains, app=app, text=text)
    if previous_title is not None and not isinstance(previous_title, str):
        raise ValueError("previous_title must be a string or omitted.")
    if dialog_appear:
        if (ms is not None or text or menu or menu_closed or title_changed or ocr_appear or ocr_gone
                or visual_changed or visual_stable or element_appear or element_gone):
            raise ValueError("Use dialog_appear without another wait condition.")
        if window_title and title_contains and window_title.casefold() != title_contains.casefold():
            raise ValueError("Choose a single dialog title filter.")
        window_title = window_title or title_contains
        title_contains = None
    elif sum(map(bool, (ms is not None, title_changed, title_contains, window_title, menu, menu_closed,
                        element_appear, element_gone, text and not (element_appear or element_gone),
                        visual_changed, visual_stable, ocr_appear, ocr_gone))) > 1:
        raise ValueError("Use a single condition. For a control use element_appear or element_gone with a locator.")
    if element_appear or element_gone or (window_id and text):
        _check_control_strings(name=name, role=role, native_id=native_id)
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
                if vision_tools.visual_change(last_metrics, change_threshold):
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
                if vision_tools.visual_change(last_metrics, change_threshold):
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

        if title_changed or title_contains or (window_id and not dialog_appear and (window_title or menu or menu_closed)):
            if not window_id:
                raise ValueError("title_changed and title_contains require window_id.")
            if title_changed:
                cond = "title_changed"
                expected = previous_title if previous_title is not None else _baseline_title
            elif title_contains or window_title:
                cond = "title_contains" if title_contains else "window_title"
                expected = title_contains or window_title
            else:
                cond, expected = ("menu" if menu else "menu_closed"), None
            target = _WindowTarget(window_id, app)
            with _wait_keyboard():
                return _wait_window_state(t0, deadline, timeout_ms, target, cond, expected)

        if dialog_appear:
            base_ids = set(_baseline_window_ids) if _baseline_window_ids is not None else {
                w["id"] for w in desktop.visible_top_windows()
            }
            needle = window_title.casefold() if window_title else None
            while True:
                gui_overlay.check_cancelled()
                # Prefer newly opened dialogs. A title never widens the owner scope.
                candidates = []
                for w in desktop.visible_top_windows(owner_window_id=window_id):
                    if w["id"] == window_id or (needle and needle not in (w.get("title") or "").casefold()):
                        continue
                    owner = w.get("owner_hwnd")
                    if w.get("class_name") != "#32770" and (not owner or desktop.is_window_enabled(owner)):
                        continue
                    if app and not desktop.matches_dialog_app(w, app):
                        continue
                    candidates.append(w)
                found = [w for w in candidates if w["id"] not in base_ids]
                if not found and needle:
                    found = [w for w in candidates if w.get("class_name") == "#32770"]
                if len(found) > 1:
                    return {"ok": False, "condition": "dialog_appear", "error_code": "DIALOG_AMBIGUOUS",
                            "error": "Multiple dialogs match. Specify an owner or a more precise window_title."}
                if found:
                    w = found[0]
                    return {"ok": True, "condition": "dialog_appear", "window_id": w["id"],
                            "title": w["title"], "dialog": w,
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}
                if time.monotonic() >= deadline:
                    return {
                        "ok": False,
                        "condition": "dialog_appear",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                        "error": f"No matching dialog appeared within {timeout_ms}ms.",
                    }
                gui_overlay.interruptible_sleep(0.15)

        plain_text = bool(window_id and text and not (element_appear or element_gone))
        if element_appear or element_gone or plain_text:
            menu_target = _menu_scope(None, window_id, app, None)
            target = menu_target.popup if menu_target else _WindowTarget(window_id, app) if window_id else None
            with _wait_keyboard():
                return _wait_element(t0, deadline, timeout_ms, target, app, element_appear or plain_text,
                                     menu=menu_target, text_only=plain_text, role=role, name=name, text=text, native_id=native_id,
                                     exact=exact, region=region)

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
    window_title: Annotated[str | None, Field(description="For dialogs also set dialog_appear=true and window_id.")] = None,
    app: str | None = None,
    menu: bool = False,
    menu_closed: bool = False,
    timeout_ms: int = 10000,
    window_id: str | None = None,
    screen: bool = False,
    title_changed: bool = False,
    previous_title: str | None = None,
    title_contains: str | None = None,
    element_appear: Annotated[bool, Field(description="Use with window_id and a UIA locator.")] = False,
    element_gone: Annotated[bool, Field(description="Wait for the matched control to disappear.")] = False,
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
    session_id: str | None = None,
) -> dict:
    """Wait for ONE condition. For UIA use window_id, element_appear=true or element_gone=true,
    and name, role, native_id or text. Use text for values. Read match.name on appearance. Use ms alone.
    Use menu=true for a menu to open, menu_closed=true to close. title_changed needs window_id.
    Use ocr_appear="text" or ocr_gone="text". For a region use visual_changed=true or visual_stable=true with stable_ms.
    For a modal or file picker set dialog_appear=true and its parent's window_id."""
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
    raw_items = list(file_paths) if isinstance(file_paths, list) else []
    if file_paths is not None and not isinstance(file_paths, list):
        raw_items.append(file_paths)
    if file_path is not None:
        raw_items.append(file_path)
    if not raw_items or any(not isinstance(p, str) or not p.strip() or "\x00" in p for p in raw_items):
        return [], {"ok": False, "error_code": "INVALID_ARGS", "error": "Provide non-empty file path strings."}
    # Leading spaces can distinguish valid relative filenames on Windows.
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


@_pointer_helper
def _handle_file_dialog_impl(
    file_path: str | None = None,
    file_paths: list[str] | str | None = None,
    window_id: str | None = None,
    timeout_ms: int = 5000,
    confirm: bool = True,
) -> dict[str, Any]:
    """Fill a verified Windows file picker and optionally confirm it once."""
    t0 = time.monotonic()
    if not isinstance(confirm, bool):
        return {"ok": False, "error_code": "INVALID_ARGS", "error": "Use true or false for confirm."}
    resolved, err = _normalize_existing_file_paths(file_path=file_path, file_paths=file_paths)
    if err is not None:
        count = len(file_paths) if isinstance(file_paths, list) else int(file_paths is not None)
        if window_id is None or err.get("error_code") != "FILE_NOT_FOUND" or count + int(file_path is not None) != 1:
            return err
        # A single new leaf is legal only in a confirmed Save dialog. Uploads never use this path.
        raw_path = err["missing_files"][0]
        path = Path(raw_path).expanduser()
        leaf = os.path.basename(raw_path)
        if (not leaf or leaf.endswith((" ", ".")) or re.search(r'[<>:"|?*\x00-\x1f]', leaf)
                or (os.path.isreserved(leaf) if hasattr(os.path, "isreserved") else path.is_reserved())
                or os.path.lexists(path) or not path.parent.is_dir()):
            return err
        resolved = [str(path.resolve())]

    input_text = resolved[0] if len(resolved) == 1 else " ".join(f'"{p}"' for p in resolved)
    target = desktop.hwnd_from_id(window_id) if window_id is not None else None

    wait_cap = max(500, min(30000, int(timeout_ms or 5000)))
    deadline = time.monotonic() + wait_cap / 1000.0
    dlg: dict[str, Any] | None = None

    dispatching = False

    def check():
        gui_overlay.check_cancelled()
        gui_overlay.task_book().check()
        gui_script_engine.check_dispatch_deadline(possibly_sent=dispatching)

    def candidates():
        matches = []
        for row in desktop.visible_top_windows(picker_target=target or 0):
            if row["class_name"] != "#32770":
                continue
            hwnd = row["hwnd"]
            if target and hwnd != target and not desktop.is_owned_by(hwnd, target):
                continue
            controls = desktop.file_dialog_controls(hwnd)
            if controls:
                matches.append(dict(row, controls=controls))
        return matches

    def unavailable():
        return {"ok": False, "error_code": "DIALOG_CHANGED", "do_not_retry": True,
                "error": "Could not verify a unique file picker. Inspect the dialog."}

    with _NO_LOCK:
        _require_desktop()
        while True:
            check()
            try:
                matches = candidates()
                check()
            except desktop.WindowEnumerationError:
                return unavailable()
            if len(matches) > 1:
                return {"ok": False, "error_code": "DIALOG_AMBIGUOUS",
                        "error": "Multiple file pickers match. Specify the dialog window_id."}
            if matches:
                dlg = matches[0]
                if err is not None:
                    if not desktop.is_save_button(dlg["controls"][1]):
                        return err
                    dlg["new_file"] = True
                break
            if time.monotonic() >= deadline:
                if err is not None:
                    return err
                return {
                    "ok": False,
                    "error_code": "DIALOG_NOT_FOUND",
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    "error": f"No matching Windows file picker appeared within {wait_cap}ms.",
                }
            gui_overlay.interruptible_sleep(gui_script_engine.bounded_delay(min(0.12, max(0, deadline - time.monotonic()))))

        dlg_hwnd = int(dlg["hwnd"])
        dlg_id = str(dlg["id"])
        dlg_title = str(dlg.get("title") or "")

        def still_unique():
            check()
            rows = candidates()
            check()
            return len(rows) == 1 and rows[0]["hwnd"] == dlg_hwnd

        try:
            check()
            dispatching = True
            fill_res = desktop.fill_file_dialog_win32(
                dlg_hwnd, input_text, confirm=confirm, expected=dlg, target_hwnd=target,
                check_cancelled=check, check_unique=still_unique,
            )
            check()
        except desktop.WindowEnumerationError:
            return unavailable()
        if not fill_res.get("ok"):
            return {**fill_res, "dialog_id": dlg_id, "elapsed_ms": round((time.monotonic() - t0) * 1000, 1)}
        method = str(fill_res.get("method") or "win32_1148")
        closed = False
        if confirm:
            close_deadline = time.monotonic() + 3.0
            while time.monotonic() < close_deadline:
                check()
                if not desktop.is_window(dlg_hwnd) or not desktop.is_window_visible(dlg_hwnd):
                    closed = True
                    break
                gui_overlay.interruptible_sleep(gui_script_engine.bounded_delay(0.08))

        return {
            "ok": True if (not confirm or closed) else False,
            "dialog_id": dlg_id,
            "dialog_title": dlg_title,
            "method": method,
            "files": [Path(p).name for p in resolved],
            "file_count": len(resolved),
            "closed": closed,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            **(
                {}
                if (not confirm or closed)
                else {"error_code": "ACTION_UNCERTAIN", "do_not_retry": True,
                      "error": "Submitted once. The picker is still open. Check the path or any modal prompt."}
            ),
        }


def _uia3_input(ref, window, meta, text, mode, allow_paste, press_enter, *,
                clear, backup, delay_ms, paste_delay_ms):
    """Keep native identity through focus changes, clipboard setup and the final Enter."""
    if meta.get("secure"):
        return {"ok": False, "error": {"code": "PROTECTED_CONTROL", "message": "Manual input required."}}
    if meta["role"] not in ("textfield", "document", "combobox"):
        return {"ok": False, "error": {"code": "NOT_EDITABLE"}}
    wid = meta["window_id"]
    window = window or desktop.inspect_window_by_id(wid)
    if not window or window["pid"] != meta["pid"]:
        return _stale_uia3()
    _check_input()
    started = time.perf_counter()
    result = {"ok": False, "engine": "uia3", "clipboard_touched": False}
    buffer = None
    if mode in ("auto", "uia"):
        written = _native_ref(ref, window, meta, ("set-value", ref, text), fallback=False)
        if written.get("ok"):
            result.update(ok=True, method="uia_set_value", uia_result=written,
                          elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
            if not press_enter:
                return result
        elif written.get("do_not_retry") or (written.get("error") or {}).get("code") == "ACTION_UNCERTAIN":
            return {**written, "do_not_retry": True, "value_written": None, "partial_input_possible": True}
        elif (mode == "uia" or not allow_paste
              or (written.get("error") or {}).get("code") != "UNSUPPORTED_PATTERN"):
            return written

    def verify():
        _check_input()
        gui_assist.verify_bound_focus(bind=True)
        ready = _uia3_request("input-ready", window, meta)
        gui_assist.verify_bound_focus()
        if not ready or not ready.get("ok") or not ready.get("data", {}).get("ready"):
            raise ValueError("The original editable field no longer has focus.")
        desktop.require_foreground(wid)
        _check_input()

    enter_started = False

    def input_progress():
        progress = {"do_not_retry": True, "delivery": "unknown"}
        if press_enter:
            progress["enter_delivery"] = "unknown" if enter_started else "not_sent"
        if result["ok"]:
            progress["value_written"] = True
        elif not result.get("input_started"):
            progress.update(value_written=False, delivery="not_sent")
        else:
            progress.update(value_written=None, partial_input_possible=True)
        if "issued_count" in result:
            # This is a lower bound. SendInput can fail partway through the last segment.
            progress["issued_count"] = result["issued_count"]
        return progress

    try:
        if not result["ok"]:
            # Check editability before activating a document or touching the clipboard.
            probe = _uia3_request("input-ready", window, meta)
            if not probe or not probe.get("ok"):
                return probe or _stale_uia3()
            if not probe.get("data", {}).get("editable"):
                return {"ok": False, "error": {"code": "NOT_EDITABLE"}}
        _check_input()
        _ensure_foreground(wid)
        _check_input()
        focus = _native_ref(ref, window, meta, ("focus", ref), fallback=False)
        if not focus.get("ok"):
            return {**focus, **input_progress()}
        verify()
        if not result["ok"]:
            if clear:
                select = gui_assist.press_checked("ctrl+a", verify)
                if not select.get("ok"):
                    return select
                verify()
            if mode == "unicode_type":
                result["method"] = "win32_unicode_type"
                gui_assist.type_checked(text, delay_ms, _check_input, verify, result)
                result["ok"] = True
            elif mode == "paste" or (mode == "auto" and allow_paste):
                with gui_assist.paste_text(text, backup) as buffer:
                    result["clipboard_touched"] = True
                    def before_paste():
                        verify()
                        if gui_assist.user32.GetClipboardOwner() != buffer.owner:
                            raise ValueError("Clipboard owner changed.")

                    before_paste()
                    result.update(input_started=True, method="clipboard_paste")
                    pasted = gui_assist.press_checked("ctrl+v", before_paste)
                    result.update(ok=bool(pasted.get("ok")), paste_result=pasted)
                    if not result["ok"]:
                        raise RuntimeError("Paste not confirmed")
                    gui_overlay.interruptible_sleep(max(.05, paste_delay_ms / 1000))

        if press_enter and result["ok"]:
            verify()
            enter_started = True
            result["enter_result"] = gui_assist.press_checked("return", verify)
            if not result["enter_result"].get("ok"):
                raise RuntimeError("Enter not confirmed")
    except (gui_overlay.UserCancelledError, gui_overlay.TargetChangedError) as exc:
        exc.payload.update(input_progress())
        raise
    except (ValueError, OSError, RuntimeError):
        result.update(**input_progress(), ok=False, error={"code": "INPUT_NOT_VERIFIED",
                      "message": "Input stopped. Inspect the original field before retrying."})
    if buffer and buffer.restored is not None:
        result.update(clipboard_restored=buffer.restored,
                      clipboard_newer_copy_preserved=buffer.restored is False)
    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


def _clear_editable_ref(ref, window_id, timeout_ms=5000):
    """Clear once, without restoring a window or resolving a stale field by name."""
    _check_control_strings(window_id=window_id, ref=ref)
    meta = _require_ref(ref)
    owner = meta.get("window_id")
    if not owner or not meta.get("pid"):
        raise ValueError("Find the editable control with its window_id before clearing it.")
    if window_id and owner != window_id:
        raise ValueError("Ref belongs to a different window. Refresh the target.")
    window = _window(owner, auto_restore=False)
    meta = _require_ref(ref, window)
    protected = {"ok": False, "error": {"code": "PROTECTED_CONTROL", "message": "Manual input required."}}
    if meta.get("secure"):
        return protected
    if meta.get("role") not in ("textfield", "document", "combobox"):
        return {"ok": False, "error": {"code": "NOT_EDITABLE"}}
    if not meta.get("uia_key"):
        # A legacy ref can come from a compact capture. Query only its state, never its value.
        probe = _driver("get", ref, "--property", "states", allow_repair=False)
        data = probe.get("data") if isinstance(probe, dict) and probe.get("ok") is True else None
        if not isinstance(data, dict) or data.get("ref") != ref or data.get("property") != "states":
            return _stale_uia3()
        states = data.get("value")
        if not isinstance(states, (list, dict)):
            return _stale_uia3()
        states = gui_assist.control_states(states)
        if "secure" in states or "password" in states:
            return protected
        if any(k in states for k in ("disabled", "readonly", "read_only")):
            return {"ok": False, "error": {"code": "NOT_EDITABLE"}}
        if desktop.window_pid(window["hwnd"]) != meta["pid"] or _require_ref(ref, window) != meta:
            return _stale_uia3()
    cmd = ("clear", ref, "--timeout-ms", str(timeout_ms))
    _check_input()
    try:
        result = (_native_ref(ref, window, meta, cmd, fallback=False) if meta.get("uia_key")
                  else _driver(*cmd, allow_repair=False))
    except gui_overlay.UserCancelledError:
        raise
    except (OSError, subprocess.SubprocessError, RuntimeError, TypeError, ValueError, KeyError, AttributeError):
        result = None
    if isinstance(result, dict) and type(result.get("ok")) is bool:
        if result.get("user_interrupted") or result.get("paused"):
            return result
        if result["ok"]:
            data = result.get("data")
            if isinstance(data, dict) and data.get("action") == "clear":
                if segments := getattr(_AUDIT_CTX, "segments", None):
                    probe = (lambda: _uia3_request("input-ready", window, meta)) if meta.get("uia_key") else None
                    segments.remember_field(result, owner, ref, None, False, probe)
                return result
        else:
            code = _extract_error_code(result)
            error = result.get("error")
            disposition = error.get("disposition") if isinstance(error, dict) else None
            # Only a definite pre-dispatch refusal can allow a batch to proceed.
            refused = code in ("STALE_REF", "REF_NOT_FOUND", "NOT_EDITABLE", "PROTECTED_CONTROL",
                               "DISABLED", "UNSUPPORTED_PATTERN", "PATTERN_NOT_SUPPORTED", "MISSING_BINARY")
            if isinstance(disposition, dict):
                refused = disposition.get("delivery") == "not_delivered" and disposition.get("retry") != "unsafe"
            if refused and code not in ("TIMEOUT", "EMPTY_OUTPUT", "INVALID_JSON", "ACTION_UNCERTAIN"):
                return result
    return {"ok": False, "do_not_retry": True, "error_code": "ACTION_UNCERTAIN",
            "error": {"code": "ACTION_UNCERTAIN", "message": "Check the field before retrying."}}


def _input_mode(value):
    mode = value.strip().lower() if isinstance(value, str) else ""
    if mode not in get_args(InputMode):
        raise ValueError("mode must be auto, uia, paste or unicode_type.")
    return mode


def _input_by_point(mode, ref, x, y, allow_paste, *, locator=False):
    _check_control_strings(ref=ref)
    by_point = x is not None or y is not None
    if mode == "uia" and (not (ref or locator) or by_point):
        raise ValueError("mode='uia' requires a control ref without x or y.")
    if by_point:
        if ref is not None or locator or type(x) is not int or type(y) is not int:
            raise ValueError("Choose a ref, both integer x and y, or neither for the focused caret.")
        if mode == "auto" and allow_paste is not True:
            raise ValueError(
                "x,y clicks first. Use mode='unicode_type', mode='paste' or allow_paste=True, "
                "or omit x,y for the focused caret."
            )
    return by_point


def _bind_input_point(window_id, x, y):
    """One verified click. Only the intended top-level window may then receive text."""
    _guard_held_point(x, y)
    target = desktop.point_identity(None, x, y)
    expected = (target[2], target[3], desktop.get_process_create_time(target[3])) if target else None

    def focus(px, py):
        if (not expected or not all(expected) or (px, py) != (x, y)
                or (window_id and expected[0] != desktop.hwnd_from_id(window_id))):
            raise gui_overlay.TargetChangedError()

        def still_there():
            return (desktop.point_identity(None, x, y) == target
                    and desktop.get_process_create_time(expected[1]) == expected[2])

        if not still_there():
            raise gui_overlay.TargetChangedError()
        result = _point_click(window_id, x, y, "left", 1, ensure_active=False,
                              before_press=lambda: still_there() and win32_input.get_cursor_pos() == (x, y))
        if not result.get("ok"):
            return {**result, "do_not_retry": True}
        _note_recipient(expected[0], expected=expected)
        _require_recipient(expected)
        return result

    return focus


@_pointer_helper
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
    _paste_delay_ms: int | None = None,
) -> dict:
    mode = _input_mode(mode)
    _check_control_flags(allow_paste=allow_paste, press_enter=press_enter, clear=clear, restore_clipboard=restore_clipboard)
    by_point = _input_by_point(mode, ref, x, y, allow_paste)
    if not isinstance(text, str) or len(text) > 16000 or "\x00" in text:
        raise ValueError("Provide 1–16000 Unicode characters without a null character.")
    if not 0 <= char_delay_ms <= 500:
        raise ValueError("char_delay_ms must be between 0 and 500.")
    context = (gui_assist.input_context(_check_input, _resolve_session_id(), getattr(_AUDIT_CTX, "key_scope", None),
                                        on_sent=gui_script_engine.note_input_progress)
               if hasattr(gui_assist, "input_context") else contextlib.nullcontext())
    with context as input_request:
        segments = getattr(_AUDIT_CTX, "segments", None)
        prior = segments.field if segments and not ref and not by_point else None
        if prior and window_id and prior.window_id and window_id != prior.window_id:
            prior = None
        if prior:
            prior.check()
            if input_request is None:
                raise gui_overlay.TargetChangedError()

            def check_prior():
                _check_input()
                prior.check()

            input_request["check"] = check_prior
        _check_input()
        _require_desktop()
        if not text:
            if not clear or not ref or press_enter or mode not in ("auto", "uia"):
                raise ValueError("Empty text requires clear=true with an editable ref, without Enter or physical input.")
            result = _clear_editable_ref(ref, window_id)
            return {**result, "method": "uia_clear", "clipboard_touched": False}
        _check_control_strings(window_id=window_id)
        if window_id and ref is not None:
            _resolve_root(ref, window_id)
        window = _window(window_id, auto_restore=True) if window_id else None
        if ref is not None:
            meta = _require_ref(ref, window)
            if meta.get("uia_key"):
                if window is None:
                    window = desktop.inspect_window_by_id(meta["window_id"])
                    if not window:
                        return _stale_uia3()
                result = _uia3_input(
                    ref, window, meta, text, mode, allow_paste, press_enter, clear=clear,
                    backup=restore_clipboard, delay_ms=char_delay_ms,
                    paste_delay_ms=_paste_delay_ms if _paste_delay_ms is not None else 80,
                )
                if segments:
                    segments.remember_field(result, meta.get("window_id"), ref,
                                            (input_request or {}).get("bound_focus"), press_enter,
                                            lambda: _uia3_request("input-ready", window, meta))
                return result
            if window is None and meta.get("window_id"):
                window_id = meta["window_id"]
                window = _window(window_id, auto_restore=False)
                _require_ref(ref, window)
        # The legacy helper needs --headed-fallback to send Enter after SetValue.
        # A request for Enter alone must not authorize a clipboard fallback.
        helper_mode = "uia" if mode == "auto" and ref and press_enter and not allow_paste else mode
        args = ["smart-input", "--mode", helper_mode]
        if mode == "unicode_type" and char_delay_ms > 0:
            args += ["--char-delay-ms", str(char_delay_ms)]
        if window_id:
            args += ["--window-id", window_id]
        if ref is not None:
            _require_ref(ref, window)
            args += ["--ref", ref]
        headed = mode == "paste" or ref is None or press_enter or (mode == "auto" and allow_paste)
        if window_id and (headed or mode == "unicode_type"):
            _check_input()
            _ensure_foreground(window_id)
            _check_input()
        if by_point:
            if window_id:
                desktop.require_point(window_id, x, y, allow_same_process_popup=True)
            if input_request is None or not hasattr(gui_assist, "invoke_inprocess"):
                raise gui_overlay.TargetChangedError()
            input_request["point_click"] = _bind_input_point(window_id, x, y)
            _check_input()
            args += [f"--xy={x},{y}"]
        elif ref is None:
            if input_request is not None:
                if prior:
                    prior.check()
                input_request["focus"] = prior.focus if prior and prior.focus else gui_assist._input_focus()
            args.append("--focused")
        if mode == "paste":
            args.append("--force-paste")
        if headed and mode != "unicode_type":
            args.append("--headed-fallback")
        if clear:
            args.append("--clear")
        if press_enter:
            args.append("--enter")
        if mode != "unicode_type":
            if not restore_clipboard:
                args.append("--no-clipboard-backup")
                delay = _paste_delay_ms if _paste_delay_ms is not None else 80
                args += ["--paste-delay-ms", str(delay)]
            elif _paste_delay_ms is not None:
                args += ["--paste-delay-ms", str(_paste_delay_ms)]

        use_text_file = len(text) > 400 or "\n" in text or "\r" in text or text.startswith("-")
        # In-process argv has no Windows command-line length or quoting limit.
        if use_text_file and not hasattr(gui_assist, "invoke_inprocess"):
            with tempfile.TemporaryDirectory(prefix="windows-gui-txt-") as tmp:
                tf = Path(tmp) / "input.txt"
                tf.write_bytes(text.encode("utf-8"))
                return _helper(*args, "--text-file", str(tf))
        result = _helper(*args, f"--text={text}")
        if segments:
            focus = (input_request or {}).get("bound_focus")
            if not window_id and focus and focus[0]:
                window_id = f"w-{focus[0]}"
            segments.remember_field(result, window_id, prior.ref if prior else ref,
                                    focus, press_enter, prior.probe if prior else None)
        return result


@mcp.tool(annotations=WRITE)
@_safety_guard("输入文本")
def gui_smart_input(
    text: str,
    window_id: str | None = None,
    ref: str | None = None,
    x: int | None = None,
    y: int | None = None,
    allow_paste: bool = False,
    clear: Annotated[bool, Field(strict=True)] = False,
    press_enter: bool = False,
    restore_clipboard: bool = True,
    mode: InputMode = "auto",
    char_delay_ms: int = 0,
    session_id: str | None = None,
    lease_wait_ms: int | None = None,
) -> dict:
    """Enter text at a ref or the focused caret. Using physical x,y clicks first. Omit both after a click.
    For x,y use unicode_type, paste or allow_paste=true. Use uia with a ref. auto prefers UIA but may paste.
    paste normally restores the clipboard. unicode_type avoids it and sends newlines and tabs as Enter and Tab.
    press_enter appends Enter."""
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


def _region_bounds(bounds: Any) -> tuple[float, float, float, float] | None:
    try:
        if isinstance(bounds, dict):
            x = float(bounds.get("x", bounds.get("left")))
            y = float(bounds.get("y", bounds.get("top")))
            w = bounds.get("width", bounds.get("w"))
            h = bounds.get("height", bounds.get("h"))
            rect = (x, y, float(w) if w is not None else float(bounds["right"]) - x,
                    float(h) if h is not None else float(bounds["bottom"]) - y)
        elif isinstance(bounds, (list, tuple)) and len(bounds) >= 4:
            rect = tuple(float(v) for v in bounds[:4])
        else:
            return None
        return rect if all(abs(n) <= 2**31 for n in rect) else None
    except (TypeError, ValueError, KeyError, OverflowError):
        return None


def _bounds_overlaps_region(bounds: Any, region: list[int] | None, *, allow_missing: bool = False) -> bool:
    if not region or len(region) != 4:
        return True
    rect = _region_bounds(bounds)
    if rect is None:
        return allow_missing
    rx, ry, rw, rh = [float(v) for v in region]
    rx2, ry2 = rx + rw, ry + rh
    bx, by, bw, bh = rect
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
    depth: int = 0,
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
        not _ghost_bounds(node.get("bounds"))
        and _str_match(n_role, role)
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
            for k in ("ref_id", "role", "name", "value", "description", "native_id", "bounds", "states", "is_password")
            if k in node and node[k] is not None
        }
        entry["depth"] = depth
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
                depth=depth + 1,
            )
            if limit > 0 and len(out) >= limit:
                return


@_safety_guard("加载虚拟列表项")
def _realize_uia_item(window_id, window, meta, params):
    return _uia3_request("find", window, meta, **params, realize=True, mutating=True)


# Ordinary queries are read-only, but explicit realization can scroll the viewport.
@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
def gui_find(
    window_id: str | None = None,
    app: str | None = None,
    role: Annotated[str | None, Field(description="UIA role, e.g. button.")] = None,
    name: Annotated[str | None, Field(description="Visible control label.")] = None,
    text: str | None = None,
    value: str | None = None,
    description: str | None = None,
    native_id: str | None = None,
    exact: bool = False,
    root: Annotated[str | None, Field(description="Search within this container ref.")] = None,
    region: Annotated[
        list[int] | None,
        Field(description="Physical [x,y,width,height]."),
    ] = None,
    max_depth: Annotated[
        int | None,
        Field(description="Tree depth 1–20."),
    ] = None,
    ocr_fallback: Annotated[
        bool | None,
        Field(description="OCR on name/text miss or timeout. Automatic for heavy Electron apps."),
    ] = None,
    timeout_ms: int = 12000,
    limit: int = 50,
    first: bool = False,
    surface: str | None = None,
    state: Annotated[str | None, Field(
        description="One filter, e.g. enabled, checked, selected, focused, expanded or disabled=false."
    )] = None,
    realize: Annotated[str | bool, Field(
        description="Exact virtual item label. Also accepts true with name and exact=true."
    )] = False,
    session_id: str | None = None,
) -> dict:
    """Find by name, role, native_id or state. For a menu use its popup ID or parent window_id with surface="menu".
    Use data.matches[].ref_id as ref for gui_get or gui_click. OCR-only matches provide screen_center instead.
    To reach an offscreen option use {"root":"@u123","realize":"Row 42"} with the real list ref
    and exact item label. This may scroll. Select the returned option ref and verify selected."""
    _check_control_strings(role=role, name=name, text=text, value=value, description=description,
                           native_id=native_id, state=state, root=root, app=app, surface=surface)
    _check_control_flags(exact=exact, first=first)
    if isinstance(realize, str):
        label = realize.strip()
        if (not label or label.casefold() in {"true", "false", "yes", "no", "0", "1", "on", "off"}
                or (name is not None and name != label)):
            raise ValueError("Pass a single item label. For boolean-like labels use name with exact=true and realize=true.")
        name, exact, realize = label, True, True
    _check_control_flags(realize=realize)
    if ocr_fallback is not None:
        _check_control_flags(ocr_fallback=ocr_fallback)
    if surface is not None and not re.fullmatch(r"[a-z][a-z-]*", surface):
        raise ValueError("Use a surface such as menu, taskbar or system-tray.")
    if state is not None:
        state = state.strip().casefold()
        if not re.fullmatch(r"[a-z]+(?:=(?:true|false))?", state):
            raise ValueError("Use a state token such as checked, focused or disabled=false.")
        if state.partition("=")[0] == "enabled":
            state = "disabled=true" if state.endswith("=false") else "disabled=false"
    if realize and (not name or not exact):
        raise ValueError('Missing item label. Replace true with the exact item name string, e.g. '
                         '{"root":"@u123","realize":"Row 42"}. Use your actual list ref and item label. '
                         'Alternatively use name with exact=true and realize=true.')
    if not any(v for v in (role, name, text, value, description, native_id, state)):
        raise ValueError("Specify a filter such as name, role, state, text, value, description or native_id.")
    wait_deadline, waiting_window, waiting_menu = _legacy_wait.get() or (None, None, None)
    if not (1 if wait_deadline else 1000) <= timeout_ms <= 60000:
        raise ValueError("timeout_ms must be between 1000 and 60000.")
    if type(limit) is not int or not 0 <= limit <= 200:
        raise ValueError("limit must be between 0 and 200.")
    if max_depth is not None and (type(max_depth) is not int or not 1 <= max_depth <= 20):
        raise ValueError("max_depth must be between 1 and 20.")
    if region is not None:
        _format_region_arg(region)

    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK:
        _require_desktop()
        menu = waiting_menu or _menu_scope(surface, window_id, app, root)
        if menu:
            window_id, app, surface = menu.popup.id, None, "menu"
        meta, window_id = _resolve_root(root, window_id)
        root_depth = meta.get("depth", 0)
        try:
            window = menu.popup.window if menu else waiting_window
            if window_id and window is None:
                window = _window(window_id, auto_restore=surface in (None, "window"))
        except gui_overlay.UserCancelledError as exc:
            return dict(exc.payload)
        if root is not None and window:
            _require_ref(root, window)
        if realize and (not window or surface not in (None, "window")):
            raise ValueError("realize=True needs a window or list root, name and exact=True.")
        constrained = bool(root or state or surface not in (None, "window") or realize)
        is_heavy_electron = _is_heavy_electron_target(window, app)
        ocr_query = (name or text or "").strip()
        auto_ocr = (
            not constrained and ocr_fallback is None
            and is_heavy_electron
            and bool(ocr_query)
            and not any((native_id, value, description))
        )
        use_ocr_fallback = not constrained and bool(ocr_fallback is True or auto_ocr)
        eff_timeout_ms = (
            min(int(timeout_ms), 2500)
            if (auto_ocr and int(timeout_ms) == 12000)
            else int(timeout_ms)
        )
        eff_limit = 1 if first else int(limit)

        def _try_ocr_fallback(fallback_reason: str) -> dict | None:
            if not use_ocr_fallback or not ocr_query or (wait_deadline and time.monotonic() >= wait_deadline):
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

        params = dict(app=app, surface="window" if menu else surface, role=role, name=name, text=text, value=value,
                      description=description, native_id=native_id, exact=exact, region=region,
                      max_depth=max_depth, timeout_ms=eff_timeout_ms, state=state, limit=eff_limit)
        try:
            if realize:
                escalate = getattr(_AUDIT_CTX, "on_escalate_mutating", None)
                if callable(escalate):
                    escalate("加载虚拟列表项", window_id, app)
                result = _realize_uia_item(window_id, window, meta, params)
            else:
                result = _uia3_request("find", window, meta, **params)
        except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError) as exc:
            return dict(exc.payload)
        if result is not None:
            if not result.get("ok"):
                return result
            data = result["data"]
            hits = data["matches"]
            if not hits:
                fb = _try_ocr_fallback("uia_no_match")
                if fb is not None:
                    return fb
            _record_refs(result, window["id"], window["pid"], hits, window_id=window_id,
                         menu=menu or meta.get("menu"), constrained=constrained or region is not None or max_depth is not None)
            if hits:
                data["match"] = hits[0]
            result["search_mode"] = "uia3"
            if window.get("_auto_restored"):
                result["auto_restored"] = True
            return result
        if meta.get("uia_key"):
            return _stale_uia3()

        # Fast path 1: depth-pruned snapshot search when `max_depth` is specified
        if max_depth is not None and window_id and not state and surface in (None, "window"):
            snap_cmd = [
                "snapshot",
                "-i",
                "--compact",
                "--include-bounds",
                "--max-depth",
                str(int(max_depth)),
                "--timeout-ms",
                str(eff_timeout_ms),
                "--window-id",
                window_id,
            ]
            if root:
                snap_cmd += ["--root", root]
            if surface:
                snap_cmd += ["--surface", surface]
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
                    depth=root_depth,
                )
            if matches:
                scope_key = window["id"] if window else f"find:{app or 'any'}"
                _record_refs(
                    snap_res,
                    scope_key,
                    window["pid"] if window else None,
                    {"matches": matches},
                    window_id=window["id"] if window else None,
                    menu=meta.get("menu"), constrained=constrained or region is not None or max_depth is not None,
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
            if menu:
                menu.check(legacy=True)
            cmd += ["--window-id", menu.owner.id if menu else window_id]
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
        if surface is not None:
            cmd += ["--surface", surface]
        if state is not None:
            cmd += ["--state", state]
        if max_depth is not None or (wait_deadline and region is not None):
            # Never prove absence inside a region using a truncated whole-window list.
            # Driver find understands state/surface, but depth is represented
            # by each match's ancestor path and must be filtered before limit.
            cmd += ["--limit", "0"]
        elif first and region is None:
            cmd.append("--first")
        elif region is None and limit != 50:
            cmd += ["--limit", str(limit)]
        elif region is not None and (limit == 0 or limit > 50):
            cmd += ["--limit", str(limit)]

        find_deadline = wait_deadline or time.monotonic() + (eff_timeout_ms / 1000.0)
        uia_failed_reason = None
        try:
            if wait_deadline:
                # A search must respect both its per-call cap and the enclosing wait.
                budget = min(eff_timeout_ms / 1000.0, wait_deadline - time.monotonic())
            else:
                budget = max(8.0, eff_timeout_ms / 1000.0 + 4.0)
            if budget <= 0:
                return {"ok": False, "error": "Wait deadline expired."}
            result = _driver(*cmd, timeout=budget, retry_transient=not menu and not auto_ocr and not wait_deadline,
                             **({"allow_repair": False} if menu else {}))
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
        if wait_deadline and isinstance(data_obj, dict):
            if any(isinstance(data_obj.get(k), int) and data_obj[k] > len(raw_matches)
                   for k in ("count", "total_matches")) or result.get("truncated"):
                data_obj["incomplete"] = True
            if waiting_window and text and raw_matches:
                # Legacy --text also returns ancestors. Filter before applying the region,
                # so an ancestor overlapping the region cannot hide an out-of-region hit.
                needle = text.strip().casefold()

                def direct_match(row):
                    values = [str(row.get(k) or "").strip().casefold() for k in ("name", "value", "description")]
                    return needle in values if exact else any(needle in v for v in values)

                raw_matches = [row for row in raw_matches if isinstance(row, dict) and direct_match(row)]
                data_obj.update(matches=raw_matches, count=len(raw_matches))
                data_obj.pop("match", None)
                if raw_matches:
                    data_obj["match"] = raw_matches[0]
                else:
                    data_obj["incomplete"] = True
        if max_depth is not None and raw_matches:
            raw_matches = [item for item in raw_matches if isinstance(item, dict)
                           and isinstance(item.get("path"), list) and 0 <= len(item["path"]) - root_depth <= int(max_depth)]
            if region is None and eff_limit:
                raw_matches = raw_matches[:eff_limit]
            data_obj.update(matches=raw_matches, count=len(raw_matches))
            data_obj.pop("match", None)
            if raw_matches:
                data_obj["match"] = raw_matches[0]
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
                if isinstance(m, dict) and _region_bounds(m.get("bounds")) is None and m.get("ref_id")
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
                    if menu:
                        menu.check(legacy=True)
                    try:
                        b_res = _driver(
                            "get",
                            str(m["ref_id"]),
                            "--property",
                            "bounds",
                            timeout=min(6.0, rem_s if wait_deadline else max(1.0, rem_s)),
                            retry_transient=False, **({"allow_repair": False} if menu else {}),
                        )
                    except Exception:
                        b_res = None
                    if menu:
                        menu.check(legacy=True)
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
            if wait_deadline and any(
                not isinstance(m, dict) or _region_bounds(m.get("bounds")) is None
                for m in raw_matches
            ):
                data_obj["incomplete"] = True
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

        if waiting_window:
            if menu:
                menu.check(legacy=True)
            return result  # The wait rechecks identity and deadline before publishing any refs.
        scope_key = (window["id"] if window else meta.get("scope_key")
                     or (f"surface:{surface}" if surface else f"find:{app or 'any'}"))
        _record_refs(
            result,
            scope_key,
            window["pid"] if window else meta.get("pid"),
            result.get("data") if isinstance(result, dict) else None,
            window_id=window["id"] if window else None,
            menu=menu or meta.get("menu"), constrained=constrained or region is not None or max_depth is not None,
        )
        if window and window.get("_auto_restored") and isinstance(result, dict):
            result["auto_restored"] = True
        return result


@mcp.tool(annotations=READ)
def gui_get(
    ref: Annotated[str | None, Field(description="Copy the exact ref_id string from gui_find or gui_snapshot here.")] = None,
    property: Annotated[GetProperty, Field(description="Set this to enabled for an enabled/disabled check.")] = "text",
    window_id: str | None = None,
    action: Literal["get", "is", "list-surfaces"] = "get",
    app: str | None = None,
    session_id: str | None = None,
) -> dict:
    """Pass the exact ref_id as ref. Read data.value or, for boolean properties, data.result and data.applicable.
    Boolean properties use action="is" automatically. list-surfaces returns popup IDs for use as window_id."""
    gui_overlay.heartbeat(session_id=_resolve_optional_session_id())
    with _NO_LOCK:
        _require_desktop()
        if action == "list-surfaces":
            if window_id is not None:
                return _window_surfaces(window_id, app)
            return _driver("list-surfaces", *(("--app", app) if app else ()), retry_transient=True)
        if not ref:
            raise ValueError('Pass ref from the returned ref_id, e.g. {"ref":"@s123:e1","property":"enabled"} '
                             'with your actual ref, or choose action="list-surfaces".')
        if action not in ("get", "is") or property not in get_args(GetProperty):
            raise ValueError("Use a supported gui_get action and property.")
        if action == "is" and property == "text":
            property = "visible"
        if property in _STATE_PROBES:
            action = "is"
        elif action != "get":
            raise ValueError("For is, choose visible, enabled, checked, focused, expanded or selected.")
        try:
            if window_id:
                _require_ref(ref)  # Reject a closed menu before even trying to restore a window.
            window = _window(window_id, auto_restore=action == "get") if window_id else None
        except gui_overlay.UserCancelledError as exc:
            return dict(exc.payload)
        try:
            return _call_ref_driver(ref, window, lambda r: (action, r, "--property", property), retry_transient=True)
        except gui_overlay.UserCancelledError as exc:
            return dict(exc.payload)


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
    session_id: str | None = None,
) -> dict:
    """Select an option by its own ref, or pass a list, tab or combo ref and the option label as value.
    Expand, collapse, clear or scroll_to a ref. Hover accepts a ref or physical x,y."""
    if action == "select":
        if value is None and isinstance(ref, str):
            target = _require_ref(ref)
            if not target.get("uia_key") or target.get("role") not in ("option", "tab", "radio", "treeitem", "row"):
                raise ValueError("For a list or other container, supply the option label in value.")
        elif not isinstance(value, str) or not value.strip():
            raise ValueError("select requires a native option ref or a nonempty value string.")
    if action not in get_args(InteractAction):
        raise ValueError("Use hover, select, expand, collapse, scroll_to or clear.")
    if not 500 <= timeout_ms <= 30000:
        raise ValueError("timeout_ms must be between 500 and 30000.")
    with _NO_LOCK:
        _require_desktop()
        if action == "clear":
            if ref is None:
                raise ValueError("Clear requires an observed ref.")
            if x is not None or y is not None or value is not None:
                raise ValueError("Clear only accepts a ref, without x/y or value.")
            return _clear_editable_ref(ref, window_id, timeout_ms)
        window = _window(window_id, auto_restore=True) if window_id else None
        if action == "hover":
            if ref is not None:
                if window_id and not _require_ref(ref, window).get("menu"):
                    _ensure_foreground(window_id)
                return _call_ref_driver(ref, window, lambda r: ("--headed", "hover", r))
            if x is not None and y is not None:
                if window_id:
                    _ensure_foreground(window_id)
                    desktop.require_point(window_id, x, y, allow_same_process_popup=True)
                _guard_held_point(x, y)
                _check_input()
                if gui_overlay.is_smooth_cursor():
                    win32_input.mouse_glide_to(int(x), int(y), duration_ms=200, settle_ms=0, cancel_check=_check_input)
                    _guard_held_point(x, y)
                    _check_input()
                return _driver("--headed", "hover", f"--xy={x},{y}")
            raise ValueError("action='hover' requires either ref or both x and y.")

        if ref is None:
            raise ValueError(f"action='{action}' requires an observed ref.")
        if action == "select":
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
    paste_x: Annotated[int, Field(strict=True)] | None = None,
    paste_y: Annotated[int, Field(strict=True)] | None = None,
    max_chars: int = 16000,
    session_id: str | None = None,
) -> dict:
    """Read or write text, images, files, HTML or RTF. get includes text, paths and image_size in one call.
    Check truncated against max_chars. get_image exports full pixels to save_path. set_files uses file_paths.
    Supply paste_window_id to paste after writing. clear empties the clipboard."""
    if paste_x is not None or paste_y is not None:
        if type(paste_x) is not int or type(paste_y) is not int or not paste_window_id:
            raise ValueError("Supply paste_window_id and both integer paste coordinates.")
    if paste_window_id is not None:
        if not action.startswith("set_"):
            raise ValueError("Paste requires a clipboard write.")
        paste_window = _window(paste_window_id, auto_restore=False)
    with _NO_LOCK:
        _require_desktop()
        if action == "get":
            return {"ok": True, "action": "get", **gui_assist.clipboard_get_info(max_chars=max_chars)}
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
                hwnd = desktop.hwnd_from_id(paste_window_id)
                target = desktop.point_identity(paste_window_id, paste_x, paste_y)
                pid = paste_window["pid"]

                def still_selected():
                    try:
                        return bool(target and desktop.foreground_window() == hwnd
                                    and desktop.window_pid(hwnd) == pid and desktop.is_window_enabled(hwnd)
                                    and desktop.point_identity(paste_window_id, paste_x, paste_y) == target)
                    except (ValueError, OSError):
                        return False

                if not still_selected():
                    return _with_click(dict(payload, pasted=False), _changed_click())
                click_res = _point_click(paste_window_id, paste_x, paste_y, "left", 1)
                _with_click(payload, click_res)
                if not payload.get("ok"):
                    payload["pasted"] = False
                    return payload
                time.sleep(0.08)
                with _key_sequence() as acquired:
                    if acquired:
                        paste_res = win32_input.press_key(
                            "ctrl+v", cancel_check=_check_input, verify_target=still_selected,
                            session_id=_resolve_session_id(), scope=getattr(_AUDIT_CTX, "key_scope", None))
                    else:
                        paste_res = {"ok": False, "error_code": "KEY_BUSY", "error": "Key sequence in progress."}
                if not paste_res.get("ok"):
                    paste_res["do_not_retry"] = True
            else:
                paste_res = gui_press("ctrl+v", window_id=paste_window_id, ensure_active=False)
            payload["pasted"] = bool(paste_res.get("ok"))
            _with_click(payload, paste_res, "paste_result")
        return payload


def _window_subaction(spec):
    return str(next((spec[k] for k in ("sub_action", "subaction", "window_action", "op")
                     if spec.get(k)), "")).strip().lower()


def _is_window_launch(spec):
    return _window_subaction(spec) == "launch"


def _take_sub_action(step, specific_key):
    for k in ("sub_action", "subaction", specific_key, "op"):
        val = step.pop(k, None)
        if val:
            return str(val).strip()
    return None


def _pop_sub_action(step: dict[str, Any], specific_key: str, valid_names: str) -> str:
    sub = _take_sub_action(step, specific_key)
    if sub is not None:
        return sub
    raise ValueError(
        f"Missing sub-action for nested batch step. Pass `sub_action` or `{specific_key}` "
        f"(or use a flattened action name directly). Valid values: {valid_names}."
    )


_BATCH_LOCATOR_KEYS = ("name", "role", "native_id", "description", "target_text")
_BATCH_INPUT_ACTIONS = ("smart_input", "input", "type_unicode")
_BATCH_MOUSE_ACTIONS = ("mouse_click", "mouse_down", "mouse_up", "mouse_move")
_BATCH_REF_ACTIONS = ("click", "check", "interact", "hover", "select", "expand", "collapse", "scroll_to", "clear", "get")


def _has_batch_locator(step: dict[str, Any], act: str) -> bool:
    if act not in _BATCH_REF_ACTIONS and act not in _BATCH_INPUT_ACTIONS:
        return False
    return any(step.get(k) is not None for k in _BATCH_LOCATOR_KEYS) or (
        act in _BATCH_REF_ACTIONS and step.get("text") is not None
    )


def _resolve_batch_locator(step: dict[str, Any], is_input: bool = False) -> dict[str, Any] | None:
    """
    Allow gui_batch element actions (click/check/hover/select/expand/collapse/scroll_to/clear/smart_input/get)
    to omit `ref` and target directly via `name` / `role` / `native_id` / `description` / `target_text`
    (plus `text` for non-input actions). Resolves via gui_find and injects `step['ref']`.
    """
    loc_keys = _BATCH_LOCATOR_KEYS + (() if is_input else ("text",))
    if step.get("ref") is not None:
        if any(step.get(k) is not None for k in loc_keys):
            raise ValueError("Use a ref or an inline locator, not both.")
        return None
    _check_control_strings(**{k: step.get(k) for k in loc_keys})
    if not any(step.get(k) for k in loc_keys):
        return None
    name = step.pop("name", None)
    role = step.pop("role", None)
    native_id = step.pop("native_id", None)
    description = step.pop("description", None)
    target_text = step.pop("target_text", None)
    if not is_input:
        target_text = target_text or step.pop("text", None)
    exact = step.pop("exact", False)
    _check_control_flags(exact=exact)
    match_index = step.pop("match_index", 0)
    if type(match_index) is not int or match_index < 0:
        raise ValueError("match_index must be a nonnegative integer.")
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

    strict_point = act in _BATCH_INPUT_ACTIONS or act in ("scroll", "drag", "inspect_point", *_BATCH_MOUSE_ACTIONS)

    def _coord_int(value):
        # Input coordinates must survive validation without lossy bool/float coercion.
        if strict_point and type(value) is not int:
            raise ValueError("Input coordinates and offsets must be integers.")
        return int(value)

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
            return _coord_int(vx), _coord_int(vy), (u1 or u2)
        if isinstance(val, dict) and "x" in val and "y" in val:
            if act in ("drag", "inspect_point", *_BATCH_MOUSE_ACTIONS) and set(val) != {"x", "y"}:
                raise ValueError("A point accepts only x and y.")
            raw_x, raw_y = val["x"], val["y"]
            eff_xy = _need_xy() if any(isinstance(v, str) and v.strip().lower().startswith("$prev") for v in (raw_x, raw_y)) else prev_xy
            vx, u1 = _resolve_prev_coord_value(raw_x, "x", eff_xy)
            vy, u2 = _resolve_prev_coord_value(raw_y, "y", eff_xy)
            return _coord_int(vx), _coord_int(vy), (u1 or u2)
        raise ValueError(f"Unsupported {pair_key} value {val!r}; expected '$prev', [x, y], or {{'x': ..., 'y': ...}}.")

    if act == "drag":
        _check_drag_arguments(step)
        starts = ("at", "xy", "from", "start")
        ends = ("to", "end")
        for keys, prefix in ((starts, "from"), (ends, "to")):
            count = sum(k in step for k in keys) + int(prefix + "_x" in step or prefix + "_y" in step)
            if count + int(prefix + "_ref" in step) + int("path" in step) > 1:
                raise ValueError(f"Choose just one drag {prefix} endpoint.")
        for start_key in starts:
            if start_key in step:
                sx, sy, did = _resolve_pair_val(step.pop(start_key), start_key)
                step.setdefault("from_x", sx)
                step.setdefault("from_y", sy)
                used_prev = used_prev or did
        for end_key in ends:
            if end_key in step:
                ex, ey, did = _resolve_pair_val(step.pop(end_key), end_key)
                step.setdefault("to_x", ex)
                step.setdefault("to_y", ey)
                used_prev = used_prev or did
    else:
        pairs = ("at", "xy", "anchor_xy") if act == "hover_reveal" else ("at", "xy")
        if (act in ("hover_reveal", "scroll", "inspect_point", *_BATCH_MOUSE_ACTIONS)
                and sum(k in step for k in pairs) + int("x" in step or "y" in step) > 1):
            raise ValueError("Choose one anchor: anchor_xy, at, xy or x/y.")
        for pair_key in pairs:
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
        ox, oy = step.pop("offset_x", 0), step.pop("offset_y", 0)
        if act == "drag" and ("to_x" not in step or "to_y" not in step):
            raise ValueError("Drag offsets require a coordinate destination.")
        if act in ("scroll", "inspect_point") and (step.get("x") is None or step.get("y") is None):
            raise ValueError("Offsets require a coordinate pair.")
        if strict_point:
            ox, oy = _coord_int(ox), _coord_int(oy)
        else:
            ox, oy = int(ox or 0), int(oy or 0)
        if step.get("x") is not None and step.get("y") is not None:
            step["x"] = _coord_int(step["x"]) + ox
            step["y"] = _coord_int(step["y"]) + oy
        elif act == "drag" and step.get("to_x") is not None and step.get("to_y") is not None:
            step["to_x"] = _coord_int(step["to_x"]) + ox
            step["to_y"] = _coord_int(step["to_y"]) + oy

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
    target = step.get("ref")
    if act in _BATCH_REF_ACTIONS + _BATCH_INPUT_ACTIONS and isinstance(target, str) and target:
        # A control read or action on B supersedes A even when B supplies only a value.
        data = res.get("data") if isinstance(res, dict) else None
        actual = data.get("ref") if isinstance(data, dict) else None
        if not isinstance(res, dict) or res.get("ok") is not True or res.get("ref_auto_refreshed"):
            return None, None
        if actual is not None and actual != target and not (target.startswith("u") and actual == "@" + target):
            return None, None
        return _extract_xy_from_mapping(data) or _extract_xy_from_mapping(located), actual or target

    xy: tuple[int, int] | None = None
    ref: str | None = None

    if isinstance(located, dict):
        if isinstance(located.get("ref_id"), str) and located["ref_id"]:
            ref = located["ref_id"]
        xy = _extract_xy_from_mapping(located)

    if isinstance(res, dict):
        if act == "inspect_point":
            point = res.get("point")
            if isinstance(point, (list, tuple)) and len(point) == 2 and all(type(v) is int for v in point):
                return (point[0], point[1]), None
            return None, None
        if act == "hover_reveal" and res.get("anchor_xy"):
            xy = tuple(res["anchor_xy"])
            ref = step.get("ref")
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
        if act in ("ocr_click", "wait_ocr_click"):
            return xy, ref  # clicked_xy already includes the requested offsets and index.
        matches = gui_script_engine._extract_matches(res)
        if matches:
            idx = int(step.get("index", 0) or 0)
            if not 0 <= idx < len(matches):
                return None, None
            chosen = matches[idx]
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


def _hover_anchor(wid, query, ref, name, index, lang, region, monitor_index):
    def checked(result):
        if result.get("user_interrupted"):
            raise gui_overlay.UserCancelledError(result)
        if not result.get("ok"):
            raise ValueError(result.get("error") or "Cannot resolve the hover anchor.")
        return result

    if query or name:
        if query:
            result = gui_ocr_find(query=query, window_id=wid, screen=wid is None, lang=lang,
                                  region=region, monitor_index=monitor_index, index=index, click=False)
        else:
            result = gui_find(window_id=wid, name=name, region=region, limit=index + 1,
                              first=index == 0, ocr_fallback=False)
        matches = gui_script_engine._extract_matches(checked(result))
        if not 0 <= index < len(matches):
            raise ValueError("No live hover anchor at this index. Check the label or pass anchor_xy=[x,y].")
        if query:
            return _extract_xy_from_mapping(matches[index])
        ref = matches[index].get("ref_id")
    if not ref:
        return None
    # A ref's stored rectangle may be from before a scroll. Always request live bounds.
    data = checked(gui_get(ref=ref, property="bounds", window_id=wid)).get("data") or {}
    cx, cy, width, height = gui_script_engine._extract_xy_wh(data)
    if data.get("live") is False or not width or not height or width < 0 or height < 0:
        return None
    return (cx, cy) if cx is not None and cy is not None else None


def _hover_band(wid, x, y, monitor, band_region, row_height):
    mx, my, mw, mh = monitor
    left, top, right, bottom = mx, my, mx + mw, my + mh
    if wid:
        hwnd = desktop.hwnd_from_id(wid)
        rect = desktop.hwnd_visible_rect(hwnd) or desktop._hwnd_rect(hwnd)
        if not rect:
            raise ValueError("Cannot determine the target window's bounds.")
        wx, wy, ww, wh = rect
        left, top = max(left, wx), max(top, wy)
        right, bottom = min(right, wx + ww), min(bottom, wy + wh)
    if band_region is not None:
        if not isinstance(band_region, (tuple, list)) or len(band_region) != 4:
            raise ValueError("band_region must be [x,y,width,height].")
        bx, by, bw, bh = map(int, band_region)
        if not (1 <= bh <= 160 and 1 <= bw <= 4096):
            raise ValueError("Choose one narrow band, up to 4096 by 160 physical pixels.")
    else:
        bw, bh = min(880, right - left), int(row_height)
        bx, by = max(left, min(x - bw // 3, right - bw)), y - bh // 2
    left, top = max(left, bx), max(top, by)
    right, bottom = min(right, bx + bw), min(bottom, by + bh)
    if not (left <= x < right and top <= y < bottom):
        raise ValueError("The live anchor must be inside the visible target and band_region.")
    return [left, top, right - left, bottom - top]


def _hover_move(wid, x, y, wait_ms):
    _guard_held_point(x, y)
    _check_input()
    if wid:
        desktop.require_point(wid, x, y, allow_same_process_popup=False)
    _check_input()
    win32_input.mouse_glide_to(x, y, duration_ms=150, cancel_check=_check_input)
    gui_overlay.interruptible_sleep(wait_ms / 1000.0)
    gui_overlay.check_cancelled()


def _hover_tooltip(wid, anchor, bbox, wait_ms, lang):
    tx, ty = anchor
    if bbox and max(bbox[2:]) <= 64:
        tx, ty = bbox[0] + bbox[2] // 2, bbox[1] + bbox[3] // 2
    mx, my, mw, mh = vision_tools.monitor_at_point(tx, ty)
    x, y = max(mx, tx - 240), max(my, ty - 104)
    rect = (x, y, min(mx + mw, tx + 320) - x, min(my + mh, ty + 128) - y)
    before = vision_tools.capture_region_pil(*rect)
    if (tx, ty) != anchor:
        _hover_move(wid, tx, ty, wait_ms)
    else:
        gui_overlay.interruptible_sleep(wait_ms / 1000.0)
    gui_overlay.check_cancelled()
    after = vision_tools.capture_region_pil(*rect)
    changed = vision_tools.image_diff_metrics(before, after)["diff_bbox"]
    if not changed:
        return ""
    dx, dy, w, h = changed
    patch = after.crop((max(0, dx - 4), max(0, dy - 4),
                        min(after.width, dx + w + 4), min(after.height, dy + h + 4)))
    text = ""
    for locale in (("zh-Hans-CN", "en-US") if lang == "both" else (lang,)):
        gui_overlay.check_cancelled()
        result = gui_assist.run_win_ocr(None, pil_image=patch, lang=locale, small_region=True, dedup_overlap=True)
        candidate = "\n".join(line.get("text", "") or " ".join(word.get("text", "") for word in line.get("words", []))
                              for line in result.get("lines", [])).strip()
        if result.get("ok") and candidate:
            text = candidate
            if re.search(r"[\u3400-\u9fff]", text):
                break
    return text[:500]


@_pointer_helper
def _hover_reveal(window_id=None, *, query=None, ref=None, name=None, anchor_xy=None, x=None, y=None,
                  region=None, band_region=None, row_height=52, wait_ms=220, zoom=2.0,
                  tooltip_wait_ms=0, index=0, lang="both", monitor_index=0, screen=False):
    """One targeted hover. The caller owns the desktop lease and attaches the image."""
    _require_desktop()
    gui_overlay.check_cancelled()
    if anchor_xy is not None:
        if x is not None or y is not None or not isinstance(anchor_xy, (list, tuple)) or len(anchor_xy) != 2:
            raise ValueError("Pass one anchor_xy=[x,y].")
        x, y = anchor_xy
    if (x is None) != (y is None) or sum(map(bool, (query, ref, name, x is not None))) != 1:
        raise ValueError("Choose exactly one hover anchor: query, ref, name or anchor_xy=[x,y].")
    if not (0 <= wait_ms <= 5000 and 0 <= tooltip_wait_ms <= 5000 and 1 <= zoom <= 4
            and 8 <= row_height <= 160 and 0 <= index < 50):
        raise ValueError("Use waits of 0-5000 ms, zoom 1-4, row_height 8-160 and index 0-49.")
    wid = None if screen else window_id
    if ref:
        meta, wid = _resolve_root(ref, window_id)
        if not meta.get("window_id"):
            raise ValueError("This ref has no owning window. Refresh it with gui_find in a window.")
    elif name and not wid:
        foreground = desktop.foreground_window()
        if not foreground:
            raise ValueError("Use window_id for a UIA name without a foreground window.")
        wid = f"w-{foreground}"
    if wid:
        _ensure_foreground(wid)
    if x is None:
        anchor = _hover_anchor(wid, query, ref, name, index, lang, region, monitor_index)
        if anchor is None:
            raise ValueError("No visible live bounds for this anchor. Refresh the ref or use query.")
        x, y = anchor
    x, y = int(round(x)), int(round(y))
    monitor = vision_tools.monitor_at_point(x, y)
    band = _hover_band(wid, x, y, monitor, band_region, row_height)
    bx, by, bw, bh = band
    before = vision_tools.capture_region_pil(*band)
    _hover_move(wid, x, y, wait_ms)
    after = vision_tools.capture_region_pil(*band)
    parts = []
    delta = vision_tools.hover_diff_bbox(before, after, x - bx, y - by, regions=parts)
    bbox = [bx + delta[0], by + delta[1], delta[2], delta[3]] if delta else None
    out = {"ok": True, "revealed": bool(bbox), "anchor_xy": [x, y],
           "diff_bbox": bbox, "band_region": band}
    if tooltip_wait_ms:
        try:
            # A merged bbox can span several buttons. Aim at the nearest
            # independent changed control, never the gap between two icons.
            icons = [(bx + l, by + t, w, h) for l, t, w, h in parts if max(w, h) <= 64]
            icon = min(icons, key=lambda b: abs(b[0] + b[2] // 2 - x), default=None)
            if icon:
                out["tooltip_xy"] = [icon[0] + icon[2] // 2, icon[1] + icon[3] // 2]
            out["tooltip_text"] = _hover_tooltip(wid, (x, y), icon, tooltip_wait_ms, lang)
        except (gui_overlay.UserCancelledError, gui_overlay.TargetChangedError, gui_overlay.DesktopBusyError):
            raise
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            out.update(tooltip_text="", tooltip_error=str(exc))
    gui_overlay.check_cancelled()
    if not bbox:
        return out, None
    # Reuse the exact post frame. A second screenshot may already show a different row.
    dx, dy, dw, dh = delta
    start = max(0, dx - 80)
    end = min(bw, dx + dw + 80)
    crop = after.crop((start, 0, end, bh))
    scale = min(float(zoom), 1920 / crop.width)
    view = crop.resize((max(1, round(scale * crop.width)), max(1, round(scale * crop.height))),
                       PILImage.Resampling.BICUBIC)
    image, ruler = gui_assist._draw_external_ruler(
        view, gui_assist._load_font(), bx + start, by, view.width / crop.width, view.height / bh,
        grid_lines=False)
    out.update(ruler=ruler, zoom_region=[bx + start, by, crop.width, bh])
    return out, Image(data=vision_tools.encode_jpeg(image, 91), format="jpeg").to_image_content()


@dataclass
class _Field:
    """Preserve the editable field across steps, even inside one top-level HWND."""
    window_id: str | None
    focus: tuple | None
    ref: str | None
    probe: Any
    count: int | None

    def check(self, *, edge=False):
        valid = True
        if not edge and self.ref:
            # UIA may describe multiple virtual fields within one window.
            # Confirm logical focus outside the input lock and recheck only
            # the native handles at the last down edge.
            if self.focus is None:
                self.focus = gui_assist._input_focus()
            if self.probe:
                status = self.probe()
                valid = bool(status and status.get("ok") and status.get("data", {}).get("ready"))
            else:
                valid = gui_assist._legacy_ref_focused(self.ref)
        if self.focus is not None:
            valid = valid and all(self.focus) and self.focus == gui_assist._input_focus()
        if not valid:
            error = gui_overlay.TargetChangedError()
            error.payload.update(partial_execution=True, delivery="unknown", field_changed=True)
            if self.count is not None:
                error.payload["issued_count"] = self.count
            raise error
        return True


class _DesktopSteps:
    """One foreground segment for adjacent input, never for an entire read loop."""

    def __init__(self, sid, task, keep, restore, wait_ms, *, suppress=False, hint=None):
        self.sid, self.task, self.keep = sid, task, keep
        self.restore, self.wait_ms = restore, wait_ms
        self.suppress = suppress or restore is False
        self.hint = hint
        self.op = None
        self.used = False
        self.started = None
        self.total_ms = 0.0
        self.segments = 0
        self.hud_seen = False
        self.notifications = {}
        self.reasons = []
        self.returned = None
        self.business_started = False
        self.receiver = _recipient_state(sid).get("input_recipient")
        self.resumed = False
        self.input_guard = self.field = None
        self.mode = gui_overlay.execution_mode(sid)

    def remember_field(self, result, window_id, ref, focus, entered, probe=None):
        if result.get("ok"):
            self.field = None if entered else _Field(window_id, focus, ref, probe, result.get("issued_count"))

    def note_receiver(self, expected_hwnd):
        identity = gui_overlay.foreground_identity()
        self.receiver = identity if expected_hwnd and identity[0] == expected_hwnd else (0, 0, 0)
        if self.input_guard is not None:
            self.input_guard = self.receiver

    def verify_receiver(self):
        if self.input_guard is not None and (
                not all(self.input_guard) or gui_overlay.foreground_identity() != self.input_guard):
            raise gui_overlay.TargetChangedError()

    def guard_input(self, reason, wid):
        action = reason.removeprefix("script:").removeprefix("batch:").removeprefix("gui_")
        if action not in ("press", "key_down", "mouse_down", "mouse_click", "mouse_move",
                          "hover_reveal", "input", "smart_input", "type_unicode", "drag", "scroll", "paste"):
            self.input_guard = None
            return
        if held := _held_recipient(self.sid, wid, allow_modal=action in ("press", "key_down")):
            self.input_guard = held
        elif wid:
            if self.resumed and self.receiver is not None and wid == f"w-{self.receiver[0]}":
                hwnd, pid, created = self.receiver
                if not pid or not created or desktop.window_pid(hwnd) != pid or desktop.get_process_create_time(pid) != created:
                    raise gui_overlay.TargetChangedError()
            self.input_guard = None
        elif action in ("press", "key_down") or self.resumed or self.receiver and all(self.receiver):
            self.input_guard = self.receiver or (0, 0, 0)
            self.verify_receiver()

    def begin(self, reason, wid=None, app=None, *, reserve=False):
        gui_overlay.check_cancelled()
        gui_overlay.task_book().check()
        if self.op is not None and not reserve and self.mode != gui_overlay.execution_mode(self.sid):
            if not win32_input.has_held_inputs(self.sid):
                self.mode = gui_overlay.execution_mode(self.sid)
                self.hud_seen = False
        if self.op is None:
            self.mode = gui_overlay.execution_mode(self.sid)
            hint = self.hint or _resolve_window_meta(wid, app)[2] or "桌面操作"
            op = gui_overlay.operation(
                reason, mutating=True, show_hud=True, task=self.task or None, app_hint=hint,
                suppress_focus_restore=self.suppress, keep_session=self.keep,
                session_id=self.sid, lease_wait_ms=gui_script_engine.remaining_lease_wait(self.wait_ms),
                foreground=not reserve,
            )
            try:
                op.__enter__()
            except gui_overlay.DesktopBusyError as exc:
                if self.segments or self.business_started:
                    exc.payload.update(do_not_retry=True, retryable=False, partial_execution=True,
                                       message="Earlier steps ran. Check the result and resume only unsent work.")
                raise
            self.op = op
            self.returned = None
            self.used = True
        gui_script_engine.check_dispatch_deadline()
        if not reserve and self.started is None:
            gui_overlay.begin_foreground(self.sid)
            self.started = time.monotonic()
            self.resumed = bool(self.segments or self.receiver is not None)
            if not self.resumed:
                self.receiver = gui_overlay.foreground_identity()
            self.segments += 1
            if len(self.reasons) < 4:
                self.reasons.append(reason if re.fullmatch(r"(?:batch:|script:|gui_)?[a-z_]{1,28}", reason or "")
                                    else "input")
        if not reserve:
            self.guard_input(reason, wid)
        if wid:
            gui_overlay.register_task_window(wid, session_id=self.sid)

    def pause(self, name="", ms=None):
        # Keep a short inter-key delay in the same physical sequence.
        if (self.op is None or self.keep or win32_input.has_held_inputs(self.sid)
                or (name in ("wait", "sleep") and type(ms) in (int, float) and 0 <= ms < 150)):
            return
        self.close()
        self.input_guard = None
        result = _return_desktop(self.sid, self.restore)
        if result is not None:
            self.returned = result

    def close(self):
        if self.op is not None:
            op, self.op = self.op, None
            if self.started is not None:
                self.hud_seen |= self.mode == "foreground" and _presentation_seen(self.sid)
                self.total_ms += (time.monotonic() - self.started) * 1000
                self.started = None
            op.__exit__(None, None, None)

    def report(self):
        presentation = "visible" if self.hud_seen else "unconfirmed"
        if not self.segments and self.notifications:
            presentation = next(iter(self.notifications)) if len(self.notifications) == 1 else "partial"
        return {"mode": self.mode, "path": "foreground" if self.segments else "background",
                "foreground_segments": self.segments, "foreground_ms": round(self.total_ms, 1),
                "reasons": self.reasons, "held_explicitly": bool(self.keep),
                **({"notifications": dict(self.notifications)} if self.notifications else {}),
                **({"presentation": presentation}
                   if self.mode == "foreground" else {})}


def _can_finish_task(sid, payload):
    # Stop new business operations on a target mismatch, but still honour an
    # explicitly requested handoff and release any keys owned before this call.
    return (not gui_overlay.is_cancelled() and gui_overlay.task_book().valid_call(sid)
            and (not payload or (payload.get("do_not_retry") and not payload.get("user_interrupted")
                                 and not payload.get("desktop_busy"))))


def _finish_work(sid, task, end, restore_focus, handoff_mode, *, partial):
    """Preserve the caller's step receipts even if a peer ends this task first."""
    try:
        if not end:
            return gui_overlay.suspend_task(task=task, handoff_mode=handoff_mode, session_id=sid)
        _best_effort_release_browser_wake()
        settle = 250 if gui_overlay.status(session_id=sid).get("hud_enabled") else 0
        return gui_overlay.end_task(restore_focus=restore_focus, settle_ms=settle, session_id=sid)
    except task_scope.Expired:
        return _task_stopped(partial=partial)


def _batch_uses_desktop(act, step, clipboard, system):
    if act in ("wait", "get", "find", "extract_text", "screenshot", "ocr_click", "wait_ocr_click"):
        return False
    if act in ("ocr_find", "find_image"):
        return bool(step.get("click"))
    if act == "inspect_point":
        # $prev and point aliases are resolved later. The actual guarded
        # call validates both axes before it can start a pointer move.
        return False
    if act in clipboard or act == "clipboard":
        sub = clipboard[act] if act in clipboard else _take_sub_action(dict(step), "clipboard_action")
        return sub is not None and sub not in (
            "get", "get_text", "get_image", "get_html", "get_rtf")
    if act in system or act == "system":
        sub = act if act != "system" else _take_sub_action(dict(step), "system_action")
        return sub is not None and sub not in (
            "list_notifications", "get_volume", "get_brightness", "list_processes", "list_monitors",
            "explorer_windows")
    return True


@mcp.tool(annotations=WRITE, structured_output=False)
@_invalidates_perception()
def gui_batch(
    steps: list[dict[str, Any]],
    task: Annotated[
        str,
        Field(description="Short HUD title describing the goal (2–8 words)."),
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
        Field(description="True restores immediately, false stays, null uses preferences."),
    ] = None,
    keep_session: Annotated[
        bool,
        Field(description="Hold desktop control across intermediate turns only."),
    ] = False,
    suspend_task: Annotated[
        bool,
        Field(description="Yield control during external waits or user handoff."),
    ] = False,
    handoff_mode: Annotated[
        HandoffMode,
        Field(description="Use user_assist for human input or external for app waits."),
    ] = "external",
    end_task: Annotated[
        bool,
        Field(description="Final turn, release control and return focus."),
    ] = False,
    session_id: Annotated[
        str | None,
        Field(description="Reuse across turns to isolate control and focus."),
    ] = None,
    lease_wait_ms: Annotated[
        int | None,
        Field(description="Queue timeout for desktop control."),
    ] = None,
) -> list:
    """Run 1–25 ordered steps. Use flat objects with action and the corresponding tool arguments.
    Example steps [{"action":"find","window_id":"w-123","native_id":"memo"},{"action":"get","ref":"$prev","property":"value"}].
    Use real IDs. Repeat the window_id or use "$last" after launch. "$prev" uses the last result's ref
    or point. Coordinate expressions include "$prev.x + 80". Use "$prev" only after a successful lookup.
    For optional steps set on_error="continue". Inspect results and ignored_errors. User cancellation overrides on_error.

    Actions include launch/focus/move/close and other window actions, find, get, click, check, select,
    expand, collapse, clear, hover, smart_input, press, mouse_click, scroll, drag, wait, extract_text,
    screenshot, inspect_point, find_image, ocr_find and flat system actions or clipboard_get, clipboard_set_text.
    For control actions use ref or a locator (window_id with name, role or native_id, optional match_index).
    smart_input with x,y clicks first. Omit x,y after a click.
    ocr_click and wait_ocr_click use query and optional offset_x/offset_y. hover_reveal takes one
    query, name, ref or anchor_xy and returns changes without clicking.
    handle_file_dialog takes file_path or file_paths, window_id (parent or dialog) and optional confirm=false.
    Set screenshot_after=true to capture the target. Use gui_script for branching, Office or browser workflows."""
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
                task=(task or gui_overlay.current_task(session_id=sid, include_app=False)),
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
    halted: dict[str, Any] | None = None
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
        "explorer_windows",
    }

    # Back up only when a step actually pastes. SetValue-only paths (including
    # auto-locators and $prev) never read, write or restore the clipboard.
    merge_clipboard = sum(
        1 for s in steps if isinstance(s, dict)
        and str(s.get("action") or "").strip().lower() in ("smart_input", "input")
        and str(s.get("mode", "auto")).strip().lower() in ("auto", "paste")
        and s.get("restore_clipboard", restore_clipboard)
    ) >= 2
    paste_buffer = gui_assist.PasteBuffer() if merge_clipboard else None
    batch_clip_restored = None
    user_mutated_clipboard = False

    def finish_pastes():
        nonlocal batch_clip_restored, all_ok, halted
        if paste_buffer is None or not paste_buffer.owner:
            return
        try:
            paste_buffer.close()
            batch_clip_restored = paste_buffer.restored
        except Exception as exc:
            batch_clip_restored = False
            all_ok = False
            halted = {**(halted or {}), "do_not_retry": True, "error_code": "CLIPBOARD_RESTORE_FAILED",
                      "clipboard_restore_error": type(exc).__name__,
                      "message": "Input may be complete. Clipboard restoration failed."}

    last_window_id: str | None = None
    last_interacted_window_id: str | None = None
    prev_xy: tuple[int, int] | None = None
    prev_ref: str | None = None
    prev_window_id: str | None = None
    ignored_errors = 0
    baseline_titles: dict[str, str] = {}
    baseline_top_ids: set[str] = set()
    dialog_wait_failed = False
    launch_pending = False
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
    segments = _DesktopSteps(sid, str(task or "").strip(), keep_session, restore_focus,
                             lease_wait_ms, suppress=suppress_batch_restore, hint=batch_app_hint)
    previous_segments = getattr(_AUDIT_CTX, "segments", None)
    prev_escalate = getattr(_AUDIT_CTX, "on_escalate_mutating", None)
    _AUDIT_CTX.segments = segments
    _AUDIT_CTX.on_escalate_mutating = segments.begin

    with _NO_LOCK:
        _AUDIT_CTX.depth = prev_audit_depth + 1
        _AUDIT_CTX.session_id = sid
        prev_keys = getattr(_AUDIT_CTX, "key_scope", None)
        _AUDIT_CTX.key_scope = key_scope = object()
        try:
            gui_overlay.check_cancelled()
            if keep_session:
                segments.begin("batch:keep_session", reserve=True)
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

            # Capture against resolved targets, not a full monitor for "$last".
            # Newly launched windows and dialogs only exist after their step.
            baseline_frames = {}
            dynamic_waits = {}

            def save_baseline(spec, wid):
                key = _visual_key(spec, wid)
                if key not in baseline_frames:
                    try:
                        w_key, region_key, monitor = key
                        rect = _resolve_capture_rect(window_id=w_key, screen=w_key is None,
                                                     region=region_key, monitor_index=monitor)
                        baseline_frames[key] = vision_tools.capture_region_pil(*rect)
                    except gui_overlay.UserCancelledError:
                        raise
                    except Exception:
                        pass

            known_wid = None
            producer = None
            for index, spec in enumerate(steps):
                if not isinstance(spec, dict):
                    continue
                action = str(spec.get("action") or "").strip().lower()
                target = spec.get("window_id") or spec.get("paste_window_id")
                if isinstance(target, str) and target.startswith("w-"):
                    known_wid, producer = target, None
                if action == "wait" and spec.get("visual_changed"):
                    if producer is not None and not spec.get("screen") and not spec.get("region"):
                        dynamic_waits.setdefault(producer, []).append(spec)
                    else:
                        save_baseline(spec, known_wid)
                if (action == "launch" or (action == "wait" and spec.get("dialog_appear"))
                        or (action == "window_action" and _is_window_launch(spec))):
                    known_wid, producer = None, index

            for idx, raw_step in enumerate(steps):
                gui_overlay.check_cancelled()
                gui_overlay.task_book().check()
                if not isinstance(raw_step, dict) or not raw_step.get("action"):
                    err = "Each batch step must be an object with an 'action' field."
                    results.append({"index": idx, "action": None, "ok": False, "error": err})
                    all_ok = False
                    if stop_on_error:
                        break
                    continue

                step = dict(raw_step)
                act = str(step.pop("action")).strip().lower()
                launching = act == "launch" or (act == "window_action" and _is_window_launch(step))
                if launching:
                    launch_pending = True
                    last_window_id = last_interacted_window_id = prev_xy = prev_ref = prev_window_id = None
                if act == "wait" and step.get("dialog_appear"):
                    dialog_wait_failed = True
                if act not in ("smart_input", "input") or not step.get("restore_clipboard", restore_clipboard):
                    finish_pastes()
                    if halted:
                        break
                raw_delay = step.pop("delay_ms", 0)
                delay_ms = 0
                raw_on_error = step.pop("on_error", None)
                abort_release = win32_input.capture_release(sid, act, step)
                if abort_release:
                    gui_overlay.task_book().check()
                # A different target invalidates a stale ref even on an ignored failure. An
                # unresolved ref="$prev" must not consume a valid OCR-only coordinate.
                lookup = (act in ("find", "get", "ocr_find", "ocr_click", "wait_ocr_click", "find_image",
                                  "hover_reveal", "scroll", "drag", *_BATCH_MOUSE_ACTIONS, "inspect_point")
                          or (act in _BATCH_INPUT_ACTIONS and any(k in step for k in ("x", "y", "at", "xy")))
                          or (act in _BATCH_INPUT_ACTIONS and "ref" in step)
                          or (act in _BATCH_REF_ACTIONS and "ref" in step
                              and (step["ref"] != "$prev" or prev_ref is not None))
                          or _has_batch_locator(step, act)
                          or (act == "wait" and (step.get("element_appear") or step.get("element_gone")
                              or any(step.get(k) is not None for k in
                                     ("ocr_appear", "ocr_gone", "text", "name", "role", "native_id", "value",
                                      "description", "state")))))
                step_on_error: str | None = None
                if raw_on_error is not None:
                    step_on_error = str(raw_on_error).strip().lower()
                    if step_on_error not in ("stop", "continue", "ignore"):
                        if lookup:
                            prev_xy, prev_ref = None, None
                        err = f"Invalid step on_error={raw_on_error!r}; expected 'stop', 'continue', or 'ignore'."
                        results.append({"index": idx, "action": act, "ok": False, "error": err})
                        all_ok = False
                        if abort_release:
                            halted = abort_release()
                            break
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
                    elif act == "window_action" and not _is_window_launch(step):
                        step["window_id"] = last_window_id
                    elif ((act == "find" and any(step.get(k) for k in _BATCH_LOCATOR_KEYS))
                          or _has_batch_locator(step, act)):
                        step["window_id"] = last_window_id
                    elif act == "scroll" and not any(k in step for k in ("window_id", "ref", "x", "y", "at", "xy")):
                        step["window_id"] = last_window_id
                    elif act == "wait" and (step.get("title_changed") or step.get("title_contains") or step.get("dialog_appear") or step.get("element_appear") or step.get("element_gone") or step.get("ocr_appear") or step.get("ocr_gone") or step.get("visual_changed") or step.get("visual_stable")):
                        step["window_id"] = last_window_id

                try:
                    clipboard_step = act in CLIPBOARD_FLAT or act == "clipboard"
                    step_wid = step.get("paste_window_id") if clipboard_step else step.get("window_id")
                    if _batch_uses_desktop(act, step, CLIPBOARD_FLAT, SYSTEM_FLAT):
                        releasing = step.get("action") == "up" and act in ("press", "mouse_click")
                        segments.begin("batch:" + ("release" if releasing else act), step_wid, step.get("app"))
                    else:
                        segments.pause(act, step.get("ms"))
                    explicit_window = isinstance(step_wid, str) and step_wid.startswith("w-")
                    if not launching and not launch_pending and explicit_window:
                        last_window_id = step_wid
                        if segments.op is not None:
                            gui_overlay.register_task_window(step_wid, session_id=sid)
                    located = None
                    used_prev = False

                    def _lazy_ref_xy(ref_id: str) -> tuple[int, int] | None:
                        nonlocal prev_window_id
                        try:
                            owner = last_window_id
                            if act in ("drag", *_BATCH_MOUSE_ACTIONS):
                                _, owner = _resolve_root(ref_id, prev_window_id)
                                if owner and last_window_id and owner != last_window_id:
                                    return None
                                prev_window_id = owner
                            elif act in _BATCH_INPUT_ACTIONS:
                                _resolve_root(ref_id, owner)
                            b_res = gui_get(ref=ref_id, property="bounds", window_id=owner)
                            if isinstance(b_res, dict) and b_res.get("ok"):
                                if act in ("drag", *_BATCH_MOUSE_ACTIONS):
                                    data = b_res.get("data") or {}
                                    if (b_res.get("ref_auto_refreshed") or data.get("ref") not in (ref_id, "@" + ref_id)
                                            or data.get("property") != "bounds" or data.get("live") is False):
                                        return None
                                return _extract_xy_from_mapping(b_res.get("data"))
                        except gui_overlay.UserCancelledError:
                            raise
                        except Exception:
                            return None
                        return None

                    try:
                        if type(raw_delay) is not int:
                            raise ValueError("delay_ms must be an integer.")
                        delay_ms = max(0, min(5000, raw_delay))
                        if act == "scroll" and any(raw_step.get(k, 0) is None for k in ("window_id", "ref", "x", "y")):
                            raise ValueError("Omit unused scroll targets instead of passing null.")
                        if clipboard_step:
                            gui_script_engine.check_paste_args(step)
                        if act == "ocr_find" and step.get("click") and step.get("window_id", 0) is None:
                            raise ValueError("Omit window_id for screen OCR.")
                        if "paste_window_id" in step and not clipboard_step:
                            raise ValueError("paste_window_id applies to clipboard operations only.")
                        if launch_pending and not launching:
                            independent = (
                                act in SYSTEM_FLAT or act in {"system", "key_up", "mouse_up"}
                                or clipboard_step
                                or (act == "wait" and step.keys() <= {"ms", "timeout_ms", "poll_ms"})
                                or (act in {"wait", "find", "get"} and step.get("app"))
                                or (step.get("screen") is True and act in {
                                    "screenshot", "wait", "ocr_click", "wait_ocr_click", "ocr_find", "find_image"})
                            )
                            if (not explicit_window and not independent) or "$last" in (step.get("window_id"), step.get("paste_window_id")):
                                raise ValueError("Launch returned no verified window. Pass an explicit window_id.")
                        if act == "interact":
                            interact_action = _pop_sub_action(
                                step, "interact_action", "hover|select|expand|collapse|scroll_to|clear")
                        if (act == "clear" or (act == "interact" and interact_action == "clear")
                                or (act in _BATCH_INPUT_ACTIONS and step.get("text") == "")):
                            if any(step.get(k) is not None for k in ("x", "y", "at", "xy", "offset_x", "offset_y", "value")):
                                raise ValueError("Clear requires a ref or a locator, without coordinates or value.")
                        if act in _BATCH_INPUT_ACTIONS:
                            # Validate target conflicts before an inline find or lazy $prev bounds read.
                            mode = "unicode_type" if act == "type_unicode" else _input_mode(step.get("mode", "auto"))
                            if sum(k in step for k in ("at", "xy")) + int("x" in step or "y" in step) > 1:
                                raise ValueError("Choose one input point: at, xy or x/y.")
                            target = dict(step)
                            _resolve_batch_prev_refs(target, act, (0, 0), prev_ref)
                            _input_by_point(mode, target.get("ref"), target.get("x"), target.get("y"),
                                            target.get("allow_paste", False), locator=_has_batch_locator(step, act))
                        used_prev, prev_xy = _resolve_batch_prev_refs(
                            step, act, prev_xy, prev_ref, resolve_ref_xy=_lazy_ref_xy
                        )
                        if act in ("drag", *_BATCH_MOUSE_ACTIONS) and used_prev and prev_ref:
                            _, prev_window_id = _resolve_root(prev_ref, prev_window_id)
                        if act in ("drag", *_BATCH_MOUSE_ACTIONS) and used_prev and prev_window_id:
                            if last_window_id and last_window_id != prev_window_id:
                                raise ValueError("Previous coordinates belong to a different window.")
                            step.setdefault("window_id", prev_window_id)
                        elif (used_prev and prev_window_id and "x" in step and "y" in step
                              and act in ("scroll", "hover_reveal", *_BATCH_INPUT_ACTIONS)):
                            # A point lives in the sampled window, even if an earlier step used another one.
                            if step.get("window_id", prev_window_id) != prev_window_id or step.get("screen"):
                                raise ValueError("Previous coordinates belong to a different window.")
                            step["window_id"] = prev_window_id
                        elif act == "scroll" and last_window_id and ("at" in raw_step or "xy" in raw_step):
                            # Literal shorthand still inherits the last window if no observation supplied one.
                            step.setdefault("window_id", last_window_id)
                    finally:
                        # A new lookup replaces the old target, even on an empty result,
                        # an OCR-only hit, or a lookup failure with on_error=continue.
                        if lookup:
                            prev_xy, prev_ref = None, None
                    if act == "click":
                        located = _resolve_batch_locator(step)
                        res = gui_click(**step)
                    elif act == "check":
                        located = _resolve_batch_locator(step)
                        res = gui_check(**step)
                    elif act == "interact":
                        located = _resolve_batch_locator(step)
                        res = gui_interact(action=interact_action, **step)
                    elif act in ("hover", "select", "expand", "collapse", "scroll_to", "clear"):
                        located = _resolve_batch_locator(step)
                        res = gui_interact(action=act, **step)
                    elif act in ("smart_input", "input"):
                        located = _resolve_batch_locator(step, is_input=True)
                        step_restore = step.pop("restore_clipboard", restore_clipboard)
                        with _guard_recipient("gui_smart_input", step, sid, step.get("window_id")), \
                                gui_assist.paste_batch(paste_buffer):
                            res = _gui_smart_input_impl(
                                **step, restore_clipboard=step_restore,
                                _paste_delay_ms=80 if merge_clipboard else None,
                            )
                        if not step_restore and isinstance(res, dict) and res.get("clipboard_touched"):
                            user_mutated_clipboard = True
                    elif act == "type_unicode":
                        located = _resolve_batch_locator(step, is_input=True)
                        step.pop("mode", None)
                        with _guard_recipient("gui_smart_input", step, sid, step.get("window_id")):
                            res = _gui_smart_input_impl(mode="unicode_type", **step)
                    elif act in ("press", "key_down", "key_up") and step.get("window_id", 0) is None:
                        raise ValueError("Omit window_id instead of passing null.")
                    elif act == "press":
                        key_low = str(step.get("key") or "").strip().lower()
                        if key_low in ("ctrl+c", "ctrl+x", "ctrl+insert"):
                            user_mutated_clipboard = True
                        res = gui_press(**step)
                    elif act == "key_down":
                        res = gui_press(action="down", **step)
                    elif act == "key_up":
                        res = gui_press(action="up", **step)
                    elif act in _BATCH_MOUSE_ACTIONS:
                        _check_mouse_args(step)
                        if act == "mouse_up" and "x" not in step and "y" not in step:
                            step["x"], step["y"] = win32_input.get_cursor_pos()
                        if act != "mouse_click":
                            step["action"] = act[6:]
                        res = gui_mouse_click(**step)
                        if act in ("mouse_click", "mouse_down") and isinstance(res, dict) and res.get("ok"):
                            pt_wid = res.get("activated_window_id") or step.get("window_id")
                            if not pt_wid and step.get("x") is not None and step.get("y") is not None:
                                pt_wid = desktop.top_window_id_at_point(
                                    int(step["x"]), int(step["y"]), exclude_hwnds=gui_overlay.own_overlay_hwnds()
                                )
                            if isinstance(pt_wid, str) and pt_wid.startswith("w-"):
                                last_interacted_window_id = pt_wid
                                gui_overlay.register_task_window(pt_wid)
                    elif act in ("ocr_click", "wait_ocr_click"):
                        q_ocr = str(step.get("query") or step.get("text") or "").strip()
                        if not q_ocr:
                            raise ValueError(f"{act} requires a non-empty 'query' string.")
                        _check_mouse_args(step)
                        use_scr_ocr = step.get("screen", False)
                        if (type(use_scr_ocr) is not bool or ("window_id" in step and
                                (not step["window_id"] or use_scr_ocr))):
                            raise ValueError("Choose a window or screen for OCR clicks.")
                        if any(type(step.get(k, 0)) is not int for k in ("index", "monitor_index", "offset_x", "offset_y")):
                            raise ValueError("Use integer OCR indices and offsets.")
                        ocr_wid = None if use_scr_ocr else (step.get("window_id") or (None if step.get("region") else last_window_id))
                        if ocr_wid is None:
                            use_scr_ocr = True
                        else:
                            step["window_id"] = ocr_wid
                        ocr_lang = step.get("lang", "both")
                        ocr_reg = step.get("region")
                        ocr_mon = step.get("monitor_index", 0)
                        ocr_idx = step.get("index", 0)
                        default_tmo = 10000 if act == "wait_ocr_click" else 0
                        ocr_tmo = int(step.get("timeout_ms", default_tmo) or 0)
                        ocr_btn = step.get("button", "left")
                        ocr_cnt = step.get("count", 1)
                        ocr_mods = step.get("modifiers")
                        off_x = step.get("offset_x", 0)
                        off_y = step.get("offset_y", 0)
                        ocr_ens = step.get("ensure_active", True)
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
                                    res = _with_click({
                                        "ok": True,
                                        "query": q_ocr,
                                        "match": chosen_m,
                                        "match_count": len(ocr_matches),
                                        "clicked_xy": [cx, cy],
                                        "wait_elapsed_ms": wait_ms_taken,
                                    }, click_res)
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
                                    res = _with_click({
                                        "ok": True,
                                        "query": q_ocr,
                                        "match": chosen_m,
                                        "match_count": len(ocr_matches),
                                        "clicked_xy": [cx, cy],
                                    }, click_res)
                    elif act == "scroll":
                        res = gui_scroll(**step)
                    elif act == "drag":
                        res = gui_drag(**step)
                    elif act == "wait":
                        if ("window_id" in raw_step and not raw_step["window_id"]
                                and step.get("ms") is None and not any(
                                    step.get(k) for k in ("ocr_appear", "ocr_gone", "visual_changed", "visual_stable"))):
                            raise ValueError("Pass a window_id or omit the field.")
                        wid_for_wait = None if step.get("screen") else (step.get("window_id") or last_window_id)
                        if step.get("title_changed") and not step.get("window_id") and wid_for_wait:
                            step["window_id"] = wid_for_wait
                        fkey = _visual_key(step, wid_for_wait)
                        res = _gui_wait_impl(
                            **step,
                            _baseline_title=baseline_titles.get(wid_for_wait) if wid_for_wait else None,
                            _baseline_window_ids=baseline_top_ids,
                            _baseline_frame=baseline_frames.get(fkey),
                        )
                        if res.get("ok") and res.get("condition") == "title_changed" and res.get("window_id"):
                            baseline_titles[res["window_id"]] = res.get("title") or ""
                        if res.get("ok") and res.get("condition") == "dialog_appear" and res.get("window_id"):
                            dialog_wait_failed = False
                            baseline_top_ids.add(res["window_id"])
                            last_window_id = res["window_id"]
                    elif act == "handle_file_dialog":
                        if dialog_wait_failed and raw_step.get("window_id") in (None, "$last"):
                            raise ValueError("The dialog wait failed. Specify a valid target window_id.")
                        if step.get("window_id") is None and last_window_id:
                            step["window_id"] = last_window_id
                        elif "window_id" in step and step["window_id"] is None:
                            raise ValueError("Pass the owner or dialog window_id, or omit the field.")
                        res = _handle_file_dialog_impl(**step)
                    elif act == "window_action":
                        sub = _pop_sub_action(
                            step,
                            "window_action",
                            "focus|restore|minimize|maximize|move|resize|launch|close|snap_left|snap_right|center|move_to_monitor|set_topmost",
                        )
                        res = gui_window_action(action=sub, **step)

                    elif act in (
                        "focus", "restore", "minimize", "maximize", "move", "resize", "launch", "close",
                        "snap_left", "snap_right", "center", "move_to_monitor", "set_topmost",
                    ):
                        res = gui_window_action(action=act, **step)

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
                            "open_surface|list_notifications|dismiss_notification|dismiss_all_notifications|notification_action|get_volume|set_volume|get_brightness|set_brightness|switch_desktop|keep_awake|list_processes|list_monitors|explorer_windows",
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
                    elif act == "hover_reveal":
                        if not step.get("ref") and "window_id" not in step and not step.get("screen") and last_window_id:
                            step["window_id"] = last_window_id
                        res, detail = _hover_reveal(**step)
                        if detail is not None:
                            res["image_index"] = len(captured_images)
                            captured_images.append(detail)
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
                    # After an unresolved launch, require each dependent step to specify its window.
                    if launching and step_ok and isinstance(res, dict) and res.get("window_id"):
                        last_window_id = res["window_id"]
                        launch_pending = False
                        baseline_titles[last_window_id] = desktop.window_title(last_window_id)
                        gui_overlay.set_app_hint(app_name=res.get("app") or step.get("app"), window_title=baseline_titles[last_window_id])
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
                    if abort_release and not step_ok:
                        results.append(entry)
                        all_ok = False
                        halted = abort_release()
                        if res.get("do_not_retry") and halted["error_code"] != "ACTION_UNCERTAIN":
                            halted.update(res)
                        break
                    if isinstance(res, dict) and res.get("do_not_retry"):
                        results.append(entry)
                        all_ok = False
                        halted = res
                        break
                    if step_ok:
                        for spec in dynamic_waits.get(idx, ()):
                            if not launch_pending or spec.get("screen"):
                                save_baseline(spec, last_window_id)
                        new_xy, new_ref = _extract_batch_prev_state(act, step, res, located)
                        if new_xy is not None or new_ref is not None:
                            # Screen lookups supersede any earlier window-scoped observation.
                            result_wid = res.get("window_id") if isinstance(res, dict) else None
                            if act == "inspect_point" and isinstance(res.get("window"), dict):
                                result_wid = res["window"].get("window_id")
                            prev_window_id = None if step.get("screen") else result_wid or step.get("window_id")
                        if new_xy is not None:
                            prev_xy, prev_ref = new_xy, new_ref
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
                except (gui_overlay.UserCancelledError, gui_overlay.TargetChangedError,
                        gui_overlay.DesktopBusyError, task_scope.Expired):
                    raise
                except Exception as exc:
                    err_entry: dict[str, Any] = {"index": idx, "action": act, "ok": False, "error": str(exc)}
                    if act == "focus" or (act == "window_action" and _window_subaction(raw_step) == "focus"):
                        results.append(err_entry)
                        raise gui_overlay.TargetChangedError() from exc
                    if abort_release:
                        results.append(err_entry)
                        all_ok = False
                        halted = abort_release()
                        break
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
                    if delay_ms >= 150:
                        finish_pastes()
                        if halted:
                            break
                    segments.pause("wait", delay_ms)
                    gui_overlay.interruptible_sleep(delay_ms / 1000.0)

            if not cancelled_payload and not halted:
                gui_overlay.task_book().check()
            # Capture trailing screenshot WHILE this session still holds the Desktop Lease!
            if screenshot_after and cancelled_payload is None and halted is None:
                finish_pastes()
                gui_overlay.check_cancelled()
                try:
                    if launch_pending and screenshot_scope != "screen" and not screenshot_window_id:
                        raise ValueError("Launch returned no verified window for the screenshot.")
                    receiver = segments.receiver if segments.segments else None
                    if screenshot_scope == "screen":
                        if receiver and all(receiver) and gui_overlay.foreground_identity() != receiver:
                            raise gui_overlay.TargetChangedError()
                        shot_wid = None
                    else:
                        shot_wid = screenshot_window_id or last_window_id or last_interacted_window_id
                        if not shot_wid and receiver is not None:
                            hwnd, pid, created = receiver
                            if not all(receiver) or (gui_overlay.foreground_identity() != receiver and
                                    (desktop.window_pid(hwnd) != pid or desktop.get_process_create_time(pid) != created)):
                                raise gui_overlay.TargetChangedError()
                            shot_wid = f"w-{hwnd}"
                        if shot_wid is None and screenshot_scope == "window":
                            fg_h = desktop.normalize_top_level_hwnd(desktop.foreground_window())
                            if fg_h and not desktop.is_shell_or_transient_hwnd(fg_h, exclude_hwnds=gui_overlay.own_overlay_hwnds()):
                                shot_wid = f"w-{fg_h}"
                            else:
                                raise gui_overlay.TargetChangedError()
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
                except gui_overlay.TargetChangedError:
                    screenshot_after_meta = {"ok": False, "error_code": "TARGET_CHANGED",
                                             "error": "Screenshot skipped because the target changed."}
                except Exception as exc:
                    screenshot_after_meta = {"ok": False, "error": str(exc)}
        except task_scope.Expired:
            all_ok = False
            cancelled_payload = _task_stopped(partial=bool(results))
        except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError, gui_overlay.TargetChangedError) as exc:
            all_ok = False
            cancelled_payload = dict(exc.payload)
        finally:
            _AUDIT_CTX.depth = prev_audit_depth
            _AUDIT_CTX.session_id = prev_audit_sid
            finish_pastes()
            _AUDIT_CTX.key_scope = prev_keys
            finish_keys = not all_ok or ignored_errors or end_task or suspend_task or sys.exc_info()[0]
            lease_acquired = segments.used
            if lease_acquired and (finish_keys or not keep_session):
                if not win32_input.release_key_scope(key_scope, buttons_only=not finish_keys):
                    all_ok = False
                    halted = {"ok": False, "error_code": "ACTION_UNCERTAIN", "do_not_retry": True,
                              "error": "Input release not confirmed."}
            _AUDIT_CTX.segments = previous_segments
            _AUDIT_CTX.on_escalate_mutating = prev_escalate
            if not end_task and not suspend_task:
                segments.pause()
            segments.close()
            if segments.returned is not None:
                focus_restored_immediate, focus_restore_reason = segments.returned

        if cancelled_payload is None:
            cancelled_payload = gui_overlay.cancellation_payload()
        if not gui_overlay.task_book().valid_call(sid):
            all_ok = False
            cancelled_payload = cancelled_payload or _task_stopped(partial=bool(results))
        can_finish = _can_finish_task(sid, cancelled_payload)
        handoff = None
        if end_task and can_finish:
            end_res = _finish_work(sid, task, True, restore_focus, handoff_mode, partial=bool(results))
            handoff = end_res
            session_ended_flag = bool(end_res.get("ok"))
            focus_restored_immediate = bool(end_res.get("focus_restored"))
            focus_restore_reason = end_res.get("focus_restore_reason")
            restored_window_id = end_res.get("restored_window_id")
        elif suspend_task and can_finish:
            susp_res = _finish_work(sid, task, False, restore_focus, handoff_mode, partial=bool(results))
            handoff = susp_res
            task_suspended_flag = bool(susp_res.get("task_suspended"))
        elif lease_acquired and restore_focus is True and cancelled_payload is None and segments.returned is None:
            focus_restored_immediate = gui_overlay.restore_origin_focus_now(session_id=sid)
        elif lease_acquired and restore_focus is False and cancelled_payload is None and segments.returned is None:
            gui_overlay.suppress_origin_focus_restore(session_id=sid)
        if handoff and not handoff.get("ok"):
            all_ok = False
            cancelled_payload = {**handoff, "do_not_retry": True, "retryable": False}
        if stopped := gui_overlay.cancellation_payload():
            all_ok = False
            cancelled_payload = {**(cancelled_payload or {}), **stopped}
            session_ended_flag = task_suspended_flag = None
            focus_restored_immediate = focus_restore_reason = restored_window_id = None

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    if prev_audit_depth == 0:
        end_wid = last_window_id or last_interacted_window_id or first_wid
        a_name, w_title, _ = _resolve_window_meta(end_wid, batch_app_name)
        err_code = (
            str(cancelled_payload.get("error_code"))
            if isinstance(cancelled_payload, dict) and cancelled_payload.get("error_code")
            else (None if all_ok else "BATCH_STEP_FAILED")
        )
        gui_audit.record_action(
            tool="gui_batch",
            session_id=sid,
            task=(task or gui_overlay.current_task(session_id=sid, include_app=False)),
            window_id=end_wid,
            window_title=w_title or batch_win_title,
            app_name=a_name or batch_app_name,
            summary=f"steps={len(steps)} completed={len(results)}",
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
        "execution": segments.report(),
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
    if halted or cancelled_payload:
        cancelled_payload = {**(halted or {}), **(cancelled_payload or {})}
        for k in (
            "error_code", "user_interrupted", "paused", "do_not_retry", "reason",
            "value_written", "partial_input_possible", "issued_count", "delivery", "enter_delivery", "field_changed", "clipboard_restore_error",
            "desktop_busy", "retryable", "partial_execution", "holder_session_id", "holder_task",
            "holder_active_ops", "holder_session_active", "holder_held_seconds",
            "waited_ms", "queue_length", "error", "message",
        ):
            if k in cancelled_payload:
                summary[k] = cancelled_payload[k]
    if paste_buffer is not None and paste_buffer.writes:
        summary["clipboard_merged"] = paste_buffer.merged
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
        "hover_reveal": _hover_reveal,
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
@_invalidates_perception()
def gui_script(
    code: Annotated[
        str,
        Field(description="Restricted Python. Return a JSON value. Empty only for inspect_vars or reset."),
    ],
    task: Annotated[
        str,
        Field(description="Short HUD title describing the goal (2–8 words)."),
    ],
    session_id: Annotated[
        str | None,
        Field(description="Reuse across turns to share variables and control."),
    ] = None,
    keep_session: Annotated[
        bool,
        Field(description="Hold desktop control across intermediate turns only."),
    ] = False,
    end_task: Annotated[
        bool,
        Field(description="Final turn, release control and return focus."),
    ] = False,
    timeout_s: Annotated[
        float,
        Field(description="Execution deadline in seconds (max 120)."),
    ] = 30.0,
    options: Annotated[
        dict[str, Any] | None,
        Field(
            description=(
                "Use options={\"restore_focus\": false} to skip focus return. Other keys are lease_wait_ms, "
                "max_actions (1–200), suspend_task, handoff_mode, inspect_vars or reset (empty code). "
                "Keep keep_session and end_task at the top level."
            )
        ),
    ] = None,
) -> list:
    """Run restricted Python for branching, loops or multi-step automation. End with a top-level return.
    Variables persist per session_id. Results support keys and attributes. Example:
    w = gui.windows(app="notepad")[0].id
    return gui.extract_text(w).text

    Desktop: gui.windows(), gui.launch(app).window_id, gui.focus(w), gui.close(w), gui.window_action(action,w,...).
    gui.snapshot(w,format="compact").tree, gui.find(w,...).matches, gui.find_one(w,...), gui.ocr_one(query,w).
    Check single results for None. UIA hits have .ref, OCR uses .x/.y. gui.get(elem,property="value").value.
    Use gui.click(elem), gui.check(elem,checked=True), gui.input(text,window_id=w,ref=elem.ref),
    gui.press(key,w), gui.mouse_click(x,y,w), gui.scroll(direction,window_id=w), gui.drag(x1,y1,x2,y2),
    gui.wait(window_id=w,element_appear=True,name=...), gui.sleep(seconds), gui.handle_file_dialog(file_path=...).
    Visual: gui.screenshot(w,...), gui.annotate(w,...), gui.hover_reveal(w,query=...), gui.inspect_point(x,y).
    Other: gui.clipboard_get(), gui.clipboard_set(text), gui.system(action,...), gui.set_task(text), gui.status(text).

    Browser: gui.cdp(action,tab_id=tid,...) takes gui_browser_cdp arguments, e.g. gui.cdp("extract_tables",tab_id=tid).
    Office: gui.office.excel_read(file_path=path,sheet="Q4").values is a 2D list.
    Use gui.office.word_read(...), gui.office.ppt_read(...) and equivalent Office action names.
    Allowed modules include re, json, math, time, datetime, collections and itertools. Direct file, OS and process access is blocked."""
    opts: dict[str, Any] = {}
    if options is not None:
        if not isinstance(options, dict):
            raise ValueError("`options` must be a dict/object when provided.")
        unknown_opts = set(options.keys()) - _GUI_SCRIPT_OPTION_KEYS
        if unknown_opts:
            raise ValueError(
                f"Unknown gui_script options key(s): {sorted(unknown_opts)}. "
                f"Allowed keys: {sorted(_GUI_SCRIPT_OPTION_KEYS)}. "
                "Pass keep_session, end_task and timeout_s as top-level arguments."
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
        elif inspect_vars:
            res = gui_script_engine.get_session_vars(sid)
        else:
            raise ValueError("Provide Python `code` to execute, or pass `options={'inspect_vars': True}` / `options={'reset': True}`.")
        if end_task or suspend_task:
            gui_overlay.check_cancelled()
            gui_overlay.task_book().check()
            if end_task:
                _best_effort_release_browser_wake()
                handoff = gui_overlay.end_task(restore_focus=restore_focus, session_id=sid)
                res["session_ended"] = bool(handoff.get("ok"))
            else:
                handoff = gui_overlay.suspend_task(task=raw_task, handoff_mode=handoff_mode, session_id=sid)
                res["task_suspended"] = bool(handoff.get("task_suspended"))
            if not handoff.get("ok"):
                res.update(handoff, do_not_retry=True, retryable=False)
        return [TextContent(type="text", text=json.dumps(res, ensure_ascii=False))]

    if gui_overlay.is_paused():
        try:
            gui_overlay.check_cancelled()
        except gui_overlay.UserCancelledError as exc:
            gui_audit.record_action(
                tool="gui_script",
                session_id=sid,
                task=(raw_task or gui_overlay.current_task(session_id=sid, include_app=False)),
                summary=f"code_len={len(code)} blocked",
                ok=False,
                error_code=str(exc.payload.get("error_code") or "USER_CANCELLED"),
                elapsed_ms=0.0,
            )
            return [TextContent(type="text", text=json.dumps(exc.payload, ensure_ascii=False))]

    # Record task title on the session without grabbing foreground Desktop Lease so calm background
    # pills and audit logs always show the user's goal even for pure background CDP/Office scripts.
    prev_audit_depth = getattr(_AUDIT_CTX, "depth", 0)
    prev_audit_sid = getattr(_AUDIT_CTX, "session_id", None)
    focus_restored_immediate: bool | None = None
    focus_restore_reason: str | None = None
    restored_window_id: str | None = None
    session_ended_flag: bool | None = None
    task_suspended_flag: bool | None = None

    segments = _DesktopSteps(sid, raw_task, keep_session, restore_focus, lease_wait_ms)
    previous_segments = getattr(_AUDIT_CTX, "segments", None)

    def _ensure_mutating_lease(label: str, wid: str | None, app_name: str | None) -> None:
        segments.begin(label, wid, app_name)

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
        _AUDIT_CTX.segments = segments
        prev_keys = getattr(_AUDIT_CTX, "key_scope", None)
        _AUDIT_CTX.key_scope = key_scope = object()
        exec_res = {}
        try:
            bindings = {**_build_script_bindings(), "before_read": segments.pause}
            if keep_session:
                bindings["reserve_session"] = lambda: segments.begin("script:keep_session", reserve=True)
            exec_res = gui_script_engine.execute_script(
                code=code,
                session_id=sid,
                bindings=bindings,
                reset=reset,
                timeout_s=timeout_s,
                max_actions=max_actions,
                on_before_mutating=_ensure_mutating_lease,
            )
            # Both counters are public attributes of the script facade.
            # Never interpolate an arbitrary script value into the audit record.
            for field in ("action_count", "mutating_count"):
                count = exec_res.get(field)
                if type(count) is not int or not 0 <= count <= max_actions:
                    exec_res[field] = 0
            exec_res["mutating_count"] += escalated_mutating_count
        except task_scope.Expired:
            stopped = _task_stopped(partial=segments.used)
            exec_res = {**stopped, "action_count": 0, "mutating_count": 0, "cancelled_payload": stopped}
        except (gui_overlay.UserCancelledError, gui_overlay.DesktopBusyError, gui_overlay.TargetChangedError) as exc:
            exec_res = {"ok": False, "action_count": 0, "mutating_count": 0,
                        "error": str(exc), "error_code": exc.payload.get("error_code"),
                        "cancelled_payload": dict(exc.payload)}
        finally:
            _AUDIT_CTX.depth = prev_audit_depth
            _AUDIT_CTX.session_id = prev_audit_sid
            _AUDIT_CTX.on_escalate_mutating = prev_escalate
            _AUDIT_CTX.key_scope = prev_keys
            _AUDIT_CTX.segments = previous_segments
            lease_acquired = segments.used
            finish_keys = not exec_res.get("ok") or end_task or suspend_task
            if (lease_acquired and (finish_keys or not keep_session)) or end_task or suspend_task:
                clean = win32_input.release_key_scope(key_scope, buttons_only=not finish_keys)
                if not clean and not exec_res.get("cancelled_payload"):
                    exec_res.update(ok=False, error_code="ACTION_UNCERTAIN", error="Input release not confirmed.",
                                    cancelled_payload={"error_code": "ACTION_UNCERTAIN", "do_not_retry": True})
            if not end_task and not suspend_task:
                segments.pause()
            segments.close()
            if segments.returned is not None:
                focus_restored_immediate, focus_restore_reason = segments.returned

        cancelled_payload = exec_res.get("cancelled_payload")
        if not cancelled_payload and not gui_overlay.task_book().valid_call(sid):
            cancelled_payload = _task_stopped(partial=bool(exec_res.get("action_count")))
            exec_res.update(**cancelled_payload, cancelled_payload=cancelled_payload)
        if _can_finish_task(sid, cancelled_payload):
            handoff = None
            partial = bool(exec_res.get("action_count"))
            if end_task:
                end_res = _finish_work(sid, task, True, restore_focus, handoff_mode, partial=partial)
                handoff = end_res
                session_ended_flag = bool(end_res.get("ok"))
                focus_restored_immediate = bool(end_res.get("focus_restored"))
                focus_restore_reason = end_res.get("focus_restore_reason")
                restored_window_id = end_res.get("restored_window_id")
            elif suspend_task:
                susp_res = _finish_work(sid, task, False, restore_focus, handoff_mode, partial=partial)
                handoff = susp_res
                task_suspended_flag = bool(susp_res.get("task_suspended"))
            elif lease_acquired and restore_focus is True and segments.returned is None:
                focus_restored_immediate = gui_overlay.restore_origin_focus_now(session_id=sid)
            elif lease_acquired and restore_focus is False and segments.returned is None:
                gui_overlay.suppress_origin_focus_restore(session_id=sid)
            if handoff and not handoff.get("ok"):
                cancelled_payload = {**handoff, "do_not_retry": True, "retryable": False}
                exec_res.update(ok=False, error_code=handoff.get("error_code"), error=handoff.get("error"),
                                cancelled_payload=cancelled_payload)
        if stopped := gui_overlay.cancellation_payload():
            exec_res.update(ok=False, error_code=stopped["error_code"], error=stopped["message"],
                            cancelled_payload={**(cancelled_payload or {}), **stopped})
            session_ended_flag = task_suspended_flag = None
            focus_restored_immediate = focus_restore_reason = restored_window_id = None

    if prev_audit_depth == 0:
        end_wid = exec_res.get("last_window_id")
        end_app = exec_res.get("last_app")
        a_name, w_title, _ = _resolve_window_meta(end_wid, end_app)
        audit_summary = (
            f"code_len={len(code)} actions={exec_res['action_count']} "
            f"mutating={exec_res['mutating_count']}"
        )
        gui_audit.record_action(
            tool="gui_script",
            session_id=sid,
            task=(task or gui_overlay.current_task(session_id=sid, include_app=False)),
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
        "action_count": exec_res["action_count"],
        "mutating_count": exec_res["mutating_count"],
        "execution": segments.report(),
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
            "value_written", "partial_input_possible", "issued_count", "delivery", "enter_delivery", "field_changed",
            "desktop_busy", "retryable", "partial_execution", "holder_session_id", "holder_task",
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
        "list_notifications", "get_volume", "get_brightness", "list_processes", "list_monitors", "explorer_windows",
    ),
)
def gui_system(
    action: SystemAction,
    surface: SystemSurface | None = None,
    app: str | None = None,
    text: str | None = None,
    index: Annotated[int, Field(strict=True)] | None = None,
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
    notification_id: Annotated[int, Field(strict=True)] | None = None,
    monitor_index: int | None = None,
    session_id: str | None = None,
) -> dict:
    """Windows shell, devices and processes. list_monitors returns physical bounds, work_area, DPI and scale.
    set_volume uses level (0–100) and/or mute. set_brightness uses level (0–100) and monitor_index.
    keep_awake(enabled=false) releases.
    explorer_windows lists tabs and selected paths. list_processes filters by name.
    dismiss_notification takes notification_id or index. Filter dismiss_all_notifications by app and text.
    notification_action needs action_name and 1-based index. Check expected_app and expected_title.
    Virtual desktop direction is left, right, new, close or overview."""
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
                    task=gui_overlay.current_task(session_id=cur_sid, include_app=False),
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
            if app or text:
                raise ValueError("Use index with expected_app/expected_title, or notification_id alone.")
            if notification_id is not None and (expected_app or expected_title):
                raise ValueError("Use an index with expected_app or expected_title, or notification_id alone.")
            if not expected_app and not expected_title:
                headless = win_system.dismiss_notification_headless(index=index, notification_id=notification_id)
                if notification_id or not win_system.can_fallback(headless):
                    return headless
            win_system.require_notification_index(index)
            cmd = ["--headed", "dismiss-notification", str(index)]
            if expected_app:
                cmd += ["--expected-app", expected_app]
            if expected_title:
                cmd += ["--expected-title", expected_title]
            return _notification_write(cmd)

        if action == "dismiss_all_notifications":
            if expected_app or expected_title or index is not None or notification_id is not None:
                raise ValueError("Filter dismiss_all_notifications with app and text. Use dismiss_notification for one item.")
            headless = win_system.dismiss_all_notifications_headless(app=app, text=text)
            if text or not win_system.can_fallback(headless):
                return headless
            cmd = ["--headed", "dismiss-all-notifications"]
            if app:
                cmd += ["--app", app]
            return _notification_write(cmd)

        if action == "notification_action":
            if notification_id is not None or app or text:
                raise ValueError("Use index with expected_app and expected_title for notification_action.")
            win_system.require_notification_index(index)
            if not action_name:
                raise ValueError("Specify action_name for notification_action.")
            cmd = ["--headed", "notification-action", str(index), action_name]
            if expected_app:
                cmd += ["--expected-app", expected_app]
            if expected_title:
                cmd += ["--expected-title", expected_title]
            return _notification_write(cmd)

        if action == "get_volume":
            return win_system.get_volume()
        if action == "set_volume":
            return win_system.set_volume(level=level, mute=mute)
        if action == "get_brightness":
            return win_system.get_brightness(monitor_index=monitor_index)
        if action == "set_brightness":
            if level is None:
                raise ValueError("Specify level (0-100) for action='set_brightness'.")
            return win_system.set_brightness(level=level, monitor_index=monitor_index)
        if action == "switch_desktop":
            if not direction:
                raise ValueError("Specify direction ('left', 'right', 'new', 'close', 'overview') for action='switch_desktop'.")
            return win_system.switch_virtual_desktop(direction)
        if action == "keep_awake":
            return win_system.set_keep_awake(enabled=enabled, keep_display=keep_display)
        if action == "list_processes":
            return win_system.list_processes(name=name or app, limit=limit)
        if action == "explorer_windows":
            return win_system.list_explorer_windows(limit=limit)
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

_DIFF_ACTIONS = frozenset({"click", "click_text", "fill", "select_option", "set_date"})


_BROWSER_WRITE_ACTIONS = frozenset(
    {
        "scroll_collect",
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
    browser_pid: int | None = None,
    strict: bool = False,
    allow_variant: bool = False,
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
            candidates = [w for w in wins if isinstance(w, dict) and w.get("id")
                          and (_window_app_key(w) == app_hint or (not strict and not _window_app_key(w)))]
    except Exception:
        candidates = []

    if not candidates:
        try:
            raw_top = desktop.visible_top_windows()
            preferred: list[dict[str, Any]] = []
            want_tok = "edge" if app_hint == "msedge" else "chrome"
            for w in raw_top:
                cls = str(w.get("class_name") or "")
                ttl = str(w.get("title") or "")
                if not cls.startswith("Chrome_WidgetWin") or not ttl:
                    continue
                process = _window_app_key(w)
                if process == app_hint or (not strict and not process and want_tok in ttl.lower()):
                    preferred.append(w)
            candidates = preferred
        except Exception:
            candidates = []

    if not candidates:
        return None

    if browser_pid is not None:
        candidates = [w for w in candidates if w.get("pid") == browser_pid]
        if not candidates:
            return None

    pool = list(candidates)

    # Tier 1: title match (prefix preferred over substring)
    needle = str(tab_title or "").strip().casefold()
    if strict:
        suffixes = ("microsoft edge",) if app_hint == "msedge" else (
            "google chrome", "google chrome for testing", "chromium")
        endings = tuple(" - " + s for s in suffixes)
        titles = {needle, needle + endings[0]}
        expected = _extract_candidate_bounds({"bounds": window_bounds})
        if browser_pid is not None or (allow_variant and expected is not None):
            titles.update(needle + s for s in endings[1:])
        # A profile name may appear between the page title and the product.
        # Never use estimated monitor scaling to decide between namesakes.
        match = None
        for win in pool:
            title = str(win.get("title") or "").strip().casefold()
            related = title.startswith(needle + " - ") and title.endswith(endings)
            if title in titles or related:
                if match is not None or title not in titles:
                    return None
                match = win
        if not needle or match is None:
            return None
        if expected is not None:
            actual = _extract_candidate_bounds(match)
            if actual is None or not any(
                    max(abs(a - e * scale) for a, e in zip(actual, expected)) <= 24 * scale
                    for scale in (step / 4 for step in range(4, 21))):
                return None
        return str(match["id"])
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
    browser_pid: int | None = None,
    strict: bool = False,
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
        browser_pid=browser_pid,
        strict=strict,
        allow_variant=True,
    )
    if not target_wid:
        return {
            "focused": False,
            "window_id": None,
            "focus_method": None,
            "focus_warning": "browser_window_not_found",
        }

    target_hwnd = desktop.hwnd_from_id(target_wid)
    if browser_pid is not None and desktop.window_pid(target_hwnd) != browser_pid:
        return {"focused": False, "window_id": None, "focus_method": None,
                "focus_warning": "browser_target_unverified"}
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

    if ok_focus and (not strict or (target_hwnd and desktop.foreground_window() == target_hwnd)):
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

    browser_pid = None
    if not via_extension:
        # Never assume that an Electron or custom debug port belongs to Chrome.
        port = res.get("port") or port
        owner = ps_worker.call("cdp_owner", {"port": port}, timeout=3.0) if port else {}
        browser_pid = owner.get("browser_pid")
        if not (owner.get("ok") and browser_pid and owner.get("browser") in ("Chrome", "Edge")
                and res.get("tab_id") == tab_id and res.get("tab_title")):
            return {**res, "window_focused": False, "focus_warning": "browser_target_unverified"}
        browser_label = owner["browser"]
    eff_title = str(res.get("tab_title") or tab_title_hint or "").strip() or None
    w_bounds = res.get("window_bounds") if isinstance(res.get("window_bounds"), dict) else None
    f_res = _focus_browser_window_win32(
        browser_label,
        tab_title=eff_title,
        window_bounds=w_bounds,
        browser_pid=browser_pid,
        strict=not via_extension or browser_ext_bridge.needs_precise_target(res.get("tab_id") or tab_id),
    )
    res["window_focused"] = bool(f_res["focused"])
    res["window_id"] = f_res.get("window_id")
    res["focus_method"] = f_res.get("focus_method")
    if f_res.get("focus_warning"):
        res["focus_warning"] = f_res["focus_warning"]

    if f_res["focused"] and f_res.get("window_id"):
        try:
            gui_overlay.register_task_window(f_res["window_id"], session_id=sid)
            _note_recipient(desktop.hwnd_from_id(f_res["window_id"]))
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


_BROWSER_DIALOG_LOCK = threading.Lock()


@contextlib.contextmanager
def _browser_dialog_guard(action: str):
    """Serialize dismiss attempts through the entire extension / OS fallback."""
    if action != "dismiss_dialog":
        yield True
        return
    acquired = _BROWSER_DIALOG_LOCK.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            _BROWSER_DIALOG_LOCK.release()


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

    strict = browser_ext_bridge.needs_precise_target(tab_id)
    unverified = {"ok": False, "bridge": "win32_fallback", "error_code": "BROWSER_TARGET_UNVERIFIED",
                  "fallback_reason": reason,
                  "error": "Cannot verify the requested browser tab and foreground window. No key was pressed."}
    if strict and not str(tab_id or "").startswith("ext-"):
        return unverified
    act_title: str | None = None
    act_bounds: dict[str, Any] | None = None
    if tab_id and browser_ext_bridge.is_connected():
        try:
            act_res = browser_ext_bridge.call("activate_tab", {"tab_id": str(tab_id)}, timeout_s=1.2)
            if isinstance(act_res, dict) and act_res.get("ok"):
                if strict and (not act_res.get("activated") or act_res.get("tab_id") != tab_id
                               or act_res.get("browser") != browser_label):
                    return unverified
                act_title = str(act_res.get("tab_title") or "").strip() or None
                if isinstance(act_res.get("window_bounds"), dict):
                    act_bounds = act_res["window_bounds"]
        except Exception:
            pass

    if strict and not act_title:
        return unverified
    target_wid = _find_browser_window_id(
        browser_label,
        tab_title=act_title,
        window_bounds=act_bounds,
        strict=strict,
    )

    if not target_wid:
        return {
            "ok": False,
            "bridge": "win32_fallback",
            "error_code": "BROWSER_WINDOW_NOT_FOUND",
            "fallback_reason": reason,
            "error": f"Could not find a visible {browser_label} window for Win32 dialog dismiss fallback.",
        }

    def still_blocked() -> bool:
        if not strict:
            return True
        try:
            probe = browser_ext_bridge.call(
                "probe_blocked", {"tab_id": tab_id, "timeout_ms": 700}, timeout_s=1.6)
            return bool(probe.get("ok") and probe.get("blocked") and probe.get("active")
                        and probe.get("tab_id") == tab_id and probe.get("browser") == browser_label)
        except Exception:
            return False

    if not still_blocked():
        return unverified
    if not desktop.force_focus_window(target_wid):
        return {
            "ok": False,
            "bridge": "win32_fallback",
            "window_id": target_wid,
            "fallback_reason": reason,
            "error": f"Failed to focus {browser_label} window {target_wid} to dismiss native dialog.",
        }

    def verified_foreground() -> bool:
        if not strict:
            return True
        target = desktop.hwnd_from_id(target_wid)
        return bool(target and desktop.foreground_window() == target and
                    _find_browser_window_id(browser_label, tab_title=act_title, window_bounds=act_bounds,
                                            strict=True) == target_wid)

    try:
        gui_overlay.interruptible_sleep(0.08)
        if not verified_foreground():
            return unverified
        if prompt_text is not None and accept:
            win32_input.type_unicode(str(prompt_text))
            gui_overlay.interruptible_sleep(0.06)

        if (prompt_text is not None and accept and not still_blocked()) or not verified_foreground():
            return unverified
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
    finally:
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


def _browser_cancelled() -> dict[str, Any] | None:
    try:
        gui_overlay.check_cancelled()
    except gui_overlay.UserCancelledError as exc:
        return dict(exc.payload)
    return None


def _withdraw_browser_operation(operation: str, payload: dict[str, Any]) -> bool:
    """Revoke unsent work under the same lock as poll and WS dequeue."""
    bridge = browser_ext_bridge
    with bridge._CMD_COND:
        for client in bridge._CLIENTS.values():
            for cmd in client.pending:
                if cmd.get("params", {}).get("operation_id") != operation:
                    continue
                client.pending.remove(cmd)
                waiter = client.waiters.pop(cmd["id"], None)
                if waiter:
                    event, box = waiter
                    box["result"] = payload
                    event.set()
                return True
    return False


def _extension_command(action: str, params: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    if action != "scroll_collect" and not params.get("return_diff"):
        return browser_ext_bridge.call(action, params, timeout_s=timeout_s)

    if payload := _browser_cancelled():
        return payload
    # Give a pending operation a private ID. A stop request can then pass
    # the per-tab write queue even if the initial tab selector was implicit.
    operation = os.urandom(16).hex()
    stopped = threading.Event()
    finished = threading.Event()
    output = {}

    def send() -> None:
        try:
            if stopped.is_set():
                return
            result = browser_ext_bridge.call(action, {**params, "operation_id": operation}, timeout_s=timeout_s)
            output.update(result)
        except Exception as exc:
            output.update(ok=False, bridge="extension", error=str(exc))
        finally:
            finished.set()

    threading.Thread(target=send, daemon=True, name="browser-operation").start()
    while not finished.wait(.04):
        if payload := _browser_cancelled():
            stopped.set()
            if _withdraw_browser_operation(operation, payload):
                return payload
            target = {k: params[k] for k in ("tab_id", "tab_title", "tab_url") if k in params}
            with contextlib.suppress(Exception):
                browser_ext_bridge.call("_cancel_browser_command", {**target, "operation_id": operation},
                                        timeout_s=.8)
            # Cover an interleaving with a sender just entering the queue.
            _withdraw_browser_operation(operation, payload)
            return payload
    return output


def _browser_wait(target: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    """One in-page observer per document. Only a navigation may re-arm it."""
    start = time.monotonic()
    cap = max(200, min(30000, int(params.get("timeout_ms") or 10000)))
    end = start + cap / 1000
    last: dict[str, Any] = {}

    def send_wait(request: dict[str, Any]) -> dict[str, Any]:
        if target["port"] is None and browser_ext_bridge.is_connected():
            ext = browser_ext_bridge.call("wait_for", {**target, **request},
                                          timeout_s=request["timeout_ms"] / 1000 + 1.5)
            if ext.get("extension_connected") is not False or ext.get("bridge") == "extension":
                return ext
        if str(target.get("tab_id") or "").startswith("ext-"):
            return {"ok": False, "error_code": "EXTENSION_DISCONNECTED", "error": "Reconnect the extension and list_tabs."}
        return cdp_bridge.page_command("wait_for", request, **target)

    for attempt in range(2):
        gui_overlay.check_cancelled()
        request = dict(params, timeout_ms=max(1, int((end - time.monotonic()) * 1000)))
        finished = threading.Event()
        values: list[dict[str, Any]] = []

        def watch() -> None:
            try:
                res = send_wait(request)
                if res.get("tab_id"):
                    target["tab_id"] = res["tab_id"]
                if res.get("bridge") == "cdp" and res.get("port"):
                    target["port"] = res["port"]
                # A frame that was initially empty may have changed while
                # another was still waiting. Recheck all frames together.
                if request.get("all_frames") and request.get("text_gone") and not any(
                    request.get(k) for k in ("text", "selector", "url_contains")
                ):
                    while res.get("ok") and res.get("matched"):
                        res = send_wait(dict(request, probe_only=True, timeout_ms=300))
                        if not res.get("ok") or res.get("matched") or time.monotonic() >= end:
                            break
                        res = send_wait(dict(request, timeout_ms=max(1, int((end - time.monotonic()) * 1000))))
                values.append(res)
            except Exception as exc:
                values.append({"ok": False, "error": str(exc)})
            finally:
                finished.set()

        threading.Thread(target=watch, daemon=True, name="browser-observer").start()
        while not finished.wait(.05):
            gui_overlay.check_cancelled()
            if time.monotonic() > end + 1.5:
                break
        gui_overlay.check_cancelled()
        last = values[0] if values else {}
        if last.get("matched") and last.get("ok"):
            return {**last, "elapsed_ms": round((time.monotonic() - start) * 1000, 1)}
        if last.get("error_code") == "PAGE_NAVIGATED" and not attempt and end - time.monotonic() > .2:
            if last.get("tab_id"):
                target["tab_id"] = last["tab_id"]
            gui_overlay.interruptible_sleep(.2)
            continue
        if last and not last.get("ok") and (time.monotonic() < end or last.get("error_code")
                                              or last.get("extension_connected") is False
                                              or last.get("cdp_available") is False):
            return last
        break
    result = {
        "ok": False, "error_code": "WAIT_TIMEOUT", "timed_out": True,
        "bridge": last.get("bridge"), "tab_id": last.get("tab_id") or target.get("tab_id"),
        "url": last.get("url"), "title": last.get("title"), "tab_hidden": bool(last.get("tab_hidden")),
        "last_state": {k: last[k] for k in ("selector_matched", "text_matched", "text_gone_matched", "url_matched") if k in last},
        "elapsed_ms": round((time.monotonic() - start) * 1000, 1),
        "error": f"Browser wait_for condition not satisfied within {cap}ms.",
    }
    if result["tab_hidden"]:
        result["hint"] = "tab_occluded_throttled"
    if not params.get("all_frames") and params.get("frame_id") is None:
        result["scope"] = "Main document only. For an iframe, retry wait_for and get_text with all_frames=true."
    return result


@mcp.tool(annotations=WRITE)
@_invalidates_perception(lambda a: a.get("action") in _BROWSER_WRITE_ACTIONS or a.get("wake"))
def gui_browser_cdp(
    action: CdpAction,
    port: int | None = None,
    tab_id: str | None = None,
    tab_url: str | None = None,
    tab_title: str | None = None,
    url: str | None = None,
    selector: Annotated[str | None, Field(description="CSS selector such as #receipt or [name=amount].")] = None,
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
    press_enter: bool | None = None,
    blur: bool | None = None,
    force: bool = False,
    focus_window: bool = False,
    accept: bool = True,
    prompt_text: str | None = None,
    include_links: bool = True,
    max_chars: int = 30000,
    limit: int | None = None,
    wait_load: bool = True,
    wait_until: NavigateWaitUntil | None = None,
    await_promise: bool = True,
    duration_ms: int = 400,
    timeout_ms: int = 15000,
    wake: bool = False,
    ref: Annotated[str | None, Field(description="Only a current snapshot_page ref such as @e1 or @f1:e2. Put CSS in selector.")] = None,
    all_frames: bool = False,
    frame_id: int | None = None,
    max_nodes: int = 160,
    interactive_only: bool = False,
    root_selector: str | None = None,
    include_hover_actions: bool = False,
    max_items: int = 500,
    max_steps: int = 60,
    return_diff: Annotated[
        bool,
        Field(description="Only for click, click_text, fill, select_option and set_date."),
    ] = False,
    session_id: str | None = None,
) -> dict:
    """Control Chrome, Edge or Electron. Prefer the optional extension or pass port for local direct CDP.
    Pass tabs[].id from gui_list_windows or list_tabs unchanged as tab_id. Keep port for direct CDP. Use UIA/OCR if neither channel is available.

    Start with snapshot_page for semantic refs. Use ref for click, fill, select_option, set_date or get_text.
    For iframes use all_frames=true on snapshot_page and again on wait_for and get_text, or pass frame_id.
    include_hover_actions reveals hover-only controls. For labeled fields use snapshot_form (default 80) and
    replay the exact selector, including >>> through shadow roots. query_selector defaults to 30.
    For fill, text is one string. clear=false appends, blur=false keeps focus.
    Use text for click_text and set_date, option_text for select_option, file_paths for set_files.
    set_date presses Enter by default. Set press_enter=false to avoid submitting.
    return_diff=true reports URL, dialogs, errors and toasts.
    Check opened_tabs. Never repeat a successful action if diff is unavailable.

    For native tables and ARIA grids call extract_tables without guessing a selector. Read tables[].headers and rows.
    For virtual lists use scroll_collect with an optional scrolling container selector. Check items, total_items,
    stop_reason and truncated. The original scroll position is restored.
    Use wait_for with text, text_gone, selector or url_contains. wake_tab renders a hidden tab in background.
    Use release_wake when done. dismiss_dialog handles browser prompts. eval_js uses expression.
    Check the returned recording flag for console_logs and network_entries history.
    Never handle passwords, CAPTCHA, 2FA or final payment confirmation."""
    if return_diff and action not in _DIFF_ACTIONS:
        raise ValueError("return_diff is available for click, click_text, fill, select_option and set_date.")
    if action in ("extract_tables", "scroll_collect"):
        if not 1 <= max_items <= 5000 or max_chars < 1:
            raise ValueError("Use max_items between 1 and 5000 and a positive max_chars.")
        if action == "scroll_collect" and (not 1 <= max_steps <= 300 or not 1 <= timeout_ms <= 30000):
            raise ValueError("Use max_steps between 1 and 300 and timeout_ms between 1 and 30000.")
    if ref is not None:
        if (selector and selector != ref) or not re.fullmatch(r"@(?:f\d+:)?e\d+", ref):
            raise ValueError("Use one ref from snapshot_page without a conflicting selector. Put CSS such as #receipt in selector and omit ref.")
        selector = ref
    if action == "snapshot_page" and root_selector:
        selector = root_selector
    ref_match = re.fullmatch(r"@(?:f(\d+):)?(e\d+)", selector or "")
    if ref_match:
        if action not in ("get_text", "click", "fill", "select_option", "set_date", "wait_for",
                          "query_selector", "snapshot_form", "snapshot_page", "extract_tables", "scroll_collect"):
            raise ValueError("This action does not accept a semantic reference.")
        if ref_match[1]:
            if frame_id is not None and frame_id != int(ref_match[1]):
                raise ValueError("Conflicting frame_id and ref.")
            frame_id = int(ref_match[1])
        selector = "@" + ref_match[2]
        if root_selector:
            root_selector = selector
        index = 0
        all_frames = False
    if all_frames and (frame_id is not None or action not in cdp_bridge._FRAME_READS):
        raise ValueError("all_frames applies only to page reads, without a specific frame_id.")
    if frame_id is not None and (frame_id < 0 or action not in cdp_bridge._FRAME_READS | {"click", "fill", "select_option", "set_date", "scroll_collect"}):
        raise ValueError("Use a nonnegative frame_id for a page action.")
    if limit is None:
        limit = 80 if action == "snapshot_form" else 30
    if press_enter is None:
        press_enter = action == "set_date"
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
    if action == "fill":
        if isinstance(text, list) and len(text) == 1:
            text = text[0]
        if not selector or not isinstance(text, str):
            raise ValueError("For fill use a ref or CSS selector and one text string.")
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
    sid = _resolve_session_id(session_id)
    if is_write:
        try:
            gui_overlay.check_cancelled()
        except gui_overlay.UserCancelledError as exc:
            return dict(exc.payload)

    bg_detail = gui_overlay.current_task(session_id=sid) or _extract_url_host(url or tab_url) or None

    def _finalize_browser_res(res: dict[str, Any], browser_label: str, *, already_notified: bool = False) -> dict[str, Any]:
        if is_write:
            ok_val = bool(res.get("ok")) if isinstance(res, dict) else False
            if ok_val and frame_id:
                res["frame_id"] = frame_id
                res["next_read"] = "Use all_frames=true for wait_for and get_text to include this iframe."
            if ok_val and (not already_notified or gui_overlay.execution_mode(sid) == "foreground") and not (
                    action == "activate_tab" and focus_window):
                det = bg_detail or _extract_url_host(res.get("url") if isinstance(res, dict) else None) or None
                _show_structured_result(res, sid, browser_label, "browser", action, det)
            gui_audit.record_action(
                tool="gui_browser_cdp",
                session_id=sid,
                task=gui_overlay.current_task(session_id=sid, include_app=False),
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

    focus_guard = (_foreground_effect("activate_tab", None, stay=True)
                   if action == "activate_tab" and focus_window else contextlib.nullcontext())
    with focus_guard, _browser_dialog_guard(action) as acquired:
        if not acquired:
            return {"ok": False, "error_code": "DIALOG_BUSY",
                    "error": "A dialog operation is already pending. Check the target before retrying."}
        if is_write and (segments := getattr(_AUDIT_CTX, "segments", None)) is not None:
            segments.business_started = True
        page_target = dict(port=port, tab_id=tab_id, tab_url=tab_url, tab_title=tab_title)
        page_params = {
            "selector": selector, "text": text, "label": label, "option_text": option_text, "multiple": multiple,
            "index": index, "exact": exact, "clear": clear, "press_enter": press_enter, "blur": blur,
            "text_gone": text_gone, "url_contains": url_contains, "timeout_ms": timeout_ms,
            "include_links": include_links, "max_chars": max_chars, "limit": limit,
            "frame_id": frame_id, "all_frames": all_frames, "max_nodes": max_nodes,
            "interactive_only": interactive_only, "root_selector": root_selector,
            "include_hover_actions": include_hover_actions,
        }
        page_params = {k: v for k, v in page_params.items() if v is not None}
        if action == "wait_for":
            return _browser_wait(page_target, page_params)
        if action in ("extract_tables", "scroll_collect"):
            page_params.update(max_items=max_items, max_steps=max_steps)
        use_page = action in ("snapshot_page", "extract_tables", "scroll_collect") or ref_match or all_frames or frame_id is not None

        # Priority 1: Optional zero-restart Chrome/Edge extension (when connected & no explicit CDP port requested)
        if port is None and browser_ext_bridge.is_connected():
            ext_browser = browser_ext_bridge.browser_for(page_target) or str(
                browser_ext_bridge.quick_status().get("browser") or "Chrome"
            )
            if is_write and not (action == "activate_tab" and focus_window):
                if gui_overlay.execution_mode(sid) != "foreground":
                    try:
                        gui_overlay.notify_background_action(ext_browser, kind="browser", detail=bg_detail)
                    except Exception:
                        pass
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
                "wake": wake,
                "wait_load": wait_load,
                "wait_until": wait_until,
                "await_promise": await_promise,
                "duration_ms": duration_ms,
                "timeout_ms": timeout_ms,
            }
            if use_page:
                ext_params = {**page_target, **page_params}
            if return_diff:
                ext_params["return_diff"] = True
            if action == "dismiss_dialog":
                ext_timeout_s = min(4.0, max(3.2, float(timeout_ms) / 1000.0))
            elif action == "wake_tab":
                ext_timeout_s = 6.0
            elif action == "release_wake":
                ext_timeout_s = 2.0
            else:
                ext_timeout_s = max(3.5, min(32.0, float(timeout_ms) / 1000.0 + 2.0))
            ext_res = _extension_command(
                action,
                {k: v for k, v in ext_params.items() if v is not None},
                timeout_s=ext_timeout_s,
            )
            ext_browser = ext_res.get("browser") or ext_browser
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
                        tab_id=tab_id if str(tab_id or "").startswith("ext-") else ext_res.get("tab_id") or tab_id,
                        accept=accept,
                        prompt_text=prompt_text,
                        reason=str(ext_res.get("error_code") or "extension_timeout"),
                    )
                    return _finalize_browser_res(fb_res, ext_browser, already_notified=True)
            if ext_res.get("extension_connected") is not False or ext_res.get("bridge") == "extension":
                if action == "discover":
                    direct = cdp_bridge.discover()
                    if direct.get("ok"):
                        ext_res["direct_cdp"] = [{"port": ep["port"], "browser": ep.get("browser"),
                                                 "tab_count": ep.get("page_count")}
                                                for ep in direct.get("endpoints", [])]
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

        if str(tab_id or "").startswith("ext-"):
            return _finalize_browser_res(
                {"ok": False, "error_code": "EXTENSION_DISCONNECTED",
                 "error": "An extension tab cannot be addressed over CDP. Reconnect and call list_tabs."}, "Browser")
        # Priority 2: Standard loopback CDP (--remote-debugging-port)
        if action in _DIFF_ACTIONS:
            def perform(**target):
                if use_page:
                    return cdp_bridge.page_command(action, page_params, **target)
                if action == "click":
                    return cdp_bridge.click_selector(selector=selector, index=index, **target)
                if action == "click_text":
                    return cdp_bridge.click_text(text=text, exact=exact, index=index, selector=selector, **target)
                if action == "fill":
                    return cdp_bridge.fill_selector(selector=selector, text=str(text), clear=clear,
                                                    press_enter=press_enter, index=index, blur=blur, **target)
                if action == "select_option":
                    return cdp_bridge.select_option(option_text=option_text if option_text is not None else text,
                                                    selector=selector, label=label, multiple=multiple,
                                                    exact=exact, index=index, **target)
                return cdp_bridge.set_date(text=text, selector=selector, label=label, index=index,
                                           press_enter=press_enter, **target)

            res = (cdp_bridge.with_action_diff(perform, frame_id=frame_id, cancelled=_browser_cancelled, **page_target)
                   if return_diff else perform(**page_target))
            return _finalize_browser_res(res, "CDP")
        if use_page:
            if action == "scroll_collect":
                page_target["cancelled"] = _browser_cancelled
            res = cdp_bridge.page_command(action, page_params, **page_target)
            return _finalize_browser_res(res, "CDP")
        if action == "discover":
            res = cdp_bridge.discover(port=port)
            if isinstance(res, dict):
                res.setdefault("extension_connected", browser_ext_bridge.is_connected())
            return res
        if action == "list_tabs":
            return cdp_bridge.list_tabs(port=port, tab_url=tab_url, tab_title=tab_title)
        if action == "new_tab":
            return _finalize_browser_res(cdp_bridge.new_tab(url=url or "about:blank", port=port), "CDP")
        if action == "activate_tab":
            act_cdp = cdp_bridge.activate_tab(tab_id=tab_id, port=port, focus_window=focus_window)
            if focus_window and act_cdp.get("ok"):
                act_cdp = _apply_activate_tab_focus_win32(
                    act_cdp,
                    browser_label="CDP",
                    tab_id=tab_id,
                    tab_title_hint=tab_title,
                    port=port,
                    via_extension=False,
                    sid=sid,
                )
            return _finalize_browser_res(act_cdp, "CDP")
        if action == "close_tab":
            return _finalize_browser_res(cdp_bridge.close_tab(tab_id=tab_id, port=port), "CDP")
        if action == "navigate":
            return _finalize_browser_res(
                cdp_bridge.navigate(
                    url=url,
                    port=port,
                    tab_id=tab_id,
                    tab_url=tab_url,
                    tab_title=tab_title,
                    wake=wake,
                    wait_load=wait_load,
                    wait_until=wait_until,
                    force=force,
                    timeout_ms=timeout_ms,
                ),
                "CDP",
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
                # Direct CDP cannot verify the active OS modal or whether the
                # timed-out command landed. Never send a second prompt or keystroke.
                cdp_dis = {**cdp_dis, "win32_fallback_skipped": "browser_target_unverified",
                           "hint": "Check the dialog before retrying. No OS keys were sent."}
            return _finalize_browser_res(cdp_dis, "CDP")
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
                "CDP",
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
                "CDP",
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
                "CDP",
            )
        if action == "release_wake":
            return _finalize_browser_res(
                cdp_bridge.release_wake(tab_id=tab_id, port=port),
                "CDP",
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
@_invalidates_perception(lambda a: str(a.get("action")).strip().lower() in win_office.OFFICE_WRITE_ACTIONS
                         or a.get("visible") or a.get("save_as"))
def gui_office(
    action: Annotated[
        OfficeAction,
        Field(description="Choose a document operation. Outlook is read-only."),
    ] = "status",
    file_path: Annotated[
        str | None,
        Field(description="Absolute path. Optional for open files."),
    ] = None,
    name: Annotated[
        str | None,
        Field(description="Open document name. Omit for active document."),
    ] = None,
    sheet: Annotated[
        str | None,
        Field(description="Excel sheet name or 1-based index string. New sheets require options.create_sheet=true."),
    ] = None,
    range: Annotated[
        str | None,
        Field(description="Excel A1 range. Reads default to UsedRange. options.visible_only=true skips hidden rows/columns. Required for writes and formatting."),
    ] = None,
    values: Annotated[
        list[Any] | None,
        Field(description="Excel rows or vector, or Word table rows."),
    ] = None,
    text: Annotated[
        str | None,
        Field(description='Word paragraph or PowerPoint text. ppt_write defaults to body. For a slide title pass options={"target":"title"}.'),
    ] = None,
    slide_index: Annotated[
        int | None,
        Field(description="One slide (1-based). Required for ppt_write. Omit for ppt_read ranges."),
    ] = None,
    options: Annotated[
        dict[str, Any] | None,
        Field(
            description=(
                "excel_read{visible_only, max_rows, max_cols, start_row, include_formulas, include_merged, "
                "include_comments, include_tables, include_pivots, value_mode:typed|raw|formatted}. "
                "Keep sheet, range and filters. Use start_row=next_start_row (1-based in filtered range). "
                "excel_write{create_sheet, autofit}. "
                "excel_format{bold, italic, font_size, font_color:#RRGGBB, bg_color:#RRGGBB, number_format, autofit} (choose at least one). "
                "word_read{include_shapes (text boxes), include_hyperlinks, include_headers_footers, include_comments, include_revisions, "
                "include_tables (default true, separate tables leave paragraph number gaps), start_paragraph, max_paragraphs, max_chars}. "
                "word_replace{find_text and replace_text required, match_case, replace_all}. "
                "word_insert{position:start|end|after_text|before_text, anchor_text, style, table_data, bold_header}. "
                "ppt_read{start_slide, max_slides} includes hidden slides. "
                "ppt_write{target:title|body|notes, shape_index, shape_name, find_text, replace_text}. "
                "Only find_text + replace_text without selectors applies across top-level slide text frames. ppt_add_slide{title, body, notes, layout, position}. "
                "outlook_list{source:inbox|current, limit, max_chars} (default 10, no body). "
                "outlook_read{entry_id, store_id, max_chars} or {source:current} for open/selected mail."
            )
        ),
    ] = None,
    save_as: Annotated[
        str | None,
        Field(description="Absolute destination, required to save a new document."),
    ] = None,
    visible: Annotated[
        bool,
        Field(description="Show the Office window. Default false opens closed files silently, saves edits and closes them."),
    ] = False,
    timeout_s: float | None = None,
    session_id: str | None = None,
) -> dict:
    """Prefer background Excel, Word and PowerPoint operations over UI input.
    Open files use live unsaved data until saved explicitly. Closed xlsx/docx/pptx can use
    OpenXML with cached formula results only. Use options.include_formulas for expressions.
    Merge/comment metadata covers returned cells. For duplicate workbooks pass
    options.instance_pid from excel_list. Classic Outlook must be running. Read-only
    preview via outlook_list then outlook_read with entry_id and store_id. No send or mark-read."""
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
    is_write = str(action).strip().lower() in win_office.OFFICE_WRITE_ACTIONS
    with (_foreground_effect("office_visible", None, stay=True) if visible else contextlib.nullcontext()):
        if visible and win32_input.has_held_inputs(sid):
            return _button_busy()
        if is_write and (segments := getattr(_AUDIT_CTX, "segments", None)) is not None:
            segments.business_started = True
        res = win_office.execute(action, params, timeout=timeout_s)
    if is_write:
        audit_args = {**params, "action": action}
        if isinstance(options, dict):
            for k in ("find_text", "replace_text", "anchor_text", "title", "body", "notes", "table_data"):
                if k in options:
                    audit_args[k] = options[k]
        ok_val = bool(res.get("ok")) if isinstance(res, dict) else False
        app_tag = (
            "excel" if str(action).startswith("excel_")
            else "word" if str(action).startswith("word_")
            else "powerpoint" if str(action).startswith("ppt_")
            else "office"
        )
        if ok_val:
            office_display = (
                "Excel" if app_tag == "excel"
                else "Word" if app_tag == "word"
                else "PowerPoint" if app_tag == "powerpoint"
                else "Office"
            )
            office_det = gui_overlay.current_task(session_id=sid) or name or None
            _show_structured_result(res, sid, office_display, "office", action, office_det,
                                    notify=(file_path is None or visible))
        gui_audit.record_action(
            tool="gui_office",
            session_id=sid,
            task=gui_overlay.current_task(session_id=sid, include_app=False),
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

    def valid_extension_request(scope, headers, *, websocket=False):
        if (scope.get("client") or ("",))[0] != "127.0.0.1":
            return False
        if any(len(headers.getlist(key)) > 1 for key in ("host", "origin", "authorization")):
            return False
        host = headers.get("host", "")
        if not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", host, re.I):
            return False
        origin = headers.get("origin")
        # Native HTTP clients may omit Origin. A browser WebSocket must name its extension.
        return (not websocket or bool(origin)) and browser_ext_bridge.is_allowed_extension_origin(origin)

    async def extension_socket(scope, receive, send):
        headers = Headers(scope=scope)
        if (await receive())["type"] != "websocket.connect":
            return
        if (scope["path"] != "/ext/ws" or scope.get("query_string")
                or not valid_extension_request(scope, headers, websocket=True)):
            await send({"type": "websocket.close", "code": 1008})
            return
        supplied = headers.get("authorization")
        if supplied is not None and not hmac.compare_digest(supplied.encode(), authorization.encode()):
            await send({"type": "websocket.close", "code": 1008})
            return

        # WebSocket() in a browser cannot set Authorization. Never put credentials
        # in the URL or protocol header. Authenticate the first frame before registration.
        await send({"type": "websocket.accept"})
        disconnected = False

        async def read_packet():
            nonlocal disconnected
            event = await receive()
            if event["type"] == "websocket.disconnect":
                disconnected = True
                return None
            data = event.get("text")
            if not isinstance(data, str) or len(data) > 8 * 1024 * 1024:
                raise ValueError("Invalid WebSocket frame")
            packet = json.loads(data)
            if not isinstance(packet, dict):
                raise ValueError("Invalid WebSocket packet")
            return packet

        write_lock = asyncio.Lock()

        async def write_packet(data):
            async with write_lock:
                await send({"type": "websocket.send", "text": json.dumps(data, separators=(",", ":"))})

        code = 1000
        try:
            hello = await asyncio.wait_for(read_packet(), timeout=4.0)
            if not hello:
                code = 1008
                return
            auth = hello.get("authorization", supplied)
            info = hello.get("client_info")
            if (hello.get("type") != "hello" or not isinstance(auth, str)
                    or not hmac.compare_digest(auth.encode(), authorization.encode())
                    or not isinstance(info, dict) or not isinstance(info.get("client_id"), str)
                    or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", info["client_id"])
                    or info.get("browser") not in ("Chrome", "Edge")):
                code = 1008
                return
            del hello, auth
            await browser_ext_bridge.serve_socket(info, read_packet, write_packet)
        except (ValueError, RecursionError, asyncio.TimeoutError, OSError):
            code = 1008
        finally:
            if not disconnected:
                with contextlib.suppress(RuntimeError, OSError):
                    await send({"type": "websocket.close", "code": code})

    async def authenticated(scope, receive, send):
        if scope["type"] == "websocket":
            await extension_socket(scope, receive, send)
            return
        sid_token = client_token = None
        if scope["type"] == "http":
            client_ip = (scope.get("client") or ("", 0))[0]
            if client_ip != "127.0.0.1":
                await Response(status_code=403)(scope, receive, send)
                return

            headers = Headers(scope=scope)
            path = str(scope.get("path") or "")
            origin = headers.get("origin") or ""

            if path.startswith("/ext/"):
                if not valid_extension_request(scope, headers):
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
                    try:
                        data = json.loads(await req.body() or b"{}")
                        if not isinstance(data, dict):
                            raise ValueError
                    except ValueError:
                        await Response(status_code=400)(scope, receive, send)
                        return
                    result = browser_ext_bridge.handle_disconnect(data)
                    await JSONResponse(result, headers=cors_headers)(scope, receive, send)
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
                    try:
                        wait_ms = max(0, min(25000, int(wait_ms)))
                    except (ValueError, TypeError, OverflowError):
                        await Response(status_code=400)(scope, receive, send)
                        return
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
                    if not isinstance(body_obj, dict):
                        await Response(status_code=400)(scope, receive, send)
                        return
                    res = browser_ext_bridge.handle_reply(
                        str(body_obj.get("id") or ""),
                        body_obj.get("result"),
                        tabs=body_obj.get("tabs") if isinstance(body_obj.get("tabs"), list) else None,
                        client_info=body_obj.get("client_info") if isinstance(body_obj.get("client_info"), dict) else None,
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
            # Stateless requests cannot infer identity from a shared bearer,
            # process, socket or display name. Return a fresh opaque handle
            # when the transport supplies no stable identifier.
            client = (headers.get("x-windows-gui-client-id") or "").strip()
            conversation = (req_sid or "").strip()
            # A conversation label alone (often "default") is not a client
            # identity. Stateless HTTP sessions continue with a server handle.
            identity = json.dumps([client, conversation]) if client else ""
            client_token = _REQUEST_CLIENT.set(identity)
            sid_token = _REQUEST_SESSION_ID.set(
                (conversation or "default") if identity else "wgq-" + os.urandom(16).hex())
        try:
            await app(scope, receive, send)
        finally:
            if sid_token is not None:
                _REQUEST_SESSION_ID.reset(sid_token)
            if client_token is not None:
                _REQUEST_CLIENT.reset(client_token)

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
    # A minimal mcp install includes Uvicorn, but neither optional WS engine.
    ws_backend = "auto" if any(importlib.util.find_spec(lib) for lib in ("wsproto", "websockets")) else browser_ext_bridge.LoopbackWebSocket
    uvicorn.run(
        authenticated, host=host, port=port, ws=ws_backend, log_level="warning", access_log=False,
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
    _prune_snapshot_history()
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
