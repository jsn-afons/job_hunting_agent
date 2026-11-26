"""Lever adapter (api.lever.co, api.eu.lever.co). Spec section 5."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from jobhunt.hosts import READ_HOSTS, check_url
from jobhunt.models import Company, Job, Platform
from jobhunt.sources._text import clean, entry_id, own_board_url, require_valid_board, to_utc_iso

if TYPE_CHECKING:
    from jobhunt.sources import JsonGetter

logger = logging.getLogger(__name__)

PLATFORM: Platform = "lever"


def _hosts(company: Company) -> tuple[str, str]:
    """(api host, jobs host) for the company's region."""
    if company.region == "eu":
        return "api.eu.lever.co", "jobs.eu.lever.co"
    return "api.lever.co", "jobs.lever.co"


def board_url(company: Company) -> str:
    require_valid_board(company)
    api_host, _ = _hosts(company)
    return check_url(f"https://{api_host}/v0/postings/{company.board}?mode=json", READ_HOSTS)


def parse(company: Company, payload: Any) -> list[Job]:
    if not isinstance(payload, list):
        raise ValueError(f"lever payload for {company.name}: expected a list of postings")
    jobs: list[Job] = []
    for index, entry in enumerate(payload):
        job = _parse_entry(company, index, entry)
        if job is not None:
            jobs.append(job)
    return jobs


def _remote(workplace_type: Any) -> bool | None:
    if not isinstance(workplace_type, str) or workplace_type in ("", "unspecified"):
        return None
    return workplace_type == "remote"


def _parse_entry(company: Company, index: int, entry: Any) -> Job | None:
    if not isinstance(entry, dict):
        logger.warning("lever %s: entry %d is not an object, skipped", company.name, index)
        return None
    external_id = entry_id(entry.get("id"))
    title = clean(entry.get("text"))
    if external_id is None or not title:
        logger.warning("lever %s: entry %d has no usable id or title, skipped", company.name, index)
        return None

    _, jobs_host = _hosts(company)
    apply_hosts = frozenset({jobs_host})
    canonical = f"https://{jobs_host}/{company.board}/{external_id}"
    categories = entry.get("categories")
    description = entry.get("descriptionPlain")
    return Job(
        source=PLATFORM,
        company=company.name,
        external_id=external_id,
        title=title,
        location=clean(categories.get("location")) if isinstance(categories, dict) else "",
        url=own_board_url(entry.get("hostedUrl"), company, apply_hosts, canonical),
        apply_url=own_board_url(entry.get("applyUrl"), company, apply_hosts, f"{canonical}/apply"),
        posted_at=to_utc_iso(entry.get("createdAt")),
        description=description.strip() if isinstance(description, str) else "",
        remote=_remote(entry.get("workplaceType")),
    )


def fetch(company: Company, client: JsonGetter) -> list[Job]:
    return parse(company, client.get_json(board_url(company)))
