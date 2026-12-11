#!/usr/bin/env python3
"""Generate real, valid HWPX sample documents for tests.

The HWPX container parts (header.xml, content.hpf, container.xml, ...) come from
``tests/fixtures/_template.hwpx`` — a document produced by HWP tooling — and this
script rewrites only ``Contents/section0.xml`` from a small block model, so every
sample is a genuine OWPML document (Hancom / rhwp / syhwp all open it).

A sample is described as a list of blocks:

    ("heading", "text")
    ("paragraph", "text")
    ("table", {"rows": 3, "cols": 3, "cells": [ {...}, ... ]})

A cell is ``{"row", "col", "row_span", "col_span", "paragraphs": ["...", ...]}``
and *only the top-left cell of a merged region appears in the list* — exactly how
OWPML stores merges (``hp:cellSpan``) and how rhwp reports them.

Usage:
    python scripts/make_samples.py [output_dir]

The fixtures written here are committed, so ``pytest`` does not need this script
or any HWP tooling to run.
"""

from __future__ import annotations

import os
import sys
import zipfile
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TEMPLATE = os.path.join(ROOT, "tests", "fixtures", "_template.hwpx")

NS = (
    ' xmlns:ha="http://www.hancom.co.kr/hwpml/2011/app"'
    ' xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph"'
    ' xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"'
    ' xmlns:hc="http://www.hancom.co.kr/hwpml/2011/core"'
    ' xmlns:hh="http://www.hancom.co.kr/hwpml/2011/head"'
)

TABLE_WIDTH = 41954
ROW_HEIGHT = 1282

# Body paragraph that opens a section and carries the section properties.
SECTION_PARA = (
    '<hp:p id="0" paraPrIDRef="1" styleIDRef="0" pageBreak="0" columnBreak="0" merged="0">'
    '<hp:run charPrIDRef="1"><hp:secPr id="" textDirection="HORIZONTAL" spaceColumns="0" tabStop="8000"'
    ' tabStopVal="4000" tabStopUnit="HWPUNIT" outlineShapeIDRef="0" memoShapeIDRef="0"'
    ' textVerticalWidthHead="0" masterPageCnt="0"><hp:grid lineGrid="0" charGrid="0" wonggojiFormat="0"/>'
    '<hp:startNum pageStartsOn="BOTH" page="0" pic="0" tbl="0" equation="0"/>'
    '<hp:visibility hideFirstHeader="0" hideFirstFooter="0" hideFirstMasterPage="0" border="SHOW_ALL"'
    ' fill="SHOW_ALL" hideFirstPageNum="0" hideFirstEmptyLine="0" showLineNumber="0"/>'
    '<hp:lineNumberShape restartType="0" countBy="0" distance="0" startNumber="0"/>'
    '<hp:pagePr landscape="WIDELY" width="59528" height="84188" gutterType="LEFT_ONLY">'
    '<hp:margin header="4252" footer="4252" gutter="0" left="8504" right="8504" top="5669" bottom="4252"/>'
    "</hp:pagePr></hp:secPr></hp:run></hp:p>"
)


class Ids:
    """Paragraph ids must be unique inside a section."""

    def __init__(self) -> None:
        self.n = 100

    def next(self) -> int:
        self.n += 1
        return self.n


def _lineseg(width: int) -> str:
    return (
        '<hp:linesegarray><hp:lineseg textpos="0" vertpos="0" vertsize="1000" textheight="1000"'
        f' baseline="850" spacing="600" horzpos="0" horzsize="{width}" flags="393216"/></hp:linesegarray>'
    )


def _paragraph(ids: Ids, text: str, para_pr: str = "0", char_pr: str = "0", width: int = 50000) -> str:
    run = f'<hp:run charPrIDRef="{char_pr}"><hp:t>{escape(text)}</hp:t></hp:run>' if text else ""
    return (
        f'<hp:p id="{ids.next()}" paraPrIDRef="{para_pr}" styleIDRef="0" pageBreak="0"'
        f' columnBreak="0" merged="0">{run}{_lineseg(width)}</hp:p>'
    )


def _cell(ids: Ids, cell: dict, col_width: int) -> str:
    row = int(cell["row"])
    col = int(cell["col"])
    row_span = max(1, int(cell.get("row_span", 1)))
    col_span = max(1, int(cell.get("col_span", 1)))
    width = col_width * col_span
    paragraphs = [p for p in cell.get("paragraphs", []) if p is not None] or [""]
    body = "".join(_paragraph(ids, p, width=width) for p in paragraphs)
    text_height = ROW_HEIGHT * row_span
    return (
        '<hp:tc name="" header="0" hasMargin="0" protect="0" editable="0" dirty="0" borderFillIDRef="2">'
        '<hp:subList id="" textDirection="HORIZONTAL" lineWrap="BREAK" vertAlign="CENTER"'
        ' linkListIDRef="0" linkListNextIDRef="0" textWidth="0" textHeight="0" hasTextRef="0"'
        f' hasNumRef="0">{body}</hp:subList>'
        f'<hp:cellAddr colAddr="{col}" rowAddr="{row}"/>'
        f'<hp:cellSpan colSpan="{col_span}" rowSpan="{row_span}"/>'
        f'<hp:cellSz width="{width}" height="{text_height}"/>'
        '<hp:cellMargin left="510" right="510" top="141" bottom="141"/></hp:tc>'
    )


def _table(ids: Ids, spec: dict, table_id: int) -> str:
    rows = int(spec["rows"])
    cols = int(spec["cols"])
    col_width = TABLE_WIDTH // max(1, cols)
    by_row: dict[int, list[dict]] = {r: [] for r in range(rows)}
    for cell in spec["cells"]:
        by_row.setdefault(int(cell["row"]), []).append(cell)
    for row_cells in by_row.values():
        row_cells.sort(key=lambda c: int(c["col"]))

    trs = []
    for r in range(rows):
        tcs = "".join(_cell(ids, c, col_width) for c in by_row.get(r, []))
        trs.append(f"<hp:tr>{tcs}</hp:tr>")

    return (
        f'<hp:p id="{ids.next()}" paraPrIDRef="0" styleIDRef="0" pageBreak="0" columnBreak="0"'
        ' merged="0"><hp:run charPrIDRef="0">'
        f'<hp:tbl id="{table_id}" zOrder="0" numberingType="NONE" textWrap="TOP_AND_BOTTOM"'
        ' textFlow="BOTH_SIDES" lock="0" dropcapstyle="None" pageBreak="CELL" repeatHeader="1"'
        f' rowCnt="{rows}" colCnt="{cols}" cellSpacing="0" borderFillIDRef="2" noAdjust="0">'
        f'<hp:sz width="{TABLE_WIDTH}" widthRelTo="ABSOLUTE" height="{ROW_HEIGHT * rows}"'
        ' heightRelTo="ABSOLUTE" protect="0"/>'
        '<hp:pos treatAsChar="0" affectLSpacing="0" flowWithText="0" allowOverlap="0"'
        ' holdAnchorAndSO="0" vertRelTo="PARA" horzRelTo="PARA" vertAlign="TOP" horzAlign="LEFT"'
        ' vertOffset="0" horzOffset="0"/>'
        '<hp:outMargin left="283" right="283" top="283" bottom="283"/>'
        '<hp:inMargin left="510" right="510" top="141" bottom="141"/>'
        f"{''.join(trs)}</hp:tbl></hp:run>{_lineseg(0)}</hp:p>"
    )


def build_section(blocks: list) -> str:
    ids = Ids()
    out = [SECTION_PARA]
    table_id = 0
    for block in blocks:
        kind = block[0]
        if kind == "heading":
            out.append(_paragraph(ids, block[1], para_pr="2", char_pr="2"))
        elif kind == "paragraph":
            out.append(_paragraph(ids, block[1]))
        elif kind == "table":
            table_id += 1
            out.append(_table(ids, block[1], table_id))
        else:  # pragma: no cover - developer error
            raise ValueError(f"unknown block kind {kind!r}")
    # A trailing empty paragraph closes the section the way editors write it.
    out.append(_paragraph(ids, ""))
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes" ?>'
        f"<hs:sec{NS}>{''.join(out)}</hs:sec>"
    )


def grid_table(rows: list[list[str]]) -> dict:
    """A merge-free table from a plain text grid."""
    return {
        "rows": len(rows),
        "cols": max(len(r) for r in rows),
        "cells": [
            {"row": r, "col": c, "paragraphs": [text]}
            for r, row in enumerate(rows)
            for c, text in enumerate(row)
        ],
    }


def write_hwpx(path: str, blocks: list) -> str:
    section = build_section(blocks).encode("utf-8")
    tmp = path + ".tmp"
    with zipfile.ZipFile(TEMPLATE) as src, zipfile.ZipFile(tmp, "w") as dst:
        # `mimetype` must be the first entry and must be stored uncompressed.
        dst.writestr(zipfile.ZipInfo("mimetype"), src.read("mimetype"))
        for info in src.infolist():
            if info.filename in ("mimetype", "Contents/section0.xml"):
                continue
            dst.writestr(info, src.read(info.filename))
        dst.writestr(zipfile.ZipInfo("Contents/section0.xml"), section, zipfile.ZIP_DEFLATED)
    os.replace(tmp, path)
    return path


# --------------------------------------------------------------------------- #
# The samples
# --------------------------------------------------------------------------- #

SIMPLE_DOC = [
    ("heading", "2027년 부산시 채용 공고 요약"),
    ("paragraph", "본 문서는 채용 공고 요약본이며, 아래 표는 모집 분야와 인원을 정리한 것이다."),
    ("paragraph", "접수 기간은 2027년 1월 4일부터 1월 18일까지이다."),
    ("table", grid_table([
        ["모집 분야", "모집 인원"],
        ["건설안전", "3명"],
        ["토목시공", "2명"],
    ])),
]

MERGED_DOC = [
    ("heading", "병합 셀이 있는 표"),
    ("paragraph", "첫 줄은 머리글이 두 칸을 병합하고, 마지막 열은 세로로 병합된다."),
    ("table", {
        "rows": 3,
        "cols": 3,
        "cells": [
            # Row 0: first cell spans two columns.
            {"row": 0, "col": 0, "col_span": 2, "paragraphs": ["구분", "공통 항목"]},
            {"row": 0, "col": 2, "paragraphs": ["값"]},
            {"row": 1, "col": 0, "paragraphs": ["A"]},
            {"row": 1, "col": 1, "paragraphs": ["철근 콘크리트"]},
            # Column 2 merged over rows 1-2.
            {"row": 1, "col": 2, "row_span": 2, "paragraphs": ["1,250"]},
            {"row": 2, "col": 0, "paragraphs": ["B"]},
            {"row": 2, "col": 1, "paragraphs": ["파이프 | 배관"]},
        ],
    }),
    ("paragraph", "표 아래 설명 문단이다."),
    ("table", grid_table([["항목", "비고"], ["납기", "2027-02-10"]] )),
]

PROSE_DOC = [
    ("heading", "표 없는 문서"),
    ("paragraph", "이 문서에는 표가 없고 문단만 있다."),
    ("paragraph", "두 번째 문단이며 특수문자 <, >, & 를 포함한다."),
]


def main(argv: list[str]) -> int:
    out_dir = argv[1] if len(argv) > 1 else os.path.join(ROOT, "tests", "fixtures")
    os.makedirs(out_dir, exist_ok=True)

    write_hwpx(os.path.join(out_dir, "sample_simple.hwpx"), SIMPLE_DOC)
    write_hwpx(os.path.join(out_dir, "sample_merged.hwpx"), MERGED_DOC)
    write_hwpx(os.path.join(out_dir, "sample_prose.hwpx"), PROSE_DOC)

    # Corrupt / mislabelled inputs.
    with open(os.path.join(out_dir, "sample_merged.hwpx"), "rb") as f:
        good = f.read()
    with open(os.path.join(out_dir, "sample_corrupt.hwpx"), "wb") as f:
        f.write(good[: len(good) // 3])
    with open(os.path.join(out_dir, "sample_truncated_zip.hwpx"), "wb") as f:
        f.write(b"PK\x03\x04" + b"\x00" * 64)
    with open(os.path.join(out_dir, "sample_fake.hwp"), "wb") as f:
        f.write("이건 한글 문서가 아닙니다. plain text.".encode("utf-8"))
    # Real HWPX content behind a legacy extension: magic bytes must win.
    with open(os.path.join(out_dir, "sample_hwpx_as_hwp.hwp"), "wb") as f:
        f.write(good)

    # A zip of attachments, the way 나라장터 / 공공기관 게시판 hands them out.
    with zipfile.ZipFile(os.path.join(out_dir, "sample_archive.zip"), "w", zipfile.ZIP_DEFLATED) as z:
        z.write(os.path.join(out_dir, "sample_simple.hwpx"), "공고문/채용공고.hwpx")
        z.write(os.path.join(out_dir, "sample_merged.hwpx"), "공고문/붙임2_병합표.hwpx")
        z.writestr("공고문/안내.txt", "text attachment, must be ignored")
        z.writestr("__MACOSX/._junk", b"\x00\x01")
        z.writestr("empty_dir/", b"")

    # Zip that holds no convertible document at all.
    with zipfile.ZipFile(os.path.join(out_dir, "sample_archive_no_docs.zip"), "w") as z:
        z.writestr("readme.txt", "no hwp here")

    print(f"samples written to {out_dir}")
    for name in sorted(os.listdir(out_dir)):
        print(" ", name, os.path.getsize(os.path.join(out_dir, name)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
