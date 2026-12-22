"""Shared campaign keyword parsing and matching rules for Stages B and C."""

from __future__ import annotations

import re
import unicodedata


def parse_keywords(raw: str | None) -> list[str]:
    """Parse comma/newline-separated keywords, preserving first-seen order."""
    if not raw:
        return []
    parts = re.split(r"[,\r\n]+", str(raw))
    result: list[str] = []
    seen: set[str] = set()
    for part in parts:
        keyword = part.strip()
        key = keyword.casefold()
        if keyword and key not in seen:
            seen.add(key)
            result.append(keyword)
    return result


def _normalize_for_matching(value: str) -> str:
    """Apply the standalone filter's Unicode, case, and whitespace rules."""
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def matching_keywords(text: str, keywords: list[str]) -> list[str]:
    """Match configured words/phrases as normalized literal substrings.

    Punctuation and emoji remain literal. Matching is case-insensitive,
    Unicode NFKC-normalized, and tolerant of repeated whitespace.
    """
    normalized_text = _normalize_for_matching(text)
    matched: list[str] = []
    for keyword in keywords:
        normalized_keyword = _normalize_for_matching(keyword)
        if normalized_keyword and normalized_keyword in normalized_text:
            matched.append(keyword)
    return matched
