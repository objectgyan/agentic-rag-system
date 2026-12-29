"""PII detection and redaction: a port plus an offline regex adapter with validators.

Names and postal addresses are deliberately out of scope - regexes cannot find them. A
Presidio-style (NER) adapter plugs into the same ``find`` method.
"""

import re
from collections import Counter
from typing import Callable, List, Protocol, Sequence, Tuple

from app.services.rag.guardrails.normalize import variants


class PIIDetector(Protocol):
    def find(self, text: str, types: Sequence[str]) -> List[Tuple[str, int, int]]:
        """``(type, start, end)`` for each hit, as indexes into ``text``."""
        ...


def _digits(s: str) -> str:
    return "".join(str(int(c)) for c in s if c.isdigit())


def _luhn(number: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(number)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def _card(value: str) -> int:
    n = _digits(value)
    return len(value) if 13 <= len(n) <= 19 and n[0] in "23456" and _luhn(n) else 0


def _ssn(value: str) -> int:
    n = _digits(value)
    area, group, serial = n[:3], n[3:5], n[5:]
    valid = area not in ("000", "666") and area[0] != "9" and group != "00" and serial != "0000"
    return len(value) if valid else 0


def _sin(value: str) -> int:
    n = _digits(value)
    return len(value) if n[0] not in "08" and _luhn(n) else 0


def _iban(value: str) -> int:
    """Length of the valid IBAN at the start of ``value``: trailing words may have been swept in."""
    while value:
        compact = value.replace(" ", "")
        if 15 <= len(compact) <= 34:
            rearranged = compact[4:] + compact[:4]
            if int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1:
                return len(value)
        value = value.rpartition(" ")[0]
    return 0


def _phone(value: str) -> int:
    return len(value) if 8 <= len(_digits(value)) <= 15 else 0


def _any(value: str) -> int:
    return len(value)


# Checked in this order; an earlier type wins an overlap. Every repetition is bounded.
_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]", Callable[[str], int]], ...] = (
    ("email", re.compile(
        r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,254}@(?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,24}(?![A-Za-z0-9-])"
    ), _any),
    ("iban", re.compile(
        r"(?<![\w-])[A-Za-z]{2}\d{2}(?:(?: [A-Za-z0-9]{4}){2,7}(?: [A-Za-z0-9]{1,3})?|[A-Za-z0-9]{11,30})(?![\w-])"
    ), _iban),
    ("credit_card", re.compile(
        r"(?<![\w-])(?:\d{13,19}|\d{4}([ -])\d{4}\1\d{4}\1\d{1,4}(?:\1\d{1,3})?|\d{4}([ -])\d{6}\2\d{4,5})(?![\w-])"
    ), _card),
    ("us_ssn", re.compile(r"(?<![\w-])\d{3}([ -])\d{2}\1\d{4}(?![\w-])"), _ssn),
    ("ca_sin", re.compile(r"(?<![\w-])\d{3}([ -])\d{3}\1\d{3}(?![\w-])"), _sin),
    ("phone", re.compile(
        r"(?<![\w.-])(?:\+?1[ .-]?)?(?:\(\d{3}\)[ .-]?|\d{3}[ .-])\d{3}[ .-]\d{4}(?![\w-])(?!\.\d)"
    ), _any),
    ("phone", re.compile(
        r"(?<![\w.+-])\+\d{1,3}(?:[ .-]?\(\d{1,4}\))?[ .-]?\d{1,14}(?:[ .-]\d{1,12}){0,5}(?![\w%-])(?!\.\d)"
    ), _phone),
)


class RegexPIIDetector:
    def find(self, text: str, types: Sequence[str]) -> List[Tuple[str, int, int]]:
        return [hit for norm, index in variants(text) for hit in self._scan(norm, index, types)]

    def _scan(self, norm: str, index: List[int], types: Sequence[str]) -> List[Tuple[str, int, int]]:
        hits = []
        for kind, pattern, valid in _PATTERNS:
            if kind not in types:
                continue
            for m in pattern.finditer(norm):
                length = valid(m.group(0))
                if length:
                    hits.append((kind, index[m.start()], index[m.start() + length - 1] + 1))
        return hits


def redact(detector: PIIDetector, text: str, types: Sequence[str]) -> Tuple[str, Counter]:
    """``text`` with each hit replaced by ``[TYPE]``, and how many of each type were replaced."""
    merged: List[list] = []
    # Stable sort by start: at the same position the detector's earlier (more specific) hit wins.
    for kind, start, end in sorted(detector.find(text, types), key=lambda h: h[1]):
        if merged and start < merged[-1][2]:
            merged[-1][2] = max(merged[-1][2], end)  # an overlap is covered completely
        else:
            merged.append([kind, start, end])
    parts, last = [], 0
    for kind, start, end in merged:
        parts += [text[last:start], f"[{kind.upper()}]"]
        last = end
    return "".join(parts) + text[last:], Counter(kind for kind, _, _ in merged)
