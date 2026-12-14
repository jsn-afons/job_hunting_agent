"""Where a user is in onboarding. Spec section 15.

There is no "current step" saved anywhere. Every step is worked out from what really exists
(files, saved answers, jobs), so the report is right after a crash, a new chat session, or a
switch to a different coding agent.

Checking is read-only: it must never create the data folder or the database. Nothing here
prints.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from jobhunt.agents import AGENTS, skill_state
from jobhunt.companies import CompaniesError, load_companies
from jobhunt.plan import PlanError, load_plan
from jobhunt.profile import COMMON_KEYS, ProfileError, resume_file, resume_text
from jobhunt.store import Store

# Answers almost every form asks for. The other common keys are asked once but never block.
REQUIRED_ANSWERS: tuple[str, ...] = (
    "first_name",
    "last_name",
    "email",
    "phone",
    "location",
    "work_authorization_us",
    "needs_sponsorship",
)
# Setting saved when the user says the starter company list is the list they want.
STARTER_KEPT = "starter_companies_kept"


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    done: bool
    who: str  # "agent": the agent can just do it. "user": it needs the user's input.
    detail: str
    command: str
    required: bool = True
    questions: list[dict[str, object]] = field(default_factory=list)


@dataclass(frozen=True)
class _Saved:
    """What the database holds, read once."""

    answers: dict[str, str]
    jobs: int = 0
    scores: int = 0
    starter_kept: bool = False


def check(home: Path, user_home: Path) -> list[Step]:
    """Every onboarding step in the order a new user should do them."""
    saved = _read_database(home / "jobhunt.db")
    return [
        _skill_step(user_home),
        _home_step(home),
        _resume_step(home),
        _companies_step(home, saved),
        _plan_step(home),
        _jobs_step(saved),
        _scores_step(saved),
        _answers_step(saved),
        _chrome_step(),
    ]


def next_step(steps: list[Step]) -> Step | None:
    """The first required step still to do, or None when onboarding is complete."""
    return next((s for s in steps if s.required and not s.done), None)


def _read_database(path: Path) -> _Saved:
    if not path.is_file():  # opening a Store would create it
        return _Saved(answers={})
    with Store(path) as store:
        answers = {a["key"]: a["value"] for a in store.list_answers() if a["scope"] == "global"}
        counts = store.counts()
        kept = store.get_setting(STARTER_KEPT) == "yes"
    return _Saved(answers=answers, jobs=counts["jobs"], scores=counts["scores"], starter_kept=kept)


def _skill_step(user_home: Path) -> Step:
    states = {name: skill_state(agent, user_home) for name, agent in AGENTS.items()}
    current = [name for name, state in states.items() if state == "current"]
    outdated = [name for name, state in states.items() if state == "outdated"]
    if outdated:
        detail = f"The skill is out of date for: {', '.join(outdated)}. Install it again."
    elif current:
        detail = f"Installed for: {', '.join(current)}."
    else:
        detail = (
            "Not installed for any coding agent. If yours has no skills folder, "
            "run 'jobhunt skill show' and follow the text."
        )
    return Step(
        "skill",
        "Teach your coding agent to use jobhunt",
        done=bool(current) and not outdated,
        who="agent",
        detail=detail,
        command="jobhunt skill install AGENT",
        required=False,
    )


def _home_step(home: Path) -> Step:
    done = (home / "companies.yaml").is_file()
    detail = f"{home}" if done else f"Creates the private data folder {home}."
    return Step("home", "Create your data folder", done, "agent", detail, "jobhunt init")


def _resume_step(home: Path) -> Step:
    try:
        path = resume_file(home)
        resume_text(home)
        done, detail = True, f"{path}"
    except ProfileError:
        done, detail = False, "Needs the path to your resume (.pdf, .docx, .txt or .md)."
    return Step("resume", "Import your resume", done, "user", detail, "jobhunt profile import FILE")


def _companies_step(home: Path, saved: _Saved) -> Step:
    path = home / "companies.yaml"
    command = "jobhunt companies check"
    done = False
    if not path.is_file():
        detail = "No companies file yet. Create the data folder first."
    else:
        try:
            companies = load_companies(path)
        except CompaniesError as exc:
            detail = str(exc)
        else:
            template = resources.files("jobhunt") / "templates" / "companies.yaml"
            with resources.as_file(template) as starter_path:
                starter = companies == load_companies(starter_path)
            if starter and not saved.starter_kept:
                detail = (
                    f"{path} is still the example list. Edit it to list employers you trust, "
                    "or keep the examples with 'jobhunt companies keep-starter'."
                )
            else:
                done = True
                detail = f"{len(companies)} companies in {path}"
    return Step("companies", "Choose the employers you trust", done, "user", detail, command)


def _plan_step(home: Path) -> Step:
    path = home / "plan.json"
    done = False
    detail = "The agent writes this from your resume and what you say you want."
    if path.is_file():
        try:
            load_plan(path)
        except PlanError as exc:
            detail = str(exc)
        else:
            done, detail = True, f"{path}"
    return Step(
        "plan", "Describe the job you want", done, "agent", detail, "jobhunt plan set plan.json"
    )


def _jobs_step(saved: _Saved) -> Step:
    done = saved.jobs > 0
    detail = f"{saved.jobs} jobs saved." if done else "Fetches open jobs from your companies."
    return Step("jobs", "Fetch jobs", done, "agent", detail, "jobhunt search sync")


def _scores_step(saved: _Saved) -> Step:
    done = saved.scores > 0
    detail = (
        f"{saved.scores} jobs scored."
        if done
        else "Rank the jobs, read the best ones and score them: your first shortlist."
    )
    return Step(
        "scores", "See your first matches", done, "agent", detail, "jobhunt search rank --top 10"
    )


def _answers_step(saved: _Saved) -> Step:
    questions: list[dict[str, object]] = []
    for key, question in COMMON_KEYS:
        required = key in REQUIRED_ANSWERS
        value = saved.answers.get(key)
        # A blank optional answer means "none". A blank required one is still missing.
        if value is None or (required and not value.strip()):
            questions.append({"key": key, "question": question, "required": required})
    needed = [str(q["key"]) for q in questions if q["required"]]
    if needed:
        detail = f"Still needed: {', '.join(needed)}."
    elif questions:
        detail = f"Required answers saved. {len(questions)} optional ones are unanswered."
    else:
        detail = "All common answers saved."
    return Step(
        "answers",
        "Answer the common application questions",
        done=not needed,
        who="user",
        detail=detail,
        command="jobhunt answers set KEY VALUE",
        questions=questions,
    )


def chrome_candidates() -> list[Path]:
    """Where the Playwright library looks for an installed Google Chrome."""
    if sys.platform == "darwin":
        return [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
    if sys.platform == "win32":
        roots = ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)")
        return [
            Path(os.environ[name]) / "Google" / "Chrome" / "Application" / "chrome.exe"
            for name in roots
            if os.environ.get(name)
        ]
    return [Path("/opt/google/chrome/chrome")]


def _chrome_step() -> Step:
    found = next((p for p in chrome_candidates() if p.is_file()), None)
    detail = f"{found}" if found else "Needed only to fill in applications. Install Google Chrome."
    return Step(
        "chrome",
        "Google Chrome",
        done=found is not None,
        who="user",
        detail=detail,
        command="",
        required=False,
    )
