"""Conversion core tests — real HWPX/HWP files, archives, HTTP and failures."""

from __future__ import annotations

import base64
import io
import json
import os
import zipfile

import httpx
import pytest
import syhwp

from src import converter
from src.converter import (
    E_ACCESS_DENIED,
    E_CORRUPT_FILE,
    E_DOWNLOAD_FAILED,
    E_DOWNLOAD_HTTP_ERROR,
    E_EMPTY_DOCUMENT,
    E_ENCRYPTED,
    E_INVALID_URL,
    E_NO_SUPPORTED_FILES,
    E_TOO_LARGE,
    E_UNSUPPORTED_FORMAT,
    E_URL_NOT_FOUND,
    E_ZIP_ENCRYPTED,
    Options,
    convert_bytes,
    demo_record,
    detect_kind,
    extract_archive,
    fetch_url,
)

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def fixture(name: str) -> bytes:
    with open(os.path.join(FIXTURES, name), "rb") as f:
        return f.read()


def convert(name: str, **kwargs):
    options = Options(**kwargs)
    source = {"kind": "test", "filename": name, "bytes": os.path.getsize(os.path.join(FIXTURES, name))}
    return convert_bytes(fixture(name), filename=name, source=source, options=options)


# --------------------------------------------------------------------------- #
# Format detection
# --------------------------------------------------------------------------- #

def test_detect_kind_by_magic_bytes():
    assert detect_kind(fixture("sample_simple.hwpx")) == "hwpx"
    assert detect_kind(fixture("sample_merged.hwp")) == "hwp5"
    assert detect_kind(fixture("sample_archive.zip")) == "zip"
    assert detect_kind(b"plain text, not a document") == "unknown"


def test_hwpx_content_behind_hwp_extension_is_detected_as_hwpx():
    # 공공기관 사이트는 확장자를 잘못 붙여 배포하기도 한다. 매직 바이트가 이긴다.
    records = convert("sample_hwpx_as_hwp.hwp", output_format="markdown")
    assert records[0]["status"] == "ok"
    assert records[0]["format"] == "hwpx"


# --------------------------------------------------------------------------- #
# Paragraphs and simple tables
# --------------------------------------------------------------------------- #

def test_simple_document_markdown_exact():
    record = convert("sample_simple.hwpx", output_format="markdown")[0]
    assert record["status"] == "ok"
    assert record["format"] == "hwpx"
    assert record["stats"]["tables"] == 1
    assert record["stats"]["merged_tables"] == 0
    assert record["markdown"] == (
        "2027년 부산시 채용 공고 요약\n\n"
        "본 문서는 채용 공고 요약본이며, 아래 표는 모집 분야와 인원을 정리한 것이다.\n\n"
        "접수 기간은 2027년 1월 4일부터 1월 18일까지이다.\n\n"
        "| 모집 분야 | 모집 인원 |\n"
        "| --- | --- |\n"
        "| 건설안전 | 3명 |\n"
        "| 토목시공 | 2명 |"
    )
    assert "html" not in record
    assert "tables" not in record


def test_simple_table_stays_gfm_in_auto_mode():
    record = convert("sample_simple.hwpx")[0]
    table = record["tables"][0]
    assert table["rows"] == 3 and table["cols"] == 2
    assert table["has_merged_cells"] is False
    assert table["grid"] == [["모집 분야", "모집 인원"], ["건설안전", "3명"], ["토목시공", "2명"]]
    assert "| 모집 분야 | 모집 인원 |" in record["markdown"]
    # The HTML view always carries a real <table>, but no merge attributes here.
    assert 'rowspan=' not in record["html"] and 'colspan=' not in record["html"]


# --------------------------------------------------------------------------- #
# Merged-cell tables (the reason this Actor exists)
# --------------------------------------------------------------------------- #

def test_merged_table_auto_uses_html_with_exact_spans():
    record = convert("sample_merged.hwpx")[0]
    assert record["status"] == "ok"
    assert record["stats"]["tables"] == 2
    assert record["stats"]["merged_tables"] == 1
    merged = record["tables"][0]
    assert (merged["rows"], merged["cols"]) == (3, 3)
    assert merged["has_merged_cells"] is True
    spans = {(c["row"], c["col"]): (c["row_span"], c["col_span"]) for c in merged["cells"]}
    assert spans[(0, 0)] == (1, 2)
    assert spans[(0, 2)] == (1, 1)
    assert spans[(1, 2)] == (2, 1)
    assert spans[(2, 0)] == (1, 1)
    assert merged["grid"] == [
        ["구분\n공통 항목", "", "값"],
        ["A", "철근 콘크리트", "1,250"],
        ["B", "파이프 | 배관", ""],
    ]
    html = record["html"]
    assert '<table border="1">' in html
    assert 'rowspan="2"' in html
    assert 'colspan="2"' in html
    assert "구분<br>공통 항목" in html
    # Covered cells must never be printed twice.
    assert html.count("1,250") == 1
    assert html.count("구분") == 1
    # The merged table is HTML, the plain second table stays GFM markdown.
    assert "| 항목 | 비고 |" in record["markdown"]
    assert '<table border="1">' in record["markdown"]


def test_merged_table_auto_embeds_html_in_markdown_only_output():
    record = convert("sample_merged.hwpx", output_format="markdown")[0]
    # A markdown-only consumer must still receive the merged table, as inline HTML.
    assert '<table border="1">' in record["markdown"]
    assert 'rowspan="2"' in record["markdown"]
    assert 'colspan="2"' in record["markdown"]
    assert "| 항목 | 비고 |" in record["markdown"]
    assert "html" not in record


def test_merged_table_gfm_mode_flattens_and_warns():
    record = convert("sample_merged.hwpx", output_format="markdown", table_mode="gfm")[0]
    assert record["markdown"].count("| 구분<br>공통 항목 |  | 값 |") == 1
    assert any("merged cells flattened" in w for w in record.get("warnings", []))


def test_table_mode_html_forces_html_even_for_plain_tables():
    record = convert("sample_simple.hwpx", table_mode="html")[0]
    assert 'table border="1"' in record["markdown"]
    assert '| --- |' not in record["markdown"]
    assert '<table border="1">' in record["html"]


def test_hwp5_merged_table_matches_hwpx_content():
    record = convert("sample_merged.hwp")[0]
    assert record["status"] == "ok"
    assert record["format"] == "hwp5"
    merged = record["tables"][0]
    spans = {(c["row"], c["col"]): (c["row_span"], c["col_span"]) for c in merged["cells"]}
    assert spans[(0, 0)] == (1, 2)
    assert spans[(1, 2)] == (2, 1)
    # syhwp reports HWP5 cell paragraphs separated by a space; the text otherwise matches.
    assert merged["grid"][0][0].replace(" ", "") == "구분공통항목"
    assert merged["grid"][1][2] == "1,250"
    assert record["stats"]["tables"] == 2


def test_tables_json_only_omits_markdown_and_html():
    record = convert("sample_merged.hwpx", output_format="tables_json")[0]
    assert "markdown" not in record
    assert "html" not in record
    assert len(record["tables"]) == 2
    assert record["tables"][0]["header"] == ["구분\n공통 항목", "값"]


def test_prose_document_has_no_tables():
    record = convert("sample_prose.hwpx")[0]
    assert record["stats"]["tables"] == 0
    assert "<table" not in record["html"]
    assert "특수문자 <, >, &" in record["markdown"]
    assert "&lt;, &gt;, &amp;" in record["html"]


# --------------------------------------------------------------------------- #
# Archives
# --------------------------------------------------------------------------- #

def test_zip_extracts_each_document_and_skips_other_entries():
    records = convert("sample_archive.zip")
    assert [r["status"] for r in records] == ["ok", "ok"]
    entries = sorted(r["source"]["entry"] for r in records)
    assert entries == ["공고문/붙임2_병합표.hwpx", "공고문/채용공고.hwpx"]
    assert all(r["source"]["kind"] == "archive" for r in records)
    assert all(r["format"] == "hwpx" for r in records)


def test_zip_entry_names_survive_korean_filenames():
    records = convert("sample_archive.zip")
    assert any("붙임2_병합표.hwpx" in r["source"]["entry"] for r in records)


def test_unsafe_zip_paths_are_refused():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../../evil.hwpx", fixture("sample_simple.hwpx"))
        z.writestr("ok.hwpx", fixture("sample_simple.hwpx"))
    warnings: list[str] = []
    found = extract_archive(buf.getvalue(), archive_name="evil.zip", warnings=warnings)
    assert [name for name, _ in found] == ["ok.hwpx"]
    assert any("unsafe path" in w for w in warnings)


def test_zip_without_documents_is_an_error():
    record = convert("sample_archive_no_docs.zip")[0]
    assert record["status"] == "error"
    assert record["error_code"] == E_NO_SUPPORTED_FILES


def test_zip_extraction_can_be_disabled():
    record = convert("sample_archive.zip", extract_zip=False)[0]
    assert record["error_code"] == E_UNSUPPORTED_FORMAT


def test_nested_zip_is_expanded_one_level():
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as z:
        z.writestr("doc.hwpx", fixture("sample_simple.hwpx"))
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as z:
        z.writestr("attachments.zip", inner.getvalue())
    records = convert_bytes(
        outer.getvalue(),
        filename="outer.zip",
        source={"kind": "test", "filename": "outer.zip"},
        options=Options(output_format="markdown"),
    )
    assert [r["status"] for r in records] == ["ok"]
    assert records[0]["source"]["entry"] == "attachments.zip/doc.hwpx"


def _mark_zip_entries_encrypted(data: bytes) -> bytes:
    """Set the ZIP general-purpose 'encrypted' bit on every entry."""
    buf = bytearray(data)
    for signature, flag_offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while True:
            index = buf.find(signature, start)
            if index < 0:
                break
            buf[index + flag_offset] |= 0x01
            start = index + 4
    return bytes(buf)


def test_encrypted_zip_entry_is_reported():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("secret.hwpx", fixture("sample_simple.hwpx"))
    data = _mark_zip_entries_encrypted(buf.getvalue())
    record = convert_bytes(
        data,
        filename="secret.zip",
        source={"kind": "test", "filename": "secret.zip"},
        options=Options(),
    )[0]
    assert record["error_code"] == E_ZIP_ENCRYPTED


# --------------------------------------------------------------------------- #
# Broken and hostile inputs
# --------------------------------------------------------------------------- #

def test_fake_extension_is_rejected_not_crashed():
    record = convert("sample_fake.hwp")[0]
    assert record["status"] == "error"
    assert record["error_code"] == E_UNSUPPORTED_FORMAT
    assert "hwp" in record["message"]


def test_corrupt_hwpx_is_reported_as_corrupt():
    record = convert("sample_corrupt.hwpx")[0]
    assert record["status"] == "error"
    assert record["error_code"] == E_CORRUPT_FILE


def test_truncated_zip_is_reported_as_corrupt_document():
    record = convert("sample_truncated_zip.hwpx")[0]
    assert record["status"] == "error"
    # A .hwpx whose container is unreadable is reported as a damaged document,
    # not as a generic archive problem.
    assert record["error_code"] == E_CORRUPT_FILE


def test_encrypted_document_is_reported(monkeypatch):
    def raise_encrypted(path):
        raise syhwp.EncryptedDocumentError("password required")

    monkeypatch.setattr(converter.syhwp, "open", raise_encrypted)
    record = convert("sample_simple.hwpx")[0]
    assert record["status"] == "error"
    assert record["error_code"] == E_ENCRYPTED


def test_oversized_input_is_rejected_before_parsing():
    record = convert("sample_simple.hwpx", max_bytes=100)[0]
    assert record["error_code"] == E_TOO_LARGE


def test_empty_document_is_not_charged(monkeypatch):
    class EmptyDoc:
        format = "hwpx"
        version = ""
        blocks: list = []

    monkeypatch.setattr(converter.syhwp, "open", lambda path: EmptyDoc())
    record = convert("sample_simple.hwpx")[0]
    assert record["status"] == "error"
    assert record["error_code"] == E_EMPTY_DOCUMENT
    assert "charge_event" not in record


def test_parser_bug_does_not_escape(monkeypatch):
    def boom(path):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr(converter.syhwp, "open", boom)
    record = convert("sample_simple.hwpx")[0]
    assert record["error_code"] == "INTERNAL_ERROR"


# --------------------------------------------------------------------------- #
# Downloads
# --------------------------------------------------------------------------- #

def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_download_follows_redirect_and_reads_filename():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/old":
            return httpx.Response(302, headers={"location": "https://files.example.com/new"})
        return httpx.Response(
            200,
            headers={"content-disposition": "attachment; filename*=UTF-8''%EA%B3%B5%EA%B3%A0.hwpx"},
            content=b"payload",
        )

    with _client(handler) as client:
        data, name = fetch_url("https://files.example.com/old", client=client)
    assert data == b"payload"
    assert name == "공고.hwpx"


def test_download_404_is_url_not_found():
    with _client(lambda request: httpx.Response(404)) as client:
        with pytest.raises(converter.ConversionError) as exc:
            fetch_url("https://files.example.com/missing.hwp", client=client)
    assert exc.value.code == E_URL_NOT_FOUND


def test_download_403_is_access_denied():
    with _client(lambda request: httpx.Response(403)) as client:
        with pytest.raises(converter.ConversionError) as exc:
            fetch_url("https://files.example.com/private.hwp", client=client)
    assert exc.value.code == E_ACCESS_DENIED


def test_download_500_is_http_error():
    with _client(lambda request: httpx.Response(500)) as client:
        with pytest.raises(converter.ConversionError) as exc:
            fetch_url("https://files.example.com/broken.hwp", client=client)
    assert exc.value.code == E_DOWNLOAD_HTTP_ERROR


def test_download_network_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with _client(handler) as client:
        with pytest.raises(converter.ConversionError) as exc:
            fetch_url("https://files.example.com/doc.hwp", client=client)
    assert exc.value.code == E_DOWNLOAD_FAILED


def test_download_rejects_non_http_url():
    with pytest.raises(converter.ConversionError) as exc:
        fetch_url("file:///etc/passwd")
    assert exc.value.code == E_INVALID_URL


def test_download_size_limit_from_header():
    with _client(lambda request: httpx.Response(200, headers={"content-length": "1000"})) as client:
        with pytest.raises(converter.ConversionError) as exc:
            fetch_url("https://files.example.com/big.hwp", client=client, max_bytes=100)
    assert exc.value.code == E_TOO_LARGE


def test_download_size_limit_while_streaming():
    body = b"x" * 500
    with _client(lambda request: httpx.Response(200, content=body)) as client:
        with pytest.raises(converter.ConversionError) as exc:
            fetch_url("https://files.example.com/big.hwp", client=client, max_bytes=100)
    assert exc.value.code == E_TOO_LARGE


# --------------------------------------------------------------------------- #
# Demo mode and misc
# --------------------------------------------------------------------------- #

def test_demo_record_is_a_full_sample():
    record = demo_record(Options())
    assert record["status"] == "ok" and record["demo"] is True
    assert 'rowspan="2"' in record["html"]
    assert record["tables"][0]["has_merged_cells"] is True


def test_base64_with_data_url_prefix_is_accepted_by_main_helper():
    from src.main import decode_base64

    payload = base64.b64encode(fixture("sample_simple.hwpx")).decode()
    assert decode_base64("data:application/octet-stream;base64," + payload) == fixture("sample_simple.hwpx")
    # Whitespace and missing padding are tolerated, as pasted base64 usually has them.
    assert decode_base64(payload[:40] + "\n" + payload[40:]) == fixture("sample_simple.hwpx")


def test_records_are_json_serialisable():
    for name in ("sample_simple.hwpx", "sample_merged.hwpx", "sample_merged.hwp", "sample_archive.zip"):
        for record in convert(name):
            json.dumps(record)
