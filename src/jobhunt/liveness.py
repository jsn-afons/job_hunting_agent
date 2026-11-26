"""Is a posting still open? Spec section 11.

Uses the platforms' JSON APIs only. Only a definite 404 (or, on Ashby, a board that is
reachable and does not list the job) closes a job. A timeout, a 500 or a malformed answer
is "unknown": a flaky network must never close a job.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from jobhunt.hosts import READ_HOSTS, check_url
from jobhunt.models import Company, Liveness
from jobhunt.net import FetchError, NotFound
from jobhunt.sources import ashby, lever
from jobhunt.sources._text import require_valid_board

if TYPE_CHECKING:
    from jobhunt.sources import JsonGetter

logger = logging.getLogger(__name__)

# Same rule as the adapters: the id ends up in a URL path, so it must be plain.
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")


def check(company: Company, external_id: str, client: JsonGetter) -> Liveness:
    """Return "open", "closed" or "unknown" for one posting.

    Raises ValueError (before any request) for a bad board or external_id, and lets
    BlockedURL propagate: a blocked URL is a bug, not a network problem.
    """
    require_valid_board(company)
    if not isinstance(external_id, str) or _ID_RE.fullmatch(external_id) is None:
        raise ValueError(f"{company.name}: external_id {external_id!r} is not a valid id")

    if company.platform == "ashby":
        return _check_ashby(company, external_id, client)

    try:
        client.get_json(_job_url(company, external_id))
    except NotFound:
        return "closed"
    except FetchError as exc:
        logger.warning("liveness of %s/%s unknown: %s", company.name, external_id, exc)
        return "unknown"
    return "open"


def _job_url(company: Company, external_id: str) -> str:
    if company.platform == "greenhouse":
        url = f"https://boards-api.greenhouse.io/v1/boards/{company.board}/jobs/{external_id}"
    elif company.platform == "lever":
        # Reuse the adapter's region logic: its board URL already carries the right API host.
        host = urlsplit(lever.board_url(company)).netloc
        url = f"https://{host}/v0/postings/{company.board}/{external_id}"
    else:  # pragma: no cover - Platform is a closed Literal
        raise ValueError(f"unsupported platform {company.platform!r}")
    return check_url(url, READ_HOSTS)


def _check_ashby(company: Company, external_id: str, client: JsonGetter) -> Liveness:
    """Ashby has no per-job API: look for the id among the board's listed jobs."""
    try:
        payload = client.get_json(ashby.board_url(company))
    except NotFound:
        # A 404 on the BOARD says nothing about this job: the board name is wrong or gone.
        logger.warning(
            "ashby board %r for %s returned 404; check companies.yaml. Job %s is unknown",
            company.board,
            company.name,
            external_id,
        )
        return "unknown"
    except FetchError as exc:
        logger.warning("liveness of %s/%s unknown: %s", company.name, external_id, exc)
        return "unknown"
    try:
        jobs = ashby.parse(company, payload)  # unlisted jobs are skipped, so they count as absent
    except ValueError as exc:
        logger.warning("liveness of %s/%s unknown: %s", company.name, external_id, exc)
        return "unknown"
    return "open" if any(job.external_id == external_id for job in jobs) else "closed"
