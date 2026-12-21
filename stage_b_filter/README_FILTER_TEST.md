# Stage B Filter — Mercedes-Benz keyword test

This is a temporary, isolated experiment copied from Stage B. It is intentionally
restricted to one public TikTok video and one phrase:

- URL: https://www.tiktok.com/@mercedesbenz/video/7702012029770550560
- Keyword: `how much` (case-insensitive substring match)

## Run

From this directory, use the Stage B virtual environment:

```bash
python3 run_mercedes_keyword_test.py
```

The runner reuses the copied TikTok adapter and cursor paginator. It inspects
each fetched page immediately. Only comments containing the keyword are kept
in memory and written to `test_output/*.json`. Each match includes its page
number, comment ID, normalized fields, and original API record for comparison
against the full Stage B collection.

Nonmatching comments are not retained. They are still fetched from TikTok:
page-level filtering cannot reduce TikTok requests or bytes downloaded.

## Isolation guarantees

The entrypoint does not invoke the production runner, campaign SQLite database,
Content directory, Supabase, HubSpot, Stage A, or Stage C. It has no campaign
list and its target URL/video ID/keyword are fixed in this file.

The copied pagination and adapter modules are reused unchanged. The copied
configuration module is used only for HTTP/proxy settings and creates runtime
directories under this `stage_b_filter` directory.

Test output is local and excluded from Git.
