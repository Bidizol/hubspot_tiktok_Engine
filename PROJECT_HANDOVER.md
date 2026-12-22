# Project Handover — HubSpot TikTok Engine

## Canonical source of truth

- GitHub `main` is the only canonical production branch.
- The production runtime is `/home/pi/hubspot_tiktok` on Raspberry Pi.
- Application code is deployed from GitHub; local differences are runtime state and secrets only.
- The production codebase has exactly three processing stages: Stage A, Stage B, and Stage C.
- `run_pipeline.sh` is the only full-pipeline entry point.
- No Weekend runner, isolated pipeline test environment, duplicate A/B runner, or parallel production branch is part of the production design.

## Architecture

1. **Stage A — `stage_a_comment_count/`**: synchronizes active campaigns from Supabase into SQLite, maintains campaign metadata and Content placeholders, checks public TikTok counts, and syncs count changes.
2. **Stage B — `stage_b_scraper/`**: reads eligible campaign identity, TikTok URL, keywords and public count from SQLite; collects top-level comments and replies; applies the shared keyword matcher; excludes previously processed TikTok IDs; and atomically writes only new matching records to `Content/<portal_id>/<CampaignName>.json`.
3. **Stage C — `stage_cd_ingest/`**: revalidates the keyword matches in campaign JSON, records local leads, and inserts their TikTok comment IDs into the SQLite Ignore List in the same transaction. It then syncs leads to Supabase, runs the HubSpot deal worker, and reconciles verified deal outcomes to SQLite.

Full execution: `./run_pipeline.sh` from the repository root. One global `pipeline.lock` serializes the full run. Stage A failure stops downstream work. Stage B and Stage C campaign-level failures are reported while completed work continues downstream.

## Local-only runtime state

The following must never be committed or removed during code deployment:

- `.env` and credentials.
- `venv/` and installed dependencies.
- SQLite database files and journal files.
- `Content/` campaign JSON.
- Logs, lock files, caches, generated scraper output, and backups.
- Temporary raw collection checkpoints under `stage_b_scraper/cache_raw_collection/`; these are scoped to campaign/video/keyword/public-count and removed after the filtered campaign JSON and campaign status are committed. Interrupted reply collection replays replies from the last durable top-level checkpoint.

`.gitignore` excludes these runtime paths. GitHub `main` is the application-code source of truth; Pi SQLite, Content, and environment configuration remain local.

## Operational constraints

- Raspberry Pi 3 Model B, Raspbian 12, Python 3.11; keep memory and CPU use conservative.
- Do not run multiple pipeline stages concurrently; retain the global lock.
- Stage B processes only active campaigns with pending/failed scrape state, one campaign at a time. Do not run it against all campaigns without checking the queue and confirming that the campaigns are intended to be processed.
- Production Stage B requires central SQLite schema v3. Review and back up the database before applying the migration.
- Stage B must not advance Ignore List IDs. Stage C owns that write, atomically with local lead insertion.
- Preserve the same-run duplicate behaviour; do not add in-run comment-ID deduplication.
- Filtering is currently post-collection. Do not claim it reduces TikTok API requests. The incremental pagination diagnostic records only aggregate order evidence after complete collection; it never enables early stopping. Require at least three consecutive successful live runs across more than one video, including substantial reply activity, and inspect every report. Any unsafe or inconclusive report blocks early stopping. Repeated clean observations are not a TikTok ordering guarantee; require a separate design review and explicit approval before changing pagination.
- Never overwrite valid campaign JSON on a failed scrape.
- Public comment counts must sync even when no leads are found.
- Keep tenant isolation through `portal_id` and campaign identity.
- Do not create HubSpot deals until the Supabase lead queue state and existing external IDs have been reconciled. The worker uses stable external IDs and recovery logic; preserve those safeguards.
- Do not reset, replace, or delete local SQLite/Content data as part of code deployment.

## Current known caveats — verify before production execution

- The repository consolidation must be deployed to `main` before the Pi is updated.
- The reconciliation script reads Supabase `comment_leads` fields including `retry_count`, `next_retry_at`, `last_error`, and `error_message`; these names were confirmed in the connected Supabase schema. It only copies a HubSpot ID to SQLite when the remote row is `created` and `processed_at` is populated.
- The current production runner invokes Supabase lead sync with `--apply` and HubSpot worker with `--apply --limit 300`. Those are write operations; a full run can create/recover HubSpot deals for eligible queued leads.
- Existing local and Supabase lead records previously showed inconsistent deal statuses and IDs. Reconcile before allowing broad deal creation.
- The current runner's CLI arguments are aligned with the checked-in scripts: lead sync accepts `--apply`; deal worker accepts `--apply` and a limit up to 300.
- No claim of end-to-end live success is valid until the Pi has deployed the canonical `main` commit and the full pipeline has completed with verified SQLite, Supabase, and HubSpot state.

## Working rules

- Make all source changes on GitHub, not by editing files on the Pi.
- Pi is for deployment, execution, and runtime/data verification.
- Give one SSH command at a time and wait for output.
- Do not perform broad tests, individual campaign tests, destructive resets, cleanup of runtime data, or external HubSpot writes without understanding their impact.
- Preserve existing architecture unless a specific defect requires a targeted change.
- Report observed facts separately from assumptions; never claim a stage succeeded without runtime evidence.
