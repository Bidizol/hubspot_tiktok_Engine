from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx

from stage_cd_ingest.hubspot_deal_worker import (
    DuplicateDealError,
    HubSpotAPIError,
    HubSpotDealsAPI,
    HUBSPOT_MIN_REQUEST_INTERVAL_SECONDS,
    HUBSPOT_SEARCH_MIN_REQUEST_INTERVAL_SECONDS,
    build_deal_properties,
    fetch_active_campaign_ids,
    process_claimed_lead,
    run_worker,
)
from stage_cd_ingest.hubspot_oauth import (
    HubSpotTokenProvider,
    OAUTH_TOKEN_URL,
    decrypt_token_blob,
    encrypt_token_blob,
)


TEST_LEAD = {
    "lead_id": "00000000-0000-0000-0000-000000000001",
    "campaign_id": "00000000-0000-0000-0000-000000000002",
    "external_id": "a" * 32,
    "portal_id": "147632266",
    "tiktok_username": "frostbite0degree",
    "comment_text": "I want to buy this",
    "matched_keyword": "buy",
    "retry_count": 0,
    "claim_token": "00000000-0000-0000-0000-000000000003",
    "campaign_name": "Colorless Nike",
    "campaign_url": "https://www.tiktok.com/@brand/video/123",
}


class FakeResponse:
    def __init__(self, data):
        self.data = data


class FakeRPC:
    def __init__(self, data=True):
        self.data = data

    def execute(self):
        return self


class FakeSupabase:
    def __init__(self):
        self.calls = []

    def rpc(self, name, args):
        self.calls.append((name, args))
        return FakeRPC(True)


class FakeTokenProvider:
    def get_access_token(self, portal_id):
        self.portal_id = portal_id
        return "test-access-token"


class FakeDealsAPI:
    def __init__(self, searches=None, create_result="deal-123", create_error=None):
        self.searches = list(searches or [])
        self.create_result = create_result
        self.create_error = create_error
        self.create_calls = 0
        self.search_calls = 0
        self.last_properties = None

    def find_by_external_id(self, token, external_id):
        self.search_calls += 1
        if self.searches:
            return self.searches.pop(0)
        return []

    def create(self, token, properties):
        self.create_calls += 1
        self.last_properties = properties
        if self.create_error:
            raise self.create_error
        return self.create_result


class HubSpotRequestPacingTests(unittest.TestCase):
    def test_search_requests_use_the_stricter_interval(self):
        now = [0.0]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        api = HubSpotDealsAPI(http_client=object(), sleep=sleep, monotonic=lambda: now[0])
        api._pace(HUBSPOT_MIN_REQUEST_INTERVAL_SECONDS)
        api._pace(HUBSPOT_SEARCH_MIN_REQUEST_INTERVAL_SECONDS)
        self.assertAlmostEqual(sleeps[0], HUBSPOT_SEARCH_MIN_REQUEST_INTERVAL_SECONDS)

    def test_general_requests_keep_the_general_interval(self):
        now = [0.0]
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        api = HubSpotDealsAPI(http_client=object(), sleep=sleep, monotonic=lambda: now[0])
        api._pace(HUBSPOT_MIN_REQUEST_INTERVAL_SECONDS)
        api._pace(HUBSPOT_MIN_REQUEST_INTERVAL_SECONDS)
        self.assertAlmostEqual(sleeps[0], HUBSPOT_MIN_REQUEST_INTERVAL_SECONDS)


class DealPayloadTests(unittest.TestCase):
    def test_builds_requested_description_order_and_labels(self):
        properties = build_deal_properties(TEST_LEAD)
        self.assertEqual(properties["dealname"], "TikTok Lead: (@frostbite0degree)")
        self.assertEqual(properties["pipeline"], "default")
        self.assertEqual(properties["dealstage"], "appointmentscheduled")
        self.assertEqual(properties["amount"], "0")
        self.assertEqual(
            properties["description"],
            "Campaign: Colorless Nike\n"
            "Video: https://www.tiktok.com/@brand/video/123\n"
            "User: frostbite0degree\n"
            "Keywords: buy\n"
            "User Comment: I want to buy this\n"
            "Reply back: ↗ https://www.tiktok.com/@frostbite0degree",
        )
        self.assertEqual(properties["tiktok_lead_external_id"], "a" * 32)
        self.assertEqual(properties["tiktok_lead_external_id_unique"], "a" * 32)

    def test_strips_single_leading_at_sign(self):
        lead = {**TEST_LEAD, "tiktok_username": "@frostbite0degree"}
        properties = build_deal_properties(lead)
        self.assertEqual(properties["dealname"], "TikTok Lead: (@frostbite0degree)")
        self.assertIn("Reply back: ↗ https://www.tiktok.com/@frostbite0degree", properties["description"])

    def test_rejects_missing_or_invalid_username(self):
        for username in ("", "unknown:user", "bad/name", "@", "a" * 25):
            with self.subTest(username=username):
                with self.assertRaises(ValueError):
                    build_deal_properties({**TEST_LEAD, "tiktok_username": username})

    def test_rejects_invalid_external_id_and_empty_comment(self):
        with self.assertRaises(ValueError):
            build_deal_properties({**TEST_LEAD, "external_id": "not-a-stable-id"})
        with self.assertRaises(ValueError):
            build_deal_properties({**TEST_LEAD, "comment_text": "  "})


class DealProcessingTests(unittest.TestCase):
    def setUp(self):
        self.sb = FakeSupabase()
        self.tokens = FakeTokenProvider()

    def test_existing_deal_is_adopted_without_creating_another(self):
        api = FakeDealsAPI(searches=[[{"id": "existing-deal"}]])
        result = process_claimed_lead(self.sb, TEST_LEAD, self.tokens, api)
        self.assertEqual(result, "recovered")
        self.assertEqual(api.create_calls, 0)
        self.assertEqual(self.sb.calls[0][0], "complete_comment_lead")
        self.assertEqual(self.sb.calls[0][1]["p_hubspot_deal_id"], "existing-deal")

    def test_new_deal_uses_stable_property_and_completes_claim(self):
        api = FakeDealsAPI(searches=[[]], create_result="new-deal")
        result = process_claimed_lead(self.sb, TEST_LEAD, self.tokens, api)
        self.assertEqual(result, "created")
        self.assertEqual(api.create_calls, 1)
        self.assertEqual(api.last_properties["tiktok_lead_external_id"], "a" * 32)
        self.assertEqual(api.last_properties["tiktok_lead_external_id_unique"], "a" * 32)
        self.assertEqual(self.sb.calls[-1][0], "complete_comment_lead")
        self.assertEqual(self.sb.calls[-1][1]["p_hubspot_deal_id"], "new-deal")

    def test_unique_property_conflict_recovers_existing_deal_without_retry(self):
        api = FakeDealsAPI(
            searches=[[], [{"id": "concurrent-create-won"}]],
            create_error=HubSpotAPIError(409, "unique property conflict"),
        )
        result = process_claimed_lead(self.sb, TEST_LEAD, self.tokens, api)
        self.assertEqual(result, "recovered")
        self.assertEqual(api.create_calls, 1)
        self.assertEqual(api.search_calls, 2)
        self.assertEqual(self.sb.calls[-1][0], "complete_comment_lead")
        self.assertEqual(self.sb.calls[-1][1]["p_hubspot_deal_id"], "concurrent-create-won")

    def test_unique_property_conflict_without_visible_match_schedules_retry(self):
        api = FakeDealsAPI(
            searches=[[], []],
            create_error=HubSpotAPIError(409, "unique property conflict"),
        )
        result = process_claimed_lead(self.sb, TEST_LEAD, self.tokens, api)
        self.assertEqual(result, "retry")
        self.assertEqual(api.create_calls, 1)
        self.assertEqual(api.search_calls, 2)
        self.assertEqual(self.sb.calls[-1][0], "fail_comment_lead")
        self.assertEqual(self.sb.calls[-1][1]["p_retry_seconds"], 30)
        self.assertFalse(self.sb.calls[-1][1]["p_permanent"])

    def test_uncertain_timeout_searches_for_deal_and_does_not_recreate(self):
        api = FakeDealsAPI(
            searches=[[], [{"id": "created-before-timeout"}]],
            create_error=httpx.ReadTimeout("request timed out"),
        )
        result = process_claimed_lead(self.sb, TEST_LEAD, self.tokens, api)
        self.assertEqual(result, "recovered")
        self.assertEqual(api.create_calls, 1)
        self.assertEqual(api.search_calls, 2)
        self.assertEqual(self.sb.calls[-1][0], "complete_comment_lead")

    def test_uncertain_timeout_without_search_match_schedules_retry(self):
        api = FakeDealsAPI(searches=[[], []], create_error=httpx.ReadTimeout("request timed out"))
        result = process_claimed_lead(self.sb, TEST_LEAD, self.tokens, api)
        self.assertEqual(result, "retry")
        self.assertEqual(api.create_calls, 1)
        self.assertEqual(api.search_calls, 2)
        self.assertEqual(self.sb.calls[-1][0], "fail_comment_lead")
        self.assertFalse(self.sb.calls[-1][1]["p_permanent"])

    def test_429_schedules_retry_without_sleeping_or_replaying_create(self):
        api = FakeDealsAPI(searches=[[]], create_error=HubSpotAPIError(429, "rate limited", retry_after=47.2))
        result = process_claimed_lead(self.sb, TEST_LEAD, self.tokens, api)
        self.assertEqual(result, "retry")
        self.assertEqual(api.create_calls, 1)
        self.assertEqual(self.sb.calls[-1][0], "fail_comment_lead")
        self.assertEqual(self.sb.calls[-1][1]["p_retry_seconds"], 48)
        self.assertFalse(self.sb.calls[-1][1]["p_permanent"])

    def test_429_without_retry_after_uses_bounded_backoff(self):
        api = FakeDealsAPI(searches=[[]], create_error=HubSpotAPIError(429, "rate limited"))
        result = process_claimed_lead(self.sb, TEST_LEAD, self.tokens, api)
        self.assertEqual(result, "retry")
        self.assertEqual(self.sb.calls[-1][1]["p_retry_seconds"], 1)

    def test_search_429_schedules_retry_before_any_create(self):
        class SearchRateLimitedAPI(FakeDealsAPI):
            def find_by_external_id(self, token, external_id):
                self.search_calls += 1
                raise HubSpotAPIError(429, "search rate limited", retry_after=47.2)

        api = SearchRateLimitedAPI()
        result = process_claimed_lead(self.sb, TEST_LEAD, self.tokens, api)
        self.assertEqual(result, "retry")
        self.assertEqual(api.create_calls, 0)
        self.assertEqual(self.sb.calls[-1][1]["p_retry_seconds"], 48)

    def test_http_error_preserves_hubspot_response_body_and_endpoint(self):
        from stage_cd_ingest.hubspot_deal_worker import _response_error

        response = httpx.Response(
            400,
            json={
                "status": "error",
                "message": "Property values were not valid",
                "category": "VALIDATION_ERROR",
            },
            request=httpx.Request(
                "POST",
                "https://api.hubapi.com/crm/2026-09/objects/deals/search",
            ),
        )
        error = _response_error(response)
        self.assertEqual(error.status_code, 400)
        self.assertIn("/crm/2026-09/objects/deals/search", str(error))
        self.assertIn("Property values were not valid", str(error))
        self.assertIn("VALIDATION_ERROR", str(error))

    def test_http_date_retry_after_is_parsed(self):
        from stage_cd_ingest.hubspot_deal_worker import _response_error
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=90)
        response = httpx.Response(
            429,
            headers={"Retry-After": format_datetime(retry_at, usegmt=True)},
            request=httpx.Request("POST", "https://api.hubapi.com/test"),
        )
        error = _response_error(response)
        self.assertIsNotNone(error.retry_after)
        self.assertGreaterEqual(error.retry_after, 88)
        self.assertLessEqual(error.retry_after, 90)

    def test_multiple_matching_deals_are_failed_for_manual_review(self):
        api = FakeDealsAPI(searches=[[{"id": "deal-1"}, {"id": "deal-2"}]])
        result = process_claimed_lead(self.sb, TEST_LEAD, self.tokens, api)
        self.assertEqual(result, "failed")
        self.assertEqual(api.create_calls, 0)
        self.assertEqual(self.sb.calls[-1][0], "fail_comment_lead")
        self.assertTrue(self.sb.calls[-1][1]["p_permanent"])

    def test_invalid_username_is_failed_without_hubspot_calls(self):
        api = FakeDealsAPI()
        lead = {**TEST_LEAD, "tiktok_username": "unknown:user"}
        result = process_claimed_lead(self.sb, lead, self.tokens, api)
        self.assertEqual(result, "failed")
        self.assertEqual(api.search_calls, 0)
        self.assertEqual(api.create_calls, 0)
        self.assertTrue(self.sb.calls[-1][1]["p_permanent"])


class SequentialClaimTests(unittest.TestCase):
    def test_worker_claims_one_lead_only_when_ready_for_each_lead(self):
        class QueueSupabase:
            def __init__(self):
                self.pending = [
                    {**TEST_LEAD, "lead_id": "lead-1", "claim_token": "claim-1"},
                    {**TEST_LEAD, "lead_id": "lead-2", "claim_token": "claim-2"},
                ]
                self.claim_sizes = []

            def rpc(self, name, args):
                if name == "claim_comment_leads":
                    self.claim_sizes.append(args["p_limit"])
                    row = self.pending.pop(0) if self.pending else None
                    return FakeRPC([row] if row else [])
                return FakeRPC(True)

        sb = QueueSupabase()
        api = FakeDealsAPI(searches=[[], []])
        result = run_worker(sb, FakeTokenProvider(), api, limit=2, lease_seconds=300)
        self.assertEqual(sb.claim_sizes, [1, 1])
        self.assertEqual(result["claimed"], 2)
        self.assertEqual(result["created"], 2)


class ActiveCampaignFilterTests(unittest.TestCase):
    def test_expired_campaigns_are_excluded_from_preview(self):
        now = datetime.now(timezone.utc)
        rows = [
            {"id": "unexpired", "expire_date": (now + timedelta(days=1)).isoformat()},
            {"id": "expired", "expire_date": (now - timedelta(days=1)).isoformat()},
            {"id": "no-expiry", "expire_date": None},
        ]

        class CampaignQuery:
            def select(self, _columns):
                return self

            def eq(self, _key, _value):
                return self

            def is_(self, _key, _value):
                return self

            def range(self, _start, _end):
                return self

            def execute(self):
                return FakeResponse(rows)

        class CampaignSupabase:
            def table(self, _name):
                return CampaignQuery()

        self.assertEqual(
            fetch_active_campaign_ids(CampaignSupabase()),
            {"unexpired", "no-expiry"},
        )


class FakeTableQuery:
    def __init__(self, row):
        self.row = row

    def select(self, _columns):
        return self

    def eq(self, _key, _value):
        return self

    def maybe_single(self):
        return self

    def execute(self):
        return FakeResponse(self.row)


class FakeOAuthSupabase:
    def __init__(self, refresh_blob):
        self.account = {
            "access_token": encrypt_token_blob("old-access", "test-key"),
            "refresh_token": refresh_blob,
            "expires_at": "2026-01-01T00:00:00+00:00",
            "token_version": 1,
            "encryption_key_version": 1,
            "is_refreshing": False,
            "refresh_started_at": None,
        }
        self.saved_args = None
        self.released = False

    def table(self, _name):
        return FakeTableQuery(self.account)

    def rpc(self, name, args):
        if name == "claim_hubspot_token_refresh":
            return FakeRPC([{
                "current_token_version": 1,
                "access_token": self.account["access_token"],
                "refresh_token": self.account["refresh_token"],
                "expires_at": self.account["expires_at"],
                "encryption_key_version": 1,
                "refresh_lease_started_at": "2026-12-07T00:00:00+00:00",
            }])
        if name == "save_hubspot_refreshed_tokens":
            self.saved_args = args
            return FakeRPC(True)
        if name == "release_hubspot_token_refresh":
            self.released = True
            return FakeRPC(True)
        raise AssertionError(f"Unexpected RPC: {name}")


class FakeOAuthHTTP:
    def __init__(self):
        self.url = None
        self.data = None

    def post(self, url, **kwargs):
        self.url = url
        self.data = kwargs["data"]
        return OAuthHTTPResponse()


class OAuthHTTPResponse:
    status_code = 200

    def json(self):
        return {
            "access_token": "new-access",
            "refresh_token": "rotated-refresh",
            "expires_in": 1800,
        }


class OAuthTokenTests(unittest.TestCase):
    def test_encryption_format_is_compatible_with_existing_aes_gcm_storage(self):
        blob = encrypt_token_blob("token-value", "test-key")
        self.assertEqual(decrypt_token_blob(blob, "test-key"), "token-value")
        self.assertEqual(decrypt_token_blob(blob["encrypted"], "test-key"), "token-value")

    def test_refresh_uses_date_versioned_endpoint_and_persists_rotated_tokens(self):
        sb = FakeOAuthSupabase(encrypt_token_blob("old-refresh", "test-key"))
        http = FakeOAuthHTTP()
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        provider = HubSpotTokenProvider(
            sb,
            client_id="client-id",
            client_secret="client-secret",
            encryption_key="test-key",
            http_client=http,
            sleep=lambda _: None,
            clock=lambda: now,
        )
        token = provider.get_access_token("147632266")
        self.assertEqual(token, "new-access")
        self.assertEqual(http.url, OAUTH_TOKEN_URL)
        self.assertTrue(http.url.endswith("/oauth/2026-03/token"))
        self.assertEqual(http.data["grant_type"], "refresh_token")
        self.assertEqual(http.data["refresh_token"], "old-refresh")
        saved = sb.saved_args
        self.assertEqual(decrypt_token_blob(saved["p_access_token"], "test-key"), "new-access")
        self.assertEqual(decrypt_token_blob(saved["p_refresh_token"], "test-key"), "rotated-refresh")
        self.assertEqual(saved["p_expected_token_version"], 1)
        self.assertEqual(saved["p_expected_refresh_started_at"], "2026-12-07T00:00:00+00:00")
        self.assertEqual(saved["p_expires_at"], "2026-12-07T00:30:00+00:00")
        self.assertFalse(sb.released)


if __name__ == "__main__":
    unittest.main()
