# Stage C — local lead identification

Stage C is SQLite-only. It reads the JSON written by Stage B and records
keyword-matching comments in the local SQLite comment_leads table.
It does not call Supabase or HubSpot and does not modify the public TikTok
comment count.

## Required input

For each eligible campaign:

- campaigns_sync.status = 'active'
- deleted_at IS NULL
- removed_at IS NULL
- scrape_status = 'completed'
- Stage B JSON at Content/<portal_id>/<campaign_name>.json
- JSON _campaign identity must match the SQLite campaign ID, portal ID and name.

All configured comma/newline-separated keywords are matched case-insensitively
using whole-word or whole-phrase boundaries. A keyword such as `how` does
not match inside `show` or `somehow`. Whitespace inside a configured phrase
may span spaces, tabs, or newlines.

A comment matching more than one keyword creates one lead row containing all
matched keywords.

The campaign field `new_leads_count` is the cumulative number of unique local
lead rows for that campaign. The Stage C run output field `new_local_leads`
is the number inserted during that specific run; it becomes zero on an
idempotent rerun.

## Safe test on Raspberry Pi

Run this against a copied SQLite database. The JSON is read-only.

~~~bash
cd /home/pi/hubspot_tiktok

TEST_DB="/tmp/tiktok_metrics_stage_c_test.db"
cp stage_a_comment_count/tiktok_metrics.db "$TEST_DB"

# 1. Review the migration plan (read-only).
venv/bin/python3 stage_cd_ingest/stage_a_comment_count/migrate_sqlite.py --db "$TEST_DB"

# 2. Apply the additive migration to the COPY only.
venv/bin/python3 stage_cd_ingest/stage_a_comment_count/migrate_sqlite.py --db "$TEST_DB" --apply

# 3. Preview Colorless Nike matching. No database writes.
venv/bin/python3 stage_cd_ingest/stage_c.py \
  --db "$TEST_DB" \
  --content-dir "$PWD/Content" \
  --campaign-id fec3149a-be5c-43ff-b4dd-23eda1129f02 \
  --dry-run

# 4. Process Colorless Nike into the COPY of SQLite.
venv/bin/python3 stage_cd_ingest/stage_c.py \
  --db "$TEST_DB" \
  --content-dir "$PWD/Content" \
  --campaign-id fec3149a-be5c-43ff-b4dd-23eda1129f02
~~~

## Verify local results

~~~bash
sqlite3 "$TEST_DB" <<'SQL'
.headers on
.mode column

SELECT campaign_id, name, status, scrape_status, stage_c_status,
       matching_comments_count, new_leads_count, stage_c_error
FROM campaigns_sync
WHERE campaign_id = 'fec3149a-be5c-43ff-b4dd-23eda1129f02';

SELECT external_id, tiktok_comment_id, tiktok_username,
       matched_keyword, sync_status, deal_status
FROM comment_leads
WHERE campaign_id = 'fec3149a-be5c-43ff-b4dd-23eda1129f02'
ORDER BY tiktok_username, external_id;

SELECT sync_status, deal_status, COUNT(*) AS leads
FROM comment_leads
WHERE campaign_id = 'fec3149a-be5c-43ff-b4dd-23eda1129f02'
GROUP BY sync_status, deal_status;
SQL
~~~

Run the Stage C command a second time with the same campaign ID. The number of
local lead rows must remain unchanged and new_local_leads must be zero.

## Identity compatibility

The current Supabase schema has both unique constraints:

- (campaign_id, external_id)
- (campaign_id, tiktok_username, comment_text)

The local external_id is therefore derived from the same campaign/username/
comment-text identity used by the existing ingestion implementation. The
original TikTok comment ID is retained separately in tiktok_comment_id.
This preserves compatibility with existing Supabase data and avoids silently
removing or weakening a live uniqueness constraint. Identical comments by the
same username in the same campaign remain one lead under the existing schema.

## Separate Supabase lead synchronization

`sync_leads_to_supabase.py` is a separate process. It does not run from
Stage C and is not wired into the pipeline or cron.

Safety and behavior:

- Preview is the default. It reads the active campaign IDs from Supabase and
  counts eligible local pending leads, but does not insert or update records.
- Only leads whose local campaign is active, not deleted or removed, and whose
  Supabase campaign is currently active and not deleted are eligible.
- Writes are grouped by campaign and sent in batches of at most 100.
- The remote upsert targets `(campaign_id, external_id)` and ignores conflicts.
  It does not update existing remote rows or their `deal_status`,
  `hubspot_deal_id`, or `processed_at`.
- After each batch, the script reads the remote rows back. SQLite is marked
  `synced` only for rows whose remote ID was verified.
- Failed or unverified rows remain pending, record an error, and receive a
  bounded retry time. No API credentials are printed.
- The script uses the same global `pipeline.lock` when applying, unless the
  caller explicitly sets `PIPELINE_LOCK_HELD=1` because it already owns it.

Run the tests from the repository root:

```bash
venv/bin/python3 -m unittest stage_cd_ingest.tests.test_sync_leads_to_supabase -v
```

Preview against a copied SQLite database:

```bash
cd /home/pi/hubspot_tiktok
venv/bin/python3 stage_cd_ingest/sync_leads_to_supabase.py \
  --db /tmp/tiktok_metrics_stage_c_test.db
```

Only after reviewing the preview, explicitly apply against that test copy:

```bash
venv/bin/python3 stage_cd_ingest/sync_leads_to_supabase.py \
  --db /tmp/tiktok_metrics_stage_c_test.db --apply
```

Do not run `--apply` against the production SQLite database until the isolated
test has passed and production synchronization is explicitly authorized. The
Supabase target is controlled by `SUPABASE_URL` and `SUPABASE_KEY`; verify
that these point to a dedicated test project before applying the test.

## Sequential pipeline integration

The `stage-c-pipeline-integration` branch updates `run_pipeline.sh` so a full
run executes Stage A, then Stage B, then Stage C while retaining the same
global `pipeline.lock`. Stage C receives `PIPELINE_LOCK_HELD=1` and therefore
does not attempt to acquire a second lock. The existing `--stage-b-only` test
mode intentionally skips Stage C.

Stage C only processes campaigns that are active, not deleted or removed,
whose Stage B scrape status is `completed`, and whose Stage C status is
`pending` or `failed`. It reads the canonical JSON written by Stage B. If
Stage B exits unsuccessfully, the strict pipeline stops and does not start
Stage C; this prevents downstream processing after a failed scraping stage.

Before enabling the integrated runner on the production SQLite database, the
additive Stage C migration must be applied once. First test it on a copied
database using the instructions above. The migration creates a safety backup
and adds local Stage C columns and the `comment_leads` table; it does not alter
Supabase or HubSpot. Do not apply it to the production SQLite database until
the copied-database test and schema review are complete and production
migration is explicitly approved.

The Supabase lead-sync script and HubSpot Deal Worker remain separate
processes. Neither is added to `run_pipeline.sh` or cron by this integration.


## Isolated HubSpot deal worker (not activated)

`hubspot_deal_worker.py` is a separate process that claims Supabase leads and
creates or recovers their HubSpot deals. It does not call Stage A, Stage B, or
the local SQLite database. It is not connected to `run_pipeline.sh` or cron.

### Safety contract

- Preview is the default. Without `--apply`, it only reads active campaigns
  and eligible queue rows. It does not claim leads, refresh OAuth tokens, or
  contact HubSpot.
- `--apply` is required for queue claims, OAuth refreshes, and deal creation.
  Do not use it until the Supabase RPC SQL has been reviewed and applied and
  the user has explicitly authorized a controlled deal-creation test.
- The default batch is 25 leads; an explicit `--limit` can raise it, but never above 300 leads per run.
- Queue claims are atomic, use `FOR UPDATE SKIP LOCKED`, and carry a lease
  and per-lead claim token. The worker claims one lead only when ready to
  process it; expired claims can be recovered after a crash. Completion and
  failure are fenced by both claim token and unexpired lease.
- Every HubSpot CRM request is paced at a minimum 110 ms interval, with
  stricter 220 ms spacing for searches.
- HTTP 429 responses are deferred through `next_retry_at`; the worker never
  sleeps while holding a finite lead lease. Both numeric and HTTP-date
  `Retry-After` values are supported.
- Every lead is searched in HubSpot by `tiktok_lead_external_id_unique` before
  creation. New deals populate both this CRM-enforced unique property and the
  legacy `tiktok_lead_external_id` property. HubSpot rejects duplicate unique
  values; on HTTP 409 the worker searches again and adopts the existing deal
  when visible, otherwise it schedules a bounded retry. After an uncertain
  create outcome (timeout or server error), the worker also searches again.
- A lead is marked `created` and `processed_at` is set only after a HubSpot
  deal ID is verified and the matching claim token is still valid.
- OAuth access and refresh tokens remain encrypted using the existing AES-GCM
  representation. Refresh uses a 120-second per-portal lease, fenced by token
  version, lease timestamp, and lease expiry. It uses HubSpot's date-versioned
  `/oauth/2026-03/token` endpoint and persists both tokens when HubSpot
  returns a rotated refresh token.
- The worker expects encryption key version 1. Other versions fail closed;
  no automatic key migration is attempted.
- Credentials are read from environment variables. The worker accepts
  `SUPABASE_SERVICE_ROLE_KEY` or the existing `SUPABASE_KEY` name, plus
  `HUBSPOT_CLIENT_ID`, `HUBSPOT_CLIENT_SECRET`, and `ENCRYPTION_KEY`.
  Never put the service-role key or HubSpot secrets in browser code or logs.
- The global lock defaults to this checkout's `pipeline.lock`. When testing
  from a separate worktree while the production pipeline may run, set
  `PIPELINE_LOCK_PATH=/home/pi/hubspot_tiktok/pipeline.lock`.

### Supabase SQL contract

`sql/hubspot_deal_worker_rpc.sql` defines the atomic claim, completion,
failure, and per-portal OAuth refresh-lease functions. Its original migration
has already been applied to the current Supabase project. The follow-up
`expire_aware_hubspot_deal_worker_claim` migration was also applied and
verified on 2026-12-08.

The functions use `SECURITY INVOKER`, an empty search path, and explicit
function grants restricted to `service_role`. The installed claim function
excludes campaigns whose `expire_date` has passed. Its definition and grants
were verified after the migration. This is a record of the current project
state, not an instruction to reapply the migration.

### Preserved HubSpot deal presentation

The worker preserves the existing deal title. The description uses this
field order and labels:

```text
Campaign: <campaign name>
Video: <TikTok video URL>
User: <TikTok username>
Keywords: <matched keyword(s)>
User Comment: <original comment text>
Reply back: ↗ https://www.tiktok.com/@username
```

The `tiktok_lead_external_id` property remains populated for compatibility.
The additional `tiktok_lead_external_id_unique` deal property is configured
with HubSpot uniqueness enforcement and is used for duplicate searches and
new deal creation. Neither property alters the visible title. The existing `tiktok_source_url` property is not changed
or populated by this worker because the old worker did not populate it.

The Video and Reply back lines contain full URLs as plain text. HubSpot's
standard multiline Description field is a text property; clickable rendering
must be verified in the deal UI and is not guaranteed by Markdown syntax.

### Tests

Run from the repository root:

```bash
venv/bin/python3 -m unittest -v \
  stage_cd_ingest.tests.test_hubspot_deal_worker \
  stage_cd_ingest.tests.test_stage_c \
  stage_cd_ingest.tests.test_sync_leads_to_supabase
```

These are isolated tests with mocked Supabase and HubSpot responses. They do
not create real deals or refresh real OAuth tokens.

### Current activation boundary

The 15 controlled Colorless Nike leads were successfully processed in the
live test: all 15 HubSpot deals were found, and all 15 Supabase rows have
`deal_status='created'`, a HubSpot deal ID, and `processed_at`. This proves
the controlled batch only; it does not authorize production activation.
The worker remains separate from `run_pipeline.sh` and cron. Stage A, Stage B,
and production scheduling must remain unchanged until integration is
explicitly approved.
