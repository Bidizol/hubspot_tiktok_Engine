# HubSpot TikTok Engine

Production backend for the HubSpot TikTok Comment Monitor.

## Production architecture

The repository has one implementation of each processing stage:

1. **Stage A — Campaign and public-count synchronization** (`stage_a_comment_count/`)
   - Synchronizes active campaigns from Supabase into SQLite.
   - Maintains campaign metadata and authoritative campaign JSON placeholders.
   - Checks public TikTok comment counts and synchronizes count changes.
2. **Stage B — TikTok comment collection** (`stage_b_scraper/`)
   - Processes eligible active campaigns from SQLite, one campaign at a time.
   - Collects top-level comments and replies.
   - Writes authoritative campaign JSON to `Content/<portal_id>/<CampaignName>.json`.
3. **Stage C — Lead extraction and delivery** (`stage_cd_ingest/`)
   - Reads Stage B campaign JSON and filters buyer-intent keyword matches.
   - Stores deduplicated leads in SQLite.
   - Batch-syncs leads to Supabase.
   - Runs the HubSpot deal worker and reconciles verified deal outcomes back into SQLite.

## HubSpot portal property provisioning

`stage_cd_ingest/hubspot_portal_provisioning.py` provides idempotent provisioning for the two deal properties required by the HubSpot Deal Worker:

- `tiktok_lead_external_id` — string/text property; not unique.
- `tiktok_lead_external_id_unique` — string/text property; HubSpot-enforced unique value.

Call `provision_hubspot_deal_properties(portal_id, access_token)` after OAuth authorization and before marking that portal ready for deal processing. The access token must belong to the same portal being provisioned.

The provisioner:
- Reads each property before attempting creation.
- Creates only properties that return HTTP 404.
- Verifies the property type, field type, uniqueness setting, and archived status.
- Re-reads and verifies after a concurrent-create conflict.
- Stops on permission/API errors or incompatible existing definitions.
- Never edits or archives an existing property.

The HubSpot OAuth app must have the required CRM deal-property schema read/write permissions. A permission failure is returned as a provisioning error; do not mark the portal ready.

**Integration status:** this module is a provisioning building block. The OAuth connection callback is not present in this repository, so automatic invocation during customer authorization still needs to be added in the repository/service that owns that callback. Until then, this module is not automatically executed for newly connected portals.

## Production execution

Run the complete sequential pipeline from the repository root:

```bash
./run_pipeline.sh
```

The runner uses one global lock and executes Stage A, Stage B, Stage C, Supabase lead synchronization, HubSpot deal processing, and SQLite reconciliation in order. A Stage A failure stops downstream processing; Stage B and Stage C campaign-level failures are reported while already completed work continues through downstream stages.

## Runtime state and configuration

The Git repository contains application code only. Keep these on the runtime machine and out of Git:

- `.env` and other credentials.
- `venv/` and installed Python dependencies.
- SQLite databases and SQLite journal files.
- `Content/` campaign JSON data.
- Logs, lock files, caches, and generated scraper artifacts.

The Raspberry Pi production checkout is `/home/pi/hubspot_tiktok`. GitHub `main` is the canonical source for application code. The Pi should deploy from `main`; only runtime state and secrets remain local.

## Development safeguards

Unit tests remain inside their owning stage directories. They are source-level safeguards, not separate runtime environments. There is no Weekend runner or parallel production pipeline.
