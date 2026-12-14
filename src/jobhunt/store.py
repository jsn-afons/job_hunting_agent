"""SQLite store and the application state machine. Spec: docs/SPEC.md section 3.

This module is the program's memory and its safety record:

1. The only way into ``sending`` is from ``ready``, and nothing leaves ``sending`` /
   ``submitted`` / ``unknown`` backwards. The whole rulebook is the ``TRANSITIONS`` table.
2. Government ID, bank/card numbers and passwords are never stored (``set_answer``).

3. A job can be sent at most once: ``start_send`` records ``sending`` in ``send_log`` before
   anything is clicked, and a send_log row (not the state) is what blocks a second send.

Every public write is exactly one transaction (``BEGIN IMMEDIATE`` ... ``COMMIT``).
Spec: docs/SPEC.md sections 3 and 8.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any

from jobhunt.hosts import APPLY_HOSTS, check_url
from jobhunt.models import FormField, FormSnapshot, Job
from jobhunt.urlkey import url_key

SCHEMA_VERSION = "3"

# New databases are created at this version, then every migration step is applied (one code path
# for new and old files). _SCHEMA_STATEMENTS below is the frozen v1 schema: do not edit it.
_BASE_VERSION = 1

# MIGRATIONS[n] holds the statements that take schema version n to n + 1.
MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """CREATE TABLE scores (
            job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
            score INTEGER NOT NULL,
            reason TEXT NOT NULL,
            at TEXT NOT NULL
        )""",
        """CREATE TABLE form_snapshots (
            id INTEGER PRIMARY KEY,
            job_id INTEGER NOT NULL REFERENCES jobs(id),
            snapshot_json TEXT NOT NULL,
            form_hash TEXT NOT NULL,
            captcha TEXT NOT NULL,
            at TEXT NOT NULL
        )""",
        """CREATE TABLE field_mappings (
            job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
            mapping_json TEXT NOT NULL,
            at TEXT NOT NULL
        )""",
        """CREATE TABLE settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE send_log (
            id INTEGER PRIMARY KEY,
            job_id INTEGER NOT NULL REFERENCES jobs(id),
            mode TEXT NOT NULL,
            started_at TEXT NOT NULL,
            verdict TEXT,
            finished_at TEXT,
            evidence TEXT
        )""",
        "CREATE INDEX idx_send_log_job ON send_log (job_id)",
        "CREATE INDEX idx_snapshots_job ON form_snapshots (job_id)",
        "ALTER TABLE pending_questions ADD COLUMN answer_key_hint TEXT",
        "ALTER TABLE pending_questions ADD COLUMN scope_hint TEXT NOT NULL DEFAULT 'global'",
        "ALTER TABLE pending_questions ADD COLUMN suggestion TEXT",
    ),
    2: (
        """CREATE TABLE job_facts (
            job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
            pay_low INTEGER,
            pay_high INTEGER,
            sponsorship TEXT,
            at TEXT NOT NULL
        )""",
    ),
}

SEND_MODES: tuple[str, ...] = ("review", "auto")
# send_log verdicts that finish_send / resolve_unknown may write.
FINISH_VERDICTS: frozenset[str] = frozenset({"submitted", "rejected", "unknown"})
RESOLVE_VERDICTS: frozenset[str] = frozenset({"submitted", "rejected"})

# The single source of truth for the state machine (spec section 3, "State machine").
# Every state is a key; final states map to an empty set.
TRANSITIONS: dict[str, frozenset[str]] = {
    "found": frozenset({"scored", "picked", "closed"}),
    "scored": frozenset({"scored", "picked", "closed"}),
    "picked": frozenset({"preparing", "closed"}),
    "preparing": frozenset({"needs_info", "needs_human", "ready", "closed"}),
    "needs_info": frozenset({"preparing", "closed"}),
    "needs_human": frozenset({"preparing", "closed"}),
    "ready": frozenset({"sending", "preparing", "closed"}),
    "sending": frozenset({"submitted", "rejected", "unknown"}),
    "unknown": frozenset({"submitted", "rejected"}),  # the user checked by hand
    "submitted": frozenset(),
    # The site refused the form, so nothing went through. Only an explicit user command
    # (`job retry`) uses this; send_log still blocks resending submitted/unknown jobs.
    "rejected": frozenset({"preparing"}),
    "closed": frozenset(),
}

# States close_missing may move to "closed". sending/submitted/rejected/unknown are never touched.
CLOSABLE_STATES: frozenset[str] = frozenset(
    {"found", "scored", "picked", "preparing", "needs_info", "needs_human", "ready"}
)

ANSWER_SCOPES: tuple[str, ...] = ("global", "company", "job")

# Whole "_"-separated key words that mean "secret": refused for any value.
_SECRET_KEY_WORDS: frozenset[str] = frozenset(
    {"password", "passcode", "passwd", "pin", "cvv", "cvc"}
)
# Substrings of the normalised key that name an ID/account: refused only with a number-like value
# (4+ digits), so "has_drivers_license: yes" is fine but "drivers_license: D1234567" is not.
_ID_KEY_PARTS: tuple[str, ...] = (
    "ssn",
    "social_security",
    "passport",
    "bank",
    "routing",
    "account_number",
    "iban",
    "driver",
    "national_id",
    "tax_id",
    "credit_card",
    "card_number",
)
_SSN_VALUE = re.compile(r"\d{3}-?\d{2}-?\d{4}")
_CARD_VALUE = re.compile(r"\d{13,19}")

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE jobs (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL,
        company TEXT NOT NULL,
        external_id TEXT NOT NULL,
        title TEXT NOT NULL,
        location TEXT NOT NULL,
        url TEXT NOT NULL,
        url_key TEXT NOT NULL UNIQUE,
        apply_url TEXT NOT NULL,
        posted_at TEXT,
        description TEXT NOT NULL,
        remote INTEGER,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        UNIQUE (source, external_id)
    )""",
    """CREATE TABLE applications (
        job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
        state TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE history (
        id INTEGER PRIMARY KEY,
        job_id INTEGER NOT NULL REFERENCES jobs(id),
        from_state TEXT,
        to_state TEXT NOT NULL,
        at TEXT NOT NULL,
        note TEXT NOT NULL
    )""",
    """CREATE TABLE answers (
        key TEXT NOT NULL,
        scope TEXT NOT NULL,
        scope_id TEXT NOT NULL,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (key, scope, scope_id)
    )""",
    """CREATE TABLE pending_questions (
        id INTEGER PRIMARY KEY,
        job_id INTEGER NOT NULL REFERENCES jobs(id),
        field_label TEXT NOT NULL,
        question TEXT NOT NULL,
        created_at TEXT NOT NULL,
        answered_at TEXT,
        answer_key TEXT,
        UNIQUE (job_id, field_label)
    )""",
    "CREATE INDEX idx_history_job ON history (job_id)",
    "CREATE INDEX idx_jobs_source_company ON jobs (source, company)",
)


class IllegalTransition(Exception):
    """The requested state change is not in TRANSITIONS."""


class SensitiveAnswer(ValueError):
    """The answer looks like a government ID, bank or card number, or a password."""


class UnknownJob(KeyError):
    """No job with that id."""


class SchemaVersionError(RuntimeError):
    """The database file has a schema_version this code does not understand."""


@dataclass(frozen=True)
class UpsertResult:
    new: int
    updated: int
    duplicates: int


def utcnow() -> datetime:
    return datetime.now(UTC)


def _normalise_key(key: str) -> str:
    """Strip, lowercase, inner whitespace to '_'. Empty raises ValueError."""
    normalised = "_".join(key.strip().lower().split())
    if not normalised:
        raise ValueError("answer key must not be empty")
    return normalised


def _check_not_sensitive(key: str, value: str) -> None:
    """Raise SensitiveAnswer if the (normalised) key or the value looks sensitive.

    The message names the key but never repeats the value.
    """
    advice = "jobhunt never stores this; type that field yourself when you apply."
    if not _SECRET_KEY_WORDS.isdisjoint(key.split("_")):
        raise SensitiveAnswer(f"refusing to store {key!r}: the key looks like a secret. {advice}")
    if sum(ch.isdigit() for ch in value) >= 4 and any(part in key for part in _ID_KEY_PARTS):
        raise SensitiveAnswer(
            f"refusing to store {key!r}: an ID or account field with a number. {advice}"
        )
    trimmed = value.strip()
    if _SSN_VALUE.fullmatch(trimmed):
        raise SensitiveAnswer(f"refusing to store {key!r}: the value looks like an SSN. {advice}")
    if _CARD_VALUE.fullmatch(re.sub(r"[ -]", "", trimmed)):
        raise SensitiveAnswer(
            f"refusing to store {key!r}: the value looks like a card number. {advice}"
        )


# Public names (lead): apply.py validates AI-written drafts and keys with the exact same rules.
normalise_key = _normalise_key
check_not_sensitive = _check_not_sensitive


def _prepare_database_file(path: Path) -> None:
    """Create the folder (0700) and file (0600) before sqlite opens it. It holds personal data."""
    parent = path.parent
    if not parent.exists():
        parent.mkdir(mode=0o700, parents=True)
        os.chmod(parent, 0o700)  # mkdir's mode is masked by the umask; be sure
    # We only tighten a folder we created: an existing one (e.g. the user's home) is not ours.
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    os.chmod(path, 0o600)


def _job_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    if data["remote"] is not None:
        data["remote"] = bool(data["remote"])
    return data


class Store:
    def __init__(self, path: str | Path, *, now: Callable[[], datetime] = utcnow) -> None:
        self._now = now
        in_memory = str(path) == ":memory:"
        if not in_memory:
            path = Path(path)
            _prepare_database_file(path)
        self._conn = sqlite3.connect(str(path), isolation_level=None)
        try:
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            if not in_memory:
                self._conn.execute("PRAGMA journal_mode = WAL")
            self._init_schema()
        except BaseException:
            self._conn.close()
            raise

    # ---- lifecycle -------------------------------------------------------------------------

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # ---- internals -------------------------------------------------------------------------

    @contextmanager
    def _tx(self) -> Iterator[None]:
        """One transaction: BEGIN IMMEDIATE, then COMMIT, or ROLLBACK if anything raises."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def _stamp(self) -> str:
        moment = self._now()
        if moment.tzinfo is None:
            raise ValueError("now() must return a timezone-aware datetime")
        return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _init_schema(self) -> None:
        target = int(SCHEMA_VERSION)
        with self._tx():
            has_meta = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
            ).fetchone()
            if has_meta is None:
                for statement in _SCHEMA_STATEMENTS:
                    self._conn.execute(statement)
                self._conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(_BASE_VERSION),),
                )
                version = _BASE_VERSION
            else:
                row = self._conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                found = None if row is None else row["value"]
                version = int(found) if isinstance(found, str) and found.isdecimal() else 0
                if not _BASE_VERSION <= version <= target:
                    raise SchemaVersionError(
                        f"database has schema_version {found!r}, this jobhunt understands "
                        f"{_BASE_VERSION} to {target}; refusing to touch it"
                    )
            # Same transaction as above: a failed migration leaves the file untouched.
            while version < target:
                for statement in MIGRATIONS[version]:
                    self._conn.execute(statement)
                version += 1
                self._conn.execute(
                    "UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(version),)
                )

    def _state_or_raise(self, job_id: int) -> str:
        row = self._conn.execute(
            "SELECT state FROM applications WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise UnknownJob(job_id)
        return str(row["state"])

    def _transition_in_tx(self, job_id: int, to_state: str, note: str, stamp: str) -> None:
        """The one place state is written. Must be called inside _tx()."""
        current = self._state_or_raise(job_id)
        if to_state not in TRANSITIONS:
            raise IllegalTransition(f"unknown state {to_state!r} (from {current!r})")
        if to_state not in TRANSITIONS.get(current, frozenset()):
            raise IllegalTransition(f"illegal transition {current!r} -> {to_state!r}")
        self._conn.execute(
            "UPDATE applications SET state = ?, updated_at = ? WHERE job_id = ?",
            (to_state, stamp, job_id),
        )
        self._conn.execute(
            "INSERT INTO history (job_id, from_state, to_state, at, note) VALUES (?, ?, ?, ?, ?)",
            (job_id, current, to_state, stamp, note),
        )

    def _set_answer_in_tx(self, key: str, value: str, scope: str, scope_id: str, stamp: str) -> str:
        """Validate and upsert one answer. Returns the normalised key. Inside _tx()."""
        if scope not in ANSWER_SCOPES:
            raise ValueError(f"unknown scope {scope!r}; use one of {ANSWER_SCOPES}")
        if scope == "global" and scope_id != "":
            raise ValueError("global answers have an empty scope_id")
        if scope != "global" and scope_id == "":
            raise ValueError(f"scope {scope!r} needs a scope_id")
        normalised = _normalise_key(key)
        _check_not_sensitive(normalised, value)
        self._conn.execute(
            "INSERT INTO answers (key, scope, scope_id, value, updated_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (key, scope, scope_id) "
            "DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (normalised, scope, scope_id, value, stamp),
        )
        return normalised

    # ---- jobs ------------------------------------------------------------------------------

    def upsert_jobs(self, jobs: Iterable[Job]) -> UpsertResult:
        batch = list(jobs)
        # Validate the whole batch before anything is written.
        for job in batch:
            check_url(job.url, APPLY_HOSTS)
            check_url(job.apply_url, APPLY_HOSTS)
        # The same job twice in one batch counts once (first occurrence wins).
        unique: dict[tuple[str, str], Job] = {}
        for job in batch:
            unique.setdefault((job.source, job.external_id), job)

        stamp = self._stamp()
        new = updated = duplicates = 0
        with self._tx():
            for job in unique.values():
                key = url_key(job.url)
                remote = None if job.remote is None else int(job.remote)
                by_id = self._conn.execute(
                    "SELECT id, url_key FROM jobs WHERE source = ? AND external_id = ?",
                    (job.source, job.external_id),
                ).fetchone()
                if by_id is not None:
                    # Keep the old url_key if another row already holds the new one, so one odd
                    # posting cannot fail the whole batch on the UNIQUE constraint.
                    clash = self._conn.execute(
                        "SELECT 1 FROM jobs WHERE url_key = ? AND id != ?", (key, by_id["id"])
                    ).fetchone()
                    self._conn.execute(
                        "UPDATE jobs SET title = ?, location = ?, url = ?, url_key = ?, "
                        "apply_url = ?, description = ?, remote = ?, posted_at = ?, last_seen = ? "
                        "WHERE id = ?",
                        (
                            job.title,
                            job.location,
                            job.url,
                            by_id["url_key"] if clash else key,
                            job.apply_url,
                            job.description,
                            remote,
                            job.posted_at,
                            stamp,
                            by_id["id"],
                        ),
                    )
                    updated += 1
                    continue
                by_key = self._conn.execute(
                    "SELECT id FROM jobs WHERE url_key = ?", (key,)
                ).fetchone()
                if by_key is not None:
                    duplicates += 1
                    continue
                cursor = self._conn.execute(
                    "INSERT INTO jobs (source, company, external_id, title, location, url, "
                    "url_key, apply_url, posted_at, description, remote, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        job.source,
                        job.company,
                        job.external_id,
                        job.title,
                        job.location,
                        job.url,
                        key,
                        job.apply_url,
                        job.posted_at,
                        job.description,
                        remote,
                        stamp,
                        stamp,
                    ),
                )
                job_id = cursor.lastrowid
                self._conn.execute(
                    "INSERT INTO applications (job_id, state, updated_at) VALUES (?, 'found', ?)",
                    (job_id, stamp),
                )
                self._conn.execute(
                    "INSERT INTO history (job_id, from_state, to_state, at, note) "
                    "VALUES (?, NULL, 'found', ?, 'new posting')",
                    (job_id, stamp),
                )
                new += 1
        return UpsertResult(new=new, updated=updated, duplicates=duplicates)

    def close_missing(self, source: str, company: str, seen_external_ids: set[str]) -> int:
        stamp = self._stamp()
        with self._tx():
            rows = self._conn.execute(
                "SELECT jobs.id AS id, jobs.external_id AS external_id, "
                "applications.state AS state "
                "FROM jobs JOIN applications ON applications.job_id = jobs.id "
                "WHERE jobs.source = ? AND jobs.company = ?",
                (source, company),
            ).fetchall()
            to_close = [
                row["id"]
                for row in rows
                if row["external_id"] not in seen_external_ids and row["state"] in CLOSABLE_STATES
            ]
            for job_id in to_close:
                self._transition_in_tx(job_id, "closed", "no longer on the board", stamp)
        return len(to_close)

    def list_jobs(
        self, *, state: str | None = None, company: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT jobs.*, applications.state AS state "
            "FROM jobs JOIN applications ON applications.job_id = jobs.id "
            "WHERE (? IS NULL OR applications.state = ?) AND (? IS NULL OR jobs.company = ?) "
            "ORDER BY jobs.first_seen DESC, jobs.id DESC LIMIT ?",
            (state, state, company, company, limit),
        ).fetchall()
        return [_job_dict(row) for row in rows]

    def get_job(self, job_id: int) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT jobs.*, applications.state AS state "
            "FROM jobs JOIN applications ON applications.job_id = jobs.id WHERE jobs.id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            raise UnknownJob(job_id)
        return _job_dict(row)

    def count_open(self, source: str, company: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM jobs JOIN applications ON applications.job_id = jobs.id "
            "WHERE jobs.source = ? AND jobs.company = ? AND applications.state != 'closed'",
            (source, company),
        ).fetchone()
        return int(row["n"])

    def counts(self) -> dict[str, int]:
        """How many jobs are stored and how many of them have a score."""
        row = self._conn.execute(
            "SELECT (SELECT COUNT(*) FROM jobs) AS jobs, (SELECT COUNT(*) FROM scores) AS scores"
        ).fetchone()
        return {"jobs": int(row["jobs"]), "scores": int(row["scores"])}

    # ---- states ----------------------------------------------------------------------------

    def state(self, job_id: int) -> str:
        return self._state_or_raise(job_id)

    def transition(self, job_id: int, to_state: str, note: str = "") -> None:
        stamp = self._stamp()
        with self._tx():
            self._transition_in_tx(job_id, to_state, note, stamp)

    def history(self, job_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Newest first. One job's history, or every job's when job_id is None."""
        rows = self._conn.execute(
            "SELECT id, job_id, from_state, to_state, at, note FROM history "
            "WHERE (? IS NULL OR job_id = ?) ORDER BY id DESC LIMIT ?",
            (job_id, job_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    # ---- answers ---------------------------------------------------------------------------

    def set_answer(
        self, key: str, value: str, *, scope: str = "global", scope_id: str = ""
    ) -> None:
        stamp = self._stamp()
        with self._tx():
            self._set_answer_in_tx(key, value, scope, scope_id, stamp)

    def get_answer(
        self, key: str, *, company: str | None = None, job_id: int | None = None
    ) -> str | None:
        normalised = _normalise_key(key)
        lookups: list[tuple[str, str]] = []
        if job_id is not None:
            lookups.append(("job", str(job_id)))
        if company is not None:
            lookups.append(("company", company))
        lookups.append(("global", ""))
        for scope, scope_id in lookups:
            row = self._conn.execute(
                "SELECT value FROM answers WHERE key = ? AND scope = ? AND scope_id = ?",
                (normalised, scope, scope_id),
            ).fetchone()
            if row is not None:
                return str(row["value"])
        return None

    def list_answers(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT key, scope, scope_id, value, updated_at FROM answers "
            "ORDER BY key, scope, scope_id"
        ).fetchall()
        return [dict(row) for row in rows]

    # ---- pending questions -----------------------------------------------------------------

    def add_pending_question(
        self,
        job_id: int,
        field_label: str,
        question: str,
        *,
        answer_key_hint: str | None = None,
        scope_hint: str = "global",
        suggestion: str | None = None,
    ) -> int:
        if scope_hint not in ANSWER_SCOPES:
            raise ValueError(f"unknown scope {scope_hint!r}; use one of {ANSWER_SCOPES}")
        stamp = self._stamp()
        with self._tx():
            self._state_or_raise(job_id)  # raises UnknownJob
            existing = self._conn.execute(
                "SELECT id FROM pending_questions WHERE job_id = ? AND field_label = ?",
                (job_id, field_label),
            ).fetchone()
            if existing is not None:
                return int(existing["id"])
            cursor = self._conn.execute(
                "INSERT INTO pending_questions (job_id, field_label, question, created_at, "
                "answer_key_hint, scope_hint, suggestion) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (job_id, field_label, question, stamp, answer_key_hint, scope_hint, suggestion),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("sqlite gave no row id for the new question")
            return cursor.lastrowid

    def pending_questions(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT q.id AS id, q.job_id AS job_id, q.field_label AS field_label, "
            "q.question AS question, q.created_at AS created_at, "
            "q.answer_key_hint AS answer_key_hint, q.scope_hint AS scope_hint, "
            "q.suggestion AS suggestion, "
            "j.title AS title, j.company AS company "
            "FROM pending_questions AS q JOIN jobs AS j ON j.id = q.job_id "
            "WHERE q.answered_at IS NULL ORDER BY q.created_at, q.id"
        ).fetchall()
        return [dict(row) for row in rows]

    def answered_question_keys(self, job_id: int) -> dict[str, str]:
        """For one job: form field key -> the answer key its answered question was saved under.

        A field asked about once keeps its question row, so a later mapping that picks a different
        answer key for the same field must reuse the one that already has an answer.
        """
        rows = self._conn.execute(
            "SELECT field_label, answer_key FROM pending_questions "
            "WHERE job_id = ? AND answered_at IS NOT NULL AND answer_key IS NOT NULL",
            (job_id,),
        ).fetchall()
        return {row["field_label"]: row["answer_key"] for row in rows}

    def _answer_question_in_tx(
        self, question_id: int, value: str, key: str | None, scope: str | None, stamp: str
    ) -> None:
        """Save the answer, mark the question answered, maybe resume the job. Inside _tx()."""
        question = self._conn.execute(
            "SELECT job_id, answered_at, answer_key_hint, scope_hint "
            "FROM pending_questions WHERE id = ?",
            (question_id,),
        ).fetchone()
        if question is None:
            raise ValueError(f"unknown question id {question_id}")
        if question["answered_at"] is not None:
            raise ValueError(f"question {question_id} is already answered")
        job_id = int(question["job_id"])
        if key is None:
            key = question["answer_key_hint"]
        if key is None:
            raise ValueError(f"question {question_id} has no answer key hint; pass key=")
        if scope is None:
            scope = str(question["scope_hint"])
        if scope == "global":
            scope_id = ""
        elif scope == "company":
            scope_id = str(
                self._conn.execute("SELECT company FROM jobs WHERE id = ?", (job_id,)).fetchone()[
                    "company"
                ]
            )
        elif scope == "job":
            scope_id = str(job_id)
        else:
            raise ValueError(f"unknown scope {scope!r}; use one of {ANSWER_SCOPES}")
        answer_key = self._set_answer_in_tx(key, value, scope, scope_id, stamp)
        self._conn.execute(
            "UPDATE pending_questions SET answered_at = ?, answer_key = ? WHERE id = ?",
            (stamp, answer_key, question_id),
        )
        left = self._conn.execute(
            "SELECT COUNT(*) AS n FROM pending_questions WHERE job_id = ? AND answered_at IS NULL",
            (job_id,),
        ).fetchone()["n"]
        if left == 0 and self._state_or_raise(job_id) == "needs_info":
            self._transition_in_tx(job_id, "preparing", "all questions answered", stamp)

    def answer_question(
        self,
        question_id: int,
        value: str,
        *,
        key: str | None = None,
        scope: str | None = None,
    ) -> None:
        """Answer a question. key defaults to the question's hint, scope to its scope_hint."""
        stamp = self._stamp()
        with self._tx():
            self._answer_question_in_tx(question_id, value, key, scope, stamp)

    def accept_suggestion(self, question_id: int) -> None:
        """Answer a question with its stored suggestion (same checks as answer_question)."""
        stamp = self._stamp()
        with self._tx():
            row = self._conn.execute(
                "SELECT suggestion FROM pending_questions WHERE id = ?", (question_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown question id {question_id}")
            if row["suggestion"] is None:
                raise ValueError(f"question {question_id} has no suggestion to accept")
            self._answer_question_in_tx(question_id, str(row["suggestion"]), None, None, stamp)

    # ---- scores ----------------------------------------------------------------------------

    def save_scores(self, scores: list[tuple[int, int, str]]) -> int:
        """Save (job_id, score 1-5, reason) rows and move each job to ``scored``. All or nothing."""
        for job_id, score, _reason in scores:
            if not 1 <= score <= 5:
                raise ValueError(f"score for job {job_id} must be 1-5, got {score}")
        stamp = self._stamp()
        with self._tx():
            for job_id, score, reason in scores:
                # found->scored and scored->scored are allowed; any other state raises
                # IllegalTransition, an unknown job raises UnknownJob; the tx rolls back.
                self._transition_in_tx(job_id, "scored", f"score {score}", stamp)
                self._conn.execute(
                    "INSERT INTO scores (job_id, score, reason, at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (job_id) DO UPDATE SET score = excluded.score, "
                    "reason = excluded.reason, at = excluded.at",
                    (job_id, score, reason, stamp),
                )
        return len(scores)

    def get_score(self, job_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT score, reason, at FROM scores WHERE job_id = ?", (job_id,)
        ).fetchone()
        return None if row is None else dict(row)

    # ---- job facts: pay and sponsorship the AI confirmed (spec 18.2) ------------------------

    def save_job_facts(self, facts: list[dict[str, Any]]) -> int:
        """Save {job_id, pay_low, pay_high, sponsorship} rows (a missing field is NULL)."""
        stamp = self._stamp()
        with self._tx():
            for fact in facts:
                self._state_or_raise(fact["job_id"])  # raises UnknownJob
                self._conn.execute(
                    "INSERT INTO job_facts (job_id, pay_low, pay_high, sponsorship, at) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT (job_id) DO UPDATE SET "
                    "pay_low = excluded.pay_low, pay_high = excluded.pay_high, "
                    "sponsorship = excluded.sponsorship, at = excluded.at",
                    (
                        fact["job_id"],
                        fact.get("pay_low"),
                        fact.get("pay_high"),
                        fact.get("sponsorship"),
                        stamp,
                    ),
                )
        return len(facts)

    def get_job_facts(self, job_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT pay_low, pay_high, sponsorship, at FROM job_facts WHERE job_id = ?", (job_id,)
        ).fetchone()
        return None if row is None else dict(row)

    def all_job_facts(self) -> dict[int, dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT job_id, pay_low, pay_high, sponsorship, at FROM job_facts"
        ).fetchall()
        return {int(r["job_id"]): dict(r) for r in rows}

    # ---- form snapshots and mappings -------------------------------------------------------

    def save_snapshot(self, job_id: int, snapshot: FormSnapshot) -> None:
        stamp = self._stamp()
        with self._tx():
            self._state_or_raise(job_id)  # raises UnknownJob
            self._conn.execute(
                "INSERT INTO form_snapshots (job_id, snapshot_json, form_hash, captcha, at) "
                "VALUES (?, ?, ?, ?, ?)",
                (job_id, json.dumps(asdict(snapshot)), snapshot.form_hash, snapshot.captcha, stamp),
            )

    def latest_snapshot(self, job_id: int) -> FormSnapshot | None:
        row = self._conn.execute(
            "SELECT snapshot_json FROM form_snapshots WHERE job_id = ? ORDER BY id DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        if row is None:
            return None
        data = json.loads(row["snapshot_json"])
        # JSON has lists; the dataclasses use tuples, so rebuild them for equality to hold.
        fields = tuple(
            FormField(**{**raw, "options": tuple(raw["options"])}) for raw in data.pop("fields")
        )
        return FormSnapshot(fields=fields, **data)

    def save_mapping(self, job_id: int, mapping: dict[str, Any]) -> None:
        stamp = self._stamp()
        with self._tx():
            self._state_or_raise(job_id)  # raises UnknownJob
            self._conn.execute(
                "INSERT INTO field_mappings (job_id, mapping_json, at) VALUES (?, ?, ?) "
                "ON CONFLICT (job_id) DO UPDATE SET mapping_json = excluded.mapping_json, "
                "at = excluded.at",
                (job_id, json.dumps(mapping), stamp),
            )

    def get_mapping(self, job_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT mapping_json FROM field_mappings WHERE job_id = ?", (job_id,)
        ).fetchone()
        return None if row is None else dict(json.loads(row["mapping_json"]))

    # ---- settings --------------------------------------------------------------------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return default if row is None else str(row["value"])

    def set_setting(self, key: str, value: str) -> None:
        stamp = self._stamp()
        with self._tx():
            self._conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value, "
                "updated_at = excluded.updated_at",
                (key, value, stamp),
            )

    # ---- sending: the safety record --------------------------------------------------------

    def start_send(self, job_id: int, mode: str) -> int:
        """Record that a send begins. Call this BEFORE clicking anything.

        One transaction: refuse if the job has ever been sent (or may have been), move
        ready -> sending, write the send_log row. The send_log check is what makes a second send
        impossible even if someone walks the state back to ``ready`` by hand.
        """
        if mode not in SEND_MODES:
            raise ValueError(f"unknown send mode {mode!r}; use one of {SEND_MODES}")
        stamp = self._stamp()
        with self._tx():
            self._state_or_raise(job_id)  # raises UnknownJob
            if self._has_send_record(job_id):
                raise IllegalTransition(
                    f"job {job_id} already has a send record (sending, submitted or unknown); "
                    "refusing to send it again"
                )
            self._transition_in_tx(job_id, "sending", f"{mode} send", stamp)
            cursor = self._conn.execute(
                "INSERT INTO send_log (job_id, mode, started_at) VALUES (?, ?, ?)",
                (job_id, mode, stamp),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("sqlite gave no row id for the send record")
            return cursor.lastrowid

    def finish_send(self, send_id: int, verdict: str, evidence: str | None) -> None:
        """Close a send: write the verdict and move sending -> verdict. Only once per send."""
        if verdict not in FINISH_VERDICTS:
            raise ValueError(f"unknown verdict {verdict!r}; use one of {sorted(FINISH_VERDICTS)}")
        stamp = self._stamp()
        with self._tx():
            row = self._conn.execute(
                "SELECT job_id, verdict FROM send_log WHERE id = ?", (send_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown send id {send_id}")
            if row["verdict"] is not None:
                raise ValueError(f"send {send_id} is already finished")
            self._transition_in_tx(int(row["job_id"]), verdict, f"send finished: {verdict}", stamp)
            self._conn.execute(
                "UPDATE send_log SET verdict = ?, finished_at = ?, evidence = ? WHERE id = ?",
                (verdict, stamp, evidence, send_id),
            )

    def resolve_unknown(self, job_id: int, verdict: str) -> None:
        """The user checked an ``unknown`` send by hand: unknown -> submitted/rejected.

        Also sets the verdict on the job's latest send_log row, in the same transaction.
        """
        if verdict not in RESOLVE_VERDICTS:
            raise ValueError(f"verdict must be one of {sorted(RESOLVE_VERDICTS)}, got {verdict!r}")
        stamp = self._stamp()
        with self._tx():
            # sending -> submitted is legal in TRANSITIONS, but resolving is only for ``unknown``.
            current = self._state_or_raise(job_id)
            if current != "unknown":
                raise IllegalTransition(
                    f"can only resolve a job in 'unknown', job {job_id} is {current!r}"
                )
            self._transition_in_tx(job_id, verdict, f"resolved by hand: {verdict}", stamp)
            self._conn.execute(
                "UPDATE send_log SET verdict = ? WHERE id = "
                "(SELECT MAX(id) FROM send_log WHERE job_id = ?)",
                (verdict, job_id),
            )

    def _has_send_record(self, job_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM send_log WHERE job_id = ? "
            "AND (verdict IS NULL OR verdict IN ('submitted', 'unknown')) LIMIT 1",
            (job_id,),
        ).fetchone()
        return row is not None

    def has_send_record(self, job_id: int) -> bool:
        return self._has_send_record(job_id)

    def sends_since(self, since_iso: str) -> int:
        """Sends started at/after since_iso (ISO strings of the fixed format sort correctly)."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM send_log WHERE started_at >= ?", (since_iso,)
        ).fetchone()
        return int(row["n"])

    def verified_review_sends(self, platform: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM send_log JOIN jobs ON jobs.id = send_log.job_id "
            "WHERE send_log.mode = 'review' AND send_log.verdict = 'submitted' "
            "AND jobs.source = ?",
            (platform,),
        ).fetchone()
        return int(row["n"])
