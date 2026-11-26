"""Spec section 6: sync. The getter is a fake mapping board_url -> fixture or exception."""

from __future__ import annotations

from typing import Any

import pytest
from conftest import load_fixture

from jobhunt.hosts import BlockedURL
from jobhunt.models import Company, Job
from jobhunt.net import FetchError, NotFound
from jobhunt.sources import ADAPTERS, ashby, greenhouse, lever
from jobhunt.store import Store
from jobhunt.sync import sync

ANTHROPIC = Company("Anthropic", "greenhouse", "anthropic", "https://www.anthropic.com/careers")
PALANTIR = Company("Palantir", "lever", "palantir", "https://www.palantir.com/careers/")
RAMP = Company("Ramp", "ashby", "ramp", "https://ramp.com/careers")
COMPANIES = [ANTHROPIC, PALANTIR, RAMP]


class FakeGetter:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any:
        self.calls.append(url)
        value = self.responses[url]
        if isinstance(value, Exception):
            raise value
        return value


def fixtures() -> dict[str, Any]:
    return {
        greenhouse.board_url(ANTHROPIC): load_fixture("greenhouse_anthropic.json"),
        lever.board_url(PALANTIR): load_fixture("lever_palantir.json"),
        ashby.board_url(RAMP): load_fixture("ashby_ramp.json"),
    }


class Recorder:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


@pytest.fixture
def store():
    with Store(":memory:") as s:
        yield s


def run(store: Store, responses: dict[str, Any], companies=COMPANIES, **kwargs: Any):
    return sync(companies, store, FakeGetter(responses), pause=Recorder(), **kwargs)


def _make_jobs(count: int) -> list[Job]:
    return [
        Job(
            source="greenhouse",
            company="Anthropic",
            external_id=str(i),
            title=f"Job {i}",
            location="",
            url=f"https://job-boards.greenhouse.io/anthropic/jobs/{i}",
            apply_url=f"https://job-boards.greenhouse.io/anthropic/jobs/{i}",
            posted_at=None,
            description="",
            remote=None,
        )
        for i in range(count)
    ]


class FixedAdapter:
    """An adapter stand-in returning a fixed job list (or raising)."""

    def __init__(self, jobs: list[Job] | None = None, exc: Exception | None = None) -> None:
        self.jobs = jobs or []
        self.exc = exc

    def fetch(self, company: Company, client: Any) -> list[Job]:
        if self.exc:
            raise self.exc
        return self.jobs


def test_y1_three_companies_all_ok(store: Store) -> None:
    report = run(store, fixtures())
    assert [r.ok for r in report.results] == [True, True, True]
    assert [r.new for r in report.results] == [3, 3, 3]
    assert not report.any_failed
    assert not report.all_failed
    assert len(store.list_jobs(limit=100)) == 9


def test_y2_fetch_error_isolated_and_nothing_closed(store: Store) -> None:
    run(store, fixtures())
    responses = fixtures()
    responses[lever.board_url(PALANTIR)] = FetchError("boom", "https://api.lever.co/x", 500)
    report = run(store, responses)
    assert [r.ok for r in report.results] == [True, False, True]
    assert report.results[1].error and "FetchError" in report.results[1].error
    assert report.any_failed and not report.all_failed
    assert store.count_open("lever", "Palantir") == 3


def test_y3_removed_job_is_closed(store: Store) -> None:
    run(store, fixtures())
    responses = fixtures()
    responses[greenhouse.board_url(ANTHROPIC)]["jobs"].pop()
    report = run(store, responses)
    assert report.results[0].closed == 1
    assert report.results[1].closed == 0
    assert len(store.list_jobs(state="closed")) == 1
    assert store.count_open("greenhouse", "Anthropic") == 2


def test_y4_zero_jobs_keeps_open_jobs_and_warns(store: Store) -> None:
    run(store, fixtures())
    responses = fixtures()
    responses[greenhouse.board_url(ANTHROPIC)]["jobs"] = []
    report = run(store, responses)
    first = report.results[0]
    assert first.ok and first.closed == 0
    assert first.warning == "board returned 0 jobs; kept 3 open jobs"
    assert store.count_open("greenhouse", "Anthropic") == 3


def test_y5_big_shrink_closes_nothing_and_warns(store: Store) -> None:
    adapters = {"greenhouse": FixedAdapter(_make_jobs(10))}
    sync([ANTHROPIC], store, FakeGetter({}), adapters=adapters, pause=Recorder())
    assert store.count_open("greenhouse", "Anthropic") == 10
    adapters = {"greenhouse": FixedAdapter(_make_jobs(2))}
    report = sync([ANTHROPIC], store, FakeGetter({}), adapters=adapters, pause=Recorder())
    result = report.results[0]
    assert result.closed == 0
    assert result.warning == "board shrank from 10 to 2; nothing closed"
    assert store.count_open("greenhouse", "Anthropic") == 10


def test_y6_not_found_message_names_board_and_file(store: Store) -> None:
    responses = fixtures()
    responses[greenhouse.board_url(ANTHROPIC)] = NotFound("nope", "https://x", 404)
    report = run(store, responses)
    assert report.results[0].error == (
        "board 'anthropic' not found on greenhouse: check companies.yaml"
    )


def test_y7_pause_between_companies_only(store: Store) -> None:
    recorder = Recorder()
    sync(COMPANIES, store, FakeGetter(fixtures()), pause=recorder, pause_seconds=1.5)
    assert recorder.calls == [1.5, 1.5]


def test_y8_unexpected_exception_propagates(store: Store) -> None:
    adapters = {"greenhouse": FixedAdapter(exc=RuntimeError("bug"))}
    with pytest.raises(RuntimeError):
        sync([ANTHROPIC], store, FakeGetter({}), adapters=adapters, pause=Recorder())


def test_y9_blocked_url_recorded_and_others_continue(store: Store) -> None:
    adapters = {**ADAPTERS, "lever": FixedAdapter(exc=BlockedURL("host not allowed"))}
    report = sync(COMPANIES, store, FakeGetter(fixtures()), adapters=adapters, pause=Recorder())
    assert [r.ok for r in report.results] == [True, False, True]
    assert report.results[1].error == "BlockedURL: host not allowed"


def test_extra_all_failed_and_empty_report(store: Store) -> None:
    errors = {
        greenhouse.board_url(ANTHROPIC): FetchError("x", "u"),
        lever.board_url(PALANTIR): ValueError("bad payload"),
        ashby.board_url(RAMP): NotFound("x", "u", 404),
    }
    report = run(store, errors)
    assert report.all_failed and report.any_failed
    assert report.results[1].error == "ValueError: bad payload"
    empty = sync([], store, FakeGetter({}), pause=Recorder())
    assert not empty.any_failed and not empty.all_failed


def test_extra_small_board_below_ten_open_still_closes(store: Store) -> None:
    sync([ANTHROPIC], store, FakeGetter({}), adapters={"greenhouse": FixedAdapter(_make_jobs(9))})
    adapters = {"greenhouse": FixedAdapter(_make_jobs(1))}
    report = sync([ANTHROPIC], store, FakeGetter({}), adapters=adapters, pause=Recorder())
    assert report.results[0].closed == 8
    assert report.results[0].warning is None
