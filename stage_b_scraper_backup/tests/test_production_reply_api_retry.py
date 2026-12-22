"""Bounded TikTok reply endpoint application-response retry tests."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "stage_b_scraper"))

from platform_adapters.tiktok import TikTokAdapter


class FakeTransport:
    proxy_url = None
    max_retries = 2

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def request_with_retry(self, *args, **kwargs):
        self.calls += 1
        if not self.responses:
            raise AssertionError("Unexpected additional HTTP request")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return SimpleNamespace(status_code=200, json_data=item)


class FakeRetryBudget:
    def __init__(self, allow=True):
        self.allow = allow
        self.consumed = []
        self.remaining = 5.0

    def consume_retry(self, component, error_code):
        self.consumed.append((component, error_code))
        return self.allow

    def remaining_seconds(self):
        return self.remaining


def success_payload():
    return {
        "status_code": 0,
        "comments": [{"cid": "reply-1", "text": "A reply"}],
        "has_more": False,
        "cursor": 20,
        "total": 1,
    }


def make_adapter(responses, *, retries=3, budget=None):
    transport = FakeTransport(responses)
    adapter = TikTokAdapter(
        transport=transport,
        video_id="123456789",
        run_id="production-reply-retry-test",
        retry_budget=budget,
        max_api_response_retries=retries,
    )
    return adapter, transport


def test_reply_api_application_error_retries_and_then_succeeds(monkeypatch):
    monkeypatch.setattr("platform_adapters.tiktok.time.sleep", lambda _: None)
    monkeypatch.setattr("platform_adapters.tiktok.random.uniform", lambda low, high: 0.5)
    budget = FakeRetryBudget()
    adapter, transport = make_adapter([{"status_code": 8}, success_payload()], budget=budget)

    result = adapter.fetch_reply_page(
        parent_comment_id="parent-1", cursor=0, token="test-token"
    )

    assert result["error"] is None
    assert result["comments"][0]["cid"] == "reply-1"
    assert transport.calls == 2
    assert budget.consumed == [("api_response", "TIKTOK_REPLY_APPLICATION_STATUS")]


def test_reply_api_application_error_stops_at_attempt_limit(monkeypatch):
    monkeypatch.setattr("platform_adapters.tiktok.time.sleep", lambda _: None)
    monkeypatch.setattr("platform_adapters.tiktok.random.uniform", lambda low, high: 0.5)
    adapter, transport = make_adapter(
        [{"status_code": 8}, {"status_code": 8}, {"status_code": 8}, success_payload()],
        retries=3,
    )

    result = adapter.fetch_reply_page(
        parent_comment_id="parent-1", cursor=0, token="test-token"
    )

    assert result["error"] == "api_error"
    assert result["retry_exhausted"] is True
    assert result["api_attempts"] == 3
    assert transport.calls == 3


def test_retry_budget_exhaustion_stops_reply_retries(monkeypatch):
    monkeypatch.setattr("platform_adapters.tiktok.time.sleep", lambda _: None)
    budget = FakeRetryBudget(allow=False)
    adapter, transport = make_adapter([{"status_code": 8}, success_payload()], budget=budget)

    result = adapter.fetch_reply_page(
        parent_comment_id="parent-1", cursor=0, token="test-token"
    )

    assert result["error"] == "api_error"
    assert result["retry_exhausted"] is True
    assert result["api_attempts"] == 1
    assert transport.calls == 1
    assert budget.consumed == [("api_response", "TIKTOK_REPLY_APPLICATION_STATUS")]


def test_invalid_reply_schema_is_not_retried(monkeypatch):
    monkeypatch.setattr("platform_adapters.tiktok.time.sleep", lambda _: None)
    adapter, transport = make_adapter(
        [{"status_code": 0, "comments": "not-a-list"}, success_payload()]
    )

    result = adapter.fetch_reply_page(
        parent_comment_id="parent-1", cursor=0, token="test-token"
    )

    assert result["error"] == "comments_field_invalid"
    assert transport.calls == 1
