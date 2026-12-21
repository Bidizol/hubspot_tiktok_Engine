# Stage B Filter — Mercedes-Benz keyword test

This temporary, isolated experiment is restricted to one public TikTok video and a configured keyword list:

- URL: https://www.tiktok.com/@mercedesbenz/video/7702012029770550560
- Keywords: `how much` (case-insensitive phrase substring; repeated whitespace is normalized)

## Run

From the repository root:

```bash
PYTHONPATH=stage_b_filter venv/bin/python3 stage_b_filter/run_mercedes_keyword_test.py
```

The runner reuses the copied TikTok adapter and top-level cursor paginator. It first fetches top-level comments through `/api/comment/list/`, then performs a separate reply pass through `/api/comment/list/reply/`.

For the reply pass, it selects top-level parent comments whose reply count is positive. Each parent has an independent reply cursor, starts at cursor zero, requests replies in pages of 20 through the copied adapter, and is bounded to 100 pages per parent. Reply requests use a freshly obtained token. A failed parent reply request is recorded and does not prevent later parents from being attempted.

The same keyword filter is applied to top-level comments and replies. Only matching comments are retained in memory and written to `test_output/*.json`. Output records identify whether a match came from a top-level comment or a reply, and reply records include their parent comment ID and reply page number.

**No comment-ID deduplication is performed.** Repeated matching comment IDs are retained as received, including repetitions across pages or parent reply requests. This is intentional for this experiment.

A top-level page with zero matches does not stop pagination. The callback reports each valid API record as processed, independently of whether it was retained, so the paginator's no-progress safeguards are not confused by keyword filtering.

Nonmatching comments are not retained in the output. They are still fetched from TikTok: local filtering cannot reduce TikTok requests or bytes downloaded because TikTok returns each page before text matching occurs.

## Isolation guarantees

The entrypoint does not invoke the production runner, campaign SQLite database, Content directory, Supabase, HubSpot, Stage A, or Stage C. It has no campaign list; the target URL/video ID and keyword list are fixed in `run_mercedes_keyword_test.py`.

The copied pagination and adapter modules are used for the test. The copied configuration module is used only for HTTP/proxy settings and creates runtime directories under this `stage_b_filter` directory.

Test output is local and excluded from Git.
