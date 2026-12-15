# Stage B Weekend coverage test

This is a temporary, isolated Stage B test runner. It does not replace or modify
the normal Stage B implementation.

## Behaviour

- Reads active campaigns from stage_a_comment_count/tiktok_metrics.db using
  SQLite read-only mode.
- Includes only campaigns with status active, removed_at NULL, and deleted_at NULL.
- Uses the latest stored public comment count as the comparison reference.
- Runs a fresh, uncached full scrape for every active campaign on every scheduled run.
- Uses a unique temporary cache/output directory for each run, so prior
  completed cache checkpoints cannot make a later scrape appear complete.
- Runs one campaign at a time (MAX_WORKERS=1) for Raspberry Pi memory safety.
- Sets the per-campaign comment cap to at least 10,000 and up to 15% above the
  stored public count, with the existing paginator's effective 25,000-comment limit (500 batches of 50). Scrapes that reach a comment or page cap are flagged.
- Captures page-level cursor progression, records received, accepted comments,
  duplicate comments, empty pages, and pagination outcomes.
- Does not write campaign status, campaign JSON, Supabase, leads, or HubSpot.
- Retains only aggregate campaign/run metrics in reports/campaign_runs.jsonl.
- Removes per-campaign raw exports and cache files after extracting metrics.
  The complete temporary run directory is removed when the run ends.
- Acquires the global pipeline lock and Stage A lock before scraping, preventing
  overlap with the normal pipeline or direct Stage A runs.
- Uses randomized 0–120 second delay and refuses overlapping runs.
- Stops starting new scheduled runs at 2026-12-14 10:00 SAST.
- Sends a completion email after each run.
- Sends the accumulated final report at 2026-12-14 10:30 SAST.

## Coverage definition

Observed coverage = unique normalized comments collected / stored public
comment count × 100.

Deviation = stored public count - unique comments collected.
A positive deviation means fewer comments were collected than the stored
reference. A negative deviation means the scrape collected more than the
stored reference.

Stage A is intentionally paused, so the public count is a fixed/stale reference
during the weekend. The metric is an observed comparison, not proof of absolute
ground-truth completeness. TikTok counts can change during the weekend.

Cursor consistency is measured from Stage B page log events. A terminal
confirmation at the same cursor is valid; missing cursor values, regressions,
broken cursor chains, and non-advancing cursors while pagination still claims
more data are flagged.

## Controlled test before scheduling

From the repository root:

~~~bash
/home/pi/hubspot_tiktok/venv/bin/python3 -m unittest -v \
  stage_b_weekend.tests.test_weekend_runner

/home/pi/hubspot_tiktok/venv/bin/python3 \
  stage_b_weekend/run_weekend.py --dry-run

/home/pi/hubspot_tiktok/venv/bin/python3 \
  stage_b_weekend/run_weekend.py --once --no-jitter
~~~

The first --once run performs real TikTok scraping and sends a completion
email. Review its results before installing cron.

## Install the weekend schedule

Only after the controlled run succeeds:

~~~bash
bash stage_b_weekend/install_cron.sh
~~~

The installer backs up the current crontab, keeps the Stage A schedule paused,
removes previous Stage B Weekend entries, and installs the temporary schedule.

## Monday final report

The final report is scheduled for Monday 14 December 2026 at 10:30 SAST.
It waits for any in-progress pipeline lock before reading the metrics file.

## Stop the weekend test early

Remove only the Stage B Weekend cron entries:

~~~bash
crontab -l | grep -v 'stage_b_weekend/run_weekend.py' | crontab -
~~~

The existing Stage A schedule remains paused. Do not restore it until the
weekend test has ended and the user explicitly decides to resume the pipeline.
