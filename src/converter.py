"""HWP 5.x / HWPX -> Markdown, HTML and table JSON conversion core.

This module holds everything that does not need the Apify runtime, so it can be
unit-tested and compared cell-by-cell against other HWP readers.

Design notes
------------
* Parsing is done by ``syhwp`` (MIT, pure Python).  Two gaps of the library are
  repaired here instead of being passed on to the user:

  - ``syhwp``'s HWPX reader ignores ``hp:cellSpan`` / ``hp:cellAddr``, so a
    merged HWPX table comes back with its columns shifted and the merged text
    glued together.  We re-read the table geometry from the OWPML XML
    (``_scan_hwpx_tables``) and use it for every HWPX table.
  - ``syhwp``'s built-in ``Table.to_html()`` drops merges entirely.  Tables with
    merged cells are therefore rendered here with exact ``rowspan``/``colspan``
    and *covered cells are never emitted twice*.

* Every failure mode (bad URL, oversized file, fake extension, corrupt archive,
  password-protected document) becomes an error *record* with a stable
  ``error_code``.  Nothing raises out of :func:`convert_bytes` except a bug, so
  one broken attachment never kills a run and never gets charged.
"""

from __future__ import annotations

import hashlib
import html as _html
import io
import os
import re
import struct
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Optional

import httpx
import syhwp

# --------------------------------------------------------------------------- #
# Limits and constants
# --------------------------------------------------------------------------- #

MAX_FILE_BYTES = 50 * 1024 * 1024          # 50 MB per downloaded / decoded file
MAX_ZIP_ENTRIES = 200                       # entries inspected inside one archive
MAX_ZIP_TOTAL_BYTES = 200 * 1024 * 1024     # uncompressed budget of one archive
MAX_ZIP_DEPTH = 1                           # nested archives expanded one level
DEFAULT_TIMEOUT_S = 60.0
CHARGE_EVENT = "document-converted"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0 Safari/537.36 HwpParserActor/1.0 (+https://apify.com)"
)

# Stable machine-readable error codes.
E_MISSING_INPUT = "MISSING_INPUT"
E_UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
E_ENCRYPTED = "ENCRYPTED"
E_CORRUPT_FILE = "CORRUPT_FILE"
E_EMPTY_DOCUMENT = "EMPTY_DOCUMENT"
E_URL_NOT_FOUND = "URL_NOT_FOUND"
E_ACCESS_DENIED = "ACCESS_DENIED"
E_DOWNLOAD_HTTP_ERROR = "DOWNLOAD_HTTP_ERROR"
E_DOWNLOAD_FAILED = "DOWNLOAD_FAILED"
E_TOO_LARGE = "TOO_LARGE"
E_INVALID_URL = "INVALID_URL"
E_ZIP_ENCRYPTED = "ZIP_ENCRYPTED"
E_ZIP_CORRUPT = "ZIP_CORRUPT"
E_ZIP_TOO_LARGE = "ZIP_TOO_LARGE"
E_NO_SUPPORTED_FILES = "NO_SUPPORTED_FILES_IN_ZIP"
E_INTERNAL = "INTERNAL_ERROR"

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"
_SECTION_RE = re.compile(r"(?:^|/)section\d+\.xml$", re.IGNORECASE)
_HWP_ENTRY_RE = re.compile(r"\.(hwp|hwpx)$", re.IGNORECASE)
_WS = re.compile(r"[ \t\r\f\v]+")


class ConversionError(Exception):
    """A per-document failure that is reported as an error record."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- #
# Options
# --------------------------------------------------------------------------- #

@dataclass
class Options:
    output_format: str = "all"       # all | markdown | html | tables_json
    table_mode: str = "auto"         # auto | gfm | html
    extract_zip: bool = True
    demo_mode: bool = False
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_bytes: int = MAX_FILE_BYTES

    def __post_init__(self) -> None:
        if self.output_format not in ("all", "markdown", "html", "tables_json"):
            self.output_format = "all"
        if self.table_mode not in ("auto", "gfm", "html"):
            self.table_mode = "auto"

    @classmethod
    def from_input(cls, data: dict[str, Any]) -> "Options":
        return cls(
            output_format=str(data.get("output_format") or "all"),
            table_mode=str(data.get("table_mode") or "auto"),
            extract_zip=bool(data.get("extract_zip", True)),
            demo_mode=bool(data.get("demo_mode", False)),
        )

    @property
    def wants_markdown(self) -> bool:
        return self.output_format in ("all", "markdown")

    @property
    def wants_html(self) -> bool:
        return self.output_format in ("all", "html")

    @property
    def wants_tables(self) -> bool:
        return self.output_format in ("all", "tables_json")


# --------------------------------------------------------------------------- #
# Table model
# --------------------------------------------------------------------------- #

@dataclass
class TableCell:
    row: int
    col: int
    text: str
    row_span: int = 1
    col_span: int = 1


@dataclass
class TableData:
    index: int
    rows: int
    cols: int
    cells: list[TableCell]
    warnings: list[str] = field(default_factory=list)

    @property
    def has_merged_cells(self) -> bool:
        return any(c.row_span > 1 or c.col_span > 1 for c in self.cells)

    @property
    def header(self) -> list[str]:
        first = [c for c in self.cells if c.row == 0]
        first.sort(key=lambda c: c.col)
        return [c.text for c in first]

    def grid(self) -> list[list[str]]:
        """Row-major grid; covered slots of a merged cell are empty strings."""
        rows = max(self.rows, 1)
        cols = max(self.cols, 1)
        g = [["" for _ in range(cols)] for _ in range(rows)]
        for c in self.cells:
            if 0 <= c.row < rows and 0 <= c.col < cols:
                g[c.row][c.col] = c.text
        return g

    def to_json(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "rows": self.rows,
            "cols": self.cols,
            "has_merged_cells": self.has_merged_cells,
            "header": self.header,
            "grid": self.grid(),
            "cells": [
                {
                    "row": c.row,
                    "col": c.col,
                    "row_span": c.row_span,
                    "col_span": c.col_span,
                    "text": c.text,
                }
                for c in sorted(self.cells, key=lambda c: (c.row, c.col))
            ],
        }


def _normalize_cells(
    raw: Iterable[TableCell],
    rows: int,
    cols: int,
    warnings: list[str],
) -> tuple[list[TableCell], int, int]:
    """Clamp spans, drop cells that overlap an already occupied slot, fill holes."""
    cells: list[TableCell] = []
    occupied: set[tuple[int, int]] = set()
    max_row = 0
    max_col = 0
    dropped = 0

    for cell in raw:
        row = max(0, int(cell.row))
        col = max(0, int(cell.col))
        row_span = max(1, int(cell.row_span or 1))
        col_span = max(1, int(cell.col_span or 1))
        slots = {(row + dr, col + dc) for dr in range(row_span) for dc in range(col_span)}
        if slots & occupied:
            # Malformed geometry (some third-party writers emit it): keep the
            # first cell that claimed the area and skip the duplicate, so no
            # text is printed twice.
            dropped += 1
            continue
        occupied |= slots
        max_row = max(max_row, row + row_span)
        max_col = max(max_col, col + col_span)
        cells.append(TableCell(row=row, col=col, text=cell.text, row_span=row_span, col_span=col_span))

    n_rows = max(rows, max_row)
    n_cols = max(cols, max_col)
    if dropped:
        warnings.append(f"table_geometry: {dropped} overlapping cell(s) dropped to avoid duplicated text")
    if n_rows == 0 or n_cols == 0:
        warnings.append("table_geometry: table has no cells")
    # Fill uncovered slots so the grid is rectangular (readers sometimes omit
    # the trailing empty cells of the last row).
    for r in range(n_rows):
        for c in range(n_cols):
            if (r, c) not in occupied:
                cells.append(TableCell(row=r, col=c, text=""))
    cells.sort(key=lambda c: (c.row, c.col))
    return cells, n_rows, n_cols


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #

def _md_cell(text: str) -> str:
    return _html.escape(text or "", quote=False).replace("|", "\\|").replace("\n", "<br>")


def table_to_markdown(table: TableData) -> str:
    grid = table.grid()
    n_cols = len(grid[0]) if grid else 0
    if not n_cols:
        return ""
    lines = [
        "| " + " | ".join(_md_cell(v) for v in grid[0]) + " |",
        "| " + " | ".join(["---"] * n_cols) + " |",
    ]
    for row in grid[1:]:
        lines.append("| " + " | ".join(_md_cell(v) for v in row) + " |")
    return "\n".join(lines)


def _html_cell_text(text: str) -> str:
    return _html.escape(text or "").replace("\n", "<br>")


def table_to_html(table: TableData) -> str:
    by_row: dict[int, list[TableCell]] = {}
    for cell in table.cells:
        by_row.setdefault(cell.row, []).append(cell)
    for row in by_row.values():
        row.sort(key=lambda c: c.col)

    # A first row whose cells do not span rows can be a <thead>; a colspan header
    # cell is still a valid header cell.
    header_ok = bool(by_row.get(0)) and all(c.row_span == 1 for c in by_row[0])
    out = ['<table border="1">']
    for r in range(table.rows):
        row_cells = by_row.get(r, [])
        if not row_cells:
            continue
        tds = []
        for cell in row_cells:
            attrs = ""
            if cell.row_span > 1:
                attrs += f' rowspan="{cell.row_span}"'
            if cell.col_span > 1:
                attrs += f' colspan="{cell.col_span}"'
            tds.append(f"<td{attrs}>{_html_cell_text(cell.text)}</td>")
        row_html = "<tr>" + "".join(tds) + "</tr>"
        if r == 0 and header_ok:
            out.append("<thead>" + row_html + "</thead>")
        else:
            out.append(row_html)
    out.append("</table>")
    return "\n".join(out)


def render_table(table: TableData, table_mode: str, warnings: list[str]) -> tuple[str, str]:
    """Return ``(markdown_block, html_table)`` for one table under the requested mode.

    A merged table is emitted as inline HTML inside the markdown document — HTML is
    valid Markdown, and keeping the structure is worth more to a reader (human or
    LLM) than a GFM table whose header row would silently shift by a column.
    """
    html_table = table_to_html(table)
    if table_mode == "html":
        return html_table, html_table
    if table_mode == "gfm":
        if table.has_merged_cells:
            warnings.append(
                f"table_{table.index}: merged cells flattened for GFM "
                f"(use table_mode=auto or html to keep rowspan/colspan)"
            )
        return table_to_markdown(table), html_table
    # auto: merged tables keep their structure as HTML, plain tables stay GFM.
    if table.has_merged_cells:
        return html_table, html_table
    return table_to_markdown(table), html_table


# --------------------------------------------------------------------------- #
# HWPX table geometry (syhwp drops cellSpan / cellAddr)
# --------------------------------------------------------------------------- #

def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _normalize_text(text: str) -> str:
    lines = [_WS.sub(" ", line).strip() for line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _inline_text(node: ET.Element, buf: list[str]) -> None:
    for child in node:
        name = _local(child.tag)
        if name == "t":
            buf.append(child.text or "")
        elif name == "lineBreak":
            buf.append("\n")
        elif name == "tab":
            buf.append("\t")
        elif name == "equation":
            continue
        elif name == "pic":
            buf.append(" [그림] ")
        else:
            _inline_text(child, buf)


def _cell_paragraphs(tc: ET.Element) -> list[str]:
    paragraphs: list[str] = []

    def walk(node: ET.Element) -> None:
        for child in node:
            name = _local(child.tag)
            if name == "p":
                buf: list[str] = []
                _inline_text(child, buf)
                paragraphs.append("".join(buf))
            elif name in ("subList", "tc", "tbl"):
                # Nested tables are flattened into the cell text, the same way
                # syhwp reports them, so nothing is lost.
                walk(child)

    walk(tc)
    return [p for p in (_normalize_text(p) for p in paragraphs) if p]


def _read_hwpx_table(tbl: ET.Element) -> tuple[int, int, list[TableCell]]:
    rows = int(tbl.get("rowCnt") or 0)
    cols = int(tbl.get("colCnt") or 0)
    cells: list[TableCell] = []
    for tr in tbl:
        if _local(tr.tag) != "tr":
            continue
        for tc in tr:
            if _local(tc.tag) != "tc":
                continue
            row = col = 0
            row_span = col_span = 1
            for child in tc:
                name = _local(child.tag)
                if name == "cellAddr":
                    row = int(child.get("rowAddr") or 0)
                    col = int(child.get("colAddr") or 0)
                elif name == "cellSpan":
                    row_span = max(1, int(child.get("rowSpan") or 1))
                    col_span = max(1, int(child.get("colSpan") or 1))
            text = "\n".join(_cell_paragraphs(tc))
            cells.append(TableCell(row=row, col=col, text=text, row_span=row_span, col_span=col_span))
    return rows, cols, cells


def _collect_hwpx_tables(node: ET.Element, out: list[tuple[int, int, list[TableCell]]]) -> None:
    for child in node:
        name = _local(child.tag)
        if name == "tbl":
            out.append(_read_hwpx_table(child))
            # Do not descend: an inner table is part of its cell's text.
        else:
            _collect_hwpx_tables(child, out)


# --------------------------------------------------------------------------- #
# Document parsing and rendering
# --------------------------------------------------------------------------- #

def detect_kind(data: bytes) -> str:
    """``hwp5`` | ``hwpx`` | ``zip`` | ``unknown`` from the magic bytes."""
    if data.startswith(_OLE_MAGIC):
        return "hwp5"
    if data.startswith(_ZIP_MAGIC):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = set(z.namelist())
        except (zipfile.BadZipFile, OSError):
            return "zip"
        if any(_SECTION_RE.search(n) for n in names) or "Contents/content.hpf" in names:
            return "hwpx"
        if any(_HWP_ENTRY_RE.search(n) for n in names):
            return "zip"
        return "zip"
    return "unknown"


def _parse_document(data: bytes, kind: str) -> syhwp.Document:
    suffix = ".hwpx" if kind == "hwpx" else ".hwp"
    with tempfile.TemporaryDirectory(prefix="hwp-parse-") as tmp:
        path = os.path.join(tmp, "input" + suffix)
        with open(path, "wb") as f:
            f.write(data)
        try:
            return syhwp.open(path)
        except syhwp.EncryptedDocumentError as exc:
            raise ConversionError(
                E_ENCRYPTED,
                "The document is password-protected, so its body cannot be read.",
            ) from exc
        except syhwp.UnsupportedFormatError as exc:
            raise ConversionError(E_UNSUPPORTED_FORMAT, f"Not an HWP or HWPX document: {exc}") from exc
        except syhwp.InvalidHwpError as exc:
            raise ConversionError(E_CORRUPT_FILE, f"The document is damaged: {exc}") from exc
        except RecursionError as exc:
            raise ConversionError(E_CORRUPT_FILE, "The document structure is too deeply nested.") from exc
        except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, struct.error) as exc:
            raise ConversionError(E_CORRUPT_FILE, f"The document is damaged: {exc}") from exc


def _table_from_syhwp(block: syhwp.Table, index: int) -> tuple[list[TableCell], int, int]:
    cells = [
        TableCell(
            row=int(c.row),
            col=int(c.col),
            text=_normalize_text(c.text),
            row_span=max(1, int(c.row_span or 1)),
            col_span=max(1, int(c.col_span or 1)),
        )
        for c in block.cells
    ]
    return cells, int(block.n_rows or 0), int(block.n_cols or 0)


def _render_document(
    doc: syhwp.Document,
    data: bytes,
    options: Options,
    warnings: list[str],
) -> tuple[list[str], list[str], list[TableData]]:
    """Walk blocks once; return (markdown parts, html parts, tables)."""
    layouts: Optional[Iterator[tuple[int, int, list[TableCell]]]] = None
    if doc.format == "hwpx":
        layouts = iter(_scan_hwpx_tables_from_bytes(data))

    md_parts: list[str] = []
    html_parts: list[str] = []
    tables: list[TableData] = []
    t_index = 0

    for block in doc.blocks:
        if isinstance(block, syhwp.Table):
            layout = next(layouts, None) if layouts is not None else None
            if layout is not None:
                rows, cols, raw = layout[0], layout[1], layout[2]
            else:
                if layouts is not None:
                    warnings.append(
                        f"table_{t_index}: merged-cell geometry unavailable, read without spans"
                    )
                raw, rows, cols = _table_from_syhwp(block, t_index)
            table_warnings: list[str] = []
            cells, rows, cols = _normalize_cells(raw, rows, cols, table_warnings)
            table = TableData(index=t_index, rows=rows, cols=cols, cells=cells, warnings=table_warnings)
            warnings.extend(table_warnings)
            tables.append(table)
            md, table_html = render_table(table, options.table_mode, warnings)
            if md:
                md_parts.append(md)
            html_parts.append(table_html)
            t_index += 1
            continue

        text = _normalize_text(getattr(block, "text", ""))
        if not text:
            continue
        for i, line in enumerate(text.split("\n")):
            html_parts.append("<p>" + _html.escape(line) + "</p>" if line else "")
        md_parts.append(text)

    return md_parts, html_parts, tables


def _scan_hwpx_tables_from_bytes(data: bytes) -> list[tuple[int, int, list[TableCell]]]:
    tables: list[tuple[int, int, list[TableCell]]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in sorted(n for n in z.namelist() if _SECTION_RE.search(n)):
                try:
                    root = ET.fromstring(z.read(name))
                except ET.ParseError:
                    continue
                _collect_hwpx_tables(root, tables)
    except (zipfile.BadZipFile, OSError):
        return []
    return tables


# --------------------------------------------------------------------------- #
# One document -> one record
# --------------------------------------------------------------------------- #

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _document_stats(doc: syhwp.Document, tables: list[TableData]) -> dict[str, int]:
    chars = 0
    for block in doc.blocks:
        if isinstance(block, syhwp.Table):
            continue
        chars += len(_normalize_text(getattr(block, "text", "")))
    for table in tables:
        for cell in table.cells:
            chars += len(cell.text)
    return {
        "paragraphs": len([b for b in doc.blocks if not isinstance(b, syhwp.Table)]),
        "tables": len(tables),
        "merged_tables": len([t for t in tables if t.has_merged_cells]),
        "characters": chars,
    }


def convert_document(
    data: bytes,
    *,
    filename: str,
    source: dict[str, Any],
    options: Options,
) -> dict[str, Any]:
    """Convert one HWP/HWPX file. Never raises for bad content."""
    started = time.monotonic()
    if len(data) > options.max_bytes:
        return error_record(
            E_TOO_LARGE,
            f"File is {len(data)} bytes, above the {options.max_bytes} byte limit.",
            source,
            started,
        )

    kind = detect_kind(data)
    if kind not in ("hwp5", "hwpx"):
        return error_record(
            E_UNSUPPORTED_FORMAT,
            "The file is not an HWP 5.x (OLE) or HWPX (ZIP) document; "
            f"detected magic bytes do not match (extension was {_ext(filename) or 'none'}).",
            source,
            started,
        )

    warnings: list[str] = []
    try:
        doc = _parse_document(data, kind)
    except ConversionError as exc:
        return error_record(exc.code, exc.message, source, started)
    except Exception as exc:  # noqa: BLE001 - a parser bug must not kill the run
        return error_record(E_INTERNAL, f"Unexpected parser failure: {exc}", source, started)

    md_parts, html_parts, tables = _render_document(doc, data, options, warnings)
    stats = _document_stats(doc, tables)

    if stats["paragraphs"] == 0 and stats["tables"] == 0:
        return error_record(
            E_EMPTY_DOCUMENT,
            "The document opened correctly but contains no text or tables.",
            source,
            started,
        )

    record: dict[str, Any] = {
        "status": "ok",
        "source": source,
        "format": kind,
        "version": getattr(doc, "version", "") or "",
        "output_format": options.output_format,
        "table_mode": options.table_mode,
        "stats": stats,
    }

    if options.wants_markdown:
        record["markdown"] = "\n\n".join(p for p in md_parts if p.strip())
    if options.wants_html:
        body = "\n".join(p for p in html_parts if p)
        record["html"] = (
            "<!doctype html>\n<html lang=\"ko\">\n<head>\n<meta charset=\"utf-8\">\n"
            f"<title>{_html.escape(filename or 'document')}</title>\n</head>\n<body>\n"
            f"{body}\n</body>\n</html>"
        )
    if options.wants_tables:
        record["tables"] = [t.to_json() for t in tables]

    if warnings:
        record["warnings"] = warnings
    record["charge_event"] = CHARGE_EVENT
    record["duration_ms"] = int((time.monotonic() - started) * 1000)
    return record


def error_record(code: str, message: str, source: dict[str, Any], started: float) -> dict[str, Any]:
    return {
        "status": "error",
        "error_code": code,
        "message": message,
        "source": source,
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


def _ext(name: str) -> str:
    return os.path.splitext(name or "")[1].lower().lstrip(".")


# --------------------------------------------------------------------------- #
# Archives
# --------------------------------------------------------------------------- #

def extract_archive(
    data: bytes,
    *,
    archive_name: str,
    depth: int = 0,
    warnings: Optional[list[str]] = None,
) -> list[tuple[str, bytes]]:
    """Return ``[(entry_name, bytes)]`` for HWP/HWPX files inside a ZIP."""
    warnings = warnings if warnings is not None else []
    found: list[tuple[str, bytes]] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ConversionError(E_ZIP_CORRUPT, f"The ZIP archive is damaged: {exc}") from exc

    total = 0
    entries = 0
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            entries += 1
            if entries > MAX_ZIP_ENTRIES:
                warnings.append(f"archive: stopped after {MAX_ZIP_ENTRIES} entries")
                break
            if info.flag_bits & 0x1:
                raise ConversionError(
                    E_ZIP_ENCRYPTED,
                    "The ZIP archive is password-protected, so its attachments cannot be read.",
                )
            name = info.filename
            if _is_unsafe_path(name):
                warnings.append(f"archive: skipped unsafe path {name!r}")
                continue
            hwp_entry = bool(_HWP_ENTRY_RE.search(name))
            zip_entry = name.lower().endswith(".zip")
            if not hwp_entry and not zip_entry:
                continue
            total += info.file_size
            if info.file_size > MAX_FILE_BYTES:
                warnings.append(f"archive: {name} is larger than the per-file limit and was skipped")
                continue
            if total > MAX_ZIP_TOTAL_BYTES:
                raise ConversionError(
                    E_ZIP_TOO_LARGE,
                    f"The archive expands beyond {MAX_ZIP_TOTAL_BYTES} bytes.",
                )
            try:
                payload = zf.read(info)
            except RuntimeError as exc:  # encrypted entry without header flag
                raise ConversionError(E_ZIP_ENCRYPTED, f"Could not read {name}: {exc}") from exc
            except (zipfile.BadZipFile, OSError) as exc:
                warnings.append(f"archive: {name} could not be read ({exc})")
                continue
            if zip_entry:
                if depth >= MAX_ZIP_DEPTH:
                    warnings.append(f"archive: nested archive {name} not expanded (depth limit)")
                    continue
                try:
                    inner = extract_archive(
                        payload, archive_name=f"{archive_name}/{name}", depth=depth + 1, warnings=warnings
                    )
                except ConversionError as exc:
                    warnings.append(f"archive: nested archive {name} skipped ({exc.message})")
                    continue
                found.extend((f"{name}/{inner_name}", inner_payload) for inner_name, inner_payload in inner)
            else:
                found.append((name, payload))

    if not found:
        raise ConversionError(
            E_NO_SUPPORTED_FILES,
            "The archive contains no .hwp or .hwpx file.",
        )
    return found


def _is_unsafe_path(name: str) -> bool:
    parts = name.replace("\\", "/").split("/")
    return name.startswith("__MACOSX/") or any(p in ("..",) for p in parts) or name.startswith("/")


# --------------------------------------------------------------------------- #
# Downloads
# --------------------------------------------------------------------------- #

def filename_from_url(url: str) -> str:
    path = url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    name = path.rsplit("/", 1)[-1]
    return name or "download"


def _filename_from_disposition(header: str) -> Optional[str]:
    if not header:
        return None
    m = re.search(r"filename\*\s*=\s*([^;]+)", header, re.IGNORECASE)
    if m:
        value = m.group(1).strip().strip('"')
        if "''" in value:
            charset, _, encoded = value.partition("''")
            try:
                from urllib.parse import unquote

                return unquote(encoded, encoding=charset or "utf-8", errors="replace")
            except LookupError:
                return unquote(encoded)
        from urllib.parse import unquote

        return unquote(value)
    m = re.search(r'filename\s*=\s*"([^"]*)"', header, re.IGNORECASE) or re.search(
        r"filename\s*=\s*([^;]+)", header, re.IGNORECASE
    )
    if m:
        return m.group(1).strip().strip('"')
    return None


def fetch_url(
    url: str,
    *,
    client: Optional[httpx.Client] = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_bytes: int = MAX_FILE_BYTES,
) -> tuple[bytes, str]:
    """Download one URL with browser-like headers and a hard size cap.

    Returns ``(data, filename)``. Raises :class:`ConversionError` for every
    expected failure so it becomes an error record.
    """
    if not isinstance(url, str) or not url.lower().startswith(("http://", "https://")):
        raise ConversionError(E_INVALID_URL, f"Not an http(s) URL: {url!r}")

    owns_client = client is None
    client = client or httpx.Client(
        follow_redirects=True,
        timeout=httpx.Timeout(timeout_s),
        headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
    )
    try:
        with client.stream(
            "GET",
            url,
            follow_redirects=True,
            timeout=timeout_s,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/octet-stream,application/zip,*/*",
                "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
            },
        ) as response:
            status = response.status_code
            if status == 404 or status == 410:
                raise ConversionError(E_URL_NOT_FOUND, f"HTTP {status}: the file does not exist at this URL.")
            if status in (401, 403):
                raise ConversionError(
                    E_ACCESS_DENIED, f"HTTP {status}: the server refused access to this file."
                )
            if status >= 400:
                raise ConversionError(E_DOWNLOAD_HTTP_ERROR, f"HTTP {status} while downloading the file.")

            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise ConversionError(
                    E_TOO_LARGE,
                    f"The server reports {int(declared)} bytes, above the {max_bytes} byte limit.",
                )

            buf = bytearray()
            for chunk in response.iter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ConversionError(
                        E_TOO_LARGE,
                        f"The file exceeded the {max_bytes} byte limit while downloading.",
                    )
            filename = _filename_from_disposition(response.headers.get("content-disposition", "")) or filename_from_url(url)
            return bytes(buf), filename
    except ConversionError:
        raise
    except httpx.HTTPError as exc:
        raise ConversionError(E_DOWNLOAD_FAILED, f"Download failed: {type(exc).__name__}: {exc}") from exc
    finally:
        if owns_client:
            client.close()


# --------------------------------------------------------------------------- #
# High level entry points
# --------------------------------------------------------------------------- #

def convert_bytes(
    data: bytes,
    *,
    filename: str,
    source: dict[str, Any],
    options: Options,
) -> list[dict[str, Any]]:
    """Convert one payload; a ZIP expands into several records."""
    started = time.monotonic()
    if len(data) > options.max_bytes:
        return [error_record(E_TOO_LARGE, f"File is larger than the {options.max_bytes} byte limit.", source, started)]

    kind = detect_kind(data)
    if kind == "zip":
        if not options.extract_zip:
            return [
                error_record(
                    E_UNSUPPORTED_FORMAT,
                    "The file is a ZIP archive. Enable extract_zip to convert the .hwp/.hwpx files inside it.",
                    source,
                    started,
                )
            ]
        try:
            entries = extract_archive(data, archive_name=filename)
        except ConversionError as exc:
            code = exc.code
            if code == E_ZIP_CORRUPT and _HWP_ENTRY_RE.search(filename or ""):
                code = E_CORRUPT_FILE
            return [error_record(code, exc.message, source, started)]

        records: list[dict[str, Any]] = []
        for entry_name, payload in entries:
            entry_source = dict(source)
            entry_source.update({"kind": "archive", "entry": entry_name})
            records.append(
                convert_document(payload, filename=os.path.basename(entry_name), source=entry_source, options=options)
            )
        return records

    return [convert_document(data, filename=filename, source=source, options=options)]


DEMO_TABLE = TableData(
    index=0,
    rows=3,
    cols=3,
    cells=[
        TableCell(0, 0, "구분\n공통 항목", 1, 2),
        TableCell(0, 2, "값"),
        TableCell(1, 0, "A"),
        TableCell(1, 1, "철근 콘크리트"),
        TableCell(1, 2, "1,250", 2, 1),
        TableCell(2, 0, "B"),
        TableCell(2, 1, "파이프 | 배관"),
    ],
)


def demo_record(options: Options) -> dict[str, Any]:
    """Sample result used when the input is empty and ``demo_mode`` is on."""
    table = TableData(
        index=DEMO_TABLE.index,
        rows=DEMO_TABLE.rows,
        cols=DEMO_TABLE.cols,
        cells=list(DEMO_TABLE.cells),
    )
    md, table_html = render_table(table, options.table_mode, [])
    paragraphs = ["2027년 부산시 채용 공고 요약", "이 결과는 demo_mode 로 만들어진 예시입니다. 실제 문서는 아닙니다."]
    record: dict[str, Any] = {
        "status": "ok",
        "source": {"kind": "demo", "filename": "demo.hwpx"},
        "format": "hwpx",
        "version": "demo",
        "output_format": options.output_format,
        "table_mode": options.table_mode,
        "demo": True,
        "stats": {
            "paragraphs": len(paragraphs),
            "tables": 1,
            "merged_tables": 1,
            "characters": sum(len(p) for p in paragraphs) + sum(len(c.text) for c in table.cells),
        },
    }
    if options.wants_markdown:
        record["markdown"] = "\n\n".join(paragraphs + [md])
    if options.wants_html:
        record["html"] = (
            "<!doctype html>\n<html lang=\"ko\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<title>demo.hwpx</title>\n</head>\n<body>\n"
            + "\n".join(f"<p>{_html.escape(p)}</p>" for p in paragraphs)
            + "\n"
            + table_html
            + "\n</body>\n</html>"
        )
    if options.wants_tables:
        record["tables"] = [table.to_json()]
    record["charge_event"] = CHARGE_EVENT
    return record
