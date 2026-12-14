"""Tests for apply.py. Spec IDs AP1-AP6 in docs/SPEC.md section 13."""

from __future__ import annotations

import copy
import functools
import http.server
import shutil
import socketserver
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import CHROME_OFFLINE_ARGS
from test_master import MASTER, RESUME_TEXT, fake_render, variant

from jobhunt import apply, gate, master
from jobhunt.apply import ApplyError
from jobhunt.hosts import BlockedURL
from jobhunt.models import Company, FillOutcome, FormField, FormSnapshot, Job
from jobhunt.net import FetchError, NotFound
from jobhunt.store import Store

T0 = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)
YESTERDAY = T0 - timedelta(days=1)
COMPANY = Company("Acme", "greenhouse", "acme", "https://acme.example/careers")
FORMS_DIR = Path(__file__).parent / "forms"

FIRST = FormField("id:first_name", "text", "First Name", True)
RESUME = FormField("id:resume", "file", "Resume/CV", False)
SPONSOR = FormField("id:sponsor", "combobox", "Visa sponsorship?", True, ("Yes", "No"))
WHY = FormField("id:why", "textarea", "Why Acme?", True)
SITE = FormField("id:site", "text", "Website", False)
FORM = FormSnapshot(
    url="https://boards.greenhouse.io/acme/jobs/1",
    fields=(FIRST, RESUME, SPONSOR, WHY, SITE),
    captcha="none",
    login_wall=False,
    code_prompt=False,
    submit_found=True,
    form_hash="hash-1",
)


class Clock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def __call__(self) -> datetime:
        value = self.current
        self.current += timedelta(seconds=1)
        return value


class FakeGetter:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.urls: list[str] = []

    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any:
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        return {"id": 1}


OPEN = FakeGetter()


class FakeBrowser:
    """Records calls; returns scripted snapshots, outcomes and verdicts. A context manager."""

    def __init__(
        self,
        store: Store | None = None,
        job_id: int = 0,
        *,
        snapshots: tuple[FormSnapshot, ...] = (FORM,),
        fail_keys: frozenset[str] = frozenset(),
        submitted: bool = True,
        verdict: str = "submitted",
        evidence_error: Exception | None = None,
    ) -> None:
        self.store = store
        self.job_id = job_id
        self.snapshots = list(snapshots)
        self.fail_keys = fail_keys
        self.submitted = submitted
        self.verdict = verdict
        self.evidence_error = evidence_error
        self.calls: list[tuple[Any, ...]] = []
        self.state_at_verify: str | None = None
        self.send_record_at_verify: bool | None = None

    def __enter__(self) -> FakeBrowser:
        self.calls.append(("enter",))
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append(("exit",))

    def open(self, url: str) -> None:
        self.calls.append(("open", url))

    def snapshot(self) -> FormSnapshot:
        self.calls.append(("snapshot",))
        return self.snapshots.pop(0) if len(self.snapshots) > 1 else self.snapshots[0]

    def fill(self, field: FormField, value: str) -> FillOutcome:
        self.calls.append(("fill", field.key, value))
        if field.key in self.fail_keys:
            return FillOutcome(field.key, False, value, "", "read-back differed")
        return FillOutcome(field.key, True, value, value)

    def upload(self, field: FormField, path: Path) -> FillOutcome:
        self.calls.append(("upload", field.key, path))
        return FillOutcome(field.key, True, path.name, path.name)

    def wait_for_user_submit(self, timeout_s: float) -> bool:
        self.calls.append(("wait", timeout_s))
        return self.submitted

    def verify(self) -> tuple[str, str]:
        self.calls.append(("verify",))
        if self.store is not None:
            self.state_at_verify = self.store.state(self.job_id)
            self.send_record_at_verify = self.store.has_send_record(self.job_id)
        return self.verdict, "Thank you for applying"  # type: ignore[return-value]

    def save_evidence(self, dest_without_ext: Path) -> str:
        self.calls.append(("evidence", dest_without_ext))
        if self.evidence_error is not None:
            raise self.evidence_error
        png = Path(f"{dest_without_ext}.png")
        png.write_bytes(b"png")
        Path(f"{dest_without_ext}.txt").write_text("text")
        return str(png)

    def _click_submit(self) -> None:
        self.calls.append(("click",))
        assert self.store is not None
        assert self.store.state(self.job_id) == "sending"

    def names(self) -> list[str]:
        return [str(call[0]) for call in self.calls]


def make_job() -> Job:
    return Job(
        source="greenhouse",
        company="Acme",
        external_id="1",
        title="Engineer",
        location="Remote",
        url="https://boards.greenhouse.io/acme/jobs/1",
        apply_url="https://boards.greenhouse.io/acme/jobs/1",
        posted_at="2026-10-19T15:17:24Z",
        description="Build things.",
        remote=True,
    )


@dataclass
class World:
    store: Store
    job_id: int
    home: Path
    clock: Clock


@pytest.fixture
def world(tmp_path: Path):
    clock = Clock(YESTERDAY)
    store = Store(":memory:", now=clock)
    store.upsert_jobs([make_job()])
    job_id = store.list_jobs()[0]["id"]
    store.save_scores([(job_id, 4, "a fine reason for this score")])
    store.transition(job_id, "picked")
    clock.current = T0
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "resume.pdf").write_bytes(b"%PDF fake")
    yield World(store, job_id, tmp_path, clock)
    store.close()


def run_prepare(w: World, browser: FakeBrowser | None = None, client: Any = OPEN) -> Any:
    browser = browser or FakeBrowser(snapshots=(FORM,))
    return apply.prepare(w.store, w.home, COMPANY, w.job_id, client, lambda: browser)


def good_mapping() -> dict[str, Any]:
    return {
        "fields": {
            "id:first_name": {"answer": "first_name"},
            "id:resume": {"file": "resume"},
            "id:sponsor": {"answer": "needs_sponsorship", "option": "no"},
            "id:why": {
                "answer": "why_acme",
                "scope": "job",
                "question": "Why Acme?",
                "draft": "I like the mission.",
            },
            "id:site": {"skip": True},
        }
    }


def save_answers(w: World, *, why: bool = True) -> None:
    w.store.set_answer("first_name", "Ada")
    w.store.set_answer("needs_sponsorship", "no")
    if why:
        w.store.set_answer("why_acme", "I like the mission.", scope="job", scope_id=str(w.job_id))


def to_preparing(w: World, snapshot: FormSnapshot = FORM, mapping: dict | None = None) -> None:
    """Walk the job through prepare and map with every answer already saved."""
    run_prepare(w, FakeBrowser(snapshots=(snapshot,)))
    save_answers(w)
    result = apply.apply_mapping(w.store, w.job_id, mapping or good_mapping())
    assert result.state == "preparing"


# ---------------------------------------------------------------- AP1: prepare


def test_ap1_closed_posting_closes_the_job_and_opens_no_browser(world: World) -> None:
    browser = FakeBrowser()
    result = run_prepare(world, browser, FakeGetter(NotFound("gone", "https://x.invalid/", 404)))
    assert result.state == "closed"
    assert result.liveness == "closed"
    assert world.store.state(world.job_id) == "closed"
    assert browser.calls == []
    assert "closed" in result.message


def test_ap1_login_wall_goes_to_needs_human(world: World) -> None:
    login = replace(FORM, login_wall=True)
    result = run_prepare(world, FakeBrowser(snapshots=(login,)))
    assert result.state == "needs_human"
    assert world.store.state(world.job_id) == "needs_human"
    assert "no-account" in result.message
    assert world.store.latest_snapshot(world.job_id) == login


def test_ap1_normal_form_is_preparing_with_a_saved_snapshot(world: World) -> None:
    browser = FakeBrowser()
    result = run_prepare(world, browser)
    assert result.state == "preparing"
    assert world.store.state(world.job_id) == "preparing"
    assert world.store.latest_snapshot(world.job_id) == FORM
    assert result.fields == FORM.fields
    assert ("open", "https://boards.greenhouse.io/acme/jobs/1") in browser.calls
    assert browser.names()[0] == "enter" and browser.names()[-1] == "exit"


def test_ap1_unknown_liveness_continues_with_a_warning(world: World) -> None:
    result = run_prepare(world, client=FakeGetter(FetchError("flaky", "https://x.invalid/", 500)))
    assert result.state == "preparing"
    assert result.liveness == "unknown"
    assert result.warnings


@pytest.mark.parametrize("start", ["needs_info", "needs_human", "ready"])
def test_ap1_prepare_again_from_other_states(world: World, start: str) -> None:
    store, job_id = world.store, world.job_id
    store.transition(job_id, "preparing")
    store.transition(job_id, "ready" if start == "ready" else start)
    assert run_prepare(world).state == "preparing"
    assert store.state(job_id) == "preparing"


def test_ap1_already_preparing_stays_preparing(world: World) -> None:
    run_prepare(world)
    assert run_prepare(world).state == "preparing"


def test_ap1_prepare_refuses_a_job_that_was_not_picked(world: World) -> None:
    world.store.transition(world.job_id, "closed")
    with pytest.raises(ApplyError, match="closed"):
        run_prepare(world)


def test_ap1_closed_after_preparing_is_allowed(world: World) -> None:
    run_prepare(world)
    result = run_prepare(world, client=FakeGetter(NotFound("gone", "https://x.invalid/", 404)))
    assert result.state == "closed"
    assert world.store.state(world.job_id) == "closed"


# ---------------------------------------------------------------- AP2: mapping validation


def mutate(**changes: Any) -> dict[str, Any]:
    mapping = copy.deepcopy(good_mapping())
    for key, entry in changes.items():
        field_key = key.replace("__", ":")
        if entry is None:
            mapping["fields"].pop(field_key)
        else:
            mapping["fields"][field_key] = entry
    return mapping


BAD_MAPPINGS = [
    ("not_an_object", ["not", "a", "dict"], "must be an object with a 'fields'"),
    ("no_fields", {"nope": {}}, "must be an object with a 'fields'"),
    (
        "unknown_key",
        {"fields": {**good_mapping()["fields"], "id:ghost": {"skip": True}}},
        "id:ghost: no such field",
    ),
    ("required_unmapped", mutate(id__why=None), "id:why: required field"),
    (
        "required_skipped",
        mutate(id__sponsor={"skip": True}),
        "id:sponsor: is required, so it cannot be skipped",
    ),
    ("none_of_three", mutate(id__site={}), "id:site: needs exactly one of answer, file, skip"),
    ("two_of_three", mutate(id__site={"answer": "website", "skip": True}), "needs exactly one"),
    ("entry_not_object", mutate(id__site="skip"), "id:site: must be an object"),
    ("extra_key", mutate(id__site={"skip": True, "colour": "red"}), "unknown entry key(s) colour"),
    ("file_not_resume", mutate(id__resume={"file": "cover_letter"}), "file must be 'resume'"),
    (
        "file_on_text_field",
        mutate(id__site={"file": "resume"}),
        "is a text field, not a file field",
    ),
    ("answer_on_file_field", mutate(id__resume={"answer": "resume"}), "is a file field"),
    ("empty_answer", mutate(id__site={"answer": "  "}), "answer must be a non-empty"),
    (
        "option_on_text_field",
        mutate(id__first_name={"answer": "first_name", "option": "Ada"}),
        "option is only for",
    ),
    (
        "option_not_offered",
        mutate(id__sponsor={"answer": "needs_sponsorship", "option": "Maybe"}),
        "'Maybe' is not one of",
    ),
    (
        "option_with_skip",
        mutate(id__site={"skip": True, "option": "Yes"}),
        "option only goes with answer",
    ),
    (
        "bad_scope",
        mutate(id__first_name={"answer": "first_name", "scope": "planet"}),
        "scope 'planet' must be one of",
    ),
    ("sensitive_draft", mutate(id__why={"answer": "why_acme", "draft": "123-45-6789"}), "SSN"),
    ("sensitive_key", mutate(id__site={"answer": "password"}), "looks like a secret"),
]


@pytest.mark.parametrize(
    ("name", "mapping", "message"), BAD_MAPPINGS, ids=[b[0] for b in BAD_MAPPINGS]
)
def test_ap2_each_rule_has_a_clear_failure(
    world: World, name: str, mapping: Any, message: str
) -> None:
    run_prepare(world)
    with pytest.raises(ValueError, match="problems") as caught:
        apply.apply_mapping(world.store, world.job_id, mapping)
    assert message in str(caught.value)
    assert world.store.get_mapping(world.job_id) is None  # nothing saved
    assert world.store.pending_questions() == []
    assert world.store.state(world.job_id) == "preparing"


def test_ap2_every_problem_is_listed_one_per_line(world: World) -> None:
    run_prepare(world)
    mapping = mutate(
        id__why=None,
        id__sponsor={"answer": "needs_sponsorship", "option": "Maybe"},
        id__resume={"file": "cover_letter"},
    )
    mapping["fields"]["id:ghost"] = {"skip": True}
    with pytest.raises(ValueError) as caught:
        apply.apply_mapping(world.store, world.job_id, mapping)
    lines = str(caught.value).splitlines()[1:]
    assert len(lines) == 4
    assert any(line.startswith("id:why") for line in lines)
    assert any(line.startswith("id:sponsor") for line in lines)
    assert any(line.startswith("id:resume") for line in lines)
    assert any(line.startswith("id:ghost") for line in lines)


def test_ap2_options_compare_case_and_space_insensitively_and_save_exact_text(world: World) -> None:
    run_prepare(world)
    save_answers(world)
    mapping = mutate(id__sponsor={"answer": "needs_sponsorship", "option": "  nO "})
    apply.apply_mapping(world.store, world.job_id, mapping)
    saved = world.store.get_mapping(world.job_id)
    assert saved is not None
    assert saved["fields"]["id:sponsor"]["option"] == "No"  # the snapshot's own text
    assert saved["fields"]["id:first_name"]["scope"] == "global"  # default made explicit


def test_ap2_mapping_before_prepare_is_refused(world: World) -> None:
    with pytest.raises(ApplyError, match="picked"):
        apply.apply_mapping(world.store, world.job_id, good_mapping())


def test_ap2_single_checkbox_accepts_yes_and_no(world: World) -> None:
    box = FormField("name:agree", "checkbox", "I agree", True, ("I agree",))
    form = replace(FORM, fields=(box,))
    run_prepare(world, FakeBrowser(snapshots=(form,)))
    world.store.set_answer("agree", "yes")
    apply.apply_mapping(
        world.store, world.job_id, {"fields": {"name:agree": {"answer": "agree", "option": "Yes"}}}
    )
    assert world.store.get_mapping(world.job_id)["fields"]["name:agree"]["option"] == "yes"


# ---------------------------------------------------------------- AP3: missing answers


def test_ap3_missing_answer_creates_a_question_and_needs_info(world: World) -> None:
    run_prepare(world)
    world.store.set_answer("first_name", "Ada")
    world.store.set_answer("needs_sponsorship", "no")
    result = apply.apply_mapping(world.store, world.job_id, good_mapping())
    assert result.state == "needs_info"
    assert world.store.state(world.job_id) == "needs_info"
    (question,) = world.store.pending_questions()
    assert question["id"] in result.question_ids
    assert question["field_label"] == "id:why"
    assert question["question"] == "Why Acme?"
    assert question["answer_key_hint"] == "why_acme"
    assert question["scope_hint"] == "job"
    assert question["suggestion"] == "I like the mission."


def test_ap3_accepting_the_suggestion_returns_to_preparing(world: World) -> None:
    run_prepare(world)
    world.store.set_answer("first_name", "Ada")
    world.store.set_answer("needs_sponsorship", "no")
    apply.apply_mapping(world.store, world.job_id, good_mapping())
    (question,) = world.store.pending_questions()
    world.store.accept_suggestion(question["id"])
    assert world.store.state(world.job_id) == "preparing"
    assert world.store.get_answer("why_acme", job_id=world.job_id) == "I like the mission."


def test_ap3_question_text_defaults_to_the_field_label(world: World) -> None:
    run_prepare(world)
    mapping = mutate(id__why={"answer": "why_acme"})
    apply.apply_mapping(world.store, world.job_id, mapping)
    questions = {q["field_label"]: q for q in world.store.pending_questions()}
    assert questions["id:why"]["question"] == "Why Acme?"  # the field's label
    assert questions["id:why"]["suggestion"] is None


def test_ap3_all_answers_present_stays_preparing(world: World) -> None:
    run_prepare(world)
    save_answers(world)
    result = apply.apply_mapping(world.store, world.job_id, good_mapping())
    assert result.state == "preparing"
    assert result.question_ids == ()
    assert world.store.state(world.job_id) == "preparing"


def test_ap3_company_scoped_answer_is_found(world: World) -> None:
    run_prepare(world)
    world.store.set_answer("first_name", "Ada")
    world.store.set_answer("needs_sponsorship", "no")
    world.store.set_answer("why_acme", "Because.", scope="company", scope_id="Acme")
    assert apply.apply_mapping(world.store, world.job_id, good_mapping()).state == "preparing"


def test_ap3_remapping_in_needs_info_with_nothing_left_resumes(world: World) -> None:
    run_prepare(world)
    world.store.set_answer("first_name", "Ada")
    world.store.set_answer("needs_sponsorship", "no")
    apply.apply_mapping(world.store, world.job_id, good_mapping())
    (question,) = world.store.pending_questions()
    world.store.answer_question(question["id"], "x")  # store moves needs_info -> preparing
    assert world.store.state(world.job_id) == "preparing"
    assert apply.apply_mapping(world.store, world.job_id, good_mapping()).state == "preparing"


def test_ap3_unknown_kind_field_creates_no_question(world: World) -> None:
    odd = FormField("label:Authorized?", "unknown", "Authorized?", True, ("Yes", "No"))
    form = replace(FORM, fields=(odd,))
    run_prepare(world, FakeBrowser(snapshots=(form,)))
    result = apply.apply_mapping(
        world.store,
        world.job_id,
        {"fields": {"label:Authorized?": {"answer": "work_authorization_us"}}},
    )
    assert result.state == "preparing"
    assert world.store.pending_questions() == []


# ---------------------------------------------------------------- AP4: fill


def test_ap4_changed_form_stays_preparing_and_fills_nothing(world: World) -> None:
    to_preparing(world)
    browser = FakeBrowser(snapshots=(replace(FORM, form_hash="hash-2"),))
    result = apply.fill(world.store, world.home, world.job_id, browser)
    assert result.form_changed
    assert result.state == "preparing"
    assert world.store.state(world.job_id) == "preparing"
    assert "prepare" in result.message
    assert [c for c in browser.calls if c[0] in ("fill", "upload")] == []


def test_ap4_all_fields_ok_goes_ready_using_only_saved_answers(world: World) -> None:
    to_preparing(world)
    browser = FakeBrowser()
    result = apply.fill(world.store, world.home, world.job_id, browser)
    assert result.state == "ready"
    assert world.store.state(world.job_id) == "ready"
    assert result.manual_fields == ()
    assert all(o.ok for o in result.outcomes)
    fills = [c for c in browser.calls if c[0] == "fill"]
    assert fills == [
        ("fill", "id:first_name", "Ada"),
        ("fill", "id:sponsor", "No"),  # the option, in the snapshot's own spelling
        ("fill", "id:why", "I like the mission."),
    ]
    assert ("upload", "id:resume", world.home / "profile" / "resume.pdf") in browser.calls
    assert all(c[1] != "id:site" for c in browser.calls if c[0] in ("fill", "upload"))  # skipped
    assert result.snapshot == FORM


def test_ap4_failed_required_field_goes_needs_human(world: World) -> None:
    to_preparing(world)
    browser = FakeBrowser(fail_keys=frozenset({"id:why"}))
    result = apply.fill(world.store, world.home, world.job_id, browser)
    assert result.state == "needs_human"
    assert world.store.state(world.job_id) == "needs_human"
    assert [f.key for f in result.manual_fields] == ["id:why"]
    assert "Why Acme?" in result.message


def test_ap4_failed_optional_field_still_ready_but_listed(world: World) -> None:
    mapping = mutate(id__site={"answer": "website"})
    run_prepare(world)
    save_answers(world)
    world.store.set_answer("website", "https://ada.example")
    apply.apply_mapping(world.store, world.job_id, mapping)
    result = apply.fill(
        world.store, world.home, world.job_id, FakeBrowser(fail_keys=frozenset({"id:site"}))
    )
    assert result.state == "ready"
    assert [f.key for f in result.manual_fields] == ["id:site"]
    assert "Website" in result.message


@pytest.mark.parametrize(
    "change",
    [{"captcha": "visible"}, {"code_prompt": True}, {"login_wall": True}],
)
def test_ap4_human_checks_go_needs_human(world: World, change: dict) -> None:
    to_preparing(world)
    live = replace(FORM, **change)  # same hash: the form fields did not change
    result = apply.fill(world.store, world.home, world.job_id, FakeBrowser(snapshots=(live,)))
    assert result.state == "needs_human"
    assert world.store.state(world.job_id) == "needs_human"


def test_ap4_invisible_captcha_is_still_ready(world: World) -> None:
    to_preparing(world)
    live = replace(FORM, captcha="invisible")
    result = apply.fill(world.store, world.home, world.job_id, FakeBrowser(snapshots=(live,)))
    assert result.state == "ready"


def test_ap4_unknown_kind_is_never_filled_and_needs_human(world: World) -> None:
    odd = FormField("label:Authorized?", "unknown", "Authorized?", True, ("Yes", "No"))
    form = replace(FORM, fields=(FIRST, odd))
    mapping = {
        "fields": {
            "id:first_name": {"answer": "first_name"},
            "label:Authorized?": {"answer": "work_authorization_us"},
        }
    }
    run_prepare(world, FakeBrowser(snapshots=(form,)))
    world.store.set_answer("first_name", "Ada")
    apply.apply_mapping(world.store, world.job_id, mapping)
    browser = FakeBrowser(snapshots=(form,))
    result = apply.fill(world.store, world.home, world.job_id, browser)
    assert result.state == "needs_human"
    outcome = next(o for o in result.outcomes if o.key == "label:Authorized?")
    assert not outcome.ok
    assert outcome.reason == "fill this one yourself"
    assert all(c[1] != "label:Authorized?" for c in browser.calls if c[0] in ("fill", "upload"))


def test_ap4_saved_answer_gone_is_a_failed_field_not_an_invented_value(world: World) -> None:
    to_preparing(world)
    with world.store._conn:  # simulate the answer vanishing between map and fill
        world.store._conn.execute("DELETE FROM answers WHERE key = 'first_name'")
    browser = FakeBrowser()
    result = apply.fill(world.store, world.home, world.job_id, browser)
    assert result.state == "needs_human"
    outcome = next(o for o in result.outcomes if o.key == "id:first_name")
    assert not outcome.ok and "no saved answer" in outcome.reason
    assert all(c[1] != "id:first_name" for c in browser.calls if c[0] == "fill")


def test_ap4_fill_only_from_preparing(world: World) -> None:
    with pytest.raises(ApplyError, match="preparing"):
        apply.fill(world.store, world.home, world.job_id, FakeBrowser())


def test_ap4_fill_needs_a_mapping(world: World) -> None:
    run_prepare(world)
    with pytest.raises(ApplyError, match="mapping"):
        apply.fill(world.store, world.home, world.job_id, FakeBrowser())


def test_ap4_missing_resume_stops_loudly(world: World) -> None:
    to_preparing(world)
    (world.home / "profile" / "resume.pdf").unlink()
    with pytest.raises(Exception, match="no resume"):
        apply.fill(world.store, world.home, world.job_id, FakeBrowser())


# ---------------------------------------------------------------- AP5: sending


def ready_job(w: World) -> list[FillOutcome]:
    to_preparing(w)
    result = apply.fill(w.store, w.home, w.job_id, FakeBrowser())
    assert result.state == "ready"
    return list(result.outcomes)


def test_ap5_review_user_submits_records_sending_before_verify(
    world: World, tmp_path: Path
) -> None:
    ready_job(world)
    browser = FakeBrowser(world.store, world.job_id)
    result = apply.send_review(world.store, world.job_id, browser, 60.0, tmp_path / "evidence")
    assert browser.state_at_verify == "sending"
    assert browser.send_record_at_verify is True
    assert result.sent and result.verdict == "submitted"
    assert world.store.state(world.job_id) == "submitted"
    assert "click" not in browser.names()  # in review mode WE never click
    assert browser.names() == ["wait", "verify", "evidence"]
    assert result.evidence is not None and Path(result.evidence).exists()
    assert (tmp_path / "evidence" / f"{world.job_id}-{result.send_id}.txt").exists()
    assert world.store.verified_review_sends("greenhouse") == 1


def test_ap5_review_timeout_records_nothing(world: World, tmp_path: Path) -> None:
    ready_job(world)
    browser = FakeBrowser(world.store, world.job_id, submitted=False)
    result = apply.send_review(world.store, world.job_id, browser, 1.0, tmp_path / "evidence")
    assert not result.sent and result.send_id is None and result.verdict is None
    assert world.store.state(world.job_id) == "ready"
    assert not world.store.has_send_record(world.job_id)
    assert browser.names() == ["wait"]
    assert "ready" in result.message


def test_ap5_evidence_folder_is_created_private(world: World, tmp_path: Path) -> None:
    ready_job(world)
    dest = tmp_path / "a" / "evidence"
    browser = FakeBrowser(world.store, world.job_id)
    apply.send_review(world.store, world.job_id, browser, 60.0, dest)
    assert dest.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("verdict", ["rejected", "unknown"])
def test_ap5_review_other_verdicts_are_recorded(world: World, tmp_path: Path, verdict: str) -> None:
    ready_job(world)
    browser = FakeBrowser(world.store, world.job_id, verdict=verdict)
    result = apply.send_review(world.store, world.job_id, browser, 60.0, tmp_path)
    assert result.verdict == verdict
    assert world.store.state(world.job_id) == verdict  # rejected is final in the state machine
    if verdict == "rejected":
        assert "did not accept" in result.message
        assert f"jobhunt job retry {world.job_id}" in result.message
        assert f"jobhunt apply prepare {world.job_id}" in result.message
        assert "Nothing was sent" not in result.message
    if verdict == "unknown":
        assert "job resolve" in result.message


def test_ap5_review_needs_a_ready_job(world: World, tmp_path: Path) -> None:
    browser = FakeBrowser(world.store, world.job_id)
    with pytest.raises(ApplyError, match="ready"):
        apply.send_review(world.store, world.job_id, browser, 1.0, tmp_path)
    assert browser.calls == []


def test_ap5_evidence_failure_still_records_the_verdict(world: World, tmp_path: Path) -> None:
    ready_job(world)
    browser = FakeBrowser(world.store, world.job_id, evidence_error=OSError("disk full"))
    with pytest.raises(OSError, match="disk full"):
        apply.send_review(world.store, world.job_id, browser, 60.0, tmp_path)
    assert world.store.state(world.job_id) == "submitted"  # the send is not left as 'sending'


def prove_platform(w: World) -> None:
    """Five verified review sends of other jobs on greenhouse, plus auto mode on."""
    w.clock.current = YESTERDAY
    for n in range(5):
        other_job = replace(
            make_job(),
            external_id=f"other{n}",
            url=f"https://boards.greenhouse.io/acme/jobs/9{n}",
            apply_url=f"https://boards.greenhouse.io/acme/jobs/9{n}",
        )
        w.store.upsert_jobs([other_job])
        other = next(
            j["id"] for j in w.store.list_jobs(limit=100) if j["external_id"] == f"other{n}"
        )
        for step in ("picked", "preparing", "ready"):
            w.store.transition(other, step)
        w.store.finish_send(w.store.start_send(other, "review"), "submitted", None)
    w.clock.current = T0
    w.store.set_setting("auto_mode", "on")


def test_ap5_auto_failing_gate_returns_checks_and_sends_nothing(
    world: World, tmp_path: Path
) -> None:
    outcomes = ready_job(world)  # auto mode is off, platform not proven
    live = world.store.latest_snapshot(world.job_id)
    assert live is not None
    gate_result = gate.evaluate(
        world.store, world.job_id, companies=[COMPANY], live=live, outcomes=outcomes, now=T0
    )
    browser = FakeBrowser(world.store, world.job_id)
    result = apply.send_auto(world.store, world.job_id, browser, gate_result, tmp_path)
    assert not result.sent
    assert len(result.checks) == 7
    assert browser.calls == []
    assert world.store.state(world.job_id) == "ready"
    assert not world.store.has_send_record(world.job_id)


def test_ap5_auto_passing_gate_sends_verifies_and_saves_evidence(
    world: World, tmp_path: Path
) -> None:
    prove_platform(world)
    outcomes = ready_job(world)
    live = world.store.latest_snapshot(world.job_id)
    assert live is not None
    gate_result = gate.evaluate(
        world.store,
        world.job_id,
        companies=[COMPANY],
        live=live,
        outcomes=outcomes,
        now=T0 + timedelta(hours=1),
    )
    assert gate_result.passed, gate_result.failed
    browser = FakeBrowser(world.store, world.job_id)
    result = apply.send_auto(world.store, world.job_id, browser, gate_result, tmp_path / "ev")
    assert browser.names() == ["click", "verify", "evidence"]
    assert browser.state_at_verify == "sending"
    assert result.sent and result.verdict == "submitted"
    assert world.store.state(world.job_id) == "submitted"
    assert result.evidence is not None and Path(result.evidence).exists()
    assert len(result.checks) == 7


# ---------------------------------------------------------------- AP6: real browser, end to end


def chrome_available() -> bool:
    return (
        Path("/Applications/Google Chrome.app").exists()
        or shutil.which("google-chrome") is not None
        or shutil.which("chromium") is not None
    )


@pytest.fixture(scope="module")
def forms_server():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FORMS_DIR))
    handler.log_message = lambda *args, **kwargs: None  # type: ignore[method-assign]
    server = socketserver.TCPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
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


@pytest.mark.browser
def test_ap6_end_to_end_on_the_practice_form(
    world: World, forms_server: str, tmp_path: Path
) -> None:
    browser_module = pytest.importorskip("jobhunt.browser", reason="browser.py has not landed yet")
    if not chrome_available():
        pytest.skip("Google Chrome is not installed")
    local_url = f"{forms_server}/greenhouse_like_nocaptcha.html"
    allowed = forms_server

    def guard(url: str) -> None:
        if not url.startswith(allowed + "/"):
            raise BlockedURL(f"not the practice server: {url}")

    def factory() -> LocalBrowser:
        real = browser_module.Browser(
            tmp_path / "chrome-profile",
            headless=True,
            extra_args=CHROME_OFFLINE_ARGS,
            nav_guard=guard,
        )
        return LocalBrowser(real, local_url)

    prove_platform(world)  # five verified review sends, auto mode on

    prepared = apply.prepare(world.store, world.home, COMPANY, world.job_id, OPEN, factory)
    assert prepared.state == "preparing", prepared.message
    keys = {f.key for f in prepared.fields}
    assert {"id:first_name", "id:question_101", "name:question_104"} <= keys

    answers = {
        "first_name": "Ada",
        "last_name": "Lovelace",
        "email": "ada@example.com",
        "phone": "555 0100",
        "needs_sponsorship": "no",
        "willing_to_relocate": "yes",
    }
    for key, value in answers.items():
        world.store.set_answer(key, value)
    mapping = {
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
    mapped = apply.apply_mapping(world.store, world.job_id, mapping)
    assert mapped.state == "needs_info"
    (question,) = world.store.pending_questions()
    world.store.accept_suggestion(question["id"])
    assert world.store.state(world.job_id) == "preparing"

    with factory() as browser:
        filled = apply.fill(world.store, world.home, world.job_id, browser)
        assert filled.state == "ready", (filled.message, filled.outcomes)
        assert filled.snapshot is not None and filled.snapshot.captcha == "none"
        gate_result = gate.evaluate(
            world.store,
            world.job_id,
            companies=[COMPANY],
            live=filled.snapshot,
            outcomes=list(filled.outcomes),
            now=T0 + timedelta(hours=1),
        )
        assert gate_result.passed, [(c.name, c.detail) for c in gate_result.failed]
        sent = apply.send_auto(
            world.store, world.job_id, browser, gate_result, tmp_path / "evidence"
        )

    assert sent.verdict == "submitted", sent.message
    assert world.store.state(world.job_id) == "submitted"
    assert sent.evidence is not None
    png = Path(sent.evidence)
    assert png.exists() and png.with_suffix(".txt").exists()


# ---------------------------------------------------------------- AP7: tailored resumes


def with_master(w: World) -> None:
    """Give the world a master resume (the job's own resume.pdf stays as the original)."""
    (w.home / "profile" / "resume.txt").write_text(RESUME_TEXT, encoding="utf-8")
    master.propose_master(w.home, copy.deepcopy(MASTER))
    master.accept_master(w.home, lambda: T0)


def test_ap7_a_pending_tailored_resume_stops_the_fill_before_the_browser_opens(
    world: World,
) -> None:
    to_preparing(world)
    with_master(world)
    master.save_variant(world.home, variant(world.job_id))
    browser = FakeBrowser()
    with pytest.raises(ApplyError, match="not approved"):
        apply.fill(world.store, world.home, world.job_id, browser)
    assert browser.calls == []
    assert world.store.state(world.job_id) == "preparing"


def test_ap7_an_approved_tailored_resume_is_the_file_that_is_uploaded(world: World) -> None:
    to_preparing(world)
    with_master(world)
    master.save_variant(world.home, variant(world.job_id))
    pdf = master.approve_variant(world.home, world.job_id, fake_render, lambda: T0)
    browser = FakeBrowser()
    result = apply.fill(world.store, world.home, world.job_id, browser)
    assert result.state == "ready"
    assert ("upload", "id:resume", pdf) in browser.calls
    notes = [h["note"] for h in world.store.history(world.job_id)]
    assert any("resume: Ada_Example_Resume.pdf" in n for n in notes)


def test_ap7_a_tailored_resume_for_another_job_changes_nothing(world: World) -> None:
    to_preparing(world)
    with_master(world)
    master.save_variant(world.home, variant(world.job_id + 100))
    browser = FakeBrowser()
    apply.fill(world.store, world.home, world.job_id, browser)
    assert ("upload", "id:resume", world.home / "profile" / "resume.pdf") in browser.calls


# ---- embed fallback for Greenhouse jobs that redirect to the employer's own site ---------------


class RedirectingBrowser(FakeBrowser):
    """Refuses the normal posting URL the way the real browser does when a redirect leaves."""

    def open(self, url: str) -> None:
        super().open(url)
        if "/embed/" not in url:
            raise BlockedURL(f"{url} redirected to a blocked URL: https://www.example.com/x")


def test_a20_embed_url_is_built_from_a_greenhouse_posting() -> None:
    from jobhunt.apply import greenhouse_embed_url

    url = "https://job-boards.greenhouse.io/brex/jobs/8980161002"
    assert greenhouse_embed_url(url) == (
        "https://job-boards.greenhouse.io/embed/job_app?for=brex&token=8980161002"
    )
    assert greenhouse_embed_url(url + "?gh_jid=1") == greenhouse_embed_url(url)
    assert greenhouse_embed_url("https://jobs.lever.co/palantir/abc") is None
    assert greenhouse_embed_url("https://evil.example.com/brex/jobs/1") is None


def test_a20_redirecting_greenhouse_job_falls_back_to_the_embed_form() -> None:
    from jobhunt.apply import open_form

    browser = RedirectingBrowser()
    job = {"id": 1, "apply_url": "https://job-boards.greenhouse.io/brex/jobs/55"}
    open_form(browser, job)
    opened = [c[1] for c in browser.calls if c[0] == "open"]
    assert opened == [
        "https://job-boards.greenhouse.io/brex/jobs/55",
        "https://job-boards.greenhouse.io/embed/job_app?for=brex&token=55",
    ]


def test_a20_a_normal_job_opens_once_and_other_platforms_still_fail() -> None:
    from jobhunt.apply import open_form

    plain = FakeBrowser()
    open_form(plain, {"id": 1, "apply_url": "https://job-boards.greenhouse.io/brex/jobs/55"})
    assert [c for c in plain.calls if c[0] == "open"] == [
        ("open", "https://job-boards.greenhouse.io/brex/jobs/55")
    ]
    with pytest.raises(BlockedURL):  # no embed form exists for Lever: the refusal stands
        open_form(RedirectingBrowser(), {"id": 2, "apply_url": "https://jobs.lever.co/x/abc"})
