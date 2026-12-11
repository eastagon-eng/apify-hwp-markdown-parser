"""Apify Actor: HWP / HWPX -> Markdown, HTML and table JSON.

Run modes
---------
* On the Apify platform (or ``apify run``): input comes from the run's key-value
  store, results go to the default dataset.
* Locally with ``ACTOR_TEST_PAY_PER_EVENT=true`` the SDK writes every charge to a
  ``charging-log`` dataset instead of billing anyone, which is how the pricing
  path is verified.

Charging policy
---------------
Only documents that convert successfully are charged (``document-converted``,
one event per converted file, including each file extracted from an archive).
Failed downloads, unsupported formats, password-protected and empty documents
leave an error record in the dataset and are never charged.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import os
import sys
import time
from typing import Any

# Allow `python src/main.py` as well as `python -m src`.
if __package__ in (None, ""):  # pragma: no cover - script entry point
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
from apify import Actor

from src.converter import (
    CHARGE_EVENT,
    E_INTERNAL,
    E_MISSING_INPUT,
    USER_AGENT,
    ConversionError,
    Options,
    convert_bytes,
    demo_record,
    error_record,
    fetch_url,
)

MAX_INPUT_ITEMS = 100


# --------------------------------------------------------------------------- #
# Input
# --------------------------------------------------------------------------- #

def decode_base64(data: str) -> bytes:
    payload = (data or "").strip()
    if payload.startswith("data:"):
        _, _, payload = payload.partition(",")
    payload = "".join(payload.split())
    payload += "=" * (-len(payload) % 4)
    try:
        return base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ConversionError("INVALID_BASE64", f"files_base64 data is not valid base64: {exc}") from exc


# --------------------------------------------------------------------------- #
# Charging
# --------------------------------------------------------------------------- #

async def charge_document() -> tuple[bool, str]:
    """Charge one converted document. Returns ``(charged, note)``."""
    try:
        result = await Actor.charge(event_name=CHARGE_EVENT)
    except Exception as exc:  # noqa: BLE001 - billing must never lose the result
        Actor.log.warning(f"Charging failed: {exc}")
        return False, "charge_error"
    if result.charged_count == 0:
        return False, "not_charged"
    if result.event_charge_limit_reached:
        return True, "limit_reached"
    return True, "charged"


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

async def main() -> None:
    async with Actor:
        raw_input = await Actor.get_input() or {}
        if not isinstance(raw_input, dict):
            raw_input = {}
        options = Options.from_input(raw_input)
        urls_raw = raw_input.get("urls") or []
        if isinstance(urls_raw, str):
            urls_raw = [urls_raw]
        urls = [u.strip() for u in urls_raw if isinstance(u, str) and u.strip()]
        files_raw = raw_input.get("files_base64") or []
        if not isinstance(files_raw, list):
            files_raw = []

        Actor.log.info(
            f"Input: {len(urls)} url(s), {len(files_raw)} inline file(s), "
            f"output_format={options.output_format}, table_mode={options.table_mode}, "
            f"extract_zip={options.extract_zip}"
        )

        if not urls and not files_raw:
            if options.demo_mode:
                await Actor.push_data(demo_record(options))
                await charge_document()
                Actor.log.info("demo_mode: returned a sample conversion result")
                return
            await Actor.push_data(
                error_record(
                    E_MISSING_INPUT,
                    "Provide `urls`, `files_base64`, or set `demo_mode` to true to see a sample result.",
                    {"kind": "input"},
                    time.monotonic(),
                )
            )
            Actor.log.error("No input given.")
            return

        counters = {"converted": 0, "failed": 0, "charged": 0}
        stop = False

        async def handle(data: bytes, source: dict[str, Any]) -> None:
            nonlocal stop
            if stop:
                return
            filename = source.get("filename") or "download"
            records = convert_bytes(data, filename=filename, source=source, options=options)
            for record in records:
                await Actor.push_data(record)
                if record.get("status") != "ok":
                    counters["failed"] += 1
                    Actor.log.warning(f"{filename}: {record.get('error_code')} - {record.get('message')}")
                    continue
                counters["converted"] += 1
                charged, note = await charge_document()
                if charged:
                    counters["charged"] += 1
                if note == "limit_reached":
                    stop = True
                    Actor.log.warning(
                        "Maximum total charge reached - stopping so no further documents are processed."
                    )
                    break

        # Inline payloads first: they need no network.
        for item in files_raw:
            if stop:
                break
            if isinstance(item, str):
                item = {"filename": "", "data": item}
            if not isinstance(item, dict):
                continue
            filename = str(item.get("filename") or item.get("name") or "upload.bin")
            started = time.monotonic()
            try:
                data = decode_base64(str(item.get("data") or ""))
            except ConversionError as exc:
                counters["failed"] += 1
                await Actor.push_data(
                    error_record(exc.code, exc.message, {"kind": "base64", "filename": filename}, started)
                )
                Actor.log.warning(f"{filename}: {exc.code} - {exc.message}")
                continue
            await handle(data, {"kind": "base64", "filename": filename, "bytes": len(data)})

        if urls and not stop:
            with httpx.Client(
                follow_redirects=True,
                timeout=httpx.Timeout(options.timeout_s),
                headers={"User-Agent": USER_AGENT},
            ) as client:
                for url in urls[:MAX_INPUT_ITEMS]:
                    if stop:
                        break
                    source: dict[str, Any] = {"kind": "url", "url": url}
                    started = time.monotonic()
                    try:
                        data, filename = fetch_url(
                            url, client=client, timeout_s=options.timeout_s, max_bytes=options.max_bytes
                        )
                        source.update({"filename": filename, "bytes": len(data)})
                        await handle(data, source)
                    except ConversionError as exc:
                        counters["failed"] += 1
                        await Actor.push_data(error_record(exc.code, exc.message, source, started))
                        Actor.log.warning(f"{url}: {exc.code} - {exc.message}")
                    except Exception as exc:  # noqa: BLE001
                        counters["failed"] += 1
                        await Actor.push_data(
                            error_record(E_INTERNAL, f"Unexpected failure: {exc}", source, started)
                        )
                        Actor.log.exception(f"{url}: unexpected failure")

        Actor.log.info(
            f"Done: {counters['converted']} document(s) converted, "
            f"{counters['charged']} charged, {counters['failed']} failed."
        )
        if stop:
            Actor.log.warning("Run stopped early because the maximum total charge was reached.")


if __name__ == "__main__":
    asyncio.run(main())
