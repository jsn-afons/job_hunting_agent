"""Helpers shared by the adapters: text cleaning, dates, ids, URL fallback."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

from jobhunt.companies import is_valid_board
from jobhunt.hosts import APPLY_HOSTS, is_allowed
from jobhunt.models import Company

_BLOCK_TAGS = frozenset(
    {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "tr"}
)
_SKIP_TAGS = frozenset({"script", "style"})
# An id ends up in a URL path when we build a canonical link, so it must be plain.
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,100}")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag == "li":
            self._parts.append("\n- ")
        elif tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        # "<br/>" calls start+end, and "</li>" would leave a blank line before the next "- ":
        elif tag in _BLOCK_TAGS and tag not in ("br", "li"):
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def html_to_text(s: str) -> str:
    """Turn HTML into readable plain text (block tags -> line breaks, li -> "- ")."""
    parser = _TextExtractor()
    parser.feed(s)
    parser.close()
    lines = [line.rstrip() for line in parser.text().splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def clean(s: object) -> str:
    """Strip and collapse inner whitespace. None (or any non-string) becomes ""."""
    if not isinstance(s, str):
        return ""
    return " ".join(s.split())


def to_utc_iso(value: object) -> str | None:
    """ISO string (any offset, or Z) or epoch milliseconds -> "YYYY-MM-DDTHH:MM:SSZ" in UTC.

    A string with no offset is treated as UTC. Anything unparseable gives None.
    """
    try:
        if isinstance(value, bool):  # bool is an int subclass; True is not a date
            return None
        if isinstance(value, int | float):
            moment = _EPOCH + timedelta(milliseconds=value)
        elif isinstance(value, str):
            moment = datetime.fromisoformat(value.strip())
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            moment = moment.astimezone(UTC)
        else:
            return None
    except (ValueError, OverflowError):
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def entry_id(value: Any, *, allow_int: bool = False) -> str | None:
    """Return the id as a safe string, or None if missing, wrong type or not URL-safe."""
    if allow_int and isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str) and _ID_RE.fullmatch(value):
        return value
    return None


def own_board_url(url: Any, company: Company, hosts: frozenset[str], fallback: str) -> str:
    """The API's URL only if it is this company's own link, else our canonical one.

    Own link means: on an apply host (APPLY_HOSTS and this platform's `hosts`) and the first
    path segment is the company's board (case-insensitive). A trusted platform does not prove
    a trusted employer, so another board's link, even on the same platform, is not kept.
    """
    if not (isinstance(url, str) and is_allowed(url, APPLY_HOSTS) and is_allowed(url, hosts)):
        return fallback
    segments = urlsplit(url).path.split("/")[1:2]
    if len(segments) == 1 and segments[0].casefold() == company.board.casefold():
        return url
    return fallback


def require_valid_board(company: Company) -> None:
    """Raise ValueError if the board name could break out of a URL path."""
    if not is_valid_board(company.board):
        raise ValueError(f"{company.name}: board {company.board!r} is not a valid board name")
