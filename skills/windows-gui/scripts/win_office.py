"""
Windows Native Office Background Structured Channel (Excel / Word / PowerPoint).

Provides zero-install, non-focus-stealing, clipboard-untouched structured read/write
over Windows Office COM via the persistent Medium-Integrity PowerShell worker
(`ps_worker.call_office`), supporting both already-open (including unsaved!) Office
windows via the COM Running Object Table (ROT) and silent on-demand file access.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import threading
import posixpath
import zipfile
from bisect import bisect_left
from pathlib import Path
from typing import Any

import desktop_scope
import openxml_reader
import ps_worker

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]


OFFICE_ACTIONS: tuple[str, ...] = (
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
)

OFFICE_WRITE_ACTIONS: frozenset[str] = frozenset(
    {
        "excel_write",
        "excel_format",
        "excel_save",
        "word_replace",
        "word_insert",
        "word_save",
        "ppt_write",
        "ppt_add_slide",
        "ppt_save",
    }
)

_SUITE_PROGIDS: dict[str, tuple[str, ...]] = {
    "excel": ("Excel.Application", "Ket.Application", "ET.Application"),
    "word": ("Word.Application", "KWps.Application", "WPS.Application"),
    "powerpoint": ("PowerPoint.Application", "KWpp.Application", "WPP.Application"),
}

_OFFICE_PROCESS_TOKENS: frozenset[str] = frozenset(
    {
        "excel",
        "word",
        "powerpoint",
        "winword",
        "powerpnt",
        "et",
        "wps",
        "wpp",
        "microsoft excel",
        "microsoft word",
        "microsoft powerpoint",
    }
)

_HEX_COLOR_RE = re.compile(r"^#?(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_WORD_POSITIONS = frozenset({"start", "end", "after_text", "before_text"})
_PPT_TARGETS = frozenset({"title", "body", "notes"})
_EXCEL_VALUE_MODES = frozenset({"typed", "raw", "formatted"})

_SUITE_CACHE_LOCK = threading.Lock()
_SUITE_CACHE: dict[str, Any] | None = None


def _progid_registered(prog_id: str) -> bool:
    if winreg is None:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, f"{prog_id}\\CLSID"):
            return True
    except OSError:
        return False


def installed_office_suites(refresh: bool = False) -> dict[str, Any]:
    """
    Fast (<1ms) cached Registry ProgID probe for installed Office / WPS COM suites.
    Never spawns any subprocess or COM object.
    """
    global _SUITE_CACHE
    with _SUITE_CACHE_LOCK:
        if _SUITE_CACHE is not None and not refresh:
            return {
                "available": _SUITE_CACHE["available"],
                "wps_mode": _SUITE_CACHE["wps_mode"],
                "installed": dict(_SUITE_CACHE["installed"]),
            }

        installed: dict[str, str | None] = {"excel": None, "word": None, "powerpoint": None}
        wps_mode = False
        for suite, prog_ids in _SUITE_PROGIDS.items():
            for pid in prog_ids:
                if _progid_registered(pid):
                    installed[suite] = pid
                    if not pid.startswith(("Excel.", "Word.", "PowerPoint.")):
                        wps_mode = True
                    break

        res = {
            "available": any(v is not None for v in installed.values()),
            "wps_mode": wps_mode,
            "installed": installed,
        }
        _SUITE_CACHE = res
        return {
            "available": res["available"],
            "wps_mode": res["wps_mode"],
            "installed": dict(res["installed"]),
        }


def _norm_app_token(raw: str | None) -> str:
    txt = str(raw or "").strip().lower()
    if txt.endswith(".exe"):
        txt = txt[:-4]
    return txt


def has_open_office_window(live_windows: list[dict[str, Any]] | None) -> bool:
    """Return True if any window entry belongs to Excel, Word, PowerPoint, or WPS."""
    if not live_windows:
        return False
    for win in live_windows:
        if not isinstance(win, dict):
            continue
        for key in ("app", "process", "process_name", "exe"):
            tok = _norm_app_token(win.get(key))
            if tok in _OFFICE_PROCESS_TOKENS:
                return True
        title = str(win.get("title") or "").lower()
        if any(tag in title for tag in (" - excel", " - word", " - powerpoint")):
            return True
    return False


def _validate_hex_color(value: Any, field_name: str) -> str:
    s = str(value).strip()
    if not _HEX_COLOR_RE.match(s):
        raise ValueError(f"Invalid {field_name} '{value}': expected hex color '#RRGGBB' (or '#RGB').")
    return s if s.startswith("#") else f"#{s}"


def _validate_positive_int(value: Any, field_name: str, lo: int, hi: int) -> int:
    # int() also accepts bytes and digit separators, e.g. b"1_2" targets 12.
    if not (type(value) is int or (isinstance(value, float) and value.is_integer())
            or (isinstance(value, str) and value.strip().removeprefix("+").isdecimal())):
        raise ValueError(f"{field_name} must be an integer between {lo} and {hi}.")
    try:
        iv = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer between {lo} and {hi}.") from exc
    if iv < lo or iv > hi:
        raise ValueError(f"{field_name} must be between {lo} and {hi} (got {iv}).")
    return iv


def validate_slide_index(value: Any) -> int:
    """Validate the original page number before a tool parser can change its type."""
    return _validate_positive_int(value, "slide_index", 1, 10000)


_EXCEL_EXTRA = frozenset({"include_merged", "include_comments", "include_tables", "include_pivots"})
_WORD_EXTRA = frozenset({"include_headers_footers", "include_comments", "include_revisions",
                         "include_hyperlinks", "include_shapes"})
_OFFICE_BOOLS = _EXCEL_EXTRA | _WORD_EXTRA | {
    "include_formulas", "visible_only", "create_sheet", "autofit", "bold", "italic",
    "match_case", "replace_all", "bold_header", "visible",
}
_ACTION_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    "status": frozenset(),
    "list": frozenset(),
    "excel_list": frozenset(),
    "excel_read": frozenset({"workbook", "sheet", "range", "include_formulas", "max_rows", "max_cols", "value_mode", "start_row", "visible_only"}) | _EXCEL_EXTRA,
    "excel_write": frozenset({"workbook", "sheet", "range", "values", "create_sheet", "autofit"}),
    "excel_format": frozenset({"workbook", "sheet", "range", "bold", "italic", "font_size", "font_color", "bg_color", "number_format", "autofit"}),
    "excel_save": frozenset({"workbook"}),
    "word_list": frozenset(),
    "word_read": frozenset({"document", "include_tables", "max_paragraphs", "max_chars", "start_paragraph"}) | _WORD_EXTRA,
    "outlook_list": frozenset({"source", "limit", "max_chars"}),
    "outlook_read": frozenset({"source", "entry_id", "store_id", "max_chars"}),
    "word_replace": frozenset({"document", "find_text", "replace_text", "match_case", "replace_all"}),
    "word_insert": frozenset({"document", "text", "table_data", "values", "position", "anchor_text", "style", "bold_header"}),
    "word_save": frozenset({"document"}),
    "ppt_list": frozenset(),
    "ppt_read": frozenset({"presentation", "slide_index", "start_slide", "max_slides"}),
    "ppt_write": frozenset({"presentation", "slide_index", "target", "shape_index", "shape_name", "text", "title", "body", "notes", "find_text", "replace_text"}),
    "ppt_add_slide": frozenset({"presentation", "title", "body", "text", "notes", "layout", "position"}),
    "ppt_save": frozenset({"presentation"}),
}
_COMMON_KEYS: frozenset[str] = frozenset({"file_path", "name", "save_as", "visible"})
_EXCEL_STYLE_KEYS: tuple[str, ...] = ("bold", "italic", "font_size", "font_color", "bg_color", "number_format", "autofit")


def validate_office_request(action: str, params: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """Validate and normalize an Office channel request before calling the COM worker."""
    act = str(action or "").strip().lower()
    if act not in OFFICE_ACTIONS:
        raise ValueError(f"Invalid office action '{action}'. Valid actions: {', '.join(OFFICE_ACTIONS)}.")

    raw_in = dict(params or {})
    non_null = {"visible", "match_case", "replace_all"}
    if act == "ppt_write":
        non_null = non_null | {"target", "shape_name", "shape_index", "find_text", "replace_text"}
    elif act == "word_insert":
        non_null = non_null | {"position"}
    for key in non_null & raw_in.keys():
        if raw_in[key] is None:
            raise ValueError(f"Omit {key} or provide a valid value.")
    # Flatten optional nested `options` dict so top-level & options work uniformly
    opts = raw_in.pop("options", None)
    if opts is not None:
        if not isinstance(opts, dict):
            raise ValueError("`options` must be a JSON object/dict.")
        suite_name = {"excel": "workbook", "word": "document", "ppt": "presentation"}.get(act.split("_")[0])
        named = bool(suite_name and str(raw_in.get("name") or raw_in.get(suite_name) or "").strip())
        if named and opts.get("file_path") and not raw_in.get("file_path"):
            raise ValueError("Choose either the open document name or options.file_path.")
        # Resolve aliases against the original direct arguments, independent of dict order.
        overridden = {"name", suite_name} if named else set()
        if act == "word_insert" and raw_in.get("values") is not None:
            overridden.add("table_data")
        if act == "ppt_add_slide" and raw_in.get("text") is not None:
            overridden.add("body")
        for ok_k, ok_v in opts.items():
            if ok_k in overridden:
                continue
            if ok_v is None and ok_k in non_null:
                raise ValueError(f"Omit {ok_k} or provide a valid value.")
            if ok_v is not None and raw_in.get(ok_k) is None:
                raw_in[ok_k] = ok_v

    cleaned: dict[str, Any] = {"action": act}
    for k, v in raw_in.items():
        if v is None or k == "action":
            continue
        cleaned[k] = v

    # Reject unknown/misspelled keys early with actionable list of valid options
    aliases = {"include_list_objects": "include_tables", "include_pivot_tables": "include_pivots"} if act == "excel_read" else {}
    if act == "word_read":
        aliases["include_textboxes"] = "include_shapes"
    if act.startswith("outlook_"):
        aliases["preview_chars"] = "max_chars"
        if cleaned.get("visible") is False:
            cleaned.pop("visible")
    for alias, key in aliases.items():
        if alias in cleaned:
            if key in cleaned and cleaned[key] != cleaned[alias]:
                raise ValueError(f"Conflicting {alias} and {key}.")
            cleaned[key] = cleaned.pop(alias)
    allowed = _ACTION_ALLOWED_KEYS[act]
    if not act.startswith("outlook_"):
        allowed |= _COMMON_KEYS
    if act.startswith("excel_"):
        allowed |= {"instance_pid"}
    unknown = sorted(k for k in cleaned if k != "action" and k not in allowed)
    if unknown:
        valid_opts = sorted(allowed)
        raise ValueError(
            f"Unknown parameter/option(s) for {act}: {', '.join(unknown)}. "
            f"Valid options for {act}: {', '.join(valid_opts) or 'none'}."
        )

    if "instance_pid" in cleaned:
        if not re.fullmatch(r"[0-9]{1,10}", str(cleaned["instance_pid"])):
            raise ValueError("instance_pid must be an integer from excel_list.")
        cleaned["instance_pid"] = _validate_positive_int(cleaned["instance_pid"], "instance_pid", 1, 0xFFFFFFFF)
    for key in _OFFICE_BOOLS & cleaned.keys():
        if not isinstance(cleaned[key], bool):
            raise ValueError(f"{key} must be a boolean.")
    if act.startswith("outlook_"):
        listing = act == "outlook_list"
        for field in ("entry_id", "store_id"):
            if field in cleaned and (not isinstance(cleaned[field], str) or not cleaned[field].strip()
                                     or len(cleaned[field]) > 4096):
                raise ValueError(f"Use {field} from outlook_list.")
        if "store_id" in cleaned and "entry_id" not in cleaned:
            raise ValueError("store_id requires entry_id from outlook_list.")
        source = str(cleaned.get("source", "inbox" if listing or "entry_id" in cleaned else "current")).lower()
        if source not in ("inbox", "current") or (source == "current" and "entry_id" in cleaned):
            raise ValueError("Use source='inbox' or 'current'. Omit source when passing entry_id.")
        if not listing and source == "inbox" and not cleaned.get("entry_id"):
            raise ValueError("For inbox, pass entry_id from outlook_list or use source='current'.")
        cleaned["source"] = source
        if listing:
            cleaned["limit"] = _validate_positive_int(cleaned.get("limit", 10), "limit", 1, 50)
        cleaned["max_chars"] = _validate_positive_int(cleaned.get("max_chars", 0 if listing else 500),
                                                       "max_chars", 0 if listing else 1, 1000 if listing else 5000)
        return act, cleaned

    # Map unified `name` filter to suite-specific COM filter key
    if "name" in cleaned:
        doc_name = str(cleaned.pop("name")).strip()
        if doc_name:
            if act.startswith("excel_") and "workbook" not in cleaned:
                cleaned["workbook"] = doc_name
            elif act.startswith("word_") and "document" not in cleaned:
                cleaned["document"] = doc_name
            elif act.startswith("ppt_") and "presentation" not in cleaned:
                cleaned["presentation"] = doc_name

    # Resolve file paths to absolute paths so Office COM never defaults to Documents\
    for path_key in ("file_path", "save_as"):
        if path_key in cleaned:
            p_str = str(cleaned[path_key]).strip()
            if not p_str:
                if act in OFFICE_WRITE_ACTIONS:
                    raise ValueError(f"Omit {path_key} or provide a non-empty path.")
                cleaned.pop(path_key, None)
            else:
                cleaned[path_key] = os.path.abspath(os.path.expanduser(p_str))

    # Bound numeric caps & indices
    if "max_rows" in cleaned:
        cleaned["max_rows"] = _validate_positive_int(cleaned["max_rows"], "max_rows", 1, 2000)
    if "max_cols" in cleaned:
        cleaned["max_cols"] = _validate_positive_int(cleaned["max_cols"], "max_cols", 1, 200)
    if "start_row" in cleaned:
        cleaned["start_row"] = _validate_positive_int(cleaned["start_row"], "start_row", 1, 1048576)
    if "value_mode" in cleaned:
        vm = str(cleaned["value_mode"]).strip().lower()
        if vm not in _EXCEL_VALUE_MODES:
            raise ValueError(
                f"Invalid value_mode '{cleaned['value_mode']}': expected one of 'typed', 'raw', 'formatted'."
            )
        cleaned["value_mode"] = vm
    if "max_paragraphs" in cleaned:
        cleaned["max_paragraphs"] = _validate_positive_int(cleaned["max_paragraphs"], "max_paragraphs", 1, 2000)
    if "start_paragraph" in cleaned:
        cleaned["start_paragraph"] = _validate_positive_int(cleaned["start_paragraph"], "start_paragraph", 1, 1000000)
    if "max_chars" in cleaned:
        cleaned["max_chars"] = _validate_positive_int(cleaned["max_chars"], "max_chars", 100, 200000)
    if "slide_index" in cleaned:
        cleaned["slide_index"] = validate_slide_index(cleaned["slide_index"])
    if "start_slide" in cleaned:
        cleaned["start_slide"] = _validate_positive_int(cleaned["start_slide"], "start_slide", 1, 10000)
    if "max_slides" in cleaned:
        cleaned["max_slides"] = _validate_positive_int(cleaned["max_slides"], "max_slides", 1, 200)
    if act == "ppt_read" and "slide_index" in cleaned:
        page = cleaned["slide_index"]
        if cleaned.get("start_slide", page) != page or cleaned.get("max_slides", 1) != 1:
            raise ValueError(
                "Use slide_index alone for one slide. For a range, omit slide_index and set "
                "options.start_slide and options.max_slides."
            )
    if "shape_index" in cleaned:
        cleaned["shape_index"] = _validate_positive_int(cleaned["shape_index"], "shape_index", 1, 10000)

    # Strict action-specific required-parameter checks (prevent silent no-ops!)
    if act == "excel_write":
        rng = str(cleaned.get("range") or "").strip()
        if not rng:
            raise ValueError("excel_write requires non-empty `range` (e.g. 'A1', 'D2:D4', 'A3:B3').")
        cleaned["range"] = rng
        vals = cleaned.get("values")
        # Auto-parse JSON array strings when a tool-call client stringifies a list argument
        if isinstance(vals, str):
            s_val = vals.strip()
            if s_val.startswith("[") and s_val.endswith("]"):
                try:
                    parsed = json.loads(s_val)
                    if isinstance(parsed, list):
                        vals = parsed
                        cleaned["values"] = vals
                except ValueError:
                    pass
        if vals is None:
            raise ValueError("excel_write requires `values` (2D list [[r1c1, r1c2], ...], 1D list, or scalar value).")
        if isinstance(vals, (list, tuple)) and len(vals) == 0:
            raise ValueError("excel_write `values` cannot be empty.")

    elif act == "excel_format":
        rng = str(cleaned.get("range") or "").strip()
        if not rng:
            raise ValueError("excel_format requires non-empty `range` (e.g. 'A1:D1').")
        cleaned["range"] = rng
        if "font_color" in cleaned:
            cleaned["font_color"] = _validate_hex_color(cleaned["font_color"], "font_color")
        if "bg_color" in cleaned:
            cleaned["bg_color"] = _validate_hex_color(cleaned["bg_color"], "bg_color")
        if "font_size" in cleaned:
            try:
                fs = float(cleaned["font_size"])
            except (TypeError, ValueError) as exc:
                raise ValueError("font_size must be a positive number.") from exc
            if fs <= 0 or fs > 409:
                raise ValueError("font_size must be between 1 and 409.")
            cleaned["font_size"] = fs
        has_style = any(
            (k == "autofit" and bool(cleaned.get(k))) or (k != "autofit" and k in cleaned)
            for k in _EXCEL_STYLE_KEYS
        )
        if not has_style:
            raise ValueError(
                "excel_format requires at least one style option in `options` "
                "(e.g. options={'bold': True, 'bg_color': '#1E3A8A', 'font_color': '#FFFFFF', 'autofit': True})."
            )

    elif act == "word_replace":
        ft = str(cleaned.get("find_text") or "")
        if not ft:
            raise ValueError("word_replace requires non-empty `find_text` in `options` (e.g. options={'find_text': 'old', 'replace_text': 'new'}).")
        cleaned["find_text"] = ft
        if "replace_text" not in cleaned:
            raise ValueError("word_replace requires `replace_text` in `options` (pass '' to delete matched text).")
        cleaned["replace_text"] = str(cleaned["replace_text"])

    elif act == "word_insert":
        # Allow top-level `values` as table rows convenience alias for `table_data`
        if "values" in cleaned and "table_data" not in cleaned:
            cleaned["table_data"] = cleaned.pop("values")
        else:
            cleaned.pop("values", None)
        pos = str(cleaned.get("position", "end")).strip().lower()
        if pos not in _WORD_POSITIONS:
            raise ValueError(f"word_insert `position` must be one of: {', '.join(sorted(_WORD_POSITIONS))}.")
        cleaned["position"] = pos
        if pos in ("after_text", "before_text") and not str(cleaned.get("anchor_text") or ""):
            raise ValueError(f"word_insert with position='{pos}' requires non-empty `anchor_text` in `options`.")
        has_table = cleaned.get("table_data") is not None
        has_text = bool(str(cleaned.get("text") or ""))
        if has_table and has_text:
            raise ValueError("word_insert accepts either paragraph text or table rows.")
        if not has_table and not has_text:
            raise ValueError("word_insert requires `text` (paragraph) or `values`/`options.table_data` (2D table rows).")
        if has_table:
            td = cleaned["table_data"]
            if not isinstance(td, list) or len(td) == 0:
                raise ValueError("word_insert `table_data` must be a non-empty 2D list.")

    elif act == "ppt_write":
        if "slide_index" not in cleaned:
            raise ValueError("ppt_write requires 1-based `slide_index` (e.g. slide_index=1).")
        tgt = str(cleaned.get("target", "")).strip().lower()
        if "target" in cleaned and tgt not in _PPT_TARGETS:
            raise ValueError("ppt_write `target` must be one of: 'title', 'body', 'notes'.")
        if tgt:
            cleaned["target"] = tgt
        else:
            cleaned.pop("target", None)
        if "find_text" in cleaned or "replace_text" in cleaned:
            if any(key in cleaned for key in ("text", "title", "body", "notes")):
                raise ValueError("ppt_write accepts either new text or a find/replace pair.")
            if not isinstance(cleaned.get("find_text"), str) or not cleaned["find_text"]:
                raise ValueError("ppt_write requires a non-empty find_text for replacement.")
            if not isinstance(cleaned.get("replace_text"), str):
                raise ValueError("ppt_write requires replace_text (pass '' to delete matched text).")
        # With no target, a single content alias also identifies the destination.
        aliases = [key for key in ("title", "body", "notes") if key in cleaned]
        if len(aliases) + int("text" in cleaned) > 1:
            raise ValueError("ppt_write accepts one of text, title, body or notes per call.")
        if aliases:
            cleaned["text"] = str(cleaned[aliases[0]])
            cleaned.setdefault("target", aliases[0])
        if "shape_name" in cleaned:
            if not isinstance(cleaned["shape_name"], str) or not cleaned["shape_name"].strip():
                raise ValueError("shape_name must be a non-empty string.")
        if cleaned.get("target") == "notes" and ("shape_name" in cleaned or "shape_index" in cleaned):
            raise ValueError("Notes cannot be selected by a slide shape name or index.")
        if "find_text" not in cleaned and "text" not in cleaned:
            raise ValueError("ppt_write requires `text` (or options={'find_text': '...', 'replace_text': '...'}).")

    elif act == "ppt_add_slide":
        if "text" in cleaned and "body" not in cleaned:
            cleaned["body"] = str(cleaned.pop("text"))
        else:
            cleaned.pop("text", None)
        if "position" in cleaned:
            cleaned["position"] = _validate_positive_int(cleaned["position"], "position", 1, 10000)
        if "layout" in cleaned:
            cleaned["layout"] = _validate_positive_int(cleaned["layout"], "layout", 1, 36)
        has_content = any(bool(str(cleaned.get(k) or "").strip()) for k in ("title", "body", "notes"))
        if not has_content and "layout" not in cleaned:
            raise ValueError(
                "ppt_add_slide requires at least one of `title`, `body` (or `text`), `notes`, or `layout` in `options` "
                "(e.g. options={'title': 'Summary', 'body': '...'})."
            )

    return act, cleaned


def _default_timeout(action: str, params: dict[str, Any]) -> float:
    if action in ("status", "list", "excel_list", "word_list", "ppt_list"):
        return 10.0
    if params.get("file_path"):
        return 30.0  # Cold-starting Office COM to open a file can take a few seconds
    return 20.0


def _merge_status_lists(primary: dict[str, Any], secondary: dict[str, Any]) -> dict[str, Any]:
    """Merge Medium-Integrity and elevated Office status snapshots without duplicates."""
    merged = dict(primary)
    def identity(item):
        return (str(item.get("full_path") or "").lower(), str(item.get("name") or "").lower(),
                item.get("instance_pid"), item.get("prog_id"))

    for key in ("excel", "word", "powerpoint", "excel_instances"):
        p_items = list(primary.get(key) or [])
        seen = {identity(x) for x in p_items if isinstance(x, dict)}
        for item in secondary.get(key) or []:
            if not isinstance(item, dict):
                continue
            sig = identity(item)
            if sig not in seen:
                seen.add(sig)
                p_items.append(item)
        merged[key] = p_items
    merged["running"] = bool(primary.get("running") or secondary.get("running"))
    pv_out: list[Any] = []
    pv_seen: set[tuple[str, str, str, int | None]] = set()
    for item in list(primary.get("protected_view") or []) + list(secondary.get("protected_view") or []):
        if isinstance(item, dict):
            sig = (
                str(item.get("app") or "").lower(),
                str(item.get("caption") or "").lower(),
                str(item.get("source") or "").lower(), item.get("instance_pid"),
            )
            if sig in pv_seen:
                continue
            pv_seen.add(sig)
        pv_out.append(item)
    merged["protected_view"] = pv_out
    return merged


_SUITE_IMAGES = {
    "excel": {"excel.exe", "et.exe", "wps.exe"},
    "word": {"winword.exe", "wps.exe"},
    "powerpoint": {"powerpnt.exe", "wpp.exe", "wps.exe"},
}


def _office_process_present(suite: str, closing: dict[int, int] | None = None, *, recheck: bool = True) -> bool:
    """Include invisible instances except verified empty Excel processes exiting after Quit."""
    if os.name != "nt":
        return False
    ds = desktop_scope
    snap = ds._create_toolhelp32(ds._TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ds._INVALID_HANDLE_VALUE:
        return True
    try:
        item = ds._PROCESSENTRY32W()
        item.dwSize = ctypes.sizeof(item)
        if not ds._process32_first(snap, ctypes.byref(item)):
            return True
        while True:
            image = item.szExeFile.casefold()
            if image in _SUITE_IMAGES[suite]:
                pid = item.th32ProcessID
                created = closing.get(pid) if closing and image == "excel.exe" else None
                if not created:
                    return True
                actual = ds.get_process_create_time(pid)
                if not actual:
                    # Retry one snapshot if this PID exited in the meantime.
                    # Keep checking other closing instances by creation time.
                    if not recheck:
                        return True
                    others = {p: t for p, t in closing.items() if p != pid}
                    return _office_process_present(suite, others, recheck=False)
                if actual != created:
                    return True
            if not ds._process32_next(snap, ctypes.byref(item)):
                return ctypes.get_last_error() != 18  # ERROR_NO_MORE_FILES
    finally:
        ds.close_handle(snap)


def _possibly_owned(path: str) -> bool:
    # A second instance of the same application may not be visible via GetActiveObject.
    parent, leaf = os.path.split(path)
    names = {"~$" + leaf}
    if leaf.lower().endswith(".docx"):
        names.update("~$" + leaf[n:] for n in (1, 2))
    if any(os.path.isfile(os.path.join(parent, name)) for name in names):
        return True
    if os.name != "nt":
        return False
    from ctypes import wintypes
    open_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    # Zero desired access is metadata-only and bypasses sharing conflicts.
    handle = open_file(path, 1, 0, None, 3, 0, None)  # FILE_READ_DATA, exclusive OPEN_EXISTING
    if handle in (None, desktop_scope._INVALID_HANDLE_VALUE):
        return True
    desktop_scope.close_handle(handle)
    return False


def _office_read_route(suite: str, payload: dict, timeout: float) -> tuple[str, str | None]:
    """Return disk/medium/elevated. Never prefer the saved copy to a live document."""
    path = payload["file_path"]
    installed = installed_office_suites()["installed"].get(suite)
    if not _office_process_present(suite):
        return "disk", None if installed else "OFFICE_NOT_INSTALLED"
    workers = [("medium", ps_worker.call_office)]
    if desktop_scope.is_elevated():
        workers.append(("elevated", ps_worker.call))
    unknown = False
    protected = False
    attached = False
    matches = {}
    closing = {}
    for integrity, worker in workers:
        check = worker("office_path_state", {"suite": suite, "file_path": path}, timeout=min(timeout, 3.0))
        if not isinstance(check, dict) or not check.get("ok"):
            unknown = True
            continue
        unknown |= bool(check.get("inaccessible_instances"))
        protected |= bool(check.get("protected_view"))
        attached |= bool(check.get("attached"))
        hints = check.get("closing_excel")
        if suite == "excel" and isinstance(hints, list):
            for entry in hints:
                if isinstance(entry, dict):
                    pid, created = entry.get("pid"), entry.get("created")
                    if type(pid) is int and pid > 0 and type(created) is int and created > 0:
                        closing[pid] = created
        for doc in check.get("documents", []):
            full = str(doc.get("full_path") or "")
            if not os.path.isabs(full):
                continue  # Unsaved name or remote URL
            same = os.path.normcase(full) == os.path.normcase(path)
            if not same and not os.path.splitdrive(full)[0].startswith("\\\\"):
                try:
                    same = os.path.samefile(full, path)
                except OSError:
                    pass
            if same:
                if doc.get("protected_view"):
                    protected = True
                    continue
                if suite == "excel" and doc.get("instance_pid"):
                    matches.setdefault(int(doc["instance_pid"]), (integrity, full, doc["prog_id"]))
                    continue
                payload["file_path"] = full
                payload["_active_prog_id"] = doc["prog_id"]
                return integrity, None
    if len(matches) > 1 or (protected and matches):
        return "ambiguous", "OFFICE_AMBIGUOUS"
    if matches:
        pid, (integrity, full, prog_id) = next(iter(matches.items()))
        payload.update(file_path=full, _active_prog_id=prog_id, instance_pid=pid)
        return integrity, None
    if protected and not unknown:
        return "disk", "OFFICE_PROTECTED_VIEW"
    if unknown or _possibly_owned(path):
        return "medium", None
    if installed and not attached and (not closing or _office_process_present(suite, closing)):
        return "medium", None
    return "disk", None if installed else "OFFICE_NOT_INSTALLED"


def _pin_live_excel(payload: dict, timeout: float) -> tuple[str, dict | None]:
    """Resolve a name or a write across both integrity levels before dispatching a single action."""
    path = os.path.normcase(payload.get("file_path") or "")
    needle = str(payload.get("workbook") or "").casefold()
    exact, partial = {}, {}
    ambiguous = {"ok": False, "error_code": "OFFICE_AMBIGUOUS",
                 "error": "Multiple workbooks or instances match. Pass options.instance_pid from excel_list and the full name."}
    inaccessible, visible = set(), set()
    unverified = {"ok": False, "error_code": "OFFICE_TARGET_UNVERIFIED",
                  "error": "Cannot verify both Excel contexts. Refresh excel_list and choose options.instance_pid."}
    for route, worker in (("medium", ps_worker.call_office), ("elevated", ps_worker.call)):
        state = worker("office_path_state", {"suite": "excel", "file_path": path}, timeout=min(5.0, timeout))
        if (not isinstance(state, dict) or not state.get("ok") or "documents" not in state
                or state.get("worker_elevated") is not (route == "elevated")):
            return route, unverified
        inaccessible.update(str(pid) for pid in state.get("inaccessible_instances", ()))
        visible.update(str(row["instance_pid"]) for row in state.get("instances", ()) if row.get("instance_pid"))
        if not (needle or path) and state.get("instances"):
            for item in state["instances"]:
                pid = int(item.get("instance_pid") or 0)
                exact.setdefault((pid or route, ""), (route, pid, "", "", False))
            continue
        for doc in state["documents"]:
            full = str(doc.get("full_path") or "")
            name = str(doc.get("name") or os.path.basename(full))
            pid = int(doc.get("instance_pid") or 0)
            if path:
                if os.path.normcase(full) != path:
                    continue
                group = exact
            elif not needle:
                # No selector means the active workbook, only safe in one process.
                group = exact
            elif needle in (name.casefold(), full.casefold()):
                group = exact
            elif needle in name.casefold() or needle in full.casefold():
                group = partial
            else:
                continue
            key = (pid or route, full.casefold() if needle or path else "")
            protected = bool(doc.get("protected_view"))
            if protected and (path or needle):
                key += ("protected",)
            group.setdefault(key, (route, pid, name, full, protected))
    if inaccessible - visible:
        return "medium", unverified
    hits = exact or partial
    if len(hits) > 1:
        return "medium", ambiguous
    if not hits:
        if not path:
            return "medium", {"ok": False, "error_code": "OFFICE_DOC_NOT_FOUND" if needle else "OFFICE_NOT_RUNNING",
                              "error": "No matching Excel workbook is open. Refresh excel_list."}
        return "medium", None
    route, pid, name, full, protected = next(iter(hits.values()))
    if protected:
        return route, {"ok": False, "protected_view": True, "error_code": "OFFICE_PROTECTED_VIEW",
                       "error": "The selected workbook is in Protected View."}
    if pid:
        payload["instance_pid"] = pid
    if needle and not path:
        payload.update(workbook=name, _matched_full_path=full)
    return route, None


def _metadata_record(pkg, out: dict, key: str, **fields: Any) -> bool:
    records = out[key]
    if len(records) >= (200 if key == "merged_cells" else 100):
        out["metadata_truncated"] = True
        return False
    for name, value in fields.items():
        if isinstance(value, str) and len(value) > 2048:
            fields[name] = value[:2048]
            out["metadata_truncated"] = True
    pkg.charge(fields)
    records.append(fields)
    return True


def _saved_excel_metadata(pkg, out: dict, p: dict) -> None:
    """Read just this returned slice's notes/merges and worksheet-level tables."""
    ox = openxml_reader
    main = pkg.main("xl/workbook.xml")
    rels = pkg.rels(main)
    target = ox._worksheet_target(pkg.xml(main), rels, p)
    if isinstance(target, dict):
        out.update(target)
        return
    _, path = target
    page = pkg.xml(path)
    links = pkg.rels(path)
    bounds = ox._range(out["address"]) if out.get("rows") else None
    rows, cols = [], []
    if bounds:
        r1, c1, r2, c2 = bounds
        if out.get("visible_only"):
            rows, cols = out["row_numbers"], out["column_numbers"]
        else:
            rows, cols = range(r1, r2 + 1), range(c1, c2 + 1)

    def overlaps(coords) -> bool:
        a, b, c, d = coords
        i, j = bisect_left(rows, a), bisect_left(cols, b)
        found = i < len(rows) and j < len(cols) and rows[i] <= c and cols[j] <= d
        if not found and not p.get("range"):
            out["metadata_outside_slice"] = True
        return found

    def area(ref: str):
        a, b, c, d = ox._range(ref)
        return dict(address=ox._address(a, b, c, d), rows=c - a + 1, cols=d - b + 1)

    if p.get("include_merged"):
        out["merged_cells"] = []
        for item in page.findall("mergeCells/mergeCell"):
            ref = item.get("ref", "")
            if overlaps(ox._range(ref)) and not _metadata_record(pkg, out, "merged_cells", **area(ref)):
                break
    if p.get("include_comments"):
        out["comments"] = []
        people = {}
        for kind, src in rels.values():
            if kind == "person":
                people.update({n.get("id"): n.get("displayName", "") for n in pkg.xml(src).iter("person")})
        # Excel stores a legacy placeholder for each modern thread. Suppress
        # just that matching placeholder, never a genuine note on another cell.
        threads = {(node.get("ref", "").upper(), node.get("id", "").casefold())
                   for kind, src in dict.fromkeys(links.values()) if kind in ("threadedComment", "threadedComments")
                   for node in pkg.xml(src).iter("ThreadedComment") if node.get("id")}
        for kind, src in dict.fromkeys(links.values()):
            if kind not in ("comments", "threadedComment", "threadedComments"):
                continue
            comments = pkg.xml(src)
            authors = [item.text or "" for item in comments.findall("authors/author")]
            for note in comments.iter():
                if note.tag not in ("comment", "ThreadedComment"):
                    continue
                ref = note.get("ref", "")
                if not overlaps(ox._range(ref)):
                    continue
                index = int(note.get("authorId", -1))
                author = authors[index] if 0 <= index < len(authors) else people.get(note.get("personId"), "")
                if note.tag == "comment" and author.casefold().startswith("tc=") and (
                        ref.upper(), author[3:].casefold()) in threads:
                    continue
                text = note.findtext("text") if note.tag == "ThreadedComment" else ox._rich(note.find("text"))
                if not _metadata_record(pkg, out, "comments", address=ref, author=author, text=text or ""):
                    break
    for flag, role, key in (("include_tables", "table", "tables"), ("include_pivots", "pivotTable", "pivot_tables")):
        if not p.get(flag):
            continue
        out[key] = []
        for kind, src in dict.fromkeys(links.values()):
            if kind != role:
                continue
            root = pkg.xml(src)
            ref = root if role == "table" else root.find("location")
            if ref is None or not ref.get("ref"):
                out["metadata_truncated"] = True
                continue
            name = root.get("displayName") or root.get("name", "")
            if not _metadata_record(pkg, out, key, name=name, **area(ref.get("ref"))):
                break


def _word_field_link(instruction: str, text: str) -> dict | None:
    """Read the saved HYPERLINK field result without resolving or executing fields."""
    if not re.match(r"^\s*HYPERLINK(?:\s|$)", instruction, re.I):
        return None
    tokens = [s[1:-1] if s.startswith('"') and s.endswith('"') else s
              for s in re.findall(r'"[^"]*"|[^\s"]+', instruction)]
    address = anchor = ""
    args = iter(tokens[1:])
    for token in args:
        if token.casefold() == r"\l":
            anchor = next(args, "")
        elif token.casefold() in (r"\o", r"\t", r"\*"):
            next(args, None)
        elif not address and token.casefold() not in (r"\m", r"\n"):
            address = token
    return {"text": text.strip(), "address": address, "sub_address": anchor}


def _saved_word_metadata(pkg, out: dict, p: dict) -> None:
    ox = openxml_reader
    main = pkg.main("word/document.xml")
    body = pkg.xml(main).find("body")
    links = pkg.rels(main)

    hidden = ox._word_field_codes(body) if p.get("include_hyperlinks") or p.get("include_shapes") else set()

    def walk(node, paragraphs=False, story=None):
        if ox._word_deleted(node) or node.tag.endswith("PrChange"):
            return
        if node.tag == "txbxContent" and node in hidden:
            return
        yield node
        if node.tag == "txbxContent" and story is not None and node is not story:
            return
        if paragraphs and node.tag == "p":
            return
        for child in node:
            yield from walk(child, paragraphs, story)

    def enabled(node):
        return node is not None and ox._on(ox._attr(node, "val", "1"))

    def lines(node):
        # Headers, footers and comments have no separate shapes collection.
        boxes = node.tag != "txbxContent"
        hidden = ox._word_field_codes(node)
        return "\n".join(ox._word_text(n, include_boxes=boxes, hidden=hidden)
                         for n in walk(node, paragraphs=True) if n.tag == "p").strip()

    if p.get("include_headers_footers"):
        out.update(headers=[], footers=[])
        active = {}
        stories = {}
        settings = dict(links.values()).get("settings", "word/settings.xml")
        even_pages = enabled(pkg.xml(settings, optional=True).find("evenAndOddHeaders"))
        sections = (n for n in walk(body) if n.tag == "sectPr")
        for i, section in enumerate(sections, 1):
            if i > 100:
                out["metadata_truncated"] = True
                break
            for item in section:
                if item.tag in ("headerReference", "footerReference"):
                    key = "headers" if item.tag == "headerReference" else "footers"
                    kind = ox._attr(item, "type", "default")
                    target = links.get(ox._rid(item))
                    if target and target[0] == key[:-1]:
                        active[key, kind] = target[1]
                    else:
                        out["metadata_truncated"] = True
            first_page = enabled(section.find("titlePg"))
            for (key, kind), target in active.items():
                if (kind == "first" and not first_page) or (kind == "even" and not even_pages):
                    continue
                if target not in stories:
                    stories[target] = lines(pkg.xml(target))
                if stories[target]:
                    _metadata_record(pkg, out, key, section=i, kind=kind, text=stories[target])
    if p.get("include_comments"):
        out["comments"] = []
        part = dict(links.values()).get("comments", "word/comments.xml")
        for entry in pkg.xml(part, optional=True).findall("comment"):
            if not _metadata_record(pkg, out, "comments", author=ox._attr(entry, "author"), text=lines(entry)):
                break
    if p.get("include_revisions"):
        out["revisions"] = []
        types = {"ins": "insert", "del": "delete", "moveFrom": "move_from", "moveTo": "move_to"}
        for node in body.iter():
            if node.tag not in types and not node.tag.endswith("PrChange"):
                continue
            value = "".join(n.text or "" for n in node.iter() if n.tag in ("t", "delText"))
            if not _metadata_record(pkg, out, "revisions", author=ox._attr(node, "author"),
                                    type=types.get(node.tag, "format"), text=value):
                break
    if not (p.get("include_hyperlinks") or p.get("include_shapes")):
        return
    if p.get("include_hyperlinks"):
        out["hyperlinks"] = []
        # External targets are strings only. Never resolve or open a URI.
        parent, leaf = posixpath.split(main)
        relpath = posixpath.join(parent, "_rels", leaf + ".rels")
        urls = {n.get("Id"): n.get("Target", "") for n in pkg.xml(relpath, optional=True)
                if n.get("Type", "").rsplit("/", 1)[-1] == "hyperlink"}

        def story_links(story):
            fields = []
            for link in walk(story, story=story):
                record = None
                if link.tag == "txbxContent" and link is not story:
                    if fields and fields[-1][2]:
                        fields[-1][1].append(lines(link))
                    yield from story_links(link)
                    continue
                if link.tag == "hyperlink" and link not in hidden:
                    record = dict(text=ox._word_text(link, include_boxes=True), address=urls.get(ox._rid(link), ""),
                                  sub_address=ox._attr(link, "anchor"))
                elif link.tag == "fldSimple" and link not in hidden:
                    record = _word_field_link(ox._attr(link, "instr"), ox._word_text(link, include_boxes=True))
                elif link.tag == "fldChar":
                    kind = ox._attr(link, "fldCharType")
                    if kind == "begin":
                        fields.append([[], [], False, link in hidden])
                    elif kind == "separate" and fields:
                        fields[-1][2] = True
                    elif kind == "end" and fields:
                        instructions, text, _, suppressed = fields.pop()
                        value = "".join(text)
                        if fields:
                            parent = fields[-1]
                            parent[int(parent[2])].append(value)
                        if not suppressed:
                            record = _word_field_link("".join(instructions), value)
                elif fields and link.tag in ("instrText", "t"):
                    # A simple child field can supply the enclosing instruction's address.
                    if link.tag == "t" or not fields[-1][2]:
                        fields[-1][int(fields[-1][2])].append(link.text or "")
                if record is not None:
                    if (not record["text"] and any(ox._word_deleted(n) for n in link.iter())
                            and not any(n.tag in ("drawing", "pict", "object") for n in walk(link))):
                        continue
                    yield record
            if fields:
                out["metadata_truncated"] = True

        for record in story_links(body):
            if not _metadata_record(pkg, out, "hyperlinks", **record):
                break
    if p.get("include_shapes"):
        out["shapes"] = []
        for box in (n for n in walk(body) if n.tag == 'txbxContent'):
            text = lines(box)
            if text and not _metadata_record(pkg, out, "shapes", text=text):
                break


def _saved_with_metadata(action: str, payload: dict) -> dict | None:
    """Share one validated package, output budget and saved version for body and metadata."""
    ox = openxml_reader
    file = Path(payload["file_path"])
    try:
        with file.open("rb") as handle:
            if handle.read(8) == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
                return None
            ox._check_directory(handle)
            with zipfile.ZipFile(handle) as archive:
                pkg = ox._Package(archive)
                if any(i.flag_bits & 1 for i in archive.infolist()):
                    return None
                excel = action == "excel_read"
                body = (ox._excel if excel else ox._word)(pkg, file, payload)
                if body.get("ok") is False:
                    return body
                try:
                    (_saved_excel_metadata if excel else _saved_word_metadata)(pkg, body, payload)
                except (ox.Unsupported, StopIteration, RecursionError) as exc:
                    return {"ok": False, "error_code": "INVALID_OPENXML", "error": f"Invalid Office metadata: {exc}"}
                return {"ok": True, "engine": "openxml_fast", "full_path": str(file), "saved": True, **body}
    except (ox.Unsupported, PermissionError, FileNotFoundError):
        return None
    except ox.UnsafePackage as exc:
        return {"ok": False, "error_code": "UNSAFE_OFFICE_PACKAGE", "error": str(exc)}
    except (OSError, ValueError, OverflowError, KeyError, IndexError, LookupError, ox.ET.ParseError,
            ox.expat.ExpatError, zipfile.BadZipFile, NotImplementedError, ox.zlib.error, ox.struct.error) as exc:
        return {"ok": False, "error_code": "INVALID_OPENXML", "error": str(exc)}


def _saved_read(action: str, payload: dict, reason: str | None) -> dict | None:
    extra = _EXCEL_EXTRA if action == "excel_read" else _WORD_EXTRA if action == "word_read" else ()
    result = (_saved_with_metadata(action, payload) if any(payload.get(k) for k in extra)
              else openxml_reader.read(action, payload))
    if result is not None and reason:
        result["fallback_reason"] = reason
    return _office_result(action, result) if result is not None else None


def _encrypted_package(path: str) -> bool | None:
    """Return True for sealed Office packages and None when the probe is inconclusive."""
    if os.name != "nt" or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as f:
            if os.fstat(f.fileno()).st_size < 512 or f.read(8) != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
                return False
    except OSError:
        return None  # May be locked by a live document.

    ole = ctypes.WinDLL("ole32")
    ptr = ctypes.c_void_p

    def table(obj):
        return ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ptr))).contents

    def release(obj):
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ptr)(table(obj)[2])(obj)

    hr = ole.CoInitializeEx(None, 2)
    if hr < 0 and hr != -2147417850:  # RPC_E_CHANGED_MODE, already initialized
        return None
    try:
        storage = ptr()
        stg_open = ole.StgOpenStorage
        stg_open.argtypes = [ctypes.c_wchar_p, ptr, ctypes.c_uint32, ptr, ctypes.c_uint32, ctypes.POINTER(ptr)]
        stg_open.restype = ctypes.c_long
        if stg_open(path, None, 0x20, None, 0, ctypes.byref(storage)) or not storage:
            return None  # STGM_READ | STGM_SHARE_DENY_WRITE
        try:
            open_stream = ctypes.WINFUNCTYPE(ctypes.c_long, ptr, ctypes.c_wchar_p, ptr, ctypes.c_uint32,
                                             ctypes.c_uint32, ctypes.POINTER(ptr))(table(storage)[4])
            for name in ("EncryptedPackage", "EncryptionInfo"):
                stream = ptr()
                rc = open_stream(storage, name, None, 0x10, 0, ctypes.byref(stream))
                if rc == -2147287038:  # STG_E_FILENOTFOUND
                    return False
                if rc or not stream:
                    return None  # STGM_READ | STGM_SHARE_EXCLUSIVE
                release(stream)
            return True
        finally:
            release(storage)
    finally:
        if hr >= 0:
            ole.CoUninitialize()


def _package_error(path: str) -> dict | None:
    encrypted = _encrypted_package(path)
    if encrypted is False:
        return None
    if encrypted is None:
        return {"ok": False, "error_code": "OFFICE_TARGET_UNVERIFIED",
                "error": "Could not inspect the file. Check access or open it in Office first."}
    return {"ok": False, "error_code": "OFFICE_ENCRYPTED",
            "error": "The file is encrypted. Open it in Office first."}


def _visible_cell_map(page: dict[str, Any]) -> dict[str, Any]:
    """Index the nonempty values of one small, shifted Excel page by original A1 address."""
    rows, cols, values = page.get("row_numbers"), page.get("column_numbers"), page.get("values")
    if not all(isinstance(x, list) and x for x in (rows, cols, values)):
        return {}
    if (len(rows) * len(cols) > 256 or len(values) != len(rows)
            or type(page.get("rows")) is not int or type(page.get("cols")) is not int
            or page.get("rows") != len(rows) or page.get("cols") != len(cols)):
        return {}
    try:
        if not isinstance(page.get("address"), str):
            return {}
        first, left, last, right = openxml_reader._range(page["address"])
        start = page["start_row"]
        if type(start) is not int or start < 1:
            return {}
        first += start - 1
        for axis, low, high in ((rows, first, last), (cols, left, right)):
            if (any(type(n) is not int or not low <= n <= high for n in axis)
                    or any(a >= b for a, b in zip(axis, axis[1:]))):
                return {}
        if rows[-1] == first + len(rows) - 1 and cols[-1] == left + len(cols) - 1:
            return {}  # No hidden row or column has shifted the requested slice.

        cells = {}
        for row, line in zip(rows, values):
            if not isinstance(line, list) or len(line) != len(cols):
                return {}
            for col, value in zip(cols, line):
                if value is None or value == "":
                    continue
                if type(value) not in (str, int, float, bool) or len(cells) >= 40:
                    return {}
                if isinstance(value, str) and len(value) > 768:
                    return {}
                cells[f"{openxml_reader._col_name(col)}{row}"] = value
        # Never emit an incomplete index, even on dense or text-heavy pages.
        encoded = json.dumps(cells, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return cells if len(encoded.encode("utf-8")) <= 768 else {}
    except (KeyError, ValueError):
        return {}


def _office_result(action: str, result: dict[str, Any]) -> dict[str, Any]:
    if action == "excel_read" and result.get("ok") is True and result.get("visible_only") is True:
        cells = _visible_cell_map(result)
        if cells:
            return {**result, "nonempty_cells": cells}
    # A COM failure can follow a successful edit, for example when SaveAs fails.
    if (action in OFFICE_WRITE_ACTIONS and not result.get("ok")
            and result.get("error_code") in (None, "OFFICE_COM_ERROR", "OFFICE_BUSY_EDITING", "OFFICE_UNSAVED_NEEDS_SAVE_AS")):
        return {**result, "do_not_retry": True}
    return result


def execute(
    action: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """
    Execute a native Windows Office COM operation cleanly in the background.

    Returns a normalized result dict with `ok: bool`, action-specific structured fields,
    and actionable `error_code` / `error` when unavailable, busy, or in Protected View.
    """
    try:
        act, payload = validate_office_request(action, params)
    except ValueError as exc:
        return {"ok": False, "error_code": "INVALID_PARAMS", "error": str(exc)}

    eff_timeout = float(timeout) if timeout is not None else _default_timeout(act, payload)
    path = payload.get("file_path")
    candidate = bool(act in openxml_reader.SUFFIXES and path and not payload.get("visible")
                     and not payload.get("instance_pid")
                     and not payload.get("save_as") and os.path.splitext(path)[1].lower() == openxml_reader.SUFFIXES[act]
                     and os.path.isfile(path))
    route = "medium"
    if candidate:
        suite = "powerpoint" if act == "ppt_read" else act.split("_")[0]
        route, reason = _office_read_route(suite, payload, eff_timeout)
        if route == "ambiguous":
            return {"ok": False, "error_code": reason,
                    "error": "Multiple Excel processes have this file open. Choose options.instance_pid from excel_list."}
        if route == "disk":
            fast = _saved_read(act, payload, reason)
            if fast is not None:
                return fast
        else:
            # The ROT can change between probe and read. Forbid opening a stale
            # copy, in particular in an elevated worker or a different instance.
            payload["_attach_only"] = True
    package_error = None
    if (path and not payload.get("_attach_only")
            and (act in openxml_reader.SUFFIXES or act in OFFICE_WRITE_ACTIONS)):
        package_error = _package_error(path)
    if package_error:
        suite = "powerpoint" if act.startswith("ppt_") else act.split("_")[0]
        if candidate or not _office_process_present(suite):
            return package_error
        if suite != "excel":
            route, reason = _office_read_route(suite, payload, eff_timeout)
            if not payload.get("_active_prog_id"):
                if reason == "OFFICE_PROTECTED_VIEW":
                    return {"ok": False, "error_code": reason, "error": "The document is in Protected View."}
                return package_error
        # An already open copy may have been unlocked by the user. Never ask
        # Office to open an encrypted file on the user's behalf.
        payload["_attach_only"] = True
    if not candidate and desktop_scope.is_elevated() and act.startswith("excel_") and act != "excel_list":
        if payload.get("instance_pid"):
            if desktop_scope.is_process_elevated(payload["instance_pid"]) is True:
                route = "elevated"
        elif (act in OFFICE_WRITE_ACTIONS or payload.get("workbook") or (path and os.path.isfile(path))):
            route, error = _pin_live_excel(payload, eff_timeout)
            if error:
                return error
        if act in OFFICE_WRITE_ACTIONS:
            payload["_expected_elevated"] = route == "elevated"
    worker = ps_worker.call if route == "elevated" else ps_worker.call_office
    res = worker("office", payload, timeout=eff_timeout)
    if isinstance(res, dict) and res.get("do_not_retry"):
        return res
    if (payload.get("_attach_only") and isinstance(res, dict)
            and res.get("error_code") in ("OFFICE_ATTACHMENT_LOST", "OFFICE_NOT_INSTALLED")):
        error = package_error or _package_error(path)
        if error:
            return error
    if candidate and route != "disk" and isinstance(res, dict) and res.get("error_code") in (
        "OFFICE_PROTECTED_VIEW", "OFFICE_NOT_INSTALLED",
    ):
        fast = _saved_read(act, payload, res["error_code"])
        if fast is not None:
            return fast
    if not isinstance(res, dict):
        return {"ok": False, "error_code": "WORKER_ERROR", "error": "Invalid response from Office COM worker."}

    # If the daemon runs elevated and the user happened to launch an Admin Office instance,
    # fall back to the elevated worker even when the main worker has not yet been lazy-started
    # (only when attaching to an already-open app without file_path).
    missing = ("OFFICE_NOT_RUNNING", "OFFICE_DOC_NOT_FOUND", "OFFICE_NO_DOCUMENT")
    if (
        res.get("ok") is False and res.get("error_code") in missing
        and desktop_scope.is_elevated() and route != "elevated"
        and not payload.get("file_path") and "_expected_elevated" not in payload
    ):
        alt = ps_worker.call("office", payload, timeout=min(eff_timeout, 12.0))
        if isinstance(alt, dict):
            if alt.get("ok") or alt.get("error_code") == "OFFICE_PROTECTED_VIEW":
                alt["integrity_note"] = "attached_elevated_office"
            if alt.get("do_not_retry") or alt.get("error_code") not in missing:
                return _office_result(act, alt)

    if (
        act in ("status", "list")
        and desktop_scope.is_elevated()
        and res.get("ok")
    ):
        alt = ps_worker.call("office", payload, timeout=min(eff_timeout, 6.0))
        if isinstance(alt, dict) and alt.get("ok") and (alt.get("running") or alt.get("protected_view")):
            res = _merge_status_lists(res, alt)
    elif act == "excel_list" and desktop_scope.is_elevated() and res.get("ok"):
        alt = ps_worker.call("office", payload, timeout=min(eff_timeout, 6.0))
        if isinstance(alt, dict) and alt.get("ok") and (alt.get("workbooks") or alt.get("instances") or alt.get("protected_view")):
            combined = _merge_status_lists(
                {**res, "excel": res.get("workbooks"), "excel_instances": res.get("instances")},
                {**alt, "excel": alt.get("workbooks"), "excel_instances": alt.get("instances")},
            )
            res = {**res, "workbooks": combined["excel"], "count": len(combined["excel"]),
                   "instances": combined["excel_instances"], "protected_view": combined["protected_view"],
                   "integrity_note": "attached_elevated_office"}
    elif (
        act in ("word_list", "ppt_list")
        and desktop_scope.is_elevated()
        and res.get("ok")
        and int(res.get("count") or 0) == 0
        and not (res.get("protected_view") or [])
    ):
        alt = ps_worker.call("office", payload, timeout=min(eff_timeout, 6.0))
        if isinstance(alt, dict) and alt.get("ok") and (int(alt.get("count") or 0) > 0 or (alt.get("protected_view") or [])):
            alt["integrity_note"] = "attached_elevated_office"
            return alt

    return _office_result(act, res)


def quick_overview(
    live_windows: list[dict[str, Any]] | None = None,
    *,
    timeout: float = 2.5,
) -> dict[str, Any]:
    """
    Fast global overview payload for `gui_list_windows(include_context=True)`.

    Takes <1ms (zero COM/subprocess calls) when no Office window is present in `live_windows`.
    When Excel/Word/PowerPoint is open, queries the warm Office COM worker for live open
    workbooks, documents, and presentations (including unsaved ones).
    """
    suites = installed_office_suites()
    if live_windows is not None and not has_open_office_window(live_windows):
        return {
            "available": suites["available"],
            "running": False,
            "wps_mode": suites["wps_mode"],
            "installed": suites["installed"],
            "excel": [],
            "word": [],
            "powerpoint": [],
        }

    st = execute("status", {}, timeout=timeout)
    if not st.get("ok"):
        return {
            "available": suites["available"],
            "running": False,
            "wps_mode": suites["wps_mode"],
            "installed": suites["installed"],
            "excel": [],
            "word": [],
            "powerpoint": [],
            "error": st.get("error"),
        }

    def _compact_excel(items: list[Any]) -> list[dict[str, Any]]:
        out = []
        for it in items:
            if isinstance(it, dict):
                out.append(
                    {
                        "name": it.get("name"),
                        "saved": it.get("saved"),
                        "active_sheet": it.get("active_sheet"),
                        "instance_pid": it.get("instance_pid"),
                        "sheets": it.get("sheets") or [],
                    }
                )
        return out

    def _compact_word(items: list[Any]) -> list[dict[str, Any]]:
        out = []
        for it in items:
            if isinstance(it, dict):
                out.append(
                    {
                        "name": it.get("name"),
                        "saved": it.get("saved"),
                        "paragraph_count": it.get("paragraph_count"),
                        "table_count": it.get("table_count"),
                    }
                )
        return out

    def _compact_ppt(items: list[Any]) -> list[dict[str, Any]]:
        out = []
        for it in items:
            if isinstance(it, dict):
                out.append(
                    {
                        "name": it.get("name"),
                        "saved": it.get("saved"),
                        "slide_count": it.get("slide_count"),
                    }
                )
        return out

    overview: dict[str, Any] = {
        "available": bool(st.get("available")),
        "running": bool(st.get("running")),
        "wps_mode": bool(st.get("wps_mode")),
        "installed": st.get("installed") or suites["installed"],
        "excel": _compact_excel(st.get("excel") or []),
        "word": _compact_word(st.get("word") or []),
        "powerpoint": _compact_ppt(st.get("powerpoint") or []),
    }
    pv = st.get("protected_view") or []
    if pv:
        overview["protected_view"] = pv
    if st.get("wps_note"):
        overview["wps_note"] = st["wps_note"]
    return overview
