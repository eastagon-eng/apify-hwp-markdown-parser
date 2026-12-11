"""End-to-end Actor run: real process, real local storages, real charging log.

Runs `src/main.py` the way the brief requires (``ACTOR_TEST_PAY_PER_EVENT=true``)
and checks that
* every document lands in ``storage/datasets/default``,
* every *successful* document produces exactly one ``document-converted`` entry in
  ``storage/datasets/charging-log`` and failures produce none.
"""

from __future__ import annotations

import base64
import http.server
import json
import os
import subprocess
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures")


def b64(name: str) -> str:
    with open(os.path.join(FIXTURES, name), "rb") as f:
        return base64.b64encode(f.read()).decode()


def run_actor(tmp_path, payload: dict, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    kvs = tmp_path / "storage" / "key_value_stores" / "default"
    kvs.mkdir(parents=True)
    (kvs / "INPUT.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    env = dict(os.environ)
    env.update(
        {
            "ACTOR_TEST_PAY_PER_EVENT": "true",
            "PYTHONPATH": ROOT,
            "APIFY_LOG_LEVEL": "INFO",
        }
    )
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, os.path.join(ROOT, "src", "main.py")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


def dataset_items(tmp_path, name: str = "default") -> list[dict]:
    folder = tmp_path / "storage" / "datasets" / name
    if not folder.exists():
        return []
    items = []
    for path in sorted(folder.glob("0*.json")):
        items.append(json.loads(path.read_text(encoding="utf-8")))
    return items


def test_run_converts_charges_successes_and_skips_failures(tmp_path):
    payload = {
        "files_base64": [
            {"filename": "공고문.hwpx", "data": b64("sample_merged.hwpx")},
            {"filename": "가짜.hwp", "data": b64("sample_fake.hwp")},
            {"filename": "첨부.zip", "data": b64("sample_archive.zip")},
        ],
        "output_format": "all",
        "table_mode": "auto",
        "extract_zip": True,
    }
    result = run_actor(tmp_path, payload)
    assert result.returncode == 0, result.stderr

    items = dataset_items(tmp_path)
    assert [item["status"] for item in items] == ["ok", "error", "ok", "ok"]
    assert items[1]["error_code"] == "UNSUPPORTED_FORMAT"
    assert items[0]["tables"][0]["has_merged_cells"] is True

    charges = dataset_items(tmp_path, "charging-log")
    converted = [c for c in charges if c["event_name"] == "document-converted"]
    assert len(converted) == 3, charges
    assert all(c["charged_count"] == 1 for c in converted)


def test_run_downloads_from_urls_and_reports_404(tmp_path):
    """Real HTTP server: one document served with a Korean filename, one 404."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            if self.path == "/files/notice.hwpx":
                with open(os.path.join(FIXTURES, "sample_simple.hwpx"), "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header(
                    "Content-Disposition",
                    "attachment; filename*=UTF-8''%EC%B1%84%EC%9A%A9%EA%B3%B5%EA%B3%A0.hwpx",
                )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/files/redirect.hwp":
                self.send_response(302)
                self.send_header("Location", "/files/notice.hwpx")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):  # keep pytest output clean
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}/files"
        payload = {"urls": [f"{base}/redirect.hwp", f"{base}/missing.hwpx"], "output_format": "markdown"}
        result = run_actor(tmp_path, payload)
    finally:
        server.shutdown()
        server.server_close()

    assert result.returncode == 0, result.stderr
    items = dataset_items(tmp_path)
    assert [i["status"] for i in items] == ["ok", "error"]
    assert items[0]["source"]["filename"] == "채용공고.hwpx"  # taken from Content-Disposition
    assert items[1]["error_code"] == "URL_NOT_FOUND"
    charges = [c for c in dataset_items(tmp_path, "charging-log") if c["event_name"] == "document-converted"]
    assert len(charges) == 1


def test_run_without_input_reports_missing_input_and_charges_nothing(tmp_path):
    result = run_actor(tmp_path, {"urls": [], "files_base64": [], "demo_mode": False})
    assert result.returncode == 0, result.stderr
    items = dataset_items(tmp_path)
    assert [i["error_code"] for i in items] == ["MISSING_INPUT"]
    charges = dataset_items(tmp_path, "charging-log")
    assert [c for c in charges if c["event_name"] == "document-converted"] == []


def test_demo_mode_returns_sample_and_charges_once(tmp_path):
    result = run_actor(tmp_path, {"demo_mode": True, "output_format": "markdown"})
    assert result.returncode == 0, result.stderr
    items = dataset_items(tmp_path)
    assert len(items) == 1
    assert items[0]["demo"] is True
    assert 'rowspan="2"' in items[0]["markdown"]  # merged table travels as inline HTML
    charges = [c for c in dataset_items(tmp_path, "charging-log") if c["event_name"] == "document-converted"]
    assert len(charges) == 1


def test_charge_limit_stops_the_run(tmp_path):
    """A tiny max_total_charge_usd must stop further processing, not overcharge."""
    payload = {
        "files_base64": [
            {"filename": "a.hwpx", "data": b64("sample_merged.hwpx")},
            {"filename": "b.hwpx", "data": b64("sample_merged.hwpx")},
            {"filename": "c.hwpx", "data": b64("sample_merged.hwpx")},
        ]
    }
    # Locally every charge costs 1 USD; a 1.5 USD ceiling allows one charge, then
    # the SDK reports the limit and the Actor stops before converting c.hwpx.
    result = run_actor(tmp_path, payload, {"ACTOR_MAX_TOTAL_CHARGE_USD": "1.5"})
    assert result.returncode == 0, result.stderr
    items = dataset_items(tmp_path)
    converted = [i for i in items if i["status"] == "ok"]
    assert 1 <= len(converted) < 3
    charges = [c for c in dataset_items(tmp_path, "charging-log") if c["event_name"] == "document-converted"]
    assert len(charges) == len(converted)
