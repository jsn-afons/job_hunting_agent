"""Pull every trusted board into the store. Spec section 6.

Sync is the only code that runs unattended against outside servers, so it is polite
(it pauses between companies), isolates failures (one broken board never stops the
rest) and never closes jobs because of an outage. It returns data; cli.py prints it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from jobhunt.hosts import BlockedURL
from jobhunt.models import Company
from jobhunt.net import FetchError, NotFound
from jobhunt.sources import ADAPTERS, JsonGetter
from jobhunt.store import Store

# Safety net thresholds (spec section 6, step 4).
_SHRINK_MIN_OPEN = 10
_SHRINK_RATIO = 0.3


@dataclass
class CompanyResult:
    company: str
    platform: str
    ok: bool
    fetched: int = 0
    new: int = 0
    updated: int = 0
    duplicates: int = 0
    closed: int = 0
    error: str | None = None
    warning: str | None = None


@dataclass
class SyncReport:
    results: list[CompanyResult] = field(default_factory=list)

    @property
    def failed(self) -> list[CompanyResult]:
        return [r for r in self.results if not r.ok]

    @property
    def any_failed(self) -> bool:
        return bool(self.failed)

    @property
    def all_failed(self) -> bool:
        return bool(self.results) and len(self.failed) == len(self.results)


def _error_text(company: Company, exc: Exception) -> str:
    if isinstance(exc, NotFound):
        return f"board '{company.board}' not found on {company.platform}: check companies.yaml"
    return f"{type(exc).__name__}: {exc}"


def _sync_one(
    company: Company, store: Store, client: JsonGetter, adapters: Mapping[str, Any]
) -> CompanyResult:
    try:
        jobs = adapters[company.platform].fetch(company, client)
    except (FetchError, BlockedURL, ValueError) as exc:
        # Only expected failures are caught. Nothing is stored or closed for this company.
        return CompanyResult(
            company.name, company.platform, ok=False, error=_error_text(company, exc)
        )

    # Read BEFORE the upsert: the upsert adds the fetched jobs and would hide a shrunken board.
    open_before = store.count_open(company.platform, company.name)
    upserted = store.upsert_jobs(jobs)
    result = CompanyResult(
        company.name,
        company.platform,
        ok=True,
        fetched=len(jobs),
        new=upserted.new,
        updated=upserted.updated,
        duplicates=upserted.duplicates,
    )

    if not jobs and open_before > 0:
        result.warning = f"board returned 0 jobs; kept {open_before} open jobs"
    elif open_before >= _SHRINK_MIN_OPEN and len(jobs) < _SHRINK_RATIO * open_before:
        result.warning = f"board shrank from {open_before} to {len(jobs)}; nothing closed"
    else:
        result.closed = store.close_missing(
            company.platform, company.name, {job.external_id for job in jobs}
        )
    return result


def sync(
    companies: list[Company],
    store: Store,
    client: JsonGetter,
    *,
    adapters: Mapping[str, Any] = ADAPTERS,
    pause: Callable[[float], None] = time.sleep,
    pause_seconds: float = 0.5,
) -> SyncReport:
    """Fetch each company's board in file order and store the jobs."""
    report = SyncReport()
    for index, company in enumerate(companies):
        if index > 0:
            pause(pause_seconds)  # between companies only, never after the last
        report.results.append(_sync_one(company, store, client, adapters))
    return report
