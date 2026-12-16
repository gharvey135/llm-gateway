"""Pattern-based PII and secret redaction for anything the gateway logs.

This is a safety net for logs, not a data-loss-prevention system: it catches
common, well-formed patterns and will miss names, addresses and free-text
identifiers."""

from __future__ import annotations

import re

_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("API_KEY", re.compile(r"\b(?:sk|gw|pk|rk)-[A-Za-z0-9_\-]{12,}\b")),
    ("BEARER", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{12,}")),
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")),
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("CARD", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    ("PHONE", re.compile(r"(?<!\w)(?:\+?\d{1,3}[ .\-])?\(?\d{3}\)?[ .\-]?\d{3}[ .\-]?\d{4}(?!\w)")),
    ("IP", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
]


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def redact(text: str | None) -> str | None:
    if not text:
        return text
    for label, pattern in _PATTERNS:
        if label == "CARD":
            def _card(m: re.Match) -> str:
                digits = re.sub(r"\D", "", m.group(0))
                return "[REDACTED_CARD]" if 13 <= len(digits) <= 19 and _luhn_ok(digits) else m.group(0)

            text = pattern.sub(_card, text)
        else:
            text = pattern.sub(f"[REDACTED_{label}]", text)
    return text
