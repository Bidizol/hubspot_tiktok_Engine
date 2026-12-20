# HubSpot TikTok Engine

Production backend for the HubSpot TikTok Comment Monitor.

## Production architecture

The repository has one implementation of each processing stage:

1. **Stage A — Campaign and public-count synchronization** (`stage_a_comment_count/`)
   - Synchronizes active campaigns from Supabase into SQLite.
   - Maintains campaign metadata and authoritative campaign JSON placeholders.
   - Checks public TikTok comment counts and synchronizes count changes.
2. **Stage B — TikTok comment collection** (`stage_b_scraper/`)
   - Processes eligible active campaigns from SQLite, one campaign at a time.
   - Collects top-level comments and replies.
   - Writes authoritative campaign JSON to `Content/<portal_id>/<CampaignName>.json`.
3. **Stage C — Lead extraction and delivery** (`stage_cd_ingest/`)
   - Reads Stage B campaign JSON and filters buyer-intent keyword matches.
   - Stores deduplicated leads in SQLite.
   - Batch-syncs leads to Supabase.
   - Runs the HubSpot deal worker and reconciles verified deal outcomes back into SQLite.

## Production execution

Run the complete sequential pipeline from the repository root:

```bash
./run_pipeline.sh
```

The runner uses one global lock and executes Stage A, Stage B, Stage C, Supabase lead synchronization, HubSpot deal processing, and SQLite reconciliation in order. A Stage A failure stops downstream processing; Stage B and Stage C campaign-level failures are reported while already completed work continues through downstream stages.

## Runtime state and configuration

The Git repository contains application code only. Keep these on the runtime machine and out of Git:

- `.env` and other credentials.
- `venv/` and installed Python dependencies.
- SQLite databases and SQLite journal files.
- `Content/` campaign JSON data.
- Logs, lock files, caches, and generated scraper artifacts.

The Raspberry Pi production checkout is `/home/pi/hubspot_tiktok`. GitHub `main` is the canonical source for application code. The Pi should deploy from `main`; only runtime state and secrets remain local.

## Development safeguards

Unit tests remain inside their owning stage directories. They are source-level safeguards, not separate runtime environments. There is no Weekend runner or parallel production pipeline.
