"""The master resume and one tailored resume per job (spec section 16).

The master is the user's approved source of truth. A tailored resume (a "variant") may only
pick, order and reword what the master already says. The code checks what it can: every number
and every capitalised name or tool in a reworded line must already exist in the facts it cites.
It cannot judge meaning, so the user reviews every reworded line before a variant is approved.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from jobhunt import profile

MASTER_NAME = "master.json"
PENDING_NAME = "master.pending.json"
HISTORY_DIR = "master-history"
VARIANTS_DIR = "variants"
VARIANT_NAME = "variant.json"

_ID_RE = re.compile(r"[a-z0-9_]{1,40}")
_MAX_SECTIONS = 12
_MAX_ENTRIES = 30
_MAX_BULLETS = 12
_MAX_SKILLS = 80
_MAX_SKILL_CHARS = 50
_MAX_SUMMARY = 600
_BULLET_MIN, _BULLET_MAX = 10, 400
_VARIANT_MAX_BULLETS = 40
_VARIANT_MAX_SKILLS = 15
_MAX_PROBLEMS = 20

_MASTER_KEYS = frozenset(("version", "name", "contact", "summary", "skills", "sections"))
_SECTION_KEYS = frozenset(("id", "title", "entries"))
_ENTRY_KEYS = frozenset(("id", "heading", "subheading", "dates", "bullets"))
_BULLET_KEYS = frozenset(("id", "text"))
_VARIANT_KEYS = frozenset(("version", "job_id", "summary", "skills", "sections"))
_VSECTION_KEYS = frozenset(("id", "entries"))
_VENTRY_KEYS = frozenset(("id", "bullets"))
_VBULLET_KEYS = frozenset(("from", "text"))

_WORD = re.compile(r"[A-Za-z0-9$][A-Za-z0-9$%+#.'’]*")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_DIGIT_COMMA = re.compile(r"(?<=\d),(?=\d)")
_NOT_CLAIMS = frozenset(("i", "i'm", "i've", "i'd", "i’m", "i’ve", "i’d"))


class MasterError(ValueError):
    """A master or tailored resume breaks a rule, or a needed file is missing."""


# ---- reading facts out of text ------------------------------------------------------------


def _tokens(text: str) -> list[str]:
    """Words of `text` in order: lowercased, trailing dots removed, digit commas dropped."""
    out = []
    for match in _WORD.finditer(_DIGIT_COMMA.sub("", text)):
        out.append(match.group().rstrip(".'’"))
    return [t for t in out if t]


def all_tokens(text: str) -> set[str]:
    """Every word in `text`, lowercased. This is what a claim is checked against."""
    return {t.lower() for t in _tokens(text)}


def claim_tokens(text: str) -> set[str]:
    """The words that make a checkable claim: numbers, acronyms, and capitalised names or tools.

    A capitalised word at the start of a sentence is ordinary grammar, so it is not a claim
    (unless it is an acronym such as SQL). Everything returned is lowercased.
    """
    found: set[str] = set()
    for sentence in _SENTENCE_END.split(_DIGIT_COMMA.sub("", text)):
        for index, match in enumerate(_WORD.finditer(sentence)):
            word = match.group().rstrip(".'’")
            if not word or word.lower() in _NOT_CLAIMS:
                continue
            has_digit = any(ch.isdigit() for ch in word)
            has_upper = any(ch.isupper() for ch in word)
            acronym = len(word) > 1 and word.isupper()
            if has_digit or acronym or (has_upper and index > 0):
                found.add(word.lower())
    return found


# ---- small validators ---------------------------------------------------------------------


def _need(cond: bool, where: str, message: str) -> None:
    if not cond:
        raise MasterError(f"{where}: {message}")


def _check_keys(where: str, data: dict[str, Any], allowed: frozenset[str]) -> None:
    extra = sorted(set(data) - allowed)
    _need(not extra, where, f"unknown key(s) {', '.join(extra)}")


def _text(where: str, value: Any, low: int, high: int) -> str:
    _need(isinstance(value, str), where, f"must be text, got {type(value).__name__}")
    text = value.strip()
    _need(low <= len(text) <= high, where, f"must be {low} to {high} characters, got {len(text)}")
    _need("\x00" not in text, where, "contains a control character")
    return text


def _list(where: str, value: Any, low: int, high: int) -> list[Any]:
    _need(isinstance(value, list), where, f"must be a list, got {type(value).__name__}")
    _need(low <= len(value) <= high, where, f"must have {low} to {high} entries, got {len(value)}")
    return value


def _dict(where: str, value: Any) -> dict[str, Any]:
    _need(isinstance(value, dict), where, f"must be an object, got {type(value).__name__}")
    return value


def _ident(where: str, value: Any, seen: set[str]) -> str:
    _need(
        isinstance(value, str) and _ID_RE.fullmatch(value) is not None,
        where,
        f"{value!r} must be 1-40 characters of a-z, 0-9 or underscore",
    )
    _need(value not in seen, where, f"duplicate id {value!r}")
    seen.add(value)
    return str(value)


# ---- the master ---------------------------------------------------------------------------


def parse_master(data: Any) -> dict[str, Any]:
    """Validate decoded JSON, return the clean master. Raises MasterError on the first problem."""
    top = _dict("master", data)
    _check_keys("master", top, _MASTER_KEYS)
    for key in ("version", "name", "skills", "sections"):
        _need(key in top, key, "missing required field")
    _need(top["version"] == 1 and type(top["version"]) is int, "version", "must be the integer 1")
    clean: dict[str, Any] = {"version": 1, "name": _text("name", top["name"], 1, 100)}
    clean["contact"] = _text("contact", top.get("contact", ""), 0, 200)
    clean["summary"] = _text("summary", top.get("summary", ""), 0, _MAX_SUMMARY)
    skills = _list("skills", top["skills"], 0, _MAX_SKILLS)
    clean["skills"] = [_text(f"skills[{i}]", s, 1, _MAX_SKILL_CHARS) for i, s in enumerate(skills)]
    _need(
        len({s.lower() for s in clean["skills"]}) == len(clean["skills"]),
        "skills",
        "a skill appears twice",
    )

    seen: set[str] = set()
    sections = []
    for i, raw_section in enumerate(_list("sections", top["sections"], 1, _MAX_SECTIONS)):
        where = f"sections[{i}]"
        section = _dict(where, raw_section)
        _check_keys(where, section, _SECTION_KEYS)
        for key in ("id", "title", "entries"):
            _need(key in section, f"{where}.{key}", "missing required field")
        entries = []
        sid = _ident(f"{where}.id", section["id"], seen)
        title = _text(f"{where}.title", section["title"], 1, 60)
        for j, raw_entry in enumerate(
            _list(f"{where}.entries", section["entries"], 0, _MAX_ENTRIES)
        ):
            ewhere = f"{where}.entries[{j}]"
            entry = _dict(ewhere, raw_entry)
            _check_keys(ewhere, entry, _ENTRY_KEYS)
            for key in ("id", "heading", "bullets"):
                _need(key in entry, f"{ewhere}.{key}", "missing required field")
            eid = _ident(f"{ewhere}.id", entry["id"], seen)
            bullets = []
            raw_bullets = _list(f"{ewhere}.bullets", entry["bullets"], 0, _MAX_BULLETS)
            for k, raw_bullet in enumerate(raw_bullets):
                bwhere = f"{ewhere}.bullets[{k}]"
                bullet = _dict(bwhere, raw_bullet)
                _check_keys(bwhere, bullet, _BULLET_KEYS)
                for key in ("id", "text"):
                    _need(key in bullet, f"{bwhere}.{key}", "missing required field")
                bullets.append(
                    {
                        "id": _ident(f"{bwhere}.id", bullet["id"], seen),
                        "text": _text(f"{bwhere}.text", bullet["text"], _BULLET_MIN, _BULLET_MAX),
                    }
                )
            entries.append(
                {
                    "id": eid,
                    "heading": _text(f"{ewhere}.heading", entry["heading"], 1, 160),
                    "subheading": _text(
                        f"{ewhere}.subheading", entry.get("subheading", ""), 0, 160
                    ),
                    "dates": _text(f"{ewhere}.dates", entry.get("dates", ""), 0, 60),
                    "bullets": bullets,
                }
            )
        sections.append({"id": sid, "title": title, "entries": entries})
    clean["sections"] = sections
    return clean


def master_strings(master: dict[str, Any]) -> list[tuple[str, str, bool]]:
    """Every text in the master as (where, text, strict). Strict ones are checked word for word."""
    out: list[tuple[str, str, bool]] = [
        ("name", master["name"], True),
        ("contact", master["contact"], True),
        ("summary", master["summary"], False),
    ]
    for i, section in enumerate(master["sections"]):
        out.append((f"sections[{i}].title", section["title"], False))
        for j, entry in enumerate(section["entries"]):
            base = f"sections[{i}].entries[{j}]"
            out.append((f"{base}.heading", entry["heading"], False))
            out.append((f"{base}.subheading", entry["subheading"], False))
            out.append((f"{base}.dates", entry["dates"], False))
            for k, bullet in enumerate(entry["bullets"]):
                out.append((f"{base}.bullets[{k}].text", bullet["text"], False))
    return out


def check_grounded(master: dict[str, Any], resume: str) -> list[str]:
    """Problems where the master says something the resume text does not (empty means fine)."""
    known = all_tokens(resume)
    squashed = " ".join(resume.lower().split())
    problems = []
    for where, text, strict in master_strings(master):
        wanted = all_tokens(text) if strict else claim_tokens(text)
        problems += [
            f"{where}: {tok!r} is not in your resume" for tok in sorted(wanted - known) if tok
        ]
    for i, skill in enumerate(master["skills"]):
        if " ".join(skill.lower().split()) not in squashed:
            problems.append(f"skills[{i}]: {skill!r} is not in your resume")
    return problems


def _index(master: dict[str, Any] | None) -> dict[str, str]:
    """Flatten a master to {key: text} so two masters can be compared by id."""
    if master is None:
        return {}
    flat = {"name": master["name"], "contact": master["contact"], "summary": master["summary"]}
    for skill in master["skills"]:
        flat[f"skill:{skill.lower()}"] = skill
    for section in master["sections"]:
        flat[f"section:{section['id']}"] = section["title"]
        for entry in section["entries"]:
            parts = (entry["heading"], entry["subheading"], entry["dates"])
            flat[f"entry:{entry['id']}"] = " | ".join(p for p in parts if p)
            for bullet in entry["bullets"]:
                flat[f"bullet:{bullet['id']}"] = bullet["text"]
    return flat


def diff_master(old: dict[str, Any] | None, new: dict[str, Any]) -> list[str]:
    """Plain lines saying what is added (+), removed (-) or changed (~) between two masters."""
    before, after = _index(old), _index(new)
    lines = []
    for key in [*after, *(k for k in before if k not in after)]:
        was, now = before.get(key) or "", after.get(key) or ""
        label = key.replace(":", " ")
        if was == now:
            continue
        if not was:
            lines.append(f"+ {label}: {now}")
        elif not now:
            lines.append(f"- {label}: {was}")
        else:
            lines.append(f"~ {label}:\n    was: {was}\n    now: {now}")
    return lines


def format_master(master: dict[str, Any]) -> str:
    """The master as readable text, for `resume master-show`."""
    lines = [master["name"]]
    if master["contact"]:
        lines.append(master["contact"])
    if master["summary"]:
        lines += ["", master["summary"]]
    lines += ["", "Skills: " + ", ".join(master["skills"])]
    for section in master["sections"]:
        lines += ["", f"{section['title']} [{section['id']}]"]
        for entry in section["entries"]:
            head = " | ".join(
                p for p in (entry["heading"], entry["subheading"], entry["dates"]) if p
            )
            lines.append(f"  {head} [{entry['id']}]")
            lines += [f"    - {b['text']} [{b['id']}]" for b in entry["bullets"]]
    return "\n".join(lines)


# ---- files --------------------------------------------------------------------------------


def _profile_dir(home: Path) -> Path:
    return Path(home) / "profile"


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)  # mkdir's mode is filtered by umask
    return path


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)  # a pre-existing file keeps its old mode otherwise
        handle.write(data)


def _dump(data: Any) -> bytes:
    return json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True).encode("utf-8")


def _load_json(path: Path, what: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise MasterError(f"no {what} yet") from None
    except (OSError, ValueError) as exc:
        raise MasterError(f"cannot read {path}: {exc}") from exc


def load_master(home: Path) -> dict[str, Any]:
    """The approved master. MasterError if there is none."""
    path = _profile_dir(home) / MASTER_NAME
    if not path.is_file():
        raise MasterError(
            "no master resume yet. Run: jobhunt resume master-propose FILE, then master-accept"
        )
    return parse_master(_load_json(path, "master resume"))


def pending_master(home: Path) -> dict[str, Any]:
    path = _profile_dir(home) / PENDING_NAME
    if not path.is_file():
        raise MasterError(
            "no proposed master resume waiting. Run: jobhunt resume master-propose FILE"
        )
    return parse_master(_load_json(path, "proposed master resume"))


def propose_master(home: Path, data: Any) -> list[str]:
    """Check a proposed master against the imported resume, save it as pending, return the diff."""
    new = parse_master(data)
    try:
        text = profile.resume_text(home)
    except profile.ProfileError as exc:
        raise MasterError(str(exc)) from exc
    problems = check_grounded(new, text)
    if problems:
        shown = problems[:_MAX_PROBLEMS]
        more = f"\n...and {len(problems) - len(shown)} more" if len(problems) > len(shown) else ""
        raise MasterError(
            "the proposed master says things your resume does not:\n  "
            + "\n  ".join(shown)
            + more
            + "\nFix them (or import the newer resume first) and propose again."
        )
    try:
        old: dict[str, Any] | None = load_master(home)
    except MasterError:
        old = None
    _private_dir(_profile_dir(home))
    _write_private(_profile_dir(home) / PENDING_NAME, _dump(new))
    return diff_master(old, new) or ["(no changes)"]


def accept_master(home: Path, now: Callable[[], datetime]) -> Path:
    """Make the pending master the master. The old one is kept in master-history."""
    new = pending_master(home)
    folder = _profile_dir(home)
    current = folder / MASTER_NAME
    if current.is_file():
        history = _private_dir(folder / HISTORY_DIR)
        stamp = now().strftime("%Y%m%dT%H%M%SZ")
        _write_private(history / f"master-{stamp}.json", current.read_bytes())
    _write_private(current, _dump(new))
    (folder / PENDING_NAME).unlink(missing_ok=True)
    return current


# ---- tailored resumes ---------------------------------------------------------------------


def _lookup(master: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["id"]: {e["id"]: e for e in s["entries"]} for s in master["sections"]}


def parse_variant(data: Any, master: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Validate a tailored resume against the master. Returns (clean variant, review lines)."""
    top = _dict("variant", data)
    _check_keys("variant", top, _VARIANT_KEYS)
    for key in ("version", "job_id", "sections"):
        _need(key in top, key, "missing required field")
    _need(top["version"] == 1 and type(top["version"]) is int, "version", "must be the integer 1")
    _need(type(top["job_id"]) is int and top["job_id"] > 0, "job_id", "must be a positive integer")

    everything = set()
    for _where, text, _strict in master_strings(master):
        everything |= all_tokens(text)
    for skill in master["skills"]:
        everything |= all_tokens(skill)

    clean: dict[str, Any] = {"version": 1, "job_id": top["job_id"]}
    review: list[str] = []

    summary = _text("summary", top.get("summary", ""), 0, _MAX_SUMMARY)
    if summary:
        _check_claims("summary", summary, everything)
        review.append(f"summary (new text):\n    {summary}")
    clean["summary"] = summary

    by_lower = {s.lower(): s for s in master["skills"]}
    chosen = []
    raw_skills = _list("skills", top.get("skills", []), 0, _VARIANT_MAX_SKILLS)
    for i, skill in enumerate(raw_skills):
        name = _text(f"skills[{i}]", skill, 1, _MAX_SKILL_CHARS)
        _need(name.lower() in by_lower, f"skills[{i}]", f"{name!r} is not a skill in the master")
        _need(by_lower[name.lower()] not in chosen, f"skills[{i}]", f"{name!r} appears twice")
        chosen.append(by_lower[name.lower()])
    clean["skills"] = chosen
    review.append("skills: " + (", ".join(chosen) or "(none)"))

    lookup = _lookup(master)
    sections: list[dict[str, Any]] = []
    total = 0
    seen_sections: set[str] = set()
    for i, raw_section in enumerate(_list("sections", top["sections"], 1, _MAX_SECTIONS)):
        where = f"sections[{i}]"
        section = _dict(where, raw_section)
        _check_keys(where, section, _VSECTION_KEYS)
        for key in ("id", "entries"):
            _need(key in section, f"{where}.{key}", "missing required field")
        sid = section["id"]
        _need(sid in lookup, f"{where}.id", f"{sid!r} is not a section in the master")
        _need(sid not in seen_sections, f"{where}.id", f"section {sid!r} appears twice")
        seen_sections.add(sid)
        entries = []
        seen_entries: set[str] = set()
        for j, raw_entry in enumerate(
            _list(f"{where}.entries", section["entries"], 0, _MAX_ENTRIES)
        ):
            ewhere = f"{where}.entries[{j}]"
            entry = _dict(ewhere, raw_entry)
            _check_keys(ewhere, entry, _VENTRY_KEYS)
            for key in ("id", "bullets"):
                _need(key in entry, f"{ewhere}.{key}", "missing required field")
            eid = entry["id"]
            _need(eid in lookup[sid], f"{ewhere}.id", f"{eid!r} is not an entry of section {sid!r}")
            _need(eid not in seen_entries, f"{ewhere}.id", f"entry {eid!r} appears twice")
            seen_entries.add(eid)
            source = lookup[sid][eid]
            by_id = {b["id"]: b["text"] for b in source["bullets"]}
            # Skills do not count here: "uses Python" must come from a bullet that says so.
            facts = set(all_tokens(source["heading"]) | all_tokens(source["subheading"]))
            bullets = []
            review.append(f"{source['heading']} [{eid}]")
            raw_bullets = _list(f"{ewhere}.bullets", entry["bullets"], 0, _MAX_BULLETS)
            used_verbatim: set[str] = set()
            for k, raw_bullet in enumerate(raw_bullets):
                bwhere = f"{ewhere}.bullets[{k}]"
                bullet = _dict(bwhere, raw_bullet)
                _check_keys(bwhere, bullet, _VBULLET_KEYS)
                _need("from" in bullet, f"{bwhere}.from", "missing required field")
                sources = _list(f"{bwhere}.from", bullet["from"], 1, _MAX_BULLETS)
                for ref in sources:
                    _need(
                        ref in by_id, f"{bwhere}.from", f"{ref!r} is not a bullet of entry {eid!r}"
                    )
                if "text" not in bullet:
                    _need(len(sources) == 1, f"{bwhere}.from", "a kept bullet cites exactly one id")
                    _need(sources[0] not in used_verbatim, f"{bwhere}.from", "kept twice")
                    used_verbatim.add(sources[0])
                    bullets.append({"from": [sources[0]], "text": by_id[sources[0]]})
                    review.append(f"  = kept: {by_id[sources[0]]}")
                else:
                    text = _text(f"{bwhere}.text", bullet["text"], _BULLET_MIN, _BULLET_MAX)
                    allowed = set(facts)
                    for ref in sources:
                        allowed |= all_tokens(by_id[ref])
                    _check_claims(f"{bwhere}.text", text, allowed)
                    bullets.append({"from": list(sources), "text": text})
                    before = "\n             ".join(by_id[r] for r in sources)
                    review.append(
                        f"  ~ REWORDED from {' + '.join(sources)}\n"
                        f"    before: {before}\n    after:  {text}"
                    )
                total += 1
            entries.append({"id": eid, "bullets": bullets})
        sections.append({"id": sid, "entries": entries})
    _need(
        total <= _VARIANT_MAX_BULLETS,
        "sections",
        f"{total} bullets: at most {_VARIANT_MAX_BULLETS}",
    )
    omitted = [s["title"] for s in master["sections"] if s["id"] not in seen_sections]
    if omitted:
        review.append("WARNING: left out whole sections: " + ", ".join(omitted))
    clean["sections"] = sections
    return clean, review


def _check_claims(where: str, text: str, allowed: set[str]) -> None:
    unknown = sorted(claim_tokens(text) - allowed)
    _need(
        not unknown,
        where,
        "uses "
        + ", ".join(repr(t) for t in unknown)
        + " which is not in the facts it cites. Remove it, or cite the bullet that has it",
    )


def _variant_dir(home: Path, job_id: int) -> Path:
    return _profile_dir(home) / VARIANTS_DIR / str(int(job_id))


def _hash(data: Any) -> str:
    return hashlib.sha256(_dump(data)).hexdigest()


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _record(home: Path, job_id: int) -> dict[str, Any]:
    path = _variant_dir(home, job_id) / VARIANT_NAME
    if not path.is_file():
        raise MasterError(
            f"no tailored resume for job {job_id}. Run: jobhunt resume tailor {job_id} FILE"
        )
    record = _load_json(path, "tailored resume")
    if not isinstance(record, dict) or "variant" not in record or "status" not in record:
        raise MasterError(f"{path} is damaged: drop it with 'jobhunt resume drop {job_id}'")
    return record


def save_variant(home: Path, data: Any) -> tuple[int, list[str]]:
    """Validate and save a tailored resume as pending. Returns (job_id, review lines)."""
    master = load_master(home)
    variant, review = parse_variant(data, master)
    job_id = variant["job_id"]
    folder = _variant_dir(home, job_id)
    _private_dir(_profile_dir(home))
    _private_dir(_profile_dir(home) / VARIANTS_DIR)
    _private_dir(folder)
    for old in folder.glob("*.pdf"):  # a changed variant has no valid PDF any more
        old.unlink()
    record = {"status": "pending", "variant": variant, "hash": _hash(variant), "pdf": None}
    _write_private(folder / VARIANT_NAME, _dump(record))
    return job_id, review


def review_variant(home: Path, job_id: int) -> tuple[str, list[str]]:
    """The status and a fresh review (it fails if the master changed under the variant)."""
    record = _record(home, job_id)
    _variant, review = parse_variant(record["variant"], load_master(home))
    return str(record["status"]), review


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")[:40]
    return f"{cleaned or 'Candidate'}_Resume.pdf"


def render_html(master: dict[str, Any], variant: dict[str, Any] | None) -> str:
    """One plain column of text: the easiest shape for an employer's parser to read."""
    esc = html.escape
    summary = variant["summary"] if variant and variant["summary"] else master["summary"]
    skills = variant["skills"] if variant else master["skills"]
    if variant is None:
        picked = [
            {
                "id": s["id"],
                "entries": [
                    {"id": e["id"], "bullets": [b["text"] for b in e["bullets"]]}
                    for e in s["entries"]
                ],
            }
            for s in master["sections"]
        ]
    else:
        picked = [
            {
                "id": s["id"],
                "entries": [
                    {"id": e["id"], "bullets": [b["text"] for b in e["bullets"]]}
                    for e in s["entries"]
                ],
            }
            for s in variant["sections"]
        ]
    titles = {s["id"]: s["title"] for s in master["sections"]}
    entries = _lookup(master)
    parts = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'>",
        "<meta http-equiv='Content-Security-Policy' "
        "content=\"default-src 'none'; style-src 'unsafe-inline'\">",
        f"<title>{esc(master['name'])} Resume</title><style>",
        "@page{size:Letter;margin:0.6in}",
        "body{font-family:Helvetica,Arial,sans-serif;font-size:10.5pt;line-height:1.35;color:#000}",
        "h1{font-size:18pt;margin:0}",
        "h2{font-size:12pt;border-bottom:1px solid #000;margin:14px 0 6px}",
        ".row{display:flex;justify-content:space-between;font-weight:bold;margin-top:6px}",
        ".sub{font-style:italic}ul{margin:3px 0 0 18px;padding:0}li{margin:2px 0}",
        "</style></head><body>",
        f"<h1>{esc(master['name'])}</h1>",
    ]
    if master["contact"]:
        parts.append(f"<div>{esc(master['contact'])}</div>")
    if summary:
        parts.append(f"<h2>Summary</h2><p>{esc(summary)}</p>")
    if skills:
        parts.append(f"<h2>Skills</h2><p>{esc(', '.join(skills))}</p>")
    for section in picked:
        parts.append(f"<h2>{esc(titles[section['id']])}</h2>")
        for entry in section["entries"]:
            source = entries[section["id"]][entry["id"]]
            parts.append(
                f"<div class='row'><span>{esc(source['heading'])}</span>"
                f"<span>{esc(source['dates'])}</span></div>"
            )
            if source["subheading"]:
                parts.append(f"<div class='sub'>{esc(source['subheading'])}</div>")
            if entry["bullets"]:
                parts.append(
                    "<ul>" + "".join(f"<li>{esc(b)}</li>" for b in entry["bullets"]) + "</ul>"
                )
    parts.append("</body></html>")
    return "".join(parts)


def approve_variant(
    home: Path,
    job_id: int,
    render: Callable[[str, Path], None],
    now: Callable[[], datetime],
) -> Path:
    """Render the PDF and mark the variant approved. Only call this after the user said yes."""
    record = _record(home, job_id)
    master = load_master(home)
    variant, _review = parse_variant(record["variant"], master)  # refuses a stale variant
    if record["hash"] != _hash(variant):
        raise MasterError(f"the tailored resume for job {job_id} was edited: tailor it again")
    folder = _variant_dir(home, job_id)
    pdf = folder / _safe_name(master["name"])
    render(render_html(master, variant), pdf)
    if not pdf.is_file() or pdf.stat().st_size == 0:
        raise MasterError("the PDF was not created")
    os.chmod(pdf, 0o600)
    record.update(
        status="approved",
        pdf=pdf.name,
        pdf_hash=_file_hash(pdf),
        approved_at=now().strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    _write_private(folder / VARIANT_NAME, _dump(record))
    return pdf


def drop_variant(home: Path, job_id: int) -> None:
    folder = _variant_dir(home, job_id)
    if not folder.is_dir():
        raise MasterError(f"no tailored resume for job {job_id}")
    shutil.rmtree(folder)


def list_variants(home: Path) -> list[tuple[int, str]]:
    root = _profile_dir(home) / VARIANTS_DIR
    found = []
    for folder in sorted(root.glob("*")) if root.is_dir() else []:
        if folder.name.isdigit() and (folder / VARIANT_NAME).is_file():
            found.append((int(folder.name), str(_record(home, int(folder.name))["status"])))
    return found


def resume_for_job(home: Path, job_id: int) -> Path:
    """The file to upload for this job: its approved tailored PDF, else the original resume."""
    if not (_variant_dir(home, job_id) / VARIANT_NAME).is_file():
        try:
            return profile.resume_file(home)
        except profile.ProfileError as exc:
            raise MasterError(str(exc)) from exc
    record = _record(home, job_id)
    advice = f"Run: jobhunt resume review {job_id}"
    if record["status"] != "approved":
        raise MasterError(f"the tailored resume for job {job_id} is not approved. {advice}")
    pdf = _variant_dir(home, job_id) / str(record.get("pdf") or "")
    if (
        record["hash"] != _hash(record["variant"])
        or not pdf.is_file()
        or _file_hash(pdf) != record.get("pdf_hash")
    ):
        raise MasterError(f"the tailored resume for job {job_id} changed since approval. {advice}")
    return pdf
