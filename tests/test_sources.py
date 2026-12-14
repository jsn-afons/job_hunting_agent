"""Tests for the platform adapters. Spec IDs G/L/A/X in docs/SPEC.md section 5."""

from __future__ import annotations

import copy
import logging
from types import ModuleType
from typing import Any

import pytest
from conftest import load_fixture

from jobhunt.hosts import APPLY_HOSTS, READ_HOSTS, check_url
from jobhunt.models import Company, Job
from jobhunt.sources import ADAPTERS, ashby, greenhouse, lever
from jobhunt.sources._text import clean, html_to_text, to_utc_iso

ANTHROPIC = Company("Anthropic", "greenhouse", "anthropic", "https://www.anthropic.com/careers")
PALANTIR = Company("Palantir", "lever", "palantir", "https://www.palantir.com/careers/")
RAMP = Company("Ramp", "ashby", "ramp", "https://ramp.com/careers")

# (adapter, company, fixture file, key of the id field to remove for the "malformed" test)
CASES = [
    pytest.param(greenhouse, ANTHROPIC, "greenhouse_anthropic.json", id="greenhouse"),
    pytest.param(lever, PALANTIR, "lever_palantir.json", id="lever"),
    pytest.param(ashby, RAMP, "ashby_ramp.json", id="ashby"),
]


def entries(payload: Any) -> list[dict[str, Any]]:
    return payload if isinstance(payload, list) else payload["jobs"]


class FakeGetter:
    """Records every call and returns a canned payload."""

    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.calls: list[tuple[str, dict[str, str] | None]] = []

    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any:
        self.calls.append((url, params))
        return self.payload


# ---------- Greenhouse ----------


def test_g1_greenhouse_fixture_parses() -> None:
    jobs = greenhouse.parse(ANTHROPIC, load_fixture("greenhouse_anthropic.json"))
    assert len(jobs) == 3
    first = jobs[0]
    assert first.source == "greenhouse"
    assert first.company == "Anthropic"
    assert first.external_id == "5456619008"  # int in the API, str for us
    assert first.title == "3P Revenue Accounting & Reporting"
    assert first.location == "San Francisco, CA | Seattle, WA"
    assert first.url == "https://job-boards.greenhouse.io/anthropic/jobs/5456619008"
    assert first.apply_url == first.url
    assert first.posted_at == "2026-10-19T15:17:24Z"  # first_published, -04:00 -> UTC
    assert first.remote is None
    assert first.description  # content was decoded
    assert jobs[2].title == "Account Executive, Nonprofit"  # trailing space removed
    assert jobs[1].posted_at == "2024-12-20T18:53:38Z"


def test_g2_greenhouse_content_becomes_readable_text() -> None:
    payload = load_fixture("greenhouse_anthropic.json")
    (job, *_) = greenhouse.parse(ANTHROPIC, payload)
    assert "<" not in job.description
    assert "&lt;" not in job.description
    assert "&gt;" not in job.description
    assert job.description.startswith("About Anthropic")

    # The fixture has no ampersand, so build a variant: "R&D" is escaped twice in the API.
    variant = copy.deepcopy(payload)
    variant["jobs"][0]["content"] = "&lt;p&gt;R&amp;amp;D &amp;lt;3&lt;/p&gt;"
    (job, *_) = greenhouse.parse(ANTHROPIC, variant)
    assert job.description == "R&D <3"


def test_g3_greenhouse_off_list_url_gets_canonical_url() -> None:
    payload = load_fixture("greenhouse_anthropic.json")
    variant = copy.deepcopy(payload)
    variant["jobs"][0]["absolute_url"] = "https://www.example.com/careers?gh_jid=1"
    jobs = greenhouse.parse(ANTHROPIC, variant)
    expected = "https://job-boards.greenhouse.io/anthropic/jobs/5456619008"
    assert jobs[0].url == expected
    assert jobs[0].apply_url == expected
    assert "example.com" not in jobs[0].url


def test_g3_greenhouse_missing_url_gets_canonical_url() -> None:
    variant = copy.deepcopy(load_fixture("greenhouse_anthropic.json"))
    del variant["jobs"][0]["absolute_url"]
    assert greenhouse.parse(ANTHROPIC, variant)[0].url.startswith(
        "https://job-boards.greenhouse.io/anthropic/jobs/"
    )


def test_extra_greenhouse_remote_and_date_fallback() -> None:
    variant = copy.deepcopy(load_fixture("greenhouse_anthropic.json"))
    variant["jobs"][0]["location"] = {"name": "Remote - US"}
    variant["jobs"][1]["location"] = {"name": "REMOTE"}
    del variant["jobs"][0]["first_published"]
    jobs = greenhouse.parse(ANTHROPIC, variant)
    assert jobs[0].remote is True
    assert jobs[1].remote is True
    assert jobs[2].remote is None
    assert jobs[0].posted_at == "2026-10-19T15:17:24Z"  # from updated_at


def test_extra_greenhouse_missing_optional_fields() -> None:
    payload = {"jobs": [{"id": 7, "title": "T"}]}
    (job,) = greenhouse.parse(ANTHROPIC, payload)
    assert (job.location, job.description, job.posted_at) == ("", "", None)
    assert job.url == "https://job-boards.greenhouse.io/anthropic/jobs/7"


# ---------- Lever ----------


def test_l1_lever_fixture_parses() -> None:
    jobs = lever.parse(PALANTIR, load_fixture("lever_palantir.json"))
    assert len(jobs) == 3
    first = jobs[0]
    assert first.source == "lever"
    assert first.company == "Palantir"
    assert first.external_id == "6ed76ce8-4156-4b60-b120-403538bd66cd"
    assert first.title == "Administrative Business Partner"
    assert first.location == "Singapore, Singapore"
    assert first.url == "https://jobs.lever.co/palantir/6ed76ce8-4156-4b60-b120-403538bd66cd"
    assert first.apply_url == first.url + "/apply"
    assert first.posted_at == "2026-08-11T17:38:11Z"
    assert first.description.startswith("A World-Changing Company")
    # workplaceType: hybrid -> False, onsite -> False, remote -> True
    assert [j.remote for j in jobs] == [False, False, True]


def test_l2_lever_epoch_milliseconds_convert() -> None:
    variant = copy.deepcopy(load_fixture("lever_palantir.json"))
    variant[0]["createdAt"] = 1_700_000_000_123  # 2023-11-14 22:13:20.123 UTC
    variant[1]["createdAt"] = 0
    variant[2]["createdAt"] = "not a number"
    jobs = lever.parse(PALANTIR, variant)
    assert jobs[0].posted_at == "2023-11-14T22:13:20Z"
    assert jobs[1].posted_at == "1970-01-01T00:00:00Z"
    assert jobs[2].posted_at is None


def test_l3_lever_eu_company_uses_eu_hosts() -> None:
    eu = Company("Example EU", "lever", "example", "https://example.com/jobs", region="eu")
    assert lever.board_url(eu) == "https://api.eu.lever.co/v0/postings/example?mode=json"
    assert (
        lever.board_url(PALANTIR) == "https://api.lever.co/v0/postings/palantir?mode=json"
    )  # global stays global
    variant = copy.deepcopy(load_fixture("lever_palantir.json"))
    variant[0]["hostedUrl"] = "https://evil.example.com/x"
    variant[0]["applyUrl"] = "https://jobs.eu.lever.co/example/1/apply"  # own board, kept
    jobs = lever.parse(eu, variant)
    assert jobs[0].url == f"https://jobs.eu.lever.co/example/{jobs[0].external_id}"
    assert jobs[0].apply_url == "https://jobs.eu.lever.co/example/1/apply"
    variant[0]["applyUrl"] = "https://evil.example.com/y"
    jobs = lever.parse(eu, variant)
    assert jobs[0].apply_url == f"https://jobs.eu.lever.co/example/{jobs[0].external_id}/apply"


def test_extra_lever_off_list_urls_get_canonical_global_urls() -> None:
    variant = copy.deepcopy(load_fixture("lever_palantir.json"))
    variant[0]["hostedUrl"] = "http://jobs.lever.co/palantir/x"  # http, not https
    del variant[0]["applyUrl"]
    job = lever.parse(PALANTIR, variant)[0]
    assert job.url == f"https://jobs.lever.co/palantir/{job.external_id}"
    assert job.apply_url == job.url + "/apply"


@pytest.mark.parametrize(
    ("workplace", "expected"),
    [("remote", True), ("hybrid", False), ("onsite", False), ("unspecified", None), (None, None)],
)
def test_extra_lever_workplace_type(workplace: str | None, expected: bool | None) -> None:
    entry = copy.deepcopy(load_fixture("lever_palantir.json")[0])
    if workplace is None:
        del entry["workplaceType"]
    else:
        entry["workplaceType"] = workplace
    assert lever.parse(PALANTIR, [entry])[0].remote is expected


def test_extra_lever_missing_categories_gives_empty_location() -> None:
    entry = copy.deepcopy(load_fixture("lever_palantir.json")[0])
    del entry["categories"]
    assert lever.parse(PALANTIR, [entry])[0].location == ""


# ---------- Ashby ----------


def test_a1_ashby_fixture_parses() -> None:
    jobs = ashby.parse(RAMP, load_fixture("ashby_ramp.json"))
    assert len(jobs) == 3
    first = jobs[0]
    assert first.source == "ashby"
    assert first.company == "Ramp"
    assert first.external_id == "34413f8d-26bf-4bbc-8ade-eb309a0e2245"
    assert first.title == "Software Engineer, Security, Cloud"
    assert first.location == "New York, NY (HQ)"
    assert first.url == "https://jobs.ashbyhq.com/ramp/34413f8d-26bf-4bbc-8ade-eb309a0e2245"
    assert first.apply_url == first.url + "/application"
    assert first.posted_at == "2026-04-07T17:12:35Z"
    assert first.description.startswith("ABOUT RAMP")
    assert [j.remote for j in jobs] == [True, True, True]


def test_a2_ashby_title_stripped_and_unlisted_skipped() -> None:
    payload = load_fixture("ashby_ramp.json")
    assert payload["jobs"][0]["title"].startswith(" ")  # the real data has the leading space
    variant = copy.deepcopy(payload)
    variant["jobs"][1]["isListed"] = False
    jobs = ashby.parse(RAMP, variant)
    assert [j.title for j in jobs][0] == "Software Engineer, Security, Cloud"
    assert len(jobs) == 2
    assert variant["jobs"][1]["id"] not in {j.external_id for j in jobs}
    assert jobs[1].title == "Account Executive | Strategic"


def test_extra_ashby_unlisted_skip_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    variant = copy.deepcopy(load_fixture("ashby_ramp.json"))
    variant["jobs"][0]["isListed"] = False
    with caplog.at_level(logging.WARNING):
        ashby.parse(RAMP, variant)
    assert caplog.records == []


def test_extra_ashby_off_list_urls_and_non_bool_remote() -> None:
    variant = copy.deepcopy(load_fixture("ashby_ramp.json"))
    job_id = variant["jobs"][0]["id"]
    variant["jobs"][0]["jobUrl"] = "https://ramp.com/careers/x"
    variant["jobs"][0]["applyUrl"] = "https://jobs.ashbyhq.com.evil.com/a"
    variant["jobs"][0]["isRemote"] = "yes"
    job = ashby.parse(RAMP, variant)[0]
    assert job.url == f"https://jobs.ashbyhq.com/ramp/{job_id}"
    assert job.apply_url == f"https://jobs.ashbyhq.com/ramp/{job_id}/application"
    assert job.remote is None


# ---------- Cross-adapter rules ----------


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
def test_x1_urls_are_on_the_allowlists(adapter: ModuleType, company: Company, fixture: str) -> None:
    assert check_url(adapter.board_url(company), READ_HOSTS)
    jobs = adapter.parse(company, load_fixture(fixture))
    assert jobs
    for job in jobs:
        assert check_url(job.url, APPLY_HOSTS)
        assert check_url(job.apply_url, APPLY_HOSTS)


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
def test_x1_off_list_urls_never_stored(adapter: ModuleType, company: Company, fixture: str) -> None:
    variant = copy.deepcopy(load_fixture(fixture))
    for entry in entries(variant):
        for key in ("absolute_url", "hostedUrl", "applyUrl", "jobUrl"):
            if key in entry:
                entry[key] = "https://www.example.com/careers?x=1"
    jobs = adapter.parse(company, variant)
    assert len(jobs) == 3
    for job in jobs:
        assert check_url(job.url, APPLY_HOSTS)
        assert check_url(job.apply_url, APPLY_HOSTS)
        assert company.board in job.url
        assert job.external_id in job.url


URL_KEYS = ("absolute_url", "hostedUrl", "applyUrl", "jobUrl")


def with_urls(fixture: str, make: Any) -> list[Job]:
    """Rewrite every URL field of the first entry with make(key, entry), then parse."""
    variant = copy.deepcopy(load_fixture(fixture))
    entry = entries(variant)[0]
    for key in URL_KEYS:
        if key in entry:
            entry[key] = make(key, entry)
    return variant


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
def test_extra_link_to_another_board_gets_canonical_url(
    adapter: ModuleType, company: Company, fixture: str
) -> None:
    hosts = {"greenhouse": "job-boards.greenhouse.io", "lever": "jobs.lever.co"}
    host = hosts.get(company.platform, "jobs.ashbyhq.com")
    variant = with_urls(fixture, lambda key, e: f"https://{host}/someothercorp/1")
    job = adapter.parse(company, variant)[0]
    assert "someothercorp" not in job.url + job.apply_url
    for link in (job.url, job.apply_url):
        assert f"/{company.board}/" in link
        assert job.external_id in link


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
def test_extra_link_to_another_platforms_host_gets_canonical_url(
    adapter: ModuleType, company: Company, fixture: str
) -> None:
    other = {"greenhouse": "jobs.lever.co", "lever": "jobs.ashbyhq.com", "ashby": "jobs.lever.co"}
    host = other[company.platform]
    variant = with_urls(fixture, lambda key, e: f"https://{host}/{company.board}/1")
    job = adapter.parse(company, variant)[0]
    assert host not in job.url
    assert host not in job.apply_url
    assert job.external_id in job.url


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
def test_extra_same_board_different_case_is_kept(
    adapter: ModuleType, company: Company, fixture: str
) -> None:
    def upper_board(key: str, entry: dict[str, Any]) -> str:
        return entry[key].replace(f"/{company.board}/", f"/{company.board.upper()}/")

    variant = with_urls(fixture, upper_board)
    job = adapter.parse(company, variant)[0]
    assert f"/{company.board.upper()}/" in job.url
    assert f"/{company.board.upper()}/" in job.apply_url


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
def test_extra_invalid_board_makes_board_url_raise(
    adapter: ModuleType, company: Company, fixture: str
) -> None:
    bad = Company(company.name, company.platform, "a/../b", company.careers_page)
    with pytest.raises(ValueError, match="not a valid board name"):
        adapter.board_url(bad)


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
def test_x2_malformed_entry_is_skipped_with_warning(
    adapter: ModuleType,
    company: Company,
    fixture: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    variant = copy.deepcopy(load_fixture(fixture))
    del entries(variant)[1]["id"]
    with caplog.at_level(logging.WARNING):
        jobs = adapter.parse(company, variant)
    assert len(jobs) == 2
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert company.name in caplog.records[0].getMessage()


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
@pytest.mark.parametrize(
    "damage",
    [
        lambda e: e.update(id=None),
        lambda e: e.update(id=["x"]),
        lambda e: e.update(id=True),
        lambda e: e.update(id="a/../b"),  # not URL-safe: would go into a canonical path
        lambda e: e.update(id=""),
        lambda e: e.update(title=None, text=None),
        lambda e: e.update(title=123, text=123),
        lambda e: e.update(title="   ", text="   "),
    ],
    ids=["id-none", "id-list", "id-bool", "id-path", "id-empty", "no-title", "title-int", "blank"],
)
def test_extra_bad_entries_are_skipped(
    adapter: ModuleType, company: Company, fixture: str, damage: Any
) -> None:
    variant = copy.deepcopy(load_fixture(fixture))
    damage(entries(variant)[0])
    assert len(adapter.parse(company, variant)) == 2


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
def test_extra_non_dict_entry_is_skipped(
    adapter: ModuleType, company: Company, fixture: str, caplog: pytest.LogCaptureFixture
) -> None:
    variant = copy.deepcopy(load_fixture(fixture))
    entries(variant).insert(0, "oops")
    with caplog.at_level(logging.WARNING):
        assert len(adapter.parse(company, variant)) == 3
    assert len(caplog.records) == 1


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
@pytest.mark.parametrize("payload", [None, "text", 5, {}, {"jobs": "x"}, {"jobs": None}])
def test_x3_wrong_top_level_shape_raises(
    adapter: ModuleType, company: Company, fixture: str, payload: Any
) -> None:
    # None of these is a valid payload for any platform (Lever needs a list, the others
    # need an object with a "jobs" list).
    with pytest.raises(ValueError, match=company.name):
        adapter.parse(company, payload)


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
def test_x3_wrong_shape_swapped_between_platforms(
    adapter: ModuleType, company: Company, fixture: str
) -> None:
    right = load_fixture(fixture)
    wrong = {"jobs": right} if isinstance(right, list) else right["jobs"]
    with pytest.raises(ValueError):
        adapter.parse(company, wrong)


@pytest.mark.parametrize(("adapter", "company", "fixture"), CASES)
def test_x4_fetch_calls_getter_with_board_url_only(
    adapter: ModuleType, company: Company, fixture: str
) -> None:
    getter = FakeGetter(load_fixture(fixture))
    jobs = adapter.fetch(company, getter)
    assert getter.calls == [(adapter.board_url(company), None)]
    assert len(jobs) == 3
    assert all(isinstance(job, Job) for job in jobs)


def test_extra_adapters_registry_and_platform_constants() -> None:
    assert set(ADAPTERS) == {"greenhouse", "lever", "ashby"}
    for name, module in ADAPTERS.items():
        assert name == module.PLATFORM


def test_extra_board_urls_match_the_spec_table() -> None:
    assert greenhouse.board_url(ANTHROPIC) == (
        "https://boards-api.greenhouse.io/v1/boards/anthropic/jobs?content=true"
    )
    assert ashby.board_url(RAMP) == (
        "https://api.ashbyhq.com/posting-api/job-board/ramp?includeCompensation=true"
    )


# ---------- _text helpers ----------


def test_x5_to_utc_iso() -> None:
    assert to_utc_iso("2026-10-19T11:17:24-04:00") == "2026-10-19T15:17:24Z"
    assert to_utc_iso("2026-04-07T17:12:35.753+00:00") == "2026-04-07T17:12:35Z"
    assert to_utc_iso("garbage") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-04-07T17:12:35Z", "2026-04-07T17:12:35Z"),
        ("2026-04-07T17:12:35.5Z", "2026-04-07T17:12:35Z"),
        ("2026-04-07T17:12:35", "2026-04-07T17:12:35Z"),  # naive -> UTC
        (" 2026-04-07T17:12:35Z ", "2026-04-07T17:12:35Z"),
        (1_700_000_000_000, "2023-11-14T22:13:20Z"),
        (1_700_000_000_000.9, "2023-11-14T22:13:20Z"),
        ("", None),
        (None, None),
        (True, None),
        (float("nan"), None),
        (float("inf"), None),
        (10**30, None),
        ([], None),
    ],
)
def test_extra_to_utc_iso_edge_cases(value: Any, expected: str | None) -> None:
    assert to_utc_iso(value) == expected


def test_extra_clean() -> None:
    assert clean("  a \n  b\t") == "a b"
    assert clean(None) == ""
    assert clean(5) == ""


def test_extra_html_to_text_blocks_lists_and_skips() -> None:
    html = (
        "<style>p{color:red}</style><h2>Title</h2><p>One<br>two<br/>three</p>"
        "<ul><li>a</li><li>b &amp; c</li></ul><script>alert(1)</script>"
        "<div>end</div>\n\n\n\n<div>spaced   </div>"
    )
    assert html_to_text(html) == "Title\n\nOne\ntwo\nthree\n\n- a\n- b & c\n\nend\n\nspaced"


def test_extra_html_to_text_strips_trailing_spaces_and_collapses_blanks() -> None:
    assert html_to_text("<p>a   </p><p></p><p></p><p></p><p>b</p>") == "a\n\nb"
    assert html_to_text("") == ""
    assert html_to_text("plain text") == "plain text"


def test_v5_ashby_compensation_is_added_at_the_end() -> None:
    first = ashby.parse(RAMP, load_fixture("ashby_ramp.json"))[0]
    assert first.description.startswith("ABOUT RAMP")
    assert first.description.endswith("Compensation: $211.4K - $290.6K")


def test_v5_ashby_compensation_hidden_when_not_displayed() -> None:
    data = load_fixture("ashby_ramp.json")
    data["jobs"][0]["shouldDisplayCompensationOnJobPostings"] = False
    assert "Compensation:" not in ashby.parse(RAMP, data)[0].description
    del data["jobs"][0]["compensation"]
    data["jobs"][0]["shouldDisplayCompensationOnJobPostings"] = True
    assert "Compensation:" not in ashby.parse(RAMP, data)[0].description
