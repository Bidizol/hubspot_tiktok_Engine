# Isolated A -> B -> C pipeline-control test

This test verifies runner sequencing, shared test paths, lock ownership, and failure
short-circuiting. It does not execute the real Stage A jobs or scrape TikTok.

## Safety model

- Isolated mode requires an existing copied SQLite database, a separate Content
  directory, a separate Stage B data directory, an explicit Python executable, and
  the checked-in no-op Stage A stub.
- The runner refuses the known production SQLite, Content, and data-root paths.
- Stage A is replaced by tests/fixtures/stage_a_safe_stub.sh; it performs no
  database, Supabase, HubSpot, or other data writes.
- Stage B receives the copied database and isolated directories and is forced to
  dry-run; it does not call the scraper or modify campaign status.
- Stage C receives the same copied database and isolated Content directory. It
  can create local test leads in that copied database.
- A non-zero exit from the stub or Stage B prevents later stages from running.
- The runner's global lock is held across all three steps.

## Prepare the test inputs on the Raspberry Pi

Use a fresh copy of the production SQLite database. Do not run the migration against
the production database:

    cd /home/pi/hubspot_tiktok_pipeline_runner_test

    TEST_DB="/tmp/tiktok_metrics_pipeline_control_test.db"
    TEST_CONTENT="/tmp/tiktok_pipeline_control_Content"
    TEST_DATA="/tmp/tiktok_pipeline_control_data"

    sqlite3 /home/pi/hubspot_tiktok/stage_a_comment_count/tiktok_metrics.db \
      ".backup '$TEST_DB'"

    mkdir -p "$TEST_CONTENT/147632266" "$TEST_DATA"
    cp "/home/pi/hubspot_tiktok/Content/147632266/Colorless Nike.json" \
       "$TEST_CONTENT/147632266/Colorless Nike.json"

If the copied database has not yet had the Stage C schema migration applied,
run the migration against the copy only:

    /home/pi/hubspot_tiktok/venv/bin/python3 \
      stage_cd_ingest/migrate_stage_c.py --db "$TEST_DB" --apply

For a meaningful Stage C test, the copied campaign must be active, not deleted or
removed, have scrape_status=completed, and have stage_c_status unset or pending.
If using a copy that was already processed by Stage C, make another fresh copy
rather than resetting production state.

## Execute the isolated control test

    bash -n run_pipeline.sh
    bash run_pipeline.sh \
      --isolated-test \
      --db "$TEST_DB" \
      --content-dir "$TEST_CONTENT" \
      --data-dir "$TEST_DATA" \
      --stage-a-stub tests/fixtures/stage_a_safe_stub.sh \
      --python /home/pi/hubspot_tiktok/venv/bin/python3

Expected order in the log:

1. STAGE A STUB START
2. STAGE B START (DRY RUN; NO SCRAPING)
3. STAGE C START (COPIED DATABASE)
4. ISOLATED PIPELINE A -> B -> C CONTROL TEST COMPLETED

Stage C should report the number of matching comments and new local leads for the
copied campaign. After successful processing, Stage C marks the campaign completed;
a second full pipeline run should therefore report no eligible Stage C campaigns.
The direct Stage C idempotency check has already been verified separately by
reprocessing the same campaign ID and observing zero new inserts.

## Verify failure short-circuiting

This deliberately makes the Stage A stub fail. Stage B and Stage C must not appear
in the output. It uses the same isolated inputs and does not modify production:

    PIPELINE_TEST_STAGE_A_EXIT=7 bash run_pipeline.sh \
      --isolated-test \
      --db "$TEST_DB" \
      --content-dir "$TEST_CONTENT" \
      --data-dir "$TEST_DATA" \
      --stage-a-stub tests/fixtures/stage_a_safe_stub.sh \
      --python /home/pi/hubspot_tiktok/venv/bin/python3

The command should exit non-zero. Confirm that no STAGE B START or STAGE C START
line follows the failed stub. Then run the normal isolated test again.

## Scope

Passing this test validates the runner's isolated control flow. It does not prove
that the real Stage A Supabase synchronization is safe against a test database, nor
does it validate live TikTok scraping. Those require separate, specifically
controlled tests before production activation.
