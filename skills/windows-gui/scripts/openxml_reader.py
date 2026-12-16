"""Read local Office packages without starting Office or following external relationships."""
from __future__ import annotations

import datetime as dt
import math
from pathlib import Path
import posixpath
import re
import struct
from typing import Any
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
from xml.parsers import expat
import zipfile
import zlib

MAX_TOTAL = 96 * 1024 * 1024
MAX_XML = 16 * 1024 * 1024
MAX_ENTRIES = 8192
MAX_NODES = 400_000
MAX_OUTPUT = 4_000_000
SUFFIXES = {"excel_read": ".xlsx", "word_read": ".docx", "ppt_read": ".pptx"}


class UnsafePackage(ValueError):
    """A file that must not be forwarded to a more permissive parser."""


class Unsupported(ValueError):
    """A feature requiring the Office implementation, e.g. a named range."""


class _Tree(ET.TreeBuilder):
    def __init__(self, package: _Package):
        super().__init__()
        self.package = package
        self.depth = 0
        self.has_choices = False

    def doctype(self, name, pubid, system):
        raise UnsafePackage("Document type declarations and entities are not allowed.")

    def start(self, tag, attrs):
        self.depth += 1
        self.package.nodes += 1
        if self.depth > 120 or self.package.nodes > MAX_NODES:
            raise UnsafePackage("XML nesting or node budget exceeded.")
        # Both Transitional and Strict OpenXML use the same local element names.
        local = tag.rsplit("}", 1)[-1]
        if local == "AlternateContent":
            self.has_choices = True
        return super().start(local, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag.rsplit("}", 1)[-1])


def _expand_choices(parent: ET.Element) -> None:
    """Keep exactly one supported markup-compatibility branch at every level."""
    updated = []
    changed = False
    for child in parent:
        if len(child):
            _expand_choices(child)
        if child.tag != "AlternateContent":
            updated.append(child)
            continue
        changed = True
        chosen = None
        for branch in child.findall("Choice"):
            # Known Office extensions whose core text/shape descendants are readable.
            if set(branch.get("Requires", "").split()) <= {
                "wps", "wpg", "w14", "w15", "p14", "p15", "a14", "a15", "asvg", "a16",
            }:
                chosen = branch
                break
        if chosen is None:
            chosen = child.find("Fallback")
        if chosen is not None:
            updated.extend(chosen)
    if changed:
        parent[:] = updated


def _attr(el: ET.Element | None, key: str, default: str = "") -> str:
    if el is not None:
        for k, v in el.attrib.items():
            if k.rsplit("}", 1)[-1] == key:
                return v
    return default


def _rid(el: ET.Element, field: str = "id") -> str:
    # p:sldId carries both an unqualified numeric id and an r:id.
    for name, value in el.attrib.items():
        if name.endswith("}" + field) and "relationships" in name:
            return value
    return el.get(field, "")


def _on(raw: str | None) -> bool:
    return (raw or "").casefold() in ("1", "true", "on", "yes")


def _check_directory(handle) -> None:
    # ZipFile constructs a ZipInfo per member before infolist() is available.
    # Bound the directory itself before that allocation. Standard Office packages
    # fitting these limits do not need a ZIP64 directory.
    size = handle.seek(0, 2)
    if size > MAX_TOTAL + 8 * 1024 * 1024:
        raise UnsafePackage("Compressed package exceeds the size limit.")
    handle.seek(max(0, size - 65557))
    tail = handle.read()
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0 or pos + 22 > len(tail):
        raise ValueError("Missing ZIP directory.")
    count, length = struct.unpack_from("<HI", tail, pos + 10)
    if count > MAX_ENTRIES or length > 2 * 1024 * 1024 or (pos >= 20 and tail[pos-20:pos-16] == b"PK\x06\x07"):
        raise UnsafePackage("Oversized or unsupported ZIP directory.")
    handle.seek(0)


class _Package:
    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self.nodes = 0
        self.output = 0
        self.parts: dict[str, ET.Element] = {}
        self.paths: set[str] = set()
        items = archive.infolist()
        if len(items) > MAX_ENTRIES or sum(i.file_size for i in items) > MAX_TOTAL:
            raise UnsafePackage("Archive exceeds the entry or uncompressed size limit.")
        for info in items:
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise UnsafePackage("Only stored and deflated Office parts are supported.")
            name = info.filename.rstrip("/")
            if (not name or name.startswith("/") or "\\" in name or ":" in name or
                    any(p in ("", ".", "..") for p in name.split("/")) or info.orig_filename != info.filename):
                raise UnsafePackage("Unsafe path in archive.")
            if info.is_dir():
                continue
            if name in self.paths:
                raise UnsafePackage("Duplicate archive member.")
            if name.lower().endswith((".xml", ".rels")) and info.file_size > MAX_XML:
                raise UnsafePackage("XML part exceeds the size limit.")
            self.paths.add(name)

    def xml(self, name: str, *, optional: bool = False) -> ET.Element:
        if name not in self.paths:
            if optional:
                return ET.Element("missing")
            raise ValueError("Missing required Office part: " + name)
        if name not in self.parts:
            data = self.data(name)
            tree = _Tree(self)
            root = ET.fromstring(data, parser=ET.XMLParser(target=tree))
            if tree.has_choices:
                _expand_choices(root)
            self.parts[name] = root
        return self.parts[name]

    def data(self, name: str) -> bytes:
        info = self.archive.getinfo(name)
        if info.file_size > MAX_XML:
            raise UnsafePackage("XML part exceeds the size limit.")
        with self.archive.open(info) as stream:
            data = stream.read(MAX_XML + 1)
        if len(data) != info.file_size or len(data) > MAX_XML:
            raise UnsafePackage("Unexpected decompressed size.")
        return data

    def rels(self, source: str) -> dict[str, tuple[str, str]]:
        parent, leaf = posixpath.split(source)
        name = posixpath.join(parent, "_rels", leaf + ".rels")
        result = {}
        for item in self.xml(name, optional=True).findall("Relationship"):
            if item.get("TargetMode", "").casefold() == "external":
                continue
            target = unquote(item.get("Target", ""))
            uri = urlsplit(target)
            if uri.scheme or uri.netloc or "\\" in target or "\x00" in target or ":" in uri.path:
                raise UnsafePackage("Unsafe internal relationship path.")
            path = posixpath.normpath(posixpath.join(parent, uri.path)) if not uri.path.startswith("/") else uri.path[1:]
            if path in ("", ".", "..") or path.startswith(("../", "/")) or ".." in path.split("/"):
                raise UnsafePackage("Relationship escapes the Office package.")
            result[item.get("Id", "")] = (item.get("Type", "").rsplit("/", 1)[-1], path)
        return result

    def main(self, default: str) -> str:
        return next((v for k, v in self.rels("").values() if k == "officeDocument"), default)

    def charge(self, value: Any) -> None:
        if isinstance(value, (list, dict)):
            for child in (value.values() if isinstance(value, dict) else value):
                self.charge(child)
        self.output += max(1, len(value)) if isinstance(value, str) else 1
        if self.output > MAX_OUTPUT:
            raise UnsafePackage("Output budget exceeded. Request a smaller page or range.")


def _number(text: str) -> int | float | str:
    try:
        value = float(text)
        if not math.isfinite(value):
            return text
        return int(text) if re.fullmatch(r"[-+]?\d{1,30}", text) else value
    except ValueError:
        return text


def _col(s: str) -> int:
    result = 0
    for ch in s.upper():
        result = result * 26 + ord(ch) - 64
    if not 1 <= result <= 16384:
        raise ValueError("Excel column out of range.")
    return result


def _col_name(index: int) -> str:
    text = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        text = chr(65 + rem) + text
    return text


def _coord(address: str) -> tuple[int, int]:
    match = re.fullmatch(r"\$?([A-Za-z]{1,3})\$?(\d{1,7})", address)
    if not match or not 1 <= int(match[2]) <= 1048576:
        raise Unsupported("Expected an A1 reference.")
    return int(match[2]), _col(match[1])


def _range(address: str) -> tuple[int, int, int, int]:
    parts = address.strip().split(":")
    if len(parts) > 2:
        raise Unsupported("Unsupported range.")
    if len(parts) == 2 and all(re.fullmatch(r"\$?[A-Za-z]{1,3}", part) for part in parts):
        parts = [parts[0] + "1", parts[1] + "1048576"]
    if len(parts) == 2 and all(re.fullmatch(r"\$?\d+", part) for part in parts):
        parts = ["A" + parts[0], "XFD" + parts[1]]
    r1, c1 = _coord(parts[0])
    r2, c2 = _coord(parts[-1])
    return min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)


def _address(r1: int, c1: int, r2: int, c2: int) -> str:
    a, b = f"{_col_name(c1)}{r1}", f"{_col_name(c2)}{r2}"
    return a if a == b else f"{a}:{b}"


def _excel_text(value: str) -> str:
    # Decode once, so the literal escape "_x005F_x000D_" stays "_x000D_".
    if "_x" not in value:
        return value
    decoded = re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m[1], 16)), value)
    return decoded.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def _rich(item: ET.Element | None) -> str:
    if item is None:
        return ""
    phonetic = set(item.findall("rPh/t"))
    return _excel_text("".join(t.text or "" for t in item.iter("t") if t not in phonetic))


def _formats(styles: ET.Element) -> list[tuple[int, str, bool]]:
    codes = {int(n.get("numFmtId", "0")): n.get("formatCode", "") for n in styles.findall("numFmts/numFmt")}
    formats = []
    for xf in styles.findall("cellXfs/xf"):
        num = int(xf.get("numFmtId", "0"))
        code = codes.get(num, "")
        simple = re.sub(r'"[^"]*"|\\.|\[(?![hms]+\])[^]]*\]|_.|\*.', "", code, flags=re.I)
        is_date = (14 <= num <= 22 or 27 <= num <= 36 or 45 <= num <= 47 or 50 <= num <= 58 or
                   bool(re.search(r"[ymdhs]", simple, flags=re.I)))
        formats.append((num, code, is_date))
    return formats


def _date(value: int | float, epoch1904: bool) -> str:
    # The 1900 date system retains Excel's fictitious leap day.
    # Serial fractions around an exact second often differ by a few microseconds.
    # Round to Office millisecond precision before dropping sub-second display digits.
    days, millis = divmod(round(value * 86_400_000), 86_400_000)
    base = dt.datetime(1904, 1, 1) if epoch1904 else dt.datetime(1899, 12, 30 if days >= 60 else 31)
    date = base + dt.timedelta(days=days, milliseconds=millis)
    day = "1900-02-29" if not epoch1904 and days == 60 else date.date().isoformat()
    return day if date.time() == dt.time() else day + date.strftime(" %H:%M:%S")


def _cell(el: ET.Element, shared: list[str], styles: list, epoch: bool, mode: str) -> Any:
    kind = el.get("t", "n")
    value = el.findtext("v")
    if kind == "inlineStr":
        return _rich(el.find("is"))
    if value is None or (value == '' and kind != 'str'):
        return None
    if kind == "s":
        index = int(value)
        if not 0 <= index < len(shared):
            raise ValueError("Invalid shared string index.")
        return shared[index]
    if kind == "b":
        return ("TRUE" if _on(value) else "FALSE") if mode == "formatted" else _on(value)
    if kind == "d":
        return value.replace("T", " ").removesuffix("Z")
    if kind != "n":
        return _excel_text(value) if kind == "str" else value
    num = _number(value)
    if mode == "raw" or isinstance(num, str):
        return num
    index = int(el.get("s", "0"))
    fmt, code, is_date = styles[index] if 0 <= index < len(styles) else (0, "", False)
    if is_date:
        return _date(num, epoch)
    if mode == "formatted":
        if fmt in (9, 10) or "%" in code:
            precision = 2 if fmt == 10 else 0
            if "." in code:
                precision = min(15, len(code.split(".")[1].split("%")[0]))
            return f"{num:.{precision}%}"
        if fmt in (2, 4):
            return format(num, ",.2f" if fmt == 4 else ".2f")
        return str(num)
    return num


def _indices(lo: int, hi: int, hidden: set[int], start: int, cap: int) -> tuple[list[int], int]:
    blocked = sorted(i for i in hidden if lo <= i <= hi)
    size = hi - lo + 1 - len(blocked)
    if start > size:
        return [], size
    first = lo + start - 1
    for n in blocked:
        if n > first:
            break
        first += 1
    out = []
    for i in range(first, hi + 1):
        if i not in hidden:
            out.append(i)
            if len(out) >= cap:
                break
    return out, size


_A1_TOKEN = re.compile(r'(?<![\w.$\\])(\$?)([A-Za-z]{1,3})(\$?)([1-9][0-9]{0,6})(?![\w.(])')


def _shared_formula(master: tuple[int, int, str] | None, row: int, col: int) -> str | None:
    """Translate plain A1 references. Never guess a structured, 3-D or named expression."""
    if not master:
        return None
    r, c, source = master
    if (len(source) > 8192 or any(ch in source for ch in ("\"", "'", "!", "[", "]", "#", "\\"))
            or re.search(r"(?<![\w$])\$?(?:\d+|[A-Za-z]{1,3})\s*:\s*\$?(?:\d+|[A-Za-z]{1,3})(?![\w$])", source)
            or re.search(r"\b[A-Za-z]{1,3}\d+\s+\(", source)):
        return None

    def shift(match):
        x, y = _col(match[2]), int(match[4])
        if not match[1]:
            x += col - c
        if not match[3]:
            y += row - r
        if not (1 <= x <= 16384 and 1 <= y <= 1048576):
            raise ValueError("Shifted reference out of range.")
        return f"{match[1]}{_col_name(x)}{match[3]}{y}"

    try:
        return _A1_TOKEN.sub(shift, source)
    except ValueError:
        return None


def _worksheet_target(book: ET.Element, rels: dict, p: dict) -> tuple[ET.Element, str] | dict:
    tabs = book.findall("sheets/sheet")
    sheets = [s for s in tabs if rels.get(_rid(s), ("worksheet",))[0] == "worksheet"]
    if not sheets:
        raise ValueError("Workbook contains no worksheets.")
    active = int(_attr(book.find("bookViews/workbookView"), "activeTab", "0"))
    sheet = tabs[active] if 0 <= active < len(tabs) and tabs[active] in sheets else sheets[0]
    spec = str(p.get("sheet") or "")
    if spec.strip():
        mode = ""
        if spec.lower().startswith(("index:", "name:")):
            mode, spec = spec.lower().split(":", 1)
            if not (spec.isascii() and spec.isdecimal()):
                return {"ok": False, "error_code": "INVALID_PARAMS",
                        "error": "Expected name:<digits> or index:<digits>."}
            if mode == "name" and len(spec) > 31:
                return {"ok": False, "error_code": "INVALID_PARAMS",
                        "error": "Worksheet names cannot exceed 31 characters."}
        digits = spec.lstrip("0")
        index = (int(digits) if mode != "name" and spec.isascii() and spec.isdecimal()
                 and 0 < len(digits) <= 10 else 0)
        by_index = 1 <= index <= len(sheets)
        if mode == "index" and not by_index:
            return {"ok": False, "error_code": "INVALID_PARAMS", "error": "Worksheet index out of range."}
        matches = [] if mode == "index" else [s for s in sheets if s.get("name", "").lower() == spec.lower()]
        if by_index:
            sheet = sheets[index - 1]
            if any(s is not sheet for s in matches):
                return {"ok": False, "error_code": "OFFICE_AMBIGUOUS",
                        "error": f'Sheet "{spec}" is ambiguous. For the sheet named "{spec}" pass '
                                 f'sheet="name:{spec}". For position {index} pass sheet="index:{index}".'}
        else:
            if not matches:
                names = []
                for tab in sheets[:16]:
                    name = tab.get("name", "")
                    if not name or len(name) > 64 or not name.strip():
                        break  # Do not shift the 1-based index after a malformed name.
                    names.append(name)
                error = ("Worksheet not found. Check the sheet name or 1-based index. "
                         "Use excel_write with options.create_sheet=true only if creation was requested.")
                if any(n.isascii() and n.isdecimal() for n in names):
                    error += " For numeric sheet names pass name:<digits>."
                return {"ok": False, "error_code": "WORKSHEET_NOT_FOUND", "error": error,
                        "sheets": names, "sheets_truncated": len(names) < len(sheets)}
            if len(matches) != 1:
                return {"ok": False, "error_code": "OFFICE_AMBIGUOUS",
                        "error": "Multiple worksheets match. Specify a 1-based index."}
            sheet = matches[0]
    if _rid(sheet) and _rid(sheet) not in rels:
        raise ValueError("Missing internal worksheet relationship.")
    return sheet, rels.get(_rid(sheet), ("", f"xl/worksheets/sheet{sheets.index(sheet)+1}.xml"))[1]


def _excel(pkg: _Package, file: Path, p: dict) -> dict:
    main = pkg.main("xl/workbook.xml")
    book = pkg.xml(main)
    rels = pkg.rels(main)
    parts = {kind: path for kind, path in rels.values()}
    epoch = _on(_attr(book.find("workbookPr"), "date1904"))
    target = _worksheet_target(book, rels, p)
    if isinstance(target, dict):
        return target
    sheet, sheet_path = target
    page = pkg.xml(sheet_path)
    if page.tag != "worksheet":
        raise ValueError("Invalid worksheet part.")
    shared = [_rich(si) for si in pkg.xml(parts.get("sharedStrings", "xl/sharedStrings.xml"), optional=True).findall("si")]
    styles = _formats(pkg.xml(parts.get("styles", "xl/styles.xml"), optional=True))
    cells: dict[tuple[int, int], ET.Element] = {}
    masters = {}
    hidden_rows: set[int] = set()
    hidden_cols: set[int] = set()
    visible = bool(p.get("visible_only"))
    rows_explicit: set[int] | None = set() if visible and _on(_attr(page.find("sheetFormatPr"), "zeroHeight")) else None
    if visible:
        spans = []
        for item in page.findall("cols/col"):
            if _on(item.get("hidden")):
                left, right = int(item.get("min", "1")), int(item.get("max", "1"))
                if not 1 <= left <= right <= 16384:
                    raise ValueError("Invalid column span.")
                spans.append((left, right))
        end = 0
        for left, right in sorted(spans):
            hidden_cols.update(range(max(left, end+1), right+1))
            end = max(end, right)
    r = 0
    for row in page.findall("sheetData/row"):
        r = int(row.get("r", r+1))
        if not 1 <= r <= 1048576:
            raise ValueError("Invalid row index.")
        if visible and _on(row.get("hidden")):
            hidden_rows.add(r)
        elif rows_explicit is not None:
            rows_explicit.add(r)
        col = 0
        for cell in row.findall("c"):
            if cell.get("r"):
                try:
                    cr, col = _coord(cell.get("r", ""))
                except Unsupported as exc:
                    raise ValueError("Invalid worksheet cell reference.") from exc
                if cr != r:
                    raise ValueError("Cell row does not match parent.")
            else:
                col += 1
                if col > 16384:
                    raise ValueError("Invalid cell column.")
            cells[r, col] = cell
            if p.get("include_formulas"):
                formula = cell.find("f")
                if formula is not None and formula.text and formula.get("t") == "shared":
                    masters[formula.get("si")] = (r, col, formula.text)
    address = str(p.get("range") or "")
    if address:
        r1, c1, r2, c2 = _range(address)
    elif cells:
        r1, c1 = min(cells)[0], min(col for _, col in cells)
        r2, c2 = max(cells)[0], max(col for _, col in cells)
    else:
        r1 = r2 = c1 = c2 = 1
    start, mode = int(p.get("start_row", 1)), p.get("value_mode", "typed")
    row_cap = min(2000, p.get("max_rows", 200))
    if rows_explicit is None:
        rows, total = _indices(r1, r2, hidden_rows, start, row_cap)
    else:
        # zeroHeight hides the implicit gaps. Avoid materializing a million row IDs.
        shown = sorted(n for n in rows_explicit if r1 <= n <= r2)
        total = len(shown)
        rows = shown[start-1:start-1+row_cap]
    cols, width = _indices(c1, c2, hidden_cols, 1, min(200, p.get("max_cols", 40)))
    if not cols:
        rows, total = [], 0
    values, formulas = [], []
    missing_cache = unresolved = 0
    for row_no in rows:
        row_values, row_formulas = [], []
        for col in cols:
            item = cells.get((row_no, col))
            value = None if item is None else _cell(item, shared, styles, epoch, mode)
            formula = item.find("f") if item is not None else None
            if value is None and mode == "formatted" and formula is None:
                value = ""
            pkg.charge(value)
            row_values.append(value)
            if formula is not None and value is None:
                missing_cache += 1
            if p.get("include_formulas"):
                expr = None
                if formula is not None:
                    body = formula.text
                    if not body and formula.get("t") == "shared":
                        body = _shared_formula(masters.get(formula.get("si")), row_no, col)
                    if not body:
                        unresolved += 1
                    expr = "=" + body if body else None
                elif item is not None:
                    expr = _cell(item, shared, styles, epoch, "raw")
                pkg.charge(expr)
                row_formulas.append(expr)
        values.append(row_values)
        if p.get("include_formulas"):
            formulas.append(row_formulas)
    src = _address(r1, c1, r2, c2)
    addr = src if visible or not rows else _address(rows[0], cols[0], rows[-1], cols[-1])
    more = bool(rows) and start-1+len(rows) < total
    pkg.charge(sheet.get("name"))
    out = dict(workbook=file.name, sheet=sheet.get("name"), address=addr, start_row=start, value_mode=mode,
               visible_only=visible, rows=len(rows), cols=len(cols) if rows else 0,
               total_rows=r2-r1+1, total_cols=c2-c1+1, values=values, truncated=more or (bool(rows) and len(cols) < width),
               formula_source="saved_cache")
    if src != addr:
        out["source_address"] = src
    if more:
        out["next_start_row"] = start + len(rows)
    if visible:
        out.update(total_visible_rows=total, row_numbers=rows, column_numbers=cols if rows else [])
    if p.get("include_formulas"):
        out["formulas"] = formulas
    if unresolved:
        out["unresolved_formula_count"] = unresolved
        out["formula_note"] = "Null formulas could not be expanded. Open in Excel to read their exact expressions."
    if missing_cache:
        out["uncached_formula_count"] = missing_cache
    if mode == "formatted":
        out["format_note"] = "Approximate saved formats. Office is required for exact display rendering."
    return out


def _word_deleted(node: ET.Element) -> bool:
    return (node.tag in ("del", "moveFrom") or
            (node.tag == "tr" and node.find("trPr/del") is not None) or
            (node.tag == "tc" and node.find("tcPr/cellDel") is not None))


def _word_children(parent: ET.Element, kind: str):
    # Content controls in templates can wrap whole rows, cells or just paragraphs.
    # Nested tables are handled separately, not folded into the outer grid.
    for child in parent:
        if _word_deleted(child):
            continue
        if child.tag == kind:
            yield child
        elif child.tag in ("sdt", "sdtContent", "customXml", "ins", "moveTo", "smartTag"):
            yield from _word_children(child, kind)


def _word_field_codes(root: ET.Element) -> set[ET.Element]:
    """Find runs inside complete field instructions, including nested results."""
    hidden = set()
    if next(root.iter("fldChar"), None) is None:
        return hidden
    stack = []
    instruction = None

    def visit(node: ET.Element) -> None:
        nonlocal instruction
        if _word_deleted(node) or node.tag in ("pPr", "rPr"):
            return
        if node.tag == "txbxContent" and node is not root:
            # Independent story. An unclosed field here cannot hide body text.
            if instruction is not None:
                instruction.append(node)
            hidden.update(_word_field_codes(node))
            return
        if node.tag == "fldChar":
            kind = _attr(node, "fldCharType")
            if kind == "begin":
                if instruction is not None:
                    instruction.append(node)
                pending = []
                stack.append((instruction, pending))
                instruction = pending
            elif kind == "separate" and stack:
                # An inner result may belong to the outer instruction.
                instruction = stack[-1][0]
            elif kind == "end" and stack:
                instruction, pending = stack.pop()
                hidden.update(pending)  # Ignore unmatched starts in damaged documents.
            return
        if instruction is not None and node.tag in (
            "t", "tab", "br", "cr", "noBreakHyphen", "softHyphen", "fldSimple", "hyperlink"
        ):
            instruction.append(node)
        for child in node:
            visit(child)

    visit(root)
    return hidden


def _word_text(para: ET.Element, *, include_boxes: bool = False,
               hidden: set[ET.Element] | None = None) -> str:
    if hidden is None:
        hidden = _word_field_codes(para)
    parts = []

    def collect(n: ET.Element) -> None:
        if n in hidden or _word_deleted(n) or n.tag in ("pPr", "rPr") or (n.tag == "txbxContent" and not include_boxes):
            return
        if n.tag == "t":
            parts.append(n.text or "")
        elif n.tag in ("noBreakHyphen", "softHyphen"):
            parts.append("\u2011" if n.tag == "noBreakHyphen" else "\u00ad")
        elif n.tag == "tab":
            parts.append("\t")
        elif n.tag in ("br", "cr"):
            parts.append("\n")
        for child in n:
            collect(child)

    collect(para)
    return "".join(parts).strip()


def _word_table(pkg: _Package, table: ET.Element, index: int, hidden=None) -> dict:
    rows = list(_word_children(table, "tr"))
    width = len(table.findall("tblGrid/gridCol"))
    merged, clipped = False, False
    data = []
    for tr in rows[:100]:
        col = max(0, int(_attr(tr.find("trPr/gridBefore"), "val", "0")))
        line = [""] * 20
        for cell in _word_children(tr, "tc"):
            span = max(1, int(_attr(cell.find("tcPr/gridSpan"), "val", "1")))
            vertical = cell.find("tcPr/vMerge")
            merged |= span > 1 or vertical is not None
            if col < 20 and (vertical is None or _attr(vertical, "val") == "restart"):
                raw = "\n".join(_word_text(n, hidden=hidden) for n in _word_children(cell, "p")).strip()
                line[col] = raw[:4000]
                clipped |= len(raw) > 4000
                pkg.charge(line[col])
            col += span
        width = max(width, col)
        data.append(line)
    return dict(table_index=index, rows=len(rows), cols=width, has_merged_cells=merged,
                truncated=clipped or len(rows)>100 or width>20, data=[row[:width] for row in data])


def _word_styles(pkg: _Package, path: str) -> tuple[dict[str, dict[str, str]], str]:
    # A short document often embeds thousands of table-formatting nodes.
    # Read only paragraph metadata and skip name/attribute work on those nodes.
    if path not in pkg.paths:
        return {}, ""
    default_id = ""
    styles: dict[str, dict[str, str]] = {}
    parser = expat.ParserCreate()
    depth = 0
    current = None
    in_properties = False

    def start(tag, attrs):
        nonlocal current, depth, in_properties, default_id
        depth += 1
        pkg.nodes += 1
        if depth > 120 or pkg.nodes > MAX_NODES:
            raise UnsafePackage("XML nesting or node budget exceeded.")
        if depth == 2 and tag.rsplit(":", 1)[-1] == "style":
            info = {k.rsplit(":", 1)[-1]: v for k, v in attrs.items()}
            if info.get("type", "paragraph") == "paragraph" and "styleId" in info:
                current = styles[info["styleId"]] = {}
                if _on(info.get("default")):
                    default_id = info["styleId"]
        elif current is not None and depth in (3, 4):
            local = tag.rsplit(":", 1)[-1]
            if depth == 3:
                in_properties = local == "pPr"
                if local not in ("basedOn", "name"):
                    return
            elif not in_properties or local != "outlineLvl":
                return
            current[local] = next((v for k, v in attrs.items() if k.rsplit(":", 1)[-1] == "val"), "")

    def end(tag):
        nonlocal current, depth
        if depth == 2:
            current = None
        depth -= 1

    def reject_dtd(*args):
        raise UnsafePackage("Document type declarations and entities are not allowed.")

    parser.StartDoctypeDeclHandler = reject_dtd
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(pkg.data(path), True)
    return styles, default_id


def _word(pkg: _Package, file: Path, p: dict) -> dict:
    main = pkg.main("word/document.xml")
    body = pkg.xml(main).find("body")
    if body is None:
        raise ValueError("Missing Word document body.")
    styles = dict(pkg.rels(main).values()).get("styles", "word/styles.xml")
    style_map, default_style = _word_styles(pkg, styles)
    start = p.get("start_paragraph", 1)
    include_tables = p.get("include_tables", True)
    max_chars, max_paras = p.get("max_chars", 30000), p.get("max_paragraphs", 300)
    paragraphs, tables = [], []
    table_ranges = []
    count = total = used = 0
    next_page = None
    clipped = {}
    truncated = False
    hidden = _word_field_codes(body)

    def walk(el: ET.Element, in_table: bool = False):
        nonlocal count, total, used, next_page, truncated
        if _word_deleted(el):
            return
        if el.tag == "tbl":
            total += 1
            if include_tables:
                if len(tables) < 20:
                    tables.append(_word_table(pkg, el, total, hidden))
                else:
                    truncated = True
            in_table = True
        if el.tag == "p":
            count += 1
            if count < start or next_page is not None:
                return
            if include_tables and in_table:
                # Inclusive runs in this page's original paragraph numbering. One extra detects overflow.
                if table_ranges and table_ranges[-1][1] + 1 == count:
                    table_ranges[-1][1] = count
                elif len(table_ranges) <= 20:
                    table_ranges.append([count, count])
                return
            text = _word_text(el, hidden=hidden)
            if not text:
                return
            if (paragraphs and used + len(text) > max_chars) or len(paragraphs) >= max_paras:
                next_page = count
                truncated = True
                return
            style_id = _attr(el.find("pPr/pStyle"), "val", default_style)
            style_name = style_map.get(style_id, {}).get("name", style_id)
            outline = _attr(el.find("pPr/outlineLvl"), "val")
            current = style_id
            visited = set()
            while not outline and current in style_map and current not in visited:
                if len(visited) >= 120:
                    raise UnsafePackage("Too many style ancestors.")
                visited.add(current)
                outline = style_map[current].get("outlineLvl")
                current = style_map[current].get("basedOn")
            heading = re.fullmatch(r"heading\s*([1-9])", style_id, re.I)
            level = min(10, max(1, int(outline)+1)) if outline else int(heading[1]) if heading else 10
            if len(text) > max_chars:
                hint = (f"Read start_paragraph={count} with max_chars={len(text)} (200000 is the maximum)."
                        if len(text) <= 200000 else
                        "This paragraph exceeds the 200000-character limit. Only its prefix is available.")
                clipped.update(truncated_paragraph=count, paragraph_chars=len(text),
                               retry_hint=hint)
                text = text[:max_chars]
                truncated = True
            used += len(text)
            pkg.charge(style_name)
            pkg.charge(text)
            paragraphs.append(dict(index=count, style=style_name, outline_level=level, text=text))
            return
        for child in el:
            walk(child, in_table)
    walk(body)
    result = dict(document=file.name, start_paragraph=start, total_paragraphs=count,
                  total_tables=total, paragraphs=paragraphs, tables=tables, truncated=truncated, **clipped)
    if 0 < len(table_ranges) <= 20:
        result["table_paragraph_ranges"] = table_ranges
    if next_page is not None:
        result["next_start_paragraph"] = next_page
    return result


def _drawing_text(root: ET.Element | None) -> str:
    if root is None:
        return ""
    return "\n".join("".join(n.text or "" if n.tag == "t" else "\n" if n.tag == "br" else ""
                             for n in para.iter()) for para in root.iter("p")).strip()


def _series_values(el: ET.Element | None) -> list:
    if el is None:
        return []
    data = {}
    for point in el.iter("pt"):
        idx = int(point.get("idx", str(len(data))))
        if 0 <= idx < 50:
            raw = point.findtext("v", "")
            data[idx] = _number(raw) if el.tag in ("val", "xVal", "yVal") else raw
    size = min(50, max(int(_attr(el.find(".//ptCount"), "val", "0")), max(data, default=-1) + 1))
    return [data.get(i) for i in range(size)]


def _chart(pkg: _Package, path: str, base: dict) -> dict:
    root = pkg.xml(path)
    series = []
    for ser in root.findall(".//ser")[:20]:
        name = ser.findtext("tx/v") or ser.findtext("tx/.//v") or ""
        xs = ser.find("cat") if ser.find("cat") is not None else ser.find("xVal")
        ys = ser.find("val") if ser.find("val") is not None else ser.find("yVal")
        series.append(dict(name=name, values=_series_values(ys), x_values=_series_values(xs)))
    title = root.find("title" if root.tag == "chart" else "chart/title")
    label = _drawing_text(title) or (title.findtext(".//v", "") if title is not None else "")
    chart_type = next((item.tag for item in root.iter() if item.tag.endswith("Chart")), None)
    return dict(base, title=label, chart_type=chart_type, series=series)


def _smartart(pkg: _Package, art: ET.Element, rels: dict, base: dict) -> dict:
    diagram = pkg.xml(rels[_rid(art, "dm")][1])
    points = diagram.findall("ptLst/pt")
    kinds = {pt.get("modelId"): pt.get("type", "node") for pt in points if pt.get("modelId")}
    parents = {edge.get("destId"): edge.get("srcId") for edge in diagram.findall("cxnLst/cxn")
               if edge.get("type", "parOf") == "parOf" and edge.get("destId") and edge.get("srcId")}
    nodes = []
    for pt in points:
        if pt.get("type", "node") not in ("node", "asst"):
            continue
        label = _drawing_text(pt)
        if not label:
            continue
        key = pt.get("modelId")
        visited = set()
        level = 1
        while key in parents:
            if key in visited or len(visited) >= 120:
                level = None
                break
            visited.add(key)
            key = parents[key]
            if kinds.get(key) == "doc":
                break
            if key not in kinds:
                level = None
                break
            if kinds[key] in ("node", "asst"):
                level += 1
        nodes.append(dict(text=label, level=level))
        if len(nodes) >= 200:
            break
    layout = ""
    desc = rels.get(_rid(art, "lo"))
    if desc and desc[0] == "diagramLayout":
        title = pkg.xml(desc[1], optional=True).find("title")
        layout = _attr(title, "val")
    return dict(base, layout=layout, nodes=nodes)


def _slide(pkg: _Package, path: str, index: int) -> dict:
    sld = pkg.xml(path)
    rels = pkg.rels(path)
    related = dict(rels.values())
    tree = sld.find("cSld/spTree")
    slide = dict(index=index, title="", layout="", hidden=not _on(sld.get("show", "1")),
                 shape_count=0, texts=[], tables=[], smartart=[], charts=[], non_text_shapes=[], notes="")
    if "slideLayout" in related:
        layout = pkg.xml(related["slideLayout"], optional=True)
        slide["layout"] = _attr(layout.find("cSld"), "name") or _attr(layout, "type")
        pkg.charge(slide["layout"])
    if "notesSlide" in related:
        notes = pkg.xml(related["notesSlide"])
        lines = []
        for shape in notes.iter("sp"):
            kind = _attr(shape.find("nvSpPr/nvPr/ph"), "type")
            if kind in ("sldImg", "sldNum", "dt", "ftr", "hdr"):
                continue
            text = _drawing_text(shape.find("txBody"))
            if text:
                lines.append(text)
        pkg.charge(lines)
        slide["notes"] = "\n".join(lines)

    def visit(shape: ET.Element, idx: int, group: str) -> None:
        props = shape.find("./*/cNvPr")
        name = _attr(props, "name")
        if shape.tag == "grpSp":
            if len(group) + len(name) > 16384:
                raise UnsafePackage("Group path is too long.")
            next_group = " > ".join(x for x in (group, name) if x)
            for child in shape:
                if child.tag in tags:
                    visit(child, idx, next_group)
            return
        base = dict(shape_index=idx, shape_name=name)
        if group:
            base["group_path"] = group
        table = shape.find(".//tbl")
        chart = shape.find(".//chart")
        art = shape.find(".//relIds")
        text = _drawing_text(shape.find("txBody"))
        placeholder = shape.find("nvSpPr/nvPr/ph")
        if table is not None:
            rows = table.findall("tr")
            width = max((len(tr.findall("tc")) for tr in rows), default=0)
            data = [[_drawing_text(tc) for tc in tr.findall("tc")[:20]] for tr in rows[:50]]
            entry = dict(base, rows=len(rows), cols=width, data=data, truncated=len(rows)>50 or width>20)
            slide["tables"].append(entry)
        elif chart is not None and _rid(chart) in rels:
            entry = _chart(pkg, rels[_rid(chart)][1], base)
            slide["charts"].append(entry)
        elif art is not None and _rid(art, "dm") in rels:
            entry = _smartart(pkg, art, rels, base)
            slide["smartart"].append(entry)
        elif text:
            if _attr(placeholder, "type") in ("title", "ctrTitle"):
                slide["title"] = text
                pkg.charge(text)
            entry = dict(base, text=text)
            slide["texts"].append(entry)
        elif placeholder is None or _attr(props, "descr"):
            entry = dict(base, shape_type={"pic":13, "sp":1, "cxnSp":9}.get(shape.tag),
                         type_name=shape.tag, alt_text=_attr(props, "descr"))
            slide["non_text_shapes"].append(entry)
        else:
            return
        pkg.charge(entry)

    tags = {"sp", "grpSp", "pic", "graphicFrame", "cxnSp", "contentPart"}
    if tree is not None:
        for shape in tree:
            if shape.tag in tags:
                slide["shape_count"] += 1
                visit(shape, slide["shape_count"], "")
    return slide


def _ppt(pkg: _Package, file: Path, p: dict) -> dict:
    main = pkg.main("ppt/presentation.xml")
    pres = pkg.xml(main)
    rels = pkg.rels(main)
    if pres.tag != "presentation":
        raise ValueError("Invalid presentation part.")
    order = pres.findall("sldIdLst/sldId")
    start = p.get("slide_index") or p.get("start_slide", 1)
    single = "slide_index" in p
    if single and start > len(order):
        return {"ok": False, "error_code": "SLIDE_OUT_OF_RANGE", "error": "Slide index exceeds slide count."}
    end = min(len(order), start + (1 if single else p.get("max_slides", 60)) - 1)
    slides = []
    for idx in range(start, end + 1):
        item = order[idx-1]
        if _rid(item) and rels.get(_rid(item), ("",))[0] != "slide":
            raise ValueError("Missing internal slide relationship.")
        src = rels.get(_rid(item), ("", f"ppt/slides/slide{idx}.xml"))[1]
        slides.append(_slide(pkg, src, idx))
    truncated = not single and end < len(order)
    result = dict(presentation=file.name, slide_count=len(order), start_slide=start, returned_slides=len(slides),
                  slides=slides, truncated=truncated)
    if truncated:
        result["next_start_slide"] = end + 1
    return result


def read(action: str, params: dict[str, Any]) -> dict | None:
    """None delegates non-OpenXML files and unsupported queries to Office."""
    file = Path(params["file_path"])
    if file.suffix.lower() != SUFFIXES.get(action):
        return None
    try:
        with file.open("rb") as handle:
            if handle.read(8) == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
                return None  # encrypted Office / compound binary
            _check_directory(handle)
            with zipfile.ZipFile(handle) as archive:
                pkg = _Package(archive)
                if any(i.flag_bits & 1 for i in archive.infolist()):
                    return None
                reader = {"excel_read": _excel, "word_read": _word, "ppt_read": _ppt}[action]
                body = reader(pkg, file, params)
                return {"ok": True, "engine": "openxml_fast", "full_path": str(file), "saved": True, **body}
    except Unsupported:
        return None
    except UnsafePackage as exc:
        return {"ok": False, "error_code": "UNSAFE_OFFICE_PACKAGE", "error": str(exc)}
    except (PermissionError, FileNotFoundError):
        return None
    except (OSError, ValueError, OverflowError, KeyError, IndexError, LookupError, ET.ParseError, expat.ExpatError,
            zipfile.BadZipFile, NotImplementedError, zlib.error, struct.error) as exc:
        return {"ok": False, "error_code": "INVALID_OPENXML", "error": str(exc)}
