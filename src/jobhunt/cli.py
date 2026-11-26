"""The command line. Spec section 7. The only module that prints.

Structure: build_parser() describes the commands, each command is a small function
`cmd_*(args, ctx) -> int`, DISPATCH maps (command, subcommand) to it, and main() turns
the user-error exceptions into exit code 1 in exactly one place.

Nothing here sends an application by itself. `apply fill` waits for the person to click
Submit in the browser window; `apply auto` sends only through gate.evaluate and apply.send_auto,
and `auto on` (or any change that raises the risk) needs a person typing a phrase at a terminal.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from importlib import resources
from pathlib import Path
from typing import Any, NoReturn, get_args

from jobhunt import apply, gate, liveness
from jobhunt.apply import ApplyError
from jobhunt.browser import Browser, BrowserError
from jobhunt.companies import CompaniesError, load_companies
from jobhunt.gate import GateClosed
from jobhunt.hosts import BlockedURL
from jobhunt.models import PLATFORMS, Company, FormField, State
from jobhunt.net import SafeClient
from jobhunt.plan import Plan, PlanError, load_plan, parse_plan
from jobhunt.profile import (
    COMMON_KEYS,
    ProfileError,
    import_resume,
    resume_file,
    resume_text,
)
from jobhunt.rank import rank
from jobhunt.store import (
    TRANSITIONS,
    IllegalTransition,
    SensitiveAnswer,
    Store,
    UnknownJob,
    utcnow,
)
from jobhunt.sync import sync

DEFAULT_HOME = "~/.jobhunt"
TITLE_WIDTH = 60
MAX_SCORES = 50
REASON_MIN, REASON_MAX = 10, 500
MAX_SCORE_FILE_BYTES = 1024 * 1024
MAX_PLAN_FILE_BYTES = 1024 * 1024
MAX_MAPPING_FILE_BYTES = 1024 * 1024
DEFAULT_TIMEOUT_MINUTES = 30.0
CAP_RANGE = (1, 50)
MIN_SCORE_RANGE = (1, 5)
AUTO_PHRASE = "I understand auto mode sends applications without me"
ALL_JOBS = 1_000_000  # store.list_jobs has a default limit of 50; ranking needs every job
# Module-level so tests can replace it and not really sleep.
PAUSE: Callable[[float], None] = time.sleep
# C0 controls except \n and \t, DEL, and C1 controls: terminal escape sequences start here.
_UNSAFE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def make_client() -> SafeClient:
    """The HTTP client sync uses. Module-level so tests can replace it with a fake."""
    return SafeClient()


def make_browser(headless: bool, home: Path) -> Browser:
    """The Chrome session apply uses (profile in <home>/browser). Module-level for tests."""
    return Browser(home / "browser", headless=headless)


class UsageError(ValueError):
    """The command line itself was wrong (argparse); handled as a user error."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(f"{message}. Run 'jobhunt --help' to see the commands.")


@dataclass
class Context:
    """What every command needs: where things live, the JSON switch, and output helpers."""

    home: Path
    json_mode: bool

    @property
    def db_path(self) -> Path:
        return self.home / "jobhunt.db"

    def companies_path(self, args: argparse.Namespace) -> Path:
        explicit = getattr(args, "companies", None)
        return Path(explicit).expanduser() if explicit else self.home / "companies.yaml"

    @property
    def plan_path(self) -> Path:
        return self.home / "plan.json"

    def open_store(self) -> Store:
        return Store(self.db_path)

    def say(self, text: str) -> None:
        """Progress text for a person. Silent with --json: stdout must be one document."""
        if not self.json_mode:
            print(_safe(text), flush=True)

    def emit(self, data: Any, text: str) -> None:
        """Print the result: one JSON document with --json, else the plain text."""
        if self.json_mode:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        elif text:
            print(_safe(text))


def _fail(message: str, error_type: str, json_mode: bool) -> None:
    if json_mode:
        payload = {"error": {"type": error_type, "message": message}}
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
    else:
        print(_safe(message), file=sys.stderr)


# ---- plain-text helpers --------------------------------------------------------------------


def _safe(text: object) -> str:
    """Remove control characters so outside text cannot rewrite the user's terminal."""
    return _UNSAFE.sub("", str(text))


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"{value!r} must be 1 or more")
    return number


def _truncate(text: str, width: int = TITLE_WIDTH) -> str:
    return text if len(text) <= width else text[: width - 3] + "..."


def _table(headers: list[str], rows: list[list[str]]) -> str:
    headers = [_safe(h) for h in headers]
    rows = [[_safe(cell) for cell in row] for row in rows]
    widths = [max(len(str(cell)) for cell in column) for column in zip(headers, *rows, strict=True)]
    lines = [
        "  ".join(cell.ljust(w) for cell, w in zip(line, widths, strict=True)).rstrip()
        for line in [headers, *rows]
    ]
    return "\n".join(lines)


def _positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number") from None
    if not number > 0 or number == float("inf"):
        raise argparse.ArgumentTypeError(f"{value!r} must be more than 0")
    return number


def _int_between(low: int, high: int) -> Callable[[str], int]:
    def parse(value: str) -> int:
        try:
            number = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{value!r} is not a whole number") from None
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f"{value!r} must be from {low} to {high}")
        return number

    return parse


def _read_limited(path: Path, limit: int) -> bytes:
    """Read a small input file once. Raises ValueError (exit 1) if unreadable or too big."""
    try:
        if path.stat().st_size > limit:
            raise ValueError(f"{path.name} is larger than {limit} bytes")
        return path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc


def _job_summary(job: dict[str, Any]) -> dict[str, Any]:
    """A job without its (long) description, for list output."""
    return {k: v for k, v in job.items() if k != "description"}


# ---- commands ------------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace, ctx: Context) -> int:
    if not ctx.home.exists():
        ctx.home.mkdir(mode=0o700, parents=True)
        ctx.home.chmod(0o700)  # mkdir's mode is masked by the umask; be sure
    # An existing folder (e.g. ~/Documents) is not ours: never change its permissions.
    target = ctx.home / "companies.yaml"
    created = not target.exists()
    if created:
        template = resources.files("jobhunt") / "templates" / "companies.yaml"
        target.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
    next_step = "jobhunt companies check"
    if created:
        text = (
            f"Created {target} with a starter list.\n"
            f"Open it, check each company's careers page, then run: {next_step}"
        )
    else:
        text = f"{target} already exists; left it unchanged.\nNext, run: {next_step}"
    ctx.emit(
        {
            "home": str(ctx.home),
            "companies_file": str(target),
            "created": created,
            "next": next_step,
        },
        text,
    )
    return 0


def _load(args: argparse.Namespace, ctx: Context) -> list[Any]:
    path = ctx.companies_path(args)
    if not path.exists():
        raise CompaniesError(f"no companies file at {path}. Run 'jobhunt init' to create one.")
    return load_companies(path)


def cmd_companies_check(args: argparse.Namespace, ctx: Context) -> int:
    companies = _load(args, ctx)
    text = f"OK: {len(companies)} companies in {ctx.companies_path(args)}"
    ctx.emit({"ok": True, "count": len(companies), "companies": [c.name for c in companies]}, text)
    return 0


def cmd_search_sync(args: argparse.Namespace, ctx: Context) -> int:
    companies = _load(args, ctx)
    with ctx.open_store() as store, make_client() as client:
        report = sync(companies, store, client, pause=PAUSE)
    rows = [
        [
            r.company,
            "ok" if r.ok else "FAILED",
            str(r.fetched),
            str(r.new),
            str(r.updated),
            str(r.closed),
            r.error or r.warning or "",
        ]
        for r in report.results
    ]
    text = _table(["COMPANY", "STATUS", "FETCHED", "NEW", "UPDATED", "CLOSED", "NOTE"], rows)
    if report.all_failed:
        text += "\nEvery company failed. Check your internet connection and companies.yaml."
    elif report.any_failed:
        text += "\nSome companies failed; their existing jobs were kept. Run the sync again later."
    ctx.emit({"results": [asdict(r) for r in report.results]}, text)
    if report.all_failed:
        return 3
    return 2 if report.any_failed else 0


def cmd_search_list(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        jobs = store.list_jobs(state=args.state, company=args.company, limit=args.limit)
    if jobs:
        rows = [
            [str(j["id"]), j["state"], j["company"], _truncate(j["title"]), j["location"]]
            for j in jobs
        ]
        text = _table(["ID", "STATE", "COMPANY", "TITLE", "LOCATION"], rows)
    else:
        text = "No jobs found. Run 'jobhunt search sync' to fetch some."
    ctx.emit({"jobs": [_job_summary(j) for j in jobs]}, text)
    return 0


def cmd_job_show(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        job = store.get_job(args.id)
    lines = [
        f"Job {job['id']}: {job['title']}",
        f"  company:  {job['company']} ({job['source']})",
        f"  state:    {job['state']}",
        f"  location: {job['location'] or 'unknown'}",
        f"  remote:   {job['remote'] if job['remote'] is not None else 'unknown'}",
        f"  posted:   {job['posted_at'] or 'unknown'}",
        f"  url:      {job['url']}",
        f"  apply:    {job['apply_url']}",
        "",
        job["description"],
    ]
    ctx.emit({"job": job}, "\n".join(lines))
    return 0


def _move(args: argparse.Namespace, ctx: Context, to_state: str, note: str) -> int:
    with ctx.open_store() as store:
        store.transition(args.id, to_state, note)
    ctx.emit({"id": args.id, "state": to_state}, f"Job {args.id} is now {to_state}.")
    return 0


def cmd_job_pick(args: argparse.Namespace, ctx: Context) -> int:
    return _move(args, ctx, "picked", "picked by user")


def cmd_job_close(args: argparse.Namespace, ctx: Context) -> int:
    return _move(args, ctx, "closed", "closed by user")


def cmd_job_resolve(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        store.resolve_unknown(args.id, args.outcome)  # only from 'unknown'; also fixes send_log
    ctx.emit({"id": args.id, "state": args.outcome}, f"Job {args.id} is now {args.outcome}.")
    return 0


def _company_of(job: dict[str, Any], args: argparse.Namespace, ctx: Context) -> Company:
    """The companies.yaml entry for a job's company, or a clear exit-1 error."""
    for company in _load(args, ctx):
        if company.name == job["company"]:
            return company
    raise CompaniesError(
        f"company {job['company']!r} is no longer in {ctx.companies_path(args)}, so job "
        f"{job['id']} cannot be handled. Add the company back, or close the job with "
        f"'jobhunt job close {job['id']}'."
    )


def cmd_job_retry(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        state = store.state(args.id)
        if state != "rejected":  # picked/needs_info -> preparing is legal, but is not a retry
            raise IllegalTransition(
                f"retry only applies to a rejected job, job {args.id} is {state}"
            )
        store.transition(args.id, "preparing", "retry requested by user")
    next_step = f"jobhunt apply prepare {args.id}"
    ctx.emit(
        {"id": args.id, "state": "preparing", "next": next_step},
        f"Job {args.id} is back to preparing. Next, run: {next_step}",
    )
    return 0


def cmd_job_check(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        job = store.get_job(args.id)
        company = _company_of(job, args, ctx)
        with make_client() as client:
            result = liveness.check(company, job["external_id"], client)
        state = job["state"]
        moved = False
        if result == "closed" and state != "closed" and "closed" in TRANSITIONS[state]:
            store.transition(args.id, "closed", "posting is closed (liveness check)")
            state, moved = "closed", True
    if result == "closed":
        if moved:
            text = f"Job {args.id} ({job['company']}): posting is closed. Moved the job to closed."
        elif state == "closed":
            text = (
                f"Job {args.id} ({job['company']}): posting is closed. The job was already closed."
            )
        else:
            text = (
                f"Job {args.id} ({job['company']}): posting is closed, but the job is "
                f"{state}, which cannot move to closed. Nothing changed."
            )
    elif result == "open":
        text = f"Job {args.id} ({job['company']}): posting is still open."
    else:
        text = (
            f"Job {args.id} ({job['company']}): could not tell (network problem or "
            "unexpected answer). Nothing changed. Try again later."
        )
    ctx.emit({"id": args.id, "company": job["company"], "liveness": result, "state": state}, text)
    return 0


def cmd_answers_set(args: argparse.Namespace, ctx: Context) -> int:
    if args.company and args.job is not None:
        raise ValueError("use either --company or --job, not both")
    if args.company:
        scope, scope_id = "company", args.company
    elif args.job is not None:
        scope, scope_id = "job", str(args.job)
    else:
        scope, scope_id = "global", ""
    with ctx.open_store() as store:
        store.set_answer(args.key, args.value, scope=scope, scope_id=scope_id)
    ctx.emit({"key": args.key, "scope": scope, "scope_id": scope_id}, f"Saved answer '{args.key}'.")
    return 0


def cmd_answers_list(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        answers = store.list_answers()
    if answers:
        rows = [[a["key"], a["scope"], a["scope_id"], a["value"]] for a in answers]
        text = _table(["KEY", "SCOPE", "SCOPE_ID", "VALUE"], rows)
    else:
        text = "No saved answers. Add one with: jobhunt answers set KEY VALUE"
    ctx.emit({"answers": answers}, text)
    return 0


def cmd_answers_pending(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        questions = store.pending_questions()
    if questions:
        rows = [
            [str(q["id"]), q["company"], _truncate(q["title"]), q["question"]] for q in questions
        ]
        text = _table(["QID", "COMPANY", "JOB", "QUESTION"], rows)
        for q in questions:
            if q["suggestion"]:
                text += f"\n  suggestion for {q['id']}: {q['suggestion']}"
        text += "\nAnswer with: jobhunt answers answer QID VALUE [--key K] [--scope S]"
        if any(q["suggestion"] for q in questions):
            text += "\nOr accept a suggestion with: jobhunt answers accept QID"
    else:
        text = "No pending questions."
    ctx.emit({"questions": questions}, text)
    return 0


def cmd_answers_answer(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        store.answer_question(args.qid, args.value, key=args.key, scope=args.scope)
    ctx.emit({"question_id": args.qid}, f"Answered question {args.qid}.")
    return 0


def cmd_answers_accept(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        store.accept_suggestion(args.qid)
    ctx.emit({"question_id": args.qid}, f"Accepted the suggestion for question {args.qid}.")
    return 0


def cmd_profile_import(args: argparse.Namespace, ctx: Context) -> int:
    info = import_resume(Path(args.file).expanduser(), ctx.home)
    next_step = "jobhunt profile show"
    ctx.emit(
        {"resume": str(info.original), "text": str(info.text_path), "chars": info.chars},
        f"Imported {info.original} ({info.chars} characters of text).\nNext, run: {next_step}",
    )
    return 0


def cmd_profile_show(args: argparse.Namespace, ctx: Context) -> int:
    try:
        path = resume_file(ctx.home)
        chars = len(resume_text(ctx.home))
    except ProfileError:
        raise ProfileError("no resume imported yet. Run: jobhunt profile import FILE") from None
    with ctx.open_store() as store:
        saved = {a["key"] for a in store.list_answers() if a["scope"] == "global"}
    missing = [{"key": k, "question": q} for k, q in COMMON_KEYS if k not in saved]
    lines = [f"Resume: {path} ({chars} characters)"]
    if missing:
        lines.append(f"{len(missing)} common answers still missing:")
        lines.append(_table(["KEY", "QUESTION"], [[m["key"], m["question"]] for m in missing]))
        lines.append("Save one with: jobhunt answers set KEY VALUE")
    else:
        lines.append("All common answers are saved.")
    ctx.emit({"resume": str(path), "chars": chars, "missing": missing}, "\n".join(lines))
    return 0


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)  # a pre-existing file keeps its old mode otherwise
        handle.write(data)


def cmd_plan_set(args: argparse.Namespace, ctx: Context) -> int:
    src = Path(args.file).expanduser()
    # Read ONCE: we validate and store exactly these bytes, even if the file changes after.
    try:
        data = _read_limited(src, MAX_PLAN_FILE_BYTES)
        text = data.decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise PlanError(f"cannot read {src}: {exc}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PlanError(f"{src.name} is not valid JSON: {exc}") from exc
    plan = parse_plan(raw)  # raises PlanError naming the bad path
    try:
        if not ctx.home.exists():
            ctx.home.mkdir(mode=0o700, parents=True)
            ctx.home.chmod(0o700)
        _write_private(ctx.plan_path, data)
    except OSError as exc:
        raise PlanError(f"cannot save the plan to {ctx.plan_path}: {exc}") from exc
    next_step = "jobhunt search rank"
    ctx.emit(
        {"plan": str(ctx.plan_path), "nodes": len(plan.nodes), "next": next_step},
        f"Saved the plan ({len(plan.nodes)} nodes) to {ctx.plan_path}.\nNext, run: {next_step}",
    )
    return 0


def _saved_plan(ctx: Context) -> Plan:
    if not ctx.plan_path.exists():
        raise PlanError("no plan saved yet. Run: jobhunt plan set FILE")
    return load_plan(ctx.plan_path)


def cmd_plan_show(args: argparse.Namespace, ctx: Context) -> int:
    plan = _saved_plan(ctx)
    lines = [f"Plan in {ctx.plan_path}", "", "Nodes:"]
    lines.append(
        _table(
            ["NODE", "WEIGHT", "PHRASES"],
            [[n.id, f"{n.weight:g}", ", ".join(n.phrases)] for n in plan.nodes],
        )
    )
    if plan.demote:
        lines += ["", "Demote (phrase in the title lowers the score):"]
        lines += [f"  {d.phrase}: x{d.factor:g}" for d in plan.demote]
    f = plan.filters
    lines += ["", "Filters:"]
    lines.append(f"  locations:     {', '.join(f.locations) or '(any)'}")
    lines.append(f"  exclude_title: {', '.join(f.exclude_title) or '(none)'}")
    lines.append(f"  max_age_days:  {f.max_age_days if f.max_age_days is not None else '(any)'}")
    ctx.emit({"plan": asdict(plan)}, "\n".join(lines))
    return 0


def cmd_search_rank(args: argparse.Namespace, ctx: Context) -> int:
    plan = _saved_plan(ctx)
    with ctx.open_store() as store:
        jobs = store.list_jobs(limit=ALL_JOBS)
    ranked = rank(jobs, plan, now=utcnow(), top=args.top)
    by_id = {j["id"]: j for j in jobs}
    items = [
        {
            "id": r.job_id,
            "score": round(r.score, 2),
            "company": by_id[r.job_id]["company"],
            "title": by_id[r.job_id]["title"],
            "matched": r.matched,
        }
        for r in ranked
    ]
    if items:
        rows = [
            [
                str(i["id"]),
                f"{i['score']:.2f}",
                i["company"],
                _truncate(i["title"]),
                ", ".join(f"{node}={phrase}" for node, phrase in i["matched"].items()),
            ]
            for i in items
        ]
        text = _table(["ID", "SCORE", "COMPANY", "TITLE", "MATCHED"], rows)
        text += "\nRead a job with: jobhunt job show ID"
    else:
        text = "No jobs match the plan. Run 'jobhunt search sync', or loosen the plan."
    ctx.emit({"ranked": items}, text)
    return 0


def _parse_scores(path: Path) -> list[tuple[int, int, str]]:
    """Check the score file against the spec format. Raises ValueError naming the bad path."""
    raw = _read_limited(path, MAX_SCORE_FILE_BYTES)
    try:
        data = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path.name} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"scores"}:
        raise ValueError('scores file must be an object like {"scores": [...]}')
    entries = data["scores"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_SCORES:
        raise ValueError(f"scores: must be a list of 1 to {MAX_SCORES} entries")
    out: list[tuple[int, int, str]] = []
    seen: set[int] = set()
    for i, entry in enumerate(entries):
        where = f"scores[{i}]"
        if not isinstance(entry, dict) or set(entry) != {"job_id", "score", "reason"}:
            raise ValueError(f"{where}: must be an object with exactly job_id, score and reason")
        job_id, score, reason = entry["job_id"], entry["score"], entry["reason"]
        if type(job_id) is not int:
            raise ValueError(f"{where}.job_id: must be an integer, got {job_id!r}")
        if job_id in seen:
            raise ValueError(f"{where}.job_id: job {job_id} appears twice")
        seen.add(job_id)
        if type(score) is not int or not 1 <= score <= 5:
            raise ValueError(f"{where}.score: must be an integer from 1 to 5, got {score!r}")
        if not isinstance(reason, str) or not REASON_MIN <= len(reason.strip()) <= REASON_MAX:
            raise ValueError(
                f"{where}.reason: must be text of {REASON_MIN} to {REASON_MAX} characters"
            )
        out.append((job_id, score, reason.strip()))
    return out


def cmd_score_save(args: argparse.Namespace, ctx: Context) -> int:
    scores = _parse_scores(Path(args.file).expanduser())
    with ctx.open_store() as store:
        saved = store.save_scores(scores)
    next_step = "jobhunt search list --state scored"
    ctx.emit(
        {"saved": saved, "next": next_step},
        f"Saved {saved} scores; those jobs are now scored.\nNext, run: {next_step}",
    )
    return 0


# ---- apply and auto --------------------------------------------------------------------------


def _field_dict(f: FormField) -> dict[str, Any]:
    return {
        "key": f.key,
        "kind": f.kind,
        "label": f.label,
        "required": f.required,
        "options": list(f.options),
        "multiple": f.multiple,
    }


def _fields_table(fields: Sequence[FormField]) -> str:
    rows = [
        [f.key, f.kind, "yes" if f.required else "no", f.label, " | ".join(f.options)]
        for f in fields
    ]
    return _table(["KEY", "KIND", "REQUIRED", "LABEL", "OPTIONS"], rows)


def cmd_apply_prepare(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        company = _company_of(store.get_job(args.id), args, ctx)
        with make_client() as client:
            result = apply.prepare(
                store, ctx.home, company, args.id, client, lambda: make_browser(True, ctx.home)
            )
    lines = [result.message, *(f"warning: {w}" for w in result.warnings)]
    if result.fields:
        lines += ["", _fields_table(result.fields)]
    ctx.emit(
        {
            "job_id": result.job_id,
            "state": result.state,
            "message": result.message,
            "warnings": list(result.warnings),
            "fields": [_field_dict(f) for f in result.fields],
        },
        "\n".join(lines),
    )
    return 0


def cmd_apply_map(args: argparse.Namespace, ctx: Context) -> int:
    path = Path(args.file).expanduser()
    raw = _read_limited(path, MAX_MAPPING_FILE_BYTES)  # read once; this is what gets validated
    try:
        mapping = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path.name} is not valid JSON: {exc}") from exc
    with ctx.open_store() as store:
        result = apply.apply_mapping(store, args.id, mapping)
        wanted = set(result.question_ids)
        questions = [q for q in store.pending_questions() if q["id"] in wanted]
    lines = [result.message]
    if questions:
        rows = [[str(q["id"]), q["field_label"], q["question"]] for q in questions]
        lines += ["", _table(["QID", "FIELD", "QUESTION"], rows)]
        for q in questions:
            if q["suggestion"]:
                lines.append(f"  suggestion for {q['id']}: {q['suggestion']}")
    ctx.emit(
        {
            "job_id": result.job_id,
            "state": result.state,
            "message": result.message,
            "questions": questions,
        },
        "\n".join(lines),
    )
    return 0


def _fill_phase(
    store: Store, ctx: Context, job_id: int, browser: Any
) -> tuple[apply.FillResult, dict[str, Any]]:
    filled = apply.fill(store, ctx.home, job_id, browser)
    reasons = {o.key: o.reason for o in filled.outcomes if not o.ok}
    payload: dict[str, Any] = {
        "job_id": job_id,
        "filled_state": filled.state,
        "form_changed": filled.form_changed,
        "manual_fields": [
            {**_field_dict(f), "reason": reasons.get(f.key, "")} for f in filled.manual_fields
        ],
        "checks": [],
        "mode": None,
        "sent": False,
        "verdict": None,
        "evidence": None,
    }
    ctx.say(filled.message)
    if filled.manual_fields:
        rows = [[f.key, f.label, reasons.get(f.key, "")] for f in filled.manual_fields]
        ctx.say(_table(["FIELD", "LABEL", "WHY"], rows))
    return filled, payload


def _run_fill(args: argparse.Namespace, ctx: Context, *, auto: bool) -> int:
    evidence_dir = ctx.home / "evidence"
    with ctx.open_store() as store:
        job = store.get_job(args.id)  # UnknownJob and wrong state are refused before Chrome opens
        companies = _load(args, ctx) if auto else []
        if job["state"] != "preparing":
            raise ApplyError(
                f"job {args.id} is {job['state']!r}: fill only a job that is 'preparing' "
                f"(run 'jobhunt apply prepare {args.id}' and 'apply map' first)"
            )
        with make_browser(False, ctx.home) as browser:  # ONE visible browser for the command
            filled, payload = _fill_phase(store, ctx, args.id, browser)
            if filled.state != "ready":
                payload |= {"state": store.state(args.id), "message": filled.message}
                ctx.emit(payload, "")  # plain text was already printed above
                return 0
            gate_result = None
            if auto:
                if filled.snapshot is None:
                    raise ApplyError("the fill returned no live form snapshot: nothing was sent")
                gate_result = gate.evaluate(
                    store,
                    args.id,
                    companies=companies,
                    live=filled.snapshot,
                    outcomes=list(filled.outcomes),
                    now=utcnow(),
                )
                payload["checks"] = [
                    {"name": c.name, "ok": c.ok, "detail": c.detail} for c in gate_result.checks
                ]
                rows = [[c.name, "ok" if c.ok else "FAILED", c.detail] for c in gate_result.checks]
                ctx.say(_table(["CHECK", "RESULT", "DETAIL"], rows))
                if not gate_result.passed:
                    ctx.say(
                        "Auto mode is not allowed for this job; the form is filled, so you can "
                        "click Submit yourself."
                    )
            if gate_result is not None and gate_result.passed:
                payload["mode"] = "auto"
                sent = apply.send_auto(store, args.id, browser, gate_result, evidence_dir)
            else:
                payload["mode"] = "review"
                minutes = args.timeout
                ctx.say(
                    "Check the form in the Chrome window and click Submit yourself. "
                    f"Waiting up to {minutes:g} minutes..."
                )
                sent = apply.send_review(store, args.id, browser, minutes * 60, evidence_dir)
        payload |= {
            "state": store.state(args.id),
            "message": sent.message,
            "sent": sent.sent,
            "verdict": sent.verdict,
            "evidence": sent.evidence,
        }
    lines = [f"Verdict: {sent.verdict}"] if sent.sent else []
    lines.append(sent.message)
    if sent.evidence:
        lines.append(f"Evidence saved: {sent.evidence}")
    ctx.emit(payload, "\n".join(lines))
    return 0


def cmd_apply_fill(args: argparse.Namespace, ctx: Context) -> int:
    return _run_fill(args, ctx, auto=False)


def cmd_apply_auto(args: argparse.Namespace, ctx: Context) -> int:
    return _run_fill(args, ctx, auto=True)


def _int_setting(store: Store, key: str, default: int) -> int:
    """The same reading rule as the gate: a missing or malformed value means the default."""
    raw = store.get_setting(key)
    try:
        return default if raw is None else int(raw.strip())
    except ValueError:
        return default


def _require_typed_phrase(ctx: Context, what: str) -> None:
    """Raising the risk needs a person typing the phrase at a terminal (a speed bump)."""
    if ctx.json_mode or not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError(
            f"{what} must be done by you, typing in your own terminal (not with --json, "
            "not from a script or an AI agent). Nothing changed."
        )
    typed = input(f"{what}.\nTo confirm, type exactly: {AUTO_PHRASE}\n> ")
    if typed != AUTO_PHRASE:
        raise ValueError("That was not the exact phrase. Nothing changed.")


def cmd_auto_status(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        mode = store.get_setting("auto_mode", "off")
        min_score = _int_setting(store, "auto_min_score", gate.AUTO_MIN_SCORE_DEFAULT)
        cap = _int_setting(store, "daily_cap", gate.DAILY_CAP_DEFAULT)
        sent_today = store.sends_since(gate.start_of_today_utc(utcnow()))
        proven = {p: store.verified_review_sends(p) for p in PLATFORMS}
    lines = [
        f"auto mode:          {mode}",
        f"minimum score:      {min_score}",
        f"daily cap:          {cap} ({sent_today} sent today, UTC)",
        f"verified review sends (auto needs {gate.PROVEN_REVIEW_SENDS} per platform):",
        *(f"  {p}: {n}" for p, n in proven.items()),
    ]
    ctx.emit(
        {
            "auto_mode": mode,
            "auto_min_score": min_score,
            "daily_cap": cap,
            "sent_today": sent_today,
            "proven_needed": gate.PROVEN_REVIEW_SENDS,
            "verified_review_sends": proven,
        },
        "\n".join(lines),
    )
    return 0


def cmd_auto_off(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        store.set_setting("auto_mode", "off")  # lowering risk is always allowed
    ctx.emit({"auto_mode": "off"}, "Auto mode is off.")
    return 0


def cmd_auto_on(args: argparse.Namespace, ctx: Context) -> int:
    _require_typed_phrase(ctx, "Turning auto mode on lets jobhunt send applications without you")
    with ctx.open_store() as store:
        store.set_setting("auto_mode", "on")
    ctx.emit({"auto_mode": "on"}, "Auto mode is on. Turn it off any time with: jobhunt auto off")
    return 0


def cmd_auto_set_cap(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        current = _int_setting(store, "daily_cap", gate.DAILY_CAP_DEFAULT)
        if args.cap > current:  # a higher cap is MORE risk
            _require_typed_phrase(ctx, f"Raising the daily cap from {current} to {args.cap}")
        store.set_setting("daily_cap", str(args.cap))
    ctx.emit({"daily_cap": args.cap}, f"Daily cap is now {args.cap}.")
    return 0


def cmd_auto_set_min_score(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        current = _int_setting(store, "auto_min_score", gate.AUTO_MIN_SCORE_DEFAULT)
        if args.score < current:  # a lower bar is MORE risk
            _require_typed_phrase(ctx, f"Lowering the minimum score from {current} to {args.score}")
        store.set_setting("auto_min_score", str(args.score))
    ctx.emit({"auto_min_score": args.score}, f"Minimum score for auto mode is now {args.score}.")
    return 0


def cmd_history(args: argparse.Namespace, ctx: Context) -> int:
    with ctx.open_store() as store:
        if args.id is not None:
            store.get_job(args.id)  # raises UnknownJob for a bad id
        rows = store.history(args.id, args.limit)
    rows.reverse()  # the store returns newest first; people read history oldest first
    if rows:
        table = [
            [r["at"], str(r["job_id"]), f"{r['from_state'] or '-'} -> {r['to_state']}", r["note"]]
            for r in rows
        ]
        text = _table(["AT", "JOB", "CHANGE", "NOTE"], table)
    else:
        text = "No history yet."
    ctx.emit({"history": rows}, text)
    return 0


Command = Callable[[argparse.Namespace, Context], int]

DISPATCH: dict[tuple[str, str | None], Command] = {
    ("init", None): cmd_init,
    ("companies", "check"): cmd_companies_check,
    ("search", "sync"): cmd_search_sync,
    ("search", "list"): cmd_search_list,
    ("job", "show"): cmd_job_show,
    ("job", "pick"): cmd_job_pick,
    ("job", "close"): cmd_job_close,
    ("job", "resolve"): cmd_job_resolve,
    ("job", "check"): cmd_job_check,
    ("job", "retry"): cmd_job_retry,
    ("answers", "set"): cmd_answers_set,
    ("answers", "list"): cmd_answers_list,
    ("answers", "pending"): cmd_answers_pending,
    ("answers", "answer"): cmd_answers_answer,
    ("answers", "accept"): cmd_answers_accept,
    ("profile", "import"): cmd_profile_import,
    ("profile", "show"): cmd_profile_show,
    ("plan", "set"): cmd_plan_set,
    ("plan", "show"): cmd_plan_show,
    ("search", "rank"): cmd_search_rank,
    ("score", "save"): cmd_score_save,
    ("apply", "prepare"): cmd_apply_prepare,
    ("apply", "map"): cmd_apply_map,
    ("apply", "fill"): cmd_apply_fill,
    ("apply", "auto"): cmd_apply_auto,
    ("auto", "status"): cmd_auto_status,
    ("auto", "on"): cmd_auto_on,
    ("auto", "off"): cmd_auto_off,
    ("auto", "set-cap"): cmd_auto_set_cap,
    ("auto", "set-min-score"): cmd_auto_set_min_score,
    ("history", None): cmd_history,
}


# ---- parser --------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="jobhunt", description="Find jobs on trusted boards and track them.")
    parser.add_argument("--home", help=f"data folder (env JOBHUNT_HOME, default {DEFAULT_HOME})")
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    top = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    top.add_parser("init", help="create the home folder and a starter companies.yaml")

    companies = top.add_parser("companies", help="the trusted employer list")
    c_sub = companies.add_subparsers(dest="sub", required=True, metavar="SUBCOMMAND")
    check = c_sub.add_parser("check", help="validate companies.yaml")
    check.add_argument("--companies", help="path to a companies file")

    search = top.add_parser("search", help="find jobs")
    s_sub = search.add_subparsers(dest="sub", required=True, metavar="SUBCOMMAND")
    sync_p = s_sub.add_parser("sync", help="fetch every trusted board")
    sync_p.add_argument("--companies", help="path to a companies file")
    list_p = s_sub.add_parser("list", help="list stored jobs")
    list_p.add_argument("--state", choices=get_args(State))
    list_p.add_argument("--company")
    list_p.add_argument("--limit", type=_positive_int, default=50)

    rank_p = s_sub.add_parser("rank", help="rank stored jobs against the saved plan")
    rank_p.add_argument("--top", type=_positive_int, default=50)

    job = top.add_parser("job", help="look at and update one job")
    j_sub = job.add_subparsers(dest="sub", required=True, metavar="SUBCOMMAND")
    for name, help_text in (
        ("show", "show one job"),
        ("pick", "mark a found or scored job as picked"),
        ("close", "you are not interested in this job"),
    ):
        j_sub.add_parser(name, help=help_text).add_argument("id", type=int)
    resolve = j_sub.add_parser("resolve", help="record the outcome of an 'unknown' job")
    resolve.add_argument("id", type=int)
    resolve.add_argument("outcome", choices=["submitted", "rejected"])

    job_check = j_sub.add_parser("check", help="is the posting still open? closes it if not")
    job_check.add_argument("id", type=int)
    job_check.add_argument("--companies", help="path to a companies file")

    retry = j_sub.add_parser("retry", help="try again after the site rejected the application")
    retry.add_argument("id", type=int)

    answers = top.add_parser("answers", help="reusable answers and pending questions")
    a_sub = answers.add_subparsers(dest="sub", required=True, metavar="SUBCOMMAND")
    set_p = a_sub.add_parser("set", help="save an answer")
    set_p.add_argument("key")
    set_p.add_argument("value")
    group = set_p.add_mutually_exclusive_group()
    group.add_argument("--company", help="only for this company")
    group.add_argument("--job", type=int, help="only for this job id")
    a_sub.add_parser("list", help="list saved answers")
    a_sub.add_parser("pending", help="list questions waiting for you")
    answer = a_sub.add_parser("answer", help="answer a pending question")
    answer.add_argument("qid", type=int)
    answer.add_argument("value")
    answer.add_argument("--key", help="answer key (default: the question's own hint)")
    answer.add_argument("--scope", choices=["global", "company", "job"])
    accept = a_sub.add_parser("accept", help="accept the suggested answer to a question")
    accept.add_argument("qid", type=int)

    profile = top.add_parser("profile", help="your resume and common answers")
    p_sub = profile.add_subparsers(dest="sub", required=True, metavar="SUBCOMMAND")
    p_sub.add_parser("import", help="import a resume (.pdf .docx .txt .md)").add_argument("file")
    p_sub.add_parser("show", help="the resume and which common answers are missing")

    plan = top.add_parser("plan", help="the search plan the AI writes")
    pl_sub = plan.add_subparsers(dest="sub", required=True, metavar="SUBCOMMAND")
    pl_sub.add_parser("set", help="validate and save a plan file").add_argument("file")
    pl_sub.add_parser("show", help="show the saved plan")

    score = top.add_parser("score", help="save AI scores for jobs")
    sc_sub = score.add_subparsers(dest="sub", required=True, metavar="SUBCOMMAND")
    sc_sub.add_parser("save", help="save scores from a JSON file").add_argument("file")

    apply_p = top.add_parser("apply", help="prepare, map and fill an application form")
    ap_sub = apply_p.add_subparsers(dest="sub", required=True, metavar="SUBCOMMAND")
    prepare_p = ap_sub.add_parser("prepare", help="read the form and list its fields")
    prepare_p.add_argument("id", type=int)
    prepare_p.add_argument("--companies", help="path to a companies file")
    map_p = ap_sub.add_parser("map", help="save the field mapping from a JSON file")
    map_p.add_argument("id", type=int)
    map_p.add_argument("file")
    fill_p = ap_sub.add_parser("fill", help="fill the form, then YOU click Submit in the window")
    auto_p = ap_sub.add_parser("auto", help="fill, run the gate checks, send only if all pass")
    for p in (fill_p, auto_p):
        p.add_argument("id", type=int)
        p.add_argument(
            "--timeout",
            type=_positive_float,
            default=DEFAULT_TIMEOUT_MINUTES,
            metavar="MIN",
            help="minutes to wait for you (default 30)",
        )
    auto_p.add_argument("--companies", help="path to a companies file")

    auto = top.add_parser("auto", help="auto mode settings (raising risk needs your terminal)")
    au_sub = auto.add_subparsers(dest="sub", required=True, metavar="SUBCOMMAND")
    au_sub.add_parser("status", help="settings and verified review sends")
    au_sub.add_parser("on", help="turn auto mode on (typed phrase, terminal only)")
    au_sub.add_parser("off", help="turn auto mode off")
    cap_p = au_sub.add_parser("set-cap", help="daily cap; raising it needs your terminal")
    cap_p.add_argument("cap", type=_int_between(*CAP_RANGE))
    ms_p = au_sub.add_parser("set-min-score", help="minimum score; lowering needs your terminal")
    ms_p.add_argument("score", type=_int_between(*MIN_SCORE_RANGE))

    history = top.add_parser("history", help="state changes, oldest first")
    history.add_argument("id", nargs="?", type=int)
    history.add_argument("--limit", type=_positive_int, default=100)
    return parser


# ---- entry point ---------------------------------------------------------------------------


def _error_message(exc: Exception) -> str:
    if isinstance(exc, UnknownJob):
        return f"no job with id {exc.args[0]}. Run 'jobhunt search list' to see job ids."
    if isinstance(exc, IllegalTransition):
        return f"Not allowed: {exc}. Nothing changed. Run 'jobhunt job show ID' to see the state."
    return str(exc)


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in argv  # also right for usage errors, before parsing finishes
    try:
        args = build_parser().parse_args(argv)
        home = args.home or os.environ.get("JOBHUNT_HOME") or DEFAULT_HOME
        ctx = Context(home=Path(home).expanduser(), json_mode=args.json)
        return DISPATCH[(args.command, getattr(args, "sub", None))](args, ctx)
    except (
        ApplyError,
        BlockedURL,
        BrowserError,
        CompaniesError,
        GateClosed,
        IllegalTransition,
        PlanError,
        ProfileError,
        SensitiveAnswer,
        UnknownJob,
        ValueError,
    ) as exc:
        _fail(_error_message(exc), type(exc).__name__, json_mode)
        return 1


if __name__ == "__main__":
    sys.exit(main())
