# Stage B Filter — Mercedes-Benz keyword test

This temporary, isolated experiment is restricted to one public TikTok video and a configured keyword list:

- URL: https://www.tiktok.com/@mercedesbenz/video/7702012029770550560
- Keywords: `how much` (case-insensitive phrase substring; repeated whitespace is normalized)

## Run

From this directory, use the Stage B virtual environment:

```bash
python3 run_mercedes_keyword_test.py
```

The runner reuses the copied TikTok adapter and cursor paginator. It examines each comment as its fetched page is processed. Only comments matching at least one configured phrase are retained in memory and written to `test_output/*.json`. Each match includes its page number, matched keyword, comment ID, normalized fields, and original API record for comparison against the full Stage B collection.

A page with zero matches does not stop pagination. The callback reports each valid API record as processed, independently of whether it was retained, so the paginator's no-progress safeguards are not confused by keyword filtering.

Nonmatching comments are not retained in the output. They are still fetched from TikTok: page-level filtering cannot reduce TikTok requests or bytes downloaded because TikTok returns the page before local text matching occurs.

## Isolation guarantees

The entrypoint does not invoke the production runner, campaign SQLite database, Content directory, Supabase, HubSpot, Stage A, or Stage C. It has no campaign list; the target URL/video ID and keyword list are fixed in `run_mercedes_keyword_test.py`.

The copied pagination and adapter modules are reused unchanged. The copied configuration module is used only for HTTP/proxy settings and creates runtime directories under this `stage_b_filter` directory.

Test output is local and excluded from Git.
