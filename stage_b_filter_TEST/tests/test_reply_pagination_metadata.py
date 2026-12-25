"""Tests for strict reply-pagination metadata parsing."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run_mercedes_keyword_test import parse_has_more, should_schedule_reply_parent


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        (1, True),
        (0, False),
        ("1", True),
        ("0", False),
        ("true", True),
        ("TRUE", True),
        (" True ", True),
        ("false", False),
        ("FALSE", False),
        (" False ", False),
    ],
)
def test_parse_has_more_accepts_explicit_supported_values(value, expected):
    assert parse_has_more(value) is expected


@pytest.mark.parametrize("value", [None, "", " ", "yes", "no", 2, -1, 1.0, [], {}])
def test_parse_has_more_rejects_missing_or_invalid_values(value):
    with pytest.raises(ValueError, match="invalid has_more"):
        parse_has_more(value)



def test_reply_parent_is_scheduled_once_while_running_or_after_success():
    states = {}

    assert should_schedule_reply_parent("parent-123", states) is True
    assert states == {"parent-123": "scheduled"}
    assert should_schedule_reply_parent("parent-123", states) is False

    states["parent-123"] = "complete"
    assert should_schedule_reply_parent(" parent-123 ", states) is False


def test_failed_reply_parent_can_be_retried():
    states = {"parent-123": "scheduled"}
    states.pop("parent-123")

    assert should_schedule_reply_parent("parent-123", states) is True
    assert states == {"parent-123": "scheduled"}


@pytest.mark.parametrize("value", [None, "", "   "])
def test_reply_parent_without_id_is_not_scheduled(value):
    assert should_schedule_reply_parent(value, {}) is False
