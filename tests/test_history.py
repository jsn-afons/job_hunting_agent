"""Spec section 19: employer sponsor history."""

from __future__ import annotations

import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_cli import _no_sleep, home, run, synced  # noqa: F401
from test_discover import DOL_HEADER, dol_row, write_csv

from jobhunt import discover
from jobhunt.cli import main
from jobhunt.plan import parse_plan
from jobhunt.rank import apply_value, rank

NOW = datetime(2026, 12, 4, tzinfo=UTC)


def history_of(path: Path, **kwargs: Any) -> dict[str, dict[str, Any]]:
    has_titles, rows = discover.read_sponsors(path)
    history: dict[str, dict[str, Any]] = {}
    discover.aggregate(rows, has_titles=has_titles, history=history, **kwargs)
    return history


def test_h1_history_keeps_employers_the_filters_hide(tmp_path: Path) -> None:
    path = write_csv(
        tmp_path / "lca.csv",
        DOL_HEADER,
        [
            dol_row("Acme Corp", "Software Engineer", level="III", decided="2026-01-01"),
            dol_row("ACME, Inc.", "Sales Rep", level="I", decided="2026-06-01"),
            dol_row("Beta LLC", "Chef", state="TX"),
            dol_row("Beta LLC", "Chef", status="Denied"),  # not counted
        ],
    )
    history = history_of(path, phrases=["engineer"], states=["NY"])
    assert set(history) == {"acme", "beta"}  # Beta fails both filters but is still recorded
    assert history["acme"]["filings"] == 2 and history["acme"]["high"] == 1
    assert history["acme"]["last"] == "2026-06-01"
    assert history["beta"]["filings"] == 1


def test_h2_saved_file_is_private_and_round_trips(tmp_path: Path) -> None:
    history = {"acme": {"name": "Acme", "filings": 4, "high": 1, "last": "2026-06-01"}}
    path = discover.save_history(tmp_path, source="lca.csv", history=history)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    loaded = discover.load_history(tmp_path)
    assert loaded is not None and loaded["source"] == "lca.csv"
    assert loaded["employers"]["acme"] == {
        "name": "Acme",
        "filings": 4,
        "high_wage_share": 0.25,
        "last_date": "2026-06-01",
    }


def test_h2_cap_keeps_the_largest_and_missing_or_broken_reads_as_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert discover.load_history(tmp_path) is None
    monkeypatch.setattr(discover, "MAX_HISTORY", 2)
    history = {
        k: {"name": k, "filings": n, "high": 0, "last": ""}
        for k, n in (("a", 1), ("b", 9), ("c", 5))
    }
    discover.save_history(tmp_path, source="x", history=history)
    loaded = discover.load_history(tmp_path)
    assert loaded is not None and set(loaded["employers"]) == {"b", "c"}
    assert loaded["truncated"] is True
    (tmp_path / "discover" / "history.json").write_text("{nope")
    assert discover.load_history(tmp_path) is None
    (tmp_path / "discover" / "history.json").write_text('{"employers": 3}')
    assert discover.load_history(tmp_path) is None


def job(job_id: int, company: str, description: str = "") -> dict[str, Any]:
    return {
        "id": job_id,
        "company": company,
        "title": "engineer",
        "description": description,
        "location": None,
        "remote": None,
        "posted_at": None,
        "first_seen": "2026-12-01T00:00:00Z",
        "state": "found",
    }


EMPLOYERS = {
    "strong": {"name": "Strong", "filings": 50, "high_wage_share": 0.5, "last_date": "2026-01-01"},
    "weak": {"name": "Weak", "filings": 3, "high_wage_share": 0.0, "last_date": "2025-01-01"},
}


def value_run(jobs: list[dict[str, Any]], mode: str, history: dict[str, Any] | None = EMPLOYERS):
    plan = parse_plan(
        {
            "version": 1,
            "nodes": [{"id": "n", "weight": 1, "phrases": ["engineer"]}],
            "value": {"sponsorship": mode},
        }
    )
    ranked = rank(jobs, plan, now=NOW, top=50)
    return apply_value(
        ranked,
        {j["id"]: j for j in jobs},
        {},
        plan.value,
        sponsorship_default="ignore",
        history=history,
    )


def test_h3_strong_history_boosts_only_when_sponsorship_matters() -> None:
    jobs = [job(1, "Strong Inc"), job(2, "Weak LLC"), job(3, "Nobody Ltd")]
    report = value_run(jobs, "exclude_no")
    by_id = {i.job_id: i for i in report.items}
    assert by_id[1].score == pytest.approx(by_id[1].base_score * 1.15)
    assert "sponsor history x1.15" in by_id[1].notes
    assert by_id[2].score == by_id[2].base_score and by_id[2].history is not None
    assert by_id[3].score == by_id[3].base_score and by_id[3].history is None
    ignored = {i.job_id: i for i in value_run(jobs, "ignore").items}
    assert ignored[1].score == ignored[1].base_score


def test_h3_only_yes_keeps_strong_history_but_never_a_no() -> None:
    jobs = [
        job(1, "Strong Inc", "Remote."),
        job(2, "Strong Inc", "We are unable to sponsor visas."),
        job(3, "Weak LLC", "Remote."),
        job(4, "Weak LLC", "We do sponsor H-1B visas."),
    ]
    report = value_run(jobs, "only_yes")
    assert {i.job_id for i in report.items} == {1, 4}
    assert report.dropped == {"says it will not sponsor": 1, "does not say it sponsors": 1}


def test_h3_no_history_loaded_changes_nothing() -> None:
    jobs = [job(1, "Strong Inc")]
    item = value_run(jobs, "exclude_no", history=None).items[0]
    assert item.score == item.base_score


def test_h4_cli_loads_history_and_shows_it(
    home: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    synced(home, monkeypatch)
    plan = tmp_path / "p.json"
    plan.write_text(
        json.dumps(
            {
                "version": 1,
                "nodes": [{"id": "n", "weight": 1, "phrases": ["account", "executive"]}],
                "value": {"sponsorship": "prefer_yes"},
            }
        )
    )
    assert main(run(home, "plan", "set", str(plan))) == 0
    capsys.readouterr()
    assert main(run(home, "search", "rank", "--top", "3")) == 0
    assert "Sponsor history is not loaded" in capsys.readouterr().out

    rows = [dol_row("Anthropic PBC", "Software Engineer", level="IV") for _ in range(12)]
    rows.append(dol_row("Other Co", "Chef"))
    csv_path = write_csv(tmp_path / "lca.csv", DOL_HEADER, rows)
    assert main(run(home, "discover", "sponsors", str(csv_path), "--title", "engineer")) == 0
    assert "filing history of all 2 employers" in capsys.readouterr().out

    assert main(run(home, "search", "rank", "--top", "500", json_mode=True)) == 0
    ranked = json.loads(capsys.readouterr().out)["ranked"]
    anthropic = [r for r in ranked if r["company"] == "Anthropic"]
    assert anthropic and all(r["history"]["filings"] == 12 for r in anthropic)
    assert all(r["history"] is None for r in ranked if r["company"] != "Anthropic")
    assert main(run(home, "search", "rank", "--top", "2")) == 0
    out = capsys.readouterr().out
    assert "HISTORY" in out and "12 filings, last 2026-03" in out
    assert "Sponsor history is not loaded" not in out

    assert main(run(home, "job", "show", str(anthropic[0]["id"]))) == 0
    assert (
        "history:  12 filings, last 2026-03 (employer record in lca.csv)" in capsys.readouterr().out
    )
