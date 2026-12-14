"""Local ranking (spec section 10). Plain code scores jobs against a validated Plan.

`rank` is a pure function: same jobs, plan and `now` give the same answer, and nothing is
read from the clock, the disk or the network.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from jobhunt.discover import HISTORY_STRONG, employer_key
from jobhunt.plan import Plan, Value
from jobhunt.signals import extract_pay, extract_sponsorship

_RANKED_STATES = frozenset(("found", "scored"))


@dataclass(frozen=True)
class Ranked:
    job_id: int
    score: float
    matched: dict[str, str]  # node id -> the best phrase for that node


def _compile(phrase: str) -> re.Pattern[str]:
    # (?<!\w) and (?!\w) instead of \b: \b needs a word character beside it, so it fails
    # for phrases like "c++" or ".net" that start or end with punctuation.
    return re.compile(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", re.IGNORECASE)


def rank(jobs: list[dict[str, Any]], plan: Plan, *, now: datetime, top: int = 50) -> list[Ranked]:
    patterns: dict[str, re.Pattern[str]] = {}
    for phrase in _all_phrases(plan):
        patterns.setdefault(phrase, _compile(phrase))

    kept = [
        job
        for job in jobs
        if job.get("state") in _RANKED_STATES and _passes_filters(job, plan, patterns, now)
    ]
    total = len(kept)

    titles = [job.get("title") or "" for job in kept]
    bodies = [job.get("description") or "" for job in kept]
    # df counts jobs, not occurrences, so repeating a word inside one job changes nothing.
    df = {
        phrase: sum(
            1 for t, b in zip(titles, bodies, strict=True) if pat.search(t) or pat.search(b)
        )
        for phrase, pat in patterns.items()
    }
    idf = {phrase: math.log((total + 1) / (count + 1)) + 1 for phrase, count in df.items()}

    ranked: list[Ranked] = []
    for job, title, body in zip(kept, titles, bodies, strict=True):
        total_score = 0.0
        matched: dict[str, str] = {}
        for node in plan.nodes:
            best_phrase, best = "", 0.0
            for phrase in node.phrases:
                where = (
                    2
                    if patterns[phrase].search(title)
                    else 1
                    if patterns[phrase].search(body)
                    else 0
                )
                value = idf[phrase] * where
                if value > best:  # strict: on a tie the earlier phrase stays
                    best_phrase, best = phrase, value
            if best > 0:
                total_score += node.weight * best
                matched[node.id] = best_phrase
        for demote in plan.demote:
            if patterns[demote.phrase].search(title):
                total_score *= demote.factor
        score = round(total_score, 4)
        if score > 0:
            ranked.append(Ranked(job_id=job["id"], score=score, matched=matched))

    ranked.sort(key=lambda r: (-r.score, r.job_id))
    return ranked[: max(top, 0)]


def _all_phrases(plan: Plan) -> list[str]:
    phrases = [p for node in plan.nodes for p in node.phrases]
    phrases += [d.phrase for d in plan.demote]
    phrases += list(plan.filters.exclude_title)
    return phrases


def _passes_filters(
    job: dict[str, Any], plan: Plan, patterns: dict[str, re.Pattern[str]], now: datetime
) -> bool:
    filters = plan.filters
    title = job.get("title") or ""
    if any(patterns[phrase].search(title) for phrase in filters.exclude_title):
        return False
    if filters.locations:
        location = (job.get("location") or "").lower()
        if not any(
            (entry == "remote" and job.get("remote") is True) or entry in location
            for entry in filters.locations
        ):
            return False
    if filters.max_age_days is not None:
        posted = _parse_time(job.get("posted_at")) or _parse_time(job.get("first_seen"))
        if posted is None or posted < now - timedelta(days=filters.max_age_days):
            return False  # undated jobs are dropped, never kept forever
    return True


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


# ---- value: pay and sponsorship (spec section 18.3) ------------------------------------------

_PREFER_YES_FACTOR = 1.25
_MAX_PAY_BOOST = 0.5
_HISTORY_FACTOR = 1.15
_NEEDS_SPONSOR_MODES = frozenset(("exclude_no", "prefer_yes", "only_yes"))


@dataclass(frozen=True)
class Facts:
    """What is known about one job's pay and sponsorship, and where each came from."""

    pay_low: int | None
    pay_high: int | None
    pay_source: str  # "ai", "posting" or "" (unknown)
    sponsorship: str  # yes, no, mixed, unknown
    sponsorship_source: str  # "ai", "posting" or "" (nothing found)
    evidence: str


@dataclass(frozen=True)
class Valued:
    job_id: int
    score: float
    base_score: float
    matched: dict[str, str]
    facts: Facts
    notes: tuple[str, ...]
    history: dict[str, Any] | None = None  # the employer's filing record, or None (no record)


@dataclass(frozen=True)
class ValueReport:
    items: list[Valued]
    dropped: dict[str, int]  # reason -> how many jobs it removed


def effective_facts(job: dict[str, Any], stored: dict[str, Any] | None) -> Facts:
    """Saved (AI-confirmed) facts win, field by field. Otherwise read the posting text."""
    text = job.get("description") or ""
    stored = stored or {}
    if stored.get("pay_low") is not None and stored.get("pay_high") is not None:
        low, high, pay_source = int(stored["pay_low"]), int(stored["pay_high"]), "ai"
    else:
        pay = extract_pay(text)
        low, high, pay_source = (pay.low, pay.high, "posting") if pay else (None, None, "")
    if stored.get("sponsorship") is not None:
        found = extract_sponsorship(text)
        verdict, evidence = str(stored["sponsorship"]), found.evidence
        sponsorship_source = "ai"
    else:
        found = extract_sponsorship(text)
        verdict, evidence = found.verdict, found.evidence
        sponsorship_source = "posting" if found.verdict != "unknown" else ""
    return Facts(low, high, pay_source, verdict, sponsorship_source, evidence)


def apply_value(
    ranked: list[Ranked],
    jobs: dict[int, dict[str, Any]],
    stored_facts: dict[int, dict[str, Any]],
    value: Value,
    *,
    sponsorship_default: str,
    history: dict[str, Any] | None = None,
) -> ValueReport:
    """Drop jobs that break the person's pay or sponsorship rules and boost the better ones.

    Pure: the same inputs give the same answer. Unknown pay or sponsorship never changes a
    score, so missing information is not punished (it is shown as unknown instead).
    """
    mode = value.sponsorship or sponsorship_default
    dropped: dict[str, int] = {}
    items: list[Valued] = []
    for entry in ranked:
        job = jobs[entry.job_id]
        facts = effective_facts(job, stored_facts.get(entry.job_id))
        record = (history or {}).get(employer_key(job.get("company") or ""))
        strong = record is not None and int(record.get("filings", 0)) >= HISTORY_STRONG
        reason = _drop_reason(facts, value, mode, strong_history=strong)
        if reason:
            dropped[reason] = dropped.get(reason, 0) + 1
            continue
        factor, notes = 1.0, []
        midpoint = None if facts.pay_low is None else (facts.pay_low + (facts.pay_high or 0)) / 2
        if value.min_pay and value.target_pay and midpoint is not None:
            span = value.target_pay - value.min_pay
            boost = _MAX_PAY_BOOST * min(1.0, max(0.0, (midpoint - value.min_pay) / span))
            if boost > 0:
                factor *= 1 + boost
                notes.append(f"pay x{1 + boost:.2f}")
        if mode == "prefer_yes" and facts.sponsorship == "yes":
            factor *= _PREFER_YES_FACTOR
            notes.append(f"sponsors x{_PREFER_YES_FACTOR:.2f}")
        if strong and mode in _NEEDS_SPONSOR_MODES:
            factor *= _HISTORY_FACTOR
            notes.append(f"sponsor history x{_HISTORY_FACTOR:.2f}")
        items.append(
            Valued(
                entry.job_id,
                round(entry.score * factor, 4),
                entry.score,
                entry.matched,
                facts,
                tuple(notes),
                record,
            )
        )
    items.sort(key=lambda v: (-v.score, v.job_id))
    return ValueReport(items, dropped)


def _drop_reason(facts: Facts, value: Value, mode: str, *, strong_history: bool = False) -> str:
    if value.min_pay and facts.pay_high is not None and facts.pay_high < value.min_pay:
        return "pay below your minimum"
    if mode in ("exclude_no", "prefer_yes", "only_yes") and facts.sponsorship == "no":
        return "says it will not sponsor"
    if mode == "only_yes" and facts.sponsorship != "yes" and not strong_history:
        return "does not say it sponsors"
    return ""
