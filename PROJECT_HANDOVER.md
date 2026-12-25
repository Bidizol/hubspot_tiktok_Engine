# Complete Technical Handover — HubSpot TikTok Comment Monitor / Engine

**Document purpose:** authoritative continuation record for a new ChatGPT session. This is a technical handover, not an executive summary. It records the architecture, actual repository state, runtime environment, data model, current implementation, test evidence, known limitations, integration plan, safety boundaries, and the exact point at which work stopped.

**Handover date:** 2026-12-25  
**Repository:** https://github.com/Bidizol/hubspot_tiktok_Engine  
**Working branch for current Stage B TEST work:** \`stage-b-filter-optimization-test\`  
**Branch head at handover:** \`83bebfd20eca72c67e070cfe344df85745eb4d9d\` — “Fix reply pagination diagnostic logger”  
**Production branch:** \`main\`  
**Production Raspberry Pi checkout:** \`/home/pi/hubspot_tiktok\`  
**Stage B TEST checkout used in recent work:** \`~/hubspot_tiktok_stage_b_filter_ignorelist\`

---

# 1. Instructions to the next AI session

Read this document completely before proposing commands, changing code, or asking the user to repeat project details.

## 1.1 Working method

The user expects technically precise, evidence-based work. They do not want motivational language, guesses presented as facts, or generic coding advice.

Required working method:

1. Inspect the actual repository branch and source files before making claims about implementation.
2. Distinguish **verified code behaviour**, **observed runtime evidence**, **user-provided historical context**, **inference**, and **unverified hypotheses**.
3. Do not assume that an AI-generated proposal from ChatGPT, Grok, DeepSeek, or another model is correct. Analyse it independently against the source code, logs, API responses, database state, and test results.
4. Work incrementally. Give one practical SSH command at a time when the user is operating the Raspberry Pi. Wait for the output before deciding the next command.
5. Prefer exact copy-and-paste shell commands. Explain what a command reads or changes before asking the user to run it.
6. Use read-only inspection first. Do not make a code change until the user has approved the specific change.
7. Do not change the user interface or unrelated architecture.
8. Do not invent performance estimates, lead counts, API behaviour, endpoint semantics, or data relationships.
9. Do not report a test as successful merely because code compiles. State exactly what was tested and what was not.
10. Preserve the user's highest priority: **do not silently miss legitimate keyword-matching comments**. Duplicate handling and output compactness are secondary to coverage.
11. The user is not asking the AI to blindly follow instructions from another model. Independently reason through proposed solutions.
12. Keep explanations direct and complete. Avoid unnecessary repetition.

## 1.2 Permission and production safety

The following boundaries are mandatory:

- **Do not modify production Stage B** as part of the current Stage B TEST work.
- Do not replace production Stage B with Stage B TEST.
- Do not merge the TEST branch into \`main\`.
- Do not deploy code to \`/home/pi/hubspot_tiktok\` without explicit approval.
- Do not run the full production pipeline as a test.
- Do not run Supabase write operations or HubSpot deal creation during isolated integration testing.
- Do not delete, reset, replace, or clean production SQLite data, campaign JSON, lead rows, checkpoints, logs, or backups.
- Do not run broad production scraping merely to test a new component.
- Do not change the production scheduler or pipeline.
- Do not assume that a command is safe because it has “test” in its filename. Inspect its database path, output paths, environment variables, and external side effects.
- A GitHub commit to the TEST branch is not permission to deploy or merge it.

The existing production runner is capable of performing real external writes. In particular, the checked-in \`run_pipeline.sh\` invokes the Supabase lead sync with \`--apply\` and the HubSpot deal worker with \`--apply --limit 300\`. It must not be used for isolated testing.

---

# 2. Project purpose and business workflow

The project is a TikTok Comment Monitor integrated with HubSpot. A customer configures a campaign in the HubSpot UI extension. The campaign identifies a public TikTok video and a set of keywords that indicate buyer intent.

The intended processing flow is:

1. A campaign is stored and synchronized from Supabase into local SQLite.
2. Stage A checks public TikTok engagement metrics, particularly the public comment count.
3. When the public comment count increases, Stage A marks the campaign as needing comment collection.
4. Stage B fetches TikTok top-level comments and replies, applies the campaign's configured keyword filter, and stores the collected campaign data.
5. Stage C identifies buyer-intent matches and creates deduplicated local lead records.
6. A separate synchronization process sends eligible local leads to Supabase.
7. A separate HubSpot deal worker claims eligible Supabase leads, creates or recovers HubSpot deals, and records verified outcomes.
8. A reconciliation process copies verified HubSpot deal outcomes back into local SQLite.

The system is multi-tenant. Portal identity and campaign identity must remain associated with every campaign, comment, and lead. Do not use \`portal_id\` as a substitute for \`campaign_id\`.

## 2.1 The user's central collection requirement

The main technical concern is collection completeness. If a comment matches a campaign keyword, the system should not miss it because an optimisation assumed that new comments must be near the beginning of a TikTok response list.

The user is willing to tolerate duplicate records at the collection boundary if that is safer. Downstream Stage C is intended to deduplicate leads. Do not introduce a Stage B deduplication rule that could suppress distinct legitimate comments without demonstrating why it is safe.

---

# 3. Repository and branch state

Repository:

\`https://github.com/Bidizol/hubspot_tiktok_Engine\`

Branches observed:

- \`main\`: canonical production code branch.
- \`stage-b-filter-optimization-test\`: active branch for current Stage B TEST work.
- \`stage-b-filter-ignorelist\`: another development branch.
- \`stage-b-filter-test\`: another development branch.

The current branch head when this document was prepared was:

\`83bebfd20eca72c67e070cfe344df85745eb4d9d\`

Parent commit:

\`764a2f8ef5c51fd9952fe8c1c01cf87413b1b54a\`

The latest commit fixes the reply pagination diagnostic logger.

## 3.1 Important repository structure

The current repository contains these key paths:

\`\`\`text
hubspot_tiktok_Engine/
├── README.md
├── PROJECT_HANDOVER.md
├── run_pipeline.sh
├── stage_a_comment_count/
│   ├── run_stage_a.sh
│   ├── scrape_from_sync.py
│   ├── sync_campaigns.py
│   ├── sync_campaigns_active_only_v2.py
│   ├── sync_public_counts.py
│   ├── sync_campaign_content_files.py
│   ├── migrate_sqlite.py
│   └── tests/
├── stage_b_filter/
│   └── baseline/implementation files (inspect current tree)
├── stage_b_filter_TEST/
│   ├── README.md
│   ├── run_mercedes_keyword_test.py
│   ├── comment_paginator.py
│   ├── http_transport.py
│   ├── token_manager.py
│   ├── platform_adapters/
│   ├── tests/
│   └── test_output/
├── stage_b_scraper/
│   └── production Stage B implementation
├── stage_cd_ingest/
│   ├── README_STAGE_C.md
│   ├── stage_c.py
│   ├── sync_leads_to_supabase.py
│   ├── hubspot_deal_worker.py
│   ├── reconcile_deal_state_to_sqlite.py
│   ├── migrate_stage_c.py
│   ├── sql/
│   └── tests/
├── Content/                  # runtime data; not source-controlled
├── logs/                     # runtime logs; not source-controlled
├── venv/                     # runtime Python environment; not source-controlled
└── .env                      # credentials/configuration; never commit
\`\`\`

This is a structural guide, not a guarantee that every listed file exists on every branch. Always inspect the selected branch's actual tree before relying on a path.

## 3.2 Do not confuse the three Stage B implementations

There are separate code paths in the repository:

1. \`stage_b_scraper/\`: production Stage B used by the production pipeline.
2. \`stage_b_filter/\`: baseline/earlier filter implementation used in the comparison work.
3. \`stage_b_filter_TEST/\`: isolated test implementation under development.

The recent controlled experiments compare the baseline Stage B filter against the TEST implementation. The fixed-target runner \`stage_b_filter_TEST/run_mercedes_keyword_test.py\` is a standalone experiment. It is not the production campaign queue runner.

The README under \`stage_b_filter_TEST/\` also describes a versioned scraper entry point and a broader checkpoint/export framework. Do not assume every statement in that README describes the exact behaviour of \`run_mercedes_keyword_test.py\`. Inspect the actual runner and modules being executed.

## 3.3 Existing root production pipeline

The root \`run_pipeline.sh\` is a production runner. It executes, in sequence:

1. Stage A via \`stage_a_comment_count/run_stage_a.sh\`.
2. Production Stage B via \`stage_b_scraper/run_stage_b_from_sqlite.py --stage-c-after-each\`.
3. Stage C via \`stage_cd_ingest/stage_c.py\`.
4. Supabase lead synchronization with \`--apply\`.
5. HubSpot deal worker with \`--apply --limit 300\`.
6. SQLite reconciliation of verified HubSpot deal outcomes.

It uses a global \`pipeline.lock\` and sets \`PIPELINE_LOCK_HELD=1\` for child processes. Stage A failure stops downstream execution. Stage B and Stage C failures are reported while eligible completed work may continue through downstream processing. The runner writes a timestamped log under \`logs/\`.

**Never use this root runner to test Stage B TEST integration.** It does not substitute Stage B TEST for production Stage B and it includes live external write operations.

---

# 4. Runtime environment and Raspberry Pi

The development and production environment is Raspberry Pi-based.

Observed test Pi specifications:

- Hardware: Raspberry Pi 3 Model B.
- OS: Raspberry Pi OS / Raspbian 12 Bookworm.
- Architecture: \`armv7l\`, 32-bit ARM / \`armhf\`.
- Python: 3.11.2.
- Chromium: 156.0.8078.79.
- ChromeDriver: 156.
- TigerVNC display: \`:1\`, port 5901.
- Openbox: 3.6.1.
- After GUI startup, previously observed memory was approximately 921 MiB RAM, with 512 MiB swap.
- Previously observed free disk was approximately 11 GB.
- Installed test virtual environment packages included \`curl-cffi 0.17.0\` and \`selenium 4.52.0\`. System Selenium was previously 4.8.3. The active Stage A and Stage B components may use different dependencies; inspect each requirements file and venv before assuming package versions.

The user has more than five Raspberry Pi 3 Model B units. Do not assume all are configured identically.

## 4.1 Runtime paths

Production checkout:

\`/home/pi/hubspot_tiktok\`

Production Stage A SQLite database:

\`/home/pi/hubspot_tiktok/stage_a_comment_count/tiktok_metrics.db\`

Recent Stage B TEST checkout:

\`/home/pi/hubspot_tiktok_stage_b_filter_ignorelist\`

Recent Stage B TEST folder:

\`~/hubspot_tiktok_stage_b_filter_ignorelist/stage_b_filter_TEST\`

Recent comparison artifacts were stored under:

- \`comparison_logs/\`
- \`stage_b_filter_TEST/test_output/\`

Do not confuse the production checkout with the separate TEST checkout.

## 4.2 Runtime data must remain local

Never commit these to Git:

- \`.env\` or any credentials.
- Python virtual environments.
- SQLite databases or SQLite journal/WAL files.
- \`Content/\` campaign JSON.
- scraper caches, checkpoints, quarantine data, and generated outputs.
- logs, lock files, temporary files, and backups.

The repository is for source code and documentation. Runtime state and secrets remain on the machine.

## 4.3 User's preferred shell workflow

The user generally works over SSH and prefers copy-paste commands using standard shell tools, Python heredocs, and commands such as \`grep\`, \`sed\`, \`find\`, \`sqlite3\`, \`python3\`, and \`git\`.

Give one command at a time and wait for the result. Do not give a long list of commands that assumes earlier commands succeeded.

---

# 5. Stage A — public count monitoring and campaign state

## 5.1 Responsibility

Stage A synchronizes campaign configuration and monitors public TikTok engagement counts. It does not collect the full comment text history.

Important source files include:

- \`stage_a_comment_count/run_stage_a.sh\`
- \`stage_a_comment_count/sync_campaigns.py\`
- \`stage_a_comment_count/sync_campaigns_active_only_v2.py\`
- \`stage_a_comment_count/scrape_from_sync.py\`
- \`stage_a_comment_count/sync_public_counts.py\`
- \`stage_a_comment_count/sync_campaign_content_files.py\`
- \`stage_a_comment_count/migrate_sqlite.py\`

The exact orchestration and selected implementation must be verified in \`run_stage_a.sh\` before changing anything.

## 5.2 Campaign synchronization

Campaigns are synchronized from Supabase into local SQLite, particularly the \`campaigns_sync\` table. Stage A maintains campaign metadata and Content placeholders.

Campaigns are multi-tenant. The relevant identifiers include:

- \`campaign_id\`: UUID identifying the campaign.
- \`portal_id\`: HubSpot portal identifier.
- \`name\`: campaign name.
- \`url\`: public TikTok video URL.
- \`keywords\`: configured keyword text.
- \`status\`: campaign state.
- \`deleted_at\` / \`removed_at\`: lifecycle state.

Only active, non-deleted, non-removed campaigns should be eligible for normal work.

## 5.3 Public metric collection

The inspected \`scrape_from_sync.py\` uses \`curl_cffi.requests\` and requests the public TikTok video page. It extracts the hydration JSON from:

\`<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" ...>\`

It reads \`statsV2\` first and falls back to \`stats\` for:

- \`commentCount\`
- \`diggCount\`
- \`shareCount\`
- \`collectCount\`

Comment count is required for a successful observation. Likes, shares, and saves are optional. Missing optional values do not erase existing campaign totals.

The script records observations in \`metrics_v2\`.

## 5.4 Stage A comment-count trigger logic

The inspected function \`classify_comment_count_change(previous_count, current_count)\` returns the previous count, delta, and scrape status:

- If previous count is \`None\`: initialize; no Stage B work is scheduled.
- If delta is zero: \`unchanged\`.
- If delta is positive: \`pending\`.
- If delta is negative: \`not_required\`.

Only comment-count increases create Stage B work in the inspected code.

When the count increases, Stage A updates fields such as:

- \`previous_total_comments_count\`
- \`total_comments_count\`
- \`comment_count_change\`
- \`scrape_status\`
- \`scrape_error\`

The count delta is a **net public count change**. It is not a list of new comment IDs, does not reveal comment text, and does not prove how many newly created comments remain visible.

## 5.5 Why Stage A cannot directly identify new comments

Stage A obtains a public count from the video page. It does not receive a change feed containing new comment IDs or text.

For example, if the count changes from 4,510 to 4,513, Stage A knows the observed count increased by three. It does not know which three comment IDs were added, whether comments were deleted at the same time, or where any new comments appear in Stage B pagination.

Do not assume that a count delta of +3 means exactly three new comments must be collected. The value is a net change, and the collection endpoint's ordering semantics have not been proven stable.

## 5.6 Stage A database path and observed schema

Production DB path:

\`/home/pi/hubspot_tiktok/stage_a_comment_count/tiktok_metrics.db\`

Tables observed during the December 2026 investigation:

- \`campaign_changes\`
- \`campaigns_sync\`
- \`comment_leads\`
- \`content_sync_state\`
- \`content_sync_state_v2\`
- \`metrics\`
- \`metrics_v2\`
- \`sqlite_sequence\`

The \`campaigns_sync\` table includes the following fields (the precise schema should always be rechecked with \`PRAGMA table_info\` before migration or SQL writes):

\`\`\`text
campaign_id
portal_id
name
url
keywords
expire_date
status
deleted_at
created_at
updated_at
total_comments_count
synced_at
removed_at
previous_total_comments_count
comment_count_change
scrape_status
last_scraped_public_count
scrape_error
scraped_comment_count
scrape_output_file
total_likes_count
total_shared_count
total_saved_count
stage_c_status
stage_c_error
stage_c_processed_at
matching_comments_count
new_leads_count
\`\`\`

## 5.7 Observed Mercedes campaign example

A previously inspected campaign row:

- Portal ID: \`147711281\`
- Campaign ID: \`d9bcf9d8-4575-4cc6-b70f-855c518b8504\`
- URL: \`https://www.tiktok.com/@mercedesbenz/video/7702012029770550560\`
- Public count changed: 4,510 → 4,513 (+3)
- \`scrape_status=completed\`
- \`last_scraped_public_count=4513\`
- \`scraped_comment_count=3766\`
- \`stage_c_status=completed\`
- \`matching_comments_count=60\`
- \`new_leads_count=54\`
- \`stage_c_processed_at=2026-12-21T12:48:56.761406+00:00\`

Interpretation caution:

- \`scraped_comment_count=3766\` is a count associated with the completed Stage B scrape. It is not necessarily the current number of retrievable comments, the number of new comments, or the number of comments added since the prior run.
- Do not subtract 3,766 from the public count or infer that 747 comments are new or missing.
- The public count and collected comment count are different measurements and may have different inclusion rules.
- Whether TikTok's public count includes replies in the same way as the comment-list endpoint is not established by this project evidence.

---

# 6. Stage B — comment collection and keyword filtering

## 6.1 Responsibility

Stage B is responsible for retrieving TikTok comments and replies and identifying configured keyword matches. The production Stage B and Stage B TEST are separate implementations.

The current development focus is the isolated TEST implementation in \`stage_b_filter_TEST/\`.

The user's principal concern is whether the collector can retrieve every matching comment despite TikTok pagination behaviour.

## 6.2 TikTok endpoints observed in this project

Top-level comments are retrieved using:

\`/api/comment/list/\`

Replies are retrieved using:

\`/api/comment/list/reply/\`

Observed request fields include:

- \`aid=1988\`
- \`item_id\` / \`aweme_id\`
- \`comment_id\` for the parent reply request
- \`count\`
- \`cursor\`
- \`msToken\`

The HTTP transport in the Stage B TEST implementation uses Python's \`urllib.request.Request\` through its transport layer. The TikTok adapter owns the endpoint and response-specific details.

The current project relies on TikTok's internal web endpoints. These are not a stable, documented public API contract. TikTok can change their behaviour or response schema without notice.

## 6.3 Pagination model

The tested implementation uses the cursor returned by TikTok rather than manually assuming that the next cursor must equal the current cursor plus a fixed amount.

Historical request sizes observed in the code and experiments:

- Top-level request count: 50.
- Reply request count: 20.

The top-level paginator is sequential. Independent reply-parent crawls are allowed to overlap using a bounded worker pool.

A returned cursor that increases by 50 or 20 is not, by itself, proof of the endpoint's internal cursor semantics. Do not claim that it is definitely a conventional offset or a stable keyset cursor without controlled evidence.

## 6.4 Keyword matching in the fixed-target test runner

The current fixed-target test runner has these constants:

- Video URL: \`https://www.tiktok.com/@williamlast_krm/video/7721630935023635732\`
- Video ID: \`7721630935023635732\`
- Author: \`williamlast_krm\`
- Keywords: \`william\`, \`i love\`, \`😁\`

Its matching function:

1. Normalizes whitespace in the comment text.
2. Uses \`casefold()\` for case-insensitive comparison.
3. Checks whether each configured phrase is a substring of the normalized comment text.

This is not the same matching policy as Stage C. Stage C uses whole-word / whole-phrase boundaries. Do not assume the two matchers are interchangeable. The integration contract must decide which component owns the final buyer-intent matching rule.

## 6.5 Top-level and reply collection behaviour

In the inspected \`run_mercedes_keyword_test.py\`:

- Top-level pagination remains sequential.
- A top-level parent is considered for reply collection when its reported \`reply_count\` is a positive integer.
- Reply collection is scheduled even if the parent comment itself does not match a keyword.
- Replies are filtered independently.
- A parent without a usable comment ID but with a positive reply count is recorded as a reply collection error.
- Reply requests for a parent are sequential.
- Two reply workers may operate concurrently.
- Outstanding reply jobs are bounded; top-level processing pauses when the queue reaches the pending-future limit.
- A duplicate parent job is suppressed while in flight or after a successful crawl.
- A failed parent crawl can be retried if the same parent is encountered again.
- Final reply results are aggregated by parent so a later successful retry is not hidden by an earlier failed attempt.
- Output is grouped in parent event order, with the parent before its replies.
- **Comment-ID deduplication is explicitly disabled in the fixed-target test runner.**
- Only matching comments are retained in that runner's output structure.

## 6.6 Reply pagination safeguards added during Phases 1–4

The TEST branch contains the following hardening work:

- Strict parsing of reply \`has_more\` values.
- Reply-parent job de-duplication for in-flight/successful parent crawls.
- Retry eligibility after a failed parent crawl.
- Final per-parent reply-result aggregation.
- Removal of an obsolete reply-parent counter.
- Reply cursor validation: cursor must be an advancing integer or digit string and must remain within the supported upper bound.
- Repeated cursor detection.
- A maximum reply-page bound per parent.
- Unit tests for cursor parsing and pagination metadata.
- Diagnostic logging of reply page boundaries and repeated IDs.

The latest diagnostic logger records:

- parent comment ID
- reply page number
- requested cursor
- returned cursor
- records received
- first comment ID
- last comment ID
- IDs repeated from earlier pages, with their previous page number

Diagnostics are observational. They do not change pagination, matching, or retention behaviour.

## 6.7 Important reply diagnostic finding

In the latest successful diagnostic run, 94 reply pages were requested across 69 unique parents.

There were 110 cross-page repeated-ID events. One parent accounted for 94 of those events and returned 311 records over 16 pages. The cursor advanced through the sequence 0 → 20 → 40 and so on, ending at 311.

There were no same-page repeats in that diagnostic run.

This proves that the reply endpoint can return comment IDs already seen on earlier pages during a single parent crawl. It does **not** prove why the overlap occurs, and it does not prove that top-level pagination has identical behaviour.

The diagnostic result must not be converted into a general duplicate-rate claim for every video or endpoint.

## 6.8 Stage B TEST runner limits and output

The fixed-target runner configures:

- \`max_batches=500\`
- \`max_comments=100000\`
- \`max_consecutive_empty=12\`
- \`stalled_timeout_seconds=600\`
- \`elapsed_timeout_seconds=900\`
- \`REPLY_WORKERS=2\`
- \`MAX_PENDING_REPLY_FUTURES=4\`
- \`MAX_REPLY_PAGES_PER_PARENT=500\`

It writes a timestamped JSON file under:

\`stage_b_filter_TEST/test_output/\`

The JSON includes run metadata, page summaries, reply collection metadata, errors, and the matching comments.

The fixed-target test JSON is **not yet the canonical Stage C campaign JSON contract**. It contains test-specific metadata and each retained comment is represented as a wrapper containing a \`normalized\` comment object. Stage C currently expects a campaign JSON object with \`_campaign\` metadata and a \`comments\` array whose comment fields are directly available to Stage C. An explicit conversion/adapter is therefore required before Stage B TEST output can be passed into Stage C. Do not simply point Stage C at the fixed-target test JSON and assume it is compatible.

---

# 7. Stage B TEST development phases and commit history

The isolated Stage B TEST work was deliberately kept separate from production. Phases 1–4 were completed as standalone hardening and verification work. Phase 5 replacement approval remains pending.

Commits recorded on \`stage-b-filter-optimization-test\`:

| Commit | Change |
|---|---|
| \`0516418\` | Strict reply \`has_more\` parsing |
| \`c4234d6\` | Add tests |
| \`7ffcb17\` | Fix test import path |
| \`00fff7e\` | Suppress duplicate reply-parent jobs |
| \`ec558db\` | Retry failed parent crawls |
| \`895cabf\` | Final reply-result aggregation |
| \`9736b4d\` | Remove obsolete reply-parent counter |
| \`a576b0f\` | Bound reply cursor range |
| \`c296d16\` | Add cursor validation tests |
| \`8e60a28\` | Use standard-library unittest |
| \`764a2f8ef5c51fd9952fe8c1c01cf87413b1b54a\` | Add reply pagination overlap diagnostics |
| \`83bebfd20eca72c67e070cfe344df85745eb4d9d\` | Fix reply pagination diagnostic logger |

The abbreviated commit IDs above should be resolved from GitHub if exact full SHAs are needed.

## 7.1 Test command previously used

Run from the repository root:

\`\`\`bash
python3 -m py_compile stage_b_filter_TEST/run_mercedes_keyword_test.py

python3 -m unittest discover \\
  -s stage_b_filter_TEST/tests \\
  -p 'test_reply_pagination_metadata.py' \\
  -v
\`\`\`

Previously reported result: 7 tests passed.

Do not state that the entire Stage B TEST suite passed based only on this targeted test command. Run the full intended suite separately when appropriate.

## 7.2 Phase status

- Phases 1–4: standalone Stage B TEST hardening completed according to the recorded development history.
- Phase 5: final replacement approval has not been granted.
- Stage A → Stage B TEST integration: not yet implemented or validated.
- Stage B TEST → Stage C integration: not yet implemented or validated.
- Production replacement/deployment: not approved.

A successful standalone scrape does not complete the integration phases.

---

# 8. Stage B TEST performance and comparison evidence

The comparison target used for the recent controlled runs:

\`https://www.tiktok.com/@williamlast_krm/video/7721630935023635732\`

Keywords:

\`william\`, \`i love\`, \`😁\`

The video has a large comment history. These timings must not be extrapolated to small business videos without additional measurements.

## 8.1 Recorded run results

| Run | Runtime | Top-level pages | Top-level records | Top-level matches | Reply parents | Reply pages | Reply records | Reply matches | Total matches |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Baseline, 24 Dec | 373.47 s | 304 | 13,875 | 1,437 | 67 | 90 | 709 | 48 | 1,485 |
| TEST, 24 Dec | 357.84 s | 304 | 13,883 | 1,438 | 67 | 90 | 708 | 48 | 1,486 |
| TEST, 25 Dec | 387.7 s | 321 | 14,673 | 1,513 | 69 | 94 | 733 | 49 | 1,562 |
| TEST with diagnostics, 25 Dec | 407.78 s | 323 | 14,787 | 1,517 | 69 | 94 | 733 | 50 | 1,567 |

All four runs were reported complete. The later diagnostic run had zero final reply errors.

The first pair of runs is relatively close in page/record volume. The 25 December runs have more pages and records, so direct runtime comparisons are not controlled for identical API result volume.

## 8.2 Interpretation

- The latest diagnostic run took 407.78 seconds, approximately 6 minutes 48 seconds.
- This is a real observation for the tested large video, not a universal per-video duration.
- The JSON output was reported to be approximately 43.3% smaller in one comparison, but that does not prove a corresponding reduction in TikTok requests, network transfer, CPU time, or total runtime.
- Runtime differences across runs may reflect TikTok response variation, network conditions, retry behaviour, and different page/record counts.
- Do not claim that the TEST implementation is faster based on these runs.
- Do not claim that it is slower in general either.
- To compare performance fairly, use repeated runs under the same target, same collection scope, same page-size configuration, and record request counts, response sizes, retry counts, CPU/memory, and runtime.

## 8.3 Duplicate observations in latest diagnostic output

Latest diagnostic output:

\`stage_b_filter_TEST/test_output/williamlast_krm_keyword_matches_with_replies_20261225T130211Z.json\`

Log:

\`comparison_logs/reply_pagination_diagnostics_fixed.log\`

Recorded output:

- 1,567 retained matches.
- 1,537 unique comment IDs.
- 30 duplicate excess records:
  - 20 top-level duplicate excess.
  - 10 reply duplicate excess.
- Duplicate pairs had identical usernames and text.
- No same-page repeated IDs were reported in the reply diagnostic.

Because the TEST runner intentionally does not deduplicate comment IDs, these repeated records remain in the output. This is consistent with the user's preference to avoid potentially unsafe collection-time deduplication until the identity and completeness implications are understood.

---

# 9. Stage C — local lead identification and deduplication

## 9.1 Responsibility

Stage C is currently a local SQLite-only component. It reads the campaign JSON produced by Stage B, matches buyer-intent keywords, and records matching comments in the local \`comment_leads\` table.

Stage C does not itself call Supabase or HubSpot.

Main files:

- \`stage_cd_ingest/stage_c.py\`
- \`stage_cd_ingest/migrate_stage_c.py\`
- \`stage_cd_ingest/sync_leads_to_supabase.py\`
- \`stage_cd_ingest/hubspot_deal_worker.py\`
- \`stage_cd_ingest/reconcile_deal_state_to_sqlite.py\`
- \`stage_cd_ingest/README_STAGE_C.md\`
- \`stage_cd_ingest/tests/\`

## 9.2 Stage C eligibility rules

Stage C expects an eligible campaign with:

- \`campaigns_sync.status = 'active'\`
- \`deleted_at IS NULL\`
- \`removed_at IS NULL\`
- \`scrape_status = 'completed'\`
- valid campaign JSON at \`Content/<portal_id>/<campaign_name>.json\`
- campaign identity in JSON matching the SQLite campaign ID, portal ID, and name

Stage C should not process incomplete or failed Stage B output as if it were complete.

## 9.3 Canonical Stage C input format

Stage C expects:

- a JSON object at the root;
- an \`_campaign\` object containing campaign identity;
- a \`comments\` array;
- each comment represented with fields Stage C expects, including text, username/user identity, and source comment ID when available.

It verifies that the JSON campaign identity matches the SQLite row. It also checks that the file path matches the canonical \`Content/<portal_id>/<campaign_name>.json\` location and refuses unsafe paths or symlinks.

This contract is a critical integration boundary. The current standalone Stage B TEST JSON is not automatically compatible.

## 9.4 Stage C matching rules

Stage C parses comma/newline-separated configured keywords, removes duplicate keyword entries case-insensitively, and applies case-insensitive whole-word or whole-phrase matching.

Whitespace inside a configured phrase may span spaces, tabs, or newlines.

For example, the keyword \`how\` should not match inside \`show\` or \`somehow\`. A comment that matches more than one keyword produces one lead row containing all matched keywords.

This differs from the Stage B fixed-target runner's substring matcher. The integration must explicitly preserve or intentionally reconcile that distinction. Do not silently change either matching policy.

## 9.5 Stage C identity and deduplication

Stage C derives a stable local \`external_id\` from the campaign, username/user identity, and comment text. The code was designed to remain compatible with existing Supabase uniqueness constraints:

- \`(campaign_id, external_id)\`
- \`(campaign_id, tiktok_username, comment_text)\`

The original TikTok comment ID is stored separately in \`tiktok_comment_id\`.

Consequences:

- Two identical comments by the same username in the same campaign may collapse to one lead under the existing identity rule.
- This is a downstream lead identity rule, not proof that the source comments are identical.
- Stage B should not use this Stage C lead key to discard source comments before collection completeness has been evaluated.
- The identity rule must not be weakened or changed without reviewing existing Supabase data and constraints.

## 9.6 Stage C idempotency and counters

The campaign's \`new_leads_count\` is the cumulative number of unique local lead rows for the campaign.

The Stage C run output's \`new_local_leads\` is the number inserted during that particular run. A successful idempotent rerun should insert zero additional rows if the source data has not changed.

Campaign-level fields include:

- \`stage_c_status\`
- \`stage_c_error\`
- \`stage_c_processed_at\`
- \`matching_comments_count\`
- \`new_leads_count\`

Do not interpret \`matching_comments_count\` and \`new_leads_count\` as necessarily identical. One measures matching comments processed; the other counts unique lead rows under the database identity rule.

## 9.7 Supabase lead sync is a separate process

\`sync_leads_to_supabase.py\` is separate from Stage C.

Its documented safety behaviour includes:

- preview is the default;
- it reads active campaigns and counts eligible pending local leads;
- \`--apply\` is required for writes;
- eligible leads must have an active, non-deleted, non-removed local campaign and an active, non-deleted Supabase campaign;
- writes are grouped by campaign and sent in batches of at most 100;
- upsert targets \`(campaign_id, external_id)\` and ignores conflicts;
- existing remote rows and their deal fields are not overwritten by the upsert;
- remote rows are read back after each batch;
- SQLite is marked synced only for rows whose remote ID is verified;
- failures remain pending with error/retry information.

Never use \`--apply\` against production SQLite or a live Supabase project during isolated integration testing.

## 9.8 HubSpot deal worker is separate

\`hubspot_deal_worker.py\` claims eligible Supabase leads and creates or recovers HubSpot deals. It is not part of the isolated Stage B TEST integration.

The worker has meaningful external side effects. It requires \`--apply\` to claim leads, refresh OAuth tokens, or create deals. It uses stable external IDs, a unique HubSpot deal property, queue leases/claim tokens, retry handling, and verification before marking a lead created.

Do not run the worker as part of Stage A → Stage B TEST or Stage B TEST → Stage C tests.

---

# 10. Current Stage A → Stage B TEST integration status and plan

**Status at handover: NOT IMPLEMENTED / NOT VALIDATED.**

The user explicitly wants integration to be done in separate controlled steps. The first integration is Stage A → Stage B TEST. This is not the same as replacing production Stage B.

## 10.1 Intended purpose

Connect the real Stage A campaign queue and count-change state to the isolated Stage B TEST implementation, using a copied database and isolated output directories.

The objective is to establish that Stage A can select the correct campaign work item and Stage B TEST can process that campaign without touching production data or production Stage B.

## 10.2 What must be inspected before coding

The next AI must inspect the current versions of:

- \`stage_a_comment_count/run_stage_a.sh\`
- \`stage_a_comment_count/scrape_from_sync.py\`
- \`stage_b_scraper/run_stage_b_from_sqlite.py\`
- all Stage B TEST entry points and configuration
- \`campaigns_sync\` schema and relevant indexes
- how Stage B TEST accepts a video URL, video ID, keywords, campaign identity, database path, output path, and runtime data directory

The fixed-target \`run_mercedes_keyword_test.py\` is not sufficient as a campaign integration interface because its video URL, video ID, author, and keywords are constants.

## 10.3 Required isolation

Use a copied SQLite database, never the production database.

Example copy location (confirm paths and ensure no existing file is overwritten):

\`/tmp/tiktok_metrics_stage_a_b_test.db\`

Use a dedicated test data root and Content root. Do not write Stage B TEST output into production \`Content/\`.

The test must not invoke:

- the production Stage B runner;
- the full root \`run_pipeline.sh\`;
- Supabase lead synchronization with \`--apply\`;
- the HubSpot deal worker with \`--apply\).

## 10.4 Integration design questions to answer before implementation

1. Does Stage B TEST receive campaign rows directly, or does a dedicated queue adapter select them from the copied SQLite database?
2. Does it process one campaign at a time or a controlled limited batch?
3. How are \`campaign_id\`, \`portal_id\`, campaign name, URL, keywords, expiry/status, and count snapshot passed into the TEST runner?
4. How is the test output path assigned per campaign?
5. How is successful collection recorded in the copied \`campaigns_sync\` row?
6. What happens when TikTok count changes while the Stage B scrape is running?
7. What happens on partial top-level pagination, reply failure, timeout, or process interruption?
8. Is the Stage B TEST output a complete campaign snapshot or a matched-only dataset? The distinction must be explicit.
9. Does the TEST implementation have an acceptable memory profile on the Pi 3 Model B?
10. Can the queue runner be tested without importing or calling production Stage B?

Do not decide these answers by guesswork. Inspect the actual code and agree on a minimal interface before modifying it.

## 10.5 Required acceptance criteria

The isolated Stage A → Stage B TEST integration should not be accepted until:

- A copied SQLite DB is used and the production DB hash/mtime remains unchanged.
- A single explicitly selected test campaign can be processed.
- The campaign identity is preserved exactly.
- The selected video URL resolves to the expected video ID.
- The campaign's configured keywords are passed without accidental truncation or parsing changes.
- Stage B TEST reports the actual top-level and reply collection outcomes.
- Incomplete collection is marked as failed/pending, never as completed.
- A failed or interrupted run does not overwrite a previously valid campaign output.
- A successful run writes to a dedicated test path.
- The Stage A queue state transitions are correct and repeatable.
- A second dry-run/queue inspection does not unexpectedly reprocess a completed campaign.
- No production code or external service writes occur.
- The user reviews the results before the next integration stage begins.

---

# 11. Current Stage B TEST → Stage C integration status and plan

**Status at handover: NOT IMPLEMENTED / NOT VALIDATED.**

This is the second integration and must be tested separately from Stage A → Stage B TEST.

## 11.1 Intended purpose

Take output from the isolated Stage B TEST implementation and feed it into Stage C using a copied SQLite database and a dedicated test Content directory.

This validates the actual handoff contract between comment collection and local lead extraction. It does not require Supabase or HubSpot writes.

## 11.2 Critical format mismatch to resolve

The standalone Stage B TEST fixed-target output has a test-runner-specific JSON shape. Each retained item is a wrapper with fields such as:

- event sequence
- page number
- source type
- reply page number
- record index
- matched keywords from the Stage B test matcher
- comment ID
- parent comment ID
- text
- nested \`normalized\` object

Stage C expects a campaign JSON object with:

- \`_campaign\` identity metadata;
- a \`comments\` array;
- the expected comment fields at the comment-object level.

Therefore, a conversion/adapter is required. Do not simply rename the TEST output file to the Stage C canonical filename.

## 11.3 Required adapter responsibilities

The adapter should be deliberately small and tested. It should:

1. Read a completed Stage B TEST result.
2. Validate that the source JSON is structurally complete.
3. Validate the video ID and campaign URL match the intended campaign.
4. Add exact campaign identity metadata:
   - campaign ID
   - portal ID
   - campaign name
   - source URL / video ID as supported by the existing schema
5. Convert each TEST match into the comment shape Stage C expects.
6. Preserve top-level versus reply relationship.
7. Preserve TikTok comment ID when available.
8. Preserve username/user ID and original Unicode text.
9. Preserve parent comment ID for replies.
10. Avoid silently deduplicating records unless the adapter's requirements explicitly call for it.
11. Record source run ID and collection outcome for traceability if the canonical schema allows it.
12. Write atomically to the isolated test Content path.
13. Never mark the campaign completed if the Stage B collection result was incomplete.

The adapter must not invent missing usernames, IDs, timestamps, or campaign metadata.

## 11.4 Matching-policy decision

There is a meaningful difference between the current test runner's substring matcher and Stage C's whole-word/whole-phrase matcher.

The user and next AI must decide which layer owns the authoritative matching rule.

Possible architecture to evaluate:

- Stage B TEST collects all comments and replies without keyword filtering; Stage C owns keyword matching.
- Stage B TEST filters comments using a matcher deliberately proven equivalent to Stage C.
- Stage B TEST produces a broad matched-only candidate set, while Stage C revalidates those candidates.

Do not choose one without checking the user's coverage priority and the impact on output completeness. If Stage B discards a comment that Stage C would have matched, Stage C cannot recover it.

## 11.5 Safe integration test

Use:

- a copied SQLite database;
- a dedicated test Content directory;
- one controlled campaign;
- Stage B TEST output from a completed run;
- Stage C dry-run first;
- then Stage C write mode against the copied DB only.

Do not invoke Supabase lead sync or the HubSpot deal worker.

## 11.6 Required acceptance criteria

The Stage B TEST → Stage C integration is not complete until:

- Stage B TEST run is confirmed complete, including reply collection.
- The adapter validates the correct video and campaign identity.
- The resulting JSON passes Stage C's input validation.
- Stage C dry-run reports the expected matching comments and keywords.
- A write run against the copied DB creates the expected local lead rows.
- Top-level and reply comment identity is retained correctly.
- Stage C's matching policy is tested against known positive and negative examples.
- Duplicate Stage B source records are handled according to an explicit decision and do not silently erase potentially distinct comments.
- Re-running Stage C is idempotent under the existing lead identity rule.
- The test database and test Content directory are the only modified resources.
- The user reviews the evidence before production changes are discussed.

---

# 12. The recent incremental-collection investigation

This was the main unresolved architectural question at the end of the conversation.

## 12.1 The problem

A full pagination crawl of a large TikTok video took roughly 6–7 minutes in the recent controlled tests. If many videos are queued, repeatedly crawling a large historical comment list may create a substantial queue delay even when Stage A detected only a small public count increase.

The user asked whether Stage B could collect only new comments rather than repeatedly downloading the full history.

## 12.2 What is currently known

- Stage A observes a public comment count and a net count delta.
- Stage A does not provide new comment IDs or new comment text.
- Stage B currently fetches pages from TikTok's internal comment-list endpoints.
- The current collector uses TikTok-returned cursors.
- The user has observed that comments do not appear to be reliably ordered in a way that makes a small count delta directly addressable.
- The latest reply diagnostic run observed cross-page repeated IDs.
- The repeated reply IDs demonstrate overlap in reply pagination, not the exact cursor algorithm.
- A cursor sequence such as 0 → 20 → 40 does not prove conventional offset semantics.
- No verified change-feed endpoint, stable chronological ordering, query-after-ID parameter, or timestamp filter has yet been demonstrated in this project.

## 12.3 What remains unproven

Do not present any of the following as established facts without new controlled evidence:

- exact internal cursor semantics;
- whether top-level and reply endpoints use identical ordering/pagination behaviour;
- whether comment ordering is chronological, relevance-based, engagement-based, or dynamic;
- whether an undocumented sort parameter exists;
- whether a cursor can be resumed across independent runs;
- whether public comment count includes replies in the same way as the list endpoint;
- whether an alternative public endpoint exposes a reliable new-comment feed;
- the exact probability of missing a new matching comment under a bounded scan.

## 12.4 External AI proposals reviewed

Grok and DeepSeek both proposed variants of incremental scanning:

- maintain exact known comment IDs;
- scan a bounded number of leading pages when Stage A detects a count increase;
- stop early after known IDs or after a fixed scan budget;
- periodically perform a full reconciliation crawl;
- track reply parents and reply counts separately;
- checkpoint processing state.

The ideas worth retaining for further investigation:

- exact source comment IDs are useful for identity tracking;
- do not assume cursors are durable across independent runs;
- use a full reconciliation path when incremental assumptions fail;
- track replies separately because replies can be added to an existing parent;
- persist state transactionally;
- distinguish discovered, processed, and delivered records;
- never mark an ID as safely processed before its comment has been filtered and durably stored.

The unsafe or unproven parts:

- stopping after a few known-ID pages assumes new comments appear near the beginning;
- a count delta does not identify new comment IDs;
- a periodic full crawl only recovers missed comments if they remain retrievable;
- a Bloom filter must not be authoritative if a false positive could discard a real match;
- an incremental result containing no matches is not proof of completeness;
- a high theoretical request-saving percentage is not evidence that no matches were missed.

## 12.5 Current conclusion

Under the current observed interface, there is no demonstrated way to request “only the new comments since the previous run” with a strict completeness guarantee.

If TikTok does not expose a reliable change feed, stable chronological ordering, query-after-ID facility, or another verified incremental mechanism, a collector cannot know that a matching comment is absent from pages it did not request.

A bounded scan may still be useful as a **best-effort performance mode**, but it must be labelled as such and must not be described as strict completeness. It should not replace full pagination until the user explicitly accepts the miss risk and a controlled experiment establishes its behaviour.

The current safe working position is:

- Stage A detects a count change.
- Stage B performs full pagination according to its configured completeness policy.
- Filter each page as it arrives to reduce retained memory/output where appropriate.
- Stage C handles downstream lead identity and deduplication.
- Continue investigating alternative endpoints/order semantics separately, without changing production collection behaviour.

Do not state that incremental collection is mathematically impossible for all TikTok interfaces. The narrower defensible statement is that it has not been proven possible with the currently observed endpoint behaviour and current evidence.

---

# 13. Operational risks and known technical considerations

## 13.1 TikTok endpoint instability

The endpoints are internal and may change. Response fields, cursor behaviour, access restrictions, token requirements, and ordering may change.

A successful run today does not guarantee future endpoint stability.

## 13.2 Collection completeness versus deduplication

Do not equate deduplication with completeness.

- A duplicate record may be harmless downstream.
- A false-positive deduplication decision can remove a legitimate comment.
- Comment IDs are preferable to text fingerprints where available.
- Missing IDs require explicit treatment; do not silently discard those comments.
- Stage C has an existing lead identity rule that may collapse identical username/text comments within a campaign. Preserve this until its migration implications are reviewed.

## 13.3 Reply coverage

Reply collection is a separate pagination stream per parent. A top-level crawl that completes does not prove that all replies completed.

The Stage B run must report top-level completion and reply completion separately. Any reply failure must be visible and must not be represented as a fully complete scrape.

## 13.4 Runtime and queue duration

A large video with approximately 15,000 top-level records took over six minutes in the measured tests. A queue of multiple videos may therefore take a long time.

Do not estimate queue time by multiplying one run without considering:

- comment volume;
- reply-parent count;
- number of reply pages;
- retries and timeouts;
- API response latency;
- concurrency/backpressure;
- Pi CPU/memory limits;
- whether videos are processed sequentially.

Measure representative small, medium, and large videos before proposing service-level timing.

## 13.5 Pi 3 memory constraints

The Raspberry Pi 3 Model B is resource-constrained. Prefer streaming page processing, bounded queues, and bounded memory. Avoid retaining all raw API records if the design only needs matching comments, but do not discard records before the completeness policy has been satisfied.

## 13.6 Data integrity and atomic output

A failed scrape must not overwrite a previously valid campaign output. Output writes should be atomic. Campaign state should be marked completed only after the expected collection and output validation succeed.

---

# 14. Recommended next work sequence

The following is the planned order. It is not blanket approval to implement each step; obtain user approval for the concrete change before modifying source.

## Step 1 — Re-establish repository state

On the next session:

1. Read this handover.
2. Inspect GitHub branch \`stage-b-filter-optimization-test\` and its latest commit.
3. Inspect the working tree on the Pi TEST checkout with \`git status\`.
4. Confirm the checked-out branch and HEAD.
5. Confirm no uncommitted user work will be overwritten.
6. Inspect the exact current source files for Stage A, Stage B TEST, Stage C, and their tests.
7. Identify any differences between GitHub and the Pi checkout before running code.

## Step 2 — Finish standalone Stage B TEST review

1. Review the current reply pagination diagnostic implementation.
2. Review all relevant unit tests.
3. Run the intended complete test suite if the user approves.
4. Preserve the latest diagnostic log and JSON output.
5. Decide whether the standalone Stage B TEST phase is ready for formal acceptance.
6. Do not merge or replace production Stage B.

## Step 3 — Design Stage A → Stage B TEST integration

1. Inspect the Stage A campaign queue fields and state transitions.
2. Inspect the TEST runner's configuration interface.
3. Design a minimal campaign adapter/runner.
4. Confirm database, cache, and Content isolation.
5. Present the exact proposed file changes and data flow to the user.
6. Implement only after approval.
7. Test one campaign on a copied DB.
8. Verify campaign status, output integrity, failure behaviour, and no production side effects.

## Step 4 — Design Stage B TEST → Stage C integration

1. Inspect Stage C's actual JSON schema and validation code.
2. Define the conversion from TEST result to canonical campaign JSON.
3. Resolve the Stage B versus Stage C keyword matching policy.
4. Preserve source comment identity and reply relationships.
5. Test Stage C dry-run on a copied DB.
6. Test local lead insertion on that copied DB.
7. Test Stage C idempotency.
8. Verify no Supabase or HubSpot writes occurred.

## Step 5 — Review the combined isolated pipeline

Only after Steps 3 and 4 independently pass:

1. Review the combined Stage A → Stage B TEST → Stage C path.
2. Test failure and recovery behaviour at each boundary.
3. Confirm that a Stage B failure cannot mark the campaign complete.
4. Confirm Stage C cannot read a stale or partially written file as a successful scrape.
5. Confirm campaign identity and tenant boundaries are preserved.
6. Measure runtime and resource usage on the Pi.
7. Present evidence and remaining risks to the user.

## Step 6 — Production replacement decision

This is a separate decision. It requires explicit user approval.

Before any replacement:

- compare production Stage B and TEST behaviour;
- review all differences and migrations;
- review the effect on Content JSON format;
- review Stage C compatibility;
- review retry, failure, and recovery behaviour;
- review CPU/memory and runtime;
- plan rollback;
- preserve existing production data;
- deploy only after approval.

Do not treat successful isolated integration as automatic authorization to replace production.

---

# 15. Useful commands and inspection patterns

These are examples for read-only inspection. Confirm the actual checkout and paths before running.

## 15.1 Confirm repository state

\`\`\`bash
cd ~/hubspot_tiktok_stage_b_filter_ignorelist

pwd
git status --short --branch
git branch --show-current
git log -1 --oneline
git rev-parse HEAD
\`\`\`

## 15.2 Inspect Stage B TEST files

\`\`\`bash
find stage_b_filter_TEST -maxdepth 3 -type f | sort
\`\`\`

## 15.3 Compile the fixed-target runner

\`\`\`bash
python3 -m py_compile stage_b_filter_TEST/run_mercedes_keyword_test.py
\`\`\`

Compilation is not a runtime or completeness test.

## 15.4 Run the targeted reply pagination unit tests

\`\`\`bash
python3 -m unittest discover \\
  -s stage_b_filter_TEST/tests \\
  -p 'test_reply_pagination_metadata.py' \\
  -v
\`\`\`

## 15.5 Inspect SQLite schema read-only

\`\`\`bash
sqlite3 -readonly /home/pi/hubspot_tiktok/stage_a_comment_count/tiktok_metrics.db <<'SQL'
.headers on
.mode column
PRAGMA table_info(campaigns_sync);
PRAGMA table_info(metrics_v2);
PRAGMA table_info(comment_leads);
SQL
\`\`\`

Use the actual TEST DB path when testing. Do not use the production DB for writes.

## 15.6 Inspect campaign queue state read-only

\`\`\`bash
sqlite3 -readonly /home/pi/hubspot_tiktok/stage_a_comment_count/tiktok_metrics.db <<'SQL'
.headers on
.mode column

SELECT campaign_id, portal_id, name, url,
       total_comments_count, previous_total_comments_count,
       comment_count_change, scrape_status,
       last_scraped_public_count, scraped_comment_count,
       stage_c_status, matching_comments_count, new_leads_count
FROM campaigns_sync
WHERE status = 'active'
  AND deleted_at IS NULL
  AND removed_at IS NULL
ORDER BY portal_id, name;
SQL
\`\`\`

Do not run a write query unless its impact is understood and explicitly approved.

---

# 16. Important known unknowns and open questions

The next AI must keep these questions open until evidence resolves them.

1. What is the exact current queue-selection query in the production Stage B runner and how does it differ from any intended TEST queue adapter?
2. Does Stage B TEST currently have a campaign-driven entry point, or only fixed-target test runners?
3. What exact normalized comment fields are guaranteed by the current TEST adapter?
4. What exact fields does the current Stage C input parser consume?
5. Should Stage B TEST collect all comments or only keyword candidates before Stage C?
6. How should Stage B and Stage C keyword matching be aligned without losing matches?
7. What is the correct policy when TikTok reports a positive reply count but the parent ID is missing?
8. What retry policy is appropriate when one reply parent fails but top-level pagination completes?
9. Does TikTok's top-level endpoint exhibit cross-page ID overlap under controlled repeated tests?
10. What is the endpoint's cursor semantics? Do not infer from cursor arithmetic alone.
11. Is there a documented or experimentally verified alternative endpoint that supports reliable incremental comment retrieval?
12. What are the measured runtime and memory profiles for small, medium, and large videos?
13. What are the actual current branch differences between TEST and production Stage B?
14. What Stage C migrations have already been applied to the production SQLite database, and what is the current schema on the TEST copy?
15. Which Supabase and HubSpot operations have already been enabled in the current environment? Do not probe with writes.

---

# 17. Exact handover position — where the last conversation stopped

The immediate discussion concerned whether Stage B can avoid downloading the entire historical comment list when Stage A detects a small increase in public comment count.

The user explained the core issue:

1. To obtain comment text, Stage B must request pages.
2. The comments do not appear to be in a dependable order that exposes only the newly added records.
3. Therefore, a small count delta does not identify which pages contain the new comments.
4. Unless there is a verified ordering or incremental query mechanism, scanning only a small number of pages cannot guarantee that all newly added keyword matches are found.

The previous analysis agreed that this is a serious constraint. No incremental algorithm was approved or implemented.

The next work should not begin by coding Grok's or DeepSeek's proposal. First establish what the actual TikTok endpoints guarantee through controlled tests. If no reliable incremental mechanism is found, retain full pagination for any mode that claims completeness.

The other unfinished work is the two isolated integrations:

- **First:** Stage A → Stage B TEST.
- **Second:** Stage B TEST → Stage C.

They must be implemented and tested separately, using copied SQLite databases and isolated output paths. The first integration must not use production Stage B. The second must not call Supabase or HubSpot.

The user wants a full, evidence-based continuation from this exact point.

---

# 18. Initial instruction for the next ChatGPT session

Start by acknowledging that you have read this complete handover. Do not immediately write code.

First, inspect the current GitHub branch and Pi TEST checkout state. Then report:

1. the actual branch and HEAD on GitHub;
2. the actual branch and HEAD on the Pi;
3. whether the Pi has uncommitted changes;
4. whether the latest Stage B TEST diagnostic files are still present;
5. the exact current status of Stage B TEST Phases 1–4 and Phase 5;
6. the fact that Stage A → Stage B TEST and Stage B TEST → Stage C are still separate, uncompleted integration tasks.

Then propose the smallest safe next inspection step. Wait for the user's approval before modifying source code.

**Do not run the production pipeline. Do not deploy. Do not merge. Do not perform external writes.**
