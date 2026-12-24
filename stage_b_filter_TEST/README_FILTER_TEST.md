# Stage B Filter — Williamlast KRM keyword test with replies

This isolated experiment targets one public TikTok video:

- Author: `williamlast_krm`
- URL: https://www.tiktok.com/@williamlast_krm/video/7721630935023635732
- Video ID: `7721630935023635732`
- Keywords: `william`, `i love`, `😁` (case-insensitive phrase substring after whitespace normalization)

## Run

From the repository root:

```bash
PYTHONPATH=stage_b_filter_TEST venv/bin/python3 stage_b_filter_TEST/run_mercedes_keyword_test.py
```

## Collection and completeness guarantees

1. Top-level pagination remains sequential and uses the existing paginator unchanged.
2. Every returned top-level comment is inspected for every configured keyword.
3. Every parent with a positive reply count is scheduled for reply collection, whether or not the parent matches a keyword.
4. Each parent’s replies are paginated sequentially. Two reply workers may run concurrently.
5. At most four reply futures are outstanding. When this cap is reached, top-level processing waits for completed work before scheduling more. No parent task is dropped.
6. Reply pages and records are inspected independently for all configured keywords.
7. Cursor checks, page limits, retries, timeouts, and terminal-page safeguards are unchanged.
8. A run is marked incomplete (exit status 2) if top-level pagination is incomplete or any reply collection fails.

## Processing changes under test

- Top-level nonmatching comments are not fully normalized. Their raw comment ID and reply count are read only to ensure that replies are still scheduled for every eligible parent.
- Full normalization is performed for matching top-level comments and matching replies only.
- The original raw record is not stored a second time. The normalized record retains the adapter’s sanitized `source_payload`.
- Per-page match counts are updated as matches are found instead of rescanning all accumulated matches after each page.
- The bounded future set limits queued task metadata. Backpressure may reduce overlap, but does not sacrifice completeness.

## Comparison rule

This folder is an experimental copy. The original `stage_b_filter` folder is retained as the baseline. Both runners use the same video, keywords, pagination limits, reply coverage, and two reply workers. Compare output sets and pagination/reply metrics before drawing conclusions about compute savings.

## Output

Results are written under `stage_b_filter_TEST/test_output/`. Only matching comments are retained. Each result records top-level pagination metrics, reply parents scheduled, reply pages and records received, matching counts, and errors.
