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

from jobhunt.plan import Plan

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
