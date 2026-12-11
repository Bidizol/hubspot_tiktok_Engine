from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from stage_cd_ingest.migrate_stage_c import migrate
from stage_cd_ingest.sync_leads_to_supabase import run_sync


class FakeResponse:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table_name = table
        self.columns = "*"
        self.filters = {}
        self.ranges = None
        self.external_ids = None
        self.payload = None

    def select(self, columns):
        self.columns = columns
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def is_(self, key, value):
        self.filters[key] = None if value == "null" else value
        return self

    def range(self, start, end):
        self.ranges = (start, end)
        return self

    def in_(self, key, values):
        if key == "external_id":
            self.external_ids = set(values)
        return self

    def upsert(self, payload, **kwargs):
        self.payload = payload
        self.upsert_options = kwargs
        return self

    def execute(self):
        if self.client.fail_upsert and self.payload is not None:
            raise RuntimeError("simulated Supabase outage")
        if self.table_name == "campaigns":
            data = [
                row for row in self.client.campaigns
                if all(row.get(k) == v for k, v in self.filters.items())
            ]
            if self.ranges:
                start, end = self.ranges
                data = data[start:end + 1]
            return FakeResponse(data)
        if self.table_name == "comment_leads":
            if self.payload is not None:
                self.client.last_upsert_options = self.upsert_options
                for item in self.payload:
                    existing = next(
                        (r for r in self.client.leads
                         if r["campaign_id"] == item["campaign_id"]
                         and r["external_id"] == item["external_id"]),
                        None,
                    )
                    if existing is None:
                        self.client.leads.append({
                            **item,
                            "id": f"remote-{len(self.client.leads) + 1}",
                            "deal_status": "pending",
                            "hubspot_deal_id": None,
                            "processed_at": None,
                        })
                return FakeResponse([])
            if self.external_ids is not None and self.client.hide_verification:
                return FakeResponse([])
            data = [
                row for row in self.client.leads
                if all(row.get(k) == v for k, v in self.filters.items())
                and (self.external_ids is None or row["external_id"] in self.external_ids)
            ]
            return FakeResponse(data)
        raise AssertionError(f"Unexpected table {self.table_name}")


class FakeSupabase:
    def __init__(self):
        self.campaigns = [{"id": "campaign-1", "status": "active", "deleted_at": None}]
        self.leads = []
        self.fail_upsert = False
        self.hide_verification = False
        self.last_upsert_options = None

    def table(self, name):
        return FakeQuery(self, name)


class LeadSyncTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "test.db"
        conn = sqlite3.connect(self.db)
        conn.executescript("""
            CREATE TABLE campaigns_sync (
                campaign_id TEXT PRIMARY KEY, portal_id TEXT NOT NULL,
                name TEXT NOT NULL, url TEXT NOT NULL, keywords TEXT,
                expire_date TEXT, status TEXT, deleted_at TEXT,
                created_at TEXT, updated_at TEXT,
                total_comments_count INTEGER NOT NULL DEFAULT 0,
                synced_at TEXT NOT NULL, removed_at TEXT,
                scrape_status TEXT, scrape_output_file TEXT
            );
            CREATE TABLE metrics_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL, url TEXT NOT NULL, status TEXT NOT NULL,
                comment_count INTEGER, error TEXT
            );
            PRAGMA user_version = 1;
        """)
        conn.execute("""
            INSERT INTO campaigns_sync
              (campaign_id, portal_id, name, url, status, synced_at, deleted_at, removed_at)
            VALUES ('campaign-1', 'portal-1', 'Test campaign',
                    'https://www.tiktok.com/@demo/video/1', 'active', 'now', NULL, NULL)
        """)
        conn.commit()
        conn.close()
        self.assertEqual(migrate(self.db, apply=True), 0)
        self.add_local_lead()

    def tearDown(self):
        self.temp.cleanup()

    def connect(self):
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        return conn

    def add_local_lead(self):
        conn = self.connect()
        conn.execute("""
            INSERT INTO comment_leads (
                campaign_id, external_id, portal_id, tiktok_username,
                comment_text, matched_keyword, sync_status, deal_status,
                created_at, updated_at
            ) VALUES (
                'campaign-1', 'external-1', 'portal-1', 'buyer',
                'I want to buy', 'buy', 'pending', 'pending', '2026-12-07T00:00:00+00:00',
                '2026-12-07T00:00:00+00:00'
            )
        """)
        conn.commit()
        conn.close()

    def local_row(self):
        conn = self.connect()
        try:
            return dict(conn.execute("SELECT * FROM comment_leads").fetchone())
        finally:
            conn.close()

    def test_preview_performs_no_remote_or_local_writes(self):
        sb = FakeSupabase()
        conn = self.connect()
        try:
            result = run_sync(conn, sb, apply=False)
            self.assertEqual(result["eligible_local_leads"], 1)
            self.assertEqual(result["batches"], 1)
            self.assertEqual(sb.leads, [])
            self.assertEqual(self.local_row()["sync_status"], "pending")
        finally:
            conn.close()

    def test_sync_inserts_and_marks_only_after_remote_verification(self):
        sb = FakeSupabase()
        conn = self.connect()
        try:
            result = run_sync(conn, sb, apply=True)
            local = self.local_row()
            self.assertEqual(result["verified_synced"], 1)
            self.assertEqual(local["sync_status"], "synced")
            self.assertEqual(local["supabase_lead_id"], "remote-1")
            self.assertEqual(sb.last_upsert_options["on_conflict"], "campaign_id,external_id")
            self.assertTrue(sb.last_upsert_options["ignore_duplicates"])
            self.assertEqual(sb.leads[0]["deal_status"], "pending")
        finally:
            conn.close()

    def test_existing_remote_deal_state_is_never_overwritten(self):
        sb = FakeSupabase()
        sb.leads.append({
            "id": "existing-remote-id", "campaign_id": "campaign-1",
            "external_id": "external-1", "deal_status": "created",
            "hubspot_deal_id": "deal-123", "processed_at": "2026-12-07T00:00:00+00:00",
        })
        conn = self.connect()
        try:
            result = run_sync(conn, sb, apply=True)
            local = self.local_row()
            self.assertEqual(result["verified_synced"], 1)
            self.assertEqual(local["supabase_lead_id"], "existing-remote-id")
            self.assertEqual(sb.leads[0]["deal_status"], "created")
            self.assertEqual(sb.leads[0]["hubspot_deal_id"], "deal-123")
        finally:
            conn.close()

    def test_remote_inactive_campaign_is_not_uploaded(self):
        sb = FakeSupabase()
        sb.campaigns[0]["status"] = "expired"
        conn = self.connect()
        try:
            result = run_sync(conn, sb, apply=True)
            self.assertEqual(result["eligible_local_leads"], 0)
            self.assertEqual(sb.leads, [])
            self.assertEqual(self.local_row()["sync_status"], "pending")
        finally:
            conn.close()

    def test_unverified_remote_row_remains_pending(self):
        sb = FakeSupabase()
        sb.hide_verification = True
        conn = self.connect()
        try:
            result = run_sync(conn, sb, apply=True)
            local = self.local_row()
            self.assertEqual(result["verified_synced"], 0)
            self.assertEqual(local["sync_status"], "pending")
            self.assertIsNone(local["supabase_lead_id"])
            self.assertEqual(local["sync_attempts"], 1)
            self.assertIn("verification", local["last_error"])
        finally:
            conn.close()

    def test_failed_upload_remains_pending_and_is_scheduled_for_retry(self):
        sb = FakeSupabase()
        sb.fail_upsert = True
        conn = self.connect()
        try:
            result = run_sync(conn, sb, apply=True)
            local = self.local_row()
            self.assertEqual(result["verified_synced"], 0)
            self.assertEqual(local["sync_status"], "pending")
            self.assertEqual(local["sync_attempts"], 1)
            self.assertIsNotNone(local["next_retry_at"])
            self.assertIn("simulated Supabase outage", local["last_error"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
