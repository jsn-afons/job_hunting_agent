"""Shared data shapes. Every module speaks in these types.

Owned by the lead. Juniors: do not change these without asking; other modules depend on them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Platform = Literal["greenhouse", "lever", "ashby"]
PLATFORMS: tuple[Platform, ...] = ("greenhouse", "lever", "ashby")

# Every state an application can be in. See docs/SPEC.md section "State machine".
State = Literal[
    "found",
    "scored",
    "picked",
    "preparing",
    "needs_info",
    "needs_human",
    "closed",
    "ready",
    "sending",
    "submitted",
    "rejected",
    "unknown",
]


@dataclass(frozen=True)
class Company:
    """One trusted employer, from companies.yaml."""

    name: str
    platform: Platform
    board: str  # the board token / site name, e.g. "anthropic"
    careers_page: str  # the employer's own page that links to the board (proof it is theirs)
    region: Literal["global", "eu"] = "global"  # only Lever has an EU instance


@dataclass(frozen=True)
class Job:
    """One posting, already normalised from any platform."""

    source: Platform
    company: str  # Company.name, not the platform's own company field
    external_id: str  # the platform's id, always a string
    title: str
    location: str  # "" when unknown
    url: str  # posting page; always on an APPLY host (hosts.APPLY_HOSTS)
    apply_url: str  # application form; always on an APPLY host
    posted_at: str | None  # ISO 8601 in UTC, e.g. "2026-10-19T15:17:24Z"; None when unknown
    description: str  # plain text, no HTML
    remote: bool | None  # None when the platform does not say


# ---- v0.3: application forms ---------------------------------------------------------------

FieldKind = Literal[
    "text",  # also email, tel, url, number, date inputs: anything typed
    "textarea",
    "select",  # native <select>
    "combobox",  # custom dropdown: role=combobox (React-select and similar)
    "radio",  # one radio group (all radios sharing a name)
    "checkbox",  # one checkbox, or a group sharing a name
    "file",
    "unknown",  # a control we can't fill reliably: the user fills it by hand
]
Captcha = Literal["none", "invisible", "visible"]
Verdict = Literal["submitted", "rejected", "unknown"]
Liveness = Literal["open", "closed", "unknown"]


@dataclass(frozen=True)
class FormField:
    """One question on an application form, as read from the page."""

    key: str  # stable within the form: "id:<id>", "name:<name>" or "label:<label>"
    kind: FieldKind
    label: str  # visible question text, cleaned ("*" and "✱" removed)
    required: bool
    options: tuple[str, ...] = ()  # choice labels for select/radio/checkbox(/combobox if known)
    multiple: bool = False  # checkbox group or <select multiple>


@dataclass(frozen=True)
class FormSnapshot:
    """What the application page looks like. Saved at prepare time, compared before sending."""

    url: str
    fields: tuple[FormField, ...]
    captcha: Captcha  # any captcha script/widget at all -> at least "invisible"
    login_wall: bool  # a password field is on the page
    code_prompt: bool  # asks for an emailed/texted verification code
    submit_found: bool  # exactly one submit button was identified
    form_hash: str  # sha256 over (key, kind, label, required, options) of every field


@dataclass(frozen=True)
class FillOutcome:
    """Result of filling one field, checked by reading the page back."""

    key: str
    ok: bool
    expected: str
    actual: str  # what the page holds after filling ("" if unreadable)
    reason: str = ""  # why ok is False
