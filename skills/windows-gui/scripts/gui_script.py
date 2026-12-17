"""
Stateful, sandboxed Code-Mode orchestration engine for Windows GUI MCP (v2.4.0-r3).

Provides a persistent per-session restricted Python execution environment (`gui_script`)
so agents can express branching (`if/else` for popups), pagination loops (`for/while`),
coordinate arithmetic (`btn.x + 80`), and local filtering in a single tool round-trip
with zero external dependencies (no Node, no subprocess sandbox overhead).

Security & Reliability Guardrails (non-whitelist — prevents infinite loops & escapes):
  - Restricted AST + safe builtins + curated read-only pure-compute stdlib modules
    (`re`, `json`, `math`, `time`, `datetime`, `collections`, `itertools`).
  - Blocks `os`, `subprocess`, `open`, `eval`, `exec`, `ctypes`, `class` definitions,
    underscore/dunder attribute traversal, generator/frame internals, and `.format()`.
  - Hard execution timeout (`timeout_s`, default 30s) and GUI action call limit
    (`max_actions`, default 60).
  - Sub-10ms physical `Esc` / mouse-override interruption via `<gui_script>`-scoped
    `sys.settrace` + pre/post checks on every `gui.*` call + interruptible sleep.
  - Bare `except:` is rewritten to `except Exception:`, while control-flow & safety
    interrupts inherit from `BaseException` so scripts can never swallow `Esc` or timeouts.
"""

from __future__ import annotations

import ast
import collections
import datetime
import functools
import inspect
import io
import itertools
import json
import math
import re
import sys
import opcode
import threading
import time
import traceback
from contextlib import contextmanager
from typing import Any, Callable

import gui_overlay

# ---------------------------------------------------------------------------
# Constants & Limits
# ---------------------------------------------------------------------------
DEFAULT_TIMEOUT_S = 30.0
MIN_TIMEOUT_S = 0.05
MAX_TIMEOUT_S = 120.0

DEFAULT_MAX_ACTIONS = 60
MIN_MAX_ACTIONS = 1
MAX_MAX_ACTIONS = 200

MAX_CODE_CHARS = 32_768
MAX_STDOUT_CHARS = 16_384
MAX_RANGE_LEN = 100_000
MAX_POW_EXP = 10_000
MAX_ATTACHED_IMAGES = 4
MAX_SESSIONS = 32
SESSION_IDLE_TTL_S = 1800.0

ALLOWED_MODULES = frozenset({
    "re",
    "json",
    "math",
    "time",
    "datetime",
    "collections",
    "itertools",
})

# Attributes that do NOT start with "_" yet expose Python frames/code/globals
_BLOCKED_ATTRS = frozenset({
    "format",
    "format_map",
    "gi_frame",
    "gi_code",
    "gi_yieldfrom",
    "cr_frame",
    "cr_code",
    "cr_await",
    "ag_frame",
    "ag_code",
    "ag_await",
    "f_globals",
    "f_locals",
    "f_builtins",
    "f_back",
    "f_code",
    "f_trace",
    "tb_frame",
    "tb_next",
    "func_globals",
    "func_code",
    "func_closure",
    "im_func",
    "im_self",
    "im_class",
    "co_consts",
    "co_names",
    "co_varnames",
    "co_code",
    "mro",
    "subclasses",
})

_BLOCKED_BUILTIN_CALLS = frozenset({
    "open",
    "eval",
    "exec",
    "compile",
    "globals",
    "locals",
    "vars",
    "dir",
    "setattr",
    "delattr",
    "breakpoint",
    "input",
    "memoryview",
    "super",
    "object",
    "exit",
    "quit",
    "help",
})

_SCRIPT_FILENAME = "<gui_script>"
_LAST_EXPR_VAR = "__gui_script_last_expr__"
_RETURN_SIG_NAME = "__gui_script_return__"
_FINALLY_CHECK_NAME = "__gui_script_check_finally__"


# ---------------------------------------------------------------------------
# Internal Control-Flow & Hard-Guardrail Exceptions (BaseException subclasses!)
# ---------------------------------------------------------------------------
class _ScriptControlAbort(BaseException):
    """Base for non-catchable script control/safety aborts (bypasses `except Exception:`)."""


class _ScriptReturnSignal(_ScriptControlAbort):
    """Raised by rewritten top-level `return <expr>` statements."""

    def __init__(self, value: Any = None):
        self.value = value
        super().__init__("script return")


class ScriptTimeoutError(_ScriptControlAbort):
    """Raised when script execution exceeds `timeout_s`."""

    def __init__(self, timeout_s: float, elapsed_ms: float):
        self.timeout_s = float(timeout_s)
        self.elapsed_ms = float(elapsed_ms)
        super().__init__(
            f"gui_script exceeded timeout of {self.timeout_s:.2f}s (elapsed {self.elapsed_ms:.0f}ms)."
        )


class ScriptActionLimitError(_ScriptControlAbort):
    """Raised when a script exceeds `max_actions` GUI calls in one turn."""

    def __init__(self, max_actions: int, action_name: str):
        self.max_actions = int(max_actions)
        self.action_name = str(action_name)
        super().__init__(
            f"gui_script exceeded max_actions limit ({self.max_actions}) before calling gui.{self.action_name}."
        )


class ScriptCancelledError(_ScriptControlAbort):
    """Raised immediately when physical Esc / mouse override cancels automation."""

    def __init__(self, payload: dict[str, Any]):
        self.payload = dict(payload)
        super().__init__(str(payload.get("message") or "Cancelled by user."))


class ScriptDesktopBusyError(_ScriptControlAbort):
    """Raised when another session holds the exclusive desktop control lease."""

    def __init__(self, payload: dict[str, Any]):
        self.payload = dict(payload)
        super().__init__(str(payload.get("message") or "Desktop control is busy."))


class ScriptSecurityError(ValueError):
    """Raised when script code violates restricted sandbox rules."""


# ---------------------------------------------------------------------------
# Ergonomic Dict/Attribute Wrapper (`btn.x + 80`, `res.matches[0].ref`, etc.)
# ---------------------------------------------------------------------------
def _extract_xy_wh(mapping: dict[str, Any]) -> tuple[int | None, int | None, int | None, int | None]:
    """Extract clickable center (x, y) and size (w, h) from common GUI result dicts."""
    _g = dict.get
    cx = cy = w = h = None
    sc = _g(mapping, "screen_center") or _g(mapping, "center") or _g(mapping, "clicked_xy")
    if isinstance(sc, (list, tuple)) and len(sc) >= 2:
        try:
            cx, cy = int(round(float(sc[0]))), int(round(float(sc[1])))
        except (TypeError, ValueError):
            cx = cy = None

    sb = _g(mapping, "screen_bounds")
    if isinstance(sb, (list, tuple)) and len(sb) >= 4:
        try:
            bx, by, bw, bh = float(sb[0]), float(sb[1]), float(sb[2]), float(sb[3])
            w, h = int(round(bw)), int(round(bh))
            if cx is None or cy is None:
                cx, cy = int(round(bx + bw / 2.0)), int(round(by + bh / 2.0))
        except (TypeError, ValueError):
            pass

    b = _g(mapping, "bounds")
    val_map = _g(mapping, "value")
    if b is None and isinstance(val_map, dict) and any(k in val_map for k in ("width", "w", "height", "h")):
        b = val_map
    if isinstance(b, dict):
        try:
            bw = float(_g(b, "width", _g(b, "w", 0)))
            bh = float(_g(b, "height", _g(b, "h", 0)))
            bx = float(_g(b, "x", _g(b, "left", 0)))
            by = float(_g(b, "y", _g(b, "top", 0)))
            if w is None and bw > 0:
                w = int(round(bw))
            if h is None and bh > 0:
                h = int(round(bh))
            if (cx is None or cy is None) and (bw > 0 or bh > 0):
                cx = int(round(bx + bw / 2.0))
                cy = int(round(by + bh / 2.0))
        except (TypeError, ValueError):
            pass
    elif isinstance(b, (list, tuple)) and len(b) >= 4:
        try:
            bx, by, bw, bh = float(b[0]), float(b[1]), float(b[2]), float(b[3])
            if w is None:
                w = int(round(bw))
            if h is None:
                h = int(round(bh))
            if cx is None or cy is None:
                cx, cy = int(round(bx + bw / 2.0)), int(round(by + bh / 2.0))
        except (TypeError, ValueError):
            pass

    return cx, cy, w, h


class GuiResult(dict):
    """JSON-serializable dict with attribute access and convenient `.x`/`.y`/`.ref` aliases."""

    def __getattribute__(self, name: str) -> Any:
        # Allow Excel `values` matrix to be accessed via `res.values` without being
        # shadowed by `dict.values()` when a `"values"` data key is present.
        if name == "values" and dict.__contains__(self, "values"):
            return dict.__getitem__(self, "values")
        return super().__getattribute__(name)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name in _BLOCKED_ATTRS:
            raise AttributeError(name)
        if dict.__contains__(self, name):
            return dict.__getitem__(self, name)
        if name == "ref":
            for k in ("ref_id", "ref"):
                if dict.__contains__(self, k):
                    return dict.__getitem__(self, k)
        data = dict.get(self, "data")
        if isinstance(data, dict):
            if name == "matches":
                if isinstance(dict.get(data, "matches"), list):
                    return dict.__getitem__(data, "matches")
                if isinstance(dict.get(data, "match"), dict):
                    return [dict.__getitem__(data, "match")]
            if name == "match":
                if isinstance(dict.get(data, "match"), dict):
                    return dict.__getitem__(data, "match")
                m_list = dict.get(data, "matches")
                if isinstance(m_list, list) and m_list:
                    return m_list[0]
            if name in ("value", "tree", "surfaces", "result", "applicable") and dict.__contains__(data, name):
                return dict.__getitem__(data, name)
        if name == "window_id":
            raw_id = dict.get(self, "id")
            if isinstance(raw_id, str) and raw_id.startswith("w-"):
                return raw_id
        if name == "id":
            raw_wid = dict.get(self, "window_id")
            if isinstance(raw_wid, str) and raw_wid.startswith("w-"):
                return raw_wid
        if name in ("x", "y", "cx", "cy", "w", "h", "width", "height"):
            cx, cy, w, h = _extract_xy_wh(self)
            if cx is None and cy is None:
                # Lazily fetch UIA bounds once when element came from `gui.find` (which omits bounds)
                ref_id = dict.get(self, "ref_id") or dict.get(self, "ref")
                resolver = _ACTIVE_BOUNDS_RESOLVER.get(threading.get_ident())
                if isinstance(ref_id, str) and ref_id and resolver is not None and not dict.get(self, "bounds"):
                    fetched = resolver(ref_id)
                    if isinstance(fetched, dict) and fetched:
                        dict.__setitem__(self, "bounds", wrap_result(fetched))
                        cx, cy, w, h = _extract_xy_wh(self)
            if name in ("x", "cx") and cx is not None:
                return cx
            if name in ("y", "cy") and cy is not None:
                return cy
            if name in ("w", "width") and w is not None:
                return w
            if name in ("h", "height") and h is not None:
                return h
        avail = [str(k) for k in self.keys() if not str(k).startswith("_")]
        if isinstance(data, dict):
            for dk in ("match", "matches", "value"):
                if dict.__contains__(data, dk) and dk not in avail:
                    avail.append(dk)
        hint = f" (available keys: {', '.join(avail[:12])})" if avail else ""
        raise AttributeError(f"GuiResult has no attribute {name!r}{hint}")

    def __getitem__(self, key: Any) -> Any:
        try:
            return super().__getitem__(key)
        except KeyError:
            if isinstance(key, str) and not key.startswith("_") and key not in _BLOCKED_ATTRS:
                try:
                    return self.__getattr__(key)
                except AttributeError:
                    pass
            raise

    def get(self, key: Any, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_") or name in _BLOCKED_ATTRS:
            raise AttributeError(f"Cannot set restricted attribute {name!r}")
        self[name] = value


_ACTIVE_BOUNDS_RESOLVER: dict[int, Callable[[str], dict[str, Any] | None]] = {}
_ACTIVE_CALL = threading.local()


def _active_sleep(seconds):
    # Aliases retained in the session must use this run's lease and deadline.
    facade = getattr(_ACTIVE_CALL, "facade", None)
    if facade is None:
        raise RuntimeError("Sleep requires an active script.")
    facade.sleep(float(seconds))


def note_input_progress(count):
    """Keep only the completed character count for this action, never its text."""
    run = getattr(_ACTIVE_CALL, "facade", None)
    if run is not None:
        run._input_count = count


def remaining_lease_wait(requested):
    run = getattr(_ACTIVE_CALL, "facade", None)
    if run is None:
        return requested
    check_dispatch_deadline()
    default = gui_overlay.default_lease_wait_ms() if requested is None else requested
    return max(0, min(default, int(run._remaining_s() * 1000)))


def bounded_delay(seconds):
    run = getattr(_ACTIVE_CALL, "facade", None)
    return seconds if run is None else max(0, min(seconds, run._remaining_s()))


def check_dispatch_deadline(*, possibly_sent=False):
    """Recheck after waiting for a lease, before the first side effect."""
    run = getattr(_ACTIVE_CALL, "facade", None)
    if run is None:
        return
    if run._halt_payload is not None:
        raise ScriptCancelledError(run._halt_payload)
    run._on_check_cancelled()
    if run._remaining_s() <= 0:
        exc = ScriptTimeoutError(run._timeout_s, (time.perf_counter() - run._t0) * 1000.0)
        run._halt_payload = dict(ok=False, error_code="SCRIPT_TIMEOUT", message=str(exc),
                                 do_not_retry=True, retryable=False)
        if possibly_sent:
            run._halt_payload.update(error_code="ACTION_UNCERTAIN", partial_execution=True,
                                     message="The deadline passed during dispatch. Check the result before continuing.")
        raise exc


def check_input_deadline():
    """Called by interruptible native input, outside the traced script frames."""
    run = getattr(_ACTIVE_CALL, "facade", None)
    if run is not None and time.monotonic() >= run._deadline:
        exc = ScriptTimeoutError(run._timeout_s, (time.perf_counter() - run._t0) * 1000.0)
        run._halt_payload = dict(ok=False, error_code="SCRIPT_TIMEOUT", message=str(exc),
                                 do_not_retry=True, partial_input_possible=True)
        if getattr(run, "_input_count", None) is not None:
            run._halt_payload["issued_count"] = run._input_count
        raise exc


def wrap_result(obj: Any) -> Any:
    """Recursively wrap dicts/lists returned by `gui.*` into ergonomic `GuiResult` objects."""
    if isinstance(obj, GuiResult):
        return obj
    if isinstance(obj, dict):
        return GuiResult({k: wrap_result(v) for k, v in dict.items(obj)})
    if isinstance(obj, list):
        return [wrap_result(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(wrap_result(v) for v in obj)
    return obj


# ---------------------------------------------------------------------------
# Curated Safe Stdlib Modules & Builtins
# ---------------------------------------------------------------------------
class _SafeModule:
    """Immutable proxy exposing only whitelisted pure-compute attributes of a stdlib module."""

    def __init__(self, mod_name: str, exports: dict[str, Any]):
        object.__setattr__(self, "_mod_name", mod_name)
        object.__setattr__(self, "_exports", dict(exports))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name in _BLOCKED_ATTRS:
            raise AttributeError(f"Access to '{name}' on module '{self._mod_name}' is blocked.")
        exports = object.__getattribute__(self, "_exports")
        if name in exports:
            return exports[name]
        raise AttributeError(f"module '{self._mod_name}' has no exposed attribute '{name}'")

    def __setattr__(self, name: str, value: Any) -> None:
        raise ScriptSecurityError(f"Module '{self._mod_name}' is read-only in gui_script.")

    def __delattr__(self, name: str) -> None:
        raise ScriptSecurityError(f"Module '{self._mod_name}' is read-only in gui_script.")

    def __repr__(self) -> str:
        return f"<safe module '{object.__getattribute__(self, '_mod_name')}'>"


def _build_safe_modules(interruptible_sleep_fn: Callable[[float], None]) -> dict[str, _SafeModule]:
    re_exports = {
        k: getattr(re, k)
        for k in (
            "match", "search", "fullmatch", "findall", "finditer", "sub", "subn", "split",
            "compile", "escape", "IGNORECASE", "MULTILINE", "DOTALL", "VERBOSE", "ASCII",
            "UNICODE", "I", "M", "S", "X", "A", "U",
        )
        if hasattr(re, k)
    }
    json_exports = {
        "loads": json.loads,
        "dumps": json.dumps,
        "JSONDecodeError": json.JSONDecodeError,
    }
    math_exports = {
        k: getattr(math, k)
        for k in (
            "sqrt", "ceil", "floor", "fabs", "hypot", "dist", "isclose", "isnan", "isinf",
            "isfinite", "pi", "e", "tau", "inf", "nan", "log", "log10", "log2", "exp",
            "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "degrees", "radians",
            "gcd", "lcm", "prod", "fsum", "trunc", "copysign", "pow", "fmod", "remainder",
        )
        if hasattr(math, k)
    }
    time_exports = {
        "time": time.time,
        "monotonic": time.monotonic,
        "perf_counter": time.perf_counter,
        "sleep": interruptible_sleep_fn,
        "strftime": time.strftime,
        "localtime": time.localtime,
        "gmtime": time.gmtime,
    }
    datetime_exports = {
        "date": datetime.date,
        "time": datetime.time,
        "datetime": datetime.datetime,
        "timedelta": datetime.timedelta,
        "timezone": datetime.timezone,
    }
    collections_exports = {
        "Counter": collections.Counter,
        "defaultdict": collections.defaultdict,
        "deque": collections.deque,
        "OrderedDict": collections.OrderedDict,
    }
    itertools_exports = {
        k: getattr(itertools, k)
        for k in (
            "chain", "islice", "zip_longest", "groupby", "accumulate", "product",
            "permutations", "combinations", "combinations_with_replacement",
            "takewhile", "dropwhile", "filterfalse", "starmap", "pairwise", "batched",
        )
        if hasattr(itertools, k)
    }
    return {
        "re": _SafeModule("re", re_exports),
        "json": _SafeModule("json", json_exports),
        "math": _SafeModule("math", math_exports),
        "time": _SafeModule("time", time_exports),
        "datetime": _SafeModule("datetime", datetime_exports),
        "collections": _SafeModule("collections", collections_exports),
        "itertools": _SafeModule("itertools", itertools_exports),
    }


def _safe_range(*args):
    r = range(*args)
    if len(r) > MAX_RANGE_LEN:
        raise ScriptSecurityError(
            f"range() length {len(r)} exceeds gui_script safety cap ({MAX_RANGE_LEN})."
        )
    return r


def _safe_pow(base, exp, mod=None):
    if isinstance(exp, (int, float)) and abs(exp) > MAX_POW_EXP:
        raise ScriptSecurityError(
            f"Exponent {exp} exceeds gui_script safety cap ({MAX_POW_EXP})."
        )
    return pow(base, exp) if mod is None else pow(base, exp, mod)


def _safe_getattr(obj: Any, name: str, *default):
    if not isinstance(name, str) or name.startswith("_") or name in _BLOCKED_ATTRS:
        raise ScriptSecurityError(f"Access to attribute {name!r} is blocked in gui_script.")
    return getattr(obj, name, *default)


def _safe_hasattr(obj: Any, name: str) -> bool:
    if not isinstance(name, str) or name.startswith("_") or name in _BLOCKED_ATTRS:
        return False
    return hasattr(obj, name)


def _safe_type(*args):
    """Allow 1-arg inspection `type(obj)` while blocking 3-arg dynamic class creation."""
    if len(args) != 1:
        raise ScriptSecurityError(
            "3-argument type(name, bases, dict) class creation is blocked in gui_script sandbox."
        )
    return type(args[0])


def _build_safe_builtins(
    safe_modules: dict[str, _SafeModule],
    stdout_buf: io.StringIO,
) -> dict[str, Any]:
    def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level != 0:
            raise ScriptSecurityError("Relative imports are not allowed in gui_script.")
        root = str(name or "").split(".", 1)[0]
        if str(name) not in safe_modules:
            raise ScriptSecurityError(
                f"Import of module '{name}' is blocked in gui_script. "
                f"Allowed modules: {', '.join(sorted(ALLOWED_MODULES))}."
            )
        mod = safe_modules[root]
        if fromlist:
            for item in fromlist:
                if not isinstance(item, str) or item == "*" or item.startswith("_") or item in _BLOCKED_ATTRS:
                    raise ScriptSecurityError(f"Blocked import item {item!r} from '{name}'.")
                # Validate attribute exists on safe proxy
                getattr(mod, item)
        return mod

    def _safe_print(*args, sep=" ", end="\n"):
        if stdout_buf.tell() >= MAX_STDOUT_CHARS:
            return
        text = str(sep).join(str(a) for a in args) + str(end)
        rem = MAX_STDOUT_CHARS - stdout_buf.tell()
        if rem > 0:
            stdout_buf.write(text[:rem])

    return {
        "__import__": _safe_import,
        "True": True,
        "False": False,
        "None": None,
        "bool": bool,
        "int": int,
        "float": float,
        "str": str,
        "bytes": bytes,
        "list": list,
        "tuple": tuple,
        "dict": dict,
        "set": set,
        "frozenset": frozenset,
        "slice": slice,
        "complex": complex,
        "abs": abs,
        "all": all,
        "any": any,
        "ascii": ascii,
        "bin": bin,
        "callable": callable,
        "chr": chr,
        "divmod": divmod,
        "enumerate": enumerate,
        "filter": filter,
        "format": format,
        "getattr": _safe_getattr,
        "hasattr": _safe_hasattr,
        "hash": hash,
        "hex": hex,
        "isinstance": isinstance,
        "iter": iter,
        "len": len,
        "map": map,
        "max": max,
        "min": min,
        "next": next,
        "oct": oct,
        "ord": ord,
        "pow": _safe_pow,
        "print": _safe_print,
        "range": _safe_range,
        "repr": repr,
        "reversed": reversed,
        "round": round,
        "sorted": sorted,
        "sum": sum,
        "type": _safe_type,
        "zip": zip,
        # Standard Exception subclasses ONLY (never BaseException/SystemExit/KeyboardInterrupt)
        "Exception": Exception,
        "ValueError": ValueError,
        "TypeError": TypeError,
        "KeyError": KeyError,
        "IndexError": IndexError,
        "AttributeError": AttributeError,
        "NameError": NameError,
        "UnboundLocalError": UnboundLocalError,
        "OverflowError": OverflowError,
        "RuntimeError": RuntimeError,
        "LookupError": LookupError,
        "ArithmeticError": ArithmeticError,
        "ZeroDivisionError": ZeroDivisionError,
        "StopIteration": StopIteration,
        "AssertionError": AssertionError,
        "NotImplementedError": NotImplementedError,
        "TimeoutError": TimeoutError,
    }


# ---------------------------------------------------------------------------
# Static AST Validator & Top-Level Return / Bare-Except Transformer
# ---------------------------------------------------------------------------
class _ScriptASTValidatorAndRewriter(ast.NodeTransformer):
    """
    Validates restricted sandbox rules at compile time and performs two ergonomic
    safety rewrites:
      1. Top-level `return <expr>` -> `raise __gui_script_return__(<expr>)` so
         variables remain module-scoped (persistent across turns) while scripts can
         early-return compact JSON values cleanly.
      2. Bare `except:` -> `except Exception:` so user scripts cannot accidentally
         swallow physical Esc, DesktopBusy, timeout, action-limit, or return signals.
    """

    def __init__(self):
        self._func_depth = 0
        self.has_top_level_return = False

    def _check_ident(self, name: str, kind: str = "identifier") -> None:
        if not name or name == "_":
            return
        if name.startswith("_"):
            raise ScriptSecurityError(
                f"Restricted {kind} '{name}' (underscore-prefixed names are blocked in gui_script)."
            )
        if name in _BLOCKED_ATTRS:
            raise ScriptSecurityError(f"Restricted {kind} '{name}' is blocked in gui_script.")

    def visit_ClassDef(self, node: ast.ClassDef):
        raise ScriptSecurityError("Class definitions are not allowed in gui_script.")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        raise ScriptSecurityError("Async functions are not allowed in gui_script.")

    def visit_Await(self, node: ast.Await):
        raise ScriptSecurityError("await is not allowed in gui_script.")

    def visit_AsyncFor(self, node: ast.AsyncFor):
        raise ScriptSecurityError("async for is not allowed in gui_script.")

    def visit_AsyncWith(self, node: ast.AsyncWith):
        raise ScriptSecurityError("async with is not allowed in gui_script.")

    def visit_FunctionDef(self, node: ast.FunctionDef):
        self._check_ident(node.name, "function name")
        for arg in (
            list(node.args.posonlyargs)
            + list(node.args.args)
            + list(node.args.kwonlyargs)
            + ([node.args.vararg] if node.args.vararg else [])
            + ([node.args.kwarg] if node.args.kwarg else [])
        ):
            self._check_ident(arg.arg, "argument name")
        self._func_depth += 1
        try:
            self.generic_visit(node)
        finally:
            self._func_depth -= 1
        return node

    def visit_Lambda(self, node: ast.Lambda):
        for arg in (
            list(node.args.posonlyargs)
            + list(node.args.args)
            + list(node.args.kwonlyargs)
            + ([node.args.vararg] if node.args.vararg else [])
            + ([node.args.kwarg] if node.args.kwarg else [])
        ):
            self._check_ident(arg.arg, "lambda argument")
        self._func_depth += 1
        try:
            self.generic_visit(node)
        finally:
            self._func_depth -= 1
        return node

    def visit_Import(self, node: ast.Import):
        for alias in node.names:
            if alias.name not in ALLOWED_MODULES:
                raise ScriptSecurityError(
                    f"Import of module '{alias.name}' is blocked in gui_script. "
                    f"Allowed modules: {', '.join(sorted(ALLOWED_MODULES))}."
                )
            if alias.asname:
                self._check_ident(alias.asname, "import alias")
        return node

    def visit_ImportFrom(self, node: ast.ImportFrom):
        if node.level and node.level != 0:
            raise ScriptSecurityError("Relative imports are not allowed in gui_script.")
        if not node.module or node.module not in ALLOWED_MODULES:
            raise ScriptSecurityError(
                f"Import from module '{node.module}' is blocked in gui_script. "
                f"Allowed modules: {', '.join(sorted(ALLOWED_MODULES))}."
            )
        for alias in node.names:
            if alias.name == "*":
                raise ScriptSecurityError("Wildcard imports ('from ... import *') are not allowed in gui_script.")
            self._check_ident(alias.name, "imported name")
            if alias.asname:
                self._check_ident(alias.asname, "import alias")
        return node

    def visit_Attribute(self, node: ast.Attribute):
        if node.attr.startswith("_") or node.attr in _BLOCKED_ATTRS:
            hint = " Use f-strings instead of .format()." if node.attr in ("format", "format_map") else ""
            raise ScriptSecurityError(
                f"Attribute access '.{node.attr}' is blocked in gui_script.{hint}"
            )
        return self.generic_visit(node)

    def visit_Name(self, node: ast.Name):
        if node.id != "_" and node.id.startswith("_"):
            raise ScriptSecurityError(
                f"Identifier '{node.id}' (underscore-prefixed) is blocked in gui_script."
            )
        return node

    def visit_Call(self, node: ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in _BLOCKED_BUILTIN_CALLS:
            raise ScriptSecurityError(
                f"Builtin '{node.func.id}()' is blocked in gui_script sandbox."
            )
        return self.generic_visit(node)

    def visit_Global(self, node: ast.Global):
        for nm in node.names:
            self._check_ident(nm, "global variable")
        return node

    def visit_Nonlocal(self, node: ast.Nonlocal):
        for nm in node.names:
            self._check_ident(nm, "nonlocal variable")
        return node

    def visit_ExceptHandler(self, node: ast.ExceptHandler):
        if node.name:
            self._check_ident(node.name, "exception variable")
        if node.type is None:
            # Rewrite bare `except:` -> `except Exception:` so Esc/Timeout/Return are never swallowed
            node.type = ast.Name(id="Exception", ctx=ast.Load())
        return self.generic_visit(node)

    def visit_Try(self, node):
        self.generic_visit(node)
        if node.finalbody:
            # CPython disables tracing if the trace function raises. Recheck
            # before entering cleanup, even in functions saved by a prior run.
            guard = ast.Expr(value=ast.Call(func=ast.Name(id=_FINALLY_CHECK_NAME, ctx=ast.Load()),
                                           args=[], keywords=[]))
            node.finalbody.insert(0, ast.copy_location(guard, node.finalbody[0]))
        return node

    visit_TryStar = visit_Try

    def visit_Return(self, node: ast.Return):
        self.generic_visit(node)
        if self._func_depth == 0:
            self.has_top_level_return = True
            val = node.value if node.value is not None else ast.Constant(value=None)
            return ast.copy_location(
                ast.Raise(
                    exc=ast.Call(
                        func=ast.Name(id=_RETURN_SIG_NAME, ctx=ast.Load()),
                        args=[val],
                        keywords=[],
                    ),
                    cause=None,
                ),
                node,
            )
        return node

    def visit_BinOp(self, node: ast.BinOp):
        self.generic_visit(node)
        if isinstance(node.op, ast.Pow):
            return ast.copy_location(
                ast.Call(
                    func=ast.Name(id="pow", ctx=ast.Load()),
                    args=[node.left, node.right],
                    keywords=[],
                ),
                node,
            )
        return node


def compile_restricted_script(code: str) -> tuple[Any, bool]:
    """Parse, validate, transform, and compile a restricted script. Returns (code_obj, captures_last_expr)."""
    if not isinstance(code, str):
        raise ScriptSecurityError("Script code must be a string.")
    if len(code) > MAX_CODE_CHARS:
        raise ScriptSecurityError(
            f"Script length ({len(code)} chars) exceeds maximum ({MAX_CODE_CHARS} chars)."
        )
    tree = ast.parse(code, filename=_SCRIPT_FILENAME, mode="exec")
    transformer = _ScriptASTValidatorAndRewriter()
    tree = transformer.visit(tree)

    captures_last_expr = False
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last_expr = tree.body[-1]
        tree.body[-1] = ast.copy_location(
            ast.Assign(
                targets=[ast.Name(id=_LAST_EXPR_VAR, ctx=ast.Store())],
                value=last_expr.value,
            ),
            last_expr,
        )
        captures_last_expr = True

    ast.fix_missing_locations(tree)
    return compile(tree, _SCRIPT_FILENAME, "exec"), captures_last_expr


# ---------------------------------------------------------------------------
# JSON-Safe Value Conversion & Compact Variable Summaries
# ---------------------------------------------------------------------------
def to_json_safe(
    val: Any,
    *,
    max_depth: int = 6,
    max_items: int = 200,
    max_str: int = 8000,
    _depth: int = 0,
) -> Any:
    """Convert arbitrary Python script return values into bounded JSON-safe structures."""
    if val is None or isinstance(val, (bool, int)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else str(val)
    if isinstance(val, str):
        if len(val) > max_str:
            return val[: max_str - 16] + f"…[+{len(val) - max_str + 16} chars]"
        return val
    if isinstance(val, (datetime.datetime, datetime.date, datetime.time)):
        return val.isoformat()
    if isinstance(val, datetime.timedelta):
        return val.total_seconds()
    if isinstance(val, bytes):
        return f"<bytes len={len(val)}>"
    if _depth >= max_depth:
        return repr(val)[:200]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for i, (k, v) in enumerate(dict.items(val)):
            if i >= max_items:
                out["__truncated__"] = f"+{len(val) - max_items} keys"
                break
            out[str(k)] = to_json_safe(
                v, max_depth=max_depth, max_items=max_items, max_str=max_str, _depth=_depth + 1
            )
        return out
    if isinstance(val, (list, tuple, set, frozenset, collections.deque)):
        seq = list(val)
        out_list = [
            to_json_safe(
                item, max_depth=max_depth, max_items=max_items, max_str=max_str, _depth=_depth + 1
            )
            for item in seq[:max_items]
        ]
        if len(seq) > max_items:
            out_list.append(f"…[+{len(seq) - max_items} items]")
        return out_list
    return repr(val)[:200]


def _preview_var(val: Any) -> str:
    if val is None or isinstance(val, (bool, int, float)):
        return repr(val)
    if isinstance(val, str):
        s = repr(val)
        return s if len(s) <= 50 else s[:47] + "…'"
    if isinstance(val, list):
        return f"list({len(val)})"
    if isinstance(val, tuple):
        return f"tuple({len(val)})"
    if isinstance(val, set):
        return f"set({len(val)})"
    if isinstance(val, dict):
        keys = list(val.keys())[:4]
        suffix = ", …" if len(val) > 4 else ""
        return f"dict({len(val)}: {', '.join(str(k) for k in keys)}{suffix})"
    if callable(val):
        return "function"
    r = repr(val)
    return r if len(r) <= 50 else r[:47] + "…"


_INTERNAL_NS_KEYS = frozenset({
    "__builtins__",
    "gui",
    _LAST_EXPR_VAR,
    _RETURN_SIG_NAME,
    _FINALLY_CHECK_NAME,
    *ALLOWED_MODULES,
})


def summarize_vars(ns: dict[str, Any], max_vars: int = 30) -> dict[str, str]:
    """Return compact `{var_name: type_or_preview}` summary for user variables in a session."""
    out: dict[str, str] = {}
    for k, v in ns.items():
        if k in _INTERNAL_NS_KEYS or k.startswith("_") or isinstance(v, _SafeModule):
            continue
        out[k] = _preview_var(v)
        if len(out) >= max_vars:
            break
    return out


# ---------------------------------------------------------------------------
# `gui` Facade Injected into Script Namespace
# ---------------------------------------------------------------------------
_READONLY_CLIPBOARD_ACTIONS = frozenset({"get", "get_text", "get_image", "get_html", "get_rtf"})
_READONLY_SYSTEM_ACTIONS = frozenset({
    "list_notifications", "get_volume", "get_brightness", "list_processes", "list_monitors",
})
_READONLY_CDP_ACTIONS = frozenset({
    "discover", "list_tabs", "query_selector", "get_text", "snapshot_form", "snapshot_page", "extract_tables", "wait_for", "network_entries", "console_logs",
})


def _unwrap_ref(ref_or_obj: Any) -> str | None:
    if isinstance(ref_or_obj, str):
        return ref_or_obj
    if isinstance(ref_or_obj, dict):
        for k in ("ref_id", "ref"):
            if isinstance(ref_or_obj.get(k), str) and ref_or_obj[k]:
                return ref_or_obj[k]
    return None


def _unwrap_window_id(wid_or_obj: Any) -> str | None:
    if isinstance(wid_or_obj, str):
        return wid_or_obj
    if isinstance(wid_or_obj, dict):
        for k in ("window_id", "id"):
            v = wid_or_obj.get(k)
            if isinstance(v, str) and v.startswith("w-"):
                return v
    return None


_NO_DIALOG_TARGET = object()
_NO_INPUT_TARGET = object()


def check_paste_args(kwargs):
    if any(kwargs.get(key, 0) is None for key in ("paste_x", "paste_y")):
        raise ValueError("Omit unused paste coordinates instead of passing null.")


def _checked_window_id(value):
    if value is _NO_DIALOG_TARGET:
        return None
    wid = _unwrap_window_id(value)
    if (not wid or not re.fullmatch(r"w-[1-9][0-9]{0,15}", wid)
            or (isinstance(value, dict) and value.get("ok", True) is not True)):
        raise ValueError("Pass a valid window_id or a successful window result.")
    return wid


def _bind_click_points(result, window_id):
    """Keep the source of visual coordinates on the script's own result copies."""
    if not window_id or not isinstance(result, dict):
        return result
    for data in (result, result.get("data")):
        if not isinstance(data, dict):
            continue
        items = [data, data.get("match"), data.get("element")]
        for name in ("matches", "elements", "ocr_elements", "uia_elements"):
            if isinstance(data.get(name), list):
                items.extend(data[name])
        for item in items:
            if isinstance(item, dict) and not _unwrap_ref(item) and any(
                    k in item for k in ("screen_center", "screen_bounds", "clicked_xy", "bounds")):
                item.setdefault("window_id", window_id)
    return result


def _extract_matches(res: Any) -> list[Any]:
    """Extract match/element list from gui_find (`matches` or `first=True` `match`) / gui_ocr_find / gui_find_image."""
    if not isinstance(res, dict):
        return []
    for k in ("matches", "elements", "uia_elements"):
        v = res.get(k)
        if isinstance(v, list):
            return v
    if isinstance(res.get("match"), dict):
        return [res["match"]]
    data = res.get("data")
    if isinstance(data, dict):
        for k in ("matches", "elements"):
            v = data.get(k)
            if isinstance(v, list):
                return v
        if isinstance(data.get("match"), dict):
            return [data["match"]]
    elif isinstance(data, list):
        return data
    return []


def _office_action(method):
    """Forward a typed Office method, preserving which arguments the script supplied."""
    signature = inspect.signature(method)
    params = tuple(signature.parameters.values())[1:]  # skip self

    @functools.wraps(method)
    def invoke(self, *args, **kwargs):
        options = kwargs.get("options")
        for param in params[len(args):]:
            if param.kind != inspect.Parameter.POSITIONAL_OR_KEYWORD or param.default is None:
                continue
            # Required fields and non-None defaults can also be supplied in options.
            if isinstance(options, dict) and param.name in options:
                kwargs.setdefault(param.name, options[param.name])
            elif param.default is not inspect.Parameter.empty:
                kwargs.setdefault(param.name, param.default)
        try:
            fields = signature.bind(self, *args, **kwargs).arguments
        except TypeError as exc:
            raise TypeError(f"{method.__qualname__}() {exc}") from exc
        fields.pop("self")
        fields.update(fields.pop("kwargs", {}))
        return self.call(method.__name__, **fields)

    return invoke


class OfficeFacade:
    """
    Native Windows Office background COM facade mounted at `gui.office` inside `gui_script`.

    Operates on open (including unsaved) or on-demand Excel, Word, and PowerPoint documents
    silently in the background without stealing foreground focus, touching the clipboard,
    or acquiring the exclusive mouse Desktop Lease — while still enforcing `Esc` abort,
    script timeouts, `max_actions`, and `GuiResult` wrapping.
    """

    def __init__(self, gui_facade: "GuiFacade"):
        self._gui = gui_facade

    def call(self, action: str, **kwargs) -> Any:
        action = str(action).strip().lower()
        top_keys = ("file_path", "name", "sheet", "range", "values", "text", "slide_index", "save_as", "visible", "timeout_s")
        top: dict[str, Any] = {}
        opts: dict[str, Any] = {}
        raw_opts = kwargs.pop("options", None)
        if raw_opts is not None:
            if not isinstance(raw_opts, dict):
                raise ValueError("Office options must be a dictionary.")
            opts.update(raw_opts)
            if "visible" in opts:
                kwargs.setdefault("visible", opts.pop("visible"))
        doc_key = {"excel": "workbook", "word": "document", "ppt": "presentation"}.get(action.split("_")[0])
        if doc_key and doc_key in kwargs:
            doc_name = kwargs.pop(doc_key)
            if doc_name is not None and not str(kwargs.get("name") or "").strip():
                kwargs["name"] = doc_name
        for k, v in kwargs.items():
            if v is None:
                # The optional read selector can also come from options.
                if k == "slide_index" and action == "ppt_read":
                    continue
                # Do not interpret a null write selector as an unbounded operation.
                if k in ("visible", "range", "slide_index", "target", "shape_name", "shape_index",
                         "find_text", "replace_text", "match_case", "replace_all", "position"):
                    opts[k] = None
                continue
            if k in top_keys:
                top[k] = v
            else:
                opts[k] = v
        if opts:
            top["options"] = opts
        return self._gui._invoke("office", f"office_{action}", _mutating=False, action=action, **top)

    def status(self) -> Any:
        return self.call("status")

    def list(self) -> Any:
        return self.call("list")

    # --- Excel ---
    def excel_list(self) -> Any:
        return self.call("excel_list")

    @_office_action
    def excel_read(
        self,
        range: str | None = None,
        sheet: str | int | None = None,
        workbook: str | None = None,
        file_path: str | None = None,
        include_formulas: bool = False,
        max_rows: int = 200,
        max_cols: int = 40,
        value_mode: str | None = None,
        start_row: int | None = None,
        visible_only: bool | None = None,
        **kwargs,
    ) -> Any: ...

    @_office_action
    def excel_write(
        self,
        values: Any,
        range: str = "A1",
        sheet: str | int | None = None,
        workbook: str | None = None,
        file_path: str | None = None,
        create_sheet: bool = False,
        autofit: bool = False,
        save_as: str | None = None,
        **kwargs,
    ) -> Any: ...

    @_office_action
    def excel_format(
        self,
        range: str,
        sheet: str | int | None = None,
        workbook: str | None = None,
        file_path: str | None = None,
        bold: bool | None = None,
        italic: bool | None = None,
        font_size: float | None = None,
        font_color: str | None = None,
        bg_color: str | None = None,
        number_format: str | None = None,
        autofit: bool = False,
        save_as: str | None = None,
        **kwargs,
    ) -> Any: ...

    def excel_save(
        self,
        workbook: str | None = None,
        file_path: str | None = None,
        save_as: str | None = None,
        **kwargs,
    ) -> Any:
        return self.call("excel_save", workbook=workbook, file_path=file_path, save_as=save_as, **kwargs)

    # --- Word ---
    def word_list(self) -> Any:
        return self.call("word_list")

    @_office_action
    def word_read(
        self,
        document: str | None = None,
        file_path: str | None = None,
        include_tables: bool = True,
        max_paragraphs: int = 300,
        max_chars: int = 30000,
        start_paragraph: int | None = None,
        **kwargs,
    ) -> Any: ...

    @_office_action
    def word_replace(
        self,
        find_text: str,
        replace_text: str | None = None,
        document: str | None = None,
        file_path: str | None = None,
        match_case: bool = False,
        replace_all: bool = True,
        save_as: str | None = None,
        **kwargs,
    ) -> Any: ...

    @_office_action
    def word_insert(
        self,
        text: str | None = None,
        table_data: list[list[Any]] | None = None,
        position: str = "end",
        anchor_text: str | None = None,
        style: str | None = None,
        bold_header: bool = True,
        document: str | None = None,
        file_path: str | None = None,
        save_as: str | None = None,
        **kwargs,
    ) -> Any: ...

    def word_save(
        self,
        document: str | None = None,
        file_path: str | None = None,
        save_as: str | None = None,
        **kwargs,
    ) -> Any:
        return self.call("word_save", document=document, file_path=file_path, save_as=save_as, **kwargs)

    # --- PowerPoint ---
    def ppt_list(self) -> Any:
        return self.call("ppt_list")

    @_office_action
    def ppt_read(
        self,
        slide_index: int | None = None,
        presentation: str | None = None,
        file_path: str | None = None,
        start_slide: int | None = None,
        max_slides: int | None = None,
        **kwargs,
    ) -> Any: ...

    @_office_action
    def ppt_write(
        self,
        text: str | None = None,
        slide_index: int = 1,
        target: str | None = None,
        shape_index: int | None = None,
        shape_name: str | None = None,
        find_text: str | None = None,
        replace_text: str | None = None,
        presentation: str | None = None,
        file_path: str | None = None,
        save_as: str | None = None,
        **kwargs,
    ) -> Any: ...

    @_office_action
    def ppt_add_slide(
        self,
        title: str | None = None,
        body: str | None = None,
        notes: str | None = None,
        layout: int | None = None,
        position: int | None = None,
        presentation: str | None = None,
        file_path: str | None = None,
        save_as: str | None = None,
        **kwargs,
    ) -> Any: ...

    def ppt_save(
        self,
        presentation: str | None = None,
        file_path: str | None = None,
        save_as: str | None = None,
        **kwargs,
    ) -> Any:
        return self.call("ppt_save", presentation=presentation, file_path=file_path, save_as=save_as, **kwargs)


def _live_method(method):
    """Bound aliases retained by scripts always use the current budget and resources."""
    gesture = method.__name__ in ("press", "mouse_click")
    names = tuple(inspect.signature(method).parameters)[1:] if gesture else ()

    @functools.wraps(method)
    def call(self, *args, **kwargs):
        active = getattr(_ACTIVE_CALL, "facade", None)
        run = active if active is not None else self
        if active is not None and run._halt_payload is not None:
            raise ScriptCancelledError(run._halt_payload)
        abort = None
        if gesture:
            import win32_input
            positional = dict(zip(names, args))
            params = {**positional, **kwargs}
            # An invalid argument list can mention an UP twice. Never let
            # Python's binding error erase a request to release a modifier.
            target = "key" if method.__name__ == "press" else "button"
            if target in positional and target in kwargs and positional[target] != kwargs[target]:
                params["action"] = None  # stop without guessing which input to release
            elif "action" in positional and "action" in kwargs and str(positional["action"]).strip().casefold() == "up":
                params["action"] = "up"
            abort = win32_input.capture_release(run._session_id, method.__name__, params,
                                                guard_gesture=True)
            gui_overlay.task_book().check()
        try:
            result = method(run, *args, **kwargs)
            if abort and isinstance(result, dict) and result.get("ok") is False:
                run._halt_payload = abort()
                raise ScriptCancelledError(run._halt_payload)
            return result
        except (gui_overlay.TargetChangedError, gui_overlay.UserCancelledError) as exc:
            run._halt_payload = dict(exc.payload)
            raise ScriptCancelledError(run._halt_payload) from None
        except (ScriptTimeoutError, ScriptActionLimitError) as exc:
            run._remember_limit(exc)
            raise
        except (ScriptCancelledError, ScriptDesktopBusyError) as exc:
            if run._halt_payload is None:
                run._halt_payload = dict(exc.payload)
            raise
        except Exception as exc:
            if not abort:
                raise
            run._halt_payload = abort()
            raise ScriptCancelledError(run._halt_payload) from exc
    return call


def _bind_live_methods(cls):
    # Redirect before any method reads a cached target, binding or deadline.
    # OfficeFacade delegates through _invoke, so that path is covered too.
    for name, member in list(vars(cls).items()):
        if (name == "_invoke" or not name.startswith("_")) and inspect.isfunction(member):
            setattr(cls, name, _live_method(member))
    return cls


@_bind_live_methods
class GuiFacade:
    """
    Concise desktop automation facade injected as `gui` into `gui_script`.

    Every call enforces:
      - Physical `Esc` / mouse-override check before & after execution;
      - Hard timeout & `max_actions` loop cap;
      - Lazy exclusive Desktop Lease acquisition on first mutating operation +
        heartbeat renewal so read-only scripts never block other sessions;
      - Action telemetry (names & counts ONLY — never raw secrets) for audit.jsonl.
    """

    def __init__(
        self,
        *,
        bindings: dict[str, Callable[..., Any]],
        session_id: str,
        deadline: float,
        timeout_s: float,
        max_actions: int,
        on_before_mutating: Callable[[str, str | None, str | None], None],
        on_check_cancelled: Callable[[], None],
        on_sleep: Callable[[float], None],
        office_facade: Any = None,
    ):
        self._bindings = dict(bindings)
        self._session_id = session_id
        self._deadline = float(deadline)
        self._timeout_s = float(timeout_s)
        self._max_actions = int(max_actions)
        self._on_before_mutating = on_before_mutating
        self._on_check_cancelled = on_check_cancelled
        self._on_sleep = on_sleep
        self._office = office_facade if office_facade is not None else (
            OfficeFacade(self) if "office" in self._bindings else None
        )

        self.action_count: int = 0
        self.mutating_count: int = 0
        self.action_names: list[str] = []
        self.attached_images: list[Any] = []
        self.last_window_id: str | None = None
        self.last_app: str | None = None
        self._halt_payload: dict[str, Any] | None = None
        self._input_count = None
        self._dialog_target = _NO_DIALOG_TARGET
        self._t0 = time.perf_counter()

    @property
    def office(self) -> Any:
        """Native Windows Office background COM facade (`gui.office`)."""
        return self._office

    def _remember_limit(self, exc):
        if self._halt_payload is None:
            code = "SCRIPT_TIMEOUT" if isinstance(exc, ScriptTimeoutError) else "SCRIPT_ACTION_LIMIT"
            self._halt_payload = dict(ok=False, error_code=code, message=str(exc), retryable=False,
                                      do_not_retry=True, partial_execution=bool(self.action_count))

    def _remaining_s(self) -> float:
        return self._deadline - time.monotonic()

    def _pre_call(
        self,
        name: str,
        *,
        mutating: bool = False,
        window_id: str | None = None,
        app: str | None = None,
        wait_ms: float | None = None,
    ) -> None:
        if self._halt_payload is not None:
            raise ScriptCancelledError(self._halt_payload)
        self._on_check_cancelled()
        if time.monotonic() >= self._deadline:
            raise ScriptTimeoutError(self._timeout_s, (time.perf_counter() - self._t0) * 1000.0)
        self._input_count = None
        if self.action_count >= self._max_actions:
            raise ScriptActionLimitError(self._max_actions, name)
        self.action_count += 1
        self.action_names.append(name)
        if not mutating and name not in ("set_task", "status"):
            before_read = self._bindings.get("before_read")
            if before_read is not None:
                before_read(name, wait_ms)
        if window_id and isinstance(window_id, str) and window_id.startswith("w-"):
            self.last_window_id = window_id
        if app and isinstance(app, str) and app.strip():
            self.last_app = app.strip()
        if mutating:
            self.mutating_count += 1
            try:
                self._on_before_mutating(f"script:{name}", window_id, self.last_app)
            except (gui_overlay.TargetChangedError, gui_overlay.DesktopBusyError, gui_overlay.UserCancelledError) as exc:
                self._halt_payload = dict(exc.payload)
                raise ScriptCancelledError(self._halt_payload) from None
        check_dispatch_deadline()
        try:
            gui_overlay.heartbeat(session_id=self._session_id)
        except Exception:
            pass

    def _post_call(self, res: Any, *, input_sent=False) -> Any:
        if isinstance(res, dict) and (res.get("user_interrupted") or res.get("do_not_retry")):
            # A finally block can suppress an exception. Keep the stop condition
            # on the facade for this run, including any partial-write evidence.
            self._halt_payload = dict(res)
            if not res.get("user_interrupted"):
                self._halt_payload.setdefault("error_code", "ACTION_UNCERTAIN")
                self._halt_payload.setdefault("message", "Action not confirmed. Inspect the target before continuing.")
                try:
                    self._on_check_cancelled()
                except ScriptCancelledError as exc:
                    self._halt_payload.update(exc.payload)
            raise ScriptCancelledError(self._halt_payload)
        self._on_check_cancelled()
        if isinstance(res, dict):
            if res.get("desktop_busy"):
                raise ScriptDesktopBusyError(res)
            wid = res.get("window_id") or res.get("activated_window_id")
            if isinstance(wid, str) and wid.startswith("w-"):
                self.last_window_id = wid
        if input_sent:
            check_input_deadline()
        elif time.monotonic() >= self._deadline:
            raise ScriptTimeoutError(self._timeout_s, (time.perf_counter() - self._t0) * 1000.0)
        return wrap_result(res)

    def _invoke(
        self,
        binding_key: str,
        action_label: str,
        *,
        _mutating: bool = False,
        _window_id: str | None = None,
        _app: str | None = None,
        **kwargs,
    ) -> Any:
        fn = self._bindings.get(binding_key)
        if fn is None:
            raise RuntimeError(f"GUI capability '{binding_key}' is not available in this runtime.")
        self._pre_call(action_label, mutating=_mutating, window_id=_window_id, app=_app, wait_ms=kwargs.get("ms"))
        try:
            res = fn(**kwargs)
        except (gui_overlay.UserCancelledError, gui_overlay.TargetChangedError) as exc:
            self._halt_payload = dict(exc.payload)
            raise ScriptCancelledError(exc.payload) from None
        except gui_overlay.DesktopBusyError as exc:
            raise ScriptDesktopBusyError(exc.payload) from None
        if binding_key == "smart_input" and isinstance(res, dict) and "issued_count" in res:
            self._input_count = res["issued_count"]
        input_sent = (binding_key in ("press", "mouse_click", "click", "smart_input")
                      or (binding_key == "inspect_point" and kwargs.get("move_to"))
                      or (binding_key in ("ocr_find", "find_image") and kwargs.get("click"))
                      or (binding_key == "clipboard" and kwargs.get("paste_window_id") is not None))
        result = self._post_call(res, input_sent=input_sent)
        if binding_key in ("wait", "wait_impl", "find", "find_image", "ocr_find") and not kwargs.get("screen"):
            _bind_click_points(result, _window_id)
        return result

    # --- Live HUD Task / Status Echo ---
    def set_task(self, text: str) -> Any:
        """Live-update the macro task title displayed on the top HUD pill without taking Desktop Lease."""
        self._pre_call("set_task", mutating=False)
        clean = str(text or "").strip()
        try:
            gui_overlay.set_task(clean, session_id=self._session_id)
        except Exception:
            pass
        return self._post_call({"ok": True, "task": clean})

    def status(self, text: str) -> Any:
        """Live-update the sub-status / current step description on the HUD pill without taking Desktop Lease."""
        self._pre_call("status", mutating=False)
        clean = str(text or "").strip()
        try:
            gui_overlay.set_status(clean, session_id=self._session_id)
        except Exception:
            pass
        return self._post_call({"ok": True, "status_text": clean})

    set_status = status

    # --- Sleep / Wait ---
    def sleep(self, seconds: float) -> None:
        self._pre_call("sleep", mutating=False, wait_ms=float(seconds) * 1000)
        self._on_sleep(float(seconds))

    def wait(self, ms: int | None = None, timeout_ms: int = 10000, **kwargs) -> Any:
        target = kwargs.pop("window_id", _NO_DIALOG_TARGET)
        dialog = kwargs.get("dialog_appear")
        if dialog:
            self._dialog_target = None  # A failed wait must not silently select an unrelated picker.
        if target is None and (ms is not None or any(
                kwargs.get(k) for k in ("ocr_appear", "ocr_gone", "visual_changed", "visual_stable"))):
            target = _NO_DIALOG_TARGET
        wid = _checked_window_id(target)
        rem_s = self._remaining_s()
        if rem_s <= 0:
            raise ScriptTimeoutError(self._timeout_s, (time.perf_counter() - self._t0) * 1000.0)
        rem_ms = int(rem_s * 1000.0)
        if ms is not None:
            ms_int = max(0, int(ms))
            if ms_int > rem_ms:
                # Sleep until deadline then raise ScriptTimeoutError cleanly
                self._pre_call("wait", mutating=False, window_id=wid)
                self._on_sleep(ms_int / 1000.0)
                return wrap_result({"ok": True, "waited_ms": ms_int})
        eff_timeout = max(100, min(30000, int(timeout_ms), max(100, rem_ms)))
        result = self._invoke(
            "wait",
            "wait",
            _mutating=False,
            _window_id=wid,
            ms=ms,
            timeout_ms=eff_timeout,
            window_id=wid,
            **kwargs,
        )
        if dialog and isinstance(result, dict) and result.get("ok"):
            self._dialog_target = _unwrap_window_id(result)
        return result

    # --- Windows & Overview ---
    def list_windows(
        self,
        app: str | None = None,
        include_context: bool = True,
        include_cdp: bool = False,
    ) -> Any:
        return self._invoke(
            "list_windows",
            "list_windows",
            _mutating=False,
            _app=app,
            app=app,
            include_context=include_context,
            include_cdp=include_cdp,
            session_id=self._session_id,
        )

    def windows(self, app: str | None = None) -> list[GuiResult]:
        res = self.list_windows(app=app, include_context=False, include_cdp=False)
        return list(res.get("windows") or []) if isinstance(res, dict) else []

    def window_action(self, action: str, window_id: Any = None, app: str | None = None, **kwargs) -> Any:
        wid = _unwrap_window_id(window_id)
        return self._invoke(
            "window_action",
            f"window_{action}",
            _mutating=True,
            _window_id=wid,
            _app=app,
            action=action,
            window_id=wid,
            app=app,
            session_id=self._session_id,
            **kwargs,
        )

    def launch(self, app: str, args: list[str] | None = None, url: str | None = None, wait_ms: int = 8000, as_admin: bool = False) -> Any:
        return self.window_action("launch", app=app, args=args, url=url, wait_ms=wait_ms, as_admin=as_admin)

    def focus(self, window_id: Any) -> Any:
        return self.window_action("focus", window_id=window_id)

    def close(self, window_id: Any) -> Any:
        return self.window_action("close", window_id=window_id)

    # --- Perception: UIA, OCR, Text, Screenshot, Annotate, Image, Point ---
    def snapshot(self, window_id: Any = None, **kwargs) -> Any:
        wid = _unwrap_window_id(window_id)
        if kwargs.get("root") is not None:
            root = _unwrap_ref(kwargs["root"])
            if not root:
                raise ValueError("root must be an observed ref or element.")
            kwargs["root"] = root
        return self._invoke("snapshot", "snapshot", _mutating=False, _window_id=wid, window_id=wid, **kwargs)

    def find(self, window_id: Any = None, **kwargs) -> Any:
        wid = _unwrap_window_id(window_id)
        if kwargs.get("root") is not None:
            root = _unwrap_ref(kwargs["root"])
            if not root:
                raise ValueError("root must be an observed ref or element.")
            kwargs["root"] = root
        if "timeout_ms" in kwargs and kwargs["timeout_ms"] is not None:
            kwargs["timeout_ms"] = max(1000, min(60000, int(kwargs["timeout_ms"])))
        return self._invoke("find", "find", _mutating=False, _window_id=wid, window_id=wid, **kwargs)

    def find_one(self, window_id: Any = None, **kwargs) -> GuiResult | None:
        kwargs.setdefault("first", False)
        kwargs.setdefault("limit", 1)
        res = self.find(window_id=window_id, **kwargs)
        if not isinstance(res, dict) or not res.get("ok"):
            return None
        matches = _extract_matches(res)
        if matches:
            return wrap_result(matches[0])
        if res.get("ref_id"):
            return wrap_result(res)
        return None

    def get(self, ref: Any = None, property: str = "text", window_id: Any = None,
            action: str = "get", app: str | None = None) -> Any:
        r_str = _unwrap_ref(ref)
        if not r_str and action != "list-surfaces":
            raise ValueError("gui.get requires a valid ref string or element dict.")
        wid = _unwrap_window_id(window_id)
        options = {"action": action} if action != "get" else {}
        if app is not None:
            options["app"] = app
        return self._invoke("get", "get", _mutating=False, _window_id=wid, ref=r_str,
                            property=property, window_id=wid, **options)

    def extract_text(self, window_id: Any = None, scroll_pages: int = 1, **kwargs) -> Any:
        wid = _unwrap_window_id(window_id)
        pages = max(1, min(10, int(scroll_pages or 1)))
        # The first UIA read can already contain the full document. Actual
        # paging enters the shared foreground guard through gui_scroll.
        return self._invoke(
            "extract_text",
            "extract_text",
            _mutating=False,
            _window_id=wid,
            window_id=wid,
            scroll_pages=pages,
            **kwargs,
        )

    def ocr_find(self, query: str, window_id: Any = _NO_INPUT_TARGET, click: bool = False, **kwargs) -> Any:
        if (
            isinstance(query, str)
            and query.startswith("w-")
            and isinstance(window_id, str)
            and not window_id.startswith("w-")
        ):
            query, window_id = window_id, query
        if type(click) is not bool or type(kwargs.get("screen", False)) is not bool:
            raise ValueError("Use boolean screen and click.")
        wid = None
        if window_id is not _NO_INPUT_TARGET and (click or window_id is not None):
            wid = _checked_window_id(window_id)
            if click and kwargs.get("screen"):
                raise ValueError("Choose a window or screen for OCR clicks.")
        return self._invoke(
            "ocr_find",
            "ocr_click" if click else "ocr_find",
            _mutating=bool(click),
            _window_id=wid,
            query=query,
            window_id=wid,
            click=click,
            **kwargs,
        )

    def ocr_one(self, query: str, window_id: Any = None, **kwargs) -> GuiResult | None:
        if (
            isinstance(query, str)
            and query.startswith("w-")
            and isinstance(window_id, str)
            and not window_id.startswith("w-")
        ):
            query, window_id = window_id, query
        kwargs.pop("click", None)
        res = self.ocr_find(query=query, window_id=window_id, click=False, **kwargs)
        if not isinstance(res, dict) or not res.get("ok"):
            return None
        matches = _extract_matches(res)
        return wrap_result(matches[0]) if matches else None

    def ocr_click(
        self,
        query: str,
        window_id: Any = _NO_INPUT_TARGET,
        *,
        lang: str = "both",
        index: int = 0,
        screen: bool = False,
        region: list[int] | None = None,
        monitor_index: int = 0,
        button: str = "left",
        count: int = 1,
        modifiers: list[str] | None = None,
        offset_x: int = 0,
        offset_y: int = 0,
        timeout_ms: int = 0,
        ensure_active: bool = True,
    ) -> Any:
        if (
            isinstance(query, str)
            and query.startswith("w-")
            and isinstance(window_id, str)
            and not window_id.startswith("w-")
        ):
            query, window_id = window_id, query
        if type(screen) is not bool or (screen and window_id is not _NO_INPUT_TARGET):
            raise ValueError("Choose a window or screen for OCR clicks.")
        wid = None if window_id is _NO_INPUT_TARGET else _checked_window_id(window_id)
        if any(type(n) is not int for n in (index, monitor_index, offset_x, offset_y)):
            raise ValueError("Use integer OCR indices and offsets.")
        idx = index
        eff_idx = max(0, idx)
        if int(timeout_ms or 0) > 0:
            if eff_idx > 0 and "wait_impl" in self._bindings:
                rem_s = self._remaining_s()
                if rem_s <= 0:
                    raise ScriptTimeoutError(self._timeout_s, (time.perf_counter() - self._t0) * 1000.0)
                eff_timeout = max(100, min(30000, int(timeout_ms), max(100, int(rem_s * 1000.0))))
                w_res = self._invoke(
                    "wait_impl",
                    "wait",
                    _mutating=False,
                    _window_id=None if screen else wid,
                    ocr_appear=query,
                    window_id=None if screen else wid,
                    screen=screen,
                    timeout_ms=eff_timeout,
                    lang=lang,
                    region=region,
                    monitor_index=monitor_index,
                    _ocr_index=eff_idx,
                )
            else:
                w_res = self.wait(
                    ocr_appear=query,
                    window_id=None if screen else wid,
                    screen=screen,
                    timeout_ms=int(timeout_ms),
                    lang=lang,
                    region=region,
                    monitor_index=monitor_index,
                )
            if not isinstance(w_res, dict) or not w_res.get("ok"):
                return w_res
            matches = _extract_matches(w_res) or ([w_res["match"]] if w_res.get("match") else [])
            if eff_idx > 0 and len(matches) <= eff_idx and "wait_impl" not in self._bindings:
                f_res = self.ocr_find(
                    query=query,
                    window_id=None if screen else wid,
                    lang=lang,
                    index=eff_idx,
                    click=False,
                    screen=screen,
                    region=region,
                    monitor_index=monitor_index,
                )
                if isinstance(f_res, dict) and f_res.get("ok"):
                    matches = _extract_matches(f_res)
        else:
            f_res = self.ocr_find(
                query=query,
                window_id=None if screen else wid,
                lang=lang,
                index=eff_idx,
                click=False,
                screen=screen,
                region=region,
                monitor_index=monitor_index,
            )
            if not isinstance(f_res, dict) or not f_res.get("ok"):
                return f_res
            matches = _extract_matches(f_res)
        if not 0 <= idx < len(matches):
            return wrap_result({
                "ok": False,
                "query": query,
                "match_count": len(matches),
                "error": f"No OCR match at index {idx} for {query!r} (found {len(matches)}).",
            })
        chosen = matches[idx]
        if wid:
            chosen = dict(chosen, window_id=wid)
        cx = int(chosen["screen_center"][0]) + int(offset_x or 0)
        cy = int(chosen["screen_center"][1]) + int(offset_y or 0)
        c_res = self.mouse_click(
            cx,
            cy,
            window_id=window_id,
            button=button,
            count=count,
            modifiers=modifiers,
            action="click",
            ensure_active=ensure_active,
        )
        return wrap_result({
            "ok": bool(c_res.get("ok", True)) if isinstance(c_res, dict) else True,
            "query": query,
            "match": chosen,
            "clicked_xy": [cx, cy],
            "click_result": c_res,
            **({"window_id": wid} if wid else {}),
        })

    def find_image(self, template_path: str, window_id: Any = _NO_INPUT_TARGET, click: bool = False, **kwargs) -> Any:
        wid = None
        if window_id is not _NO_INPUT_TARGET and (click or window_id is not None):
            wid = _checked_window_id(window_id)
        if type(click) is not bool or type(kwargs.get("screen", False)) is not bool:
            raise ValueError("Use boolean screen and click.")
        if click and wid and kwargs.get("screen"):
            raise ValueError("Choose a window or screen for image clicks.")
        return self._invoke(
            "find_image",
            "find_image_click" if click else "find_image",
            _mutating=bool(click),
            _window_id=wid,
            template_path=template_path,
            window_id=wid,
            click=click,
            **kwargs,
        )

    def hover_reveal(self, window_id: Any = None, *, ref=None, attach: bool = True, **kwargs) -> Any:
        """Reveal one row by live name, query, ref, or anchor_xy. Attach its detail when changed."""
        wid = _unwrap_window_id(window_id)
        fn = self._bindings.get("hover_reveal")
        if fn is None:
            raise RuntimeError("hover_reveal is not available.")
        self._pre_call("hover_reveal", mutating=True, window_id=wid)
        try:
            meta, content = fn(window_id=wid, ref=_unwrap_ref(ref), **kwargs)
        except gui_overlay.UserCancelledError as exc:
            raise ScriptCancelledError(exc.payload) from None
        except gui_overlay.DesktopBusyError as exc:
            raise ScriptDesktopBusyError(exc.payload) from None
        if attach and content is not None and len(self.attached_images) < MAX_ATTACHED_IMAGES:
            meta = dict(meta, image_index=len(self.attached_images))
            self.attached_images.append(content)
        return self._post_call(meta)

    def inspect_point(self, x: int | None = None, y: int | None = None, move_to: bool = False, **kwargs) -> Any:
        if any(v is not None and type(v) not in (int, float) for v in (x, y)):
            raise ValueError("Point coordinates must be numbers.")
        return self._invoke(
            "inspect_point",
            "inspect_point",
            _mutating=bool(move_to),
            x=None if x is None else int(round(x)),
            y=None if y is None else int(round(y)),
            move_to=move_to,
            **kwargs,
        )

    def screenshot(self, window_id: Any = None, attach: bool = True, **kwargs) -> Any:
        wid = _unwrap_window_id(window_id)
        fn = self._bindings.get("screenshot_raw")
        if fn is None:
            raise RuntimeError("screenshot capability is not available.")
        self._pre_call("screenshot", mutating=False, window_id=wid)
        try:
            meta, img_content = fn(window_id=wid, **kwargs)
        except gui_overlay.UserCancelledError as exc:
            raise ScriptCancelledError(exc.payload) from None
        except gui_overlay.DesktopBusyError as exc:
            raise ScriptDesktopBusyError(exc.payload) from None
        if attach and img_content is not None and len(self.attached_images) < MAX_ATTACHED_IMAGES:
            if isinstance(meta, dict):
                meta = dict(meta)
                meta["image_index"] = len(self.attached_images)
            self.attached_images.append(img_content)
        return self._post_call(meta)

    def annotate(self, window_id: Any = None, attach: bool = True, **kwargs) -> Any:
        wid = _unwrap_window_id(window_id)
        fn = self._bindings.get("annotate_raw")
        if fn is None:
            raise RuntimeError("annotate capability is not available.")
        self._pre_call("annotate", mutating=False, window_id=wid)
        try:
            meta, img_content = fn(window_id=wid, **kwargs)
        except gui_overlay.UserCancelledError as exc:
            raise ScriptCancelledError(exc.payload) from None
        except gui_overlay.DesktopBusyError as exc:
            raise ScriptDesktopBusyError(exc.payload) from None
        if attach and img_content is not None and len(self.attached_images) < MAX_ATTACHED_IMAGES:
            if isinstance(meta, dict):
                meta = dict(meta)
                meta["image_index"] = len(self.attached_images)
            self.attached_images.append(img_content)
        return _bind_click_points(self._post_call(meta), None if kwargs.get("screen") else wid)

    # --- Actions: UIA, Mouse, Keyboard, Input, Scroll, Drag ---
    def click(
        self,
        ref: Any = None,
        window_id: Any = _NO_INPUT_TARGET,
        *,
        x: int | float | None = None,
        y: int | float | None = None,
        name: str | None = None,
        role: str | None = None,
        native_id: str | None = None,
        exact: bool = False,
        match_index: int = 0,
        button: str = "left",
        count: int = 1,
        modifiers: list[str] | None = None,
        ensure_active: bool = True,
    ) -> Any:
        # Ergonomic overload: gui.click(x, y) or gui.click(x=..., y=...) -> mouse_click!
        if (
            isinstance(ref, (int, float))
            and not isinstance(ref, bool)
            and isinstance(window_id, (int, float))
            and not isinstance(window_id, bool)
        ):
            if any(v is not None for v in (x, y, name, role, native_id)):
                raise ValueError("Specify one click target.")
            return self.mouse_click(
                int(round(ref)),
                int(round(window_id)),
                button=button,
                count=count,
                modifiers=modifiers,
                ensure_active=ensure_active,
            )
        if x is not None or y is not None:
            if ref is not None or any(v is not None for v in (name, role, native_id)):
                raise ValueError("Choose coordinates or a control, not both.")
            return self.mouse_click(
                x, y,
                window_id=window_id,
                button=button,
                count=count,
                modifiers=modifiers,
                ensure_active=ensure_active,
            )
        if isinstance(ref, dict):
            if ref.get("ok", True) is not True:
                raise ValueError("Cannot click a failed result.")
            if "window_id" in ref:
                target = _checked_window_id(ref["window_id"])
                if window_id is not _NO_INPUT_TARGET and _checked_window_id(window_id) != target:
                    raise ValueError("The result belongs to another window.")
                window_id = target
        wid = None if window_id is _NO_INPUT_TARGET else _checked_window_id(window_id)
        r_str = _unwrap_ref(ref)
        if not r_str and any(v is not None for v in (name, role, native_id)):
            f_res = self.find(
                window_id=wid,
                name=name,
                role=role,
                native_id=native_id,
                exact=exact,
                first=False,
                limit=max(1, int(match_index or 0) + 1),
            )
            matches = _extract_matches(f_res)
            idx = int(match_index or 0)
            if not (isinstance(f_res, dict) and f_res.get("ok")) or not 0 <= idx < len(matches):
                return wrap_result({
                    "ok": False,
                    "error": f"Could not locate UIA element (name={name!r}, role={role!r}, native_id={native_id!r}).",
                })
            r_str = _unwrap_ref(matches[idx])
        if not r_str and isinstance(ref, dict):
            # Polymorphic element click: OCR / image-match dicts have screen_center/bounds without ref_id
            cx, cy, _, _ = _extract_xy_wh(ref)
            if cx is not None and cy is not None:
                return self.mouse_click(
                    cx,
                    cy,
                    window_id=window_id,
                    button=button,
                    count=count,
                    modifiers=modifiers,
                    ensure_active=ensure_active,
                )
        if not r_str:
            raise ValueError(
                "gui.click requires a ref/element dict, numeric (x, y) coordinates, or name/role/native_id locator."
            )
        return self._invoke("click", "click", _mutating=True, _window_id=wid, ref=r_str, window_id=wid)

    def check(self, ref: Any, checked: bool = True, window_id: Any = None) -> Any:
        r_str = _unwrap_ref(ref)
        if not r_str:
            raise ValueError("gui.check requires a valid ref string or element dict.")
        wid = _unwrap_window_id(window_id)
        return self._invoke("check", "check", _mutating=True, _window_id=wid, ref=r_str, checked=checked, window_id=wid)

    def interact(self, action: str, ref: Any = None, window_id: Any = None, **kwargs) -> Any:
        r_str = _unwrap_ref(ref) if ref is not None else None
        wid = _unwrap_window_id(window_id)
        if action == "clear":
            if not r_str or not r_str.strip() or (isinstance(ref, dict) and ref.get("ok", True) is not True):
                raise ValueError("Clear requires a successful control result or ref.")
            if window_id is not None:
                wid = _checked_window_id(window_id)
        return self._invoke(
            "interact",
            f"interact_{action}",
            _mutating=True,
            _window_id=wid,
            action=action,
            ref=r_str,
            window_id=wid,
            **kwargs,
        )

    def mouse_click(
        self,
        x: int,
        y: int,
        window_id: Any = _NO_INPUT_TARGET,
        button: str = "left",
        count: int = 1,
        modifiers: list[str] | None = None,
        action: str = "click",
        ensure_active: bool = True,
    ) -> Any:
        if type(x) not in (int, float) or type(y) not in (int, float):
            raise ValueError("Mouse coordinates must be numbers.")
        wid = None if window_id is _NO_INPUT_TARGET else _checked_window_id(window_id)
        return self._invoke(
            "mouse_click",
            f"mouse_{action}",
            _mutating=True,
            _window_id=wid,
            x=int(round(x)),
            y=int(round(y)),
            window_id=wid,
            button=button,
            count=count,
            modifiers=modifiers,
            action=action,
            ensure_active=ensure_active,
            session_id=self._session_id,
        )

    def press(
        self,
        key: str,
        window_id: Any = _NO_INPUT_TARGET,
        force: bool = False,
        action: str = "press",
        repeat: int = 1,
        hold_ms: int = 0,
        ensure_active: bool = True,
    ) -> Any:
        wid = None if window_id is _NO_INPUT_TARGET else _checked_window_id(window_id)
        return self._invoke(
            "press",
            "key_up" if action == "up" else "press",
            _mutating=True,
            _window_id=wid,
            key=key,
            window_id=wid,
            force=force,
            action=action,
            repeat=repeat,
            hold_ms=hold_ms,
            ensure_active=ensure_active,
            session_id=self._session_id,
        )

    def input(
        self,
        text: Any = _NO_INPUT_TARGET,
        *targets: Any,
        window_id: Any = _NO_INPUT_TARGET,
        ref: Any = _NO_INPUT_TARGET,
        name: str | None = None,
        role: str | None = None,
        native_id: str | None = None,
        exact: bool = False,
        match_index: int = 0,
        value: str | None = None,
        **kwargs,
    ) -> Any:
        # Ergonomic overloads commonly written by models:
        #   1) gui.input(elem_dict, "hello") -> ref=elem_dict, text="hello"
        #   2) gui.input("w-12345", "hello") or gui.input("w-12345", value="hello") -> window_id="w-12345"
        #   3) gui.input("hello", window_id=wid, name="搜索框") -> auto-locate ref first!
        if len(targets) > 2 or (targets and window_id is not _NO_INPUT_TARGET) or (
                len(targets) == 2 and ref is not _NO_INPUT_TARGET):
            raise ValueError("Choose one window and one input ref.")
        if len(targets) == 2:
            ref = targets[1]
        if text is None:
            raise ValueError("Input text or element is missing.")
        eff_text = None if text is _NO_INPUT_TARGET else text
        eff_wid = targets[0] if targets else (None if window_id is _NO_INPUT_TARGET else window_id)
        eff_ref = None if ref is _NO_INPUT_TARGET else ref
        if isinstance(eff_text, dict) and _unwrap_ref(eff_text):
            if eff_ref is not None:
                raise ValueError("Choose one input ref.")
            eff_ref = eff_text
            eff_text = value
            if targets and value is None and isinstance(eff_wid, str) and not eff_wid.startswith("w-"):
                eff_text, eff_wid = eff_wid, None
        elif isinstance(eff_text, str) and eff_text.startswith("w-") and eff_ref is None:
            if value is not None:
                if eff_wid is not None:
                    raise ValueError("Choose one window for input.")
                eff_wid = eff_text
                eff_text = value
            elif targets and isinstance(eff_wid, str) and not eff_wid.startswith("w-"):
                eff_wid, eff_text = eff_text, eff_wid
        elif eff_text is not None and value is not None:
            raise ValueError("Choose one input payload, text or value.")
        if eff_text is None and value is not None:
            eff_text = value
        if not isinstance(eff_text, str):
            raise ValueError("gui.input requires a string `text` argument.")

        wid = _unwrap_window_id(eff_wid)
        if eff_wid is not None and (not wid or not wid.strip() or
                (isinstance(eff_wid, dict) and eff_wid.get("ok", True) is not True)):
            raise ValueError("gui.input requires a valid window.")
        by_name = any(v is not None for v in (name, role, native_id))
        by_point = kwargs.get("x") is not None or kwargs.get("y") is not None
        if sum((by_name, by_point, eff_ref is not None)) > 1:
            raise ValueError("Choose one input target.")
        if by_name:
            if type(match_index) is not int or match_index < 0:
                raise ValueError("match_index must be a nonnegative integer.")
            if any(v is not None and (not isinstance(v, str) or not v.strip()) for v in (name, role, native_id)):
                raise ValueError("Input locators must be nonempty strings.")
            f_res = self.find(
                window_id=wid,
                name=name,
                role=role,
                native_id=native_id,
                exact=exact,
                first=False,
                limit=match_index + 1,
            )
            matches = _extract_matches(f_res)
            if not isinstance(f_res, dict) or f_res.get("ok") is not True or match_index >= len(matches):
                raise ValueError("Input control not found. Refresh the target.")
            eff_ref = matches[match_index]
        r_str = _unwrap_ref(eff_ref)
        # An explicit ref can be the None returned by find_one. Never type at the caret on a miss.
        if by_name or eff_ref is not None or (ref is None and not by_point):
            if not r_str or not r_str.strip() or (isinstance(eff_ref, dict) and eff_ref.get("ok", True) is not True):
                raise ValueError("Input requires an observed control ref.")
        return self._invoke(
            "smart_input",
            "input",
            _mutating=True,
            _window_id=wid,
            text=eff_text,
            window_id=wid,
            ref=r_str,
            session_id=self._session_id,
            **kwargs,
        )

    smart_input = input

    def scroll(
        self,
        *args,
        direction: str | None = None,
        amount: int | None = None,
        window_id: Any = _NO_INPUT_TARGET,
        ref: Any = _NO_INPUT_TARGET,
        **kwargs,
    ) -> Any:
        # Support both `gui.scroll("down", 5, window_id=wid)` AND `gui.scroll(wid, "down", 5)` / `gui.scroll(wid, direction="down")`
        pos = list(args)
        if pos and window_id is _NO_INPUT_TARGET:
            cand_wid = _unwrap_window_id(pos[0])
            if cand_wid and cand_wid.startswith("w-"):
                window_id = _checked_window_id(pos[0])
                pos.pop(0)
        if pos and direction is None:
            direction = str(pos.pop(0))
        if pos and amount is None:
            amount = pos.pop(0)
        if pos and window_id is _NO_INPUT_TARGET:
            window_id = pos.pop(0)
        if pos:
            raise ValueError("Unexpected scroll argument. Pass a control as ref=.")
        if "x" in kwargs or "y" in kwargs:
            if type(kwargs.get("x")) is not int or type(kwargs.get("y")) is not int:
                raise ValueError("Pass both integer coordinates x and y.")
        eff_dir = "down" if direction is None else str(direction)
        eff_amt = 3 if amount is None else amount
        wid = _checked_window_id(window_id) if window_id is not _NO_INPUT_TARGET else None
        r_str = None
        if ref is not _NO_INPUT_TARGET:
            r_str = _unwrap_ref(ref)
            if not r_str or not r_str.strip() or (isinstance(ref, dict) and ref.get("ok", True) is not True):
                raise ValueError("Scroll requires a successful control result or ref.")
        return self._invoke(
            "scroll",
            "scroll",
            _mutating=True,
            _window_id=wid,
            direction=eff_dir,
            amount=eff_amt,
            window_id=wid,
            ref=r_str,
            **kwargs,
        )

    def drag(
        self,
        from_x: int | None = None,
        from_y: int | None = None,
        to_x: int | None = None,
        to_y: int | None = None,
        *,
        from_ref: Any = _NO_INPUT_TARGET,
        to_ref: Any = _NO_INPUT_TARGET,
        window_id: Any = _NO_INPUT_TARGET,
        duration_ms: int = 320,
        path: list[list[int]] | None = None,
        button: str = "left",
        modifiers: list[str] | None = None,
    ) -> Any:
        def control(value):
            if value is _NO_INPUT_TARGET:
                return None
            if isinstance(value, dict) and "ref_id" in value and "ref" in value and value["ref_id"] != value["ref"]:
                raise ValueError("Conflicting drag control references.")
            ref = _unwrap_ref(value)
            if not ref or not ref.strip() or (isinstance(value, dict) and value.get("ok", True) is not True):
                raise ValueError("Drag requires a successful control result or ref.")
            return ref

        def coord(value):
            if value is None:
                return None
            if type(value) not in (int, float):
                raise ValueError("Use numeric drag coordinates.")
            return int(round(value))

        wid = None if window_id is _NO_INPUT_TARGET else _checked_window_id(window_id)
        return self._invoke(
            "drag",
            "drag",
            _mutating=True,
            _window_id=wid,
            from_x=coord(from_x),
            from_y=coord(from_y),
            to_x=coord(to_x),
            to_y=coord(to_y),
            from_ref=control(from_ref),
            to_ref=control(to_ref),
            window_id=wid,
            duration_ms=duration_ms,
            path=path,
            button=button,
            modifiers=modifiers,
        )

    # --- Clipboard, System, CDP ---
    def clipboard(self, action: str = "get", **kwargs) -> Any:
        check_paste_args(kwargs)
        is_mut = str(action).strip().lower() not in _READONLY_CLIPBOARD_ACTIONS
        return self._invoke("clipboard", f"clipboard_{action}", _mutating=is_mut, action=action, **kwargs)

    def clipboard_get(self) -> Any:
        return self.clipboard("get_text")

    def clipboard_set(self, text: str) -> Any:
        return self.clipboard("set_text", text=text)

    def system(self, action: str, **kwargs) -> Any:
        is_mut = str(action).strip().lower() not in _READONLY_SYSTEM_ACTIONS
        return self._invoke("system", f"system_{action}", _mutating=is_mut, action=action, **kwargs)

    def handle_file_dialog(
        self,
        file_path: str | None = None,
        *,
        file_paths: list[str] | str | None = None,
        window_id: Any = _NO_DIALOG_TARGET,
        timeout_ms: int = 5000,
        confirm: bool = True,
    ) -> Any:
        wid = _checked_window_id(self._dialog_target if window_id is _NO_DIALOG_TARGET else window_id)
        return self._invoke(
            "handle_file_dialog",
            "handle_file_dialog",
            _mutating=True,
            _window_id=wid,
            file_path=file_path,
            file_paths=file_paths,
            window_id=wid,
            timeout_ms=timeout_ms,
            confirm=confirm,
        )

    def cdp(self, action: str, **kwargs) -> Any:
        # Background browser extension/CDP actions do NOT steal mouse/focus or grab Desktop Lease.
        # Only `activate_tab(..., focus_window=True)` foregrounds the browser window and escalates to foreground HUD.
        act_low = str(action).strip().lower()
        params = dict(kwargs)

        if isinstance(params.get("ref"), dict):
            params["ref"] = _unwrap_ref(params["ref"])

        # Forgiving parameter aliases so scripts don't waste a round-trip on intuitive arg names
        for alias in ("js", "script", "code"):
            if alias in params:
                val = params.pop(alias)
                params.setdefault("expression", val)
        for alias in ("files", "file", "file_path", "paths"):
            if alias in params:
                val = params.pop(alias)
                params.setdefault("file_paths", val)
        for alias in ("sel", "css"):
            if alias in params:
                val = params.pop(alias)
                params.setdefault("selector", val)
        if act_low in ("scroll_collect", "extract_tables"):
            for alias in ("max_rows", "maxItems"):
                if alias in params:
                    params.setdefault("max_items", params.pop(alias))
        if act_low == "select_option":
            for alias in ("option", "options", "value", "values"):
                if alias in params:
                    val = params.pop(alias)
                    params.setdefault("option_text", val)
        elif act_low == "set_date":
            for alias in ("date", "dates", "value", "values"):
                if alias in params:
                    val = params.pop(alias)
                    params.setdefault("text", val)
        elif act_low == "navigate":
            if "wait" in params:
                val = params.pop("wait")
                params.setdefault("wait_until", val)
        elif act_low == "wake_tab":
            for alias in ("ttl_ms", "ttl"):
                if alias in params:
                    t_val = params.pop(alias)
                    if "timeout_ms" not in params and isinstance(t_val, (int, float)):
                        params["timeout_ms"] = int(t_val * 1000) if (alias == "ttl" and t_val <= 60) else int(t_val)
        if "timeout" in params:
            t_raw = params.pop("timeout")
            if "timeout_ms" not in params and isinstance(t_raw, (int, float)):
                params["timeout_ms"] = int(t_raw * 1000) if t_raw <= 60 else int(t_raw)

        needs_lease = act_low == "activate_tab" and bool(params.get("focus_window", False))
        return self._invoke("cdp", f"cdp_{action}", _mutating=needs_lease, action=action, **params)


# ---------------------------------------------------------------------------
# Persistent Per-Session Namespace Store
# ---------------------------------------------------------------------------
_SESSIONS_LOCK = threading.RLock()
_SESSIONS: dict[str, dict[str, Any]] = {}
_SESSION_META: dict[str, dict[str, Any]] = {}
_SESSION_RUN_LOCKS: dict[str, threading.RLock] = {}
_SESSION_OWNERS: dict[str, Any] = {}
_SESSION_USERS: dict[str, int] = {}


def _discard_locked(sid):
    _SESSIONS.pop(sid, None)
    _SESSION_META.pop(sid, None)
    _SESSION_OWNERS.pop(sid, None)
    if not _SESSION_USERS.get(sid):
        _SESSION_RUN_LOCKS.pop(sid, None)


def release_namespace(owner):
    """An old run's cleanup must never discard a newer run's state."""
    with _SESSIONS_LOCK:
        if _SESSION_OWNERS.get(owner.session) == owner:
            _discard_locked(owner.session)


@contextmanager
def _acquire_namespace(lock, book, owner, budget):
    """Time queued on another script counts against the same absolute deadline."""
    if budget is None:
        with lock:
            yield
        return
    start, ticks, seconds = budget
    deadline = start + seconds

    def remaining():
        gui_overlay.check_cancelled()
        book.check(owner)
        left = deadline - time.monotonic()
        if left <= 0:
            raise ScriptTimeoutError(seconds, (time.perf_counter() - ticks) * 1000)
        return left

    while not lock.acquire(timeout=min(0.025, remaining())):
        pass
    previous = getattr(_ACTIVE_CALL, "budget", None)
    try:
        remaining()
        _ACTIVE_CALL.budget = budget
        yield
    finally:
        _ACTIVE_CALL.budget = previous
        lock.release()


def script_budget(seconds):
    return (time.monotonic(), time.perf_counter(), max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, float(seconds))))


@contextmanager
def use_namespace(book, owner, *, budget=None):
    sid = owner.session
    book.allow_idle(owner, SESSION_IDLE_TTL_S)
    with book.borrow(("script", owner), owner) as retain:
        with _SESSIONS_LOCK:
            _SESSION_USERS[sid] = _SESSION_USERS.get(sid, 0) + 1
            lock = _get_session_run_lock(sid)
        try:
            # Include reads and resets in the same critical section as writes.
            with _acquire_namespace(lock, book, owner, budget):
                book.check(owner)
                with _SESSIONS_LOCK:
                    if _SESSION_OWNERS.get(sid) not in (None, owner):
                        _discard_locked(sid)
                    _SESSION_OWNERS[sid] = owner
                retain(lambda: release_namespace(owner))
                yield
        finally:
            with _SESSIONS_LOCK:
                _SESSION_USERS[sid] -= 1
                if not _SESSION_USERS[sid]:
                    del _SESSION_USERS[sid]
                _prune_stale_sessions_locked(time.monotonic())


def _prune_stale_sessions_locked(now: float) -> None:
    stale = [
        sid
        for sid, meta in _SESSION_META.items()
        if not _SESSION_USERS.get(sid) and (now - float(meta.get("last_used", now))) > SESSION_IDLE_TTL_S
    ]
    for sid in stale:
        _discard_locked(sid)
    while len(_SESSIONS) > MAX_SESSIONS:
        idle = (s for s in _SESSION_META if not _SESSION_USERS.get(s))
        oldest_sid = min(idle, key=lambda s: float(_SESSION_META[s].get("last_used", 0.0)), default=None)
        if oldest_sid is None:
            break
        _discard_locked(oldest_sid)


def _get_session_run_lock(session_id: str) -> threading.RLock:
    sid = gui_overlay.normalize_session_id(session_id)
    with _SESSIONS_LOCK:
        rl = _SESSION_RUN_LOCKS.get(sid)
        if rl is None:
            rl = threading.RLock()
            _SESSION_RUN_LOCKS[sid] = rl
        return rl


def reset_session(session_id: str | None = None) -> dict[str, Any]:
    sid = gui_overlay.normalize_session_id(session_id)
    with _SESSIONS_LOCK:
        existed = sid in _SESSIONS
        _SESSIONS[sid] = {}
        _SESSION_META[sid] = {"last_used": time.monotonic(), "runs": 0}
    return {"ok": True, "session_id": sid, "reset": True, "had_state": existed, "vars": {}}


def get_session_vars(session_id: str | None = None) -> dict[str, Any]:
    sid = gui_overlay.normalize_session_id(session_id)
    with _SESSIONS_LOCK:
        ns = _SESSIONS.get(sid) or {}
        summary = summarize_vars(ns)
        runs = int((_SESSION_META.get(sid) or {}).get("runs", 0))
    return {
        "ok": True,
        "session_id": sid,
        "runs": runs,
        "var_count": len(summary),
        "vars": summary,
    }


def clear_all_sessions() -> int:
    with _SESSIONS_LOCK:
        n = len(_SESSIONS)
        _SESSIONS.clear()
        _SESSION_META.clear()
        _SESSION_OWNERS.clear()
        for key in tuple(_SESSION_RUN_LOCKS):
            if not _SESSION_USERS.get(key):
                _SESSION_RUN_LOCKS.pop(key)
        return n


# ---------------------------------------------------------------------------
# Main Sandboxed Execution Entrypoint
# ---------------------------------------------------------------------------
def execute_script(
    *,
    code: str,
    session_id: str,
    bindings: dict[str, Callable[..., Any]],
    reset: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_actions: int = DEFAULT_MAX_ACTIONS,
    on_before_mutating: Callable[[str, str | None, str | None], None] | None = None,
    office_facade: Any = None,
) -> dict[str, Any]:
    """
    Execute restricted Python `code` inside `session_id`'s persistent namespace.

    Returns a structured dict containing `ok`, `result`, `stdout`, `vars`,
    `action_count`, `mutating_count`, `action_names`, `attached_images`, `elapsed_ms`,
    and structured error fields (`error_code`, `error`, plus cancel/busy payload).
    """
    sid = gui_overlay.normalize_session_id(session_id)
    start, t0, eff_timeout = getattr(_ACTIVE_CALL, "budget", None) or script_budget(timeout_s)
    deadline = start + eff_timeout
    eff_max_actions = max(MIN_MAX_ACTIONS, min(MAX_MAX_ACTIONS, int(max_actions)))

    run_lock = _get_session_run_lock(sid)
    with run_lock:
        now = time.monotonic()
        with _SESSIONS_LOCK:
            _prune_stale_sessions_locked(now)
            if reset or sid not in _SESSIONS:
                _SESSIONS[sid] = {}
            ns = _SESSIONS[sid]
            meta = _SESSION_META.setdefault(sid, {"last_used": now, "runs": 0})
            meta["last_used"] = now

        stdout_buf = io.StringIO()

        def _check_cancelled() -> None:
            if gui_overlay.is_cancelled():
                try:
                    gui_overlay.check_cancelled()
                except gui_overlay.UserCancelledError as exc:
                    raise ScriptCancelledError(exc.payload) from None
            if not gui_overlay.task_book().valid_call():
                raise ScriptCancelledError({"ok": False, "error_code": "TASK_ENDED", "do_not_retry": True,
                                            "message": "The task ended. Verify earlier actions before continuing."})

        def _interruptible_sleep(seconds: float) -> None:
            dur = max(0.0, float(seconds))
            end_at = time.monotonic() + dur
            while True:
                _check_cancelled()
                now_m = time.monotonic()
                if now_m >= deadline:
                    raise ScriptTimeoutError(eff_timeout, (time.perf_counter() - t0) * 1000.0)
                rem = min(end_at, deadline) - now_m
                if rem <= 0:
                    if time.monotonic() >= deadline and end_at > deadline:
                        raise ScriptTimeoutError(eff_timeout, (time.perf_counter() - t0) * 1000.0)
                    break
                slice_s = min(0.015, rem)
                try:
                    gui_overlay.interruptible_sleep(slice_s)
                except gui_overlay.UserCancelledError as exc:
                    raise ScriptCancelledError(exc.payload) from None

        # Check cancellation before even compiling
        try:
            _check_cancelled()
        except ScriptCancelledError as exc:
            return {
                "ok": False,
                "session_id": sid,
                "error_code": str(exc.payload.get("error_code") or "USER_CANCELLED"),
                "error": str(exc),
                "cancelled_payload": exc.payload,
                "action_count": 0,
                "mutating_count": 0,
                "action_names": [],
                "attached_images": [],
                "vars": summarize_vars(ns),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        # Compile & validate AST
        try:
            compiled, captures_last_expr = compile_restricted_script(code)
        except ScriptSecurityError as exc:
            return {
                "ok": False,
                "session_id": sid,
                "error_code": "SCRIPT_SECURITY_VIOLATION",
                "error": str(exc),
                "action_count": 0,
                "mutating_count": 0,
                "action_names": [],
                "attached_images": [],
                "vars": summarize_vars(ns),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }
        except SyntaxError as exc:
            return {
                "ok": False,
                "session_id": sid,
                "error_code": "SCRIPT_SYNTAX_ERROR",
                "error": f"SyntaxError at line {exc.lineno}: {exc.msg}",
                "action_count": 0,
                "mutating_count": 0,
                "action_names": [],
                "attached_images": [],
                "vars": summarize_vars(ns),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            }

        safe_modules = _build_safe_modules(_active_sleep)
        safe_builtins = _build_safe_builtins(safe_modules, stdout_buf)

        def _noop_mutating(_label: str, _wid: str | None, _app: str | None) -> None:
            return None

        facade = GuiFacade(
            bindings=bindings,
            session_id=sid,
            deadline=deadline,
            timeout_s=eff_timeout,
            max_actions=eff_max_actions,
            on_before_mutating=on_before_mutating or _noop_mutating,
            on_check_cancelled=_check_cancelled,
            on_sleep=_interruptible_sleep,
            office_facade=office_facade,
        )

        # Inject fresh runtime bindings into persistent namespace
        ns["__builtins__"] = safe_builtins
        ns["gui"] = facade
        ns[_RETURN_SIG_NAME] = _ScriptReturnSignal
        ns[_FINALLY_CHECK_NAME] = check_dispatch_deadline
        ns.pop(_LAST_EXPR_VAR, None)
        for mod_name, mod_proxy in safe_modules.items():
            ns[mod_name] = mod_proxy

        # Check only script frames. Native work checks its own dispatch boundaries.
        ticks = 0

        def _trace_fn(frame, event, _arg):
            nonlocal ticks
            if frame.f_code.co_filename != _SCRIPT_FILENAME:
                return None
            if (event == "exception" and facade._halt_payload is None
                    and isinstance(_arg[1], Exception)):
                # A generator return is a traced StopIteration on some CPython
                # versions. Exclude only the instructions which consume it.
                # An explicit next() without a default still fails at CALL.
                if (isinstance(_arg[1], StopIteration) and frame.f_lasti >= 0
                        and opcode.opname[frame.f_code.co_code[frame.f_lasti]]
                        in ("FOR_ITER", "YIELD_FROM", "SEND", "END_SEND")):
                    return _trace_fn
                # Argument unpacking (including duplicate **kwargs) can fail
                # before Python ever invokes the release method. Do not infer
                # the intended receiver from a TypeError or a source string.
                import win32_input
                if win32_input.fence_script_input(sid, gui_overlay.task_book().valid_call):
                    facade._halt_payload = dict(
                        ok=False, error_code="INPUT_PAIR_INTERRUPTED", do_not_retry=True,
                        retryable=False, partial_execution=True,
                        message="An exception interrupted held input. Check the target before continuing.")
            if event in ("line", "call"):
                # Give the hook thread a chance to run in tight Python loops,
                # even on systems with a long scheduler quantum.
                ticks += 1
                if ticks == 16384:
                    ticks = 0
                    gui_overlay.input_signal().wait(.0001)
                    _check_cancelled()
                if gui_overlay.is_cancelled():
                    _check_cancelled()
                if time.monotonic() >= deadline:
                    timeout = ScriptTimeoutError(eff_timeout, (time.perf_counter() - t0) * 1000.0)
                    facade._remember_limit(timeout)
                    raise timeout
            return _trace_fn

        ok = True
        ret_val: Any = None
        error_code: str | None = None
        error_msg: str | None = None
        cancelled_payload: dict[str, Any] | None = None

        def _lazy_resolve_bounds(ref_id: str) -> dict[str, Any] | None:
            fn = bindings.get("get")
            if fn is None:
                return None
            try:
                res = fn(ref=ref_id, property="bounds", window_id=facade.last_window_id)
                if isinstance(res, dict) and res.get("ok"):
                    val = (res.get("data") or {}).get("value") if isinstance(res.get("data"), dict) else res.get("bounds")
                    if isinstance(val, dict):
                        return val
            except Exception:
                return None
            return None

        tid = threading.get_ident()
        prev_resolver = _ACTIVE_BOUNDS_RESOLVER.get(tid)
        _ACTIVE_BOUNDS_RESOLVER[tid] = _lazy_resolve_bounds
        previous = getattr(_ACTIVE_CALL, "facade", None)
        _ACTIVE_CALL.facade = facade
        prev_trace = sys.gettrace()
        sys.settrace(_trace_fn)
        try:
            if reserve := bindings.get("reserve_session"):
                reserve()
            exec(compiled, ns, ns)
            if captures_last_expr and _LAST_EXPR_VAR in ns:
                ret_val = ns.pop(_LAST_EXPR_VAR, None)
        except _ScriptReturnSignal as sig:
            ret_val = sig.value
        except ScriptCancelledError as exc:
            ok = False
            cancelled_payload = exc.payload
            error_code = str(exc.payload.get("error_code") or "USER_CANCELLED")
            error_msg = str(exc)
        except ScriptDesktopBusyError as exc:
            ok = False
            cancelled_payload = exc.payload
            error_code = str(exc.payload.get("error_code") or "DESKTOP_BUSY")
            error_msg = str(exc)
        except ScriptTimeoutError as exc:
            ok = False
            error_code = "SCRIPT_TIMEOUT"
            error_msg = str(exc)
        except ScriptActionLimitError as exc:
            ok = False
            error_code = "SCRIPT_ACTION_LIMIT"
            error_msg = str(exc)
        except ScriptSecurityError as exc:
            ok = False
            error_code = "SCRIPT_SECURITY_VIOLATION"
            error_msg = str(exc)
        except gui_overlay.UserCancelledError as exc:
            ok = False
            cancelled_payload = dict(exc.payload)
            error_code = str(exc.payload.get("error_code") or "USER_CANCELLED")
            error_msg = str(exc)
        except gui_overlay.DesktopBusyError as exc:
            ok = False
            cancelled_payload = dict(exc.payload)
            error_code = str(exc.payload.get("error_code") or "DESKTOP_BUSY")
            error_msg = str(exc)
        except Exception as exc:
            ok = False
            error_code = "SCRIPT_RUNTIME_ERROR"
            tb_lines = [
                ln for ln in traceback.format_exception_only(type(exc), exc)
            ]
            # Find user script line number if available
            tb = exc.__traceback__
            user_lineno = None
            while tb is not None:
                if tb.tb_frame.f_code.co_filename == _SCRIPT_FILENAME:
                    user_lineno = tb.tb_lineno
                tb = tb.tb_next
            prefix = f"Line {user_lineno}: " if user_lineno else ""
            raw_err = "".join(tb_lines).strip()
            # Self-documenting signature hint when a GuiFacade / OfficeFacade method is called with wrong arguments
            sig_hint = ""
            if isinstance(exc, TypeError):
                m_fn = re.search(r"(GuiFacade|OfficeFacade)\.([a-zA-Z0-9_]+)\(\)", raw_err)
                if m_fn:
                    cls_name, meth_name = m_fn.group(1), m_fn.group(2)
                    cls_obj = GuiFacade if cls_name == "GuiFacade" else OfficeFacade
                    prefix_dot = "gui." if cls_name == "GuiFacade" else "gui.office."
                    meth = getattr(cls_obj, meth_name, None)
                    if callable(meth):
                        try:
                            sig = inspect.signature(meth)
                            params = [
                                str(p) for nm, p in sig.parameters.items() if nm != "self"
                            ]
                            sig_hint = f" | Signature: {prefix_dot}{meth_name}({', '.join(params)})"
                        except Exception:
                            pass
            error_msg = prefix + raw_err + sig_hint
        finally:
            sys.settrace(prev_trace)
            _ACTIVE_CALL.facade = previous
            if prev_resolver is None:
                _ACTIVE_BOUNDS_RESOLVER.pop(tid, None)
            else:
                _ACTIVE_BOUNDS_RESOLVER[tid] = prev_resolver
            ns.pop(_LAST_EXPR_VAR, None)
            ns.pop(_RETURN_SIG_NAME, None)
            ns.pop(_FINALLY_CHECK_NAME, None)
            with _SESSIONS_LOCK:
                if sid in _SESSION_META:
                    _SESSION_META[sid]["last_used"] = time.monotonic()
                    _SESSION_META[sid]["runs"] = int(_SESSION_META[sid].get("runs", 0)) + 1

        if ok and facade._halt_payload is None:
            try:
                _check_cancelled()
            except ScriptCancelledError as exc:
                facade._halt_payload = dict(exc.payload)
            if time.monotonic() >= deadline:
                facade._remember_limit(ScriptTimeoutError(eff_timeout, (time.perf_counter() - t0) * 1000.0))
        if facade._halt_payload is not None:
            ok, ret_val = False, None
            cancelled_payload = facade._halt_payload
            error_code = cancelled_payload.get("error_code") or "USER_CANCELLED"
            error_msg = cancelled_payload.get("message") or "Automation stopped."
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        out: dict[str, Any] = {
            "ok": ok,
            "session_id": sid,
            "result": to_json_safe(ret_val),
            "action_count": facade.action_count,
            "mutating_count": facade.mutating_count,
            "action_names": list(facade.action_names),
            "attached_images": list(facade.attached_images),
            "last_window_id": facade.last_window_id,
            "last_app": facade.last_app,
            "vars": summarize_vars(ns),
            "elapsed_ms": elapsed_ms,
        }
        stdout_text = stdout_buf.getvalue()
        if stdout_text:
            out["stdout"] = stdout_text
        if reset:
            out["reset"] = True
        if not ok:
            out["error_code"] = error_code or "SCRIPT_RUNTIME_ERROR"
            out["error"] = error_msg or "Script failed."
        if cancelled_payload is not None:
            out["cancelled_payload"] = cancelled_payload
        return out
