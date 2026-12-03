# Project Handover — HubSpot TikTok Comment Monitor

> **Purpose:** This document is the authoritative working handover for a new ChatGPT session or coding agent. Read it before making recommendations, inspecting source files, or changing the repository.
>
> **Last recorded repository state:** 2026-12-03  
> **Repository:** `Bidizol/hubspot_tiktok_Engine`  
> **Default branch:** `main`  
> **Last confirmed commit:** `c3f0b21ba423db679dcf4b2d5e57e7a37cce60e7` — `Fix Stage B deployment paths after repository restructure`

---

## 1. Start here — instructions for the next ChatGPT session / AI agent

Do not begin by re-reading and auditing every file in the repository. A substantial amount of architecture review, hardening, testing, restructuring, and operational verification has already taken place. Use this handover as the baseline.

### Required first actions

1. Read this complete `PROJECT_HANDOVER.md`.
2. Read the root `README.md` to understand the repository layout.
3. Check the current GitHub `main` branch and latest commit. The commit recorded above is the last known baseline, not a guarantee that no later commit exists.
4. Check whether the Pi's working tree is synchronized with GitHub before asking the user to run anything. The user last reported a clean working tree at commit `c3f0b21`.
5. Continue from the **Current work position** section below. Do not silently resume a paused stage.
6. If source inspection is necessary, inspect only the files relevant to the immediate decision or integration boundary. Expand the inspection only when evidence reveals a dependency or inconsistency.

### Working method — mandatory

The agreed development model is:

- **GitHub is the central development environment.** Make source-code changes, refactoring, hardening, documentation changes, and commits in the GitHub repository.
- **The Raspberry Pi is the local execution and integration-test environment.** The user pulls approved changes from GitHub, runs the relevant tests or scripts on the Pi, and shares the output.
- The assistant cannot independently access the user's Pi terminal. Do not claim to have run commands on the Pi.
- Do not ask the user to manually edit source files on the Pi when the change can be made in GitHub.
- Give the user safe, copy/pasteable commands for pulling, installing, inspecting, or testing. Prefer one coherent command block at a time.
- Inspect before editing. Explain the intended scope and consequences. Obtain the user's approval before making material code or operational changes.
- Work one agreed stage at a time. Finish and verify the current stage before moving to the next.
- Never change production scripts, cron schedules, services, or live processing behaviour without explicit approval.
- Never print, request, commit, or expose secrets. Do not display the contents of any `.env` or `.env.local` file.
- Do not add a new Stage CD cron job. The agreed design is an explicit handoff from Stage B to Stage CD.
- Do not introduce automated production execution on GitHub Actions. GitHub Actions is optional code validation only; actual system execution remains on the Pi.

### Communication expectations

The user wants direct, evidence-based technical analysis, realistic expectations, and clear warnings about unknowns. Avoid motivational language, generic reassurance, unnecessary acknowledgements, and speculative claims. Distinguish facts verified by previous inspection from assumptions that still need verification.

---

## 2. Product purpose

The project is a backend processing system for a **HubSpot TikTok Comment Monitor**.

A customer configures a campaign through a HubSpot interface. A campaign includes information such as:

- Campaign name.
- Public TikTok video URL.
- Keywords that indicate buying intent (for example, price, availability, or product-size questions).
- Campaign expiry date.

The backend monitors the configured TikTok videos, detects changes in comment counts, retrieves comments, filters them against campaign keywords, and passes qualifying leads into the HubSpot/Supabase workflow.

The system is intentionally divided into three backend engines. The customer-facing HubSpot UI extension is a separate fourth component and is **not currently included in this repository**.

The important product outcome is not merely collecting TikTok comments. It is reliably identifying comments that match each campaign's configured keywords and getting those potential leads into the existing HubSpot workflow.

---

## 3. System architecture — the three engines

### Engine 1 — Stage A: Comment Count

Repository directory: `stage_a_comment_count/`

Pi directory: `/home/pi/hubspot_tiktok/stage_a_comment_count`

Primary responsibility:

- Synchronize campaign data from Supabase into local state (SQLite).
- Synchronize campaign Content files.
- Detect campaign changes and send notifications.
- Check TikTok comment counts for campaigns.
- Identify videos whose comment counts have changed.
- Send portal reports.

The known Stage A runner is:

`stage_a_comment_count/run_stage_a.sh`

The runner's recorded sequence is:

1. `sync_campaigns.py` — Supabase to SQLite campaign synchronization.
2. `sync_campaign_content_files.py --apply` — maintain campaign Content files.
3. `send_change_alert.py --email` — send campaign-change notifications.
4. `scrape_from_sync.py` — check campaigns using local synchronized data.
5. `send_report_portal.py --email` — send portal reports.

**Recorded operational status: WORKING AND SCHEDULED ON THE PI.**

The only known active user crontab job is:

```cron
2,12,22,32,42,52 * * * * /home/pi/hubspot_tiktok/stage_a_comment_count/run_stage_a.sh >> /home/pi/hubspot_tiktok/logs/stage_a_cron.log 2>&1
```

No root cron job was found in the previous inspection. Do not assume the schedule is unchanged without checking if the task requires current operational confirmation.

Stage A hardening already performed:

- An inner `sync.lock` conflict in `sync_campaigns.py` exits non-zero instead of silently continuing.
- `send_change_alert.py` marks each campaign's rows emailed only after that campaign's email succeeds, with a commit per campaign. Exactly-once delivery across SMTP and SQLite is not guaranteed in the rare case where SMTP accepts an email but the database commit fails.
- `run_stage_a.sh` uses a whole-run `flock` lock to prevent overlapping runs.
- Syntax checks passed.
- A manual run completed with exit code 0.
- A scheduled run on 2026-12-01 completed in approximately 2 minutes 51 seconds; the log reported all 16 campaigns scraped successfully.
- A new campaign test verified the path from HubSpot UI through Supabase and Stage A into a campaign Content file.

Recorded example of that end-to-end Stage A test:

`stage_cd_ingest/Content/147711281/UEFA CHAMPIONS LEAGUE final.txt`

This test verified campaign synchronization and Content-file creation. It did **not** verify automatic Stage B scraping or Stage CD ingestion.

Stage A backup created before hardening:

`/home/pi/hubspot_tiktok/backups/stage_a_pre_hardening_20261201_182017`

Do not modify the working Stage A pipeline as part of the Stage B → Stage CD integration unless inspection demonstrates a necessary, approved change.

### Engine 2 — Stage B: TikTok Comment Scraper

Repository directory: `stage_b_scraper/`

Pi directory: `/home/pi/hubspot_tiktok/stage_b_scraper`

Primary responsibility:

- Receive or be given the TikTok video(s) that need comment collection.
- Retrieve TikTok comments.
- Manage pagination, retry/recovery, transport, and scraper state.
- Produce run-scoped output files and a completion summary.

The Stage B README identifies `tiktokscraper-1.py` as the active scraper entry point. The repository also contains `tiktokscraper.py`; do not assume the two entry points are interchangeable. Confirm the actual production invocation and configuration before changing how Stage B is launched.

The scraper's recorded output includes:

- `comments.json`
- `comments.csv`
- `summary.json`

The Stage B project also contains a foundation package under `src/tiktok_scraper/`, a `pyproject.toml`, tests, deployment files, and reliability-related modules. The installed console command `tiktok-scraper` belongs to that package foundation; the Stage B README says it is not the active collection command. Do not replace the known active script with the package CLI without proving that this is intended.

The Dockerfile is at:

`stage_b_scraper/deploy/Dockerfile`

The Compose file is at:

`stage_b_scraper/compose.yaml`

Compose is intended to be run from `stage_b_scraper/`, where its `.env` path is `./.env`.

**Recorded implementation status:** Stage B scraper source and its test suite are present in the repository. It has been syntax-checked and its test command previously returned exit code 0 on the Pi. The previous test output did not show a test count or summary, so do not claim a particular number of tests passed based only on that result.

**Integration status:** Stage B has not yet been connected end-to-end to Stage A's changed-video handoff and Stage CD's campaign-file ingestion. The exact production invocation, input contract, output-to-campaign mapping, and handoff behaviour still require focused investigation.

### Engine 3 — Stage CD: Ingestion

Repository directory: `stage_cd_ingest/`

Pi directory: `/home/pi/hubspot_tiktok/stage_cd_ingest`

Primary entry point:

`stage_cd_ingest/ingest.py`

Content directory:

`stage_cd_ingest/Content/`

Primary responsibility:

- Read a campaign's completed comment file.
- Parse and deduplicate comments.
- Apply the campaign's configured keyword filters.
- Process matching comments and use the existing Supabase / HubSpot lead workflow.

**Important product rule:** Stage CD must not indiscriminately import every TikTok comment. It is supposed to apply the campaign keyword rules and process only matching comments. Preserve this existing business logic unless the user explicitly approves a change.

Previously inspected CLI behaviour documented in `ingest.py`:

- `python ingest.py` — full run (parse, insert, create/retry deals).
- `python ingest.py --check` — read-only consistency report.
- `python ingest.py --dry-run` — parse-only run.
- `python ingest.py --file PATH` — target a specific file.

Previously inspected function:

`process_file(file_path: Path, force_bulk=False, totals=None)`

Previously inspected main block was around lines 623–654. Line numbers may have changed; re-fetch current source before relying on line numbers.

**Recorded implementation status:** The ingestion engine and keyword-filtering workflow exist. The engine can be invoked manually. Its automatic invocation after Stage B completes a scrape has not been implemented.

Do not print or expose:

`stage_cd_ingest/tiktok-backend-fresh/.env.local`

The later `tiktok-backend-fresh` implementation is intentionally excluded from the current repository and is not the integration target unless the user changes that decision.

---

## 4. The missing puzzle — the required engine connection

The key missing connection is **Stage B → Stage CD**. The full automatic flow is not complete.

The intended end-to-end flow is:

1. Stage A synchronizes campaigns and detects a TikTok video's comment count has changed.
2. Stage A identifies that video as needing a scrape.
3. Stage B receives the changed video as a scrape task and collects its comments.
4. Stage B maps the result to the correct campaign and portal.
5. Stage B writes the completed result to the correct Stage CD campaign Content file.
6. Stage B signals Stage CD to process that exact completed file.
7. Stage CD runs its existing parser, deduplication, keyword filtering, and lead-ingestion logic.
8. Qualifying leads continue through the existing Supabase / HubSpot workflow.

The exact Stage A → Stage B task handoff also needs to be confirmed. Stage A's changed-video detection is working, and Stage B's scraper exists, but the previous work did not establish that the two are already connected in production.

### Agreed file handoff design

The proposed safe handoff from Stage B to Stage CD is:

1. Stage B completes the scrape.
2. Stage B writes the output to a temporary file in the intended destination area.
3. Stage B flushes/closes the file and atomically renames it to the final campaign filename.
4. Only after the final file is complete, Stage B explicitly invokes or signals Stage CD with the path to that specific file.
5. Stage CD processes only that file through the existing `ingest.py --file PATH` pathway, subject to verification of its current behaviour and argument handling.

This is intended to prevent Stage CD from reading partially written files and to avoid repeatedly scanning the entire Content directory.

### Constraints for this integration

- **Do not add a Stage CD cron job.** The user explicitly prefers an automatic handoff from Stage B rather than another polling schedule.
- Do not trigger ingestion until Stage B has successfully completed and published the final file.
- Do not have Stage CD scan or reprocess the entire Content tree for every new scrape.
- Pass the specific completed file to Stage CD.
- Preserve campaign and portal mapping.
- Preserve existing parsing, deduplication, keyword matching, and lead creation behaviour.
- Define what happens when scraping fails, writing fails, ingestion fails, or a retry occurs.
- Prevent duplicate lead creation and duplicate ingestion side effects. Inspect existing idempotency mechanisms before adding new ones.
- Keep the handoff observable through clear logs and exit codes.
- Do not introduce an additional production scheduler or service unless investigation shows the direct handoff cannot meet the requirements and the user approves an alternative.

The atomic-write plus explicit-trigger approach is an agreed design direction, not yet an implemented or verified feature.

---

## 5. What has been achieved

### Repository and source-control foundation

The private GitHub repository is:

`https://github.com/Bidizol/hubspot_tiktok_Engine`

The repository has been reorganized as a monorepo with these top-level components:

```text
hubspot_tiktok_Engine/
├── .github/
│   └── workflows/
│       └── python-tests.yml
├── .gitignore
├── README.md
├── stage_a_comment_count/
│   └── ...
├── stage_b_scraper/
│   └── ...
└── stage_cd_ingest/
    └── ...
```

The HubSpot UI extension is not in this repository yet.

Recorded restructuring work:

- Flattened redundant nested Stage B directories.
- Moved the GitHub Actions workflow to the repository root.
- Moved the Compose file to `stage_b_scraper/compose.yaml`.
- Corrected Compose build context and environment-file path.
- Corrected Stage B README deployment instructions.
- Added Stage A's `requirements.txt` using the versions installed on the Pi at the time.
- Added/updated root documentation.
- Added root ignore rules for secrets, local environments, databases, logs, runtime output, backups, generated data, and other non-source files.

The last recorded recursive GitHub tree inspection found 80 tracked paths and was not truncated. It found no tracked `.env` files, Stage CD Content data, backups, virtual environments, databases, logs, or `tiktok-backend-fresh` paths. This was a point-in-time check at commit `c3f0b21`, not a guarantee about later commits.

The local dry-run staging check previously showed only intended source, documentation, tests, and example configuration files. The user also reported a clean Git working tree after pulling the README correction.

### GitHub authentication

The Pi uses a repository-specific Ed25519 SSH deploy key with write access. The private key is stored on the Pi and must never be requested or displayed.

The SSH authentication test previously succeeded. The Git remote was changed to:

`git@github.com:Bidizol/hubspot_tiktok_Engine.git`

Do not switch authentication methods or ask for the private key.

### Stage 1 — Repository structure and committed files

**Status: COMPLETE**

Pi verification reported:

- Python syntax check exit code: 0.
- Stage B test command exit code: 0 (no test count/summary was captured).
- `git diff --check`: no output.
- `git status --short`: clean.

The user pulled the README correction and reported:

`c3f0b21 (HEAD -> main, origin/main) Fix Stage B deployment paths after repository restructure`

### Stage 2 — GitHub Actions workflow review

**Status: COMPLETE — no workflow changes made**

Current recorded workflow:

`.github/workflows/python-tests.yml`

It is deliberately manual-only using `workflow_dispatch`. It checks out the repository, sets up Python 3.13, installs pytest and the Stage B editable package, then runs `python -m pytest -q` from `stage_b_scraper/`.

Decisions:

- Keep GitHub Actions manual-only for now.
- Do not enable automatic push or pull-request test triggers until the user authorizes a complete test pass.
- GitHub Actions is not the production runtime.
- The Raspberry Pi remains responsible for real scraping, persistent local state, scheduled execution, and integration with Supabase / HubSpot.
- A Python compatibility matrix may be considered later; Stage B declares Python `>=3.10`, while the current workflow tests Python 3.13 only.
- The current workflow validates Stage B only, not all three engines or the integrated system.

No workflow changes were made during Stage 2.

---

## 6. Current hardening roadmap and pause state

The agreed repository-hardening plan has five stages:

| Stage | Work | Recorded status |
|---|---|---|
| 1 | Repository structure and committed files | Complete |
| 2 | GitHub Actions workflow review | Complete |
| 3 | Branch protection and GitHub access controls | Not started / paused |
| 4 | Backup and recovery procedure | Pending |
| 5 | Deferred security review — Gmail SMTP credentials | Deferred; requires explicit approval |

### Critical pause instruction

The user explicitly paused work before Stage 3. The last recorded instruction was that Stage 3 must not proceed until the user explicitly decides to resume.

Stage 3 scope, when resumed:

- Inspect branch protection or repository rules for `main`.
- Inspect repository access permissions.
- Inspect deploy-key configuration.
- Determine how to prevent accidental direct changes to `main`.
- Inspect first and recommend; do not change settings without user approval.

Do not interpret this handover document as permission to resume Stage 3. Ask whether the user wants to resume only if the current request makes it relevant.

Stage 4 is a backup and recovery procedure. Do not start it until the agreed stage order is resumed and Stage 3 is completed or the user changes the plan.

Stage 5 is deliberately deferred. The user specifically said to ignore the hardcoded Gmail SMTP credentials for now and make a note to return to them later. Do not inspect, print, rotate, move, or otherwise modify those credentials until the user explicitly authorizes the security review. Never reproduce the credentials in this document or in chat.

---

## 7. Outstanding investigations — inspect only what is needed

The following questions must be answered before implementing the engine handoffs. They are deliberately listed as targeted investigations so a new assistant does not repeat a full repository audit.

### A. Stage A → Stage B task contract

Determine:

- How does Stage A represent a changed video?
- Where is the changed-video information stored after detection?
- What exact data is available to Stage B (video URL/ID, portal ID, campaign name, campaign ID, keywords, expiry, or other fields)?
- Is there already a queue, database table, file, command-line input, or other handoff mechanism?
- Does Stage B currently accept a single video as an input, or does its production entry point read a configured list?
- How are completed and failed scrape tasks recorded?
- How are retries prevented from losing or duplicating work?

Do not assume that a comment-count change is automatically passed to Stage B. Verify the real call path and data contract.

### B. Stage B output → Stage CD Content contract

Determine:

- What exact output does the production Stage B entry point produce?
- What is the canonical comment schema in its JSON/CSV output?
- Does Stage CD expect plain text blocks, JSON, CSV, or another format?
- What exact format does each campaign's existing Content `.txt` file use?
- The known Content convention is a file under `Content/<portal_id>/<campaign_name>.txt`; prior manual-ingest notes say line 1 contains the total comment count. Verify the current parser before relying on this format.
- How are replies represented, if at all?
- How are TikTok comment IDs, usernames, timestamps, parent IDs, and reply counts represented?
- How is the correct portal and campaign destination determined?
- How are campaign names sanitized for filenames and how are collisions handled?
- Does Stage B already produce all fields required by Stage CD, or is a narrow transformation/adapter needed?

Do not silently change Stage CD's existing input contract. First establish it from the actual parser and representative non-sensitive test data.

### C. Stage CD invocation and safety contract

Previously, `ingest.py --file PATH` was documented as a targeted-file option. Verify:

- Whether the option processes exactly one file and no others.
- Whether it returns a reliable non-zero exit code on failure.
- Whether it can be invoked as a subprocess from Stage B using the correct Python interpreter and working directory.
- Whether it relies on environment variables or relative paths.
- Whether a second invocation for the same file is safe.
- Whether it has file-level or comment-level idempotency.
- What happens if ingestion partially succeeds and then fails.
- Whether the existing keyword filter and Supabase/HubSpot logic can remain unchanged.

### D. Failure handling and observability

Design and verify the smallest safe mechanism for:

- Scrape failure.
- Temporary-file write failure.
- Atomic rename failure.
- Stage CD process launch failure.
- Stage CD non-zero exit.
- Retry after partial ingestion.
- Duplicate trigger.
- Pi restart during handoff.
- A new campaign file arriving while another file is being processed.

The system should make it possible to determine whether a video was detected, scraped, published to Content, handed to Stage CD, and ingested. Prefer the existing logging and state mechanisms where sufficient; do not add a complex job framework without evidence that it is needed.

### E. HubSpot UI extension

The UI extension is not currently part of this monorepo. Its integration with Supabase and the Stage A campaign synchronization was tested operationally for a new campaign. Later, decide whether and when to add the UI source to this repository. Do not block the Stage B → Stage CD connection on moving the UI unless a concrete dependency requires it.

---

## 8. Raspberry Pi environment and operational reference

Known Pi project root:

`/home/pi/hubspot_tiktok`

Known directories:

- Stage A: `/home/pi/hubspot_tiktok/stage_a_comment_count`
- Stage B: `/home/pi/hubspot_tiktok/stage_b_scraper`
- Stage CD: `/home/pi/hubspot_tiktok/stage_cd_ingest`
- Stage CD Content: `/home/pi/hubspot_tiktok/stage_cd_ingest/Content`
- Shared Python virtual environment: `/home/pi/hubspot_tiktok/venv`
- Python executable: `/home/pi/hubspot_tiktok/venv/bin/python3`
- Parent environment file: `/home/pi/hubspot_tiktok/.env` (contains Supabase keys; do not print or edit casually)
- Stage CD backend environment: `/home/pi/hubspot_tiktok/stage_cd_ingest/tiktok-backend-fresh/.env.local` (do not print or expose)

Known platform details from previous inspection:

- Raspberry Pi OS / Debian 12 Bookworm.
- Python 3.11.2.
- Architecture: `armv7l` / `armhf`.
- Time zone: `Africa/Johannesburg`.
- `flock` available at `/usr/bin/flock`.
- Git 2.39.5.

Stage A recorded requirements:

```text
curl_cffi==0.17.0
python-dotenv==1.2.4
supabase==2.34.1
```

Do not assume all three engines should share one virtual environment permanently. Investigate dependency compatibility and deployment requirements before proposing environment consolidation or separation.

---

## 9. Repository hygiene and security boundaries

The following are established constraints:

- Never commit secrets, credentials, tokens, passwords, or real customer data.
- Never print `.env`, `.env.local`, or other secret-bearing configuration.
- Keep Content files, local databases, logs, lock files, backups, runtime outputs, virtual environments, and generated scraper results out of Git unless the user explicitly approves a specific sanitized fixture.
- The root `.gitignore` was previously checked against environment files, runtime output, databases, logs, backups, and generated data.
- The repository was previously checked for tracked secrets and local runtime data at commit `c3f0b21`; repeat a targeted check if new files or staging changes are introduced.
- Do not add `tiktok-backend-fresh` to the repository without an explicit change in scope.
- Do not change Gmail SMTP credential handling until the deferred security review is authorized.

---

## 10. Recommended continuation sequence

When the user resumes the integration work, use this sequence rather than restarting the entire project review:

### Integration investigation 1 — establish the actual interfaces

Read only the relevant current versions of:

- Stage A changed-video detection and the runner's invocation path.
- Stage B active entry point, input/configuration handling, output writer, and completion summary.
- Stage CD parser, `process_file()`, `--file` argument handling, and main function.

Use representative sanitized examples or test fixtures. Do not dump environment files or customer data.

Produce a concise interface map showing:

- Producer.
- Consumer.
- Data format.
- Required identifiers.
- File destination.
- Trigger.
- Success/failure signal.
- Idempotency boundary.

Do not change code during this investigation.

### Integration investigation 2 — agree the contract

Present the proposed Stage A → Stage B task contract and Stage B → Stage CD file/trigger contract. Identify any transformation needed between Stage B output and the existing Stage CD Content format.

Obtain the user's approval before implementation.

### Integration implementation 3 — smallest safe connection

Implement the agreed connection with minimal changes. Prefer reuse of existing code and the existing Stage CD `--file` interface. Keep Stage CD's keyword filtering and lead processing intact.

Do not introduce a new cron job. Do not alter Stage A's working schedule.

### Integration verification 4 — staged tests on the Pi

Use a controlled test campaign/video and verify the full path:

1. Stage A detects a changed comment count.
2. The correct task reaches Stage B.
3. Stage B scrapes the intended video.
4. The final campaign file is written completely.
5. Stage B triggers Stage CD for that exact file.
6. Stage CD filters comments using the correct campaign keywords.
7. Only matching comments proceed to the existing lead workflow.
8. Re-running or retrying does not create duplicate leads.
9. Failures are visible and recoverable.

Start with dry-run or non-production-safe tests wherever possible. Obtain approval before any test that creates real HubSpot deals, tickets, or customer-facing side effects.

### Repository hardening 5 — resume only when authorized

The separate repository-hardening roadmap remains paused at Stage 3. Do not mix branch-protection work with engine integration unless the user asks to resume that roadmap.

---

## 11. What must not be assumed

For accuracy, a new assistant must not claim any of the following without new evidence:

- That Stage A already launches Stage B.
- That Stage B writes directly into Stage CD's Content directory.
- That Stage CD automatically watches for new files.
- That a file appearing in Content triggers ingestion.
- That the current `--file` option is idempotent or safe for automatic retries.
- That all comments should be ingested.
- That GitHub Actions runs the production pipeline.
- That the HubSpot UI extension is already included in the repository.
- That the previous Pi test exit codes prove the full three-engine system works end-to-end.
- That Stage 3 branch protection has been inspected or configured.
- That the deferred Gmail SMTP credential issue has been fixed.

Previously, a read-only search on the Pi found no watcher references such as `inotify`, `watchdog`, `Observer`, `FileSystemEventHandler`, `on_created`, `systemd.path`, or `inotifywait` in the searched project files (excluding virtual environments, backups, and Content). The active crontab inspection found no Stage CD ingestion schedule. This supports the recorded conclusion that Stage CD was not automatically triggered at that time. Recheck only if the current integration investigation requires it.

---

## 12. Definition of complete

The backend is not considered integrated merely because all three engines run independently.

The required milestone is a verified automatic end-to-end path:

**Campaign configured → Stage A detects changed comments → Stage B scrapes the video → completed data is safely published to the correct campaign file → Stage CD is explicitly triggered for that file → keyword-matched comments flow through the existing Supabase / HubSpot lead process.**

The system must also handle failures and retries without silently losing work or creating duplicate leads.

That Stage B-to-Stage CD handoff, together with confirmation of the Stage A-to-Stage B task contract, is the central missing engineering work recorded in this handover.

---

**End of handover.** Start a new session by reading this file and checking the latest repository commit. Continue from the user's current instruction; do not resume paused work without permission.
