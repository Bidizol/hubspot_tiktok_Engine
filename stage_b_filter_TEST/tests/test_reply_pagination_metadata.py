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



def test_reply_parent_is_scheduled_once_per_unique_comment_id():
    scheduled = set()

    assert should_schedule_reply_parent("parent-123", scheduled) is True
    assert should_schedule_reply_parent("parent-123", scheduled) is False
    assert should_schedule_reply_parent(" parent-123 ", scheduled) is False
    assert scheduled == {"parent-123"}


@pytest.mark.parametrize("value", [None, "", "   "])
def test_reply_parent_without_id_is_not_scheduled(value):
    assert should_schedule_reply_parent(value, set()) is False
