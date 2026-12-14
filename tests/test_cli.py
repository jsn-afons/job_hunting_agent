"""Spec section 7: the CLI, driven through main([...]) with a fake HTTP getter."""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import shutil
import socketserver
import stat
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import load_fixture
from test_discover import DOL_HEADER, ProbeClient, dol_row, write_csv
from test_master import MASTER, RESUME_TEXT, variant

from jobhunt import cli
from jobhunt.cli import build_parser, main
from jobhunt.models import Company, FillOutcome, FormField, FormSnapshot, Job
from jobhunt.net import FetchError, NotFound
from jobhunt.sources import ashby, greenhouse, lever
from jobhunt.store import Store

ANTHROPIC = Company("Anthropic", "greenhouse", "anthropic", "https://www.anthropic.com/careers")
PALANTIR = Company("Palantir", "lever", "palantir", "https://www.palantir.com/careers/")
RAMP = Company("Ramp", "ashby", "ramp", "https://ramp.com/careers")


class FakeClient:
    """Stands in for SafeClient: a context manager with get_json."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.closed = False

    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any:
        value = self.responses[url]
        if isinstance(value, Exception):
            raise value
        return value

    def __enter__(self) -> FakeClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.closed = True


def good_responses() -> dict[str, Any]:
    return {
        greenhouse.board_url(ANTHROPIC): load_fixture("greenhouse_anthropic.json"),
        lever.board_url(PALANTIR): load_fixture("lever_palantir.json"),
        ashby.board_url(RAMP): load_fixture("ashby_ramp.json"),
    }


def install_client(monkeypatch: pytest.MonkeyPatch, responses: dict[str, Any]) -> FakeClient:
    client = FakeClient(responses)
    monkeypatch.setattr(cli, "make_client", lambda: client)
    return client


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "PAUSE", lambda seconds: None)


def walk(store: Store, job_id: int, *states: str) -> None:
    """Move a job through states using only the public transition API."""
    for state in states:
        store.transition(job_id, state)


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    assert main(["--home", str(path), "init"]) == 0
    return path


def run(home: Path, *argv: str, json_mode: bool = False) -> list[str]:
    flags = ["--home", str(home)] + (["--json"] if json_mode else [])
    return [*flags, *argv]


def synced(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_client(monkeypatch, good_responses())
    assert main(run(home, "search", "sync")) == 0


def first_job_id(home: Path) -> int:
    with Store(home / "jobhunt.db") as store:
        return store.list_jobs()[0]["id"]


def make_job(title: str, external_id: str = "zz1") -> Job:
    url = f"https://job-boards.greenhouse.io/anthropic/jobs/{external_id}"
    return Job(
        "greenhouse",
        "Anthropic",
        external_id,
        title,
        "Remote\x1b[2J",
        url,
        url,
        None,
        "d\x07d",
        None,
    )


def test_k1_init_creates_home_and_never_overwrites(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "h"
    assert main(["--home", str(home), "init"]) == 0
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    target = home / "companies.yaml"
    assert "Anthropic" in target.read_text()
    assert "jobhunt companies check" in capsys.readouterr().out
    target.write_text("companies: []  # edited\n")
    assert main(["--home", str(home), "init"]) == 0
    assert target.read_text() == "companies: []  # edited\n"
    assert "already exists" in capsys.readouterr().out


def test_k2_companies_check(home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(run(home, "companies", "check")) == 0
    assert "3 companies" in capsys.readouterr().out
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "companies:\n  - name: Acme\n    platform: lever\n    board: a/b\n"
        "    careers_page: https://acme.com\n"
    )
    assert main(run(home, "companies", "check", "--companies", str(bad))) == 1
    captured = capsys.readouterr()
    assert "entry 1 (Acme)" in captured.err
    assert captured.out == ""


def test_k3_sync_json_and_exit_codes(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = install_client(monkeypatch, good_responses())
    assert main(run(home, "search", "sync", json_mode=True)) == 0
    data = json.loads(capsys.readouterr().out)
    assert [r["company"] for r in data["results"]] == ["Anthropic", "Palantir", "Ramp"]
    assert all(r["ok"] and r["new"] == 3 for r in data["results"])
    assert client.closed

    responses = good_responses()
    responses[lever.board_url(PALANTIR)] = FetchError("down", "https://api.lever.co/x", 500)
    install_client(monkeypatch, responses)
    assert main(run(home, "search", "sync", json_mode=True)) == 2
    data = json.loads(capsys.readouterr().out)
    assert [r["ok"] for r in data["results"]] == [True, False, True]

    everything_down = {url: FetchError("down", url) for url in good_responses()}
    install_client(monkeypatch, everything_down)
    assert main(run(home, "search", "sync", json_mode=True)) == 3
    json.loads(capsys.readouterr().out)


def test_k4_list_json_filters_and_limit(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    capsys.readouterr()
    assert main(run(home, "search", "list", "--limit", "100", json_mode=True)) == 0
    jobs = json.loads(capsys.readouterr().out)["jobs"]
    assert len(jobs) == 9
    assert all("state" in j and "description" not in j for j in jobs)

    main(run(home, "job", "pick", str(jobs[0]["id"])))
    capsys.readouterr()
    main(run(home, "search", "list", "--state", "picked", json_mode=True))
    assert [j["id"] for j in json.loads(capsys.readouterr().out)["jobs"]] == [jobs[0]["id"]]
    main(run(home, "search", "list", "--company", "Ramp", json_mode=True))
    assert {j["company"] for j in json.loads(capsys.readouterr().out)["jobs"]} == {"Ramp"}
    main(run(home, "search", "list", "--limit", "2", json_mode=True))
    assert len(json.loads(capsys.readouterr().out)["jobs"]) == 2
    assert main(run(home, "search", "list", "--limit", "0", json_mode=True)) == 1
    assert capsys.readouterr().out == ""


def test_k5_pick_and_refuse_final(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    job_id = first_job_id(home)
    assert main(run(home, "job", "pick", str(job_id))) == 0
    with Store(home / "jobhunt.db") as store:
        assert store.state(job_id) == "picked"
        other = store.list_jobs()[1]["id"]
        walk(store, other, "picked", "preparing", "ready", "sending", "submitted")
    capsys.readouterr()
    assert main(run(home, "job", "pick", str(other))) == 1
    err = capsys.readouterr().err
    assert "Not allowed" in err and "Nothing changed" in err
    with Store(home / "jobhunt.db") as store:
        assert store.state(other) == "submitted"


def test_k6_resolve_choices_and_only_from_unknown(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    job_id = first_job_id(home)
    capsys.readouterr()
    assert main(run(home, "job", "resolve", str(job_id), "closed")) == 1  # not a valid choice
    assert "invalid choice" in capsys.readouterr().err
    assert main(run(home, "job", "resolve", str(job_id), "submitted")) == 1  # found, not unknown
    assert "Not allowed" in capsys.readouterr().err
    with Store(home / "jobhunt.db") as store:
        assert store.state(job_id) == "found"
        walk(store, job_id, "picked", "preparing", "ready", "sending", "unknown")
    assert main(run(home, "job", "resolve", str(job_id), "rejected")) == 0
    with Store(home / "jobhunt.db") as store:
        assert store.state(job_id) == "rejected"


def test_k7_sensitive_answer_refused(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(run(home, "answers", "set", "ssn", "123-45-6789")) == 1
    err = capsys.readouterr().err
    assert "type that field yourself" in err
    assert "123-45-6789" not in err
    with Store(home / "jobhunt.db") as store:
        assert store.list_answers() == []


def test_k8_pending_flow(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    job_id = first_job_id(home)
    with Store(home / "jobhunt.db") as store:
        for state in ("picked", "preparing", "needs_info"):
            store.transition(job_id, state)
        qid = store.add_pending_question(job_id, "notice", "What is your notice period?")
    capsys.readouterr()
    assert main(run(home, "answers", "pending", json_mode=True)) == 0
    questions = json.loads(capsys.readouterr().out)["questions"]
    assert [q["id"] for q in questions] == [qid]
    assert main(run(home, "answers", "pending")) == 0
    assert "notice period" in capsys.readouterr().out
    assert main(run(home, "answers", "answer", str(qid), "2 weeks", "--key", "notice_period")) == 0
    with Store(home / "jobhunt.db") as store:
        assert store.get_answer("notice_period") == "2 weeks"
        assert store.state(job_id) == "preparing"


def test_k9_history_json_in_order(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    job_id = first_job_id(home)
    main(run(home, "job", "pick", str(job_id)))
    main(run(home, "job", "close", str(job_id)))
    capsys.readouterr()
    assert main(run(home, "history", str(job_id), json_mode=True)) == 0
    rows = json.loads(capsys.readouterr().out)["history"]
    assert [(r["from_state"], r["to_state"]) for r in rows] == [
        (None, "found"),
        ("found", "picked"),
        ("picked", "closed"),
    ]


def _collect(parser: argparse.ArgumentParser) -> tuple[set[str], dict[str, Any]]:
    """Every command name and option string in the parser tree, plus the nested tree."""
    words: set[str] = set()
    tree: dict[str, Any] = {}
    for action in parser._actions:
        words.update(action.option_strings)
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                words.add(name)
                sub_words, tree[name] = _collect(sub)
                words |= sub_words
    return words, tree


def test_k10_commands_exact_and_nothing_named_submit_or_send() -> None:
    words, tree = _collect(build_parser())
    assert set(tree["job"]) == {"show", "pick", "close", "resolve", "check", "retry"}
    assert set(tree["apply"]) == {"prepare", "map", "automap", "approve", "fill", "auto"}
    assert set(tree["auto"]) == {"status", "on", "off", "set-cap", "set-min-score"}
    assert not [w for w in words if "submit" in w.lower() or "send" in w.lower()]


def test_k11_json_error_goes_to_stderr_only(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(run(home, "job", "show", "999", json_mode=True)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    error = json.loads(captured.err)["error"]
    assert error["type"] == "UnknownJob"
    assert error["message"].startswith("no job with id 999")
    assert "'" not in error["message"].split(".")[0]


def test_k12_env_home_and_flag_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_home, flag_home = tmp_path / "env", tmp_path / "flag"
    monkeypatch.setenv("JOBHUNT_HOME", str(env_home))
    assert main(["init"]) == 0
    assert (env_home / "companies.yaml").exists()
    assert main(["--home", str(flag_home), "init"]) == 0
    assert (flag_home / "companies.yaml").exists()


def test_k13_missing_companies_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--home", str(tmp_path / "empty"), "companies", "check"]) == 1
    assert "jobhunt init" in capsys.readouterr().err
    assert main(["--home", str(tmp_path / "empty"), "search", "sync"]) == 1
    assert "jobhunt init" in capsys.readouterr().err


def test_extra_job_show_includes_description_in_json(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    job_id = first_job_id(home)
    capsys.readouterr()
    assert main(run(home, "job", "show", str(job_id), json_mode=True)) == 0
    assert "description" in json.loads(capsys.readouterr().out)["job"]


def test_extra_usage_error_is_exit_1_and_json_on_stderr(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert main(["--home", str(tmp_path), "--json", "nonsense"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err)["error"]["type"] == "UsageError"


def test_extra_pick_from_scored_and_long_title_truncated(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    with Store(home / "jobhunt.db") as store:
        store.upsert_jobs([make_job("T" * 100)])
        long_id = store.list_jobs(company="Anthropic", limit=1)[0]["id"]
        store.transition(long_id, "scored")
    assert main(run(home, "job", "pick", str(long_id))) == 0
    capsys.readouterr()
    assert main(run(home, "search", "list", "--state", "picked")) == 0
    out = capsys.readouterr().out
    assert "T" * 57 + "..." in out and "T" * 58 not in out


def test_extra_pick_twice_and_scope_conflict(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    job_id = first_job_id(home)
    assert main(run(home, "job", "pick", str(job_id))) == 0
    assert main(run(home, "job", "pick", str(job_id))) == 1
    capsys.readouterr()
    assert main(run(home, "answers", "set", "k", "v", "--company", "A", "--job", "1")) == 1
    assert "not allowed with argument" in capsys.readouterr().err


def test_extra_answers_set_scopes_and_list(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(run(home, "answers", "set", "Notice Period", "2 weeks")) == 0
    assert main(run(home, "answers", "set", "visa", "no", "--company", "Ramp")) == 0
    capsys.readouterr()
    assert main(run(home, "answers", "list", json_mode=True)) == 0
    answers = json.loads(capsys.readouterr().out)["answers"]
    assert {(a["key"], a["scope"], a["scope_id"]) for a in answers} == {
        ("notice_period", "global", ""),
        ("visa", "company", "Ramp"),
    }


def test_extra_empty_states_print_hints(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(run(home, "search", "list")) == 0
    assert "search sync" in capsys.readouterr().out
    assert main(run(home, "answers", "pending")) == 0
    assert "No pending" in capsys.readouterr().out
    assert main(run(home, "history", "7")) == 1  # unknown job
    assert "no job with id 7" in capsys.readouterr().err


def test_extra_init_does_not_chmod_existing_folder(tmp_path: Path) -> None:
    folder = tmp_path / "Documents"
    folder.mkdir()
    folder.chmod(0o755)
    assert main(["--home", str(folder), "init"]) == 0
    assert stat.S_IMODE(folder.stat().st_mode) == 0o755
    assert (folder / "companies.yaml").exists()


def test_extra_terminal_escapes_stripped_from_plain_output_not_json(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    title = "Eng\x1b[2J\x07ineer"
    with Store(home / "jobhunt.db") as store:
        store.upsert_jobs([make_job(title)])
        job_id = store.list_jobs()[0]["id"]
    for argv in (("search", "list"), ("job", "show", str(job_id))):
        assert main(run(home, *argv)) == 0
        out = capsys.readouterr().out
        assert "\x1b" not in out and "\x07" not in out
        assert "Eng[2Jineer" in out
    assert main(run(home, "job", "show", str(job_id), json_mode=True)) == 0
    assert json.loads(capsys.readouterr().out)["job"]["title"] == title


@pytest.mark.parametrize("bad", ["0", "-1", "abc"])
def test_extra_limit_must_be_positive(
    home: Path, bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(run(home, "search", "list", "--limit", bad)) == 1
    assert main(run(home, "history", "--limit", bad)) == 1
    assert "--limit" in capsys.readouterr().err


def test_extra_state_filter_must_be_a_known_state(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(run(home, "search", "list", "--state", "bogus")) == 1
    assert "invalid choice" in capsys.readouterr().err


# ---- v0.2 commands (spec section 14) ---------------------------------------------------------

RESUME = Path(__file__).parent / "fixtures" / "resume.pdf"


def write_json(path: Path, data: Any) -> Path:
    path.write_text(json.dumps(data))
    return path


def plan_data(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": 1,
        "nodes": [{"id": "role", "weight": 3, "phrases": ["engineer", "Manager\x1b[2J"]}],
    }
    return data | overrides


def test_k14_profile_import_and_show(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(run(home, "profile", "import", str(RESUME), json_mode=True)) == 0
    imported = json.loads(capsys.readouterr().out)
    assert imported["chars"] > 200 and imported["resume"].endswith("resume.pdf")
    assert stat.S_IMODE((home / "profile" / "resume.pdf").stat().st_mode) == 0o600

    assert main(run(home, "answers", "set", "First Name", "Ada")) == 0
    assert main(run(home, "answers", "set", "email", "a@b.co", "--company", "Ramp")) == 0
    capsys.readouterr()
    assert main(run(home, "profile", "show", json_mode=True)) == 0
    shown = json.loads(capsys.readouterr().out)
    missing = {m["key"] for m in shown["missing"]}
    assert shown["chars"] == imported["chars"]
    assert "first_name" not in missing  # saved globally
    assert "email" in missing  # only a company-scoped answer exists
    assert all(m["question"] for m in shown["missing"])
    assert main(run(home, "profile", "show")) == 0
    out = capsys.readouterr().out
    assert "characters" in out and "last_name" in out


def test_k14_profile_errors(home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(run(home, "profile", "show", json_mode=True)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    error = json.loads(captured.err)["error"]
    assert error["type"] == "ProfileError" and "profile import" in error["message"]
    short = tmp_path / "short.txt"
    short.write_text("too short")
    assert main(run(home, "profile", "import", str(short))) == 1
    assert "scanned" in capsys.readouterr().err
    assert main(run(home, "profile", "import", str(tmp_path / "nope.pdf"))) == 1
    assert "not a file" in capsys.readouterr().err


def test_k15_plan_set_and_show(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = write_json(tmp_path / "p.json", plan_data(demote=[{"phrase": "staff", "factor": 0.5}]))
    assert main(run(home, "plan", "set", str(src))) == 0
    saved = home / "plan.json"
    assert saved.read_text() == src.read_text()
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    capsys.readouterr()
    assert main(run(home, "plan", "show")) == 0
    out = capsys.readouterr().out
    assert "role" in out and "staff: x0.5" in out
    assert "\x1b" not in out and "manager[2j" in out  # phrases come from an AI file
    assert main(run(home, "plan", "show", json_mode=True)) == 0
    assert json.loads(capsys.readouterr().out)["plan"]["nodes"][0]["id"] == "role"


def test_k15_plan_set_invalid_keeps_old_plan_and_show_needs_plan(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(run(home, "plan", "show")) == 1
    assert "plan set" in capsys.readouterr().err
    good = write_json(tmp_path / "good.json", plan_data())
    assert main(run(home, "plan", "set", str(good))) == 0
    bad = write_json(
        tmp_path / "bad.json", plan_data(nodes=[{"id": "x", "weight": 0, "phrases": ["a"]}])
    )
    capsys.readouterr()
    assert main(run(home, "plan", "set", str(bad), json_mode=True)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    error = json.loads(captured.err)["error"]
    assert error["type"] == "PlanError" and "nodes[0].weight" in error["message"]
    assert (home / "plan.json").read_text() == good.read_text()


def test_k16_search_rank_all_jobs_and_json(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with Store(home / "jobhunt.db") as store:
        store.upsert_jobs(
            [make_job("Python Engineer", f"id{n}") for n in range(60)]
            + [make_job("Chef", "chef1"), make_job("Python Engineer \x1b[2Jx", "esc1")]
        )
    plan = write_json(
        tmp_path / "p.json",
        {"version": 1, "nodes": [{"id": "role", "weight": 2, "phrases": ["python engineer"]}]},
    )
    assert main(run(home, "plan", "set", str(plan))) == 0
    capsys.readouterr()
    assert main(run(home, "search", "rank", "--top", "100", json_mode=True)) == 0
    ranked = json.loads(capsys.readouterr().out)["ranked"]
    assert len(ranked) == 61  # more than list_jobs' default 50; the Chef scores zero
    assert ranked[0]["matched"] == {"role": "python engineer"}
    assert {"id", "score", "company", "title"} <= set(ranked[0])
    assert main(run(home, "search", "rank", "--top", "3")) == 0
    out = capsys.readouterr().out
    assert "role=python engineer" in out and "\x1b" not in out
    assert len(out.strip().splitlines()) == 5  # header, 3 jobs, next step


def test_k16_search_rank_needs_plan(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(run(home, "search", "rank")) == 1
    assert "plan set" in capsys.readouterr().err
    assert main(run(home, "search", "rank", "--top", "0")) == 1
    assert "--top" in capsys.readouterr().err


def scores_file(tmp_path: Path, entries: list[Any]) -> Path:
    return write_json(tmp_path / "scores.json", {"scores": entries})


def test_k17_score_save(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    with Store(home / "jobhunt.db") as store:
        ids = [j["id"] for j in store.list_jobs(limit=2)]
    entries = [
        {"job_id": ids[0], "score": 5, "reason": "  great python match  "},
        {"job_id": ids[1], "score": 1, "reason": "wrong seniority level"},
    ]
    capsys.readouterr()
    assert (
        main(run(home, "score", "save", str(scores_file(tmp_path, entries)), json_mode=True)) == 0
    )
    assert json.loads(capsys.readouterr().out)["saved"] == 2
    with Store(home / "jobhunt.db") as store:
        assert store.state(ids[0]) == "scored"
        assert store.get_score(ids[0])["reason"] == "great python match"


@pytest.mark.parametrize(
    ("entry", "fragment"),
    [
        ({"job_id": 1, "score": 6, "reason": "long enough reason"}, "scores[0].score"),
        ({"job_id": 1, "score": True, "reason": "long enough reason"}, "scores[0].score"),
        ({"job_id": 1, "score": 3.0, "reason": "long enough reason"}, "scores[0].score"),
        ({"job_id": 1, "score": 3, "reason": "  short   "}, "scores[0].reason"),
        ({"job_id": 1, "score": 3, "reason": "x" * 501}, "scores[0].reason"),
        ({"job_id": True, "score": 3, "reason": "long enough reason"}, "scores[0].job_id"),
        ({"job_id": "1", "score": 3, "reason": "long enough reason"}, "scores[0].job_id"),
        ({"job_id": 1, "score": 3}, "must be an object with job_id"),
    ],
)
def test_k17_score_save_rejects_bad_entries(
    home: Path,
    tmp_path: Path,
    entry: dict[str, Any],
    fragment: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(run(home, "score", "save", str(scores_file(tmp_path, [entry])))) == 1
    assert fragment in capsys.readouterr().err


def test_k17_score_save_limits_and_store_errors(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    too_many = [{"job_id": n, "score": 3, "reason": "long enough reason"} for n in range(1, 52)]
    assert main(run(home, "score", "save", str(scores_file(tmp_path, too_many)))) == 1
    assert "1 to 50" in capsys.readouterr().err
    assert main(run(home, "score", "save", str(tmp_path / "missing.json"))) == 1
    assert "cannot read" in capsys.readouterr().err
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{nope")
    assert main(run(home, "score", "save", str(bad_json))) == 1
    assert "not valid JSON" in capsys.readouterr().err
    # a picked job is refused by the store, and the whole batch rolls back
    synced(home, monkeypatch)
    with Store(home / "jobhunt.db") as store:
        first, second = (j["id"] for j in store.list_jobs(limit=2))
        store.transition(second, "picked")
    entries = [
        {"job_id": first, "score": 4, "reason": "long enough reason"},
        {"job_id": second, "score": 4, "reason": "long enough reason"},
    ]
    capsys.readouterr()
    assert main(run(home, "score", "save", str(scores_file(tmp_path, entries)))) == 1
    assert "Not allowed" in capsys.readouterr().err
    with Store(home / "jobhunt.db") as store:
        assert store.get_score(first) is None


class LivenessGetter:
    """A fake getter: NotFound for the listed ids, {} (open) for every other."""

    def __init__(self, closed_ids: set[str]) -> None:
        self.closed_ids = closed_ids

    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any:
        if url.rsplit("/", 1)[-1] in self.closed_ids:
            raise NotFound("not found", url, 404)
        return {}

    def __enter__(self) -> LivenessGetter:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


def anthropic_ids(home: Path) -> list[tuple[int, str]]:
    with Store(home / "jobhunt.db") as store:
        jobs = store.list_jobs(company="Anthropic", limit=10)
    return [(j["id"], j["external_id"]) for j in jobs]


def test_k18_job_check_closes_closed_and_keeps_open(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    (gone_id, gone_ext), (open_id, _) = anthropic_ids(home)[:2]
    monkeypatch.setattr(cli, "make_client", lambda: LivenessGetter({gone_ext}))
    capsys.readouterr()
    assert main(run(home, "job", "check", str(gone_id), json_mode=True)) == 0
    result = json.loads(capsys.readouterr().out)
    assert (result["liveness"], result["state"]) == ("closed", "closed")
    assert main(run(home, "job", "check", str(open_id))) == 0
    assert "still open" in capsys.readouterr().out
    with Store(home / "jobhunt.db") as store:
        assert store.state(gone_id) == "closed"
        assert store.state(open_id) == "found"


def test_k18_job_check_closed_posting_but_state_cannot_close(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    job_id, ext = anthropic_ids(home)[0]
    with Store(home / "jobhunt.db") as store:
        walk(store, job_id, "picked", "preparing", "ready", "sending", "submitted")
    monkeypatch.setattr(cli, "make_client", lambda: LivenessGetter({ext}))
    capsys.readouterr()
    assert main(run(home, "job", "check", str(job_id))) == 0
    assert "Nothing changed" in capsys.readouterr().out
    with Store(home / "jobhunt.db") as store:
        assert store.state(job_id) == "submitted"


def test_k18_job_check_company_removed_from_file(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    job_id, _ = anthropic_ids(home)[0]
    (home / "companies.yaml").write_text(
        "companies:\n  - name: Ramp\n    platform: ashby\n    board: ramp\n"
        "    careers_page: https://ramp.com/careers\n"
    )
    monkeypatch.setattr(cli, "make_client", lambda: LivenessGetter(set()))
    capsys.readouterr()
    assert main(run(home, "job", "check", str(job_id), json_mode=True)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no longer in" in json.loads(captured.err)["error"]["message"]
    assert main(run(home, "job", "check", "999")) == 1
    assert "no job with id 999" in capsys.readouterr().err


def pending_job(home: Path, monkeypatch: pytest.MonkeyPatch, **question: Any) -> tuple[int, int]:
    synced(home, monkeypatch)
    job_id = first_job_id(home)
    with Store(home / "jobhunt.db") as store:
        walk(store, job_id, "picked", "preparing", "needs_info")
        qid = store.add_pending_question(
            job_id, "notice", "What is your notice period?", **question
        )
    return job_id, qid


def test_k19_answer_uses_hint_and_scope_and_accept(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    job_id, qid = pending_job(
        home, monkeypatch, answer_key_hint="notice_period", suggestion="2 weeks"
    )
    capsys.readouterr()
    assert main(run(home, "answers", "pending")) == 0
    out = capsys.readouterr().out
    assert f"suggestion for {qid}: 2 weeks" in out and "answers accept" in out
    assert main(run(home, "answers", "accept", str(qid), json_mode=True)) == 0
    assert json.loads(capsys.readouterr().out) == {"question_id": qid}
    with Store(home / "jobhunt.db") as store:
        assert store.get_answer("notice_period") == "2 weeks"
        assert store.state(job_id) == "preparing"


def test_k19_answer_with_explicit_scope(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job_id, qid = pending_job(home, monkeypatch)
    assert (
        main(run(home, "answers", "answer", str(qid), "1 week", "--key", "k", "--scope", "job"))
        == 0
    )
    with Store(home / "jobhunt.db") as store:
        assert store.get_answer("k", job_id=job_id) == "1 week"


def test_k19_answer_and_accept_errors(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, qid = pending_job(home, monkeypatch)  # no key hint, no suggestion
    capsys.readouterr()
    assert main(run(home, "answers", "answer", str(qid), "2 weeks")) == 1
    assert "no answer key hint" in capsys.readouterr().err
    assert main(run(home, "answers", "accept", str(qid))) == 1
    assert "no suggestion" in capsys.readouterr().err
    assert main(run(home, "answers", "accept", "999")) == 1
    assert "unknown question id" in capsys.readouterr().err
    assert main(run(home, "answers", "answer", str(qid), "1", "--scope", "bogus")) == 1
    assert "invalid choice" in capsys.readouterr().err


def test_k20_resolve_updates_send_log(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    synced(home, monkeypatch)
    job_id = first_job_id(home)
    with Store(home / "jobhunt.db") as store:
        walk(store, job_id, "picked", "preparing", "ready")
        send_id = store.start_send(job_id, "review")
        store.finish_send(send_id, "unknown", "no confirmation page")
    assert main(run(home, "job", "resolve", str(job_id), "submitted")) == 0
    with Store(home / "jobhunt.db") as store:
        assert store.state(job_id) == "submitted"
        assert (
            store.verified_review_sends(store.get_job(job_id)["source"]) == 1
        )  # the log row says submitted now


# ---- plan set validates exactly what it stores -----------------------------------------------


def test_k21_plan_set_stores_the_bytes_it_validated(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = write_json(tmp_path / "p.json", plan_data())
    validated = src.read_bytes()
    real_parse = cli.parse_plan

    def parse_then_file_changes(raw: Any) -> Any:
        plan = real_parse(raw)
        src.write_text('{"version": 99, "nodes": []}')  # an AI rewrites the file right now
        return plan

    monkeypatch.setattr(cli, "parse_plan", parse_then_file_changes)
    assert main(run(home, "plan", "set", str(src))) == 0
    assert (home / "plan.json").read_bytes() == validated


def test_k21_plan_set_bad_json_and_bad_encoding_are_plan_errors(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{nope")
    assert main(run(home, "plan", "set", str(bad), json_mode=True)) == 1
    assert json.loads(capsys.readouterr().err)["error"]["type"] == "PlanError"
    bad.write_bytes(b"\xff\xfe")
    assert main(run(home, "plan", "set", str(bad), json_mode=True)) == 1
    assert json.loads(capsys.readouterr().err)["error"]["type"] == "PlanError"
    assert not (home / "plan.json").exists()


# ---- apply and auto, with a fake browser -----------------------------------------------------

FIRST = FormField("id:first_name", "text", "First Name", True)
WHY = FormField("id:why", "textarea", "Why Anthropic?", True)
SITE = FormField("id:site", "text", "Website", False)
FORM = FormSnapshot(
    url="https://job-boards.greenhouse.io/anthropic/jobs/ap1",
    fields=(FIRST, WHY, SITE),
    captcha="none",
    login_wall=False,
    code_prompt=False,
    submit_found=True,
    form_hash="hash-1",
)


class FakeBrowser:
    """Scripted snapshot, fill outcomes, wait result and verdict. A context manager."""

    def __init__(
        self,
        *,
        snapshot: FormSnapshot = FORM,
        fail_keys: frozenset[str] = frozenset(),
        submitted: bool = True,
        verdict: str = "submitted",
    ) -> None:
        self.snapshot_value = snapshot
        self.fail_keys = fail_keys
        self.submitted = submitted
        self.verdict = verdict
        self.calls: list[tuple[Any, ...]] = []
        self.entered = 0

    def __enter__(self) -> FakeBrowser:
        self.entered += 1
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def open(self, url: str) -> None:
        self.calls.append(("open", url))

    def snapshot(self) -> FormSnapshot:
        return self.snapshot_value

    def fill(self, field: FormField, value: str) -> FillOutcome:
        self.calls.append(("fill", field.key, value))
        if field.key in self.fail_keys:
            return FillOutcome(field.key, False, value, "", "read-back differed")
        return FillOutcome(field.key, True, value, value)

    def upload(self, field: FormField, path: Path) -> FillOutcome:
        return FillOutcome(field.key, True, path.name, path.name)

    def wait_for_user_submit(self, timeout_s: float) -> bool:
        self.calls.append(("wait", timeout_s))
        return self.submitted

    def verify(self) -> tuple[str, str]:
        self.calls.append(("verify",))
        return self.verdict, "Thank you for applying"

    def save_evidence(self, dest_without_ext: Path) -> str:
        png = Path(f"{dest_without_ext}.png")
        png.write_bytes(b"png")
        return str(png)

    def _click_submit(self) -> None:
        self.calls.append(("click",))

    def names(self) -> list[str]:
        return [str(c[0]) for c in self.calls]


def install_browser(monkeypatch: pytest.MonkeyPatch, browser: Any) -> list[bool]:
    """Replace make_browser; the returned list records each `headless` it was asked for."""
    made: list[bool] = []

    def factory(headless: bool, home: Path) -> Any:
        made.append(headless)
        return browser

    monkeypatch.setattr(cli, "make_browser", factory)
    return made


@pytest.fixture
def job_id(home: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    """A scored (5) and picked Anthropic job; the posting is open."""
    with Store(home / "jobhunt.db") as store:
        store.upsert_jobs([make_job("Engineer", "ap1")])
        found = store.list_jobs()[0]["id"]
        store.save_scores([(found, 5, "a very strong match here")])
        store.transition(found, "picked")
    monkeypatch.setattr(cli, "make_client", lambda: LivenessGetter(set()))
    return found


def out_json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def prepare_and_map(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drive a job to `preparing` with a saved mapping, using the real commands."""
    install_browser(monkeypatch, FakeBrowser())
    assert main(run(home, "answers", "set", "first_name", "Ada")) == 0
    assert main(run(home, "apply", "prepare", str(job_id))) == 0
    mapping = {
        "fields": {
            "id:first_name": {"answer": "first_name"},
            "id:why": {"answer": "why_anthropic", "scope": "job", "draft": "I like the mission."},
            "id:site": {"skip": True},
        }
    }
    path = write_json(home / "mapping.json", mapping)
    assert main(run(home, "apply", "map", str(job_id), str(path))) == 0
    with Store(home / "jobhunt.db") as store:
        (question,) = store.pending_questions()
    assert main(run(home, "answers", "accept", str(question["id"]))) == 0
    capsys.readouterr()


def prove_platform(home: Path) -> None:
    """Five verified review sends of other greenhouse jobs, and auto mode on."""
    with Store(home / "jobhunt.db") as store:
        for n in range(5):
            store.upsert_jobs([make_job("Other", f"proof{n}")])
            other = next(
                j["id"] for j in store.list_jobs(limit=100) if j["external_id"] == f"proof{n}"
            )
            walk(store, other, "picked", "preparing", "ready")
            store.finish_send(store.start_send(other, "review"), "submitted", None)
        store.set_setting("auto_mode", "on")


def test_k22_apply_prepare_json_and_headless(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    made = install_browser(monkeypatch, FakeBrowser())
    assert main(run(home, "apply", "prepare", str(job_id), json_mode=True)) == 0
    data = out_json(capsys)
    assert made == [True]  # reading a form needs no visible window
    assert (data["job_id"], data["state"]) == (job_id, "preparing")
    assert data["message"] and data["fields"][0] == {
        "key": "id:first_name",
        "kind": "text",
        "label": "First Name",
        "required": True,
        "options": [],
        "multiple": False,
    }
    with Store(home / "jobhunt.db") as store:
        assert store.latest_snapshot(job_id) == FORM
    assert main(run(home, "apply", "prepare", str(job_id))) == 0  # plain text, from preparing
    assert "id:first_name" in capsys.readouterr().out


def test_k22_apply_prepare_errors_and_closed_posting(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_browser(monkeypatch, FakeBrowser())
    (home / "companies.yaml").write_text(
        "companies:\n  - name: Ramp\n    platform: ashby\n    board: ramp\n"
        "    careers_page: https://ramp.com/careers\n"
    )
    assert main(run(home, "apply", "prepare", str(job_id), json_mode=True)) == 1
    assert "no longer in" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert main(run(home, "init")) == 0  # does not overwrite; put the starter list back
    (home / "companies.yaml").unlink()
    assert main(run(home, "init")) == 0
    with Store(home / "jobhunt.db") as store:
        store.transition(job_id, "closed")  # not preparable
    capsys.readouterr()
    assert main(run(home, "apply", "prepare", str(job_id))) == 1
    assert "can only prepare" in capsys.readouterr().err


def test_k22_apply_prepare_closed_posting_closes_job(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_browser(monkeypatch, FakeBrowser())
    with Store(home / "jobhunt.db") as store:
        external_id = store.get_job(job_id)["external_id"]
    monkeypatch.setattr(cli, "make_client", lambda: LivenessGetter({external_id}))
    assert main(run(home, "apply", "prepare", str(job_id), json_mode=True)) == 0
    data = out_json(capsys)
    assert data["state"] == "closed" and data["fields"] == []


def test_k23_apply_map_creates_questions_and_rejects_bad_files(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install_browser(monkeypatch, FakeBrowser())
    main(run(home, "answers", "set", "first_name", "Ada"))
    assert main(run(home, "apply", "prepare", str(job_id))) == 0
    capsys.readouterr()
    bad = write_json(home / "bad.json", {"fields": {"id:first_name": {"answer": "first_name"}}})
    assert main(run(home, "apply", "map", str(job_id), str(bad), json_mode=True)) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "id:why" in json.loads(captured.err)["error"]["message"]
    notjson = home / "m.json"
    notjson.write_text("{nope")
    assert main(run(home, "apply", "map", str(job_id), str(notjson))) == 1
    assert "not valid JSON" in capsys.readouterr().err
    good = write_json(
        home / "good.json",
        {
            "fields": {
                "id:first_name": {"answer": "first_name"},
                "id:why": {"answer": "why_x", "scope": "job", "draft": "Because.\x1b[2J"},
            }
        },
    )
    assert main(run(home, "apply", "map", str(job_id), str(good), json_mode=True)) == 0
    data = out_json(capsys)
    assert data["state"] == "needs_info"
    assert [q["suggestion"] for q in data["questions"]] == ["Because.\x1b[2J"]
    assert main(run(home, "apply", "map", str(job_id), str(good))) == 0
    out = capsys.readouterr().out
    assert "suggestion for" in out and "\x1b" not in out


def test_k23_apply_map_needs_a_prepared_job(
    home: Path, job_id: int, capsys: pytest.CaptureFixture[str]
) -> None:
    mapping = write_json(home / "m.json", {"fields": {}})
    assert main(run(home, "apply", "map", str(job_id), str(mapping))) == 1  # picked, not prepared
    assert "apply prepare" in capsys.readouterr().err


def test_k24_apply_fill_review_submitted(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_and_map(home, job_id, monkeypatch, capsys)
    browser = FakeBrowser()
    made = install_browser(monkeypatch, browser)
    assert main(run(home, "apply", "fill", str(job_id), "--timeout", "2")) == 0
    out = capsys.readouterr().out
    assert made == [False] and browser.entered == 1  # ONE visible browser
    assert "click Submit yourself. Waiting up to 2 minutes..." in out
    assert "Verdict: submitted" in out
    assert ("wait", 120.0) in browser.calls and "click" not in browser.names()
    with Store(home / "jobhunt.db") as store:
        assert store.state(job_id) == "submitted"
    assert (home / "evidence").is_dir()


def test_k24_apply_fill_json_is_one_document_and_timeout_sends_nothing(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_and_map(home, job_id, monkeypatch, capsys)
    install_browser(monkeypatch, FakeBrowser(submitted=False))
    assert main(run(home, "apply", "fill", str(job_id), "--timeout", "0.01", json_mode=True)) == 0
    data = out_json(capsys)  # json.loads would fail on any extra progress text
    assert (data["state"], data["sent"], data["verdict"]) == ("ready", False, None)
    with Store(home / "jobhunt.db") as store:
        assert not store.has_send_record(job_id)


def test_k24_apply_fill_not_ready_is_not_an_error(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_and_map(home, job_id, monkeypatch, capsys)
    browser = FakeBrowser(fail_keys=frozenset({"id:first_name"}))
    install_browser(monkeypatch, browser)
    assert main(run(home, "apply", "fill", str(job_id))) == 0
    out = capsys.readouterr().out
    assert "step in" in out and "First Name" in out and "read-back differed" in out
    assert "Waiting up to" not in out and "wait" not in browser.names()
    with Store(home / "jobhunt.db") as store:
        assert store.state(job_id) == "needs_human"


def test_k24_apply_fill_form_changed_and_wrong_state(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(run(home, "apply", "fill", str(job_id))) == 1  # still picked
    assert "preparing" in capsys.readouterr().err
    prepare_and_map(home, job_id, monkeypatch, capsys)
    install_browser(monkeypatch, FakeBrowser(snapshot=replace(FORM, form_hash="changed")))
    assert main(run(home, "apply", "fill", str(job_id), json_mode=True)) == 0
    data = out_json(capsys)
    assert data["form_changed"] is True and data["state"] == "preparing"
    assert main(run(home, "apply", "fill", str(job_id), "--timeout", "0")) == 1
    assert "--timeout" in capsys.readouterr().err


def test_k25_apply_auto_refused_gate_prints_every_check_and_falls_back(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_and_map(home, job_id, monkeypatch, capsys)
    browser = FakeBrowser(submitted=False)  # auto mode is off and nothing is proven
    install_browser(monkeypatch, browser)
    assert main(run(home, "apply", "auto", str(job_id), "--timeout", "0.01")) == 0
    out = capsys.readouterr().out
    for name in (
        "auto_mode_on",
        "trusted_and_proven",
        "never_sent",
        "answers_complete",
        "no_human_check",
        "within_limits",
        "form_unchanged",
    ):
        assert name in out
    assert "FAILED" in out and "Auto mode is not allowed for this job" in out
    assert "Waiting up to" in out
    assert "click" not in browser.names() and "wait" in browser.names()
    with Store(home / "jobhunt.db") as store:
        assert store.state(job_id) == "ready"


def test_k25_apply_auto_passing_gate_sends(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_and_map(home, job_id, monkeypatch, capsys)
    prove_platform(home)
    browser = FakeBrowser()
    made = install_browser(monkeypatch, browser)
    assert main(run(home, "apply", "auto", str(job_id), json_mode=True)) == 0
    data = out_json(capsys)
    assert made == [False] and browser.entered == 1
    assert len(data["checks"]) == 7 and all(c["ok"] for c in data["checks"])
    assert (data["mode"], data["verdict"], data["state"]) == ("auto", "submitted", "submitted")
    assert "click" in browser.names() and "wait" not in browser.names()


def test_k25_apply_auto_not_ready_and_no_companies_file(
    home: Path, job_id: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prepare_and_map(home, job_id, monkeypatch, capsys)
    install_browser(monkeypatch, FakeBrowser(fail_keys=frozenset({"id:first_name"})))
    assert main(run(home, "apply", "auto", str(job_id), json_mode=True)) == 0
    data = out_json(capsys)
    assert data["state"] == "needs_human" and data["checks"] == [] and not data["sent"]
    (home / "companies.yaml").unlink()
    assert main(run(home, "apply", "auto", str(job_id))) == 1
    assert "jobhunt init" in capsys.readouterr().err


def test_k26_job_retry_only_from_rejected(
    home: Path, job_id: int, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(run(home, "job", "retry", str(job_id))) == 1
    assert "Not allowed" in capsys.readouterr().err
    with Store(home / "jobhunt.db") as store:
        walk(store, job_id, "preparing", "ready", "sending", "rejected")
    assert main(run(home, "job", "retry", str(job_id), json_mode=True)) == 0
    assert f"apply prepare {job_id}" in out_json(capsys)["next"]
    with Store(home / "jobhunt.db") as store:
        assert store.state(job_id) == "preparing"
        assert store.history(job_id, 1)[0]["note"] == "retry requested by user"


def test_k27_auto_status_and_off(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(run(home, "auto", "status", json_mode=True)) == 0
    data = out_json(capsys)
    assert (data["auto_mode"], data["auto_min_score"], data["daily_cap"]) == ("off", 4, 10)
    assert data["verified_review_sends"] == {"greenhouse": 0, "lever": 0, "ashby": 0}
    prove_platform(home)
    main(run(home, "auto", "status"))
    assert "auto mode:          on" in capsys.readouterr().out
    assert main(run(home, "auto", "off")) == 0  # always allowed, even without a terminal
    with Store(home / "jobhunt.db") as store:
        assert store.get_setting("auto_mode") == "off"


def terminal(monkeypatch: pytest.MonkeyPatch, *, typed: str | None) -> None:
    """Pretend to be a person at a terminal who types `typed` (None: not a terminal)."""
    is_tty = typed is not None
    monkeypatch.setattr("sys.stdin.isatty", lambda: is_tty)
    monkeypatch.setattr("sys.stdout.isatty", lambda: is_tty)
    monkeypatch.setattr("builtins.input", lambda prompt="": typed or "")


def auto_setting(home: Path, key: str) -> str | None:
    with Store(home / "jobhunt.db") as store:
        return store.get_setting(key)


PHRASE = "I understand auto mode sends applications without me"


def test_k28_auto_on_needs_terminal_and_exact_phrase(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal(monkeypatch, typed=None)  # an agent's shell
    assert main(run(home, "auto", "on")) == 1
    assert "your own terminal" in capsys.readouterr().err
    terminal(monkeypatch, typed="yes")
    assert main(run(home, "auto", "on")) == 1
    assert "exact phrase" in capsys.readouterr().err
    assert main(run(home, "auto", "on", json_mode=True)) == 1  # never under --json
    assert json.loads(capsys.readouterr().err)["error"]["type"] == "ValueError"
    assert auto_setting(home, "auto_mode") is None
    terminal(monkeypatch, typed=PHRASE)
    assert main(run(home, "auto", "on")) == 0
    assert auto_setting(home, "auto_mode") == "on"


def test_k28_set_cap_lowering_is_free_raising_needs_confirmation(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal(monkeypatch, typed=None)
    assert main(run(home, "auto", "set-cap", "3")) == 0  # 10 -> 3 lowers the risk
    assert auto_setting(home, "daily_cap") == "3"
    assert main(run(home, "auto", "set-cap", "3")) == 0  # unchanged is fine
    capsys.readouterr()
    assert main(run(home, "auto", "set-cap", "20")) == 1  # raising needs a person
    assert "Nothing changed" in capsys.readouterr().err
    assert auto_setting(home, "daily_cap") == "3"
    terminal(monkeypatch, typed="nope")
    assert main(run(home, "auto", "set-cap", "20")) == 1
    assert auto_setting(home, "daily_cap") == "3"
    terminal(monkeypatch, typed=PHRASE)
    assert main(run(home, "auto", "set-cap", "20")) == 0
    assert auto_setting(home, "daily_cap") == "20"


def test_k28_set_min_score_raising_is_free_lowering_needs_confirmation(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal(monkeypatch, typed=None)
    assert main(run(home, "auto", "set-min-score", "5")) == 0  # 4 -> 5 raises the bar
    assert auto_setting(home, "auto_min_score") == "5"
    capsys.readouterr()
    assert main(run(home, "auto", "set-min-score", "2")) == 1  # lowering needs a person
    assert "Nothing changed" in capsys.readouterr().err
    assert auto_setting(home, "auto_min_score") == "5"
    terminal(monkeypatch, typed=PHRASE)
    assert main(run(home, "auto", "set-min-score", "2")) == 0
    assert auto_setting(home, "auto_min_score") == "2"


@pytest.mark.parametrize(
    ("command", "bad"),
    [("set-cap", "0"), ("set-cap", "51"), ("set-min-score", "6"), ("set-min-score", "0")],
)
def test_k28_auto_settings_range_checked(
    home: Path, command: str, bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(run(home, "auto", command, bad)) == 1
    assert "must be from" in capsys.readouterr().err


def test_k28_malformed_setting_counts_as_the_default(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Store(home / "jobhunt.db") as store:
        store.set_setting("daily_cap", "lots")
    terminal(monkeypatch, typed=None)
    assert main(run(home, "auto", "set-cap", "11")) == 1  # the gate reads "lots" as 10
    assert main(run(home, "auto", "set-cap", "9")) == 0


# ---- one real end-to-end run in Chrome -------------------------------------------------------

FORMS_DIR = Path(__file__).parent / "forms"


def chrome_available() -> bool:
    return (
        Path("/Applications/Google Chrome.app").exists()
        or shutil.which("google-chrome") is not None
        or shutil.which("chromium") is not None
    )


@pytest.fixture(scope="module")
def forms_server() -> Any:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FORMS_DIR))
    handler.log_message = lambda *args, **kwargs: None  # type: ignore[method-assign]
    server = socketserver.TCPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


class LocalBrowser:
    """The real Browser, except that open() sends the job's apply_url to the local server."""

    def __init__(self, real: Any, local_url: str) -> None:
        self._real = real
        self._local_url = local_url

    def __enter__(self) -> LocalBrowser:
        self._real.__enter__()
        return self

    def __exit__(self, *exc: object) -> None:
        self._real.__exit__(*exc)

    def open(self, url: str) -> None:
        self._real.open(self._local_url)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


MAPPING = {
    "fields": {
        "id:first_name": {"answer": "first_name"},
        "id:last_name": {"answer": "last_name"},
        "id:email": {"answer": "email"},
        "id:phone": {"answer": "phone"},
        "id:resume": {"file": "resume"},
        "id:question_101": {"answer": "needs_sponsorship", "option": "No"},
        "id:question_102": {
            "answer": "why_example",
            "scope": "job",
            "question": "Why Example Co?",
            "draft": "I like building things.",
        },
        "id:question_103": {"skip": True},
        "name:question_104": {"answer": "willing_to_relocate", "option": "Yes"},
    }
}
ANSWERS = {
    "first_name": "Ada",
    "last_name": "Lovelace",
    "email": "ada@example.com",
    "phone": "555 0100",
    "needs_sponsorship": "no",
    "willing_to_relocate": "yes",
}


def real_browser_flow(
    home: Path,
    job_id: int,
    forms_server: str,
    form: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> dict[str, Any]:
    if not chrome_available():
        pytest.skip("Google Chrome is not installed")
    from conftest import CHROME_OFFLINE_ARGS

    from jobhunt.browser import Browser
    from jobhunt.hosts import BlockedURL

    def guard(url: str) -> None:
        if not url.startswith(forms_server + "/"):
            raise BlockedURL(f"not the practice server: {url}")

    def factory(headless: bool, home_dir: Path) -> LocalBrowser:
        real = Browser(
            tmp_path / "chrome-profile",
            headless=True,  # tests never pop a window
            extra_args=CHROME_OFFLINE_ARGS,
            nav_guard=guard,
        )
        return LocalBrowser(real, f"{forms_server}/{form}")

    monkeypatch.setattr(cli, "make_browser", factory)
    assert main(run(home, "profile", "import", str(RESUME))) == 0
    for key, value in ANSWERS.items():
        assert main(run(home, "answers", "set", key, value)) == 0
    capsys.readouterr()
    assert main(run(home, "apply", "prepare", str(job_id), json_mode=True)) == 0
    assert out_json(capsys)["state"] == "preparing"
    path = write_json(tmp_path / "mapping.json", MAPPING)
    assert main(run(home, "apply", "map", str(job_id), str(path), json_mode=True)) == 0
    (question,) = out_json(capsys)["questions"]
    assert main(run(home, "answers", "accept", str(question["id"]))) == 0
    prove_platform(home)
    capsys.readouterr()
    code = main(run(home, "apply", "auto", str(job_id), "--timeout", "0.01", json_mode=True))
    assert code == 0
    return out_json(capsys)


@pytest.mark.browser
def test_k29_real_chrome_auto_sends_on_a_captcha_free_form(
    home: Path,
    job_id: int,
    forms_server: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data = real_browser_flow(
        home, job_id, forms_server, "greenhouse_like_nocaptcha.html", tmp_path, monkeypatch, capsys
    )
    assert data["mode"] == "auto" and data["verdict"] == "submitted", data
    assert data["state"] == "submitted"
    assert Path(data["evidence"]).exists()


@pytest.mark.browser
def test_k29_real_chrome_captcha_form_refuses_auto_and_review_times_out(
    home: Path,
    job_id: int,
    forms_server: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data = real_browser_flow(
        home, job_id, forms_server, "greenhouse_like.html", tmp_path, monkeypatch, capsys
    )
    checks = {c["name"]: c["ok"] for c in data["checks"]}
    assert checks["no_human_check"] is False  # the fifth check
    assert sum(not ok for ok in checks.values()) == 1
    assert (data["mode"], data["sent"], data["state"]) == ("review", False, "ready")
    with Store(home / "jobhunt.db") as store:
        assert not store.has_send_record(job_id)


# ---------------------------------------------------------------- resume commands (spec 16)


class PdfBrowser:
    """Stands in for the Chrome session that prints the tailored resume."""

    def __init__(self) -> None:
        self.html: list[str] = []

    def __enter__(self) -> PdfBrowser:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def render_pdf(self, html: str, dest: Path) -> None:
        self.html.append(html)
        dest.write_bytes(b"%PDF-1.4 fake")


def json_path(path: Path, data: Any) -> str:
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_rs1_the_whole_resume_flow_through_the_cli(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cv = tmp_path / "cv.txt"
    cv.write_text(RESUME_TEXT, encoding="utf-8")
    assert main(run(home, "profile", "import", str(cv))) == 0
    with Store(home / "jobhunt.db") as store:
        store.upsert_jobs([make_job("Engineer", "rs1")])
        found = store.list_jobs()[0]["id"]

    # propose, then accept: nothing is the master until the user says so
    assert main(run(home, "resume", "master-propose", json_path(tmp_path / "m.json", MASTER))) == 0
    assert main(run(home, "resume", "master-show")) == 1  # no master yet
    assert main(run(home, "resume", "master-accept")) == 0
    capsys.readouterr()
    assert main(run(home, "resume", "master-show")) == 0
    assert "Ada Example" in capsys.readouterr().out

    # tailor is pending until approved
    vfile = json_path(tmp_path / "v.json", variant(found))
    assert main(run(home, "resume", "tailor", str(found), vfile)) == 0
    assert "PENDING" in capsys.readouterr().out
    assert main(run(home, "resume", "list", json_mode=True)) == 0
    assert json.loads(capsys.readouterr().out) == [{"job_id": found, "status": "pending"}]

    browser = PdfBrowser()
    made = install_browser(monkeypatch, browser)
    assert main(run(home, "resume", "approve", str(found))) == 0
    assert made == [True]  # the PDF is made in a headless Chrome
    assert "Reduced report time by 30%" in browser.html[0]
    assert "Approved" in capsys.readouterr().out

    assert main(run(home, "resume", "drop", str(found))) == 0
    assert main(run(home, "resume", "review", str(found))) == 1  # nothing left to review


def test_rs2_tailor_needs_a_real_job_and_a_matching_job_id(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cv = tmp_path / "cv.txt"
    cv.write_text(RESUME_TEXT, encoding="utf-8")
    main(run(home, "profile", "import", str(cv)))
    main(run(home, "resume", "master-propose", json_path(tmp_path / "m.json", MASTER)))
    main(run(home, "resume", "master-accept"))
    vfile = json_path(tmp_path / "v.json", variant(99))
    assert main(run(home, "resume", "tailor", "99", vfile)) == 1  # no job 99
    with Store(home / "jobhunt.db") as store:
        store.upsert_jobs([make_job("Engineer", "rs2")])
        found = store.list_jobs()[0]["id"]
    capsys.readouterr()
    assert main(run(home, "resume", "tailor", str(found), vfile)) == 1  # file says job 99
    assert "job_id in the file" in capsys.readouterr().err


def test_rs3_an_invented_fact_is_refused_with_its_path(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cv = tmp_path / "cv.txt"
    cv.write_text(RESUME_TEXT, encoding="utf-8")
    main(run(home, "profile", "import", str(cv)))
    bad = json.loads(json.dumps(MASTER))
    bad["skills"].append("Rust")
    capsys.readouterr()
    assert main(run(home, "resume", "master-propose", json_path(tmp_path / "m.json", bad))) == 1
    err = capsys.readouterr().err
    assert "skills[5]" in err and "Rust" in err


# ---------------------------------------------------------------- discover + companies add (17)


def test_d5_the_whole_discovery_flow_through_the_cli(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sponsors = write_csv(
        tmp_path / "lca.csv",
        DOL_HEADER,
        [
            dol_row("Newco Inc", "Account Executive", level="IV"),
            dol_row("Newco Inc", "Software Engineer", level="III"),
            dol_row("Anthropic Inc", "Software Engineer", level="IV"),  # already on the list
            dol_row("Ghost Corp", "Software Engineer", level="II"),  # no board anywhere
        ],
    )
    assert main(run(home, "discover", "show")) == 1  # nothing yet
    assert (
        main(
            run(
                home,
                "discover",
                "sponsors",
                str(sponsors),
                "--title",
                "executive",
                "--title",
                "engineer",
            )
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "Newco Inc" in out and "jobhunt discover boards" in out

    newco = greenhouse.board_url(Company("x", "greenhouse", "newco", "https://x.invalid/"))
    client = ProbeClient({newco: load_fixture("greenhouse_anthropic.json")})
    monkeypatch.setattr(cli, "make_client", lambda: client)
    assert main(run(home, "discover", "boards", json_mode=True)) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["checked"] == 2  # Anthropic is already listed, so it is skipped
    assert [(c["employer"], c["platform"], c["board"]) for c in result["candidates"]] == [
        ("Newco Inc", "greenhouse", "newco")
    ]
    assert main(run(home, "discover", "show")) == 0
    shown = capsys.readouterr().out
    assert "NOT proof" in shown and "companies add" in shown
    assert stat.S_IMODE((home / "discover" / "candidates.json").stat().st_mode) == 0o600

    # nothing was added by itself; the user's yes comes first
    assert main(run(home, "companies", "check", json_mode=True)) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 3
    args = ["companies", "add", "Newco", "greenhouse", "newco"]
    capsys.readouterr()
    assert main(run(home, *args)) == 1  # --careers-page is required: the employer's own page
    assert "careers-page" in capsys.readouterr().err
    ok = [*args, "--careers-page", "https://newco.example/careers"]
    assert main(run(home, *ok)) == 0
    capsys.readouterr()
    assert main(run(home, "companies", "check", json_mode=True)) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 4
    assert main(run(home, *ok)) == 1  # the same employer twice is refused


def test_d5_a_title_word_on_a_file_without_titles_is_called_out(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_csv(
        tmp_path / "uscis.csv",
        ["Fiscal Year", "Employer", "Initial Approval", "Continuing Approval", "State"],
        [["2025", "Acme Corp", "3", "2", "NY"]],
    )
    assert main(run(home, "discover", "sponsors", str(path), "--title", "engineer")) == 0
    assert "no job titles" in capsys.readouterr().out


def test_d5_a_bad_sponsor_file_is_a_clean_error(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_csv(tmp_path / "x.csv", ["Company"], [["Acme"]])
    assert main(run(home, "discover", "sponsors", str(path))) == 1
    assert "no employer column" in capsys.readouterr().err


# ---------- spec section 18: pay, sponsorship and work authorization through the CLI ----------


def test_v4_score_file_with_facts_is_saved_and_shown(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    job_id = first_job_id(home)
    entry = {
        "job_id": job_id,
        "score": 4,
        "reason": "good python match",
        "pay_low": 130_000,
        "pay_high": 160_000,
        "sponsorship": "yes",
    }
    assert main(run(home, "score", "save", str(scores_file(tmp_path, [entry])))) == 0
    with Store(home / "jobhunt.db") as store:
        saved = store.get_job_facts(job_id)
    assert saved is not None and (saved["pay_low"], saved["sponsorship"]) == (130_000, "yes")
    capsys.readouterr()
    assert main(run(home, "job", "show", str(job_id), json_mode=True)) == 0
    facts = json.loads(capsys.readouterr().out)["facts"]
    assert facts["pay_source"] == "ai" and facts["sponsorship_source"] == "ai"


@pytest.mark.parametrize(
    ("extra", "fragment"),
    [
        ({"pay_low": 100_000}, "both pay_low and pay_high"),
        ({"pay_low": 200_000, "pay_high": 100_000}, "higher than pay_high"),
        ({"pay_low": 5, "pay_high": 10}, "yearly USD"),
        ({"pay_low": "1", "pay_high": "2"}, "yearly USD"),
        ({"sponsorship": "maybe"}, "must be one of"),
        ({"salary": 1}, "optionally"),
    ],
)
def test_v4_score_file_rejects_bad_facts(
    home: Path,
    tmp_path: Path,
    extra: dict[str, Any],
    fragment: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = {"job_id": 1, "score": 3, "reason": "long enough reason", **extra}
    assert main(run(home, "score", "save", str(scores_file(tmp_path, [entry])))) == 1
    assert fragment in capsys.readouterr().err


def test_v6_auth_commands(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(run(home, "profile", "auth-show", json_mode=True)) == 0
    assert json.loads(capsys.readouterr().out)["type"] is None
    assert main(run(home, "profile", "auth-set", "f1_opt", "--ends", "2099-01-01")) == 0
    capsys.readouterr()
    assert main(run(home, "profile", "auth-show", json_mode=True)) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["type"] == "f1_opt" and shown["ends"] == "2099-01-01" and shown["days_left"] > 0
    assert main(run(home, "profile", "auth-set", "citizen", "--ends", "2099-01-01")) == 1
    assert "no end date" in capsys.readouterr().err


def test_v6_rank_drops_no_sponsorship_for_visa_holders_and_shows_columns(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    synced(home, monkeypatch)
    plan_file = write_json(tmp_path / "p.json", plan_data(nodes=[node_all()]))
    assert main(run(home, "plan", "set", str(plan_file))) == 0
    with Store(home / "jobhunt.db") as store:
        ids = [j["id"] for j in store.list_jobs()]
    no_sponsor = {"job_id": ids[0], "score": 3, "reason": "long enough reason"}
    no_sponsor["pay_low"], no_sponsor["pay_high"], no_sponsor["sponsorship"] = 90_000, 99_000, "no"
    assert main(run(home, "score", "save", str(scores_file(tmp_path, [no_sponsor])))) == 0

    capsys.readouterr()
    assert main(run(home, "search", "rank", "--top", "500", json_mode=True)) == 0
    before = json.loads(capsys.readouterr().out)
    assert ids[0] in {r["id"] for r in before["ranked"]} and before["dropped"] == {}

    assert main(run(home, "profile", "auth-set", "f1_opt", "--ends", "2099-01-01")) == 0
    capsys.readouterr()
    assert main(run(home, "search", "rank", "--top", "500", json_mode=True)) == 0
    after = json.loads(capsys.readouterr().out)
    assert ids[0] not in {r["id"] for r in after["ranked"]}
    assert after["dropped"]["says it will not sponsor"] >= 1
    assert after["work_authorization"]["type"] == "f1_opt"

    capsys.readouterr()
    assert main(run(home, "search", "rank", "--top", "5")) == 0
    out = capsys.readouterr().out
    assert "PAY" in out and "SPONSOR" in out and "Sponsorship rule: exclude_no" in out
    assert "dropped: says it will not sponsor" in out


def node_all() -> dict[str, Any]:
    return {"id": "any", "weight": 1, "phrases": ["engineer", "manager", "account", "software"]}


def test_k16_search_rank_drops_scam_postings_and_reports_why(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "https://job-boards.greenhouse.io/anthropic/jobs/{}"
    filler = "We build software for small businesses and help customers every day. " * 10
    good = Job(
        "greenhouse", "Anthropic", "g1", "Python Engineer", "", url.format("g1"), url.format("g1"),
        None, filler, None,
    )  # fmt: skip
    scam = Job(
        "greenhouse", "Anthropic", "s1", "Python Engineer", "", url.format("s1"), url.format("s1"),
        None, filler + "You will need to pay a training fee before you start.", None,
    )  # fmt: skip
    with Store(home / "jobhunt.db") as store:
        store.upsert_jobs([good, scam])
    plan = write_json(
        tmp_path / "p.json",
        {"version": 1, "nodes": [{"id": "role", "weight": 2, "phrases": ["python engineer"]}]},
    )
    assert main(run(home, "plan", "set", str(plan))) == 0
    capsys.readouterr()
    assert main(run(home, "search", "rank", "--top", "10", json_mode=True)) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["title"] for r in out["ranked"]] == ["Python Engineer"]
    assert len(out["ranked"]) == 1 and out["ranked"][0]["risk"] == "ok"
    assert out["dropped"]["looks like a scam"] == 1


def test_k26_apply_approve_refuses_without_yes_and_touches_nothing(
    home: Path, job_id: int, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(run(home, "apply", "approve", str(job_id), json_mode=True)) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "--yes" in error["message"]
    with Store(home / "jobhunt.db") as store:
        assert store.state(job_id) == "picked"  # nothing moved
