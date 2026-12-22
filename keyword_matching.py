"""Shared campaign keyword parsing and matching rules for Stages B and C."""

from __future__ import annotations

import re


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


def matching_keywords(text: str, keywords: list[str]) -> list[str]:
    """Match whole words or phrases, not arbitrary substrings."""
    folded = text.casefold()
    matched: list[str] = []
    for keyword in keywords:
        tokens = keyword.casefold().split()
        if not tokens:
            continue
        pattern = re.compile(
            r"(?<!\\w)" + r"\\s+".join(re.escape(token) for token in tokens) + r"(?!\\w)"
        )
        if pattern.search(folded):
            matched.append(keyword)
    return matched
