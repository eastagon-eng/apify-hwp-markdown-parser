# HWP / HWPX → Markdown, HTML & Tables (Korean documents)

Convert Korean **HWP 5.x** (`.hwp`, the legacy binary format) and **HWPX** (`.hwpx`, OWPML) documents
into clean, **LLM-ready Markdown**, standalone HTML, and structured **table JSON** — with correct
handling of the thing most converters get wrong: **merged table cells**.

Built for RAG pipelines, document QA, and agent workflows that have to read Korean public-sector
paperwork: 나라장터 (G2B) notices, government attachments, school and HR forms. Feed it a link or a
base64 file; it follows redirects with a browser User-Agent, unzips attachment bundles, and returns
one dataset item per document.

- **Pure Python parsing** — no LibreOffice, no Java, no COM, no headless office install. The image
  starts in seconds and converts a typical notice in tens of milliseconds.
- **Merged cells preserved.** `rowspan`/`colspan` are computed exactly, and covered cells are never
  printed twice or shifted into the wrong column.
- **One item per document.** A `.zip` of five attachments produces five items (and five charges).
- **Pay only for what worked.** Failed downloads, wrong formats, password-protected and empty files
  are recorded as errors and are **not** charged.

---

## Input

| Field | Type | Description |
| --- | --- | --- |
| `urls` | array of strings | Direct links to `.hwp` / `.hwpx` / `.zip` files. Redirects followed, browser User-Agent sent, 50 MB per file. |
| `files_base64` | array of objects | `[{"filename": "report.hwpx", "data": "<base64>"}]`. A `data:` URL is accepted too. |
| `output_format` | string | `all` (default), `markdown`, `html`, `tables_json`. |
| `table_mode` | string | `auto` (default), `gfm`, `html`. |
| `extract_zip` | boolean | Default `true`: convert every `.hwp`/`.hwpx` inside a `.zip` (nested archives one level deep). |
| `demo_mode` | boolean | Default `false`: with no input, return a sample result instead of an error. |

Example:

```json
{
  "urls": [
    "https://www.g2b.go.kr/file/attach/2027/notice_12345.hwp",
    "https://www.example.go.kr/board/attach/붙임2_공고문.hwpx"
  ],
  "output_format": "all",
  "table_mode": "auto",
  "extract_zip": true
}
```

Inline upload:

```json
{
  "files_base64": [
    { "filename": "채용공고.hwpx", "data": "UEsDBBQAAAAIAA..." }
  ],
  "output_format": "markdown"
}
```

## Output

One dataset item per document (an item per archive member, with `source.entry` naming the member):

```json
{
  "status": "ok",
  "source": { "kind": "url", "url": "https://…/notice.hwpx", "filename": "notice.hwpx", "bytes": 6281 },
  "format": "hwpx",
  "version": "5.1.0.0",
  "output_format": "all",
  "table_mode": "auto",
  "stats": { "paragraphs": 3, "tables": 2, "merged_tables": 1, "characters": 107 },
  "markdown": "2026년 샘플 문서 요약\n\n본 문서는 …\n\n<table border=\"1\">\n<thead><tr><td colspan=\"2\">구분<br>공통 항목</td><td>값</td></tr></thead>\n…",
  "html": "<!doctype html>\n<html lang=\"ko\">…",
  "tables": [
    {
      "index": 0,
      "rows": 3,
      "cols": 3,
      "has_merged_cells": true,
      "header": ["구분\n공통 항목", "값"],
      "grid": [["구분\n공통 항목", "", "값"], ["A", "철근 콘크리트", "1,250"], ["B", "파이프 | 배관", ""]],
      "cells": [
        { "row": 0, "col": 0, "row_span": 1, "col_span": 2, "text": "구분\n공통 항목" },
        { "row": 1, "col": 2, "row_span": 2, "col_span": 1, "text": "1,250" }
      ]
    }
  ],
  "charge_event": "document-converted",
  "duration_ms": 17
}
```

* `grid` is the rectangular view of the table — the anchor cell holds the text, covered slots are
  `""`. Use `cells` when you need the merge geometry.
* Table `markdown` uses GFM pipe tables for plain tables and `<table border="1">` HTML for tables
  with merges, so a merged header stays a header instead of sliding one column to the left.
* `markdown` / `html` are only present when the requested `output_format` includes them.

Error items (never charged):

```json
{
  "status": "error",
  "error_code": "ENCRYPTED",
  "message": "The document is password-protected, so its body cannot be read.",
  "source": { "kind": "url", "url": "https://…/secret.hwp" },
  "duration_ms": 4
}
```

### Error codes

| Code | Meaning |
| --- | --- |
| `URL_NOT_FOUND` | HTTP 404/410 — nothing at that address. |
| `ACCESS_DENIED` | HTTP 401/403 — the server refused the file. |
| `DOWNLOAD_HTTP_ERROR` | Other HTTP ≥ 400. |
| `DOWNLOAD_FAILED` | DNS/timeout/TLS/connection failure. |
| `INVALID_URL` | Not an `http(s)` URL. |
| `TOO_LARGE` | File above 50 MB (header, stream or decoded size). |
| `UNSUPPORTED_FORMAT` | Magic bytes are neither HWP 5.x nor HWPX (e.g. a PDF renamed to `.hwp`). |
| `CORRUPT_FILE` | HWP/HWPX container damaged or truncated. |
| `ENCRYPTED` | Password-protected document (distribution/copy-protected files **are** supported). |
| `EMPTY_DOCUMENT` | Opens fine but contains no text or tables. |
| `ZIP_ENCRYPTED` / `ZIP_CORRUPT` / `ZIP_TOO_LARGE` | Archive cannot be read (password, damage, decompression budget). |
| `NO_SUPPORTED_FILES_IN_ZIP` | Archive has no `.hwp`/`.hwpx` inside. |
| `MISSING_INPUT` | No URLs, no files, `demo_mode` off. |
| `INVALID_BASE64` | `files_base64` data is not valid base64. |
| `INTERNAL_ERROR` | Unexpected parser failure — please report it. |

## Pricing

**Pay-per-event**, `document-converted` = **$0.01 per successfully converted document**
(each `.hwp`/`.hwpx` extracted from an archive counts as one document).

Charged only after the conversion succeeds and the item is written. An error item is never charged,
so re-running a failed batch costs nothing for the failures. Apify's platform usage
(compute/storage) is billed as usual on top; the Actor runs comfortably on 1 GB.

## Use it from an MCP client (Claude, Cursor, …)

Apify exposes every Actor as an MCP tool through the Apify MCP server. Add the server, then call the
`roselike_nicotiana/apify-hwp-markdown-parser` tool with the same JSON as above:

```json
{
  "mcpServers": {
    "apify": {
      "url": "https://mcp.apify.com/?actors=roselike_nicotiana/apify-hwp-markdown-parser",
      "headers": { "Authorization": "Bearer <YOUR_APIFY_TOKEN>" }
    }
  }
}
```

Ask your agent for something like:

> Convert `https://www.g2b.go.kr/file/attach/2027/notice_12345.hwp` to Markdown and give me the
> table rows as JSON.

## Use it from code (no MCP)

```bash
curl -X POST "https://api.apify.com/v2/acts/roselike_nicotiana~apify-hwp-markdown-parser/run-sync-get-dataset-items?token=$APIFY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"urls":["https://example.go.kr/attach/notice.hwp"],"output_format":"markdown"}'
```

Python:

```python
from apify_client import ApifyClient

client = ApifyClient("<YOUR_APIFY_TOKEN>")
run = client.actor("roselike_nicotiana/apify-hwp-markdown-parser").call(run_input={
    "urls": ["https://example.go.kr/attach/notice.hwp"],
    "output_format": "all",
})
for item in client.dataset(run["defaultDatasetId"]).iterate_items():
    print(item.get("markdown") or item.get("error_code"))
```

## Limits and behaviour

* 50 MB per file, 200 entries and 200 MB uncompressed per archive, one level of nested archive.
* Up to 100 URLs per run (put the rest in a second run; each item is independent).
* Documents are converted in request order; if the run hits `max_total_charge_usd`, the Actor stops
  before starting the next document instead of overcharging.
* Table cells with several paragraphs keep their line breaks: HTML gets `<br>`, `tables_json` gets
  `\n`, and GFM cells get `<br>` so the table does not break.
* Nested tables are flattened into their parent cell's text (same as the underlying reader).
* Images/equations are not extracted as binaries; equations appear as `[수식: …]`, pictures as
  `[그림]`.

## How it is tested

`pytest` (36 converter tests + 5 process-level tests) covers: real HWPX samples with a plain 2×2
table and a 3×3 table with both a `colspan` and a `rowspan` cell, the same document saved as HWP 5.x,
a zip of attachments with Korean filenames and `__MACOSX` junk, nested archives, unsafe archive
paths, an encrypted archive entry, a fake `.hwp` extension, HWPX bytes behind a `.hwp` extension, a
corrupt container, a truncated zip, a simulated password-protected document, an empty document, a
parser crash, HTTP 404/403/500, redirects, `Content-Disposition` filenames, network errors, both
size-limit paths, demo mode, the charge-limit stop, and a full local run whose
`storage/datasets/charging-log` must contain exactly one `document-converted` charge per successful
document.

The samples are real OWPML documents (generated by `scripts/make_samples.py`) and every conversion is
cross-checked cell-by-cell against an independent HWP tool (`scripts/crosscheck_rhwp.py`) — table
count, row/column count, each cell's `rowSpan`/`colSpan`, and each cell's text.

## Local development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest
python scripts/make_samples.py        # regenerate the committed test fixtures
pytest -q
ACTOR_TEST_PAY_PER_EVENT=true python src/main.py   # reads storage/key_value_stores/default/INPUT.json
```

## Credits / license

Parsing is done by [`syhwp`](https://pypi.org/project/syhwp/) (MIT, pure Python HWP 5.x/HWPX reader);
the HWPX merge geometry and the HTML/GFM rendering with `rowspan`/`colspan` are implemented in this
Actor (`src/converter.py`). `olefile` (BSD) reads the HWP 5.x container, `cryptography`
(Apache-2.0/BSD) decrypts copy-protected HWP 5.x sections. This Actor's own code is MIT.

---

## 한국어 요약

**HWP / HWPX → 마크다운·HTML·표 JSON 변환기**입니다. 나라장터·공공기관 게시판의 `.hwp`/`.hwpx`
첨부를 LLM이 바로 읽을 수 있는 마크다운으로 바꿔 줍니다.

- **표 병합 셀을 정확히 살립니다.** `rowspan`/`colspan`을 계산해 HTML 표로 내보내고, 병합에 가려진
  칸을 중복 출력하거나 열을 한 칸씩 밀리게 하지 않습니다. 병합이 없는 표는 깔끔한 GFM 마크다운
  표로 나갑니다.
- **입력**: `urls`(다운로드 링크, 리다이렉트·브라우저 UA 지원, 파일당 50MB), `files_base64`
  (`[{"filename":"보고서.hwpx","data":"<base64>"}]`), `output_format`(`all`/`markdown`/`html`/
  `tables_json`), `table_mode`(`auto`/`gfm`/`html`), `extract_zip`(기본 켜짐: 첨부 `.zip` 안의
  한글 문서 자동 변환), `demo_mode`.
- **과금**: 성공한 문서 1건당 `document-converted` 1회(문서당 **$0.01**). 실패·암호·빈 문서는
  데이터셋에 오류로만 남고 **과금되지 않습니다**.
- **오류 코드**: `URL_NOT_FOUND`, `ACCESS_DENIED`, `TOO_LARGE`, `UNSUPPORTED_FORMAT`,
  `CORRUPT_FILE`, `ENCRYPTED`, `EMPTY_DOCUMENT`, `NO_SUPPORTED_FILES_IN_ZIP` 등으로 이유를
  구분해 돌려줍니다.
- **MCP**: `https://mcp.apify.com/?actors=roselike_nicotiana/apify-hwp-markdown-parser` 를 MCP 서버로
  등록하면 Claude·Cursor에서 도구처럼 호출할 수 있습니다.
