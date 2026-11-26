"""Tests for liveness.check. Spec IDs V1-V3 in docs/SPEC.md."""

from __future__ import annotations

from typing import Any

import pytest

from jobhunt.liveness import check
from jobhunt.models import Company, Platform
from jobhunt.net import FetchError, NotFound

GH = Company("Acme", "greenhouse", "acme", "https://acme.example/careers")
LEVER = Company("Acme", "lever", "acme", "https://acme.example/careers")
LEVER_EU = Company("Acme", "lever", "acme", "https://acme.example/careers", region="eu")
ASHBY = Company("Acme", "ashby", "acme", "https://acme.example/careers")
ID = "abc-123"
URL = "https://example.invalid/"


class FakeGetter:
    """Records every URL asked for; answers with a payload or raises the given error."""

    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.urls: list[str] = []

    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any:
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        return self.result


def ashby_board(*entries: dict[str, Any]) -> dict[str, Any]:
    return {"jobs": list(entries), "apiVersion": "1"}


def entry(job_id: str, **extra: Any) -> dict[str, Any]:
    return {"id": job_id, "title": "Engineer", **extra}


@pytest.mark.parametrize("company", [GH, LEVER, LEVER_EU])
def test_v1_per_job_platforms_200_is_open(company: Company) -> None:
    assert check(company, ID, FakeGetter({"id": ID})) == "open"


@pytest.mark.parametrize("company", [GH, LEVER, LEVER_EU])
def test_v1_per_job_platforms_404_is_closed(company: Company) -> None:
    assert check(company, ID, FakeGetter(error=NotFound("nf", URL, 404))) == "closed"


@pytest.mark.parametrize("company", [GH, LEVER, LEVER_EU, ASHBY])
@pytest.mark.parametrize("status", [500, 503, 429, None])
def test_v1_other_errors_are_unknown(company: Company, status: int | None) -> None:
    assert check(company, ID, FakeGetter(error=FetchError("boom", URL, status))) == "unknown"


def test_v1_urls_are_built_per_platform_and_region() -> None:
    gh, lv, eu = FakeGetter({}), FakeGetter({}), FakeGetter({})
    check(GH, ID, gh)
    check(LEVER, ID, lv)
    check(LEVER_EU, ID, eu)
    assert gh.urls == ["https://boards-api.greenhouse.io/v1/boards/acme/jobs/abc-123"]
    assert lv.urls == ["https://api.lever.co/v0/postings/acme/abc-123"]
    assert eu.urls == ["https://api.eu.lever.co/v0/postings/acme/abc-123"]


def test_v2_board_404_is_unknown(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING"):
        result = check(ASHBY, ID, FakeGetter(error=NotFound("nf", URL, 404)))
    assert result == "unknown"
    assert "companies.yaml" in caplog.text
    assert "'acme'" in caplog.text


def test_v1_ashby_unexpected_payload_is_unknown_not_closed() -> None:
    assert check(ASHBY, ID, FakeGetter(["not", "a", "board"])) == "unknown"


def test_v1_block_is_not_swallowed() -> None:
    from jobhunt.hosts import BlockedURL

    with pytest.raises(BlockedURL):
        check(GH, ID, FakeGetter(error=BlockedURL("bug")))


def test_v2_ashby_listed_id_is_open() -> None:
    getter = FakeGetter(ashby_board(entry("other"), entry(ID, isListed=True)))
    assert check(ASHBY, ID, getter) == "open"
    assert getter.urls == [
        "https://api.ashbyhq.com/posting-api/job-board/acme?includeCompensation=true"
    ]


def test_v2_ashby_absent_id_is_closed() -> None:
    assert check(ASHBY, ID, FakeGetter(ashby_board(entry("other")))) == "closed"


def test_v2_ashby_unlisted_id_is_closed() -> None:
    assert check(ASHBY, ID, FakeGetter(ashby_board(entry(ID, isListed=False)))) == "closed"


@pytest.mark.parametrize(
    "bad_id", ["", "a/b", "../x", "a b", "abc\n", "a?b=1", "é", "x" * 101, "a#b", "a.b"]
)
@pytest.mark.parametrize("company", [GH, LEVER, ASHBY])
def test_v3_bad_external_id_raises_and_makes_no_request(company: Company, bad_id: str) -> None:
    getter = FakeGetter({})
    with pytest.raises(ValueError, match="external_id"):
        check(company, bad_id, getter)
    assert getter.urls == []


@pytest.mark.parametrize("board", ["", "a/b", "../x", "a b", "-lead", "x\n"])
@pytest.mark.parametrize("platform", ["greenhouse", "lever", "ashby"])
def test_v3_bad_board_raises_and_makes_no_request(platform: Platform, board: str) -> None:
    company = Company("Acme", platform, board, "https://acme.example/careers")
    getter = FakeGetter({})
    with pytest.raises(ValueError, match="board"):
        check(company, ID, getter)
    assert getter.urls == []


def test_v3_max_length_id_is_accepted() -> None:
    assert check(GH, "x" * 100, FakeGetter({})) == "open"
