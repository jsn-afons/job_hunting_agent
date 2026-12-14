"""The search plan (spec section 10). The AI writes it, this module checks it.

Every rule is checked here, once, and every error names the path of the bad value
(for example ``nodes[2].phrases[0]``) so the AI that wrote the plan can fix exactly that.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_NODE_ID_RE = re.compile(r"[a-z0-9_]{1,40}")  # fullmatch: "$" would accept a trailing newline
_MAX_NODES = 30
_MAX_PHRASES = 30
_MAX_PHRASE_CHARS = 80
_MAX_WEIGHT = 10
_MAX_AGE_DAYS = 365
_TOP_KEYS = frozenset(("version", "nodes", "demote", "filters", "value"))
_NODE_KEYS = frozenset(("id", "weight", "phrases"))
_DEMOTE_KEYS = frozenset(("phrase", "factor"))
_FILTER_KEYS = frozenset(("locations", "exclude_title", "max_age_days"))
_VALUE_KEYS = frozenset(("min_pay", "target_pay", "sponsorship"))
SPONSORSHIP_MODES = ("ignore", "exclude_no", "prefer_yes", "only_yes")
_PAY_BOUNDS = (20_000, 2_000_000)


class PlanError(ValueError):
    """The plan is unreadable or breaks a rule. The message names the path of the problem."""


@dataclass(frozen=True)
class Node:
    id: str
    weight: float
    phrases: tuple[str, ...]


@dataclass(frozen=True)
class Demote:
    phrase: str
    factor: float


@dataclass(frozen=True)
class Filters:
    locations: tuple[str, ...] = ()
    exclude_title: tuple[str, ...] = ()
    max_age_days: int | None = None


@dataclass(frozen=True)
class Value:
    """What makes a job worth more to this person (spec section 18.3)."""

    min_pay: int | None = None
    target_pay: int | None = None
    sponsorship: str | None = None  # None: not stated, so the default rule decides


@dataclass(frozen=True)
class Plan:
    version: int
    nodes: tuple[Node, ...]
    demote: tuple[Demote, ...] = ()
    filters: Filters = Filters()
    value: Value = Value()


def load_plan(path: str | Path) -> Plan:
    """Read a plan file (JSON) and validate it. Raises PlanError on the first problem."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PlanError(f"cannot read {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PlanError(f"{path.name} is not valid JSON: {exc}") from exc
    return parse_plan(data)


def parse_plan(data: Any) -> Plan:
    """Validate already-decoded JSON and build a Plan. Raises PlanError on the first problem."""
    if not isinstance(data, dict):
        raise PlanError(f"plan: must be an object, got {_kind(data)}")
    _check_keys("plan", data, _TOP_KEYS)
    if "version" not in data:
        raise PlanError("version: missing required field (use 1)")
    version = data["version"]
    if not _is_int(version) or version != 1:
        raise PlanError(f"version: must be the integer 1, got {version!r}")
    if "nodes" not in data:
        raise PlanError("nodes: missing required field")

    nodes = _parse_nodes(data["nodes"])
    demote = _parse_demote(data.get("demote", []))
    filters = _parse_filters(data.get("filters", {}))
    value = _parse_value(data.get("value", {}))
    return Plan(version=1, nodes=nodes, demote=demote, filters=filters, value=value)


def _parse_nodes(raw: Any) -> tuple[Node, ...]:
    if not isinstance(raw, list):
        raise PlanError(f"nodes: must be a list, got {_kind(raw)}")
    if not 1 <= len(raw) <= _MAX_NODES:
        raise PlanError(f"nodes: must have 1 to {_MAX_NODES} entries, got {len(raw)}")
    nodes: list[Node] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        where = f"nodes[{i}]"
        if not isinstance(entry, dict):
            raise PlanError(f"{where}: must be an object, got {_kind(entry)}")
        _check_keys(where, entry, _NODE_KEYS)
        for field in ("id", "weight", "phrases"):
            if field not in entry:
                raise PlanError(f"{where}.{field}: missing required field")
        node_id = entry["id"]
        if not isinstance(node_id, str) or _NODE_ID_RE.fullmatch(node_id) is None:
            raise PlanError(
                f"{where}.id: {node_id!r} must be 1-40 characters of a-z, 0-9 or underscore"
            )
        if node_id in seen:
            raise PlanError(f"{where}.id: duplicate id {node_id!r}")
        seen.add(node_id)
        weight = entry["weight"]
        if not _is_number(weight) or not 0 < weight <= _MAX_WEIGHT:
            raise PlanError(
                f"{where}.weight: must be a number above 0 and at most 10, got {weight!r}"
            )
        phrases = _clean_phrases(f"{where}.phrases", entry["phrases"], minimum=1)
        nodes.append(Node(id=node_id, weight=float(weight), phrases=phrases))
    return tuple(nodes)


def _parse_demote(raw: Any) -> tuple[Demote, ...]:
    if not isinstance(raw, list):
        raise PlanError(f"demote: must be a list, got {_kind(raw)}")
    result: list[Demote] = []
    for i, entry in enumerate(raw):
        where = f"demote[{i}]"
        if not isinstance(entry, dict):
            raise PlanError(f"{where}: must be an object, got {_kind(entry)}")
        _check_keys(where, entry, _DEMOTE_KEYS)
        for field in ("phrase", "factor"):
            if field not in entry:
                raise PlanError(f"{where}.{field}: missing required field")
        phrase = _clean_phrase(f"{where}.phrase", entry["phrase"])
        factor = entry["factor"]
        if not _is_number(factor) or not 0 < factor < 1:
            raise PlanError(f"{where}.factor: must be a number above 0 and below 1, got {factor!r}")
        result.append(Demote(phrase=phrase, factor=float(factor)))
    return tuple(result)


def _parse_filters(raw: Any) -> Filters:
    if not isinstance(raw, dict):
        raise PlanError(f"filters: must be an object, got {_kind(raw)}")
    _check_keys("filters", raw, _FILTER_KEYS)
    locations = _clean_phrases("filters.locations", raw.get("locations", []), minimum=0)
    exclude = _clean_phrases("filters.exclude_title", raw.get("exclude_title", []), minimum=0)
    max_age = raw.get("max_age_days")
    if "max_age_days" in raw and (not _is_int(max_age) or not 1 <= max_age <= _MAX_AGE_DAYS):
        raise PlanError(
            f"filters.max_age_days: must be a whole number 1-{_MAX_AGE_DAYS}, got {max_age!r}"
        )
    return Filters(locations=locations, exclude_title=exclude, max_age_days=max_age)


def _parse_value(raw: Any) -> Value:
    if not isinstance(raw, dict):
        raise PlanError(f"value: must be an object, got {_kind(raw)}")
    _check_keys("value", raw, _VALUE_KEYS)
    low, high = _PAY_BOUNDS
    pays: dict[str, int | None] = {}
    for key in ("min_pay", "target_pay"):
        pay = raw.get(key)
        if key in raw and (not _is_int(pay) or not low <= pay <= high):
            raise PlanError(
                f"value.{key}: must be a whole number of yearly US dollars from {low} to {high}, "
                f"got {pay!r}"
            )
        pays[key] = raw.get(key)
    if pays["target_pay"] is not None:
        if pays["min_pay"] is None:
            raise PlanError("value.target_pay: needs value.min_pay too")
        if pays["target_pay"] <= pays["min_pay"]:  # type: ignore[operator]
            raise PlanError("value.target_pay: must be higher than value.min_pay")
    mode = raw.get("sponsorship")
    if "sponsorship" in raw and mode not in SPONSORSHIP_MODES:
        raise PlanError(
            f"value.sponsorship: must be one of {', '.join(SPONSORSHIP_MODES)}, got {mode!r}"
        )
    return Value(min_pay=pays["min_pay"], target_pay=pays["target_pay"], sponsorship=mode)


def _clean_phrases(where: str, raw: Any, *, minimum: int) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise PlanError(f"{where}: must be a list, got {_kind(raw)}")
    if not minimum <= len(raw) <= _MAX_PHRASES:
        raise PlanError(f"{where}: must have {minimum} to {_MAX_PHRASES} entries, got {len(raw)}")
    cleaned: dict[str, None] = {}  # a dict keeps first-seen order while deduplicating
    for i, item in enumerate(raw):
        cleaned[_clean_phrase(f"{where}[{i}]", item)] = None
    return tuple(cleaned)


def _clean_phrase(where: str, value: Any) -> str:
    if not isinstance(value, str):
        raise PlanError(f"{where}: must be a string, got {_kind(value)}")
    phrase = value.strip().lower()
    if not 1 <= len(phrase) <= _MAX_PHRASE_CHARS:
        raise PlanError(f"{where}: must be 1 to {_MAX_PHRASE_CHARS} characters, got {len(phrase)}")
    return phrase


def _check_keys(where: str, obj: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(str(key) for key in obj if key not in allowed)
    if unknown:
        raise PlanError(
            f"{where}: unknown key(s) {', '.join(unknown)} (allowed: {', '.join(sorted(allowed))})"
        )


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)  # True is an int in Python


def _is_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _kind(value: Any) -> str:
    return "null" if value is None else type(value).__name__
