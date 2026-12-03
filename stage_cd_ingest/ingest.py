#!/usr/bin/env python3
"""
TikTok Comment Monitor — Hardened Ingestion Script
====================================================

Strict rules:
  1. Read total comment count from line 1 of the pasted file (do NOT count blocks).
  2. Search ONLY for the campaign's configured keyword(s).
  3. Store ONLY matched comments in Supabase (self-healing on re-run).
  4. Push ONLY matched deals to HubSpot (idempotent via hubspot_deal_id).
  5. Log every failure point explicitly: local / Supabase / HubSpot.
  6. Exit code 1 if any unrecoverable error occurred (cron/shell detectable).

Modes:
  python ingest.py                # full run (parse, insert, create/retry deals)
  python ingest.py --check        # read-only: report Supabase ↔ HubSpot consistency
  python ingest.py --dry-run      # parse only: print what would be inserted, no network
  python ingest.py --file PATH    # target a specific file
"""

import argparse
import hashlib
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from colorama import Fore, init as colorama_init
from dotenv import load_dotenv
from supabase import create_client, Client

colorama_init(autoreset=True)

# ---------------------------------------------------------------
# Safety limits
# ---------------------------------------------------------------
# If a single file has more matched comments than this, we refuse
# to auto-process. This prevents accidental API hammering on
# massive campaigns (e.g., MrBeast's 180k-comment videos).
# Override with --force-bulk on the command line.
MAX_AUTO_DEALS_PER_FILE = 300

# Rate limit: HubSpot allows 100 requests per 10 seconds.
# Pace at 10 req/sec = 0.1s between calls. This keeps us safely
# under the burst limit without throttling normal small batches.
HUBSPOT_DEAL_DELAY_SECONDS = 0.1

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).resolve().parent
CONTENT_DIR = SCRIPT_DIR / "Content"
ENV_FILE = SCRIPT_DIR / "tiktok-backend-fresh" / ".env.local"

REQUIRED_ENV = (
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "HUBSPOT_CLIENT_ID",
    "HUBSPOT_CLIENT_SECRET",
    "ENCRYPTION_KEY",
)

def _fail(msg: str, code: int = 1):
    print(f"{Fore.RED}[FATAL] {msg}")
    sys.exit(code)

def _load_env():
    if not ENV_FILE.exists():
        _fail(f"Env file not found: {ENV_FILE}")
    load_dotenv(ENV_FILE)
    missing = [k for k in REQUIRED_ENV if not os.getenv(k)]
    if missing:
        _fail(f"Missing required env vars in {ENV_FILE}: {', '.join(missing)}")
    return {
        "supabase_url": os.getenv("SUPABASE_URL"),
        "supabase_key": os.getenv("SUPABASE_SERVICE_ROLE_KEY"),
        "hs_client_id": os.getenv("HUBSPOT_CLIENT_ID"),
        "hs_client_secret": os.getenv("HUBSPOT_CLIENT_SECRET"),
        "encryption_key": os.getenv("ENCRYPTION_KEY"),
    }

CFG = _load_env()
supabase: Client = create_client(CFG["supabase_url"], CFG["supabase_key"])

# Token cache keyed by portal_id — valid for the duration of this script run.
# HubSpot access tokens are valid for ~30 minutes; our runs are well under that.
# We do NOT persist this cache between runs (each run starts fresh).
_TOKEN_CACHE: dict[str, str] = {}

# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------
NOISE_EXACT = {"avatar", "hide", "reply"}
TIMESTAMP_RE = re.compile(
    r'^(\d{1,4}-\d{1,2}(-\d{1,2})?'
    r'|\d+[smhdw]\s+ago'      # 1s ago, 5m ago, 2h ago, 3d ago, 1w ago
    r'|\d+mo\s+ago'           # 1mo ago, 2mo ago (months — two chars)
    r')$',
    re.IGNORECASE,
)
NUMERIC_RE = re.compile(r'^[\d,\.]+[km]?$', re.IGNORECASE)

def _is_noise(line: str) -> bool:
    s = line.strip().lower()
    if not s:
        return True
    if s in NOISE_EXACT:
        return True
    if s.startswith("view ") and "repl" in s:
        return True
    if NUMERIC_RE.match(s):
        return True
    if TIMESTAMP_RE.match(s):
        return True
    return False

def get_total_comments(raw_text: str) -> int:
    first_line = raw_text.splitlines()[0].strip().lower()
    m = re.search(r'\d+', first_line)
    if not m:
        _fail(f"First line has no count: {first_line!r}")
    return int(m.group(0))

def _skip_header(lines):
    """Return index of first line that starts a real comment block."""
    i = 1  # skip the count line
    while i < len(lines):
        s = lines[i].strip().lower()
        if s in ("", "creator videos", "back to top"):
            i += 1
            continue
        break
    return i

def extract_matched_comments(raw_text: str, keyword: str):
    """
    Split blocks by the literal line 'Reply'. Only keep blocks that contain
    the keyword. Strictly extract username + text; drop timestamps and noise.
    """
    lines = raw_text.splitlines()
    start = _skip_header(lines)
    blocks, current = [], []
    for i in range(start, len(lines)):
        stripped = lines[i].strip().lower()
        if stripped == "reply":
            # Only treat as block terminator if the previous non-blank line
            # looks like a timestamp (MM-DD, YYYY-M-D, or "Nh ago").
            # Otherwise, "Reply" is part of the comment text.
            prev_non_blank = None
            for j in range(len(current) - 1, -1, -1):
                if current[j].strip():
                    prev_non_blank = current[j].strip()
                    break
            if prev_non_blank and TIMESTAMP_RE.match(prev_non_blank):
                if current:
                    blocks.append(current)
                current = []
                continue
            # Not a delimiter — fall through to append
        current.append(lines[i])

    # Flush any remaining block (handles the case where the file ends
    # without a final "Reply" line)
    if current:
        blocks.append(current)
        current = []

    matched = []
    for block in blocks:
        joined = "\n".join(block).lower()
        if keyword.lower() not in joined:
            continue
        clean = [ln.strip() for ln in block if not _is_noise(ln)]
        if len(clean) < 2:
            continue
        username = clean[0].replace("· Creator", "").strip()
        # Strict username sanity: must not be a bare number, must be non-empty,
        # must not start with "view", must not equal keyword.
        if (not username
                or NUMERIC_RE.match(username)
                or username.lower() == keyword.lower()
                or username.lower().startswith("view ")):
            continue
        text_lines = clean[1:]
        if text_lines and TIMESTAMP_RE.match(text_lines[-1]):
            text_lines = text_lines[:-1]
        text = "\n".join(text_lines).strip()
        if not text:
            continue
        matched.append({"username": username, "text": text, "matched_keyword": keyword})
    return matched

# ---------------------------------------------------------------------------
# Supabase helpers
# ---------------------------------------------------------------------------
def find_campaign(portal_id: str, name: str):
    resp = (
        supabase.table("campaigns")
        .select("id, name, keywords, url, total_comments_count")
        .eq("portal_id", str(portal_id))
        .eq("name", name)
        .is_("deleted_at", "null")
        .execute()
    )
    if not resp.data:
        _fail(f"Campaign '{name}' not found for portal {portal_id}")
    if len(resp.data) > 1:
        _fail(
            f"Ambiguous: {len(resp.data)} campaigns named '{name}' exist for portal {portal_id}. "
            f"Cannot proceed — rename one campaign in the HubSpot UI to disambiguate."
        )
    return resp.data[0]

def external_id_for(campaign_id: str, username: str, text: str) -> str:
    return hashlib.sha256(f"{campaign_id}:{username}:{text}".encode()).hexdigest()[:32]

def get_existing_row(campaign_id: str, ext_id: str):
    resp = (
        supabase.table("comment_leads")
        .select("id, hubspot_deal_id, retry_count, error_message")
        .eq("campaign_id", campaign_id)
        .eq("external_id", ext_id)
        .maybe_single()
        .execute()
    )
    if resp is None:
        return None
    return getattr(resp, "data", None)

# ---------------------------------------------------------------------------
# HubSpot helpers
# ---------------------------------------------------------------------------
def _get_hubspot_token_uncached(portal_id: str) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    resp = (
        supabase.table("hubspot_accounts")
        .select("refresh_token")
        .eq("portal_id", str(portal_id))
        .single()
        .execute()
    )
    if not resp.data or not resp.data.get("refresh_token"):
        raise RuntimeError(f"No refresh_token for portal {portal_id}")
    raw = resp.data["refresh_token"]
    enc = raw["encrypted"] if isinstance(raw, dict) else raw
    key = hashlib.sha256(CFG["encryption_key"].encode()).digest()
    iv, tag, ct = [bytes.fromhex(x) for x in enc.split(":")]
    refresh = AESGCM(key).decrypt(iv, ct + tag, None).decode()

    with httpx.Client(timeout=30.0) as c:
        r = c.post(
            "https://api.hubapi.com/oauth/v1/token",
            data={
                "grant_type": "refresh_token",
                "client_id": CFG["hs_client_id"],
                "client_secret": CFG["hs_client_secret"],
                "refresh_token": refresh,
            },
        )
    if r.status_code == 400:
        raise RuntimeError(f"Refresh token invalid — portal {portal_id} needs reinstall: {r.text}")
    if r.status_code != 200:
        raise RuntimeError(f"Token refresh failed {r.status_code}: {r.text}")
    return r.json()["access_token"]


def get_hubspot_token(portal_id: str) -> str:
    """Return a cached token for this portal, or fetch a fresh one."""
    cached = _TOKEN_CACHE.get(str(portal_id))
    if cached:
        print(f"  {Fore.CYAN}[HubSpot] Using cached token for portal {portal_id}")
        return cached
    token = _get_hubspot_token_uncached(portal_id)
    _TOKEN_CACHE[str(portal_id)] = token
    print(f"  {Fore.GREEN}[HubSpot] Token acquired and cached for portal {portal_id}")
    return token


def create_deal_with_retry(token: str, campaign: dict, comment: dict) -> str:
    """
    Wrapper around create_deal that retries transient failures:
      - 429 (rate limit) → honor Retry-After if present, else backoff
      - 5xx (server error) → backoff
      - httpx.RequestError (network) → backoff
    Permanent errors (400, 401, 403, 404) fail immediately.

    Max 3 attempts total (1 initial + 2 retries).
    """
    import httpx as _httpx
    last_exc = None
    for attempt in range(3):
        try:
            return create_deal(token, campaign, comment)
        except RuntimeError as e:
            msg = str(e)
            last_exc = e
            # Retry only on 429 and 5xx
            if "HubSpot 429" in msg:
                # Try to extract Retry-After from the message body
                wait = 1.0 * (2 ** attempt)
                if "Retry-After" in msg:
                    m = re.search(r"Retry-After[\":\s]+([\d.]+)", msg, re.IGNORECASE)
                    if m:
                        try:
                            wait = float(m.group(1))
                        except ValueError:
                            pass
                if attempt < 2:
                    time.sleep(wait)
                    continue
                raise
            if any(f"HubSpot {code}" in msg for code in (500, 502, 503, 504)):
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt))
                    continue
                raise
            # Permanent error — do not retry
            raise
        except _httpx.RequestError as e:
            last_exc = e
            if attempt < 2:
                time.sleep(1.0 * (2 ** attempt))
                continue
            raise
    raise last_exc  # unreachable, safety net


def create_deal(token: str, campaign: dict, comment: dict) -> str:
    payload = {
        "properties": {
            "pipeline": "default",
            "dealname": f"TikTok Lead: (@{comment['username']})",
            "dealstage": "appointmentscheduled",
            "amount": "0",
            "description": (
                f"Campaign: {campaign['name']}\n"
                f"User: {comment['username']}\n"
                f"Keyword: {comment['matched_keyword']}\n"
                f"Comment: {comment['text']}\n"
                f"Video: {campaign.get('url','')}"
            ),
        }
    }
    with httpx.Client(timeout=30.0) as c:
        r = c.post(
            "https://api.hubapi.com/crm/2026-09/objects/deals",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=payload,
        )
    if r.status_code >= 400:
        raise RuntimeError(f"HubSpot {r.status_code}: {r.text[:300]}")
    return r.json()["id"]


def get_all_existing_for_campaign(campaign_id: str) -> dict:
    """
    Fetch all existing comment_leads rows for a campaign in one query.
    Returns a dict keyed by external_id → { id, hubspot_deal_id, retry_count, error_message }.

    Replaces per-comment get_existing_row() calls (607 Supabase round trips → 1 per campaign).
    """
    resp = (
        supabase.table("comment_leads")
        .select("id, external_id, hubspot_deal_id, retry_count, error_message")
        .eq("campaign_id", campaign_id)
        .execute()
    )
    if not resp.data:
        return {}
    return {row["external_id"]: row for row in resp.data}


def process_file(file_path: Path, force_bulk: bool = False, totals: dict = None):
    """Process a single .txt file: parse matches, enforce safety stop, create HubSpot deals.

    Updates the shared ``totals`` counter dict in place.
    """
    if totals is None:
        totals = {"inserted": 0, "created": 0, "retried": 0,
                  "skipped": 0, "failed": 0, "errors": 0}

    portal_id = file_path.parent.name
    name = file_path.stem
    print(f"\n{Fore.CYAN}--- {file_path.name} ---")

    try:
        campaign = find_campaign(portal_id, name)
    except SystemExit:
        # find_campaign called _fail() — treat as file-level error, don't kill the run
        print(f"  {Fore.RED}[Supabase] Campaign lookup failed — skipping file")
        totals["errors"] += 1
        return
    except Exception as e:
        print(f"  {Fore.RED}[Supabase] Campaign lookup failed: {e}")
        totals["errors"] += 1
        return

    print(f"  Campaign ID: {campaign['id']} | Keyword: {campaign['keywords']!r}")

    # --- Local: read file
    try:
        raw = file_path.read_text(encoding="utf-8")
    except Exception as e:
        print(f"  {Fore.RED}[Local] Read failed: {e}")
        totals["errors"] += 1
        return

    # --- Parse total (from line 1, not by counting blocks)
    try:
        total = get_total_comments(raw)
        print(f"  {Fore.GREEN}File total (line 1): {total}")
    except SystemExit:
        print(f"  {Fore.RED}[Local] Cannot parse total from line 1 — skipping file")
        totals["errors"] += 1
        return
    except Exception as e:
        print(f"  {Fore.RED}[Local] Cannot read total: {e}")
        totals["errors"] += 1
        return

    # --- Supabase: update total (skip if unchanged)
    if campaign.get("total_comments_count") != total:
        try:
            supabase.table("campaigns").update(
                {"total_comments_count": total}
            ).eq("id", campaign["id"]).execute()
            print(f"  {Fore.GREEN}[Supabase] total_comments_count = {total}")
        except Exception as e:
            print(f"  {Fore.RED}[Supabase] Update total failed: {e}")
            totals["errors"] += 1
            # Do not abort — comment processing can still proceed
    else:
        print(f"  {Fore.CYAN}[Supabase] total unchanged ({total}) — skipping write")

    # --- Local: parse matches
    keyword = campaign["keywords"].split(",")[0].strip()
    matches = extract_matched_comments(raw, keyword)
    print(f"  {Fore.GREEN}Matched {len(matches)} comments containing {keyword!r}")

    # --- Pre-fetch all existing rows for this campaign in ONE query
    # (was: one query per comment — the 62% bottleneck)
    try:
        existing_by_ext_id = get_all_existing_for_campaign(campaign["id"])
    except Exception as e:
        print(f"  {Fore.RED}[Supabase] Bulk lookup failed: {e}")
        totals["errors"] += 1
        return
    print(f"  {Fore.CYAN}[Supabase] Pre-loaded {len(existing_by_ext_id)} existing rows")

    # --- Safety stop: refuse to auto-process oversized batches
    if len(matches) > MAX_AUTO_DEALS_PER_FILE and not force_bulk:
        print(f"\n  {Fore.RED}⚠️  SAFETY STOP: {len(matches)} matched comments exceeds {MAX_AUTO_DEALS_PER_FILE} threshold.")
        print(f"  {Fore.YELLOW}   This file requires explicit approval. Options:")
        print(f"     - Run: python3 ingest.py --file \"{file_path}\" --force-bulk")
        print(f"     - Or reduce the scope by editing the .txt file")
        print(f"  {Fore.YELLOW}   Skipping this file.\n")
        return  # Skip this file entirely

    if not matches:
        return

    # --- HubSpot: token (fail whole file, not per-comment)
    try:
        token = get_hubspot_token(portal_id)
    except Exception as e:
        print(f"  {Fore.RED}[HubSpot] Token error — aborting file: {e}")
        totals["errors"] += 1
        return

    # --- Per-comment: state-aware insert + deal
    for m in matches:
        ext_id = external_id_for(campaign["id"], m["username"], m["text"])
        existing = existing_by_ext_id.get(ext_id)

        if existing and existing.get("hubspot_deal_id"):
            totals["skipped"] += 1
            continue

        # Either fresh insert or retry
        if existing:
            row_id = existing["id"]
            retry_n = existing.get("retry_count") or 0
            if retry_n >= 5:
                print(f"  {Fore.YELLOW}⚠ @{m['username']} hit retry cap (5) — manual attention needed")
                continue
            is_retry = True
            totals["retried"] += 1
        else:
            row = {
                "campaign_id": campaign["id"],
                "external_id": ext_id,
                "tiktok_username": m["username"],
                "comment_text": m["text"],
                "matched_keyword": m["matched_keyword"],
                "processed_at": datetime.now(timezone.utc).isoformat(),
            }
            try:
                resp = supabase.table("comment_leads").insert(row).execute()
                row_id = resp.data[0]["id"]
                totals["inserted"] += 1
                is_retry = False
            except Exception as e:
                print(f"  {Fore.RED}[Supabase] Insert @{m['username']}: {e}")
                totals["errors"] += 1
                continue

        # Deal — rate limit here so we only sleep when we're about to make
        # an actual HubSpot API call (not on skipped comments)
        try:
            time.sleep(HUBSPOT_DEAL_DELAY_SECONDS)
            deal_id = create_deal_with_retry(token, campaign, m)
            update_payload = {"hubspot_deal_id": deal_id, "error_message": None}
            if is_retry:
                update_payload["retry_count"] = (existing.get("retry_count") or 0) + 1
            supabase.table("comment_leads").update(update_payload).eq("id", row_id).execute()
            totals["created"] += 1
            print(f"    {Fore.GREEN}✓ Deal {deal_id} @{m['username']}")
        except Exception as e:
            new_retry = ((existing or {}).get("retry_count") or 0) + 1
            supabase.table("comment_leads").update({
                "error_message": str(e)[:255],
                "retry_count": new_retry,
            }).eq("id", row_id).execute()
            totals["failed"] += 1
            print(f"    {Fore.RED}✗ Deal failed @{m['username']}: {e}")


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------
def mode_check(files):
    print(f"{Fore.CYAN}=== CHECK MODE (read-only) ===")
    total_missing = 0
    for f in files:
        portal_id = f.parent.name
        name = f.stem
        try:
            campaign = find_campaign(portal_id, name)
        except SystemExit:
            print(f"\n  {f.name}")
            print(f"    {Fore.RED}Campaign not found — skipping")
            total_missing += 1
            continue

        # Server-side counts — no row fetching
        try:
            total_resp = (
                supabase.table("comment_leads")
                .select("id", count="exact", head=True)
                .eq("campaign_id", campaign["id"])
                .execute()
            )
            total_rows = total_resp.count or 0

            with_resp = (
                supabase.table("comment_leads")
                .select("id", count="exact", head=True)
                .eq("campaign_id", campaign["id"])
                .not_.is_("hubspot_deal_id", "null")
                .execute()
            )
            with_deal = with_resp.count or 0

            without = total_rows - with_deal
            total_missing += without

            print(f"\n  {f.name}")
            print(f"    campaign.total_comments_count: {campaign.get('total_comments_count')}")
            print(f"    comment_leads rows:            {total_rows}")
            print(f"    with hubspot_deal_id:          {with_deal}")
            print(f"    without hubspot_deal_id:       {without}")
            if without == 0:
                print(f"    {Fore.GREEN}✅ Consistent")
            else:
                print(f"    {Fore.YELLOW}⚠ Drift — run without --check to retry")
        except Exception as e:
            print(f"\n  {f.name}")
            print(f"    {Fore.RED}[Supabase] Count failed: {e}")
            total_missing += 1

    if total_missing > 0:
        sys.exit(1)

def mode_dry_run(files):
    print(f"{Fore.CYAN}=== DRY RUN (no writes) ===")
    for f in files:
        portal_id = f.parent.name
        name = f.stem
        campaign = find_campaign(portal_id, name)
        raw = f.read_text(encoding="utf-8")
        total = get_total_comments(raw)
        keyword = campaign["keywords"].split(",")[0].strip()
        matches = extract_matched_comments(raw, keyword)
        print(f"\n  {f.name}")
        print(f"    campaign.total_comments_count: {campaign.get('total_comments_count')}")
        print(f"    file total (from line 1):      {total}")
        print(f"    keyword:                       {keyword!r}")
        print(f"    matched:                       {len(matches)}")
        for m in matches:
            print(f"      @{m['username']:<24} | {m['text'][:60]!r}")
    return

def mode_run(files, force_bulk: bool = False):
    print(f"{Fore.CYAN}=== RUN MODE ===")
    totals = {"inserted": 0, "created": 0, "retried": 0,
              "skipped": 0, "failed": 0, "errors": 0}

    for f in files:
        process_file(f, force_bulk=force_bulk, totals=totals)

    print(f"\n{Fore.CYAN}=== SUMMARY ===")
    for k, v in totals.items():
        print(f"  {k:<10} {v}")
    if totals["errors"] or totals["failed"]:
        sys.exit(1)

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    p = argparse.ArgumentParser()
    p.add_argument("--check", action="store_true", help="Read-only consistency check")
    p.add_argument("--dry-run", action="store_true", help="Parse only")
    p.add_argument("--file", help="Specific file path")
    p.add_argument("--force-bulk", action="store_true",
                   help="Override the 300-matched-comments safety limit (use with caution)")
    args = p.parse_args()

    if not CONTENT_DIR.exists():
        _fail(f"Content dir missing: {CONTENT_DIR}")

    if args.file:
        f = Path(args.file)
        if not f.is_absolute():
            f = SCRIPT_DIR / f
        if not f.exists():
            _fail(f"File not found: {f}")
        files = [f]
    else:
        files = sorted(CONTENT_DIR.rglob("*.txt"))
        if not files:
            _fail(f"No .txt files under {CONTENT_DIR}")

    if args.check:
        mode_check(files)
    elif args.dry_run:
        mode_dry_run(files)
    else:
        mode_run(files, force_bulk=args.force_bulk)

if __name__ == "__main__":
    main()
