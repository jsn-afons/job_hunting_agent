"""Greenhouse adapter (boards-api.greenhouse.io). Spec section 5."""

from __future__ import annotations

import html
import logging
from typing import TYPE_CHECKING, Any

from jobhunt.hosts import READ_HOSTS, check_url
from jobhunt.models import Company, Job, Platform
from jobhunt.sources._text import (
    clean,
    entry_id,
    html_to_text,
    own_board_url,
    require_valid_board,
    to_utc_iso,
)

if TYPE_CHECKING:
    from jobhunt.sources import JsonGetter

logger = logging.getLogger(__name__)

PLATFORM: Platform = "greenhouse"
_APPLY_HOSTS = frozenset({"boards.greenhouse.io", "job-boards.greenhouse.io"})


def board_url(company: Company) -> str:
    require_valid_board(company)
    url = f"https://boards-api.greenhouse.io/v1/boards/{company.board}/jobs?content=true"
    return check_url(url, READ_HOSTS)


def parse(company: Company, payload: Any) -> list[Job]:
    if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
        raise ValueError(
            f"greenhouse payload for {company.name}: expected an object with 'jobs' list"
        )
    jobs: list[Job] = []
    for index, entry in enumerate(payload["jobs"]):
        job = _parse_entry(company, index, entry)
        if job is not None:
            jobs.append(job)
    return jobs


def _parse_entry(company: Company, index: int, entry: Any) -> Job | None:
    if not isinstance(entry, dict):
        logger.warning("greenhouse %s: entry %d is not an object, skipped", company.name, index)
        return None
    external_id = entry_id(entry.get("id"), allow_int=True)
    title = clean(entry.get("title"))
    if external_id is None or not title:
        logger.warning(
            "greenhouse %s: entry %d has no usable id or title, skipped", company.name, index
        )
        return None

    location_obj = entry.get("location")
    location = clean(location_obj.get("name")) if isinstance(location_obj, dict) else ""
    url = own_board_url(
        entry.get("absolute_url"),
        company,
        _APPLY_HOSTS,
        f"https://job-boards.greenhouse.io/{company.board}/jobs/{external_id}",
    )
    content = entry.get("content")
    description = html_to_text(html.unescape(content)) if isinstance(content, str) else ""
    return Job(
        source=PLATFORM,
        company=company.name,
        external_id=external_id,
        title=title,
        location=location,
        url=url,
        apply_url=url,
        posted_at=to_utc_iso(entry.get("first_published")) or to_utc_iso(entry.get("updated_at")),
        description=description,
        remote=True if "remote" in location.lower() else None,
    )


def fetch(company: Company, client: JsonGetter) -> list[Job]:
    return parse(company, client.get_json(board_url(company)))
