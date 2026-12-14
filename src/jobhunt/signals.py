"""Reading pay and visa sponsorship out of a posting's text (spec section 18.1).

These are readings of text, not facts. They are shown with their evidence, the AI confirms or
corrects them, and they only narrow a list. Both functions are pure: text in, answer out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Verdict = Literal["yes", "no", "mixed", "unknown"]
VERDICTS: tuple[str, ...] = ("yes", "no", "mixed", "unknown")

PAY_MIN_YEARLY = 20_000
PAY_MAX_YEARLY = 2_000_000
HOURS_PER_YEAR = 2080
_EVIDENCE_CHARS = 240


@dataclass(frozen=True)
class Pay:
    low: int  # yearly USD
    high: int
    ranges: int  # how many ranges the text had; low and high span all of them
    excerpt: str


@dataclass(frozen=True)
class Sponsorship:
    verdict: Verdict
    evidence: str  # the sentence(s) the verdict rests on; empty for "unknown"


# ---- pay ----------------------------------------------------------------------------------

_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_RANGE = re.compile(
    rf"(?P<pre>[A-Za-z]{{0,3}})\$\s?(?P<a>{_NUMBER})\s?(?P<ak>[kK])?"
    rf"\s*(?:-|–|—|\bto\b)\s*"
    rf"\$?\s?(?P<b>{_NUMBER})\s?(?P<bk>[kK])?",
)
_PAY_WORDS = re.compile(
    r"salary|compensation|\bpay\b|\bbase\b|range|annual|wage|\bote\b|earn", re.IGNORECASE
)
_PAY_UNITS_AFTER = re.compile(
    r"usd|per\s+year|/\s?yr|/\s?year|annually|a\s+year|per\s+annum|per\s+hour|/\s?hr|/\s?hour"
    r"|hourly|an\s+hour",
    re.IGNORECASE,
)
_NOT_BASE_PAY = re.compile(r"bonus|equity|stock|funding|raised|revenue|valuation|signing", re.I)
_HOURLY = re.compile(r"per\s+hour|/\s?hr|/\s?hour|hourly|an\s+hour", re.IGNORECASE)
_OTHER_CURRENCY = re.compile(r"^\s*(?:cad|cdn|aud|eur|gbp|mxn|inr|nzd|sgd|chf)\b", re.IGNORECASE)
_BIG_UNIT = re.compile(r"^\s?(?:[mb]\b|million|billion)", re.IGNORECASE)


def _to_float(text: str) -> float:
    return float(text.replace(",", ""))


def extract_pay(text: str) -> Pay | None:
    """The explicit yearly USD pay range in `text`, or None if there is no clear one."""
    found: list[tuple[int, int, str]] = []
    for match in _RANGE.finditer(text):
        prefix = match.group("pre").upper()
        if prefix and prefix != "US":  # "CA$", "A$" and the like are not plain US dollars
            continue
        before = text[max(0, match.start() - 150) : match.start()]
        after = text[match.end() : match.end() + 40]
        if _BIG_UNIT.match(after) or _OTHER_CURRENCY.match(after):
            continue
        if _NOT_BASE_PAY.search(text[max(0, match.start() - 40) : match.start()]):
            continue
        if not (_PAY_WORDS.search(before) or _PAY_UNITS_AFTER.search(after)):
            continue

        low, high = _to_float(match.group("a")), _to_float(match.group("b"))
        a_k, b_k = bool(match.group("ak")), bool(match.group("bk"))
        if b_k and not a_k and low < 1000:  # "$120 - 150K" means both are thousands
            a_k = True
        if a_k:
            low *= 1000
        if b_k:
            high *= 1000
        if _HOURLY.search(after[:30]):
            low, high = low * HOURS_PER_YEAR, high * HOURS_PER_YEAR
        if not (PAY_MIN_YEARLY <= low <= high <= PAY_MAX_YEARLY):
            continue
        around = text[max(0, match.start() - 30) : match.end() + 30]
        found.append((round(low), round(high), " ".join(around.split())))
    if not found:
        return None
    return Pay(
        low=min(f[0] for f in found),
        high=max(f[1] for f in found),
        ranges=len(found),
        excerpt=found[0][2],
    )


# ---- sponsorship --------------------------------------------------------------------------

_VISA_CONTEXT = re.compile(
    r"visa|sponsorship|immigration|h-?1b|work authori[sz]ation|work permit|green card"
    r"|authori[sz]ed to work|employment[- ]based",
    re.IGNORECASE,
)
_REFUSALS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # "unable to / do not / cannot ... sponsor" (up to three words between)
        r"(?:unable|not able|aren't able|isn't able|cannot|can't|can not|won't|will not|"
        r"do not|don't|does not|doesn't|not)\s+(?:\w+\s+){0,3}"
        r"(?:sponsor|provide\s+(?:\w+\s+)?sponsorship|offer\s+(?:\w+\s+)?sponsorship|"
        r"require\s+(?:\w+\s+)?sponsorship|need\s+(?:\w+\s+)?sponsorship)",
        r"without\s+(?:the\s+need\s+for\s+|requiring\s+|needing\s+)?"
        r"(?:\w+\s+)?sponsorship",
        r"\bno\s+(?:\w+\s+)?sponsorship",
        r"sponsorship\s+(?:is\s+|will\s+be\s+)?(?:not|unavailable)",
    )
)
_OFFERS = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b(?:do|does|will|can|able to|willing to|happy to|glad to)\s+(?:\w+\s+){0,2}sponsor",
        r"\bsponsor(?:s|ing)?\s+(?:\w+\s+){0,2}(?:visas?|h-?1b|work permits?)",
        r"sponsorship\s+(?:is\s+)?(?:available|provided|offered|possible)",
        r"\b(?:offer|offers|provide|provides)\s+(?:\w+\s+){0,2}sponsorship",
        r"open to sponsoring",
    )
)
_SENTENCES = re.compile(r"(?<=[.!?])\s+|\n+")


def _evidence(sentence: str) -> str:
    return " ".join(sentence.split())[:_EVIDENCE_CHARS]


def extract_sponsorship(text: str) -> Sponsorship:
    """What the posting says about visa sponsorship. See the module docstring: a reading."""
    refusals: list[str] = []
    offers: list[str] = []
    for sentence in _SENTENCES.split(text.replace("’", "'")):
        if not _VISA_CONTEXT.search(sentence):
            continue
        if any(p.search(sentence) for p in _REFUSALS):
            refusals.append(_evidence(sentence))
        elif any(p.search(sentence) for p in _OFFERS):
            offers.append(_evidence(sentence))
    if refusals and offers:
        return Sponsorship("mixed", f"{offers[0]} | {refusals[0]}")
    if refusals:
        return Sponsorship("no", refusals[0])
    if offers:
        return Sponsorship("yes", offers[0])
    return Sponsorship("unknown", "")
