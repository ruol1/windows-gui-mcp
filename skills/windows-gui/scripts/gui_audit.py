"""
Lightweight, privacy-safe rolling JSONL action audit log for Windows GUI MCP (v2.2.0).

Records mutating desktop operations (timestamp, tool, task, target app/window,
redacted parameter summary, ok/error_code, elapsed_ms) into `<state_dir>/audit.jsonl`.
Never stores raw typed text, clipboard contents, passwords, or auth tokens.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import threading
from typing import Any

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


def redact_summary(tool: str, args: dict[str, Any]) -> str:
    """Build a concise, privacy-safe summary of tool arguments (never leaks text/secrets)."""
    parts: list[str] = []
    if not isinstance(args, dict):
        return ""
    for key in (
        "action", "key", "button", "direction", "mode", "app", "surface", "role", "name", "selector",
        "workbook", "sheet", "range", "document", "presentation", "slide_index", "position", "target",
    ):
        val = args.get(key)
        if val is not None and val != "":
            s = str(val).strip()
            if len(s) > 40:
                s = s[:39] + "…"
            parts.append(f"{key}={s}")
    if args.get("x") is not None and args.get("y") is not None:
        parts.append(f"xy=({args['x']},{args['y']})")
    if args.get("ref"):
        parts.append(f"ref={args['ref']}")
    if isinstance(args.get("steps"), list):
        parts.append(f"steps={len(args['steps'])}")
    if isinstance(args.get("path"), list):
        parts.append(f"waypoints={len(args['path'])}")
    for path_k in ("file_path", "save_as"):
        pv = args.get(path_k)
        if isinstance(pv, str) and pv.strip():
            parts.append(f"{path_k}={os.path.basename(pv.strip())[:48]}")
    fp_list = args.get("file_paths")
    if isinstance(fp_list, list) and fp_list:
        names = [os.path.basename(str(p).strip())[:32] for p in fp_list[:3] if str(p).strip()]
        parts.append(f"files={len(fp_list)}({','.join(names)})")
    elif isinstance(fp_list, str) and fp_list.strip():
        parts.append(f"files=1({os.path.basename(fp_list.strip())[:32]})")
    # Redact potentially sensitive payload values -> log length/row-count only
    for secret_k in (
        "text", "html", "rtf", "value", "expression", "code", "prompt_text",
        "find_text", "replace_text", "anchor_text", "title", "body", "notes",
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
        u = str(args["url"])
        # Strip query params to avoid logging tokens in URLs
        u_clean = u.split("?", 1)[0]
        if len(u_clean) > 64:
            u_clean = u_clean[:63] + "…"
        parts.append(f"url={u_clean}")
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
    if session_id:
        entry["session_id"] = str(session_id)[:64]
    if task:
        entry["task"] = str(task)[:80]
    if app_name:
        entry["app"] = str(app_name)
    if window_id:
        entry["window_id"] = str(window_id)
    if window_title:
        entry["window"] = str(window_title)[:100]
    if summary:
        entry["summary"] = str(summary)[:220]
    if error_code:
        entry["error_code"] = str(error_code)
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
