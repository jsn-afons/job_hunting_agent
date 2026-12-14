"""The trusted employer list (companies.yaml). Spec section 4.

The list is the user's statement of which employers they trust. The board name ends up
inside a URL path, so it is validated strictly here, once, before anything uses it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from jobhunt.models import PLATFORMS, Company

# fullmatch, not "^...$": "$" would also accept a trailing newline.
_BOARD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_REQUIRED = ("name", "platform", "board", "careers_page")
_ALLOWED_KEYS = frozenset((*_REQUIRED, "region"))
_REGIONS = ("global", "eu")


def is_valid_board(board: str) -> bool:
    """True if the board name is safe to put in a URL path (letters, digits, . _ -)."""
    return isinstance(board, str) and _BOARD_RE.fullmatch(board) is not None


class CompaniesError(ValueError):
    """The companies file is missing, unreadable or invalid. The message says where."""


def load_companies(path: str | Path) -> list[Company]:
    """Read and validate the companies file. Raises CompaniesError on the first problem."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CompaniesError(f"cannot read {path}: {exc}") from exc
    try:
        data = yaml.safe_load(text)  # safe_load only: refuses python object tags
    except yaml.YAMLError as exc:
        raise CompaniesError(f"{path.name} is not valid YAML: {exc}") from exc

    file = path.name
    if data is None:
        raise CompaniesError(f"{file} is empty")
    if not isinstance(data, dict) or "companies" not in data:
        raise CompaniesError(f"{file} must be a mapping with a top-level 'companies' key")
    entries = data["companies"]
    if not isinstance(entries, list):
        raise CompaniesError(f"{file}: 'companies' must be a list")
    if not entries:
        raise CompaniesError(f"{file}: 'companies' is empty, list at least one company")

    companies: list[Company] = []
    seen_names: set[str] = set()  # casefolded
    seen_boards: set[tuple[str, str]] = set()  # board lowercased
    for number, entry in enumerate(entries, start=1):
        company = _parse_entry(file, number, entry)
        label = f"{file} entry {number} ({company.name})"
        if company.name.casefold() in seen_names:
            raise CompaniesError(f"{label}: duplicate name {company.name!r}")
        if (company.platform, company.board.lower()) in seen_boards:
            raise CompaniesError(
                f"{label}: duplicate board {company.board!r} on {company.platform}"
            )
        seen_names.add(company.name.casefold())
        seen_boards.add((company.platform, company.board.lower()))
        companies.append(company)
    return companies


def _parse_entry(file: str, number: int, entry: Any) -> Company:
    name = entry.get("name") if isinstance(entry, dict) else None
    label = f"{file} entry {number}"
    if isinstance(name, str) and name.strip():
        label += f" ({name.strip()})"

    if not isinstance(entry, dict):
        raise CompaniesError(f"{label}: must be a mapping of fields, got {type(entry).__name__}")
    unknown = sorted(str(key) for key in entry if key not in _ALLOWED_KEYS)
    if unknown:
        raise CompaniesError(f"{label}: unknown field(s) {', '.join(unknown)}")
    for field in _REQUIRED:
        if field not in entry:
            raise CompaniesError(f"{label}: missing required field '{field}'")
        if not isinstance(entry[field], str) or not entry[field].strip():
            raise CompaniesError(f"{label}: field '{field}' must be a non-empty string")

    platform = entry["platform"]
    if platform not in PLATFORMS:
        raise CompaniesError(
            f"{label}: platform {platform!r} is not supported (use one of {', '.join(PLATFORMS)})"
        )
    board = entry["board"]
    if not is_valid_board(board):
        raise CompaniesError(f"{label}: board {board!r} is not a valid board name")
    careers_page = entry["careers_page"]
    if not _is_https_url(careers_page):
        raise CompaniesError(f"{label}: careers_page {careers_page!r} must be an https:// URL")

    region = entry.get("region", "global")
    if region not in _REGIONS:
        raise CompaniesError(f"{label}: region {region!r} must be one of {', '.join(_REGIONS)}")
    if region == "eu" and platform != "lever":
        raise CompaniesError(f"{label}: region 'eu' is only available for lever")

    return Company(
        name=entry["name"].strip(),
        platform=platform,
        board=board,
        careers_page=careers_page,
        region=region,
    )


def _is_https_url(value: str) -> bool:
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        return False
    parts = urlsplit(value)
    return parts.scheme == "https" and bool(parts.hostname)


def add_company(
    path: str | Path,
    name: str,
    platform: str,
    board: str,
    careers_page: str,
    region: str = "global",
) -> Company:
    """Append one employer to the file. The result is checked first; on any problem the file
    is left exactly as it was. The caller must have the user's yes (spec section 17.3)."""
    path = Path(path)
    try:
        original = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CompaniesError(f"cannot read {path}: {exc}") from exc
    lines = [
        "",
        f"  - name: {json.dumps(name.strip())}",
        f"    platform: {json.dumps(platform)}",
        f"    board: {json.dumps(board)}",
        f"    careers_page: {json.dumps(careers_page)}",
    ]
    if region != "global":
        lines.append(f"    region: {json.dumps(region)}")
    draft = path.with_name(f".{path.name}.new")
    try:
        draft.write_text(original.rstrip("\n") + "\n" + "\n".join(lines) + "\n", encoding="utf-8")
        try:
            companies = load_companies(draft)
        except CompaniesError as exc:
            raise CompaniesError(str(exc).replace(draft.name, path.name)) from None
        added = companies[-1]
        wanted = (name.strip(), platform, board, careers_page)
        if (added.name, added.platform, added.board, added.careers_page) != wanted:
            raise CompaniesError(
                f"{path.name} did not accept the new entry at the end of the list: "
                "add it by hand instead"
            )
        shutil.copymode(path, draft)
        os.replace(draft, path)
    finally:
        draft.unlink(missing_ok=True)
    return added
