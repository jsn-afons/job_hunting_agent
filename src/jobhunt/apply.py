"""The apply flow: prepare, map, fill, send (spec section 13).

Every function returns data (never prints). The promises it helps keep:
- Nothing is sent unless the user clicks Submit (review) or the gate passes (auto).
- "sending" is recorded before any click or any verification, so a crash cannot cause a
  double send.
- Every typed value comes from a saved answer (the store) or the resume file, and the browser
  reads it back from the page.
- A captcha, login or code prompt always ends in needs_human.

This module never clicks anything itself: only gate.submit may do that.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jobhunt import gate, liveness, master
from jobhunt.gate import BrowserLike, Check, GateResult
from jobhunt.hosts import BlockedURL
from jobhunt.models import Company, FillOutcome, FormField, FormSnapshot
from jobhunt.store import SensitiveAnswer, check_not_sensitive, normalise_key

if TYPE_CHECKING:
    from jobhunt.sources import JsonGetter
    from jobhunt.store import Store

logger = logging.getLogger(__name__)

BrowserFactory = Callable[[], AbstractContextManager[BrowserLike]]


_GREENHOUSE_JOB = re.compile(
    r"^https://(?:job-boards|boards)\.greenhouse\.io/(?P<board>[^/?#]+)/jobs/(?P<id>\d+)"
)


def greenhouse_embed_url(apply_url: str) -> str | None:
    """The standalone form URL for a Greenhouse job, or None for any other URL.

    Some employers make Greenhouse redirect the normal posting page to their own website, where
    the form sits inside an iframe the agent cannot read. The embed URL always serves the same
    form directly from an allowlisted host, so the redirect never happens.
    """
    match = _GREENHOUSE_JOB.match(apply_url)
    if match is None:
        return None
    return (
        "https://job-boards.greenhouse.io/embed/job_app"
        f"?for={match.group('board')}&token={match.group('id')}"
    )


def open_form(browser: BrowserLike, job: dict[str, Any]) -> None:
    """Open the application form. If the normal page redirects off the allowlist, use the embed."""
    try:
        browser.open(job["apply_url"])
    except BlockedURL:
        embed = greenhouse_embed_url(job["apply_url"])
        if embed is None:
            raise
        logger.info("job %s redirected off the allowlist: using the embed form", job.get("id"))
        browser.open(embed)


_PREPARABLE = frozenset({"picked", "needs_info", "needs_human", "ready"})
_SCOPES = ("global", "company", "job")
_CHOICE_KINDS = frozenset({"select", "radio", "combobox", "checkbox"})
_ENTRY_KEYS = frozenset({"answer", "file", "skip", "option", "scope", "question", "draft"})
_ACTIONS = ("answer", "file", "skip")
_UNKNOWN_REASON = "fill this one yourself"


class ApplyError(RuntimeError):
    """A step was attempted in the wrong state, or without what it needs. The message says how."""


@dataclass(frozen=True)
class PrepareResult:
    job_id: int
    state: str  # preparing | needs_human | closed
    liveness: str  # open | closed | unknown
    snapshot: FormSnapshot | None
    fields: tuple[FormField, ...]  # what the AI must map
    warnings: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class MapResult:
    job_id: int
    state: str  # preparing | needs_info
    question_ids: tuple[int, ...]  # pending questions this mapping created or reused
    message: str


@dataclass(frozen=True)
class FillResult:
    job_id: int
    state: str  # ready | needs_human | preparing (form changed)
    form_changed: bool
    outcomes: tuple[FillOutcome, ...]
    manual_fields: tuple[FormField, ...]  # fields the user must handle by hand
    snapshot: FormSnapshot | None  # the live snapshot, for gate.evaluate
    message: str


@dataclass(frozen=True)
class SendResult:
    job_id: int
    sent: bool
    verdict: str | None  # submitted | rejected | unknown; None when nothing was sent
    send_id: int | None
    evidence: str | None
    checks: tuple[Check, ...]  # the gate's checks (auto mode); empty in review mode
    message: str


def _norm(text: str) -> str:
    """Case-insensitive, whitespace-collapsed form used to compare option text."""
    return " ".join(text.casefold().split())


# ---- prepare ---------------------------------------------------------------------------------


def prepare(
    store: Store,
    home: Path,
    company: Company,
    job_id: int,
    client: JsonGetter,
    browser_factory: BrowserFactory,
) -> PrepareResult:
    """Check the posting is open, read its form (headless) and save the snapshot."""
    job = store.get_job(job_id)
    state = job["state"]
    if state != "preparing":
        if state not in _PREPARABLE:
            raise ApplyError(f"job {job_id} is {state!r}: can only prepare picked jobs")
        store.transition(job_id, "preparing", "prepare")

    warnings: list[str] = []
    alive = liveness.check(company, job["external_id"], client)
    if alive == "closed":
        store.transition(job_id, "closed", "posting is closed")
        return PrepareResult(
            job_id, "closed", alive, None, (), (), "This posting is closed. Nothing to apply to."
        )
    if alive == "unknown":
        warnings.append("could not tell whether the posting is still open: continuing anyway")

    with browser_factory() as browser:
        open_form(browser, job)
        snapshot = browser.snapshot()
    store.save_snapshot(job_id, snapshot)

    if snapshot.login_wall:
        store.transition(job_id, "needs_human", "form asks for a login")
        return PrepareResult(
            job_id,
            "needs_human",
            alive,
            snapshot,
            (),
            tuple(warnings),
            "This form asks for a login. v1 handles no-account forms only: apply by hand.",
        )
    return PrepareResult(
        job_id,
        "preparing",
        alive,
        snapshot,
        snapshot.fields,
        tuple(warnings),
        f"Read {len(snapshot.fields)} fields. Map each one to a saved answer, the resume or skip, "
        "then run 'jobhunt apply map'.",
    )


# ---- mapping ---------------------------------------------------------------------------------


def _validate_entry(key: str, entry: Any, field: FormField) -> tuple[list[str], dict[str, Any]]:
    """Check one mapping entry. Returns (problems, cleaned entry to save)."""
    problems: list[str] = []
    if not isinstance(entry, dict):
        return [f"{key}: must be an object like {{'answer': 'first_name'}}"], {}
    extra = sorted(str(k) for k in entry if k not in _ENTRY_KEYS)
    if extra:
        problems.append(f"{key}: unknown entry key(s) {', '.join(extra)}")
    actions = [a for a in _ACTIONS if a in entry]
    if len(actions) != 1:
        problems.append(f"{key}: needs exactly one of answer, file, skip (found {len(actions)})")
        return problems, {}
    action = actions[0]
    clean: dict[str, Any] = {}

    if action == "skip":
        if entry["skip"] is not True:
            problems.append(f"{key}: skip must be true")
        if field.required:
            problems.append(f"{key}: is required, so it cannot be skipped")
        clean["skip"] = True
    elif action == "file":
        if entry["file"] != "resume":
            problems.append(f"{key}: file must be 'resume' (the only file supported)")
        if field.kind != "file":
            problems.append(f"{key}: is a {field.kind} field, not a file field")
        clean["file"] = "resume"
    else:
        answer = entry["answer"]
        if not isinstance(answer, str) or not answer.strip():
            problems.append(f"{key}: answer must be a non-empty answer key like 'first_name'")
        else:
            clean["answer"] = answer
        if field.kind == "file":
            problems.append(f"{key}: is a file field: use {{'file': 'resume'}}")

    for name in ("option", "scope", "question", "draft"):
        if name in entry and action != "answer":
            problems.append(f"{key}: {name} only goes with answer")
    if action != "answer":
        return problems, clean

    if "option" in entry:
        clean_option = _validate_option(key, entry["option"], field, problems)
        if clean_option is not None:
            clean["option"] = clean_option
    scope = entry.get("scope", "global")
    if scope not in _SCOPES:
        problems.append(f"{key}: scope {scope!r} must be one of {', '.join(_SCOPES)}")
    clean["scope"] = scope
    for name in ("question", "draft"):
        if name in entry:
            if isinstance(entry[name], str) and entry[name].strip():
                clean[name] = entry[name]
            else:
                problems.append(f"{key}: {name} must be non-empty text")
    _validate_sensitivity(key, clean, problems)
    return problems, clean


def _validate_option(key: str, option: Any, field: FormField, problems: list[str]) -> str | None:
    if field.kind not in _CHOICE_KINDS:
        problems.append(f"{key}: option is only for select/radio/combobox/checkbox fields")
        return None
    if not isinstance(option, str) or not option.strip():
        problems.append(f"{key}: option must be non-empty text")
        return None
    if not field.options:
        return option.strip()  # options not known (e.g. a combobox that loads them later)
    if field.kind == "checkbox" and not field.multiple and _norm(option) in ("yes", "no"):
        return _norm(option)  # a single checkbox is filled with "yes" or "no"
    # A checkbox group's value may be several labels joined with " | ".
    wanted = [part.strip() for part in option.split(" | ")] if field.multiple else [option]
    exact: list[str] = []
    for part in wanted:
        match = next((o for o in field.options if _norm(o) == _norm(part)), None)
        if match is None:
            problems.append(f"{key}: option {part!r} is not one of {list(field.options)}")
            return None
        exact.append(match)  # the snapshot's own text, so filling matches the page exactly
    return " | ".join(exact)


def _validate_sensitivity(key: str, clean: dict[str, Any], problems: list[str]) -> None:
    if "answer" not in clean:
        return
    try:
        check_not_sensitive(normalise_key(clean["answer"]), clean.get("draft", ""))
    except SensitiveAnswer as exc:
        problems.append(f"{key}: {exc}")


def validate_mapping(mapping: Any, snapshot: FormSnapshot) -> tuple[list[str], dict[str, Any]]:
    """Return (all problems, cleaned mapping). The cleaned mapping is only usable if no problems."""
    if not isinstance(mapping, dict) or not isinstance(mapping.get("fields"), dict):
        return ["the mapping must be an object with a 'fields' object"], {}
    by_key = {f.key: f for f in snapshot.fields}
    problems: list[str] = []
    cleaned: dict[str, Any] = {}
    for key, entry in mapping["fields"].items():
        field = by_key.get(key)
        if field is None:
            problems.append(f"{key}: no such field in the saved form snapshot")
            continue
        entry_problems, clean = _validate_entry(key, entry, field)
        problems.extend(entry_problems)
        cleaned[key] = clean
    problems.extend(
        f"{f.key}: required field ({f.label!r}) is not mapped"
        for f in snapshot.fields
        if f.required and f.key not in mapping["fields"]
    )
    return problems, {"fields": cleaned}


def apply_mapping(store: Store, job_id: int, mapping: dict[str, Any]) -> MapResult:
    """Validate the AI's mapping, save it, and ask the user for any answer we don't have."""
    job = store.get_job(job_id)
    state = job["state"]
    if state not in ("preparing", "needs_info"):
        raise ApplyError(f"job {job_id} is {state!r}: map only after 'apply prepare'")
    snapshot = store.latest_snapshot(job_id)
    if snapshot is None:
        raise ApplyError(f"job {job_id} has no saved form snapshot: run 'apply prepare' first")

    problems, cleaned = validate_mapping(mapping, snapshot)
    if problems:
        raise ValueError("the mapping has problems:\n" + "\n".join(problems))
    store.save_mapping(job_id, cleaned)

    by_key = {f.key: f for f in snapshot.fields}
    question_ids: list[int] = []
    for key, entry in cleaned["fields"].items():
        field = by_key[key]
        # An unknown-kind field is never filled by us, so its answer would never be used.
        if "answer" not in entry or field.kind == "unknown":
            continue
        have = store.get_answer(entry["answer"], company=job["company"], job_id=job_id)
        if have is None:
            question_ids.append(
                store.add_pending_question(
                    job_id,
                    key,
                    entry.get("question", field.label),
                    answer_key_hint=entry["answer"],
                    scope_hint=entry["scope"],
                    suggestion=entry.get("draft"),
                )
            )

    waiting = [q for q in store.pending_questions() if q["job_id"] == job_id]
    if waiting:
        if state == "preparing":
            store.transition(job_id, "needs_info", f"{len(waiting)} question(s) to answer")
        return MapResult(
            job_id,
            "needs_info",
            tuple(question_ids),
            f"{len(waiting)} question(s) need your answer. Run 'jobhunt answers pending', "
            "answer or accept each one, then continue.",
        )
    if state == "needs_info":
        store.transition(job_id, "preparing", "mapping saved, no questions left")
    return MapResult(
        job_id, "preparing", (), "Mapping saved and every answer exists: ready to fill."
    )


# ---- fill ------------------------------------------------------------------------------------


def fill(store: Store, home: Path, job_id: int, browser: BrowserLike) -> FillResult:
    """Type the saved answers into the live form and read each one back."""
    job = store.get_job(job_id)
    if job["state"] != "preparing":
        raise ApplyError(f"job {job_id} is {job['state']!r}: fill only a job that is 'preparing'")
    saved = store.latest_snapshot(job_id)
    mapping = store.get_mapping(job_id)
    if saved is None or mapping is None:
        raise ApplyError(f"job {job_id} needs a prepared form and a mapping before filling")

    resume_path: Path | None = None
    if any("file" in entry for entry in mapping["fields"].values()):
        try:  # decided before the browser opens: a pending tailored resume stops the fill
            resume_path = master.resume_for_job(home, job_id)
        except master.MasterError as exc:
            raise ApplyError(str(exc)) from exc

    open_form(browser, job)
    live = browser.snapshot()
    if live.form_hash != saved.form_hash:
        return FillResult(
            job_id,
            "preparing",
            True,
            (),
            (),
            live,
            "The form changed since you prepared it: run 'apply prepare' again.",
        )

    by_key = {f.key: f for f in live.fields}
    outcomes: list[FillOutcome] = []
    for key, entry in mapping["fields"].items():
        field = by_key.get(key)
        if field is None:
            outcomes.append(FillOutcome(key, False, "", "", "field not found on the page"))
        elif "skip" in entry:
            continue
        elif field.kind == "unknown":
            outcomes.append(FillOutcome(key, False, "", "", _UNKNOWN_REASON))
        elif "file" in entry and resume_path is not None:
            outcomes.append(browser.upload(field, resume_path))
        else:
            outcomes.append(_fill_answer(store, job, job_id, browser, field, entry))

    failed = {o.key for o in outcomes if not o.ok}
    manual = tuple(f for f in live.fields if f.key in failed)
    blockers = _blockers(live, [f for f in manual if f.required])
    if blockers:
        store.transition(job_id, "needs_human", "; ".join(blockers))
        state = "needs_human"
        message = "You need to step in: " + "; ".join(blockers) + "."
    else:
        note = "form filled and read back"
        if resume_path is not None:
            note += f" (resume: {resume_path.name})"
        store.transition(job_id, "ready", note)
        state = "ready"
        message = "The form is filled and checked. Review it, then click Submit yourself."
        if manual:
            message += (
                " Fill the remaining fields by hand first: "
                + ", ".join(f.label for f in manual)
                + "."
            )
    return FillResult(job_id, state, False, tuple(outcomes), manual, live, message)


def _fill_answer(
    store: Store,
    job: dict[str, Any],
    job_id: int,
    browser: BrowserLike,
    field: FormField,
    entry: dict[str, Any],
) -> FillOutcome:
    saved = store.get_answer(entry["answer"], company=job["company"], job_id=job_id)
    if saved is None:  # asked for earlier, but gone now: never invent a value
        return FillOutcome(field.key, False, "", "", f"no saved answer for {entry['answer']!r}")
    return browser.fill(field, entry.get("option", saved))


def _blockers(live: FormSnapshot, failed_required: list[FormField]) -> list[str]:
    blockers: list[str] = []
    if live.captcha == "visible":
        blockers.append("a captcha is showing: solve it yourself")
    if live.code_prompt:
        blockers.append("the form asks for a verification code")
    if live.login_wall:
        blockers.append("the form asks you to log in")
    if failed_required:
        labels = ", ".join(f"{f.label!r}" for f in failed_required)
        blockers.append(f"required field(s) to fill by hand: {labels}")
    return blockers


# ---- sending ---------------------------------------------------------------------------------


def _require_ready(store: Store, job_id: int) -> None:
    state = store.state(job_id)
    if state != "ready":
        raise ApplyError(f"job {job_id} is {state!r}: only a 'ready' job can be sent")


def _finish(
    store: Store,
    browser: BrowserLike,
    job_id: int,
    send_id: int,
    evidence_dir: Path,
    checks: tuple[Check, ...],
) -> SendResult:
    """After a send was recorded and the click happened: verify, keep evidence, close the record."""
    verdict, excerpt = browser.verify()
    evidence: str | None = None
    created = not evidence_dir.exists()
    evidence_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if created:
        evidence_dir.chmod(0o700)  # mkdir's mode is masked by the umask; be sure
    try:
        evidence = browser.save_evidence(evidence_dir / f"{job_id}-{send_id}")
    finally:
        # The verdict is recorded even if saving evidence fails; the error still propagates.
        store.finish_send(send_id, verdict, evidence)
    logger.info("job %s send %s verdict %s: %s", job_id, send_id, verdict, excerpt[:200])
    messages = {
        "submitted": "Sent. The site confirmed the application.",
        "rejected": "The site did not accept the application (see the evidence). Check what it "
        f"says; if you want to try again, run 'jobhunt job retry {job_id}', then "
        f"'jobhunt apply prepare {job_id}'.",
        "unknown": "Could not confirm the send. Check by hand (email, the site), then run "
        f"'jobhunt job resolve {job_id} submitted' or 'rejected'.",
    }
    return SendResult(job_id, True, verdict, send_id, evidence, checks, messages[verdict])


def send_review(
    store: Store, job_id: int, browser: BrowserLike, timeout_s: float, evidence_dir: Path
) -> SendResult:
    """Wait for the USER to click Submit, record it at once, then verify."""
    _require_ready(store, job_id)
    if not browser.wait_for_user_submit(timeout_s):
        return SendResult(
            job_id,
            False,
            None,
            None,
            None,
            (),
            "You did not submit in time (or closed the window). Nothing was recorded; "
            "the job is still ready.",
        )
    # The user's click is already on its way: record it before anything else.
    send_id = store.start_send(job_id, "review")
    return _finish(store, browser, job_id, send_id, evidence_dir, ())


def send_auto(
    store: Store,
    job_id: int,
    browser: BrowserLike,
    gate_result: GateResult,
    evidence_dir: Path,
) -> SendResult:
    """Send through the gate. If any check fails, return the checks and send nothing."""
    if not gate_result.passed:
        failed = gate_result.failed
        return SendResult(
            job_id,
            False,
            None,
            None,
            None,
            gate_result.checks,
            f"Not sent: {len(failed)} check(s) failed. Fix them, or send in review mode.",
        )
    send_id = gate.submit(browser, store, job_id, gate_result)
    return _finish(store, browser, job_id, send_id, evidence_dir, gate_result.checks)
