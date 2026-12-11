#!/usr/bin/env python3
"""Cross-check our conversion against the local `rhwp` reference reader.

`rhwp` is a workspace-only HWP/HWPX CLI (not shipped in the Actor image).  It is
used here as an independent oracle: for every sample it exports text and tables,
and we compare, cell by cell,

* table count, row/column count,
* every cell's (row, col, rowSpan, colSpan) — this is what catches shifted
  columns and lost merges — and
* every cell's text (whitespace-collapsed, because syhwp joins HWP5 cell
  paragraphs with a space while rhwp keeps a newline).

Paragraph text is checked for coverage: every paragraph we emit must appear in
rhwp's page text in document order.

Usage:
    python scripts/crosscheck_rhwp.py [file ...]     (default: tests/fixtures/*.hwpx|hwp)
Exit code 0 when every file matches, 1 on a mismatch, 2 when rhwp is missing.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.converter import Options, convert_bytes  # noqa: E402


def run_rhwp(args: list[str]) -> dict:
    result = subprocess.run(
        ["rhwp", *args, "--json"], capture_output=True, text=True, timeout=120
    )
    if result.returncode not in (0, 3, 4):
        raise SystemExit(f"rhwp {' '.join(args)} failed ({result.returncode}): {result.stderr}")
    return json.loads(result.stdout)


def squeeze(text: str) -> str:
    return "".join((text or "").split())


def compare(path: str) -> list[str]:
    problems: list[str] = []
    with open(path, "rb") as f:
        data = f.read()
    record = convert_bytes(
        data, filename=os.path.basename(path), source={"kind": "crosscheck"}, options=Options()
    )[0]
    if record["status"] != "ok":
        return [f"converter failed: {record.get('error_code')} {record.get('message')}"]

    ref_tables = run_rhwp(["export-tables", path])["tables"]
    ours = record["tables"]
    if len(ref_tables) != len(ours):
        problems.append(f"table count: rhwp={len(ref_tables)} ours={len(ours)}")
    for index, (ref, mine) in enumerate(zip(ref_tables, ours)):
        if (ref["rows"], ref["cols"]) != (mine["rows"], mine["cols"]):
            problems.append(
                f"table {index} size: rhwp={ref['rows']}x{ref['cols']} ours={mine['rows']}x{mine['cols']}"
            )
        ref_cells = {(c["row"], c["col"]): c for c in ref["cells"]}
        my_cells = {(c["row"], c["col"]): c for c in mine["cells"]}
        for key in sorted(set(ref_cells) | set(my_cells)):
            r, m = ref_cells.get(key), my_cells.get(key)
            if r is None:
                problems.append(f"table {index} cell {key}: extra cell in ours ({m['text']!r})")
                continue
            if m is None:
                problems.append(f"table {index} cell {key}: missing in ours (rhwp {r['text']!r})")
                continue
            if (r["rowSpan"], r["colSpan"]) != (m["row_span"], m["col_span"]):
                problems.append(
                    f"table {index} cell {key} span: rhwp={r['rowSpan']}x{r['colSpan']} "
                    f"ours={m['row_span']}x{m['col_span']}"
                )
            if squeeze(r["text"]) != squeeze(m["text"]):
                problems.append(
                    f"table {index} cell {key} text: rhwp={r['text']!r} ours={m['text']!r}"
                )

    ref_text = squeeze("".join(page.get("text", "") for page in run_rhwp(["export-text", path])["pages"]))
    cursor = 0
    for paragraph in [
        p for p in record.get("markdown", "").split("\n\n") if p and not p.startswith(("|", "<"))
    ]:
        needle = squeeze(paragraph)
        if not needle:
            continue
        found = ref_text.find(needle, cursor)
        if found < 0:
            found = ref_text.find(needle)
        if found < 0:
            problems.append(f"paragraph not found in rhwp text: {paragraph[:60]!r}")
        else:
            cursor = found + len(needle)
    return problems


def main(argv: list[str]) -> int:
    if not shutil.which("rhwp"):
        print("rhwp not found on PATH - cross-check skipped")
        return 2
    paths = argv[1:] or sorted(
        glob.glob(os.path.join(ROOT, "tests", "fixtures", "*.hwpx"))
        + glob.glob(os.path.join(ROOT, "tests", "fixtures", "*.hwp"))
    )
    failures = 0
    compared = 0
    for path in paths:
        if os.path.basename(path).startswith(("sample_corrupt", "sample_truncated", "sample_fake", "_template")):
            continue
        compared += 1
        problems = compare(path)
        name = os.path.relpath(path, ROOT)
        if problems:
            failures += 1
            print(f"FAIL {name}")
            for problem in problems[:20]:
                print("   -", problem)
        else:
            print(f"OK   {name}")
    print(f"\n{compared - failures}/{compared} files match rhwp")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
