"""The resume and the common application questions (spec section 9).

The resume is stored as exactly two files: a copy of the original (for upload) and a
plain-text version (for ranking and for the AI). Nothing else is kept.
"""

from __future__ import annotations

import io
import os
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PyPdfError

MAX_BYTES = 10 * 1024 * 1024
MIN_TEXT_CHARS = 200
_MAX_DOCX_XML_BYTES = 50 * 1024 * 1024  # a zip can lie about its size: check the claim
_EXTENSIONS = (".pdf", ".docx", ".md", ".txt")
_TEXT_NAME = "resume.txt"
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_NO_TEXT = "no text found: is this a scanned image? Export a text PDF or a .docx"
_DECLINE = ' You may answer "Decline to self-identify".'

COMMON_KEYS: tuple[tuple[str, str], ...] = (
    ("first_name", "What is your legal first name?"),
    ("last_name", "What is your legal last name?"),
    ("email", "What email address should employers use to reach you?"),
    ("phone", "What phone number should employers use to reach you?"),
    ("location", "Where do you live now (city, state/region, country)?"),
    ("linkedin_url", "What is your LinkedIn profile URL? (leave blank if none)"),
    ("github_url", "What is your GitHub profile URL? (leave blank if none)"),
    ("website", "What is your personal website or portfolio URL? (leave blank if none)"),
    (
        "work_authorization_us",
        "Are you legally authorized to work in the US? (yes/no)",
    ),
    (
        "needs_sponsorship",
        "Will you now or in the future need visa sponsorship to work in the US? (yes/no)",
    ),
    ("willing_to_relocate", "Are you willing to relocate for a job? (yes/no)"),
    ("notice_period", "How much notice do you need to give before you can start a new job?"),
    ("earliest_start_date", "What is the earliest date you could start a new job?"),
    ("salary_expectation", "What salary (per year, in USD) do you expect?"),
    ("gender", "What is your gender?" + _DECLINE),
    ("race_ethnicity", "What is your race or ethnicity?" + _DECLINE),
    ("veteran_status", "Are you a protected veteran?" + _DECLINE),
    ("disability_status", "Do you have a disability?" + _DECLINE),
)


class ProfileError(ValueError):
    """The resume could not be imported, or none has been imported yet."""


@dataclass(frozen=True)
class ResumeInfo:
    original: Path
    text_path: Path
    chars: int


def import_resume(src: Path, home: Path) -> ResumeInfo:
    """Extract text from `src` and store a copy plus a text version under `<home>/profile`."""
    src = Path(src)
    ext = src.suffix.lower()
    if ext not in _EXTENSIONS:
        raise ProfileError(
            f"unsupported resume type {src.suffix!r}: use one of {', '.join(_EXTENSIONS)}"
        )
    try:
        if not src.is_file():
            raise ProfileError(f"{src} is not a file")
        size = src.stat().st_size
        if size > MAX_BYTES:  # checked before reading a single byte
            raise ProfileError(f"{src.name} is {size} bytes: the limit is {MAX_BYTES} (10 MB)")
        data = src.read_bytes()
    except OSError as exc:
        raise ProfileError(f"cannot read {src}: {exc}") from exc

    text = _extract(ext, data, src.name)
    if len("".join(text.split())) < MIN_TEXT_CHARS:
        raise ProfileError(f"{src.name}: {_NO_TEXT}")

    folder = Path(home) / "profile"
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)  # mkdir's mode is filtered by umask, so set it explicitly
    original = folder / f"resume{ext}"
    text_path = folder / _TEXT_NAME
    # Remove an old original with another extension. resume.txt is never removed here:
    # it is the text file too, and is overwritten below.
    for other in _EXTENSIONS:
        if other != ext and other != ".txt":
            (folder / f"resume{other}").unlink(missing_ok=True)
    _write_private(original, data)
    if original != text_path:
        _write_private(text_path, text.encode("utf-8"))
    return ResumeInfo(original=original, text_path=text_path, chars=len(text))


def resume_text(home: Path) -> str:
    path = Path(home) / "profile" / _TEXT_NAME
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ProfileError("no resume imported yet: import one first") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise ProfileError(f"cannot read {path}: {exc}") from exc


def resume_file(home: Path) -> Path:
    folder = Path(home) / "profile"
    for ext in _EXTENSIONS:  # .txt last: resume.txt exists after every import
        candidate = folder / f"resume{ext}"
        if candidate.is_file():
            return candidate
    raise ProfileError("no resume imported yet: import one first")


def _write_private(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)  # a pre-existing file keeps its old mode otherwise
        with os.fdopen(fd, "wb") as handle:
            fd = -1  # the file object now owns the descriptor
            handle.write(data)
    finally:
        if fd != -1:
            os.close(fd)


def _extract(ext: str, data: bytes, name: str) -> str:
    if ext == ".pdf":
        return _pdf_text(data, name)
    if ext == ".docx":
        return _docx_text(data, name)
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ProfileError(f"{name} is not UTF-8 text: {exc}") from exc


def _pdf_text(data: bytes, name: str) -> str:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ProfileError(f"{name} is password protected: remove the password and retry")
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    except (PyPdfError, ValueError, KeyError, TypeError, OSError) as exc:
        # pypdf raises assorted types on damaged files; all mean "cannot read this PDF".
        raise ProfileError(f"cannot read {name} as a PDF: {exc}") from exc


def _docx_text(data: bytes, name: str) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > _MAX_DOCX_XML_BYTES:
                raise ProfileError(f"{name}: document.xml is too large to read safely")
            xml = archive.read(info)
        root = ET.fromstring(xml)  # noqa: S314 - stdlib only by spec; size capped, expat limits expansion
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as exc:
        raise ProfileError(f"cannot read {name} as a .docx file: {exc!r}") from exc
    lines = []
    for para in root.iter(f"{_W}p"):
        parts = []
        for el in para.iter():
            if el.tag == f"{_W}t":
                parts.append(el.text or "")
            elif el.tag == f"{_W}tab":
                parts.append("\t")
        lines.append("".join(parts))
    return "\n".join(lines)
