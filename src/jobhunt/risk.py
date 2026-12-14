"""Scam and ghost-listing signals for one posting.

Two different problems look alike from the outside:
- a scam: a fake employer that wants money or personal data (FTC job-scam guidance);
- a ghost job: a real employer advertising a role it is not actually filling.

``assess`` is pure: a posting dict and ``now`` in, a verdict out. Nothing is read from the
clock, the disk or the network. A verdict is a reading of text, not a fact: it is shown with
the evidence behind it, and only "scam" removes a job from ranking. "caution" is a warning.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

Level = Literal["ok", "caution", "scam"]

STALE_DAYS = 45  # open this long: a role that is genuinely being filled rarely sits this long
THIN_CHARS = 400  # a description shorter than this says almost nothing about the job
OPENING_CHARS = 700  # how much of the description counts as "what this posting is"
CAUTION_AT = 3  # total weight at which a posting earns a "caution"

_FLAGS = re.IGNORECASE


@dataclass(frozen=True)
class Signal:
    code: str
    weight: int  # 10 = a scam on its own; 1-3 = a weak hint
    detail: str  # plain English, shown to the user


@dataclass(frozen=True)
class Risk:
    level: Level
    score: int
    signals: tuple[Signal, ...]

    @property
    def summary(self) -> str:
        return "; ".join(s.detail for s in self.signals)


# Each pattern is (code, weight, detail, regex). Weight 10 means "never a real employer".
_TEXT_RULES: tuple[tuple[str, int, str, re.Pattern[str]], ...] = (
    (
        "asks_for_payment",
        10,
        "asks the applicant to pay for equipment, training or a fee",
        re.compile(
            r"(?:you\s+(?:will\s+)?(?:need|have|must)\s+to\s+(?:pay|purchase|buy))"
            r"|(?:(?:training|registration|application|onboarding|processing)\s+fee)"
            r"|(?:purchase\s+(?:your\s+own\s+)?(?:equipment|laptop|software)\s+(?:from|through)"
            r"\s+(?:us|our\s+vendor))"
            r"|(?:refundable\s+(?:deposit|fee))",
            _FLAGS,
        ),
    ),
    (
        "check_scheme",
        10,
        "mentions sending you a check and having you return part of it, or buying gift cards",
        re.compile(
            r"(?:we\s+will\s+(?:send|mail)\s+you\s+a\s+(?:cheque|check)[^.]{0,80}"
            r"(?:equipment|supplies|software|deposit))"
            r"|(?:(?:buy|purchase|send)\s+(?:us\s+)?gift\s*cards?)"
            r"|(?:send\s+(?:back|the\s+(?:remaining|rest))[^.]{0,40}(?:money|funds|balance))",
            _FLAGS,
        ),
    ),
    (
        "asks_for_sensitive_data",
        6,
        "asks for a Social Security, bank or card number (real employers ask only after an offer)",
        re.compile(
            r"(?:social\s+security\s+(?:number|no\.?)|\bssn\b)"
            r"|(?:bank\s+account\s+(?:number|details|information))"
            r"|(?:routing\s+number)"
            r"|(?:credit\s+card\s+(?:number|details))",
            _FLAGS,
        ),
    ),
    (
        "off_platform_chat",
        6,
        "moves the conversation to WhatsApp, Telegram or Signal",
        re.compile(
            r"(?:whats\s*app|telegram|signal\s+(?:app|messenger)|\bwechat\b)"
            r".{0,40}(?:interview|contact|message|apply|chat)"
            r"|(?:(?:interview|contact|message|apply|chat).{0,40}"
            r"(?:whats\s*app|telegram|wechat))",
            _FLAGS | re.DOTALL,
        ),
    ),
    (
        "personal_email_contact",
        5,
        "asks you to write to a personal email address (gmail, yahoo, outlook...) not the company",
        re.compile(
            r"(?:send|email|forward|submit|apply|contact)[^\n]{0,60}"
            r"[\w.+-]+@(?:gmail|yahoo|outlook|hotmail|aol|proton(?:mail)?|icloud)\.\w+",
            _FLAGS,
        ),
    ),
    (
        "too_good_to_be_true",
        6,
        "promises large pay for little work or no experience",
        re.compile(
            r"(?:earn\s+\$?\s?\d[\d,]*\s*(?:\+|-|to)?\s*\$?\d*[\d,]*\s*(?:per|a|/)\s*"
            r"(?:day|week))"
            r"|(?:no\s+experience\s+(?:needed|necessary|required).{0,60}\$\s?\d)"
            r"|(?:make\s+money\s+from\s+home)"
            r"|(?:work\s+(?:only\s+)?\d+\s+hours?\s+(?:a|per)\s+(?:day|week).{0,50}\$\s?\d)",
            _FLAGS | re.DOTALL,
        ),
    ),
    (
        "pressure",
        3,
        "pressures you to act fast",
        re.compile(
            r"(?:apply\s+(?:within|in)\s+\d+\s+hours?)"
            r"|(?:limited\s+(?:spots|positions)\s+(?:available|remaining))"
            r"|(?:immediate\s+start\s+(?:guaranteed|available))"
            r"|(?:hiring\s+immediately\s+for\s+all)",
            _FLAGS,
        ),
    ),
    (
        "evergreen",
        3,
        "reads like a talent-pool posting, not a specific opening",
        re.compile(
            r"(?:talent\s+(?:pool|community|network))"
            r"|(?:future\s+(?:opportunities|openings|roles))"
            r"|(?:evergreen\s+(?:role|position|requisition))"
            r"|(?:we\s+are\s+always\s+(?:looking|hiring))"
            r"|(?:not\s+(?:currently\s+)?hiring\s+for\s+a\s+specific)",
            _FLAGS,
        ),
    ),
)

_ENTRY_TITLE = re.compile(
    r"\b(?:entry[- ]level|junior|jr\.?|associate|graduate|new\s+grad)\b", _FLAGS
)
_YEARS = re.compile(
    r"(\d{1,2})\s*\+?\s*(?:or\s+more\s+)?(?:years|yrs)\s+(?:of\s+)?(?:\w+\s+){0,3}experience",
    _FLAGS,
)
_SENIOR_TITLE = re.compile(r"\b(?:senior|sr\.?|staff|principal|lead|manager|director)\b", _FLAGS)
_SENIOR_YEARS = 7  # an "entry" title asking for this many years is mislabelled or fake


def _age_days(job: dict[str, Any], now: datetime) -> int | None:
    posted = job.get("posted_at") or job.get("first_seen")
    if not isinstance(posted, str) or not posted:
        return None
    try:
        when = datetime.fromisoformat(posted)
    except ValueError:
        return None
    if when > now:
        return None
    return (now - when) // timedelta(days=1)


def assess(job: dict[str, Any], *, now: datetime) -> Risk:
    """Read one posting and report what looks wrong with it. ``job`` is a store row."""
    title = job.get("title") or ""
    body = job.get("description") or ""
    text = f"{title}\n{body}"
    signals: list[Signal] = []

    opening = f"{title}\n{body[:OPENING_CHARS]}"
    for code, weight, detail, pattern in _TEXT_RULES:
        # Talent-pool wording is common boilerplate at the end of real postings: only the title
        # and the opening paragraphs say what the posting is.
        if pattern.search(opening if code == "evergreen" else text):
            signals.append(Signal(code, weight, detail))

    if len(body.strip()) < THIN_CHARS:
        signals.append(Signal("thin", 2, "the description is very short"))

    age = _age_days(job, now)
    if age is not None and age > STALE_DAYS:
        signals.append(Signal("stale", 2, f"has been open about {age} days"))

    if _ENTRY_TITLE.search(title) and not _SENIOR_TITLE.search(title):
        years = [int(m.group(1)) for m in _YEARS.finditer(body)]
        if years and max(years) >= _SENIOR_YEARS:
            signals.append(
                Signal("mislabelled", 2, f"an entry-level title asking for {max(years)}+ years")
            )

    score = sum(s.weight for s in signals)
    if any(s.weight >= 10 for s in signals) or score >= 10:
        level: Level = "scam"
    elif score >= CAUTION_AT:
        level = "caution"
    else:
        level = "ok"
    return Risk(level, score, tuple(signals))
