"""Tests for strict reply-pagination metadata parsing."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from run_mercedes_keyword_test import parse_has_more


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
