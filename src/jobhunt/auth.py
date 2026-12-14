"""The person's own statement of their US work authorization (spec section 18.4).

It is never checked and never a legal conclusion. It only lets jobhunt show how much time is
left and choose a safe default (skip jobs that refuse to sponsor) for someone who needs a visa.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from jobhunt.store import Store

VISA_TYPES: tuple[str, ...] = ("f1_opt", "f1_stem_opt", "h1b", "other_visa")
NO_END_TYPES: tuple[str, ...] = ("citizen", "permanent_resident")
TYPES: tuple[str, ...] = (*NO_END_TYPES, *VISA_TYPES)
WARN_DAYS = 90

_TYPE_KEY, _END_KEY = "auth_type", "auth_end"
_LABELS = {
    "citizen": "US citizen",
    "permanent_resident": "permanent resident",
    "f1_opt": "F-1 student on OPT",
    "f1_stem_opt": "F-1 student on STEM OPT",
    "h1b": "H-1B",
    "other_visa": "another visa",
}


class AuthError(ValueError):
    """The work authorization details are not usable. The message says why."""


@dataclass(frozen=True)
class AuthStatus:
    type: str
    ends: date | None
    days_left: int | None  # negative once the date has passed

    @property
    def needs_visa(self) -> bool:
        return self.type in VISA_TYPES


def set_auth(store: Store, kind: str, ends: str | None) -> None:
    if kind not in TYPES:
        raise AuthError(f"type {kind!r} must be one of {', '.join(TYPES)}")
    if kind in NO_END_TYPES and ends:
        raise AuthError(f"{_LABELS[kind]} has no end date: leave out --ends")
    end_value = ""
    if ends:
        try:
            end_value = date.fromisoformat(ends).isoformat()
        except ValueError:
            raise AuthError(f"--ends must look like 2027-06-30, got {ends!r}") from None
    store.set_setting(_TYPE_KEY, kind)
    store.set_setting(_END_KEY, end_value)


def get_auth(store: Store, now: datetime) -> AuthStatus | None:
    kind = store.get_setting(_TYPE_KEY)
    if kind not in TYPES:
        return None
    raw = store.get_setting(_END_KEY) or ""
    try:
        ends = date.fromisoformat(raw) if raw else None
    except ValueError:
        ends = None
    left = None if ends is None else (ends - now.date()).days
    return AuthStatus(str(kind), ends, left)


def one_line(status: AuthStatus) -> str:
    text = _LABELS[status.type]
    if status.ends is None:
        return text if not status.needs_visa else f"{text} (no end date saved)"
    if status.days_left is not None and status.days_left < 0:
        return f"{text}: the saved end date {status.ends} has passed"
    return f"{text}, ends {status.ends} ({status.days_left} days left)"


def notes(status: AuthStatus) -> list[str]:
    """Plain reminders. They never say what the person may or may not do."""
    lines = [f"Work authorization: {one_line(status)}."]
    if status.days_left is not None and status.days_left < 0:
        lines.append("That date has passed. Check your documents and your school's office now.")
    elif status.days_left is not None and status.days_left <= WARN_DAYS:
        lines.append(f"That is {status.days_left} days away: plan the next step with your advisor.")
    if status.type in ("f1_opt", "f1_stem_opt"):
        lines.append(
            "Time without a job counts against you. Ask your school's international office "
            "(DSO) for the exact limit."
        )
    if status.type == "f1_stem_opt":
        lines.append("STEM OPT needs an employer enrolled in E-Verify: check each employer.")
    lines.append("This is your own statement. jobhunt does not check it and gives no legal advice.")
    return lines
