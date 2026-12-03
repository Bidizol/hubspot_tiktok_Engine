# HubSpot TikTok Engine

The backend codebase for the HubSpot TikTok Comment Monitor.

> **AI / developer starting point:** Read [PROJECT_HANDOVER.md](PROJECT_HANDOVER.md) before continuing development. It records the architecture, verified work, outstanding integration tasks, operational constraints, and the exact continuation instructions.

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
