"""
Windows Native Office Background Structured Channel (Excel / Word / PowerPoint).

Provides zero-install, non-focus-stealing, clipboard-untouched structured read/write
over Windows Office COM via the persistent Medium-Integrity PowerShell worker
(`ps_worker.call_office`), supporting both already-open (including unsaved!) Office
windows via the COM Running Object Table (ROT) and silent on-demand file access.
"""

from __future__ import annotations

import json
import os
import re
import threading
from typing import Any

import desktop_scope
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
_PPT_TARGETS = frozenset({"", "title", "body", "notes"})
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
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer between {lo} and {hi}.")
    try:
        iv = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an integer between {lo} and {hi}.") from exc
    if iv < lo or iv > hi:
        raise ValueError(f"{field_name} must be between {lo} and {hi} (got {iv}).")
    return iv


_ACTION_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    "status": frozenset(),
    "list": frozenset(),
    "excel_list": frozenset(),
    "excel_read": frozenset({"workbook", "sheet", "range", "include_formulas", "max_rows", "max_cols", "value_mode", "start_row", "visible_only"}),
    "excel_write": frozenset({"workbook", "sheet", "range", "values", "create_sheet", "autofit"}),
    "excel_format": frozenset({"workbook", "sheet", "range", "bold", "italic", "font_size", "font_color", "bg_color", "number_format", "autofit"}),
    "excel_save": frozenset({"workbook"}),
    "word_list": frozenset(),
    "word_read": frozenset({"document", "include_tables", "max_paragraphs", "max_chars", "start_paragraph"}),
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
    # Flatten optional nested `options` dict so top-level & options work uniformly
    opts = raw_in.pop("options", None)
    if opts is not None:
        if not isinstance(opts, dict):
            raise ValueError("`options` must be a JSON object/dict.")
        for ok_k, ok_v in opts.items():
            if ok_v is not None and raw_in.get(ok_k) is None:
                raw_in[ok_k] = ok_v

    cleaned: dict[str, Any] = {"action": act}
    for k, v in raw_in.items():
        if v is None or k == "action":
            continue
        cleaned[k] = v

    # Reject unknown/misspelled keys early with actionable list of valid options
    allowed = _COMMON_KEYS | _ACTION_ALLOWED_KEYS[act]
    unknown = sorted(k for k in cleaned if k != "action" and k not in allowed)
    if unknown:
        valid_opts = sorted(_ACTION_ALLOWED_KEYS[act])
        raise ValueError(
            f"Unknown parameter/option(s) for {act}: {', '.join(unknown)}. "
            f"Valid options for {act}: {', '.join(valid_opts) or 'none'}."
        )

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
    if "visible_only" in cleaned:
        if not isinstance(cleaned["visible_only"], bool):
            raise ValueError("visible_only must be a boolean (True or False).")
    if "max_paragraphs" in cleaned:
        cleaned["max_paragraphs"] = _validate_positive_int(cleaned["max_paragraphs"], "max_paragraphs", 1, 2000)
    if "start_paragraph" in cleaned:
        cleaned["start_paragraph"] = _validate_positive_int(cleaned["start_paragraph"], "start_paragraph", 1, 1000000)
    if "max_chars" in cleaned:
        cleaned["max_chars"] = _validate_positive_int(cleaned["max_chars"], "max_chars", 100, 200000)
    if "slide_index" in cleaned:
        cleaned["slide_index"] = _validate_positive_int(cleaned["slide_index"], "slide_index", 1, 10000)
    if "start_slide" in cleaned:
        cleaned["start_slide"] = _validate_positive_int(cleaned["start_slide"], "start_slide", 1, 10000)
    if "max_slides" in cleaned:
        cleaned["max_slides"] = _validate_positive_int(cleaned["max_slides"], "max_slides", 1, 200)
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
        pos = str(cleaned.get("position") or "end").strip().lower()
        if pos not in _WORD_POSITIONS:
            raise ValueError(f"word_insert `position` must be one of: {', '.join(sorted(_WORD_POSITIONS))}.")
        cleaned["position"] = pos
        if pos in ("after_text", "before_text") and not str(cleaned.get("anchor_text") or ""):
            raise ValueError(f"word_insert with position='{pos}' requires non-empty `anchor_text` in `options`.")
        has_table = cleaned.get("table_data") is not None
        has_text = bool(str(cleaned.get("text") or ""))
        if not has_table and not has_text:
            raise ValueError("word_insert requires `text` (paragraph) or `values`/`options.table_data` (2D table rows).")
        if has_table:
            td = cleaned["table_data"]
            if not isinstance(td, list) or len(td) == 0:
                raise ValueError("word_insert `table_data` must be a non-empty 2D list.")

    elif act == "ppt_write":
        if "slide_index" not in cleaned:
            raise ValueError("ppt_write requires 1-based `slide_index` (e.g. slide_index=1).")
        tgt = str(cleaned.get("target") or "").strip().lower()
        if tgt not in _PPT_TARGETS:
            raise ValueError("ppt_write `target` must be one of: 'title', 'body', 'notes'.")
        if tgt:
            cleaned["target"] = tgt
        else:
            cleaned.pop("target", None)
        # Accept intuitive field aliases (`title`/`body`/`notes`) when caller omits `text`
        if "text" not in cleaned and not str(cleaned.get("find_text") or ""):
            for alias_k in (tgt, "body", "title", "notes"):
                if alias_k and alias_k in cleaned and cleaned[alias_k] is not None:
                    cleaned["text"] = str(cleaned[alias_k])
                    if not tgt and alias_k in ("title", "body", "notes"):
                        cleaned["target"] = alias_k
                    break
        has_find = bool(str(cleaned.get("find_text") or ""))
        if has_find and "replace_text" not in cleaned:
            raise ValueError("ppt_write with `find_text` also requires `replace_text` in `options`.")
        if not has_find and "text" not in cleaned:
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
    for key in ("excel", "word", "powerpoint"):
        p_items = list(primary.get(key) or [])
        seen = {(str(x.get("full_path") or "").lower(), str(x.get("name") or "").lower()) for x in p_items if isinstance(x, dict)}
        for item in secondary.get(key) or []:
            if not isinstance(item, dict):
                continue
            sig = (str(item.get("full_path") or "").lower(), str(item.get("name") or "").lower())
            if sig not in seen:
                seen.add(sig)
                p_items.append(item)
        merged[key] = p_items
    merged["running"] = bool(primary.get("running") or secondary.get("running"))
    pv_out: list[Any] = []
    pv_seen: set[tuple[str, str, str]] = set()
    for item in list(primary.get("protected_view") or []) + list(secondary.get("protected_view") or []):
        if isinstance(item, dict):
            sig = (
                str(item.get("app") or "").lower(),
                str(item.get("caption") or "").lower(),
                str(item.get("source") or "").lower(),
            )
            if sig in pv_seen:
                continue
            pv_seen.add(sig)
        pv_out.append(item)
    merged["protected_view"] = pv_out
    return merged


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
    res = ps_worker.call_office("office", payload, timeout=eff_timeout)
    if not isinstance(res, dict):
        return {"ok": False, "error_code": "WORKER_ERROR", "error": "Invalid response from Office COM worker."}

    # If the daemon runs elevated and the user happened to launch an Admin Office instance,
    # fall back to the elevated worker even when the main worker has not yet been lazy-started
    # (only when attaching to an already-open app without file_path).
    if (
        desktop_scope.is_elevated()
        and not payload.get("file_path")
        and res.get("error_code") in ("OFFICE_NOT_RUNNING", "OFFICE_DOC_NOT_FOUND", "OFFICE_NO_DOCUMENT")
    ):
        alt = ps_worker.call("office", payload, timeout=min(eff_timeout, 12.0))
        if isinstance(alt, dict) and (alt.get("ok") or alt.get("error_code") == "OFFICE_PROTECTED_VIEW"):
            alt["integrity_note"] = "attached_elevated_office"
            return alt

    if (
        act in ("status", "list")
        and desktop_scope.is_elevated()
        and res.get("ok")
        and not res.get("running")
    ):
        alt = ps_worker.call("office", payload, timeout=min(eff_timeout, 6.0))
        if isinstance(alt, dict) and alt.get("ok") and (alt.get("running") or alt.get("protected_view")):
            res = _merge_status_lists(res, alt)
    elif (
        act in ("excel_list", "word_list", "ppt_list")
        and desktop_scope.is_elevated()
        and res.get("ok")
        and int(res.get("count") or 0) == 0
        and not (res.get("protected_view") or [])
    ):
        alt = ps_worker.call("office", payload, timeout=min(eff_timeout, 6.0))
        if isinstance(alt, dict) and alt.get("ok") and (int(alt.get("count") or 0) > 0 or (alt.get("protected_view") or [])):
            alt["integrity_note"] = "attached_elevated_office"
            return alt

    return res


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
