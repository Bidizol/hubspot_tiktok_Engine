# Stage B Filter — Mercedes-Benz keyword test

This temporary, isolated experiment is restricted to one public TikTok video and a configured keyword list:

- URL: https://www.tiktok.com/@mercedesbenz/video/7702012029770550560
- Keywords: `how much` (case-insensitive phrase substring; repeated whitespace is normalized)

## Run

From the repository root:

```bash
PYTHONPATH=stage_b_filter venv/bin/python3 stage_b_filter/run_mercedes_keyword_test.py
```

The runner uses the copied TikTok adapter and top-level cursor paginator. It fetches top-level comments through TikTok's comment-list endpoint only. Reply discovery and reply requests are not part of this experiment.

Each top-level comment is checked as its page is processed. Only comments matching the configured phrase are retained in memory and written to `stage_b_filter/test_output/*.json`. Each match includes its page number, matched keyword, comment ID, normalized fields, and original API record.

A page with zero matches does not stop pagination. The callback reports each valid API record as processed, independently of whether it was retained, so the paginator's no-progress safeguards are not confused by keyword filtering.

No comment-ID deduplication is performed. Repeated matching records are retained as received.

Nonmatching comments are not retained in the output. They are still fetched from TikTok: local filtering does not reduce TikTok requests or bytes downloaded because TikTok returns each page before local text matching occurs.

## Isolation guarantees

The entrypoint does not invoke the production runner, campaign SQLite database, Content directory, Supabase, HubSpot, Stage A, or Stage C. It has no campaign list; the target URL/video ID and keyword list are fixed in `run_mercedes_keyword_test.py`.

The copied pagination and adapter modules are used for the test. The copied configuration module is used only for HTTP/proxy settings and creates runtime directories under this `stage_b_filter` directory.

Test output is local and excluded from Git.
