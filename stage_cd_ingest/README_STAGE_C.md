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
venv/bin/python3 stage_cd_ingest/migrate_stage_c.py --db "$TEST_DB"

# 2. Apply the additive migration to the COPY only.
venv/bin/python3 stage_cd_ingest/migrate_stage_c.py --db "$TEST_DB" --apply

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

## Not yet integrated

Do not add Stage C to run_pipeline.sh, change cron, synchronize leads to
Supabase, or create HubSpot deals until this isolated local test passes.
