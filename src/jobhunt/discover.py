"""Company discovery from sponsor data (spec section 17).

A government sponsor file says which employers have filed visa paperwork, and for which jobs.
This module ranks those employers, then looks for a job board for each one on the platforms
jobhunt already trusts. It only proposes: the user confirms every employer.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from jobhunt.companies import is_valid_board
from jobhunt.models import PLATFORMS, Company
from jobhunt.net import FetchError, NotFound
from jobhunt.sources import ADAPTERS, JsonGetter

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 500 * 1024 * 1024
MAX_ROWS = 3_000_000
TOP_SAVED = 300
MAX_TITLES_PER_EMPLOYER = 500
DISCOVER_DIR = "discover"
SPONSORS_NAME = "sponsors.json"
HISTORY_NAME = "history.json"
MAX_HISTORY = 400_000
HISTORY_STRONG = 10  # filings that count as a strong record (spec section 19.2)
CANDIDATES_NAME = "candidates.json"
PROBE_PAUSE_SECONDS = 0.3
_NO_PAGE = ""  # a probe has no careers page; the adapters never read it (and no URL lives here)

_ALIASES: dict[str, tuple[str, ...]] = {
    "employer": ("employer_name", "employer_petitioner_name", "employer", "petitioner_name"),
    "title": ("job_title",),
    "soc": ("soc_title", "soc_name"),
    "status": ("case_status",),
    "level": ("pw_wage_level", "wage_level"),
    "state": ("worksite_state", "employer_state", "petitioner_state", "state"),
    "date": ("decision_date", "received_date"),
    "visa": ("visa_class",),
    "initial": ("initial_approval", "initial_approvals"),
    "continuing": ("continuing_approval", "continuing_approvals"),
}
_LEGAL_WORDS = frozenset(
    (
        "inc",
        "incorporated",
        "llc",
        "pllc",
        "corp",
        "corporation",
        "ltd",
        "limited",
        "co",
        "company",
        "lp",
        "llp",
        "plc",
        "pbc",
    )
)
_HIGH_LEVELS = frozenset(("III", "IV"))


class DiscoverError(ValueError):
    """A sponsor file or a discovery step cannot be used. The message says why."""


@dataclass(frozen=True)
class SponsorRow:
    employer: str
    title: str = ""
    soc_title: str = ""
    wage_level: str = ""
    state: str = ""
    date: str = ""
    approvals: int | None = None  # set by files that count approvals instead of listing cases


@dataclass
class Sponsor:
    key: str
    names: Counter[str] = field(default_factory=Counter)
    filings: int = 0
    matched: int = 0
    high: int = 0
    last_date: str = ""
    states: Counter[str] = field(default_factory=Counter)
    titles: Counter[str] = field(default_factory=Counter)

    @property
    def name(self) -> str:
        return self.names.most_common(1)[0][0] if self.names else self.key

    @property
    def high_share(self) -> float:
        return self.high / self.matched if self.matched else 0.0

    @property
    def score(self) -> float:
        return self.matched * (1 + self.high_share / 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "key": self.key,
            "filings": self.filings,
            "matched": self.matched,
            "high_wage_share": round(self.high_share, 2),
            "last_date": self.last_date,
            "states": [s for s, _n in self.states.most_common(5)],
            "top_titles": [t for t, _n in self.titles.most_common(3)],
            "score": round(self.score, 1),
        }


# ---- reading the file ---------------------------------------------------------------------


def _norm_header(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text).lower()).strip("_")


def _column_map(headers: Sequence[Any]) -> dict[str, int]:
    seen = {_norm_header(h): i for i, h in reversed(list(enumerate(headers)))}
    cols: dict[str, int] = {}
    for name, aliases in _ALIASES.items():
        for alias in aliases:
            if alias in seen:
                cols[name] = seen[alias]
                break
    if "employer" not in cols:
        found = ", ".join(str(h) for h in headers[:15] if str(h).strip()) or "(none)"
        raise DiscoverError(
            "no employer column found. The columns I found: "
            f"{found}. I look for one named like EMPLOYER_NAME or Employer."
        )
    return cols


def _cell(row: Sequence[Any], cols: dict[str, int], name: str) -> str:
    index = cols.get(name)
    if index is None or index >= len(row) or row[index] is None:
        return ""
    value = row[index]
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def _count(text: str) -> int:
    try:
        return max(int(float(text.replace(",", ""))), 0)
    except ValueError:
        return 0


def _raw_rows(path: Path) -> Iterator[list[Any]]:
    ext = path.suffix.lower()
    if ext == ".csv":
        csv.field_size_limit(1_000_000)
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as handle:
            yield from csv.reader(handle)
    elif ext == ".xlsx":
        from openpyxl import load_workbook  # noqa: PLC0415 (slow import, only for .xlsx)

        try:
            book = load_workbook(path, read_only=True, data_only=True)
        except Exception as exc:  # openpyxl raises assorted types on a damaged or fake .xlsx
            raise DiscoverError(f"cannot read {path.name} as a spreadsheet: {exc}") from exc
        try:
            sheet = book.worksheets[0]
            for row in sheet.iter_rows(values_only=True):
                yield list(row)
        finally:
            book.close()
    else:
        raise DiscoverError(f"unsupported file type {path.suffix!r}: use a .csv or .xlsx file")


def read_sponsors(path: Path) -> tuple[bool, Iterator[SponsorRow]]:
    """Open a sponsor file. Returns (the file lists job titles, an iterator of rows).

    The header is read at once so a wrong file fails here, not halfway through.
    """
    path = Path(path)
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise DiscoverError(f"cannot read {path}: {exc}") from exc
    if size > MAX_FILE_BYTES:
        raise DiscoverError(f"{path.name} is {size} bytes: the limit is {MAX_FILE_BYTES} (500 MB)")
    rows = _raw_rows(path)
    try:
        header = next(rows)
    except StopIteration:
        raise DiscoverError(f"{path.name} is empty") from None
    cols = _column_map(header)
    has_titles = "title" in cols or "soc" in cols
    return has_titles, _convert(rows, cols, path.name)


def _convert(rows: Iterator[list[Any]], cols: dict[str, int], name: str) -> Iterator[SponsorRow]:
    counting = "initial" in cols or "continuing" in cols
    for number, raw in enumerate(rows, start=1):
        if number > MAX_ROWS:
            raise DiscoverError(f"{name} has more than {MAX_ROWS} rows: too large to read")
        employer = _cell(raw, cols, "employer")
        if not employer:
            continue
        visa = _cell(raw, cols, "visa")
        if visa and visa.upper() != "H-1B":
            continue
        status = _cell(raw, cols, "status")
        if status and status.lower() != "certified":
            continue
        approvals = None
        if counting:
            approvals = _count(_cell(raw, cols, "initial")) + _count(_cell(raw, cols, "continuing"))
        yield SponsorRow(
            employer=employer,
            title=_cell(raw, cols, "title"),
            soc_title=_cell(raw, cols, "soc"),
            wage_level=_cell(raw, cols, "level").upper(),
            state=_cell(raw, cols, "state").upper(),
            date=_cell(raw, cols, "date"),
            approvals=approvals,
        )


# ---- ranking employers --------------------------------------------------------------------


def employer_key(name: str) -> str:
    """One comparable form of an employer name: lowercase words, legal endings dropped."""
    words = re.findall(r"[a-z0-9]+", name.casefold().replace("&", " and "))
    while words and words[-1] in _LEGAL_WORDS:
        words.pop()
    return " ".join(words)


def aggregate(
    rows: Iterator[SponsorRow],
    *,
    has_titles: bool,
    phrases: Sequence[str] = (),
    states: Sequence[str] = (),
    history: dict[str, dict[str, Any]] | None = None,
) -> list[Sponsor]:
    """Group rows by employer, keep those that match, and sort best first.

    If `history` is given it is filled with every employer's totals, before any filter.
    """
    wanted = [p.casefold() for p in phrases if p.strip()]
    only_states = {s.strip().upper() for s in states if s.strip()}
    sponsors: dict[str, Sponsor] = {}
    for row in rows:
        key = employer_key(row.employer)
        if not key:
            continue
        if history is not None:
            _add_history(history, key, row)
        if only_states and row.state not in only_states:
            continue
        sponsor = sponsors.setdefault(key, Sponsor(key))
        weight = row.approvals if row.approvals is not None else 1
        sponsor.names[row.employer] += 1
        sponsor.filings += weight
        haystack = f"{row.title} {row.soc_title}".casefold()
        if wanted and has_titles and not any(p in haystack for p in wanted):
            continue
        sponsor.matched += weight
        if row.wage_level in _HIGH_LEVELS:
            sponsor.high += weight
        if row.state:
            sponsor.states[row.state] += 1
        if row.date > sponsor.last_date:
            sponsor.last_date = row.date
        if row.title and (
            row.title in sponsor.titles or len(sponsor.titles) < MAX_TITLES_PER_EMPLOYER
        ):
            sponsor.titles[row.title] += 1
    found = [s for s in sponsors.values() if s.matched > 0]
    return sorted(found, key=lambda s: (-s.score, s.key))


def _add_history(history: dict[str, dict[str, Any]], key: str, row: SponsorRow) -> None:
    weight = row.approvals if row.approvals is not None else 1
    entry = history.setdefault(key, {"name": row.employer, "filings": 0, "high": 0, "last": ""})
    entry["filings"] += weight
    if row.wage_level in _HIGH_LEVELS:
        entry["high"] += weight
    if row.date > entry["last"]:
        entry["last"] = row.date


# ---- files in the home folder -------------------------------------------------------------


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(data)


def _save(home: Path, name: str, data: Any) -> Path:
    folder = _private_dir(Path(home) / DISCOVER_DIR)
    path = folder / name
    _write_private(path, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
    return path


def _load(home: Path, name: str, advice: str) -> dict[str, Any]:
    path = Path(home) / DISCOVER_DIR / name
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise DiscoverError(f"nothing saved yet. {advice}") from None
    except (OSError, ValueError) as exc:
        raise DiscoverError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise DiscoverError(f"{path} is damaged. {advice}")
    return data


def save_sponsors(
    home: Path,
    *,
    source: str,
    phrases: Sequence[str],
    states: Sequence[str],
    has_titles: bool,
    sponsors: Sequence[Sponsor],
) -> Path:
    data = {
        "source": source,
        "phrases": list(phrases),
        "states": list(states),
        "has_titles": has_titles,
        "total_matching_employers": len(sponsors),
        "sponsors": [s.to_dict() for s in sponsors[:TOP_SAVED]],
    }
    return _save(home, SPONSORS_NAME, data)


def save_history(home: Path, *, source: str, history: dict[str, dict[str, Any]]) -> Path:
    """Save every employer's totals, keeping the MAX_HISTORY with the most filings."""
    kept = sorted(history.items(), key=lambda kv: (-kv[1]["filings"], kv[0]))[:MAX_HISTORY]
    data = {
        "source": source,
        "total_employers": len(history),
        "truncated": len(history) > MAX_HISTORY,
        "employers": {
            key: {
                "name": e["name"],
                "filings": e["filings"],
                "high_wage_share": round(e["high"] / e["filings"], 2) if e["filings"] else 0.0,
                "last_date": e["last"],
            }
            for key, e in kept
        },
    }
    return _save(home, HISTORY_NAME, data)


def load_history(home: Path) -> dict[str, Any] | None:
    """The saved history, or None if there is none or it cannot be read (never an error)."""
    try:
        data = _load(home, HISTORY_NAME, "")
    except DiscoverError:
        return None
    employers = data.get("employers")
    return data if isinstance(employers, dict) else None


def load_sponsors(home: Path) -> dict[str, Any]:
    return _load(home, SPONSORS_NAME, "Run: jobhunt discover sponsors FILE")


def load_candidates(home: Path) -> dict[str, Any]:
    return _load(home, CANDIDATES_NAME, "Run: jobhunt discover boards")


# ---- finding boards -----------------------------------------------------------------------


def board_guesses(key: str) -> list[str]:
    """Board names an employer might use: the words joined, and the words hyphenated."""
    words = key.split()
    guesses = []
    for guess in ("".join(words), "-".join(words)):
        if len(guess) >= 3 and is_valid_board(guess) and guess not in guesses:
            guesses.append(guess)
    return guesses


@dataclass(frozen=True)
class BoardHit:
    platform: str
    board: str
    open_jobs: int
    matching_jobs: int
    sample_titles: tuple[str, ...]
    sample_url: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "board": self.board,
            "open_jobs": self.open_jobs,
            "matching_jobs": self.matching_jobs,
            "sample_titles": list(self.sample_titles),
            "sample_url": self.sample_url,
        }


def probe_boards(
    client: JsonGetter,
    key: str,
    phrases: Sequence[str],
    pause: Callable[[float], None],
) -> tuple[list[BoardHit], int]:
    """Look for this employer's board on every platform. Returns (hits, failures).

    A 404 means "no board there". Any other failure is counted, never hidden.
    """
    wanted = [p.casefold() for p in phrases if p.strip()]
    hits: list[BoardHit] = []
    failures = 0
    for guess in board_guesses(key):
        for platform in PLATFORMS:
            company = Company(key, platform, guess, _NO_PAGE)
            adapter = ADAPTERS[platform]
            try:
                jobs = adapter.parse(company, client.get_json(adapter.board_url(company)))
            except NotFound:
                jobs = []
            except (FetchError, ValueError) as exc:
                logger.warning("probe %s/%s failed: %s", platform, guess, exc)
                failures += 1
                jobs = []
            pause(PROBE_PAUSE_SECONDS)
            if not jobs:
                continue
            matching = [
                j for j in jobs if not wanted or any(p in j.title.casefold() for p in wanted)
            ]
            hits.append(
                BoardHit(
                    platform=platform,
                    board=guess,
                    open_jobs=len(jobs),
                    matching_jobs=len(matching),
                    sample_titles=tuple(j.title for j in matching[:5]),
                    sample_url=(matching or jobs)[0].url,
                )
            )
    return hits, failures


def find_candidates(
    home: Path,
    client: JsonGetter,
    *,
    listed_names: set[str],
    listed_boards: set[tuple[str, str]],
    limit: int,
    pause: Callable[[float], None],
) -> dict[str, Any]:
    """Probe the top saved sponsors that are not listed yet and save what was found."""
    saved = load_sponsors(home)
    phrases = list(saved.get("phrases", []))
    todo = [s for s in saved["sponsors"] if s["key"] not in listed_names][:limit]
    candidates: list[dict[str, Any]] = []
    failures = 0
    for sponsor in todo:
        hits, failed = probe_boards(client, sponsor["key"], phrases, pause)
        failures += failed
        for hit in hits:
            if (hit.platform, hit.board.lower()) in listed_boards:
                continue
            candidates.append({"employer": sponsor["name"], "sponsor": sponsor, **hit.to_dict()})
    result = {
        "checked": len(todo),
        "failures": failures,
        "candidates": candidates,
    }
    _save(home, CANDIDATES_NAME, result)
    return result
