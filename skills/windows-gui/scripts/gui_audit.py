"""
Lightweight, privacy-safe rolling JSONL action audit log for Windows GUI MCP (v2.2.0).

Records mutating desktop operations (timestamp, tool, task, target app/window,
redacted parameter summary, ok/error_code, elapsed_ms) into `<state_dir>/audit.jsonl`.
Never stores raw typed text, clipboard contents, passwords, or auth tokens.
"""

from __future__ import annotations

from datetime import datetime
import json
import ntpath
import os
import re
from pathlib import Path
import threading
from typing import Any
from urllib.parse import urlsplit

_LOCK = threading.Lock()
_MAX_BYTES = 1024 * 1024  # 1 MB before single-file rotation -> audit.1.jsonl


def audit_log_path() -> Path:
    base = os.environ.get("AGENT_DESKTOP_HOME") or os.environ.get("PLUGIN_DATA")
    if base:
        p = Path(base)
    else:
        p = Path.home() / ".gemini" / "config" / "plugins" / "windows-gui" / "state"
    p.mkdir(parents=True, exist_ok=True)
    return p / "audit.jsonl"


def _rotate_if_needed(path: Path) -> None:
    try:
        if path.is_file() and path.stat().st_size >= _MAX_BYTES:
            bak = path.with_suffix(".1.jsonl")
            if bak.is_file():
                bak.unlink(missing_ok=True)
            path.replace(bak)
    except Exception:
        pass


def _web_target(value: str) -> str:
    """Keep the HTTP origin and only well-known routes, never opaque path data."""
    if not isinstance(value, str) or re.search(r"[\s\\\x00-\x1f]", value):
        return "[redacted]"
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        return "[redacted]"
    if parts.scheme not in ("http", "https") or not host or not re.fullmatch(r"[A-Za-z0-9.:-]+", host):
        return "[redacted]"
    if ":" in host:
        host = f"[{host}]"
    origin = f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")
    route = parts.path if parts.path in ("/", "/auth", "/login", "/logout", "/search") else ""
    return (origin + route)[:64]


def _file_label(value: str) -> str:
    path = value.strip()
    drive, rest = ntpath.splitdrive(path)
    if (":" in rest or "?" in rest or "#" in rest or not rest
            or (len(drive) == 2 and rest.startswith(("//", "\\\\")))):
        return "[redacted]"
    name = ntpath.basename(path)
    return name[:48] if name and name.isprintable() else "[redacted]"


def redact_summary(tool: str, args: dict[str, Any]) -> str:
    """Retain operation metadata and counts, not arbitrary locators or payloads."""
    parts: list[str] = []
    if not isinstance(args, dict):
        return ""
    action = args.get("action")
    if isinstance(action, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", action):
        parts.append(f"action={action}")
    for key, choices in (
        ("button", ("left", "right", "middle", "x1", "x2")),
        ("mode", ("auto", "uia", "paste", "unicode_type")),
        ("direction", ("left", "right", "new", "close", "overview") if action == "switch_desktop"
         else ("up", "down", "left", "right")),
        ("surface", ("window", "focused", "menu", "sheet", "taskbar", "system-tray",
                     "system-tray-overflow", "start-menu", "action-center", "quick-settings")),
    ):
        if args.get(key) in choices:
            parts.append(f"{key}={args[key]}")
    if type(args.get("slide_index")) is int:
        parts.append(f"slide_index={args['slide_index']}")
    if all(type(args.get(k)) in (int, float) for k in ("x", "y")):
        parts.append(f"xy=({args['x']},{args['y']})")
    if isinstance(args.get("steps"), list):
        parts.append(f"steps={len(args['steps'])}")
    if isinstance(args.get("path"), list):
        parts.append(f"waypoints={len(args['path'])}")
    for path_k in ("file_path", "save_as"):
        pv = args.get(path_k)
        if isinstance(pv, str) and pv.strip():
            parts.append(f"{path_k}={_file_label(pv)}")
    fp_list = args.get("file_paths")
    if isinstance(fp_list, list) and fp_list:
        parts.append(f"files={len(fp_list)}")
    elif isinstance(fp_list, str) and fp_list.strip():
        parts.append("files=1")
    # Redact potentially sensitive payload values -> log length/row-count only
    for secret_k in (
        "text", "html", "rtf", "value", "expression", "code", "prompt_text",
        "find_text", "replace_text", "anchor_text", "title", "body", "notes",
        "key", "app", "name", "selector", "label", "option_text", "ref", "target",
        "workbook", "sheet", "range", "document", "presentation",
    ):
        val = args.get(secret_k)
        if isinstance(val, str) and val:
            parts.append(f"{secret_k}_len={len(val)}")
    for mat_k in ("values", "table_data"):
        mv = args.get(mat_k)
        if isinstance(mv, list):
            parts.append(f"{mat_k}_rows={len(mv)}")
        elif mv is not None:
            parts.append(f"{mat_k}=scalar")
    if args.get("url"):
        parts.append(f"url={_web_target(args['url'])}")
    if args.get("press_enter"):
        parts.append("enter=true")
    return " ".join(parts)


def record_action(
    *,
    tool: str,
    session_id: str | None = None,
    task: str | None = None,
    window_id: str | None = None,
    window_title: str | None = None,
    app_name: str | None = None,
    summary: str = "",
    ok: bool = True,
    error_code: str | None = None,
    elapsed_ms: float | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "tool": str(tool),
        "ok": bool(ok),
    }
    # Session, app and explicit task labels are metadata. Do not retain URL,
    # path, command-line or credential syntax passed in their place.
    for key, value, pattern in (
        ("session_id", session_id, r"[\w.-]{1,64}"),
        ("task", task, r"[\w .()（）…-]+"),
        ("app", app_name, r"[\w .-]{1,64}"),
    ):
        if value:
            label = str(value)
            command_or_secret = re.search(
                r"(?i)(?:^|\s)-{1,2}[a-z]|\.(?:exe|cmd|com|bat|ps1)\s+\S|"
                r"\b(?:bearer|basic|password|token|api[ _-]?key|secret)\s+\S", label)
            entry[key] = label[:80] if not command_or_secret and re.fullmatch(pattern, label) else "[redacted]"
    if window_id and re.fullmatch(r"w-[0-9]+", str(window_id)):
        entry["window_id"] = str(window_id)
    if window_title:
        entry["window_len"] = len(str(window_title))
    if summary:
        # Callers provide only redacted parameters or aggregate counts.
        entry["summary"] = str(summary)[:220]
    if error_code:
        code = str(error_code)
        entry["error_code"] = code if re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code) else "ERROR"
    if elapsed_ms is not None:
        entry["elapsed_ms"] = round(float(elapsed_ms), 1)

    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with _LOCK:
        try:
            path = audit_log_path()
            _rotate_if_needed(path)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception:
            pass
    return entry


def read_recent(limit: int = 30) -> dict[str, Any]:
    lim = max(1, min(200, int(limit)))
    path = audit_log_path()
    entries: list[dict[str, Any]] = []
    if path.is_file():
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for raw in lines[-lim:]:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entries.append(json.loads(raw))
                except ValueError:
                    continue
        except Exception as exc:
            return {"ok": False, "path": str(path), "error": str(exc), "entries": []}
    return {
        "ok": True,
        "path": str(path),
        "count": len(entries),
        "entries": entries,
    }


def clear() -> dict[str, Any]:
    with _LOCK:
        path = audit_log_path()
        try:
            path.unlink(missing_ok=True)
            path.with_suffix(".1.jsonl").unlink(missing_ok=True)
        except Exception as exc:
            return {"ok": False, "path": str(path), "error": str(exc)}
    return {"ok": True, "path": str(path), "cleared": True}
