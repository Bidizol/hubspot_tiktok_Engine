# Stage B Filter & Ignore List — isolated experiment

This directory is a standalone experiment for the William Last KRM TikTok
video. It does not import or call the production pipeline, production SQLite,
Supabase, HubSpot, Stage A or Stage C. Its isolated Ignore List uses a separate
SQLite database under this directory's test_output folder.

## Campaign test target

- Campaign: William Last KRM
- Video: https://www.tiktok.com/@williamlast_krm/video/7721630935023635732
- Search terms: `William`, `bye`, `😂`, `i love`

The matcher accepts single words, multi-word phrases, and full sentences.
It uses Unicode NFKC normalization, case-insensitive literal substring
matching, and whitespace normalization. Punctuation and emoji are treated
literally; keywords are not regular expressions. For example, `i love`
matches that phrase wherever it appears in a comment.

## Two-run experiment

Run the same command twice from this directory:

```bash
python3 run_mercedes_keyword_test.py
```

1. **First run:** no William Last KRM Ignore List exists yet. The scraper
   collects top-level comments and replies, retains matching records, writes
   the matched-only JSON, and creates
   `test_output/ignore_list.sqlite3` database.
2. **Second run:** it loads the saved matching comment IDs. After collection,
   matching records whose IDs were saved by the first completed run are
   excluded from the second run's output. Newly discovered matching IDs are
   added to the Ignore List.

The William Last KRM Ignore List is stored in SQLite at
`test_output/ignore_list.sqlite3`. Its primary key scopes each comment ID to
the exact video ID and ordered keyword list. It stores IDs and timestamps only;
it does not store non-matching comment text or archive comment records.

On first use, the store validates and imports the previous JSON Ignore List
into the matching SQLite scope in a single transaction. The original JSON file
is retained as a migration backup and is not deleted or modified. If that file
is malformed or belongs to another video/keyword scope, the runner stops rather
than silently starting with an empty Ignore List. Once imported, SQLite is the
source of truth; later runs do not re-import the backup.

## Reply pagination correction

The reply collector does not treat `has_more=False` as terminal when the
same response contains reply records or when the highest reported reply total
is still beyond the current cursor. It continues only when TikTok supplies a
valid advancing cursor. If the cursor is missing, invalid, repeated, or
regresses, that parent is marked failed rather than silently accepting a
partial reply collection.

An empty page with `has_more=False` is terminal only when the highest valid
reported reply total observed so far is not beyond the current cursor. Reply
totals are treated as supporting evidence, not as a guarantee that TikTok's
count is exact.

Regression coverage is in `tests/test_reply_pagination.py`. The tests use
local fake API responses and do not contact TikTok.

## Top-level completion verification

The top-level paginator now retains the highest valid `reported_total` observed
during the entire run. A later response reporting a smaller total cannot erase
earlier evidence that more offsets remain. Pagination continues until the
current cursor has reached or passed that high-water total, unless the API
continues to explicitly report `has_more=true` or the page itself contains
records. Stable terminal-page confirmation still applies after those signals
no longer indicate more data.

Regression coverage is in `tests/test_top_level_completion.py`. Its fake API
responses reproduce a total that drops from 120 to 100 while the cursor is 100;
the test verifies that the paginator continues rather than marking the scan
complete at that point.

## Reply API application-level retries

The reply endpoint now retries TikTok application-level failures (a successful
HTTP response whose JSON `status_code` is non-zero). Retries use the adapter's
configured bounded attempt count (default: six), exponential backoff with
jitter, and the shared per-video retry budget when one is supplied. If the
attempt limit or shared retry budget is exhausted, the reply page returns an
explicit retry-exhausted error; the parent reply collection fails and the
campaign cannot be marked complete.

Transport-level retries for retryable HTTP/network failures remain handled by
the HTTP transport. Invalid response schemas are not retried as transient
application errors. Regression coverage is in
`tests/test_reply_api_retry.py`; tests use a fake transport and do not contact
TikTok.

## Malformed-record quarantine and completion gate

Top-level records that are not objects, do not match the recognized TikTok
comment schema, or have missing/invalid comment text are rejected by the
paginator and written to a per-run JSONL quarantine file under
`test_output/quarantine/`. The quarantine writer removes credential-like
fields before writing source data. A quarantine write failure stops pagination
with a resumable failure instead of silently discarding the record.

Reply collection applies the same basic record/schema/text checks. Malformed
reply records are included in the same run's quarantine file and counted in
the run report. Missing comment IDs are counted separately for both top-level
comments and replies; otherwise-valid matching records without IDs are retained
in the output, but cannot be added to or excluded by the persistent Ignore List.

A scan with any malformed records is not accepted as a complete collection,
even when pagination reaches a terminal page. The matched output is still
written for diagnosis, but `collection_complete` is false and the Ignore List
is not advanced. This prevents a later run from treating a data-quality
compromised scan as the baseline for already-processed comments.

Regression coverage is in `tests/test_malformed_quarantine.py`. These tests
use local fake API responses and do not contact TikTok.

## Important performance and correctness boundary

The Ignore List currently filters **after TikTok pages have been fetched**.
It does not reduce top-level or reply API requests, and it does not stop
pagination early. Therefore, a second run is not guaranteed to be faster or
finish under one minute.

Stopping pagination when an old ID appears would risk missing new comments:
this experiment has not established that TikTok's top-level and reply
pagination order is reliably chronological. Replies are also fetched for
parents that may already have matching IDs, because new replies can be added
to an existing parent.

This experiment deliberately preserves repeated matching records within a
single run. It ignores only IDs loaded from a previous completed run; it does
not deduplicate repeated IDs encountered during the current run.

The Ignore List is updated only when top-level pagination completes and every
scheduled reply collection succeeds. If collection is incomplete, the output
is still written for diagnosis, but the Ignore List is not advanced.

## Output

- Timestamped matched-only run JSON files are written under `test_output/`.
- The William Last KRM Ignore List is stored in `test_output/ignore_list.sqlite3`.
- Run JSON includes loaded ID count, ignored matching-record count, newly
  retained matching-record count, and resulting Ignore List size.

To repeat the William Last KRM experiment from a clean first-run state, remove
only its SQLite scope using a deliberate database reset (keep timestamped run
outputs). Do not delete the whole database if it contains other video/keyword
scopes.

```bash
# Use a scoped SQLite reset procedure; do not delete ignore_list.sqlite3 wholesale.
```

Do not delete the Galaxy S26 Ultra Ignore List. Do not run this experiment
against production data or treat its output as production leads.


## Reply count and reported-total diagnostics

For each parent comment, the runner records three independent values where
available: the parent's normalized `reply_count`, the reply endpoint's
highest valid reported `total`, and the number of reply records actually
received across all fetched pages. The run JSON includes their differences and
per-parent mismatch reasons, plus aggregate counts.

These comparisons are diagnostic only. TikTok counts can change during a
scrape or disagree with the records returned by the endpoint. A count mismatch
does not by itself mark collection incomplete or block the Ignore List update.
Pagination errors, malformed records, and failed reply jobs continue to govern
collection completeness. The diagnostics count all received reply records,
not only keyword matches.


## SQLite Ignore List storage

Persistent IDs are stored in `test_output/ignore_list.sqlite3`, not in a
rewritten JSON file. The schema uses:
- `ignore_list_scopes`: one row per video ID and exact keyword-list scope.
- `ignore_list_comment_ids`: one row per matching comment ID within that scope.

SQLite uses WAL journaling, a 10-second busy timeout, and FULL synchronous
commits. Each run reads its scoped IDs under a transaction. At the end of a
complete collection, newly discovered matching IDs are merged in one
`BEGIN IMMEDIATE` transaction. Failed/incomplete runs never merge IDs.
The primary key prevents persistent duplicate IDs, while the run output still
preserves repeated matching records received during the same run.

The first load imports the prior JSON Ignore List once, after validating its
video ID, exact keyword list, and every ID. The JSON file remains untouched as
a migration backup. A malformed legacy file causes a hard failure; the runner
does not fall back to an empty list. SQLite stores no comment text and is
scoped by both video and keyword list.

## Checkpoint and resume

The runner writes an atomic checkpoint to
`test_output/run_checkpoint_7721630935023635732.json`. It is scoped to the
fixed video ID and exact keyword list; a corrupt or wrong-scope checkpoint
causes a hard stop rather than silently starting over.

Top-level progress is saved after each fully processed API page. The
checkpoint contains the next cursor, cursor history, pagination counters,
reported-total high-water mark, matched top-level records, and reply-parent
jobs discovered so far. The paginator restores these values on restart, so
already checkpointed pages are not fetched again.

Reply collection starts only after top-level pagination completes. Each
completed parent-reply result is saved before moving on. On restart, completed
reply jobs are reused and failed jobs are retried. If top-level pagination is
incomplete, reply jobs remain queued until a later resume completes that scan.

Checkpoint writes use a temporary file, file and directory fsync, and atomic
replacement. The checkpoint file is owner-readable/writable only. A process
crash during an in-flight page or parent-reply request may cause that unit of
work to be fetched again; only completed page boundaries and completed parent
jobs are treated as durable.

Before the Ignore List transaction, the runner writes a `finalizing` checkpoint
containing the new IDs and the completed output path. If the process stops
between the output write and the Ignore List commit, the next invocation
finishes that commit without scraping again. The checkpoint is removed only
after the Ignore List transaction succeeds for a fully complete collection. Incomplete
runs keep the checkpoint and do not advance the Ignore List. Do not delete the
checkpoint while a run is active. To deliberately discard saved progress,
stop the runner, verify no process is running, then remove only the
checkpoint file; the Ignore List database and timestamped output files are
separate.

Regression coverage is in `tests/test_run_checkpoint.py` and the paginator
resume test in `tests/test_top_level_completion.py`. These tests use local
temporary files and fake API responses; they do not contact TikTok.

## Bounded reply queue and total run time

Resource limits for this isolated runner are explicit:
- At most 10,000 reply-parent jobs are retained in one checkpoint. This is
  bounded by the top-level paginator's 10,000-comment ceiling; the callback
  also has a hard guard that stops rather than silently dropping a parent.
- At most two reply workers run concurrently. The runner submits a new parent
  only when a worker slot is available; it does not create a Future for every
  queued parent up front.
- One parent is limited to 500 reply pages.
- One invocation has a 3,600-second total execution budget. Top-level
  pagination retains its shorter 900-second elapsed limit, and reply workers
  check the shared invocation deadline before starting each additional page.

When the time budget expires, completed reply results are checkpointed and
unscheduled parent jobs remain in the checkpoint for a later invocation.
Timed-out or unfinished parents are not treated as complete. The run report
records them as incomplete, and the Ignore List is not advanced.

The time limit is cooperative, not a hard process kill: an HTTP request already
in progress may finish after the deadline, bounded by the configured HTTP
request timeout. The runner drains only the at-most-two active workers before
exiting, so it does not abandon writes to the checkpoint.

Regression coverage for deadline deferral and the configured bounds is in
`tests/test_reply_pagination.py`. Tests use fake responses and do not contact
TikTok.

## Per-video run lock

Before reading the persistent Ignore List or starting any TikTok requests, the
runner creates an exclusive lock file at
`test_output/run_7721630935023635732.lock`. The operating-system
`O_EXCL` create operation ensures that two instances targeting this video
cannot both enter the collection workflow. A second instance exits with code
3 and logs the lock owner's PID, hostname, start time and run ID.

The lock is removed in a `finally` block only when its stored run ID still
matches the current process. Lock metadata is written with owner-only file
permissions. An existing lock is never automatically treated as stale or
overwritten: after a crash or forced termination, first verify that the
recorded process is no longer running, then manually remove the lock file.
This conservative recovery avoids allowing a second scraper to overlap a
still-running first process. The lock protects this fixed video's runner and
its Ignore List; it is not a distributed lock across separate machines or
different filesystems.

Regression coverage is in `tests/test_video_run_lock.py`; tests use temporary
local files and do not contact TikTok.


## Regression test suite

Priority 10 adds cross-component tests in
`tests/test_pipeline_regressions.py`. These verify that a top-level resource
limit, unfinished reply work, malformed data, or any other incomplete
collection prevents Ignore List finalization. They also exercise recovery from
a valid finalizing checkpoint and verify that an invalid finalizing checkpoint
cannot advance the Ignore List.

The reply pagination tests additionally cover the hard reply-parent queue
capacity boundary. The suite now covers:

- Reply pagination terminal conditions and invalid cursor handling.
- Top-level reported-total high-water behavior and checkpoint resume.
- Malformed-record quarantine, credential scrubbing, and completion gating.
- Reply API application-level retry limits and shared retry-budget exhaustion.
- Reply-count mismatch diagnostics.
- Exclusive per-video run locking and safe lock ownership.
- SQLite Ignore List migration, scope isolation, and atomic/idempotent merges.
- Checkpoint validation, atomic persistence, and finalization recovery.
- Reply queue capacity, run-deadline deferral, and cross-component completion
  rules.

Run the local regression suite from this directory with:

```bash
python3 -m pytest -q tests/
```

The tests are designed to use local fixtures, temporary files, and fake
transports. They must not make live TikTok requests or access production
Supabase, HubSpot, Stage A, Stage C, or production databases. Test execution is
intentionally deferred until the planned implementation priorities are
complete.
