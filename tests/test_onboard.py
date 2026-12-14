"""Spec section 15: the onboarding report."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from conftest import FIXTURES

from jobhunt import agents, cli, onboard
from jobhunt.cli import build_parser, main
from jobhunt.companies import load_companies
from jobhunt.models import Job
from jobhunt.plan import parse_plan
from jobhunt.profile import COMMON_KEYS
from jobhunt.store import Store

ORDER = [
    "skill",
    "home",
    "resume",
    "companies",
    "plan",
    "jobs",
    "scores",
    "answers",
    "chrome",
]
PLAN = {"version": 1, "nodes": [{"id": "role", "weight": 10, "phrases": ["engineer"]}]}


@pytest.fixture(autouse=True)
def user_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "user"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
    return path


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "data"


def run(home: Path, capsys: pytest.CaptureFixture[str], *argv: str) -> Any:
    capsys.readouterr()
    code = main(["--home", str(home), "--json", *argv])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    return json.loads(captured.out)


def report(home: Path, capsys: pytest.CaptureFixture[str]) -> tuple[str | None, dict[str, Any]]:
    out = run(home, capsys, "onboard")
    upcoming = out["next"]["id"] if out["next"] else None
    return upcoming, {s["id"]: s for s in out["steps"]}


def add_job(home: Path) -> int:
    with Store(home / "jobhunt.db") as store:
        url = "https://job-boards.greenhouse.io/anthropic/jobs/1"
        store.upsert_jobs(
            [
                Job(
                    source="greenhouse",
                    company="Anthropic",
                    external_id="1",
                    title="Engineer",
                    location="Remote",
                    remote=True,
                    url=url,
                    apply_url=url,
                    description="Build things.",
                    posted_at=None,
                )
            ]
        )
        return store.list_jobs()[0]["id"]


def test_o1_a_brand_new_user_starts_at_the_data_folder_and_nothing_is_created(
    home: Path, user_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = run(home, capsys, "onboard")
    assert out["complete"] is False
    assert out["next"]["id"] == "home"
    assert [s["id"] for s in out["steps"]] == ORDER
    assert not home.exists()  # read-only
    assert list(user_home.iterdir()) == []


def test_o2_the_whole_journey_ends_complete(
    home: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(home, capsys, "init")
    assert report(home, capsys)[0] == "resume"

    run(home, capsys, "profile", "import", str(FIXTURES / "resume.pdf"))
    assert report(home, capsys)[0] == "companies"

    run(home, capsys, "companies", "keep-starter")
    assert report(home, capsys)[0] == "plan"

    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(PLAN))
    run(home, capsys, "plan", "set", str(plan))
    assert report(home, capsys)[0] == "jobs"

    job_id = add_job(home)  # what 'search sync' would store
    assert report(home, capsys)[0] == "scores"

    scores = tmp_path / "scores.json"
    scores.write_text(
        json.dumps({"scores": [{"job_id": job_id, "score": 4, "reason": "A good enough fit."}]})
    )
    run(home, capsys, "score", "save", str(scores))
    assert report(home, capsys)[0] == "answers"

    for key in onboard.REQUIRED_ANSWERS:
        run(home, capsys, "answers", "set", key, "yes")
    upcoming, steps = report(home, capsys)
    assert upcoming is None
    assert run(home, capsys, "onboard")["complete"] is True
    # Optional answers are still offered, but never block.
    assert steps["answers"]["questions"]
    assert not any(q["required"] for q in steps["answers"]["questions"])


def test_o3_the_example_company_list_needs_a_decision(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(home, capsys, "init")
    step = report(home, capsys)[1]["companies"]
    assert step["done"] is False
    assert "keep-starter" in step["detail"]

    (home / "companies.yaml").write_text(
        "companies:\n  - name: Ramp\n    platform: ashby\n    board: ramp\n"
        "    careers_page: https://ramp.com/careers\n"
    )
    assert report(home, capsys)[1]["companies"]["done"] is True


def test_o4_a_broken_file_is_reported_not_crashed_on(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(home, capsys, "init")
    (home / "companies.yaml").write_text("companies: [")
    (home / "plan.json").write_text("{")
    steps = report(home, capsys)[1]
    assert steps["companies"]["done"] is False and "YAML" in steps["companies"]["detail"]
    assert steps["plan"]["done"] is False and "JSON" in steps["plan"]["detail"]


def test_o5_blank_counts_as_an_answer_only_for_optional_questions(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run(home, capsys, "init")
    run(home, capsys, "answers", "set", "github_url", "")
    run(home, capsys, "answers", "set", "phone", "  ")
    asked = {q["key"] for q in report(home, capsys)[1]["answers"]["questions"]}
    assert "github_url" not in asked
    assert "phone" in asked


def test_o6_required_answers_are_real_common_questions() -> None:
    assert set(onboard.REQUIRED_ANSWERS) <= {key for key, _ in COMMON_KEYS}


def test_o7_the_skill_step_is_optional_and_notices_updates(
    home: Path, user_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    step = report(home, capsys)[1]["skill"]
    assert step["required"] is False and step["done"] is False
    folder = agents.install_skill(agents.AGENTS["codex"], user_home)
    assert report(home, capsys)[1]["skill"]["done"] is True
    (folder / "SKILL.md").write_text("old")
    step = report(home, capsys)[1]["skill"]
    assert step["done"] is False and "out of date" in step["detail"]


@pytest.mark.parametrize("installed", [True, False])
def test_o8_chrome_is_detected_without_starting_it(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    installed: bool,
) -> None:
    chrome = tmp_path / "chrome"
    if installed:
        chrome.write_text("")
    monkeypatch.setattr(onboard, "chrome_candidates", lambda: [chrome])
    monkeypatch.setattr(cli, "make_browser", lambda *a: pytest.fail("browser started"))
    step = report(home, capsys)[1]["chrome"]
    assert step["done"] is installed and step["required"] is False


def test_o9_plain_text_shows_progress_and_the_next_command(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--home", str(home), "onboard"]) == 0
    out = capsys.readouterr().out
    assert "0 of 7 steps done" in out
    assert "Run: jobhunt init" in out


def test_o10_every_command_the_guides_mention_exists(home: Path) -> None:
    """A renamed command must not leave the agent following instructions that fail."""
    texts = [*agents.skill_files().values()]
    texts.append((Path(__file__).parent.parent / "AGENTS.md").read_text())
    commands = [s.command for s in onboard.check(home, home) if s.command]
    texts += [f"`{c}`" for c in commands]
    # Only commands written as commands: after a backtick, or at the start of a line.
    pattern = re.compile(r"(?:^\s*(?:\d\. )?|`)jobhunt (?:--json )?([a-z-]+)(?: ([a-z-]+))?", re.M)
    found = {match for text in texts for match in pattern.findall(text)}
    top = next(a for a in build_parser()._actions if a.dest == "command").choices
    assert len(found) > 15
    for name, sub in found:
        if name.startswith("-"):
            continue  # a flag such as --help
        assert name in top, f"jobhunt {name}"
        nested = [a for a in top[name]._actions if a.dest == "sub"]
        if nested and sub:
            assert sub in nested[0].choices, f"jobhunt {name} {sub}"


def test_o11_the_examples_in_the_guide_are_accepted_by_the_cli(tmp_path: Path) -> None:
    """The agent copies these shapes, so they must pass the real validators."""
    guide = agents.skill_files()["onboarding.md"]
    plan = re.search(r"```json\n(.*?)```", guide, re.S)
    entry = re.search(r"```yaml\n(.*?)```", guide, re.S)
    assert plan and entry
    parse_plan(json.loads(plan.group(1)))
    companies = tmp_path / "companies.yaml"
    companies.write_text("companies:\n" + entry.group(1))
    assert load_companies(companies)[0].name == "Example Co"
