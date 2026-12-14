"""The seven checks and the one place an application is sent automatically (spec section 13).

Promises this module keeps:
- Auto mode sends only if ALL seven checks pass. ``evaluate`` runs every check and reports every
  failure in plain English, so the user sees everything at once.
- "sending" is recorded in the store BEFORE the click, and is never rolled back: if the click
  raises we cannot know whether it registered, so the job must stay blocked.
- A ``GateResult`` can only be built by ``evaluate``. Code that wants to send cannot invent one.
- ``submit`` is the only caller of the browser's private click method (guard test T5).
"""

from __future__ import annotations

from dataclasses import InitVar, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from jobhunt import risk
from jobhunt.models import Company, FillOutcome, FormField, FormSnapshot, Verdict

if TYPE_CHECKING:
    from jobhunt.store import Store

AUTO_MIN_SCORE_DEFAULT = 4
DAILY_CAP_DEFAULT = 10
# Verified human-clicked sends needed on a platform before auto mode. 0 means none: the person
# turned auto mode on themselves, and the scam, duplicate and daily-cap checks still apply. Raise it
# with the setting `proven_required` to make auto mode wait until review mode has worked N times.
PROVEN_REVIEW_SENDS = 0


class GateClosed(RuntimeError):
    """``submit`` was asked to send but the gate result does not allow it."""


class BrowserLike(Protocol):
    """What apply.py and gate.py call on the browser. browser.Browser satisfies it.

    Tests pass a fake with the same methods.
    """

    def open(self, url: str) -> None: ...
    def snapshot(self) -> FormSnapshot: ...
    def fill(self, field: FormField, value: str) -> FillOutcome: ...
    def upload(self, field: FormField, path: Path) -> FillOutcome: ...
    def wait_for_user_submit(self, timeout_s: float) -> bool: ...
    def verify(self) -> tuple[Verdict, str]: ...
    def save_evidence(self, dest_without_ext: Path) -> str: ...
    def _click_submit(self) -> None: ...


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str  # plain English, shown to the user
    on_fail: str  # review | blocked | needs_info | needs_human | wait | prepare_again


_EVALUATE_ONLY = object()  # private sentinel: only evaluate() holds it


@dataclass(frozen=True)
class GateResult:
    """The outcome of all seven checks. Build it with ``evaluate``, never directly."""

    checks: tuple[Check, ...]
    job_id: int  # the job these checks were run for: submit refuses a result for another job
    _token: InitVar[object] = None

    def __post_init__(self, _token: object) -> None:
        if _token is not _EVALUATE_ONLY:
            raise TypeError("GateResult can only be created by gate.evaluate")

    @property
    def passed(self) -> bool:
        return all(check.ok for check in self.checks)

    @property
    def failed(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if not check.ok)


def start_of_today_utc(now: datetime) -> str:
    midnight = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.strftime("%Y-%m-%dT%H:%M:%SZ")


def _int_setting(
    store: Store, key: str, default: int, low: int, high: int | None
) -> tuple[int, str]:
    """Read an integer setting. Returns (value, note). A malformed value gives the default."""
    raw = store.get_setting(key)
    if raw is None:
        return default, ""
    try:
        value = int(raw.strip())
    except ValueError:
        value = None
    if value is None or value < low or (high is not None and value > high):
        note = f"setting {key} is {raw!r}, which is not valid: using the safe default {default}"
        return default, note
    return value, ""


def evaluate(
    store: Store,
    job_id: int,
    *,
    companies: list[Company],
    live: FormSnapshot,
    outcomes: list[FillOutcome],
    now: datetime,
    approved: bool = False,
) -> GateResult:
    """Run all seven checks (never stopping at the first failure) and return them all.

    ``approved`` is the person saying "send this one" for this single application. It replaces
    the standing "auto mode is on" check; every other check still has to pass, so an approved
    send is still refused for a scam, a duplicate, a captcha, a changed form and so on.
    """
    job = store.get_job(job_id)
    checks = (
        _check_approved() if approved else _check_auto_mode(store),
        _check_trusted_and_proven(store, job, companies, now),
        _check_never_sent(store, job_id),
        _check_answers_complete(store, job_id, outcomes),
        _check_no_human_check(live),
        _check_within_limits(store, job_id, now),
        _check_form_unchanged(store, job_id, live),
    )
    return GateResult(checks=checks, job_id=job_id, _token=_EVALUATE_ONLY)


def _check_auto_mode(store: Store) -> Check:
    on = store.get_setting("auto_mode") == "on"
    detail = (
        "auto mode is on" if on else "auto mode is off: run 'jobhunt auto on' in your own terminal"
    )
    return Check("auto_mode_on", on, detail, "review")


def proven_required(store: Store) -> tuple[int, str]:
    """Verified review-mode sends a platform needs before auto mode (setting, else default)."""
    return _int_setting(store, "proven_required", PROVEN_REVIEW_SENDS, 0, None)


def _check_approved() -> Check:
    return Check(
        "auto_mode_on",
        True,
        "you approved this one application: the standing auto-mode switch is not needed",
        "review",
    )


def _check_trusted_and_proven(
    store: Store, job: dict, companies: list[Company], now: datetime
) -> Check:
    name, platform = job["company"], job["source"]
    trusted = any(c.name == name and c.platform == platform for c in companies)
    if not trusted:
        return Check(
            "trusted_and_proven",
            False,
            f"{name} on {platform} is not in your trusted companies list: review mode",
            "review",
        )
    assessed = risk.assess(job, now=now)
    if assessed.level == "scam":
        return Check(
            "trusted_and_proven",
            False,
            f"this posting looks like a scam ({assessed.summary}): not sending",
            "blocked",
        )
    needed, note = proven_required(store)
    proven = store.verified_review_sends(platform)
    if proven < needed:
        return Check(
            "trusted_and_proven",
            False,
            f"only {proven} of {needed} verified review-mode sends on {platform} "
            "so far: send more yourself in review mode first",
            "review",
        )
    detail = f"{name} is trusted, the posting looks genuine"
    if needed:
        detail += f" and {proven} review-mode sends on {platform} were verified"
    return Check(
        "trusted_and_proven", True, "; ".join([detail, *([note] if note else [])]), "review"
    )


def _check_never_sent(store: Store, job_id: int) -> Check:
    if store.has_send_record(job_id):
        return Check(
            "never_sent",
            False,
            "this job already has a send record (sending, submitted or unknown): never sending "
            "it twice",
            "blocked",
        )
    return Check("never_sent", True, "this job has never been sent", "blocked")


def _check_answers_complete(store: Store, job_id: int, outcomes: list[FillOutcome]) -> Check:
    problems: list[str] = []
    waiting = [q for q in store.pending_questions() if q["job_id"] == job_id]
    if waiting:
        problems.append(f"{len(waiting)} question(s) still need your answer")
    mapping = store.get_mapping(job_id)
    wanted = [k for k, e in mapping.get("fields", {}).items() if "skip" not in e] if mapping else []
    if not wanted:
        problems.append("no saved mapping with fields to fill: run prepare and map first")
    latest = {o.key: o for o in outcomes}  # a later outcome for the same key wins
    missing = [k for k in wanted if k not in latest]
    if missing:
        problems.append("not filled in this session: " + ", ".join(missing))
    bad = [k for k in wanted if k in latest and not latest[k].ok]
    if bad:
        problems.append("these fields did not fill and read back correctly: " + ", ".join(bad))
    if problems:
        return Check("answers_complete", False, "; ".join(problems), "needs_info")
    return Check(
        "answers_complete",
        True,
        "every answer is saved and every field read back correctly",
        "needs_info",
    )


def _check_no_human_check(live: FormSnapshot) -> Check:
    problems: list[str] = []
    if live.captcha == "visible":
        problems.append("a captcha is showing")
    elif live.captcha == "invisible":
        problems.append("the site checks for a person: review mode")
    if live.login_wall:
        problems.append("the page asks you to log in")
    if live.code_prompt:
        problems.append("the page asks for a verification code")
    if problems:
        return Check("no_human_check", False, "; ".join(problems), "needs_human")
    return Check("no_human_check", True, "no captcha, login or code prompt", "needs_human")


def _check_within_limits(store: Store, job_id: int, now: datetime) -> Check:
    min_score, score_note = _int_setting(store, "auto_min_score", AUTO_MIN_SCORE_DEFAULT, 1, 5)
    cap, cap_note = _int_setting(store, "daily_cap", DAILY_CAP_DEFAULT, 0, None)
    problems: list[str] = []
    notes = [n for n in (score_note, cap_note) if n]

    scored = store.get_score(job_id)
    if scored is None:
        problems.append("this job has no score yet")
    elif scored["score"] < min_score:
        problems.append(f"score {scored['score']} is below the auto minimum of {min_score}")

    sent_today = store.sends_since(start_of_today_utc(now))
    if sent_today >= cap:
        problems.append(f"{sent_today} sent today (UTC); the daily cap is {cap}")

    if problems:
        return Check("within_limits", False, "; ".join([*problems, *notes]), "wait")
    detail = f"score {scored['score']} >= {min_score} and {sent_today} of {cap} sent today"
    return Check("within_limits", True, "; ".join([detail, *notes]), "wait")


def _check_form_unchanged(store: Store, job_id: int, live: FormSnapshot) -> Check:
    saved = store.latest_snapshot(job_id)
    if saved is None:
        return Check(
            "form_unchanged",
            False,
            "no saved form snapshot: run prepare first",
            "prepare_again",
        )
    if saved.form_hash != live.form_hash:
        return Check(
            "form_unchanged",
            False,
            "the form changed since you prepared it: run prepare again",
            "prepare_again",
        )
    return Check("form_unchanged", True, "the form matches the one you prepared", "prepare_again")


def submit(browser: BrowserLike, store: Store, job_id: int, result: GateResult) -> int:
    """Send one application. Returns the send id. Raises GateClosed unless all checks passed.

    Order matters: record "sending" first, click second. If the click raises we re-raise and do
    NOT undo the record: we cannot know whether the click registered, so the job stays blocked
    from being sent again.
    """
    if result.job_id != job_id:
        raise GateClosed(
            f"the gate result is for job {result.job_id}, not job {job_id}: nothing was sent"
        )
    if not result.passed:
        failed = "; ".join(f"{c.name}: {c.detail}" for c in result.failed)
        raise GateClosed(f"the gate is closed, nothing was sent. {failed}")
    send_id = store.start_send(job_id, "auto")
    browser._click_submit()  # the only caller of _click_submit (guard test T5)
    return send_id
