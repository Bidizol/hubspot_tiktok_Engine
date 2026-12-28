"""Bounded direct cursor probes for the Williams KRM TikTok video.

This diagnostic makes a small, fixed number of top-level API requests at
selected cursor values. It does not run the paginator, fetch replies, write to
Supabase/HubSpot, or change existing scraper code. It records metadata and
comment IDs only; it never writes tokens, cookies, headers, or comment text.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

import config
from http_transport import HTTPTransport
from platform_adapters import TikTokAdapter
from token_manager import TokenManager


VIDEO_URL = "https://www.tiktok.com/@williamlast_krm/video/7721630935023635732"
VIDEO_ID = "7721630935023635732"

# 18600 is a known non-empty boundary page from TEST2. The remaining values
# probe the previously observed terminal cursor and positions beyond it.
PROBE_CURSORS = (18600, 18650, 18700, 18750, 19000, 19500)

OUTPUT_DIR = Path(__file__).resolve().parent / "test_output"


def source_comment_id(record: object) -> str | None:
    if not isinstance(record, dict):
        return None
    value = record.get("cid")
    if isinstance(value, bool) or value is None or not isinstance(value, (str, int)):
        return None
    result = str(value).strip()
    return result or None


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    transport = HTTPTransport(
        connect_timeout=config.HTTP_CONNECT_TIMEOUT_SECONDS,
        read_timeout=config.HTTP_READ_TIMEOUT_SECONDS,
        overall_timeout=config.HTTP_TOTAL_TIMEOUT_SECONDS,
        proxy_url=config.get_proxy_url() or None,
        proxy_required=config.PROXY_REQUIRED,
        max_response_bytes=config.HTTP_MAX_RESPONSE_BYTES,
        max_retries=config.HTTP_MAX_RETRIES,
    )
    token_manager = TokenManager(worker_id=1, transport=transport)
    adapter = TikTokAdapter(
        transport=transport,
        video_id=VIDEO_ID,
        run_id="williams-krm-cursor-probe-" + uuid.uuid4().hex,
    )

    started_at = datetime.now(timezone.utc).isoformat()
    seen_ids: dict[str, list[int]] = {}
    results: list[dict] = []

    logging.info("Starting bounded cursor probe: %s", VIDEO_URL)
    logging.info("Probe cursors: %s", PROBE_CURSORS)

    for requested_cursor in PROBE_CURSORS:
        try:
            token = token_manager.get_token()
            batch = adapter.fetch_page(cursor=requested_cursor, token=token)

            if not isinstance(batch, dict):
                batch = {"probe_error": "adapter_returned_non_object"}
            records = batch.get("comments")
            if not isinstance(records, list):
                records = []

            ids = [
                comment_id
                for record in records
                if (comment_id := source_comment_id(record)) is not None
            ]
            repeated_from_other_probes = [
                comment_id for comment_id in ids
                if comment_id in seen_ids
            ]
            for comment_id in ids:
                seen_ids.setdefault(comment_id, []).append(requested_cursor)

            timestamps = [
                record.get("create_time")
                for record in records
                if isinstance(record, dict) and record.get("create_time") is not None
            ]

            item = {
                "requested_cursor": requested_cursor,
                "api_returned_cursor": batch.get("next_cursor"),
                "has_more": batch.get("has_more"),
                "reported_total": batch.get("reported_total"),
                "http_status": batch.get("http_status"),
                "error": batch.get("error") or batch.get("probe_error"),
                "response_keys": batch.get("response_keys"),
                "records_received": len(records),
                "records_with_ids": len(ids),
                "unique_ids_in_page": len(set(ids)),
                "repeated_ids_from_other_probe_cursors": repeated_from_other_probes,
                "first_comment_id": ids[0] if ids else None,
                "last_comment_id": ids[-1] if ids else None,
                "first_create_time": timestamps[0] if timestamps else None,
                "last_create_time": timestamps[-1] if timestamps else None,
            }
        except Exception as error:
            item = {
                "requested_cursor": requested_cursor,
                "error": f"{type(error).__name__}: {error}",
                "records_received": None,
            }

        results.append(item)
        logging.info("CURSOR_PROBE_RESULT %s", json.dumps(item, sort_keys=True))

    finished_at = datetime.now(timezone.utc).isoformat()
    payload = {
        "test": "williams_krm_bounded_terminal_cursor_probe",
        "video_url": VIDEO_URL,
        "video_id": VIDEO_ID,
        "started_at_utc": started_at,
        "finished_at_utc": finished_at,
        "probe_cursors": list(PROBE_CURSORS),
        "request_count": len(PROBE_CURSORS),
        "results": results,
        "cross_probe_comment_ids": {
            comment_id: cursors
            for comment_id, cursors in seen_ids.items()
            if len(cursors) > 1
        },
        "safety": (
            "No cookies, msToken values, authorization headers, or comment text "
            "are written to the output."
        ),
    }

    output_path = OUTPUT_DIR / (
        "williams_krm_terminal_cursor_probe_"
        + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + ".json"
    )
    temporary_path = output_path.with_suffix(".json.tmp")
    temporary_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(output_path)

    logging.info("Cursor probe finished: requests=%d", len(results))
    logging.info("Probe JSON: %s", output_path)
    return 0 if all(not item.get("error") for item in results) else 2


if __name__ == "__main__":
    raise SystemExit(main())
