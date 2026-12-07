#!/usr/bin/env python3
"""Create HubSpot deals from the Supabase Stage C lead queue.

Preview is the default. --apply is required for claims, OAuth refreshes and
HubSpot deal creation. This worker does not read or modify Stage A/B/SQLite.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from dotenv import load_dotenv
from supabase import create_client

from stage_cd_ingest.hubspot_oauth import HubSpotTokenProvider, TokenRefreshError


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LIMIT = 25
MAX_LIMIT = 300
DEFAULT_LEASE_SECONDS = 300
HUBSPOT_API_BASE = "https://api.hubapi.com/crm/2026-09/objects/deals"
HUBSPOT_MIN_REQUEST_INTERVAL_SECONDS = 0.11
HUBSPOT_SEARCH_MIN_REQUEST_INTERVAL_SECONDS = 0.22
MAX_RATE_LIMIT_ATTEMPTS = 3


class HubSpotAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class DuplicateDealError(RuntimeError):
    pass


def acquire_pipeline_lock(root: Path):
    lock_path = Path(os.environ.get("PIPELINE_LOCK_PATH", str(root / "pipeline.lock"))).expanduser().resolve()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise RuntimeError(f"Another pipeline process owns the global lock: {lock_path}")
    return handle


def _response_error(response: httpx.Response) -> HubSpotAPIError:
    retry_after = None
    raw_retry = response.headers.get("Retry-After")
    if raw_retry:
        try:
            retry_after = max(0.0, float(raw_retry))
        except ValueError:
            retry_after = None
    return HubSpotAPIError(
        response.status_code,
        f"HubSpot API returned HTTP {response.status_code}",
        retry_after,
    )


def normalize_tiktok_username(value: Any) -> str:
    username = str(value or "").strip()
    if username.startswith("@"):
        username = username[1:]
    if not re.fullmatch(r"[A-Za-z0-9._]{1,24}", username):
        raise ValueError("TikTok username is missing or invalid; refusing to create a broken reply link")
    return username


def build_deal_properties(lead: dict[str, Any]) -> dict[str, str]:
    username = normalize_tiktok_username(lead.get("tiktok_username"))
    external_id = str(lead.get("external_id") or "")
    if not re.fullmatch(r"[a-f0-9]{32}", external_id):
        raise ValueError("Lead external_id is missing or invalid")
    if not str(lead.get("comment_text") or "").strip():
        raise ValueError("Lead comment text is empty")
    profile_url = f"https://www.tiktok.com/@{quote(username, safe='._')}"
    campaign_name = str(lead.get("campaign_name") or "")
    video_url = str(lead.get("campaign_url") or "")
    description = (
        f"Campaign: {campaign_name}\n"
        f"User: {username}\n"
        f"Keyword: {lead.get('matched_keyword') or ''}\n"
        f"Comment: {lead.get('comment_text') or ''}\n"
        f"Video: {video_url}\n"
        f"Reply back: ↗ {profile_url}"
    )
    return {
        "pipeline": "default",
        "dealname": f"TikTok Lead: (@{username})",
        "dealstage": "appointmentscheduled",
        "amount": "0",
        "description": description,
        "tiktok_lead_external_id": external_id,
    }


class HubSpotDealsAPI:
    def __init__(
        self,
        http_client: Any | None = None,
        *,
        sleep=time.sleep,
        monotonic=time.monotonic,
    ):
        self.http = http_client or httpx.Client(timeout=30.0)
        self._owns_http = http_client is None
        self.sleep = sleep
        self.monotonic = monotonic
        self._last_request_at: float | None = None

    def close(self) -> None:
        if self._owns_http:
            self.http.close()

    def _pace(self, minimum_interval: float) -> None:
        now = self.monotonic()
        if self._last_request_at is not None:
            remaining = minimum_interval - (now - self._last_request_at)
            if remaining > 0:
                self.sleep(remaining)
                now = self.monotonic()
        self._last_request_at = now

    def _post(self, url: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        interval = (
            HUBSPOT_SEARCH_MIN_REQUEST_INTERVAL_SECONDS
            if url.rstrip("/").endswith("/search")
            else HUBSPOT_MIN_REQUEST_INTERVAL_SECONDS
        )
        self._pace(interval)
        response = self.http.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=30.0,
        )
        if response.status_code >= 400:
            raise _response_error(response)
        try:
            result = response.json()
        except ValueError as exc:
            raise RuntimeError("HubSpot returned a non-JSON response") from exc
        if not isinstance(result, dict):
            raise RuntimeError("HubSpot returned an unexpected response shape")
        return result

    def find_by_external_id(self, token: str, external_id: str) -> list[dict[str, Any]]:
        payload = {
            "filterGroups": [{
                "filters": [{
                    "propertyName": "tiktok_lead_external_id",
                    "operator": "EQ",
                    "value": external_id,
                }]
            }],
            "properties": ["dealname", "tiktok_lead_external_id"],
            "limit": 2,
        }
        result = self._post(f"{HUBSPOT_API_BASE}/search", token, payload)
        rows = result.get("results") or []
        if not isinstance(rows, list):
            raise RuntimeError("HubSpot deal search returned an invalid results field")
        return rows

    def create(self, token: str, properties: dict[str, str]) -> str:
        result = self._post(
            HUBSPOT_API_BASE,
            token,
            {"properties": properties},
        )
        deal_id = result.get("id")
        if not deal_id:
            raise RuntimeError("HubSpot create response did not contain a deal ID")
        return str(deal_id)


def _rpc_bool(response: Any) -> bool:
    value = getattr(response, "data", None)
    return value is True or value == [True] or value == "true"


def complete_claim(sb: Any, lead: dict[str, Any], deal_id: str) -> bool:
    response = sb.rpc(
        "complete_comment_lead",
        {
            "p_lead_id": lead["lead_id"],
            "p_claim_token": lead["claim_token"],
            "p_hubspot_deal_id": deal_id,
        },
    ).execute()
    return _rpc_bool(response)


def fail_claim(
    sb: Any,
    lead: dict[str, Any],
    error: str,
    *,
    permanent: bool = False,
) -> bool:
    attempts = int(lead.get("retry_count") or 0) + 1
    delay = min(3600, 60 * (2 ** min(attempts - 1, 6)))
    response = sb.rpc(
        "fail_comment_lead",
        {
            "p_lead_id": lead["lead_id"],
            "p_claim_token": lead["claim_token"],
            "p_error": error[:1000],
            "p_retry_seconds": delay,
            "p_permanent": permanent,
        },
    ).execute()
    return _rpc_bool(response)


def _find_existing(api: HubSpotDealsAPI, token: str, external_id: str) -> str | None:
    rows = api.find_by_external_id(token, external_id)
    if len(rows) > 1:
        raise DuplicateDealError(
            f"More than one HubSpot deal already has external ID {external_id}; manual review required"
        )
    if not rows:
        return None
    deal_id = rows[0].get("id")
    if not deal_id:
        raise RuntimeError("Existing HubSpot deal search result has no ID")
    return str(deal_id)


def process_claimed_lead(
    sb: Any,
    lead: dict[str, Any],
    token_provider: HubSpotTokenProvider,
    api: HubSpotDealsAPI,
    *,
    sleep=time.sleep,
) -> str:
    """Return created, recovered, retry, or failed. Never blindly replay an uncertain create."""
    portal_id = str(lead["portal_id"])
    external_id = str(lead["external_id"])

    try:
        properties = build_deal_properties(lead)
    except ValueError as exc:
        fail_claim(sb, lead, str(exc), permanent=True)
        return "failed"

    try:
        token = token_provider.get_access_token(portal_id)
        existing_id = _find_existing(api, token, external_id)
        if existing_id:
            if not complete_claim(sb, lead, existing_id):
                return "retry"
            return "recovered"

        for attempt in range(MAX_RATE_LIMIT_ATTEMPTS):
            try:
                deal_id = api.create(token, properties)
                if not complete_claim(sb, lead, deal_id):
                    # The lease may have expired. A later claim will search
                    # by the stable external ID and adopt this deal.
                    return "retry"
                return "created"
            except HubSpotAPIError as exc:
                if exc.status_code == 429 and attempt < MAX_RATE_LIMIT_ATTEMPTS - 1:
                    sleep(exc.retry_after if exc.retry_after is not None else 2 ** attempt)
                    continue
                if exc.status_code in (400, 401, 403, 404):
                    fail_claim(sb, lead, str(exc), permanent=True)
                    return "failed"
                if exc.status_code >= 500:
                    # A 5xx response may be returned after HubSpot accepted
                    # the create. Search before allowing a future retry.
                    try:
                        recovered_id = _find_existing(api, token, external_id)
                    except Exception:
                        recovered_id = None
                    if recovered_id and complete_claim(sb, lead, recovered_id):
                        return "recovered"
                    fail_claim(sb, lead, str(exc), permanent=False)
                    return "retry"
                fail_claim(sb, lead, str(exc), permanent=False)
                return "retry"
            except httpx.RequestError as exc:
                # A timeout is an unknown outcome, not proof that creation
                # failed. Search by the stable property; do not create again.
                try:
                    recovered_id = _find_existing(api, token, external_id)
                except DuplicateDealError as duplicate:
                    fail_claim(sb, lead, str(duplicate), permanent=True)
                    return "failed"
                except Exception:
                    recovered_id = None
                if recovered_id and complete_claim(sb, lead, recovered_id):
                    return "recovered"
                fail_claim(
                    sb,
                    lead,
                    f"HubSpot create outcome is uncertain ({type(exc).__name__}); scheduled safe retry",
                    permanent=False,
                )
                return "retry"
            except Exception as exc:
                # Includes malformed success responses. Search before retry.
                try:
                    recovered_id = _find_existing(api, token, external_id)
                except DuplicateDealError as duplicate:
                    fail_claim(sb, lead, str(duplicate), permanent=True)
                    return "failed"
                except Exception:
                    recovered_id = None
                if recovered_id and complete_claim(sb, lead, recovered_id):
                    return "recovered"
                fail_claim(sb, lead, f"{type(exc).__name__}: {exc}", permanent=False)
                return "retry"

        fail_claim(sb, lead, "HubSpot rate limit persisted after bounded retries", permanent=False)
        return "retry"
    except DuplicateDealError as exc:
        fail_claim(sb, lead, str(exc), permanent=True)
        return "failed"
    except TokenRefreshError as exc:
        fail_claim(sb, lead, str(exc), permanent=exc.permanent)
        return "failed" if exc.permanent else "retry"
    except HubSpotAPIError as exc:
        fail_claim(sb, lead, str(exc), permanent=exc.status_code in (400, 401, 403, 404))
        return "failed" if exc.status_code in (400, 401, 403, 404) else "retry"
    except Exception as exc:
        fail_claim(sb, lead, f"{type(exc).__name__}: {exc}", permanent=False)
        return "retry"


def fetch_active_campaign_ids(sb: Any) -> set[str]:
    active: set[str] = set()
    start = 0
    while True:
        rows = (
            sb.table("campaigns")
            .select("id")
            .eq("status", "active")
            .is_("deleted_at", "null")
            .range(start, start + 499)
            .execute()
        ).data or []
        active.update(str(row["id"]) for row in rows if row.get("id"))
        if len(rows) < 500:
            return active
        start += len(rows)


def _parse_timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def preview_queue(sb: Any) -> dict[str, int]:
    active_ids = fetch_active_campaign_ids(sb)
    start = 0
    eligible = 0
    now = datetime.now(timezone.utc)
    while True:
        rows = (
            sb.table("comment_leads")
            .select("id,campaign_id,deal_status,next_retry_at,lease_expires_at")
            .in_("deal_status", ["pending", "retry", "processing"])
            .is_("deleted_at", "null")
            .range(start, start + 499)
            .execute()
        ).data or []
        for row in rows:
            if str(row.get("campaign_id")) not in active_ids:
                continue
            status = row.get("deal_status")
            if status in ("pending", "retry"):
                retry_at = _parse_timestamp(row.get("next_retry_at"))
                if retry_at is None or retry_at <= now:
                    eligible += 1
            elif status == "processing":
                lease_until = _parse_timestamp(row.get("lease_expires_at"))
                if lease_until is None or lease_until <= now:
                    eligible += 1
        if len(rows) < 500:
            break
        start += len(rows)
    return {"active_campaigns": len(active_ids), "eligible_leads": eligible}


def claim_batch(sb: Any, limit: int, lease_seconds: int) -> list[dict[str, Any]]:
    response = sb.rpc(
        "claim_comment_leads",
        {"p_limit": limit, "p_lease_seconds": lease_seconds},
    ).execute()
    return response.data or []


def run_worker(
    sb: Any,
    token_provider: HubSpotTokenProvider,
    api: HubSpotDealsAPI,
    *,
    limit: int = DEFAULT_LIMIT,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> dict[str, int]:
    leads = claim_batch(sb, limit, lease_seconds)
    summary = {
        "claimed": len(leads),
        "created": 0,
        "recovered_existing": 0,
        "retry": 0,
        "failed": 0,
    }
    for lead in leads:
        outcome = process_claimed_lead(sb, lead, token_provider, api)
        if outcome == "created":
            summary["created"] += 1
        elif outcome == "recovered":
            summary["recovered_existing"] += 1
        elif outcome == "failed":
            summary["failed"] += 1
        else:
            summary["retry"] += 1
    return summary


def load_configuration(*, require_hubspot: bool) -> dict[str, str]:
    configured_env = os.getenv("HUBSPOT_ENV_FILE")
    if configured_env:
        load_dotenv(Path(configured_env).expanduser(), override=False)
    else:
        legacy_env = ROOT / "stage_cd_ingest" / "tiktok-backend-fresh" / ".env.local"
        if legacy_env.is_file():
            load_dotenv(legacy_env, override=False)
    load_dotenv(ROOT / ".env", override=False)
    load_dotenv(override=False)

    values = {
        "supabase_url": os.getenv("SUPABASE_URL", ""),
        "supabase_key": os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY", ""),
    }
    if require_hubspot:
        values.update({
            "hubspot_client_id": os.getenv("HUBSPOT_CLIENT_ID", ""),
            "hubspot_client_secret": os.getenv("HUBSPOT_CLIENT_SECRET", ""),
            "encryption_key": os.getenv("ENCRYPTION_KEY", ""),
        })
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise RuntimeError("Missing required environment configuration: " + ", ".join(missing))
    return values


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Claim Supabase TikTok leads and create idempotent HubSpot deals."
    )
    parser.add_argument("--apply", action="store_true", help="claim leads, refresh OAuth and create/recover HubSpot deals")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="maximum leads per run (1-300)")
    parser.add_argument("--lease-seconds", type=int, default=DEFAULT_LEASE_SECONDS, help="queue claim lease (60-1800)")
    args = parser.parse_args()
    if not 1 <= args.limit <= MAX_LIMIT:
        parser.error("--limit must be between 1 and 300")
    if not 60 <= args.lease_seconds <= 1800:
        parser.error("--lease-seconds must be between 60 and 1800")

    try:
        cfg = load_configuration(require_hubspot=args.apply)
        sb = create_client(cfg["supabase_url"], cfg["supabase_key"])
        if not args.apply:
            print(json.dumps({"mode": "preview", **preview_queue(sb)}, sort_keys=True))
            return 0

        lock = None
        if os.environ.get("PIPELINE_LOCK_HELD") != "1":
            lock = acquire_pipeline_lock(ROOT)
        token_provider = HubSpotTokenProvider(
            sb,
            client_id=cfg["hubspot_client_id"],
            client_secret=cfg["hubspot_client_secret"],
            encryption_key=cfg["encryption_key"],
        )
        api = HubSpotDealsAPI()
        try:
            summary = run_worker(
                sb,
                token_provider,
                api,
                limit=args.limit,
                lease_seconds=args.lease_seconds,
            )
            print(json.dumps({"mode": "apply", **summary}, sort_keys=True))
            return 2 if summary["retry"] or summary["failed"] else 0
        finally:
            api.close()
            token_provider.close()
            if lock is not None:
                lock.close()
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
