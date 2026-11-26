from __future__ import annotations

import stat
import zipfile
from pathlib import Path

import pytest

from jobhunt import profile
from jobhunt.profile import (
    COMMON_KEYS,
    ProfileError,
    import_resume,
    resume_file,
    resume_text,
)

FIXTURE = Path(__file__).parent / "fixtures" / "resume.pdf"
LINES = [f"Line {i}: built reliable backend services in Python for customers" for i in range(8)]
BODY = "\n".join(LINES)
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def make_docx(path: Path, lines: list[str]) -> Path:
    paras = "".join(f"<w:p><w:r><w:t>{line}</w:t></w:r></w:p>" for line in lines)
    xml = f'<?xml version="1.0"?><w:document xmlns:w="{_W}"><w:body>{paras}</w:body></w:document>'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("word/document.xml", xml)
    return path


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize("ext", [".txt", ".md"])
def test_p1_text_import(tmp_path: Path, ext: str) -> None:
    src = tmp_path / f"cv{ext}"
    src.write_text(BODY, encoding="utf-8")
    info = import_resume(src, tmp_path / "home")
    assert info.original.name == f"resume{ext}"
    assert resume_text(tmp_path / "home") == BODY
    assert resume_file(tmp_path / "home") == info.original
    assert info.chars == len(BODY)
    assert mode(info.original) == 0o600
    assert mode(info.text_path) == 0o600
    assert mode(tmp_path / "home" / "profile") == 0o700


def test_p1_docx_import(tmp_path: Path) -> None:
    src = make_docx(tmp_path / "cv.docx", LINES)
    info = import_resume(src, tmp_path / "home")
    assert resume_text(tmp_path / "home") == BODY
    assert info.original.read_bytes() == src.read_bytes()
    assert mode(info.original) == 0o600
    assert mode(info.text_path) == 0o600
    assert mode(tmp_path / "home" / "profile") == 0o700


def test_p1_pdf_import(tmp_path: Path) -> None:
    info = import_resume(FIXTURE, tmp_path / "home")
    text = resume_text(tmp_path / "home")
    assert "Ada Example" in text
    assert info.original.read_bytes() == FIXTURE.read_bytes()
    assert info.text_path.name == "resume.txt"
    assert mode(info.original) == 0o600
    assert mode(info.text_path) == 0o600
    assert mode(tmp_path / "home" / "profile") == 0o700


@pytest.mark.parametrize("content", ["", "too short", " \n\t " * 500])
def test_p2_short_text_mentions_scanned(tmp_path: Path, content: str) -> None:
    src = tmp_path / "cv.txt"
    src.write_text(content)
    with pytest.raises(ProfileError, match="scanned"):
        import_resume(src, tmp_path / "home")
    assert not (tmp_path / "home" / "profile" / "resume.txt").exists()


def test_p2_unknown_extension(tmp_path: Path) -> None:
    src = tmp_path / "cv.rtf"
    src.write_text(BODY)
    with pytest.raises(ProfileError, match="unsupported"):
        import_resume(src, tmp_path / "home")


def test_p2_too_big(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "cv.txt"
    src.write_bytes(b"a" * (10 * 1024 * 1024 + 1))
    with pytest.raises(ProfileError, match="10 MB"):
        import_resume(src, tmp_path / "home")


def test_p2_size_checked_before_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "cv.txt"
    src.write_bytes(b"a" * (10 * 1024 * 1024 + 1))

    def boom(self: Path) -> bytes:
        raise AssertionError("file was read before the size check")

    monkeypatch.setattr(Path, "read_bytes", boom)
    with pytest.raises(ProfileError, match="10 MB"):
        import_resume(src, tmp_path / "home")


def test_p3_reimport_removes_old_original(tmp_path: Path) -> None:
    home = tmp_path / "home"
    first = tmp_path / "cv.md"
    first.write_text(BODY)
    old = import_resume(first, home).original
    info = import_resume(make_docx(tmp_path / "cv.docx", LINES), home)
    assert not old.exists()
    assert resume_file(home) == info.original
    assert info.original.suffix == ".docx"
    # and back to .txt (which shares its name with the text copy) then to .pdf
    txt = tmp_path / "again.txt"
    txt.write_text(BODY + "\nsecond")
    info = import_resume(txt, home)
    assert not (home / "profile" / "resume.docx").exists()
    assert resume_file(home) == info.original
    assert resume_text(home).endswith("second")
    import_resume(FIXTURE, home)
    assert resume_file(home).suffix == ".pdf"
    assert "Ada Example" in resume_text(home)
    assert sorted(p.name for p in (home / "profile").iterdir()) == ["resume.pdf", "resume.txt"]


def test_p4_nothing_imported(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="no resume"):
        resume_text(tmp_path)
    with pytest.raises(ProfileError, match="no resume"):
        resume_file(tmp_path)


def test_extra_failed_reimport_keeps_old_resume(tmp_path: Path) -> None:
    home = tmp_path / "home"
    good = tmp_path / "cv.md"
    good.write_text(BODY)
    import_resume(good, home)
    bad = tmp_path / "scan.txt"
    bad.write_text("x")
    with pytest.raises(ProfileError):
        import_resume(bad, home)
    assert resume_text(home) == BODY


def test_extra_corrupt_files(tmp_path: Path) -> None:
    for name in ("bad.pdf", "bad.docx"):
        src = tmp_path / name
        src.write_bytes(b"this is not a real file")
        with pytest.raises(ProfileError, match="cannot read"):
            import_resume(src, tmp_path / "home")


def test_extra_docx_without_document_xml(tmp_path: Path) -> None:
    src = tmp_path / "cv.docx"
    with zipfile.ZipFile(src, "w") as archive:
        archive.writestr("other.xml", "<x/>")
    with pytest.raises(ProfileError, match="cannot read"):
        import_resume(src, tmp_path / "home")


def test_extra_missing_file_and_uppercase_extension(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="not a file"):
        import_resume(tmp_path / "nope.txt", tmp_path / "home")
    src = tmp_path / "CV.TXT"
    src.write_text(BODY)
    assert import_resume(src, tmp_path / "home").original.name == "resume.txt"


def test_extra_reimport_tightens_loose_permissions(tmp_path: Path) -> None:
    home = tmp_path / "home"
    src = tmp_path / "cv.md"
    src.write_text(BODY)
    info = import_resume(src, home)
    info.original.chmod(0o644)
    info.text_path.chmod(0o644)
    info = import_resume(src, home)
    assert mode(info.original) == 0o600
    assert mode(info.text_path) == 0o600


def test_extra_common_keys() -> None:
    keys = [key for key, _ in COMMON_KEYS]
    assert len(keys) == len(set(keys)) == 18
    assert dict(COMMON_KEYS)["needs_sponsorship"] == (
        "Will you now or in the future need visa sponsorship to work in the US? (yes/no)"
    )
    for key in ("gender", "race_ethnicity", "veteran_status", "disability_status"):
        assert "Decline to self-identify" in dict(COMMON_KEYS)[key]
    assert profile.COMMON_KEYS is COMMON_KEYS
