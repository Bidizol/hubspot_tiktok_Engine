# HubSpot TikTok Engine

The backend codebase for the HubSpot TikTok Comment Monitor.

> **AI / developer starting point:** Read [PROJECT_HANDOVER.md](PROJECT_HANDOVER.md) before continuing development. It records the architecture, verified work, outstanding integration tasks, operational constraints, and the exact continuation instructions.

## AI-assisted development rules

These rules are mandatory for AI agents and contributors working on this repository.

1. **GitHub is the source of truth for code changes.** Make all code edits in GitHub first. Then pull or otherwise synchronize those changes from GitHub to the Raspberry Pi/local environment. Do not directly edit project source code on the Raspberry Pi/local machine.
2. **Use the local environment for execution and integration checks only.** Run the code locally when validation requires access that is unavailable in GitHub, including end-to-end tests, SQLite operations, Supabase connectivity, HubSpot connectivity, API calls, and other runtime/integration checks. Do not use local execution as a reason to make source-code edits locally; report failures and make the corresponding fix in GitHub.
3. **Keep secrets and environment configuration local.** All `.env` files, credentials, API keys, tokens, passwords, and other secrets must remain on the local machine and must never be committed or pushed to GitHub. Keep them protected by `.gitignore`. Use committed `.env.example` files only as templates, with placeholders and no real secrets.

Additional operating rules:

- Treat `stage_b_weekend/` as a testing environment only. It is not the Live Stage B implementation. Do not run it as the production pipeline or treat its test-only code as production code.
- Before changing a production stage, identify and edit the corresponding Live implementation under its production directory.
- Do not commit campaign comment data, customer data, SQLite databases, runtime output, logs, reports, caches, or backups unless explicitly required and approved.
- Do not deploy or run an unverified production change. Pull it locally, run the relevant checks, and verify the end-to-end behavior before treating it as complete.

## Components

### 1. HubSpot UI extension

The customer-facing HubSpot interface. It is not included in this repository yet.

### 2. Stage A — Comment Count

`stage_a_comment_count/`

Synchronizes campaign information from Supabase, maintains local campaign
state and content files, checks TikTok comment counts, and sends campaign
change notifications and reports.

### 3. Stage B — Comment Scraper

`stage_b_scraper/`

Collects TikTok comments using the scraper application. Its versioned
entry point is `tiktokscraper-1.py`.

The scraper produces run-scoped JSON, CSV, and summary output. See the
Stage B README for configuration, operation, checkpoints, and limitations.

### 4. Stage CD — Ingestion

`stage_cd_ingest/`

Processes campaign comment files and applies campaign keyword filtering.
The current ingestion entry point is `ingest.py`.

## Current integration status

- Stage A is scheduled on the Raspberry Pi.
- Stage B is present as a scraper application.
- Stage B to Stage CD automatic handoff is not yet implemented.
- The Stage A to Stage B task handoff must be confirmed as part of integration.
- Stage CD ingestion is not currently triggered automatically by Stage B.
- The HubSpot UI extension is not yet included in this repository.

## Python environments

Stage A dependencies are listed in `stage_a_comment_count/requirements.txt`.

Stage B has its own `requirements.txt` and `pyproject.toml`.

Stage CD dependencies are listed in `stage_cd_ingest/requirements.txt`.

## Configuration and secrets

Do not commit `.env` files, API keys, passwords, tokens, or customer data.
Use the relevant `.env.example` files as configuration templates where
provided.

## Repository scope

The later `tiktok-backend-fresh` implementation is intentionally excluded
from the current repository.
