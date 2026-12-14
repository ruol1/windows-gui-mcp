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
import inspect
import io
import itertools
import json
import math
import re
import sys
import threading
import time
import traceback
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
            if name == "value" and dict.__contains__(data, "value"):
                return dict.__getitem__(data, "value")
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
    "discover", "list_tabs", "query_selector", "get_text", "snapshot_form", "wait_for", "network_entries", "console_logs",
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
        top_keys = ("file_path", "name", "sheet", "range", "values", "text", "slide_index", "save_as", "visible", "timeout_s")
        top: dict[str, Any] = {}
        opts: dict[str, Any] = {}
        raw_opts = kwargs.pop("options", None)
        if isinstance(raw_opts, dict):
            opts.update(raw_opts)
        for doc_k in ("workbook", "document", "presentation"):
            if doc_k in kwargs and kwargs[doc_k] is not None and kwargs.get("name") is None:
                kwargs["name"] = kwargs.pop(doc_k)
            else:
                kwargs.pop(doc_k, None)
        for k, v in kwargs.items():
            if v is None:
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
    ) -> Any:
        return self.call(
            "excel_read",
            range=range,
            sheet=sheet,
            workbook=workbook,
            file_path=file_path,
            include_formulas=include_formulas,
            max_rows=max_rows,
            max_cols=max_cols,
            value_mode=value_mode,
            start_row=start_row,
            visible_only=visible_only,
            **kwargs,
        )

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
    ) -> Any:
        return self.call(
            "excel_write",
            values=values,
            range=range,
            sheet=sheet,
            workbook=workbook,
            file_path=file_path,
            create_sheet=create_sheet,
            autofit=autofit,
            save_as=save_as,
            **kwargs,
        )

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
    ) -> Any:
        return self.call(
            "excel_format",
            range=range,
            sheet=sheet,
            workbook=workbook,
            file_path=file_path,
            bold=bold,
            italic=italic,
            font_size=font_size,
            font_color=font_color,
            bg_color=bg_color,
            number_format=number_format,
            autofit=autofit,
            save_as=save_as,
            **kwargs,
        )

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

    def word_read(
        self,
        document: str | None = None,
        file_path: str | None = None,
        include_tables: bool = True,
        max_paragraphs: int = 300,
        max_chars: int = 30000,
        start_paragraph: int | None = None,
        **kwargs,
    ) -> Any:
        return self.call(
            "word_read",
            document=document,
            file_path=file_path,
            include_tables=include_tables,
            max_paragraphs=max_paragraphs,
            max_chars=max_chars,
            start_paragraph=start_paragraph,
            **kwargs,
        )

    def word_replace(
        self,
        find_text: str,
        replace_text: str = "",
        document: str | None = None,
        file_path: str | None = None,
        match_case: bool = False,
        replace_all: bool = True,
        save_as: str | None = None,
        **kwargs,
    ) -> Any:
        return self.call(
            "word_replace",
            find_text=find_text,
            replace_text=replace_text,
            document=document,
            file_path=file_path,
            match_case=match_case,
            replace_all=replace_all,
            save_as=save_as,
            **kwargs,
        )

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
    ) -> Any:
        return self.call(
            "word_insert",
            text=text,
            table_data=table_data,
            position=position,
            anchor_text=anchor_text,
            style=style,
            bold_header=bold_header,
            document=document,
            file_path=file_path,
            save_as=save_as,
            **kwargs,
        )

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

    def ppt_read(
        self,
        slide_index: int | None = None,
        presentation: str | None = None,
        file_path: str | None = None,
        start_slide: int | None = None,
        max_slides: int | None = None,
        **kwargs,
    ) -> Any:
        return self.call(
            "ppt_read",
            slide_index=slide_index,
            presentation=presentation,
            file_path=file_path,
            start_slide=start_slide,
            max_slides=max_slides,
            **kwargs,
        )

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
    ) -> Any:
        return self.call(
            "ppt_write",
            text=text,
            slide_index=slide_index,
            target=target,
            shape_index=shape_index,
            shape_name=shape_name,
            find_text=find_text,
            replace_text=replace_text,
            presentation=presentation,
            file_path=file_path,
            save_as=save_as,
            **kwargs,
        )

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
    ) -> Any:
        return self.call(
            "ppt_add_slide",
            title=title,
            body=body,
            notes=notes,
            layout=layout,
            position=position,
            presentation=presentation,
            file_path=file_path,
            save_as=save_as,
            **kwargs,
        )

    def ppt_save(
        self,
        presentation: str | None = None,
        file_path: str | None = None,
        save_as: str | None = None,
        **kwargs,
    ) -> Any:
        return self.call("ppt_save", presentation=presentation, file_path=file_path, save_as=save_as, **kwargs)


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
        self._t0 = time.perf_counter()

    @property
    def office(self) -> Any:
        """Native Windows Office background COM facade (`gui.office`)."""
        return self._office

    def _remaining_s(self) -> float:
        return self._deadline - time.monotonic()

    def _pre_call(
        self,
        name: str,
        *,
        mutating: bool = False,
        window_id: str | None = None,
        app: str | None = None,
    ) -> None:
        self._on_check_cancelled()
        if time.monotonic() >= self._deadline:
            raise ScriptTimeoutError(self._timeout_s, (time.perf_counter() - self._t0) * 1000.0)
        if self.action_count >= self._max_actions:
            raise ScriptActionLimitError(self._max_actions, name)
        self.action_count += 1
        self.action_names.append(name)
        if window_id and isinstance(window_id, str) and window_id.startswith("w-"):
            self.last_window_id = window_id
        if app and isinstance(app, str) and app.strip():
            self.last_app = app.strip()
        if mutating:
            self.mutating_count += 1
            self._on_before_mutating(f"script:{name}", self.last_window_id, self.last_app)
        try:
            gui_overlay.heartbeat(session_id=self._session_id)
        except Exception:
            pass

    def _post_call(self, res: Any) -> Any:
        self._on_check_cancelled()
        if isinstance(res, dict):
            if res.get("user_interrupted"):
                raise ScriptCancelledError(res)
            if res.get("desktop_busy"):
                raise ScriptDesktopBusyError(res)
            wid = res.get("window_id") or res.get("activated_window_id")
            if isinstance(wid, str) and wid.startswith("w-"):
                self.last_window_id = wid
        if time.monotonic() >= self._deadline:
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
        self._pre_call(action_label, mutating=_mutating, window_id=_window_id, app=_app)
        try:
            res = fn(**kwargs)
        except gui_overlay.UserCancelledError as exc:
            raise ScriptCancelledError(exc.payload) from None
        except gui_overlay.DesktopBusyError as exc:
            raise ScriptDesktopBusyError(exc.payload) from None
        return self._post_call(res)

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
        self._pre_call("sleep", mutating=False)
        self._on_sleep(float(seconds))

    def wait(self, ms: int | None = None, timeout_ms: int = 10000, **kwargs) -> Any:
        wid = _unwrap_window_id(kwargs.pop("window_id", None))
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
        return self._invoke(
            "wait",
            "wait",
            _mutating=False,
            _window_id=wid,
            ms=ms,
            timeout_ms=eff_timeout,
            window_id=wid,
            **kwargs,
        )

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
        return self._invoke("snapshot", "snapshot", _mutating=False, _window_id=wid, window_id=wid, **kwargs)

    def find(self, window_id: Any = None, **kwargs) -> Any:
        wid = _unwrap_window_id(window_id)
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

    def get(self, ref: Any, property: str = "text", window_id: Any = None) -> Any:
        r_str = _unwrap_ref(ref)
        if not r_str:
            raise ValueError("gui.get requires a valid ref string or element dict.")
        wid = _unwrap_window_id(window_id)
        return self._invoke("get", "get", _mutating=False, _window_id=wid, ref=r_str, property=property, window_id=wid)

    def extract_text(self, window_id: Any = None, scroll_pages: int = 1, **kwargs) -> Any:
        wid = _unwrap_window_id(window_id)
        pages = max(1, min(10, int(scroll_pages or 1)))
        is_mut = pages > 1
        return self._invoke(
            "extract_text",
            "extract_text",
            _mutating=is_mut,
            _window_id=wid,
            window_id=wid,
            scroll_pages=pages,
            **kwargs,
        )

    def ocr_find(self, query: str, window_id: Any = None, click: bool = False, **kwargs) -> Any:
        if (
            isinstance(query, str)
            and query.startswith("w-")
            and isinstance(window_id, str)
            and not window_id.startswith("w-")
        ):
            query, window_id = window_id, query
        wid = _unwrap_window_id(window_id)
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
        window_id: Any = None,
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
        wid = _unwrap_window_id(window_id)
        idx = int(index or 0)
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
        cx = int(chosen["screen_center"][0]) + int(offset_x or 0)
        cy = int(chosen["screen_center"][1]) + int(offset_y or 0)
        c_res = self.mouse_click(
            cx,
            cy,
            window_id=None if screen else wid,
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
        })

    def find_image(self, template_path: str, window_id: Any = None, click: bool = False, **kwargs) -> Any:
        wid = _unwrap_window_id(window_id)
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

    def inspect_point(self, x: int | None = None, y: int | None = None, move_to: bool = False, **kwargs) -> Any:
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
        return self._post_call(meta)

    # --- Actions: UIA, Mouse, Keyboard, Input, Scroll, Drag ---
    def click(
        self,
        ref: Any = None,
        window_id: Any = None,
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
            return self.mouse_click(
                int(round(ref)),
                int(round(window_id)),
                button=button,
                count=count,
                modifiers=modifiers,
                ensure_active=ensure_active,
            )
        if x is not None and y is not None and ref is None and not any(v is not None for v in (name, role, native_id)):
            return self.mouse_click(
                int(round(x)),
                int(round(y)),
                window_id=window_id,
                button=button,
                count=count,
                modifiers=modifiers,
                ensure_active=ensure_active,
            )
        wid = _unwrap_window_id(window_id)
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
                    window_id=wid,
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
        window_id: Any = None,
        button: str = "left",
        count: int = 1,
        modifiers: list[str] | None = None,
        action: str = "click",
        ensure_active: bool = True,
    ) -> Any:
        wid = _unwrap_window_id(window_id)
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
        window_id: Any = None,
        force: bool = False,
        action: str = "press",
        repeat: int = 1,
        hold_ms: int = 0,
        ensure_active: bool = True,
    ) -> Any:
        wid = _unwrap_window_id(window_id)
        return self._invoke(
            "press",
            "press",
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
        text: Any = None,
        window_id: Any = None,
        ref: Any = None,
        *,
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
        eff_text = text
        eff_wid = window_id
        eff_ref = ref
        if isinstance(eff_text, dict) and _unwrap_ref(eff_text):
            eff_ref = eff_text
            eff_text = value if value is not None else (eff_wid if isinstance(eff_wid, str) and not eff_wid.startswith("w-") else None)
            if eff_text == eff_wid:
                eff_wid = None
        elif isinstance(eff_text, str) and eff_text.startswith("w-") and eff_ref is None:
            if value is not None:
                eff_wid = eff_text
                eff_text = value
            elif isinstance(eff_wid, str) and not eff_wid.startswith("w-"):
                eff_wid, eff_text = eff_text, eff_wid
        if eff_text is None and value is not None:
            eff_text = value
        if not isinstance(eff_text, str):
            raise ValueError("gui.input requires a string `text` argument.")

        wid = _unwrap_window_id(eff_wid)
        r_str = _unwrap_ref(eff_ref) if eff_ref is not None else None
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
            if isinstance(f_res, dict) and f_res.get("ok") and 0 <= idx < len(matches):
                r_str = _unwrap_ref(matches[idx])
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
        window_id: Any = None,
        ref: Any = None,
        **kwargs,
    ) -> Any:
        # Support both `gui.scroll("down", 5, window_id=wid)` AND `gui.scroll(wid, "down", 5)` / `gui.scroll(wid, direction="down")`
        pos = list(args)
        if pos and window_id is None:
            cand_wid = _unwrap_window_id(pos[0])
            if cand_wid and cand_wid.startswith("w-"):
                window_id = cand_wid
                pos.pop(0)
        if pos and direction is None:
            direction = str(pos.pop(0))
        if pos and amount is None:
            amount = int(pos.pop(0))
        if pos and window_id is None:
            window_id = pos.pop(0)
        eff_dir = str(direction or "down")
        eff_amt = int(amount if amount is not None else 3)
        wid = _unwrap_window_id(window_id)
        r_str = _unwrap_ref(ref) if ref is not None else None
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
        from_ref: Any = None,
        to_ref: Any = None,
        window_id: Any = None,
        duration_ms: int = 320,
        path: list[list[int]] | None = None,
        button: str = "left",
        modifiers: list[str] | None = None,
    ) -> Any:
        wid = _unwrap_window_id(window_id)
        return self._invoke(
            "drag",
            "drag",
            _mutating=True,
            _window_id=wid,
            from_x=None if from_x is None else int(round(from_x)),
            from_y=None if from_y is None else int(round(from_y)),
            to_x=None if to_x is None else int(round(to_x)),
            to_y=None if to_y is None else int(round(to_y)),
            from_ref=_unwrap_ref(from_ref) if from_ref is not None else None,
            to_ref=_unwrap_ref(to_ref) if to_ref is not None else None,
            window_id=wid,
            duration_ms=duration_ms,
            path=path,
            button=button,
            modifiers=modifiers,
        )

    # --- Clipboard, System, CDP ---
    def clipboard(self, action: str = "get", **kwargs) -> Any:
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
        window_id: Any = None,
        timeout_ms: int = 5000,
        confirm: bool = True,
    ) -> Any:
        wid = _unwrap_window_id(window_id)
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


def _prune_stale_sessions_locked(now: float) -> None:
    stale = [
        sid
        for sid, meta in _SESSION_META.items()
        if (now - float(meta.get("last_used", now))) > SESSION_IDLE_TTL_S
    ]
    for sid in stale:
        _SESSIONS.pop(sid, None)
        _SESSION_META.pop(sid, None)
        _SESSION_RUN_LOCKS.pop(sid, None)
    while len(_SESSIONS) > MAX_SESSIONS:
        oldest_sid = min(_SESSION_META.items(), key=lambda kv: float(kv[1].get("last_used", 0.0)))[0]
        _SESSIONS.pop(oldest_sid, None)
        _SESSION_META.pop(oldest_sid, None)
        _SESSION_RUN_LOCKS.pop(oldest_sid, None)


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
        _SESSION_RUN_LOCKS.clear()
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
    eff_timeout = max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, float(timeout_s)))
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

        t0 = time.perf_counter()
        deadline = time.monotonic() + eff_timeout
        stdout_buf = io.StringIO()

        def _check_cancelled() -> None:
            if gui_overlay.is_cancelled():
                try:
                    gui_overlay.check_cancelled()
                except gui_overlay.UserCancelledError as exc:
                    raise ScriptCancelledError(exc.payload) from None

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

        safe_modules = _build_safe_modules(_interruptible_sleep)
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
        ns.pop(_LAST_EXPR_VAR, None)
        for mod_name, mod_proxy in safe_modules.items():
            ns[mod_name] = mod_proxy

        # Line trace scoped ONLY to `<gui_script>` frames: guarantees <1ms Esc abort & hard timeout
        def _trace_fn(frame, event, _arg):
            if frame.f_code.co_filename != _SCRIPT_FILENAME:
                return None
            if event in ("line", "call"):
                if gui_overlay.is_cancelled():
                    _check_cancelled()
                if time.monotonic() >= deadline:
                    raise ScriptTimeoutError(eff_timeout, (time.perf_counter() - t0) * 1000.0)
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
        prev_trace = sys.gettrace()
        sys.settrace(_trace_fn)
        try:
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
            if prev_resolver is None:
                _ACTIVE_BOUNDS_RESOLVER.pop(tid, None)
            else:
                _ACTIVE_BOUNDS_RESOLVER[tid] = prev_resolver
            ns.pop(_LAST_EXPR_VAR, None)
            ns.pop(_RETURN_SIG_NAME, None)
            with _SESSIONS_LOCK:
                if sid in _SESSION_META:
                    _SESSION_META[sid]["last_used"] = time.monotonic()
                    _SESSION_META[sid]["runs"] = int(_SESSION_META[sid].get("runs", 0)) + 1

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
