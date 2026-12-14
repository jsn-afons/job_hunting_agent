"""Tests for gate.py. Spec IDs G1-G9 in docs/SPEC.md section 13."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from jobhunt import gate
from jobhunt.gate import Check, GateClosed, GateResult
from jobhunt.models import Company, FillOutcome, FormField, FormSnapshot, Job
from jobhunt.store import Store

T0 = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)
YESTERDAY = T0 - timedelta(days=1)
COMPANY = Company("Acme", "lever", "acme", "https://acme.example/careers")
CHECK_NAMES = (
    "auto_mode_on",
    "trusted_and_proven",
    "never_sent",
    "answers_complete",
    "no_human_check",
    "within_limits",
    "form_unchanged",
)


class Clock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def __call__(self) -> datetime:
        value = self.current
        self.current += timedelta(seconds=1)
        return value


def make_job(n: int) -> Job:
    return Job(
        source="lever",
        company="Acme",
        external_id=f"id{n}",
        title=f"Engineer {n}",
        location="Remote",
        url=f"https://jobs.lever.co/acme/job-{n}",
        apply_url=f"https://jobs.lever.co/acme/job-{n}/apply",
        posted_at="2026-10-19T15:17:24Z",
        description="Build things.",
        remote=True,
    )


def add_job(store: Store, n: int) -> int:
    store.upsert_jobs([make_job(n)])
    return next(j["id"] for j in store.list_jobs(limit=1000) if j["external_id"] == f"id{n}")


def walk_to_ready(store: Store, job_id: int) -> None:
    for step in ("picked", "preparing", "ready"):
        store.transition(job_id, step)


def old_send(store: Store, n: int, mode: str = "review") -> None:
    """A finished, submitted send of some other job (counts toward proof and the daily cap)."""
    other = add_job(store, n)
    walk_to_ready(store, other)
    store.finish_send(store.start_send(other, mode), "submitted", None)


FORM = FormSnapshot(
    url="https://jobs.lever.co/acme/job-1/apply",
    fields=(FormField("id:name", "text", "Name", True),),
    captcha="none",
    login_wall=False,
    code_prompt=False,
    submit_found=True,
    form_hash="hash-1",
)


MAPPING = {"fields": {"id:name": {"answer": "name"}, "id:x": {"skip": True}}}


@dataclass
class World:
    store: Store
    job_id: int
    clock: Clock
    live: FormSnapshot = FORM
    companies: list[Company] = field(default_factory=lambda: [COMPANY])
    outcomes: list[FillOutcome] = field(
        default_factory=lambda: [FillOutcome("id:name", True, "A", "A")]
    )
    now: datetime = T0 + timedelta(hours=1)

    def evaluate(self) -> GateResult:
        return gate.evaluate(
            self.store,
            self.job_id,
            companies=self.companies,
            live=self.live,
            outcomes=self.outcomes,
            now=self.now,
        )


def make_world(
    *, auto: str | None = "on", proven: int = 5, score: int | None = 4, sends_today: int = 0
) -> World:
    """A job for which all seven checks pass, unless the arguments say otherwise."""
    clock = Clock(YESTERDAY)
    store = Store(":memory:", now=clock)
    job_id = add_job(store, 1)
    if score is not None:
        store.save_scores([(job_id, score, "a fine reason for this score")])
    for n in range(proven):
        old_send(store, 100 + n)  # yesterday: proves the platform, not counted today
    clock.current = T0
    for n in range(sends_today):
        old_send(store, 200 + n, "auto")
    walk_to_ready(store, job_id)
    store.save_snapshot(job_id, FORM)
    store.save_mapping(job_id, MAPPING)
    if auto is not None:
        store.set_setting("auto_mode", auto)
    return World(store, job_id, clock)


@pytest.fixture
def world():
    w = make_world()
    yield w
    w.store.close()


def failing(result: GateResult) -> list[str]:
    return [c.name for c in result.checks if not c.ok]


def only_failure(result: GateResult, name: str, on_fail: str) -> Check:
    assert failing(result) == [name]
    assert not result.passed
    check = next(c for c in result.checks if c.name == name)
    assert check.on_fail == on_fail
    assert check.detail
    return check


# ---------------------------------------------------------------- G1-G7: each check alone


def test_g0_all_seven_pass_in_order(world: World) -> None:
    result = world.evaluate()
    assert tuple(c.name for c in result.checks) == CHECK_NAMES
    assert result.passed
    assert failing(result) == []


def test_g1_auto_mode_off_fails_alone(world: World) -> None:
    world.store.set_setting("auto_mode", "off")
    check = only_failure(world.evaluate(), "auto_mode_on", "review")
    assert "jobhunt auto on" in check.detail


def test_g1_auto_mode_never_set_fails() -> None:
    w = make_world(auto=None)
    only_failure(w.evaluate(), "auto_mode_on", "review")
    w.store.close()


def test_g2_company_not_in_trusted_list(world: World) -> None:
    world.companies = [Company("Other", "lever", "other", "https://other.example/careers")]
    only_failure(world.evaluate(), "trusted_and_proven", "review")


def test_g2_same_name_on_another_platform_is_not_trusted(world: World) -> None:
    world.companies = [Company("Acme", "greenhouse", "acme", "https://acme.example/careers")]
    only_failure(world.evaluate(), "trusted_and_proven", "review")


def test_g2_only_four_verified_review_sends() -> None:
    w = make_world(proven=4)
    w.store.set_setting("proven_required", "5")  # the setting turns the proof rule on
    check = only_failure(w.evaluate(), "trusted_and_proven", "review")
    assert "4 of 5" in check.detail
    w.store.close()


def test_g2_auto_sends_do_not_count_as_proof() -> None:
    clock = Clock(YESTERDAY)
    store = Store(":memory:", now=clock)
    job_id = add_job(store, 1)
    store.save_scores([(job_id, 4, "a fine reason for this score")])
    for n in range(5):
        old_send(store, 100 + n, "auto")
    walk_to_ready(store, job_id)
    store.save_snapshot(job_id, FORM)
    store.save_mapping(job_id, MAPPING)
    store.set_setting("auto_mode", "on")
    store.set_setting("proven_required", "5")
    w = World(store, job_id, clock)
    only_failure(w.evaluate(), "trusted_and_proven", "review")
    store.close()


def test_g3_already_has_a_send_record(world: World) -> None:
    world.store.finish_send(world.store.start_send(world.job_id, "auto"), "submitted", None)
    only_failure(world.evaluate(), "never_sent", "blocked")


def test_g4_pending_question_fails(world: World) -> None:
    world.store.add_pending_question(world.job_id, "id:why", "Why us?")
    check = only_failure(world.evaluate(), "answers_complete", "needs_info")
    assert "1 question" in check.detail


def test_g4_a_question_for_another_job_does_not_count(world: World) -> None:
    other = add_job(world.store, 2)
    world.store.add_pending_question(other, "id:why", "Why us?")
    assert world.evaluate().passed


def test_g4_a_failed_outcome_fails(world: World) -> None:
    world.outcomes = [FillOutcome("id:name", False, "A", "", "read-back differed")]
    check = only_failure(world.evaluate(), "answers_complete", "needs_info")
    assert "id:name" in check.detail


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ({"captcha": "visible"}, "captcha"),
        ({"captcha": "invisible"}, "checks for a person: review mode"),
        ({"login_wall": True}, "log in"),
        ({"code_prompt": True}, "verification code"),
    ],
)
def test_g5_human_check_fails(world: World, change: dict, words: str) -> None:
    world.live = replace(FORM, **change)
    check = only_failure(world.evaluate(), "no_human_check", "needs_human")
    assert words in check.detail


def test_g6_score_too_low() -> None:
    w = make_world(score=3)
    check = only_failure(w.evaluate(), "within_limits", "wait")
    assert "score 3" in check.detail
    w.store.close()


def test_g6_no_score_fails() -> None:
    w = make_world(score=None)
    check = only_failure(w.evaluate(), "within_limits", "wait")
    assert "no score" in check.detail
    w.store.close()


def test_g6_min_score_setting_is_used() -> None:
    w = make_world(score=3)
    w.store.set_setting("auto_min_score", "3")
    assert w.evaluate().passed
    w.store.close()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("auto_min_score", "high"),
        ("auto_min_score", "9"),
        ("daily_cap", "ten"),
        ("daily_cap", "-1"),
    ],
)
def test_g6_malformed_setting_uses_default_and_says_so(world: World, key: str, value: str) -> None:
    world.store.set_setting(key, value)
    result = world.evaluate()
    check = next(c for c in result.checks if c.name == "within_limits")
    assert check.ok  # score 4, nothing sent today: the defaults (4 and 10) allow it
    assert key in check.detail
    assert "safe default" in check.detail


def test_g6_malformed_min_score_does_not_lower_the_bar() -> None:
    w = make_world(score=3)
    w.store.set_setting("auto_min_score", "0")  # malformed: would let anything through
    check = only_failure(w.evaluate(), "within_limits", "wait")
    assert "auto_min_score" in check.detail
    w.store.close()


def test_g7_form_changed(world: World) -> None:
    world.live = replace(FORM, form_hash="hash-2")
    only_failure(world.evaluate(), "form_unchanged", "prepare_again")


def test_g7_no_saved_snapshot() -> None:
    clock = Clock(T0)
    store = Store(":memory:", now=clock)
    job_id = add_job(store, 1)
    store.save_scores([(job_id, 4, "a fine reason for this score")])
    for n in range(5):
        old_send(store, 100 + n)
    walk_to_ready(store, job_id)
    store.save_mapping(job_id, MAPPING)
    store.set_setting("auto_mode", "on")
    result = World(store, job_id, clock).evaluate()
    only_failure(result, "form_unchanged", "prepare_again")
    store.close()


def test_g7_every_failure_is_reported_at_once() -> None:
    w = make_world(auto="off", proven=0, score=1)
    w.store.set_setting("proven_required", "5")  # so that the proof rule fails too
    w.live = replace(FORM, captcha="visible", form_hash="other")
    w.outcomes = [FillOutcome("id:name", False, "A", "")]
    w.store.add_pending_question(w.job_id, "id:why", "Why?")
    w.store.finish_send(w.store.start_send(w.job_id, "auto"), "submitted", None)
    assert failing(w.evaluate()) == list(CHECK_NAMES)
    w.store.close()


# ---------------------------------------------------------------- G8: submit


class FakeBrowser:
    """Records calls. Its click checks that the store already says 'sending'."""

    def __init__(self, store: Store, job_id: int, click_error: Exception | None = None) -> None:
        self.store = store
        self.job_id = job_id
        self.click_error = click_error
        self.calls: list[str] = []
        self.state_at_click: str | None = None

    def _click_submit(self) -> None:
        self.calls.append("click")
        self.state_at_click = self.store.state(self.job_id)
        assert self.state_at_click == "sending"
        assert self.store.has_send_record(self.job_id)
        if self.click_error is not None:
            raise self.click_error


def test_g8_failing_result_raises_and_never_clicks(world: World) -> None:
    world.store.set_setting("auto_mode", "off")
    result = world.evaluate()
    browser = FakeBrowser(world.store, world.job_id)
    with pytest.raises(GateClosed, match="auto_mode_on"):
        gate.submit(browser, world.store, world.job_id, result)
    assert browser.calls == []
    assert world.store.state(world.job_id) == "ready"
    assert not world.store.has_send_record(world.job_id)


def test_g8_passing_result_records_sending_before_the_click(world: World) -> None:
    browser = FakeBrowser(world.store, world.job_id)
    send_id = gate.submit(browser, world.store, world.job_id, world.evaluate())
    assert browser.calls == ["click"]
    assert browser.state_at_click == "sending"
    assert world.store.state(world.job_id) == "sending"
    assert isinstance(send_id, int)


def test_g8_click_failure_keeps_the_sending_record(world: World) -> None:
    browser = FakeBrowser(world.store, world.job_id, click_error=RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        gate.submit(browser, world.store, world.job_id, world.evaluate())
    assert world.store.state(world.job_id) == "sending"  # never rolled back
    assert world.store.has_send_record(world.job_id)


def test_g8_result_for_another_job_is_refused(world: World) -> None:
    result = world.evaluate()
    other = add_job(world.store, 2)
    walk_to_ready(world.store, other)
    browser = FakeBrowser(world.store, other)
    with pytest.raises(GateClosed, match="not job"):
        gate.submit(browser, world.store, other, result)
    assert browser.calls == []


def test_g8_second_submit_cannot_click_again(world: World) -> None:
    result = world.evaluate()
    browser = FakeBrowser(world.store, world.job_id)
    gate.submit(browser, world.store, world.job_id, result)
    with pytest.raises(Exception, match="send record|sending"):
        gate.submit(browser, world.store, world.job_id, result)
    assert browser.calls == ["click"]


def test_g8_gate_result_cannot_be_forged() -> None:
    ok = tuple(Check(name, True, "fine", "review") for name in CHECK_NAMES)
    with pytest.raises(TypeError, match="evaluate"):
        GateResult(checks=ok, job_id=1)
    with pytest.raises(TypeError, match="evaluate"):
        GateResult(checks=ok, job_id=1, _token=object())


# ---------------------------------------------------------------- G9: daily cap


def test_g9_ten_sends_today_fails_check_six() -> None:
    w = make_world(sends_today=10)
    check = only_failure(w.evaluate(), "within_limits", "wait")
    assert "daily cap is 10" in check.detail
    w.store.close()


def test_g9_nine_sends_today_still_passes() -> None:
    w = make_world(sends_today=9)
    assert w.evaluate().passed
    w.store.close()


def test_g9_yesterdays_sends_do_not_count() -> None:
    w = make_world(proven=12)  # twelve sends, all yesterday
    assert w.store.sends_since(gate.start_of_today_utc(T0)) == 0
    assert w.evaluate().passed
    w.store.close()


def test_g9_cap_setting_is_used() -> None:
    w = make_world(sends_today=2)
    w.store.set_setting("daily_cap", "2")
    only_failure(w.evaluate(), "within_limits", "wait")
    w.store.close()


def test_g9_start_of_today_uses_utc_whatever_the_zone() -> None:
    ahead = datetime(
        2026, 11, 27, 1, 30, tzinfo=timezone(timedelta(hours=5))
    )  # 20:30 UTC on the 26th
    assert gate.start_of_today_utc(ahead) == "2026-11-26T00:00:00Z"


def test_g4_empty_outcomes_fail(world: World) -> None:
    world.outcomes = []
    check = only_failure(world.evaluate(), "answers_complete", "needs_info")
    assert "not filled in this session: id:name" in check.detail


def test_g4_partial_outcomes_fail(world: World) -> None:
    world.store.save_mapping(
        world.job_id, {"fields": {"id:name": {"answer": "n"}, "id:b": {"answer": "b"}}}
    )
    check = only_failure(world.evaluate(), "answers_complete", "needs_info")
    assert "id:b" in check.detail and "id:name" not in check.detail


def test_g4_no_mapping_fails() -> None:
    w = make_world()
    w.store.save_mapping(w.job_id, {"fields": {"id:x": {"skip": True}}})
    only_failure(w.evaluate(), "answers_complete", "needs_info")
    w.store.close()
    w2 = make_world()
    with w2.store._conn:
        w2.store._conn.execute("DELETE FROM field_mappings")
    only_failure(w2.evaluate(), "answers_complete", "needs_info")
    w2.store.close()


def test_g4_last_outcome_for_a_key_wins(world: World) -> None:
    world.outcomes = [
        FillOutcome("id:name", False, "A", ""),
        FillOutcome("id:name", True, "A", "A"),
    ]
    assert world.evaluate().passed
    world.outcomes.reverse()
    only_failure(world.evaluate(), "answers_complete", "needs_info")


def test_g2_no_proof_is_needed_by_default() -> None:
    w = make_world(proven=0)
    assert w.evaluate().passed
    w.store.close()


def test_g2_a_malformed_proof_setting_falls_back_to_the_default() -> None:
    w = make_world(proven=0)
    w.store.set_setting("proven_required", "lots")
    result = w.evaluate()
    assert result.passed
    assert "not valid" in next(c for c in result.checks if c.name == "trusted_and_proven").detail
    w.store.close()


def test_g2_a_scam_posting_is_blocked_even_when_everything_else_passes() -> None:
    w = make_world()
    w.store._conn.execute(
        "UPDATE jobs SET description = ? WHERE id = ?",
        ("You will need to pay a training fee before you start.", w.job_id),
    )
    check = only_failure(w.evaluate(), "trusted_and_proven", "blocked")
    assert "scam" in check.detail
    w.store.close()


def test_g10_approval_replaces_only_the_auto_mode_switch() -> None:
    w = make_world(auto="off")
    assert [c.name for c in w.evaluate().failed] == ["auto_mode_on"]  # off: refused
    result = gate.evaluate(
        w.store,
        w.job_id,
        companies=w.companies,
        live=w.live,
        outcomes=w.outcomes,
        now=w.now,
        approved=True,
    )
    assert result.passed
    w.store.close()


def test_g10_an_approved_application_is_still_refused_for_a_captcha_a_scam_or_a_repeat() -> None:
    w = make_world(auto="off")
    w.live = replace(FORM, captcha="invisible")
    result = gate.evaluate(
        w.store,
        w.job_id,
        companies=w.companies,
        live=w.live,
        outcomes=w.outcomes,
        now=w.now,
        approved=True,
    )
    assert [c.name for c in result.failed] == ["no_human_check"]
    w.store.close()
