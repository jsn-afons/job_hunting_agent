"""Map an application form to saved answers without an AI, for the common fields.

Writing a mapping by hand for every job is the slowest part of applying. Most forms ask the same
dozen things in slightly different words, so this reads each field's label and picks the saved
answer key that fits. What it does NOT do, on purpose:

- It never invents an answer. A field it recognises but has no saved answer for becomes a
  pending question for a person (``apply_mapping`` creates it, exactly as for a mapping an AI
  wrote).
- It never agrees to anything. A consent, terms or privacy checkbox is never ticked for you: if
  the form requires one, it becomes a question.
- A required field it does not recognise becomes a question. An optional one is skipped.

``build_mapping`` is pure: a form snapshot and a lookup of saved answers in, a mapping out.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from jobhunt.models import FormField, FormSnapshot

_F = re.IGNORECASE

# (answer key, label pattern, scope). Order matters: the first rule that matches wins.
_TEXT_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("first_name", re.compile(r"\b(first|given)\s+name\b|^first$", _F), "global"),
    ("last_name", re.compile(r"\b(last|family|sur)\s*name\b|^last$", _F), "global"),
    ("email", re.compile(r"e-?mail", _F), "global"),
    ("phone", re.compile(r"\b(phone|mobile|telephone|cell)\b", _F), "global"),
    ("linkedin_url", re.compile(r"linked\s*in", _F), "global"),
    ("github_url", re.compile(r"git\s*hub", _F), "global"),
    (
        "website",
        re.compile(r"\b(website|portfolio|personal\s+site|personal\s+url)\b", _F),
        "global",
    ),
    # "Will you require sponsorship to extend your work authorization?" names both; it asks about
    # sponsorship. "Authorized to work without sponsorship?" asks the opposite, so it is excluded.
    (
        "needs_sponsorship",
        re.compile(r"^(?!.*\bwithout\b).*\b(require|need)\b[^?]{0,80}\bsponsor", _F),
        "global",
    ),
    (
        "work_authorization_us",
        re.compile(
            r"(authori[sz]ed|legally|eligible|right)\s+to\s+work|work\s+authori[sz]ation", _F
        ),
        "global",
    ),
    (
        "needs_sponsorship",
        re.compile(r"sponsor|(visa|immigration)\b.*\b(status|petition|support)|require.*visa", _F),
        "global",
    ),
    ("willing_to_relocate", re.compile(r"relocat", _F), "global"),
    (
        "earliest_start_date",
        re.compile(r"(start|available)\s+(date|to\s+start)|when\s+can\s+you\s+start", _F),
        "global",
    ),
    ("notice_period", re.compile(r"notice\s+period", _F), "global"),
    ("salary_expectation", re.compile(r"salary|compensation\s+expect|pay\s+expect", _F), "global"),
    ("country", re.compile(r"^country\b|country\s+of\s+residence|which\s+country", _F), "global"),
    (
        "location",
        re.compile(r"\b(location|city|where\s+do\s+you\s+live|current\s+location)\b", _F),
        "global",
    ),
    ("gender", re.compile(r"^gender|gender\s+identity", _F), "global"),
    # "Are you Hispanic/Latino?" is its own yes/no question: a saved race does not answer it.
    ("hispanic_latino", re.compile(r"^(?!.*\brace\b).*\b(hispanic|latin[oax])\b", _F), "global"),
    ("race_ethnicity", re.compile(r"\brace\b|ethnic|hispanic|latino", _F), "global"),
    ("veteran_status", re.compile(r"veteran", _F), "global"),
    ("disability_status", re.compile(r"disabilit", _F), "global"),
)
_FULL_NAME = re.compile(r"^(full\s+|legal\s+)?name\s*$|\b(full|legal)\s+name\b", _F)
_COVER_LETTER = re.compile(r"cover\s*letter", _F)
_RESUME = re.compile(r"r[eé]sum[eé]|\bcv\b|curriculum", _F)
_CONSENT = re.compile(
    r"acknowledg|agree|consent|privacy|terms|certif|attest|accept|i\s+have\s+read", _F
)
_FOLLOW_UP = re.compile(r"if\b", _F)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")

AnswerLookup = Callable[[str], str | None]


def _slug(label: str) -> str:
    words = _NON_ALNUM.sub("_", label.lower()).strip("_")
    return ("q_" + words)[:60].rstrip("_")


def _question_entry(field: FormField, key: str, scope: str, draft: str | None = None) -> dict:
    entry: dict[str, Any] = {"answer": key, "scope": scope, "question": field.label[:300]}
    if draft:
        entry["draft"] = draft
    return entry


def _unrecognised(field: FormField) -> dict[str, Any]:
    """A field we have no rule for: skip it if optional, ask a person if it is required."""
    if not field.required:
        return {"skip": True}
    return _question_entry(field, _slug(field.label) or "q_unnamed", "job")


def _map_one(field: FormField, have: AnswerLookup) -> dict[str, Any]:
    label = field.label.strip()

    if field.kind == "file":
        if _RESUME.search(label) or _RESUME.search(field.key):
            return {"file": "resume"}
        return {"skip": True} if not field.required else _unrecognised(field)
    if field.kind == "unknown":
        return {"skip": True} if not field.required else _unrecognised(field)

    if field.kind == "checkbox" and _CONSENT.search(label):
        # Agreeing to terms is a decision, never a default.
        return {"skip": True} if not field.required else _unrecognised(field)

    if not field.required and _FOLLOW_UP.match(label):
        # "If you're not authorized..., what sponsorship?" only applies to some people. Answering
        # it from a rule that matched a word in it can contradict the answer above it.
        return {"skip": True}

    if _FULL_NAME.search(label) and field.kind in ("text", "textarea"):
        first, last = have("first_name"), have("last_name")
        draft = f"{first} {last}" if first and last else None
        return _question_entry(field, "full_name", "global", draft)

    for key, pattern, scope in _TEXT_RULES:
        if pattern.search(label):
            if not have(key) and not field.required:
                return {"skip": True}  # nothing saved and the form does not insist
            return {"answer": key, "scope": scope}

    if re.search(r"how\s+did\s+you\s+(hear|find|learn)", label, _F):
        return _question_entry(field, "how_did_you_hear", "global")
    return _unrecognised(field)


def build_mapping(
    snapshot: FormSnapshot,
    have: AnswerLookup,
    known: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Return ({"fields": {...}}, notes). ``have(key)`` gives a saved answer or None.

    ``known`` maps a form field key to the answer key an earlier question for that field was
    answered under. It is used when the key chosen now has no answer but that one does.
    """
    fields: dict[str, Any] = {}
    notes: list[str] = []
    for field in snapshot.fields:
        entry = _map_one(field, have)
        previous = (known or {}).get(field.key)
        if (
            previous
            and "answer" in entry
            and have(entry["answer"]) is None
            and have(previous) is not None
        ):
            entry = {**entry, "answer": previous}
        fields[field.key] = entry
        if "skip" in entry:
            if field.required:
                notes.append(f"required field {field.label!r} could not be mapped")
            continue
        if "answer" in entry and have(entry["answer"]) is None:
            notes.append(f"{field.label[:70]!r} needs your answer ({entry['answer']})")
    return {"fields": fields}, notes
