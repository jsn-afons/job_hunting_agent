"""Tests for the SQLite store and state machine. Spec IDs S1-S21 in docs/SPEC.md."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections import deque
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import get_args

import pytest

from jobhunt.hosts import BlockedURL
from jobhunt.models import FormField, FormSnapshot, Job, State
from jobhunt.store import (
    MIGRATIONS,
    TRANSITIONS,
    IllegalTransition,
    SchemaVersionError,
    SensitiveAnswer,
    Store,
    UnknownJob,
    UpsertResult,
    _check_not_sensitive,
    utcnow,
)

ALL_STATES: tuple[str, ...] = get_args(State)
ALLOWED_PAIRS = [(a, b) for a in ALL_STATES for b in sorted(TRANSITIONS[a])]
DISALLOWED_PAIRS = [(a, b) for a in ALL_STATES for b in ALL_STATES if b not in TRANSITIONS[a]]
T0 = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)


class Clock:
    """Fake clock: each call returns the current time, then advances one second."""

    def __init__(self, start: datetime = T0) -> None:
        self.current = start

    def __call__(self) -> datetime:
        value = self.current
        self.current += timedelta(seconds=1)
        return value


def make_job(n: int = 1, **overrides: object) -> Job:
    base = Job(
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
    return replace(base, **overrides)  # type: ignore[arg-type]


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(clock: Clock) -> Store:
    with Store(":memory:", now=clock) as s:
        yield s


def add_job(store: Store, n: int = 1, **overrides: object) -> int:
    store.upsert_jobs([make_job(n, **overrides)])
    return _id_of(store, n)


def _id_of(store: Store, n: int) -> int:
    matches = [j for j in store.list_jobs(limit=1000) if j["external_id"] == f"id{n}"]
    return matches[0]["id"]


def path_to(target: str) -> list[str]:
    """Shortest list of states from 'found' to target, walking only TRANSITIONS edges."""
    queue: deque[list[str]] = deque([["found"]])
    seen = {"found"}
    while queue:
        path = queue.popleft()
        if path[-1] == target:
            return path[1:]
        for nxt in sorted(TRANSITIONS[path[-1]]):
            if nxt not in seen:
                seen.add(nxt)
                queue.append([*path, nxt])
    raise AssertionError(f"{target} is unreachable from found")


def put_in_state(store: Store, job_id: int, target: str) -> None:
    for step in path_to(target):
        store.transition(job_id, step)
    assert store.state(job_id) == target


# ---------------------------------------------------------------- S1-S5: jobs


def test_s1_new_jobs_insert_as_found_with_history(store: Store) -> None:
    result = store.upsert_jobs([make_job(1), make_job(2, remote=None)])
    assert result == UpsertResult(new=2, updated=0, duplicates=0)
    jobs = store.list_jobs()
    assert len(jobs) == 2
    for job in jobs:
        assert job["state"] == "found"
        rows = store.history(job["id"])
        assert len(rows) == 1
        assert rows[0]["from_state"] is None
        assert rows[0]["to_state"] == "found"


def test_s2_upsert_again_updates_and_keeps_first_seen(store: Store, clock: Clock) -> None:
    store.upsert_jobs([make_job(1), make_job(2)])
    before = {j["external_id"]: j for j in store.list_jobs()}
    result = store.upsert_jobs([make_job(1, title="Senior Engineer 1"), make_job(2)])
    assert result == UpsertResult(new=0, updated=2, duplicates=0)
    after = {j["external_id"]: j for j in store.list_jobs()}
    assert after["id1"]["title"] == "Senior Engineer 1"
    for ext_id in ("id1", "id2"):
        assert after[ext_id]["first_seen"] == before[ext_id]["first_seen"]
        assert after[ext_id]["last_seen"] > before[ext_id]["last_seen"]
        assert len(store.history(after[ext_id]["id"])) == 1  # no extra history rows


def test_s3_same_url_under_other_external_id_is_duplicate(store: Store) -> None:
    store.upsert_jobs([make_job(1)])
    same_posting = make_job(2, url=make_job(1).url, apply_url=make_job(1).apply_url)
    result = store.upsert_jobs([same_posting])
    assert result == UpsertResult(new=0, updated=0, duplicates=1)
    assert len(store.list_jobs()) == 1


def test_s4_same_job_twice_in_one_batch_is_stored_once(store: Store) -> None:
    result = store.upsert_jobs([make_job(1), make_job(1)])
    assert result == UpsertResult(new=1, updated=0, duplicates=0)
    assert len(store.list_jobs()) == 1
    assert len(store.history()) == 1


@pytest.mark.parametrize("field", ["url", "apply_url"])
def test_s5_blocked_url_stores_nothing_from_the_batch(store: Store, field: str) -> None:
    bad = make_job(2, **{field: "https://evil.example.com/jobs/2"})
    with pytest.raises(BlockedURL):
        store.upsert_jobs([make_job(1), bad, make_job(3)])
    assert store.list_jobs() == []
    assert store.history() == []


# ---------------------------------------------------------------- S6-S8: state machine


def test_extra_table_covers_exactly_the_known_states() -> None:
    assert set(TRANSITIONS) == set(ALL_STATES)
    for targets in TRANSITIONS.values():
        assert targets <= set(ALL_STATES)


@pytest.mark.parametrize(("src", "dst"), ALLOWED_PAIRS)
def test_s6_every_allowed_transition_succeeds(store: Store, src: str, dst: str) -> None:
    job_id = add_job(store)
    put_in_state(store, job_id, src)
    rows_before = len(store.history(job_id))
    store.transition(job_id, dst, note="because")
    assert store.state(job_id) == dst
    latest = store.history(job_id)[0]
    assert (latest["from_state"], latest["to_state"], latest["note"]) == (src, dst, "because")
    assert len(store.history(job_id)) == rows_before + 1


@pytest.mark.parametrize(("src", "dst"), DISALLOWED_PAIRS)
def test_s7_every_disallowed_pair_fails_and_changes_nothing(
    store: Store, src: str, dst: str
) -> None:
    job_id = add_job(store)
    put_in_state(store, job_id, src)
    history_before = store.history(job_id)
    with pytest.raises(IllegalTransition) as excinfo:
        store.transition(job_id, dst)
    assert src in str(excinfo.value)
    assert dst in str(excinfo.value)
    assert store.state(job_id) == src
    assert store.history(job_id) == history_before


@pytest.mark.parametrize("src", [s for s in ALL_STATES if s != "ready"])
def test_s8_nothing_but_ready_can_reach_sending(store: Store, src: str) -> None:
    assert "sending" not in TRANSITIONS[src]
    job_id = add_job(store)
    put_in_state(store, job_id, src)
    with pytest.raises(IllegalTransition):
        store.transition(job_id, "sending")
    assert store.state(job_id) == src


def test_s8_sending_can_never_go_back_to_ready(store: Store) -> None:
    job_id = add_job(store)
    put_in_state(store, job_id, "sending")
    for target in ALL_STATES:
        if target in {"submitted", "rejected", "unknown"}:
            continue
        with pytest.raises(IllegalTransition):
            store.transition(job_id, target)
    assert store.state(job_id) == "sending"


def test_s8_after_sending_only_a_rejected_verdict_leads_back() -> None:
    # Lead: the only road from a send back to an earlier state is via "rejected" (the site
    # refused it, so nothing went through). submitted is final; sending only ends in a verdict.
    assert TRANSITIONS["submitted"] == frozenset()
    assert TRANSITIONS["sending"] == frozenset({"submitted", "rejected", "unknown"})
    assert TRANSITIONS["unknown"] == frozenset({"submitted", "rejected"})
    assert TRANSITIONS["rejected"] == frozenset({"preparing"})


def test_extra_unknown_state_name_is_illegal(store: Store) -> None:
    job_id = add_job(store)
    with pytest.raises(IllegalTransition, match="nonsense"):
        store.transition(job_id, "nonsense")
    assert store.state(job_id) == "found"
    assert len(store.history(job_id)) == 1


def test_extra_unknown_job_raises(store: Store) -> None:
    with pytest.raises(UnknownJob):
        store.state(99)
    with pytest.raises(UnknownJob):
        store.get_job(99)
    with pytest.raises(UnknownJob):
        store.transition(99, "closed")
    with pytest.raises(UnknownJob):
        store.add_pending_question(99, "Label", "Question?")


# ---------------------------------------------------------------- S9: close_missing


def test_s9_close_missing_only_closes_unseen_open_jobs(store: Store) -> None:
    ids = {n: add_job(store, n) for n in range(1, 9)}
    other_company = add_job(store, 9, company="Other", url="https://jobs.lever.co/other/job-9")
    put_in_state(store, ids[2], "picked")
    put_in_state(store, ids[3], "ready")
    put_in_state(store, ids[4], "submitted")
    put_in_state(store, ids[5], "sending")
    put_in_state(store, ids[6], "unknown")
    put_in_state(store, ids[7], "rejected")
    # ids[1] found, ids[2] picked, ids[3] ready: open and unseen. ids[8] is seen.
    closed = store.close_missing("lever", "Acme", {"id8"})
    assert closed == 3
    for n in (1, 2, 3):
        assert store.state(ids[n]) == "closed"
        assert store.history(ids[n])[0]["note"] == "no longer on the board"
    assert store.state(ids[4]) == "submitted"
    assert store.state(ids[5]) == "sending"
    assert store.state(ids[6]) == "unknown"
    assert store.state(ids[7]) == "rejected"
    assert store.state(ids[8]) == "found"
    assert store.state(other_company) == "found"  # other company untouched
    assert store.close_missing("lever", "Acme", {"id8"}) == 0  # closed ones are not re-closed


def test_extra_update_with_colliding_url_key_keeps_old_key(store: Store) -> None:
    store.upsert_jobs([make_job(1), make_job(2)])
    before = {j["external_id"]: j for j in store.list_jobs()}
    a_with_b_url = make_job(
        1, title="New title", url=make_job(2).url, apply_url=make_job(2).apply_url
    )
    result = store.upsert_jobs([a_with_b_url])
    assert result == UpsertResult(new=0, updated=1, duplicates=0)
    after = {j["external_id"]: j for j in store.list_jobs()}
    assert set(after) == {"id1", "id2"}
    assert after["id1"]["title"] == "New title"
    assert after["id1"]["url_key"] == before["id1"]["url_key"]
    assert after["id2"]["url_key"] == before["id2"]["url_key"]


def test_extra_count_open_ignores_closed(store: Store) -> None:
    a, _ = add_job(store, 1), add_job(store, 2)
    assert store.count_open("lever", "Acme") == 2
    store.transition(a, "closed")
    assert store.count_open("lever", "Acme") == 1
    assert store.count_open("lever", "Nobody") == 0
    assert store.count_open("ashby", "Acme") == 0


def test_extra_list_jobs_filters_order_and_remote_types(store: Store, clock: Clock) -> None:
    store.upsert_jobs([make_job(1, remote=True)])
    store.upsert_jobs([make_job(2, remote=False, company="Other")])
    store.upsert_jobs([make_job(3, remote=None)])
    jobs = store.list_jobs()
    assert [j["external_id"] for j in jobs] == ["id3", "id2", "id1"]  # newest first_seen first
    by_id = {j["external_id"]: j for j in jobs}
    assert by_id["id1"]["remote"] is True
    assert by_id["id2"]["remote"] is False
    assert by_id["id3"]["remote"] is None
    assert [j["external_id"] for j in store.list_jobs(company="Other")] == ["id2"]
    store.transition(by_id["id1"]["id"], "picked")
    assert [j["external_id"] for j in store.list_jobs(state="picked")] == ["id1"]
    assert len(store.list_jobs(limit=2)) == 2
    assert store.get_job(by_id["id1"]["id"])["state"] == "picked"


# ---------------------------------------------------------------- S10-S11: answers


def test_s10_job_beats_company_beats_global(store: Store) -> None:
    job_id = add_job(store)
    store.set_answer("salary", "global value")
    assert store.get_answer("salary", company="Acme", job_id=job_id) == "global value"
    store.set_answer("salary", "company value", scope="company", scope_id="Acme")
    assert store.get_answer("salary", company="Acme", job_id=job_id) == "company value"
    store.set_answer("salary", "job value", scope="job", scope_id=str(job_id))
    assert store.get_answer("salary", company="Acme", job_id=job_id) == "job value"
    assert store.get_answer("salary", company="Acme") == "company value"
    assert store.get_answer("salary") == "global value"
    assert store.get_answer("never_set", company="Acme", job_id=job_id) is None


def test_s10_keys_are_normalised(store: Store) -> None:
    store.set_answer(" Notice  Period ", "2 weeks")
    assert store.get_answer("notice_period") == "2 weeks"
    assert store.get_answer("NOTICE   period") == "2 weeks"
    assert [a["key"] for a in store.list_answers()] == ["notice_period"]
    store.set_answer("notice_period", "1 month")  # overwrite, not duplicate
    assert len(store.list_answers()) == 1
    assert store.get_answer("notice_period") == "1 month"


REFUSED = [
    ("password", "anything"),
    ("atm_pin", "yes"),
    ("My PIN", "x"),
    ("cvv", "1"),
    ("cvc", "1"),
    ("passcode", "x"),
    ("passwd", "x"),
    ("ssn", "123456789"),
    ("bank_account", "00123456"),
    ("passport_number", "X1234567"),
    ("drivers_license", "D1234567"),
    ("iban", "GB82 WEST 1234 5698 7654 32"),
    ("notes", "123-45-6789"),
    ("notes", " 123456789 "),
    ("notes", "4111 1111 1111 1111"),
    ("notes", "4111-1111-1111-1111"),
    ("notes", "378282246310005"),
]
ACCEPTED = [
    ("has_drivers_license", "yes"),
    ("valid_passport", "yes"),
    ("filed_bankruptcy", "no"),
    ("shipping_address", "12 Main St"),
    ("opinion_on_remote", "positive"),
    ("phone", "617-555-0123"),
    ("salary_expectation", "120000"),
    ("pinterest_url", "x.com/p"),
    ("spinning", "yes"),
    ("bank_name", "Chase"),
    ("notice_period", "2 weeks"),
]


@pytest.mark.parametrize(("key", "value"), REFUSED)
def test_s11_sensitive_answers_are_refused_and_not_echoed(
    store: Store, key: str, value: str
) -> None:
    with pytest.raises(SensitiveAnswer, match="type that field yourself") as excinfo:
        store.set_answer(key, value)
    assert value.strip() not in str(excinfo.value)
    assert store.list_answers() == []


@pytest.mark.parametrize(("key", "value"), ACCEPTED)
def test_s11_safe_answers_are_accepted(store: Store, key: str, value: str) -> None:
    store.set_answer(key, value)
    assert store.get_answer(key) == value


def test_extra_check_not_sensitive_directly() -> None:
    _check_not_sensitive("shipping_address", "1 Main St")
    with pytest.raises(SensitiveAnswer):
        _check_not_sensitive("pin", "x")
    with pytest.raises(SensitiveAnswer):
        _check_not_sensitive("anything", "123-45-6789")
    with pytest.raises(SensitiveAnswer):
        _check_not_sensitive("ssn", "1234")
    _check_not_sensitive("ssn", "123")  # fewer than 4 digits: not number-like
    assert issubclass(SensitiveAnswer, ValueError)


def test_extra_bad_scope_and_empty_key_raise(store: Store) -> None:
    with pytest.raises(ValueError, match="scope"):
        store.set_answer("x", "y", scope="planet", scope_id="1")
    with pytest.raises(ValueError, match="scope_id"):
        store.set_answer("x", "y", scope="company")
    with pytest.raises(ValueError, match="scope_id"):
        store.set_answer("x", "y", scope="global", scope_id="oops")
    with pytest.raises(ValueError, match="empty"):
        store.set_answer("   ", "y")
    with pytest.raises(ValueError, match="empty"):
        store.get_answer("")
    assert store.list_answers() == []


# ---------------------------------------------------------------- S12-S13: pending questions


def needs_info_job(store: Store, n: int = 1) -> int:
    job_id = add_job(store, n)
    put_in_state(store, job_id, "needs_info")
    return job_id


def test_s12_pending_add_is_idempotent_and_listed_with_job_info(store: Store) -> None:
    job_id = needs_info_job(store)
    first = store.add_pending_question(job_id, "Notice period", "How long is your notice?")
    again = store.add_pending_question(job_id, "Notice period", "different text")
    assert first == again
    pending = store.pending_questions()
    assert len(pending) == 1
    assert pending[0]["id"] == first
    assert pending[0]["title"] == "Engineer 1"
    assert pending[0]["company"] == "Acme"
    assert pending[0]["field_label"] == "Notice period"


def test_s12_pending_oldest_first(store: Store) -> None:
    job_id = needs_info_job(store)
    q1 = store.add_pending_question(job_id, "A", "a?")
    q2 = store.add_pending_question(job_id, "B", "b?")
    assert [q["id"] for q in store.pending_questions()] == [q1, q2]


def test_s12_last_answer_moves_needs_info_to_preparing(store: Store) -> None:
    job_id = needs_info_job(store)
    qid = store.add_pending_question(job_id, "Notice period", "How long?")
    store.answer_question(qid, "2 weeks", key=" Notice Period ", scope="company")
    assert store.get_answer("notice_period", company="Acme") == "2 weeks"
    assert store.pending_questions() == []
    assert store.state(job_id) == "preparing"
    assert store.history(job_id)[0]["to_state"] == "preparing"


def test_s12_two_questions_answering_one_keeps_needs_info(store: Store) -> None:
    job_id = needs_info_job(store)
    q1 = store.add_pending_question(job_id, "A", "a?")
    q2 = store.add_pending_question(job_id, "B", "b?")
    store.answer_question(q1, "one", key="a")
    assert store.state(job_id) == "needs_info"
    assert [q["id"] for q in store.pending_questions()] == [q2]
    store.answer_question(q2, "two", key="b", scope="job")
    assert store.state(job_id) == "preparing"
    assert store.get_answer("b", job_id=job_id) == "two"
    assert store.get_answer("a") == "one"


def test_extra_answer_does_not_transition_job_not_in_needs_info(store: Store) -> None:
    job_id = add_job(store)
    put_in_state(store, job_id, "needs_human")
    qid = store.add_pending_question(job_id, "A", "a?")
    store.answer_question(qid, "one", key="a")
    assert store.state(job_id) == "needs_human"


def test_s13_answering_an_answered_question_raises(store: Store) -> None:
    job_id = needs_info_job(store)
    qid = store.add_pending_question(job_id, "A", "a?")
    store.answer_question(qid, "one", key="a")
    with pytest.raises(ValueError, match="already answered"):
        store.answer_question(qid, "two", key="a")
    assert store.get_answer("a") == "one"


@pytest.mark.parametrize(
    ("key", "value"), [("password", "whatever"), ("ssn", "123456789"), ("favourite", "123-45-6789")]
)
def test_s13_sensitive_answer_raises_and_leaves_question_pending(
    store: Store, key: str, value: str
) -> None:
    job_id = needs_info_job(store)
    qid = store.add_pending_question(job_id, "A", "a?")
    history_before = store.history(job_id)
    with pytest.raises(SensitiveAnswer):
        store.answer_question(qid, value, key=key)
    assert [q["id"] for q in store.pending_questions()] == [qid]
    assert store.list_answers() == []
    assert store.state(job_id) == "needs_info"
    assert store.history(job_id) == history_before


def test_extra_answer_question_unknown_id_and_bad_scope(store: Store) -> None:
    with pytest.raises(ValueError, match="unknown question"):
        store.answer_question(42, "b", key="a")
    job_id = needs_info_job(store)
    qid = store.add_pending_question(job_id, "A", "a?")
    with pytest.raises(ValueError, match="scope"):
        store.answer_question(qid, "b", key="a", scope="planet")
    assert [q["id"] for q in store.pending_questions()] == [qid]


def test_extra_add_pending_after_answered_returns_same_id(store: Store) -> None:
    job_id = needs_info_job(store)
    qid = store.add_pending_question(job_id, "A", "a?")
    store.answer_question(qid, "one", key="a")
    assert store.add_pending_question(job_id, "A", "a?") == qid
    assert store.pending_questions() == []


# ---------------------------------------------------------------- S14: files and schema


def test_s14_file_database_permissions_reopen_and_schema_version(tmp_path: Path) -> None:
    old_umask = os.umask(0o000)  # a permissive umask must not weaken our modes
    try:
        folder = tmp_path / "data"
        db_path = folder / "jobhunt.db"
        with Store(db_path) as s:
            s.upsert_jobs([make_job(1)])
            s.set_answer("notice_period", "2 weeks")
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)

    with Store(db_path) as s:  # reopening works and data is still there
        assert len(s.list_jobs()) == 1
        assert s.get_answer("notice_period") == "2 weeks"

    raw = sqlite3.connect(str(db_path))
    raw.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")
    raw.commit()
    raw.close()
    with pytest.raises(SchemaVersionError, match="'4'"):
        Store(db_path)


def test_extra_existing_file_is_tightened_but_existing_folder_is_left_alone(
    tmp_path: Path,
) -> None:
    tmp_path.chmod(0o755)
    db_path = tmp_path / "jobhunt.db"
    db_path.touch()
    db_path.chmod(0o644)
    Store(db_path).close()
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o755


def test_extra_foreign_keys_on_and_wal_for_files(tmp_path: Path) -> None:
    with Store(tmp_path / "x.db") as s:
        assert s._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert s._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    with Store(":memory:") as s:
        assert s._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_extra_failed_open_does_not_leave_connection_usable_state(tmp_path: Path) -> None:
    db_path = tmp_path / "bad.db"
    Store(db_path).close()
    raw = sqlite3.connect(str(db_path))
    raw.execute("DELETE FROM meta")
    raw.commit()
    raw.close()
    with pytest.raises(SchemaVersionError, match="None"):
        Store(db_path)


# ---------------------------------------------------------------- S15: injected clock


def test_s15_history_times_come_from_the_injected_clock() -> None:
    moments = iter([T0, T0 + timedelta(hours=1), T0 + timedelta(days=2, seconds=5)])
    with Store(":memory:", now=lambda: next(moments)) as s:
        s.upsert_jobs([make_job(1)])  # T0
        job_id = s.list_jobs()[0]["id"]
        s.transition(job_id, "picked", note="manual")  # T0 + 1h
        s.transition(job_id, "closed")  # T0 + 2d 5s
        times = [row["at"] for row in reversed(s.history(job_id))]
    assert times == ["2026-11-26T12:00:00Z", "2026-11-26T13:00:00Z", "2026-11-28T12:00:05Z"]


def test_s15_clock_is_converted_to_utc_and_must_be_aware() -> None:
    plus_two = datetime(2026, 1, 1, 14, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    with Store(":memory:", now=lambda: plus_two) as s:
        s.upsert_jobs([make_job(1)])
        assert s.history()[0]["at"] == "2026-01-01T12:00:00Z"
    with Store(":memory:", now=lambda: datetime(2026, 1, 1)) as s:  # naive
        with pytest.raises(ValueError, match="timezone-aware"):
            s.upsert_jobs([make_job(1)])
        assert s.list_jobs() == []


def test_extra_default_clock_is_utc_aware() -> None:
    assert utcnow().tzinfo is not None
    assert utcnow().utcoffset() == timedelta(0)


def test_extra_every_write_has_a_history_row_and_failed_write_rolls_back(store: Store) -> None:
    job_id = add_job(store)
    store.transition(job_id, "picked")
    store.transition(job_id, "preparing")
    assert [(h["from_state"], h["to_state"]) for h in reversed(store.history(job_id))] == [
        (None, "found"),
        ("found", "picked"),
        ("picked", "preparing"),
    ]
    assert len(store.history(job_id, limit=2)) == 2
    assert len(store.history(limit=1)) == 1
    # the store is still usable (no dangling open transaction) after a failure
    with pytest.raises(IllegalTransition):
        store.transition(job_id, "sending")
    store.transition(job_id, "ready")
    assert store.state(job_id) == "ready"


# ---------------------------------------------------------------- S16: migration

# The v1 schema, copied here on purpose: this test must stay valid when store.py changes.
V1_STATEMENTS = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE jobs (
        id INTEGER PRIMARY KEY, source TEXT NOT NULL, company TEXT NOT NULL,
        external_id TEXT NOT NULL, title TEXT NOT NULL, location TEXT NOT NULL,
        url TEXT NOT NULL, url_key TEXT NOT NULL UNIQUE, apply_url TEXT NOT NULL,
        posted_at TEXT, description TEXT NOT NULL, remote INTEGER,
        first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, UNIQUE (source, external_id)
    )""",
    """CREATE TABLE applications (
        job_id INTEGER PRIMARY KEY REFERENCES jobs(id), state TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE history (
        id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id),
        from_state TEXT, to_state TEXT NOT NULL, at TEXT NOT NULL, note TEXT NOT NULL
    )""",
    """CREATE TABLE answers (
        key TEXT NOT NULL, scope TEXT NOT NULL, scope_id TEXT NOT NULL, value TEXT NOT NULL,
        updated_at TEXT NOT NULL, PRIMARY KEY (key, scope, scope_id)
    )""",
    """CREATE TABLE pending_questions (
        id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id),
        field_label TEXT NOT NULL, question TEXT NOT NULL, created_at TEXT NOT NULL,
        answered_at TEXT, answer_key TEXT, UNIQUE (job_id, field_label)
    )""",
    "CREATE INDEX idx_history_job ON history (job_id)",
    "CREATE INDEX idx_jobs_source_company ON jobs (source, company)",
)
V2_TABLES = {"scores", "form_snapshots", "field_mappings", "settings", "send_log"}


def make_v1_file(path: Path) -> None:
    raw = sqlite3.connect(str(path))
    for statement in V1_STATEMENTS:
        raw.execute(statement)
    raw.execute("INSERT INTO meta VALUES ('schema_version', '1')")
    raw.execute(
        "INSERT INTO jobs VALUES (1, 'lever', 'Acme', 'id1', 'Old job', 'Remote', "
        "'https://jobs.lever.co/acme/job-1', 'jobs.lever.co/acme/job-1', "
        "'https://jobs.lever.co/acme/job-1/apply', NULL, 'Build.', 1, "
        "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    raw.execute("INSERT INTO applications VALUES (1, 'needs_info', '2026-01-02T00:00:00Z')")
    raw.execute("INSERT INTO history VALUES (1, 1, NULL, 'found', '2026-01-01T00:00:00Z', 'new')")
    raw.execute("INSERT INTO answers VALUES ('notice_period', 'global', '', '2 weeks', 'x')")
    raw.execute(
        "INSERT INTO pending_questions VALUES (1, 1, 'Visa', 'Need a visa?', "
        "'2026-01-02T00:00:00Z', NULL, NULL)"
    )
    raw.commit()
    raw.close()


def test_s16_v1_file_migrates_to_the_current_schema_and_keeps_its_data(tmp_path: Path) -> None:
    db_path = tmp_path / "v1.db"
    make_v1_file(db_path)
    with Store(db_path) as s:
        assert s.get_job(1)["title"] == "Old job"
        assert s.state(1) == "needs_info"
        assert len(s.history(1)) == 1
        assert s.get_answer("notice_period") == "2 weeks"
        pending = s.pending_questions()
        assert len(pending) == 1
        assert pending[0]["scope_hint"] == "global"  # column default for the old row
        assert pending[0]["answer_key_hint"] is None
        assert pending[0]["suggestion"] is None
        # the new tables work on the migrated file
        s.set_setting("auto_mode", "off")
        assert s.get_setting("auto_mode") == "off"
        assert s.has_send_record(1) is False
    raw = sqlite3.connect(str(db_path))
    version = raw.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    raw.close()
    assert version == "3"  # migrated all the way: 1 -> 2 -> 3
    assert tables >= V2_TABLES | {"job_facts"}
    with Store(db_path):  # opening the migrated file again is a no-op
        pass


def test_s16_new_database_and_migrated_database_have_the_same_tables(tmp_path: Path) -> None:
    make_v1_file(tmp_path / "old.db")
    Store(tmp_path / "old.db").close()
    Store(tmp_path / "new.db").close()

    def shape(name: str) -> set[tuple[str, str]]:
        raw = sqlite3.connect(str(tmp_path / name))
        tables = [r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        found = {(t, c[1]) for t in tables for c in raw.execute(f"PRAGMA table_info({t})")}
        raw.close()
        return found

    assert shape("old.db") == shape("new.db")


def test_s16_a_newer_version_and_a_missing_version_raise(tmp_path: Path) -> None:
    db_path = tmp_path / "future.db"
    Store(db_path).close()
    raw = sqlite3.connect(str(db_path))
    raw.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")
    raw.commit()
    raw.close()
    with pytest.raises(SchemaVersionError, match="'4'"):
        Store(db_path)
    raw = sqlite3.connect(str(db_path))
    raw.execute("UPDATE meta SET value = 'banana' WHERE key = 'schema_version'")
    raw.commit()
    raw.close()
    with pytest.raises(SchemaVersionError, match="banana"):
        Store(db_path)


def test_s16_failed_migration_rolls_back_and_leaves_a_v1_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "v1.db"
    make_v1_file(db_path)
    broken = {1: (*MIGRATIONS[1][:2], "THIS IS NOT SQL")}
    monkeypatch.setattr("jobhunt.store.MIGRATIONS", broken)
    with pytest.raises(sqlite3.OperationalError):
        Store(db_path)
    raw = sqlite3.connect(str(db_path))
    version = raw.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    raw.close()
    assert version == "1"
    assert not (V2_TABLES & tables)


# ---------------------------------------------------------------- S17: scores


def test_s17_save_scores_moves_found_to_scored_with_history(store: Store) -> None:
    a, b = add_job(store, 1), add_job(store, 2)
    assert store.get_score(a) is None
    assert store.save_scores([(a, 4, "good fit"), (b, 2, "meh")]) == 2
    assert store.state(a) == store.state(b) == "scored"
    score = store.get_score(a)
    assert score is not None
    assert (score["score"], score["reason"]) == (4, "good fit")
    assert score["at"].endswith("Z")
    latest = store.history(a)[0]
    assert (latest["from_state"], latest["to_state"], latest["note"]) == (
        "found",
        "scored",
        "score 4",
    )


def test_s17_rescoring_replaces_the_score(store: Store) -> None:
    a = add_job(store)
    store.save_scores([(a, 2, "first")])
    store.save_scores([(a, 5, "second")])
    score = store.get_score(a)
    assert score is not None
    assert (score["score"], score["reason"]) == (5, "second")
    assert [h["to_state"] for h in reversed(store.history(a))] == ["found", "scored", "scored"]
    assert store.history(a)[0]["note"] == "score 5"


def test_s17_unknown_job_fails_whole_batch_and_saves_nothing(store: Store) -> None:
    a = add_job(store)
    history_before = store.history()
    with pytest.raises(UnknownJob):
        store.save_scores([(a, 3, "ok"), (999, 3, "ghost")])
    assert store.get_score(a) is None
    assert store.state(a) == "found"
    assert store.history() == history_before


def test_s17_picked_job_fails_whole_batch_and_saves_nothing(store: Store) -> None:
    a, b = add_job(store, 1), add_job(store, 2)
    store.transition(b, "picked")
    history_before = store.history()
    with pytest.raises(IllegalTransition):
        store.save_scores([(a, 3, "ok"), (b, 3, "too late")])
    assert store.get_score(a) is None
    assert store.get_score(b) is None
    assert store.state(a) == "found"
    assert store.history() == history_before


@pytest.mark.parametrize("bad", [0, 6, -1])
def test_s17_score_out_of_range_is_refused(store: Store, bad: int) -> None:
    a = add_job(store)
    with pytest.raises(ValueError, match="1-5"):
        store.save_scores([(a, bad, "x")])
    assert store.state(a) == "found"


# ---------------------------------------------------------------- S18: snapshots and mappings


def make_snapshot(**overrides: object) -> FormSnapshot:
    base = FormSnapshot(
        url="https://jobs.lever.co/acme/job-1/apply",
        fields=(
            FormField(key="id:first_name", kind="text", label="First name", required=True),
            FormField(
                key="id:sponsor",
                kind="radio",
                label="Need sponsorship?",
                required=True,
                options=("Yes", "No"),
            ),
            FormField(
                key="id:langs",
                kind="checkbox",
                label="Languages",
                required=False,
                options=("Python", "Go"),
                multiple=True,
            ),
        ),
        captcha="invisible",
        login_wall=False,
        code_prompt=False,
        submit_found=True,
        form_hash="abc123",
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def test_s18_snapshot_round_trips_exactly(store: Store) -> None:
    job_id = add_job(store)
    assert store.latest_snapshot(job_id) is None
    snapshot = make_snapshot()
    store.save_snapshot(job_id, snapshot)
    loaded = store.latest_snapshot(job_id)
    assert loaded == snapshot
    assert isinstance(loaded.fields, tuple)  # type: ignore[union-attr]
    assert isinstance(loaded.fields[1].options, tuple)  # type: ignore[union-attr]


def test_s18_latest_snapshot_is_the_newest_and_per_job(store: Store) -> None:
    a, b = add_job(store, 1), add_job(store, 2)
    first, second = make_snapshot(form_hash="h1"), make_snapshot(form_hash="h2", captcha="none")
    store.save_snapshot(a, first)
    store.save_snapshot(a, second)
    assert store.latest_snapshot(a) == second
    assert store.latest_snapshot(b) is None
    rows = store._conn.execute(
        "SELECT form_hash, captcha FROM form_snapshots ORDER BY id"
    ).fetchall()
    assert [(r["form_hash"], r["captcha"]) for r in rows] == [("h1", "invisible"), ("h2", "none")]


def test_s18_mapping_round_trips_and_replaces(store: Store) -> None:
    job_id = add_job(store)
    assert store.get_mapping(job_id) is None
    mapping = {"fields": {"id:first_name": {"answer": "first_name"}, "id:x": {"skip": True}}}
    store.save_mapping(job_id, mapping)
    assert store.get_mapping(job_id) == mapping
    store.save_mapping(job_id, {"fields": {}})
    assert store.get_mapping(job_id) == {"fields": {}}


def test_s18_snapshot_and_mapping_need_a_real_job(store: Store) -> None:
    with pytest.raises(UnknownJob):
        store.save_snapshot(999, make_snapshot())
    with pytest.raises(UnknownJob):
        store.save_mapping(999, {})


def test_s18_settings_default_and_overwrite(store: Store) -> None:
    assert store.get_setting("daily_cap") is None
    assert store.get_setting("daily_cap", "10") == "10"
    store.set_setting("daily_cap", "5")
    store.set_setting("daily_cap", "7")
    assert store.get_setting("daily_cap", "10") == "7"


# ---------------------------------------------------------------- S19: start_send / finish_send


def ready_job(store: Store, n: int = 1, **overrides: object) -> int:
    job_id = add_job(store, n, **overrides)
    put_in_state(store, job_id, "ready")
    return job_id


def force_state(store: Store, job_id: int, state: str) -> None:
    """Simulate someone editing the database by hand (bypasses the state machine on purpose)."""
    store._conn.execute("UPDATE applications SET state = ? WHERE job_id = ?", (state, job_id))


def send_rows(store: Store, job_id: int) -> list[sqlite3.Row]:
    return store._conn.execute(
        "SELECT * FROM send_log WHERE job_id = ? ORDER BY id", (job_id,)
    ).fetchall()


@pytest.mark.parametrize("src", [s for s in ALL_STATES if s != "ready"])
def test_s19_start_send_only_from_ready(store: Store, src: str) -> None:
    job_id = add_job(store)
    put_in_state(store, job_id, src)
    history_before = store.history(job_id)
    with pytest.raises(IllegalTransition):
        store.start_send(job_id, "review")
    assert store.state(job_id) == src
    assert store.history(job_id) == history_before
    assert send_rows(store, job_id) == []  # no send_log row without the state change


def test_s19_start_send_records_sending_and_a_log_row(store: Store) -> None:
    job_id = ready_job(store)
    send_id = store.start_send(job_id, "auto")
    assert store.state(job_id) == "sending"
    assert store.history(job_id)[0]["note"] == "auto send"
    (row,) = send_rows(store, job_id)
    assert (row["id"], row["mode"], row["verdict"], row["finished_at"]) == (
        send_id,
        "auto",
        None,
        None,
    )
    assert store.has_send_record(job_id) is True


def test_s19_bad_mode_and_unknown_job(store: Store) -> None:
    job_id = ready_job(store)
    with pytest.raises(ValueError, match="mode"):
        store.start_send(job_id, "yolo")
    assert store.state(job_id) == "ready"
    assert send_rows(store, job_id) == []
    with pytest.raises(UnknownJob):
        store.start_send(999, "review")


def test_s19_second_send_is_refused_even_after_walking_back_to_ready(store: Store) -> None:
    job_id = ready_job(store)
    send_id = store.start_send(job_id, "review")
    # still "sending" (verdict NULL): blocked
    force_state(store, job_id, "ready")
    with pytest.raises(IllegalTransition, match="send record"):
        store.start_send(job_id, "review")
    force_state(store, job_id, "sending")
    store.finish_send(send_id, "submitted", "ok")
    force_state(store, job_id, "ready")  # someone edits the database by hand
    history_before = store.history(job_id)
    with pytest.raises(IllegalTransition, match="send record"):
        store.start_send(job_id, "auto")
    assert store.state(job_id) == "ready"  # untouched
    assert store.history(job_id) == history_before
    assert len(send_rows(store, job_id)) == 1


def test_s19_unknown_verdict_also_blocks_a_second_send(store: Store) -> None:
    job_id = ready_job(store)
    store.finish_send(store.start_send(job_id, "auto"), "unknown", None)
    force_state(store, job_id, "ready")
    with pytest.raises(IllegalTransition):
        store.start_send(job_id, "review")
    assert len(send_rows(store, job_id)) == 1


def test_s19_finish_send_moves_state_and_records_evidence(store: Store) -> None:
    job_id = ready_job(store)
    send_id = store.start_send(job_id, "review")
    store.finish_send(send_id, "submitted", "evidence/1.png")
    assert store.state(job_id) == "submitted"
    (row,) = send_rows(store, job_id)
    assert (row["verdict"], row["evidence"]) == ("submitted", "evidence/1.png")
    assert row["finished_at"] is not None
    assert store.history(job_id)[0]["to_state"] == "submitted"


def test_s19_finish_send_cannot_run_twice(store: Store) -> None:
    job_id = ready_job(store)
    send_id = store.start_send(job_id, "review")
    store.finish_send(send_id, "submitted", None)
    history_before = store.history(job_id)
    with pytest.raises(ValueError, match="already finished"):
        store.finish_send(send_id, "rejected", None)
    assert store.state(job_id) == "submitted"
    assert store.history(job_id) == history_before
    assert send_rows(store, job_id)[0]["verdict"] == "submitted"


def test_s19_finish_send_rejects_bad_input_and_changes_nothing(store: Store) -> None:
    job_id = ready_job(store)
    send_id = store.start_send(job_id, "review")
    with pytest.raises(ValueError, match="verdict"):
        store.finish_send(send_id, "sent-ish", None)
    with pytest.raises(ValueError, match="unknown send"):
        store.finish_send(999, "submitted", None)
    assert store.state(job_id) == "sending"
    assert send_rows(store, job_id)[0]["verdict"] is None


def test_s19_rejected_verdict_does_not_block_a_later_send(store: Store) -> None:
    job_id = ready_job(store)
    store.finish_send(store.start_send(job_id, "review"), "rejected", "form error")
    assert store.has_send_record(job_id) is False
    force_state(store, job_id, "ready")  # a rejected application never went through
    second = store.start_send(job_id, "review")
    assert store.state(job_id) == "sending"
    assert len(send_rows(store, job_id)) == 2
    assert second == send_rows(store, job_id)[1]["id"]


# ---------------------------------------------------------------- resolve_unknown


@pytest.mark.parametrize("verdict", ["submitted", "rejected"])
def test_s19_resolve_unknown_sets_state_and_latest_verdict(store: Store, verdict: str) -> None:
    job_id = ready_job(store)
    store.finish_send(store.start_send(job_id, "auto"), "unknown", "no confirmation page")
    store.resolve_unknown(job_id, verdict)
    assert store.state(job_id) == verdict
    (row,) = send_rows(store, job_id)
    assert row["verdict"] == verdict
    assert row["evidence"] == "no confirmation page"  # history is not rewritten
    assert store.history(job_id)[0]["from_state"] == "unknown"


def test_s19_resolve_unknown_only_from_unknown_and_with_a_real_verdict(store: Store) -> None:
    job_id = ready_job(store)
    with pytest.raises(IllegalTransition):
        store.resolve_unknown(job_id, "submitted")
    send_id = store.start_send(job_id, "auto")
    with pytest.raises(IllegalTransition):  # still sending
        store.resolve_unknown(job_id, "submitted")
    store.finish_send(send_id, "unknown", None)
    with pytest.raises(ValueError, match="verdict"):
        store.resolve_unknown(job_id, "unknown")
    assert store.state(job_id) == "unknown"
    assert send_rows(store, job_id)[0]["verdict"] == "unknown"


# ---------------------------------------------------------------- S20: counters


def test_s20_sends_since_counts_by_start_time(store: Store, clock: Clock) -> None:
    clock.current = T0 - timedelta(days=1)  # yesterday 12:00
    a = ready_job(store, 1)
    store.start_send(a, "review")
    clock.current = T0  # today 12:00
    b, c = ready_job(store, 2), ready_job(store, 3)
    store.start_send(b, "auto")
    store.start_send(c, "review")
    assert store.sends_since("2026-11-26T00:00:00Z") == 2
    assert store.sends_since("2026-11-25T00:00:00Z") == 3
    assert store.sends_since("2026-11-27T00:00:00Z") == 0
    assert store.sends_since("2026-11-26T12:00:00Z") >= 1  # "at/after" includes the boundary


def test_s20_verified_review_sends_counts_platform_mode_and_verdict(store: Store) -> None:
    def send(n: int, source: str, mode: str, verdict: str | None) -> None:
        job_id = ready_job(
            store,
            n,
            source=source,
            url=f"https://jobs.lever.co/acme/job-{n}",
        )
        send_id = store.start_send(job_id, mode)
        if verdict is not None:
            store.finish_send(send_id, verdict, None)

    send(1, "lever", "review", "submitted")  # counts
    send(2, "lever", "review", "submitted")  # counts
    send(3, "lever", "auto", "submitted")  # auto: no
    send(4, "lever", "review", "rejected")  # rejected: no
    send(5, "lever", "review", "unknown")  # unknown: no
    send(6, "lever", "review", None)  # still sending: no
    send(7, "greenhouse", "review", "submitted")  # other platform
    assert store.verified_review_sends("lever") == 2
    assert store.verified_review_sends("greenhouse") == 1
    assert store.verified_review_sends("ashby") == 0


def test_s20_resolving_unknown_by_hand_counts_for_review_mode_only(store: Store) -> None:
    job_id = ready_job(store)
    store.finish_send(store.start_send(job_id, "review"), "unknown", None)
    assert store.verified_review_sends("lever") == 0
    store.resolve_unknown(job_id, "submitted")
    assert store.verified_review_sends("lever") == 1


# ---------------------------------------------------------------- S21: hints and suggestions


def test_s21_pending_question_stores_hints_and_lists_them(store: Store) -> None:
    job_id = needs_info_job(store)
    qid = store.add_pending_question(
        job_id,
        "Why us?",
        "Why Acme?",
        answer_key_hint="why_acme",
        scope_hint="job",
        suggestion="I like it.",
    )
    again = store.add_pending_question(job_id, "Why us?", "x", answer_key_hint="other")
    assert again == qid  # still idempotent; the first hints win
    (pending,) = store.pending_questions()
    assert (pending["answer_key_hint"], pending["scope_hint"], pending["suggestion"]) == (
        "why_acme",
        "job",
        "I like it.",
    )
    with pytest.raises(ValueError, match="scope"):
        store.add_pending_question(job_id, "B", "b?", scope_hint="planet")


def test_s21_answer_question_uses_hints_and_explicit_values_override(store: Store) -> None:
    job_id = needs_info_job(store)
    q1 = store.add_pending_question(
        job_id, "A", "a?", answer_key_hint=" Why Acme ", scope_hint="job"
    )
    q2 = store.add_pending_question(job_id, "B", "b?", answer_key_hint="b_hint", scope_hint="job")
    store.answer_question(q1, "because")  # key and scope from the hints
    assert store.get_answer("why_acme", job_id=job_id) == "because"
    assert store.get_answer("why_acme") is None  # not global
    store.answer_question(q2, "val", key="explicit", scope="global")  # overrides both hints
    assert store.get_answer("explicit") == "val"
    assert store.get_answer("b_hint", job_id=job_id) is None
    assert store.state(job_id) == "preparing"


def test_s21_answer_question_without_any_key_raises_and_changes_nothing(store: Store) -> None:
    job_id = needs_info_job(store)
    qid = store.add_pending_question(job_id, "A", "a?")
    with pytest.raises(ValueError, match="key"):
        store.answer_question(qid, "value")
    assert [q["id"] for q in store.pending_questions()] == [qid]
    assert store.list_answers() == []
    assert store.state(job_id) == "needs_info"


def test_s21_accept_suggestion_answers_with_the_stored_text(store: Store) -> None:
    job_id = needs_info_job(store)
    qid = store.add_pending_question(
        job_id,
        "Why us?",
        "Why Acme?",
        answer_key_hint="why_acme",
        scope_hint="company",
        suggestion="Great mission.",
    )
    store.accept_suggestion(qid)
    assert store.get_answer("why_acme", company="Acme") == "Great mission."
    assert store.pending_questions() == []
    assert store.state(job_id) == "preparing"
    with pytest.raises(ValueError, match="already answered"):
        store.accept_suggestion(qid)


def test_s21_accept_suggestion_needs_a_suggestion_and_a_key(store: Store) -> None:
    job_id = needs_info_job(store)
    no_suggestion = store.add_pending_question(job_id, "A", "a?", answer_key_hint="a")
    no_key = store.add_pending_question(job_id, "B", "b?", suggestion="text")
    with pytest.raises(ValueError, match="no suggestion"):
        store.accept_suggestion(no_suggestion)
    with pytest.raises(ValueError, match="key"):
        store.accept_suggestion(no_key)
    with pytest.raises(ValueError, match="unknown question"):
        store.accept_suggestion(999)
    assert len(store.pending_questions()) == 2
    assert store.state(job_id) == "needs_info"


def test_s21_sensitive_suggestion_is_refused_on_accept(store: Store) -> None:
    job_id = needs_info_job(store)
    qid = store.add_pending_question(
        job_id, "Number", "n?", answer_key_hint="notes", suggestion="123-45-6789"
    )
    history_before = store.history(job_id)
    with pytest.raises(SensitiveAnswer) as excinfo:
        store.accept_suggestion(qid)
    assert "123-45-6789" not in str(excinfo.value)
    assert [q["id"] for q in store.pending_questions()] == [qid]
    assert store.list_answers() == []
    assert store.state(job_id) == "needs_info"
    assert store.history(job_id) == history_before


# ---------------------------------------------------------------- V3: job facts (spec 18.2)


def test_v3_a_v2_file_gains_the_facts_table_and_keeps_its_data(tmp_path: Path) -> None:
    db_path = tmp_path / "v2.db"
    make_v1_file(db_path)
    raw = sqlite3.connect(str(db_path))
    for statement in MIGRATIONS[1]:  # exactly what a real version-2 file has
        raw.execute(statement)
    raw.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
    raw.commit()
    raw.close()
    with Store(db_path) as s:
        assert s.get_job(1)["title"] == "Old job"
        assert s.get_job_facts(1) is None
        s.save_job_facts([{"job_id": 1, "pay_low": 100_000, "pay_high": 150_000}])
        assert s.get_job_facts(1)["pay_high"] == 150_000


def test_v3_facts_are_saved_replaced_and_read_back(tmp_path: Path) -> None:
    with Store(tmp_path / "x.db") as s:
        s.upsert_jobs([make_job(1), make_job(2)])
        first, second = (j["id"] for j in s.list_jobs(limit=10))
        assert s.all_job_facts() == {}
        s.save_job_facts(
            [
                {"job_id": first, "pay_low": 90_000, "pay_high": 120_000, "sponsorship": "yes"},
                {"job_id": second, "sponsorship": "no"},
            ]
        )
        facts = s.all_job_facts()
        assert (facts[first]["pay_low"], facts[first]["sponsorship"]) == (90_000, "yes")
        assert facts[second]["pay_low"] is None and facts[second]["sponsorship"] == "no"
        s.save_job_facts([{"job_id": first, "sponsorship": "mixed"}])  # replaces the whole row
        assert s.get_job_facts(first)["pay_low"] is None
        assert s.get_job_facts(first)["sponsorship"] == "mixed"


def test_v3_facts_for_an_unknown_job_roll_everything_back(tmp_path: Path) -> None:
    with Store(tmp_path / "x.db") as s:
        s.upsert_jobs([make_job(1)])
        real = s.list_jobs()[0]["id"]
        with pytest.raises(UnknownJob):
            s.save_job_facts([{"job_id": real, "sponsorship": "yes"}, {"job_id": 999}])
        assert s.all_job_facts() == {}  # nothing half-saved


def test_s22_answered_question_keys_maps_form_field_to_the_key_it_was_answered_under(
    store: Store,
) -> None:
    job_id = needs_info_job(store)
    other = add_job(store, 2)
    answered = store.add_pending_question(job_id, "id:q1", "Q1?", answer_key_hint="had_a_job")
    store.add_pending_question(job_id, "id:q2", "Q2?", answer_key_hint="still_open")  # unanswered
    store.answer_question(answered, "No")
    assert store.answered_question_keys(job_id) == {"id:q1": "had_a_job"}
    assert store.answered_question_keys(other) == {}  # another job's questions are not mixed in
