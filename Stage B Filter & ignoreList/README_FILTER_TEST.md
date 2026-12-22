# Stage B Filter — Galaxy S26 Ultra keyword test with replies

This temporary, isolated experiment is restricted to one public TikTok video and a configured keyword list:

- URL: https://www.tiktok.com/@techlunar/video/7687260350688857377
- Keywords: \`Samsung\` (case-insensitive phrase substring; repeated whitespace is normalized)

## Run

From the repository root:

\`\`\`bash
PYTHONPATH=Stage B Filter & ignoreList venv/bin/python3 Stage B Filter & ignoreList/run_mercedes_keyword_test.py
\`\`\`

## Collection model

The test keeps top-level pagination sequential and collects replies concurrently across parent comments:

1. The top-level paginator fetches one page and processes its parent comments.
2. Each parent with a positive \`reply_count\` immediately schedules a reply job.
3. Two reply workers run at most two reply requests concurrently. The top-level paginator can continue fetching pages while reply jobs run.
4. Each worker paginates one parent's replies sequentially using that parent's independent cursor.
5. Top-level comments and replies are keyword-filtered independently.
6. Only matching records are retained. The final JSON groups records by parent event, with the parent before its matching replies.

The maximum request concurrency is therefore one top-level request plus two reply requests. The worker count is deliberately conservative for the Raspberry Pi test environment and to avoid an aggressive request burst.

## Accuracy and safety

- Replies are fetched for every top-level comment that reports a positive reply count, regardless of whether the parent itself matches a keyword. A reply can match even when its parent does not.
- A parent with a reported positive reply count but no usable comment ID is reported as a reply-collection error.
- Reply pagination is sequential per parent and checks cursor advancement. A parent is marked failed if the reply endpoint returns an error, invalid pagination metadata, a repeated/non-advancing cursor, or exceeds the 500-page safety limit.
- The overall run exits with status 2 if top-level pagination is not complete or any reply collection fails. The JSON records the errors instead of presenting a partial reply scrape as complete.
- No comment-ID deduplication is performed. Repeated matching records are retained as received.
- Keyword filtering happens locally after TikTok returns each page. It reduces retained memory/output, not the number of API records TikTok sends.
- The output contains normalized comment fields (including username, nickname, user ID, comment ID, and parent comment ID where available) plus the original API record.

## Output

The combined matched-only JSON is written to:

\`Stage B Filter & ignoreList/test_output/galaxy_s26_ultra_samsung_with_replies_<UTC timestamp>.json\`

It reports top-level pagination metrics separately from reply metrics, including scheduled parent jobs, reply pages requested, reply records received, matching replies retained, and failures.

## Isolation guarantees

The entrypoint does not invoke the production runner, campaign SQLite database, Content directory, Supabase, HubSpot, Stage A, or Stage C. It has no campaign list; the target URL/video ID and keyword list are fixed in \`run_mercedes_keyword_test.py\`.

The copied pagination, adapter, token manager, and transport modules are used for the test. The copied configuration module is used only for HTTP/proxy settings and creates runtime directories under this \`Stage B Filter & ignoreList\` directory. Test output is local and excluded from Git.
