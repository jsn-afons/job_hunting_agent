"""Tests for discover.py. Spec IDs D1-D5 in docs/SPEC.md section 17."""

from __future__ import annotations

import csv
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import load_fixture

from jobhunt import discover
from jobhunt.discover import DiscoverError
from jobhunt.hosts import READ_HOSTS, check_url
from jobhunt.models import Company
from jobhunt.net import FetchError, NotFound
from jobhunt.sources import ashby, greenhouse, lever

DOL_HEADER = [
    "CASE_NUMBER",
    "CASE_STATUS",
    "DECISION_DATE",
    "VISA_CLASS",
    "JOB_TITLE",
    "SOC_TITLE",
    "EMPLOYER_NAME",
    "WORKSITE_STATE",
    "PW_WAGE_LEVEL",
]


def dol_row(
    employer: str,
    title: str,
    *,
    level: str = "II",
    state: str = "NY",
    status: str = "Certified",
    visa: str = "H-1B",
    decided: str = "2026-03-01",
) -> list[Any]:
    return ["I-200", status, decided, visa, title, "Software Developers", employer, state, level]


DOL_ROWS = [
    dol_row("Acme Corp", "Software Engineer", level="III"),
    dol_row("ACME CORPORATION", "Backend Engineer", level="IV", decided="2026-06-01"),
    dol_row("Acme, Inc.", "Data Scientist", level="II"),
    dol_row("Beta LLC", "Software Developer", level="I"),
    dol_row("Gamma Inc", "Software Engineer", status="Denied"),
    dol_row("Gamma Inc", "Software Engineer", status="Certified-Withdrawn"),
    dol_row("Delta Ltd", "Software Engineer", visa="H-1B1 Chile"),
    dol_row("Zeta LLC", "Software Engineer", level="I", state="CA"),
]


def write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


def write_xlsx(path: Path, header: list[str], rows: list[list[Any]]) -> Path:
    from openpyxl import Workbook  # noqa: PLC0415

    book = Workbook()
    sheet = book.active
    sheet.append(header)
    for row in rows:
        sheet.append([datetime.fromisoformat(c) if c == "2026-03-01" else c for c in row])
    book.save(path)
    return path


def rank(path: Path, **kwargs: Any) -> list[discover.Sponsor]:
    has_titles, rows = discover.read_sponsors(path)
    return discover.aggregate(rows, has_titles=has_titles, **kwargs)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ---------------------------------------------------------------- D1: reading and ranking


@pytest.mark.parametrize("kind", ["csv", "xlsx"])
def test_d1_csv_and_xlsx_rank_the_same(tmp_path: Path, kind: str) -> None:
    write = write_csv if kind == "csv" else write_xlsx
    path = write(tmp_path / f"lca.{kind}", DOL_HEADER, DOL_ROWS)
    ranked = rank(path, phrases=["engineer"])
    assert [s.key for s in ranked] == ["acme", "zeta"]  # Beta has no "engineer" title
    acme = ranked[0]
    assert acme.name in {"Acme Corp", "ACME CORPORATION", "Acme, Inc."}
    assert (acme.filings, acme.matched, acme.high) == (3, 2, 2)  # three spellings, one employer
    assert acme.high_share == 1.0
    assert acme.score == pytest.approx(3.0)
    assert acme.last_date == "2026-06-01"
    assert acme.states == {"NY": 2}
    assert ranked[1].score == pytest.approx(1.0)


def test_d1_denied_withdrawn_and_other_visas_are_not_counted(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "lca.csv", DOL_HEADER, DOL_ROWS)
    keys = {s.key for s in rank(path)}
    assert keys == {"acme", "beta", "zeta"}  # not gamma (denied, withdrawn) or delta (H-1B1)


def test_d1_no_phrases_means_every_job_matches(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "lca.csv", DOL_HEADER, DOL_ROWS)
    acme = next(s for s in rank(path) if s.key == "acme")
    assert acme.matched == 3


def test_d1_state_filter(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "lca.csv", DOL_HEADER, DOL_ROWS)
    assert [s.key for s in rank(path, states=["ca"])] == ["zeta"]


def test_d1_header_names_are_matched_loosely(tmp_path: Path) -> None:
    header = ["Employer Name", "Job Title", "Worksite State", "Case Status"]
    path = write_csv(
        tmp_path / "x.csv", header, [["Acme Corp", "Software Engineer", "ny", "Certified"]]
    )
    assert rank(path, phrases=["engineer"])[0].states == {"NY": 1}


def test_d1_a_file_that_counts_approvals_has_no_titles(tmp_path: Path) -> None:
    header = [
        "Fiscal Year",
        "Employer",
        "Initial Approval",
        "Initial Denial",
        "Continuing Approval",
        "State",
    ]
    rows = [
        [2025, "Acme Corp", "4", "1", "6", "NY"],
        [2024, "Acme Corp", "1", "0", "0", "NY"],
        [2025, "Solo LLC", "0", "0", "0", "TX"],
    ]
    path = write_csv(tmp_path / "uscis.csv", header, rows)
    has_titles, _rows = discover.read_sponsors(path)
    assert has_titles is False
    ranked = rank(path, phrases=["engineer"])  # the words cannot be applied: no titles
    assert [(s.key, s.filings) for s in ranked] == [("acme", 11)]


def test_d1_employer_keys() -> None:
    assert discover.employer_key("The Acme Corp., Inc.") == "the acme"
    assert discover.employer_key("Smith & Sons LLC") == "smith and sons"
    assert discover.employer_key("Anthropic PBC") == "anthropic"
    assert discover.employer_key("Acme Incorporated") == "acme"
    assert discover.employer_key("Inc.") == ""


def test_d1_to_dict_is_plain_data(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "lca.csv", DOL_HEADER, DOL_ROWS)
    data = rank(path, phrases=["engineer"])[0].to_dict()
    assert data["key"] == "acme" and data["top_titles"] and data["high_wage_share"] == 1.0


# ---------------------------------------------------------------- D2: bad files


def test_d2_a_file_without_an_employer_column_lists_the_headers_it_found(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "x.csv", ["Company", "Count"], [["Acme", "3"]])
    with pytest.raises(DiscoverError, match=r"no employer column.*Company, Count"):
        discover.read_sponsors(path)


def test_d2_unsupported_missing_and_empty_files(tmp_path: Path) -> None:
    other = tmp_path / "x.pdf"
    other.write_text("hi")
    with pytest.raises(DiscoverError, match="unsupported"):
        discover.read_sponsors(other)
    with pytest.raises(DiscoverError, match="cannot read"):
        discover.read_sponsors(tmp_path / "missing.csv")
    empty = tmp_path / "empty.csv"
    empty.write_text("")
    with pytest.raises(DiscoverError, match="empty"):
        discover.read_sponsors(empty)


def test_d2_a_fake_xlsx_is_refused_clearly(tmp_path: Path) -> None:
    fake = tmp_path / "fake.xlsx"
    fake.write_text("this is not a spreadsheet")
    with pytest.raises(DiscoverError, match="cannot read fake.xlsx as a spreadsheet"):
        discover.read_sponsors(fake)


def test_d2_size_and_row_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_csv(tmp_path / "lca.csv", DOL_HEADER, DOL_ROWS)
    monkeypatch.setattr(discover, "MAX_FILE_BYTES", 10)
    with pytest.raises(DiscoverError, match="limit"):
        discover.read_sponsors(path)
    monkeypatch.setattr(discover, "MAX_FILE_BYTES", 10_000_000)
    monkeypatch.setattr(discover, "MAX_ROWS", 2)
    with pytest.raises(DiscoverError, match="more than 2 rows"):
        rank(path)


# ---------------------------------------------------------------- D3: finding boards


class ProbeClient:
    """Serves saved boards by URL; any other board is a 404. Records every URL."""

    def __init__(self, extra: dict[str, Any] | None = None) -> None:
        def url(adapter: Any, platform: str, board: str) -> str:
            return str(adapter.board_url(Company("x", platform, board, "https://x.invalid/")))  # type: ignore[arg-type]

        self.boards: dict[str, Any] = {
            url(greenhouse, "greenhouse", "anthropic"): load_fixture("greenhouse_anthropic.json"),
            url(lever, "lever", "palantir"): load_fixture("lever_palantir.json"),
            url(ashby, "ashby", "ramp"): load_fixture("ashby_ramp.json"),
            url(greenhouse, "greenhouse", "emptyco"): {"jobs": []},
        }
        self.boards.update(extra or {})
        self.asked: list[str] = []

    def __enter__(self) -> ProbeClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any:
        self.asked.append(url)
        value = self.boards.get(url)
        if value is None:
            raise NotFound("not found (HTTP 404)", url, 404)
        if isinstance(value, Exception):
            raise value
        return value


def test_d3_board_guesses() -> None:
    assert discover.board_guesses("acme labs") == ["acmelabs", "acme-labs"]
    assert discover.board_guesses("ramp") == ["ramp"]
    assert discover.board_guesses("ab") == []  # too short to trust
    assert discover.board_guesses("bad/name") == []


def test_d3_a_probe_finds_the_board_and_counts_matches() -> None:
    client = ProbeClient()
    hits, failures = discover.probe_boards(
        client, "anthropic", ["account executive"], lambda s: None
    )
    assert failures == 0
    assert len(hits) == 1
    hit = hits[0]
    assert (hit.platform, hit.board) == ("greenhouse", "anthropic")
    assert (hit.open_jobs, hit.matching_jobs) == (3, 2)
    assert all("account executive" in t.lower() for t in hit.sample_titles)
    assert hit.sample_url.startswith("https://job-boards.greenhouse.io/anthropic/")


def test_d3_a_board_with_no_matching_jobs_is_still_a_hit_with_zero_matches() -> None:
    hits, _failures = discover.probe_boards(ProbeClient(), "anthropic", ["welder"], lambda s: None)
    assert [(h.open_jobs, h.matching_jobs, h.sample_titles) for h in hits] == [(3, 0, ())]
    assert hits[0].sample_url  # it still gives a job to open, to check the company


def test_d3_404s_empty_boards_and_failures() -> None:
    client = ProbeClient()
    assert discover.probe_boards(client, "nobody", [], lambda s: None) == ([], 0)
    assert discover.probe_boards(client, "emptyco", [], lambda s: None) == ([], 0)
    flaky_url = greenhouse.board_url(Company("x", "greenhouse", "flaky", "https://x.invalid/"))
    client.boards[flaky_url] = FetchError("unexpected HTTP 500", flaky_url, 500)
    assert discover.probe_boards(client, "flaky", [], lambda s: None) == ([], 1)


def test_d3_every_request_goes_to_an_allowed_host_and_pauses() -> None:
    client = ProbeClient()
    pauses: list[float] = []
    discover.probe_boards(client, "acme labs", [], pauses.append)
    assert len(client.asked) == 6  # two names x three platforms
    assert len(pauses) == 6
    for url in client.asked:
        check_url(url, READ_HOSTS)


def saved_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    path = write_csv(
        tmp_path / "lca.csv",
        DOL_HEADER,
        [
            dol_row("Anthropic Inc", "Software Engineer", level="IV"),
            dol_row("Palantir Corp", "Software Engineer", level="III"),
            dol_row("Ramp Inc", "Backend Engineer", level="II"),
            dol_row("Nowhere Inc", "Software Engineer", level="I"),
        ],
    )
    has_titles, rows = discover.read_sponsors(path)
    sponsors = discover.aggregate(rows, has_titles=has_titles, phrases=["engineer"])
    discover.save_sponsors(
        home,
        source="lca.csv",
        phrases=["engineer"],
        states=[],
        has_titles=has_titles,
        sponsors=sponsors,
    )
    return home


def test_d3_find_candidates_skips_listed_employers_and_boards(tmp_path: Path) -> None:
    home = saved_home(tmp_path)
    result = discover.find_candidates(
        home,
        ProbeClient(),
        listed_names={"palantir"},  # already on the user's list
        listed_boards={("ashby", "ramp")},  # listed under another name
        limit=10,
        pause=lambda s: None,
    )
    assert result["checked"] == 3  # palantir was not probed
    assert [c["employer"] for c in result["candidates"]] == ["Anthropic Inc"]
    candidate = result["candidates"][0]
    assert candidate["platform"] == "greenhouse"
    assert candidate["sponsor"]["high_wage_share"] == 1.0


def test_d3_the_limit_bounds_the_work(tmp_path: Path) -> None:
    client = ProbeClient()
    result = discover.find_candidates(
        saved_home(tmp_path),
        client,
        listed_names=set(),
        listed_boards=set(),
        limit=1,
        pause=lambda s: None,
    )
    assert result["checked"] == 1 and len(client.asked) == 3  # one name, three platforms


def test_d3_candidates_are_saved_privately_and_can_be_loaded(tmp_path: Path) -> None:
    home = saved_home(tmp_path)
    discover.find_candidates(
        home, ProbeClient(), listed_names=set(), listed_boards=set(), limit=10, pause=lambda s: None
    )
    saved = home / "discover" / "candidates.json"
    assert mode(saved) == 0o600 and mode(home / "discover") == 0o700
    assert mode(home / "discover" / "sponsors.json") == 0o600
    assert len(discover.load_candidates(home)["candidates"]) == 3


def test_d3_nothing_saved_yet_says_what_to_run(tmp_path: Path) -> None:
    with pytest.raises(DiscoverError, match="discover sponsors"):
        discover.load_sponsors(tmp_path)
    with pytest.raises(DiscoverError, match="discover boards"):
        discover.load_candidates(tmp_path)


def test_d3_only_the_top_employers_are_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(discover, "TOP_SAVED", 2)
    home = saved_home(tmp_path)
    assert len(discover.load_sponsors(home)["sponsors"]) == 2
    assert discover.load_sponsors(home)["total_matching_employers"] == 4
