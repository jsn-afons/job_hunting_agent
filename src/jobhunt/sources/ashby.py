"""Ashby adapter (api.ashbyhq.com). Spec section 5."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from jobhunt.hosts import READ_HOSTS, check_url
from jobhunt.models import Company, Job, Platform
from jobhunt.sources._text import clean, entry_id, own_board_url, require_valid_board, to_utc_iso

if TYPE_CHECKING:
    from jobhunt.sources import JsonGetter

logger = logging.getLogger(__name__)

PLATFORM: Platform = "ashby"
_APPLY_HOSTS = frozenset({"jobs.ashbyhq.com"})


def board_url(company: Company) -> str:
    require_valid_board(company)
    url = f"https://api.ashbyhq.com/posting-api/job-board/{company.board}?includeCompensation=true"
    return check_url(url, READ_HOSTS)


def parse(company: Company, payload: Any) -> list[Job]:
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        raise ValueError(f"ashby payload for {company.name}: expected an object with 'jobs' list")
    jobs: list[Job] = []
    for index, entry in enumerate(payload["jobs"]):
        job = _parse_entry(company, index, entry)
        if job is not None:
            jobs.append(job)
    return jobs


def _parse_entry(company: Company, index: int, entry: Any) -> Job | None:
    if not isinstance(entry, dict):
        logger.warning("ashby %s: entry %d is not an object, skipped", company.name, index)
        return None
    if entry.get("isListed") is False:  # unlisted on purpose; not an error, no warning
        return None
    external_id = entry_id(entry.get("id"))
    title = clean(entry.get("title"))
    if external_id is None or not title:
        logger.warning("ashby %s: entry %d has no usable id or title, skipped", company.name, index)
        return None

    canonical = f"https://jobs.ashbyhq.com/{company.board}/{external_id}"
    description = entry.get("descriptionPlain")
    text = description.strip() if isinstance(description, str) else ""
    pay = _compensation_line(entry)
    if pay:  # at the end, so the description still starts with the posting's own words
        text = f"{text}\n\nCompensation: {pay}".strip()
    is_remote = entry.get("isRemote")
    return Job(
        source=PLATFORM,
        company=company.name,
        external_id=external_id,
        title=title,
        location=clean(entry.get("location")),
        url=own_board_url(entry.get("jobUrl"), company, _APPLY_HOSTS, canonical),
        apply_url=own_board_url(
            entry.get("applyUrl"), company, _APPLY_HOSTS, f"{canonical}/application"
        ),
        posted_at=to_utc_iso(entry.get("publishedAt")),
        description=text,
        remote=is_remote if isinstance(is_remote, bool) else None,
    )


def _compensation_line(entry: dict[str, Any]) -> str:
    """The pay summary Ashby gives in its own field, if the employer chose to show it.

    Ashby keeps pay out of the description text, so without this the pay would be lost.
    """
    if entry.get("shouldDisplayCompensationOnJobPostings") is not True:
        return ""
    compensation = entry.get("compensation")
    if not isinstance(compensation, dict):
        return ""
    return clean(compensation.get("scrapeableCompensationSalarySummary"))


def fetch(company: Company, client: JsonGetter) -> list[Job]:
    return parse(company, client.get_json(board_url(company)))
