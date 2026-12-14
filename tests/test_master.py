"""Tests for master.py. Spec IDs M1-M5 in docs/SPEC.md section 16."""

from __future__ import annotations

import copy
import json
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from jobhunt import master
from jobhunt.master import MasterError
from jobhunt.profile import import_resume

NOW = datetime(2026, 12, 4, 15, 30, 0, tzinfo=UTC)

RESUME_TEXT = """Ada Example
Boston, MA | ada@example.com
Experience
Backend Developer, Acme Corp 2024-2025
Built an invoice API in FastAPI used by 40 clients.
Cut report time by 30% with PostgreSQL indexes.
Wrote the onboarding guide for new developers on the team.
Projects
Budget Tracker, personal project 2025
Made a small budgeting app in Python with a Docker setup.
Education
BSc Computer Science, State University 2023
Skills: Python, FastAPI, PostgreSQL, Docker, SQL
"""

MASTER: dict[str, Any] = {
    "version": 1,
    "name": "Ada Example",
    "contact": "Boston, MA | ada@example.com",
    "summary": "",
    "skills": ["Python", "FastAPI", "PostgreSQL", "Docker", "SQL"],
    "sections": [
        {
            "id": "experience",
            "title": "Experience",
            "entries": [
                {
                    "id": "e1",
                    "heading": "Backend Developer, Acme Corp",
                    "subheading": "",
                    "dates": "2024-2025",
                    "bullets": [
                        {
                            "id": "e1b1",
                            "text": "Built an invoice API in FastAPI used by 40 clients.",
                        },
                        {"id": "e1b2", "text": "Cut report time by 30% with PostgreSQL indexes."},
                        {
                            "id": "e1b3",
                            "text": "Wrote the onboarding guide for new developers on the team.",
                        },
                    ],
                }
            ],
        },
        {
            "id": "projects",
            "title": "Projects",
            "entries": [
                {
                    "id": "p1",
                    "heading": "Budget Tracker",
                    "subheading": "personal project",
                    "dates": "2025",
                    "bullets": [
                        {
                            "id": "p1b1",
                            "text": "Made a small budgeting app in Python with a Docker setup.",
                        }
                    ],
                }
            ],
        },
    ],
}


def fresh() -> dict[str, Any]:
    return copy.deepcopy(MASTER)


def make_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    src = tmp_path / "cv.txt"
    src.write_text(RESUME_TEXT, encoding="utf-8")
    import_resume(src, home)
    return home


def accepted_home(tmp_path: Path) -> Path:
    home = make_home(tmp_path)
    master.propose_master(home, fresh())
    master.accept_master(home, lambda: NOW)
    return home


def variant(job_id: int = 7, **changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": 1,
        "job_id": job_id,
        "skills": ["Python", "FastAPI"],
        "sections": [
            {
                "id": "experience",
                "entries": [
                    {
                        "id": "e1",
                        "bullets": [
                            {"from": ["e1b1"]},
                            {
                                "from": ["e1b2"],
                                "text": "Reduced report time by 30% by adding PostgreSQL indexes.",
                            },
                        ],
                    }
                ],
            }
        ],
    }
    data.update(changes)
    return data


def fake_render(html: str, dest: Path) -> None:
    dest.write_bytes(b"%PDF-1.4 fake " + html.encode())


def approved_variant(home: Path, job_id: int = 7) -> Path:
    master.save_variant(home, variant(job_id))
    return master.approve_variant(home, job_id, fake_render, lambda: NOW)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ---------------------------------------------------------------- M1: the master's shape


def test_m1_a_valid_master_parses() -> None:
    clean = master.parse_master(fresh())
    assert clean["name"] == "Ada Example"
    assert clean["sections"][0]["entries"][0]["bullets"][0]["id"] == "e1b1"
    assert clean["summary"] == ""


def _without(path: list[Any]) -> dict[str, Any]:
    data = fresh()
    node: Any = data
    for key in path[:-1]:
        node = node[key]
    del node[path[-1]]
    return data


def _set(path: list[Any], value: Any) -> dict[str, Any]:
    data = fresh()
    node: Any = data
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return data


@pytest.mark.parametrize(
    ("data", "where", "message"),
    [
        (_without(["name"]), "name", "missing"),
        (_set(["version"], 2), "version", "integer 1"),
        (_set(["extra"], 1), "master", "unknown key"),
        (_set(["sections", 0, "id"], "Bad Id"), "sections[0].id", "a-z"),
        (_set(["sections", 1, "id"], "experience"), "sections[1].id", "duplicate"),
        (
            _set(["sections", 0, "entries", 0, "bullets", 0, "id"], "e1b2"),
            "bullets[1].id",
            "duplicate",
        ),
        (
            _set(["sections", 0, "entries", 0, "bullets", 0, "text"], "short"),
            "bullets[0].text",
            "10 to 400",
        ),
        (_set(["skills"], ["Python", "python"]), "skills", "twice"),
        (_set(["sections"], []), "sections", "1 to 12"),
        (_without(["sections", 0, "entries", 0, "heading"]), "entries[0].heading", "missing"),
    ],
)
def test_m1_every_rule_names_its_path(data: dict[str, Any], where: str, message: str) -> None:
    with pytest.raises(MasterError, match=rf"{re.escape(where)}.*{message}"):
        master.parse_master(data)


def test_m1_claim_tokens() -> None:
    found = master.claim_tokens("Built the API with FastAPI for 1,200 users. Then SQL grew 30%.")
    assert found == {"fastapi", "api", "1200", "sql", "30%"}  # "Built" and "Then" are grammar


# ---------------------------------------------------------------- M2: grounding


def test_m2_a_true_master_is_accepted(tmp_path: Path) -> None:
    home = make_home(tmp_path)
    assert master.propose_master(home, fresh())  # returns the diff


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        (
            _set(
                ["sections", 0, "entries", 0, "bullets", 0, "text"],
                "Built an API used by 400 clients.",
            ),
            "'400'",
        ),
        (
            _set(
                ["sections", 0, "entries", 0, "bullets", 0, "text"],
                "Deployed services on Kubernetes at work.",
            ),
            "kubernetes",
        ),
        (_set(["skills"], ["Python", "Rust"]), "Rust"),
        (_set(["sections", 0, "entries", 0, "dates"], "2019-2021"), "'2019'"),
        (_set(["name"], "Grace Hopper"), "grace"),
    ],
)
def test_m2_invented_facts_are_refused(tmp_path: Path, data: dict[str, Any], needle: str) -> None:
    home = make_home(tmp_path)
    with pytest.raises(MasterError, match=rf"not in your resume.*|{needle}") as exc:
        master.propose_master(home, data)
    assert needle.lower().strip("'") in str(exc.value).lower()
    assert not (home / "profile" / master.PENDING_NAME).exists()


def test_m2_propose_needs_an_imported_resume(tmp_path: Path) -> None:
    with pytest.raises(MasterError, match="no resume imported"):
        master.propose_master(tmp_path / "empty", fresh())


# ---------------------------------------------------------------- M3: propose, diff, accept


def test_m3_nothing_replaces_the_master_until_accept(tmp_path: Path) -> None:
    home = make_home(tmp_path)
    diff = master.propose_master(home, fresh())
    assert any(line.startswith("+ bullet e1b1") for line in diff)
    assert (home / "profile" / master.PENDING_NAME).is_file()
    with pytest.raises(MasterError, match="no master resume yet"):
        master.load_master(home)
    path = master.accept_master(home, lambda: NOW)
    assert master.load_master(home)["name"] == "Ada Example"
    assert not (home / "profile" / master.PENDING_NAME).exists()
    assert mode(path) == 0o600


def test_m3_updating_shows_changes_and_keeps_the_old_copy(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    (home.parent / "new.txt").write_text(
        RESUME_TEXT
        + "Certification: AWS Cloud Practitioner 2026\nShipped a 99 percent test suite.\n",
        encoding="utf-8",
    )
    import_resume(home.parent / "new.txt", home)
    newer = fresh()
    newer["sections"][0]["entries"][0]["bullets"][0]["text"] = (
        "Built an invoice API in FastAPI used by 40 clients, with a 99 percent test suite."
    )
    newer["sections"].append(
        {
            "id": "certs",
            "title": "Certifications",
            "entries": [
                {
                    "id": "c1",
                    "heading": "AWS Cloud Practitioner",
                    "subheading": "",
                    "dates": "2026",
                    "bullets": [],
                }
            ],
        }
    )
    diff = master.propose_master(home, newer)
    text = "\n".join(diff)
    assert "~ bullet e1b1" in text and "+ entry c1" in text
    assert "e1b2" not in text  # unchanged things are not listed
    master.accept_master(home, lambda: NOW)
    kept = list((home / "profile" / master.HISTORY_DIR).glob("master-20261204T153000Z.json"))
    assert len(kept) == 1
    assert (
        json.loads(kept[0].read_text())["sections"][0]["entries"][0]["bullets"][0]["text"]
        == (MASTER["sections"][0]["entries"][0]["bullets"][0]["text"])
    )
    assert mode(kept[0]) == 0o600
    assert mode(home / "profile" / master.HISTORY_DIR) == 0o700


def test_m3_accept_without_a_proposal_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(MasterError, match="no proposed master"):
        master.accept_master(make_home(tmp_path), lambda: NOW)


# ---------------------------------------------------------------- M4: variant rules


def test_m4_a_faithful_variant_passes_and_reviews_rewordings(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    job_id, review = master.save_variant(home, variant())
    text = "\n".join(review)
    assert job_id == 7
    assert "= kept: Built an invoice API" in text
    assert "~ REWORDED from e1b2" in text and "before: Cut report time" in text
    assert "WARNING: left out whole sections: Projects" in text


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("Reduced report time by 45% by adding PostgreSQL indexes.", "45%"),
        ("Reduced report time by 30% by adding Redis caching in place.", "redis"),
        ("Reduced report time by 30% using Kubernetes and PostgreSQL.", "kubernetes"),
    ],
)
def test_m4_invented_facts_in_a_rewording_are_refused(
    tmp_path: Path, text: str, needle: str
) -> None:
    home = accepted_home(tmp_path)
    bad = variant()
    bad["sections"][0]["entries"][0]["bullets"][1]["text"] = text
    with pytest.raises(MasterError, match="not in the facts it cites") as exc:
        master.save_variant(home, bad)
    assert needle in str(exc.value).lower()


def _bullets(*bullets: dict[str, Any]) -> dict[str, Any]:
    data = variant()
    data["sections"][0]["entries"][0]["bullets"] = list(bullets)
    return data


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (variant(job_id=0), "positive integer"),
        (variant(skills=["Python", "Rust"]), "not a skill in the master"),
        (variant(skills=["Python", "python"]), "twice"),
        (variant(sections=[{"id": "awards", "entries": []}]), "not a section"),
        (
            variant(sections=[{"id": "experience", "entries": [{"id": "p1", "bullets": []}]}]),
            "not an entry",
        ),
        (_bullets({"from": ["p1b1"]}), "not a bullet of entry"),
        (_bullets({"from": ["e1b1", "e1b2"]}), "exactly one id"),
        (_bullets({"from": ["e1b1"]}, {"from": ["e1b1"]}), "kept twice"),
        (_bullets({"from": []}), "1 to 12"),
        (_bullets({"from": ["e1b1"], "text": "too short"}), "10 to 400"),
        (_bullets({"from": ["e1b1"], "heading": "Boss"}), "unknown key"),
    ],
)
def test_m4_each_rule_has_a_clear_failure(
    tmp_path: Path, data: dict[str, Any], message: str
) -> None:
    home = accepted_home(tmp_path)
    with pytest.raises(MasterError, match=message):
        master.save_variant(home, data)


def test_m4_headings_and_dates_cannot_be_changed(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    bad = variant()
    bad["sections"][0]["entries"][0]["heading"] = "Senior Backend Developer"
    with pytest.raises(MasterError, match="unknown key"):
        master.save_variant(home, bad)


def test_m4_merging_two_bullets_into_one_rewording_works(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    merged = _bullets(
        {
            "from": ["e1b1", "e1b2"],
            "text": "Built an invoice API in FastAPI for 40 clients and cut report time by 30%.",
        }
    )
    assert master.save_variant(home, merged)[0] == 7


def test_m4_a_summary_may_only_use_what_the_master_has(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    ok = variant(summary="Backend developer who ships FastAPI services with PostgreSQL.")
    assert master.save_variant(home, ok)
    with pytest.raises(MasterError, match="'java'"):
        master.save_variant(home, variant(summary="Backend developer with Java and PostgreSQL."))


# ---------------------------------------------------------------- M5: states and the upload


def test_m5_no_variant_means_the_original_resume(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    assert master.resume_for_job(home, 7) == home / "profile" / "resume.txt"


def test_m5_a_pending_variant_is_never_uploaded(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    master.save_variant(home, variant())
    with pytest.raises(MasterError, match="not approved"):
        master.resume_for_job(home, 7)
    assert master.list_variants(home) == [(7, "pending")]


def test_m5_approving_makes_the_pdf_the_upload(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    pdf = approved_variant(home)
    assert pdf.name == "Ada_Example_Resume.pdf"
    assert master.resume_for_job(home, 7) == pdf
    assert mode(pdf) == 0o600
    assert mode(pdf.parent) == 0o700
    body = pdf.read_text(errors="ignore")
    assert "Reduced report time by 30%" in body  # the reworded line
    assert "Cut report time" not in body  # the original of a reworded line is gone
    assert "Budget Tracker" not in body  # an omitted entry is gone
    assert "Python, FastAPI" in body
    assert master.list_variants(home) == [(7, "approved")]


def test_m5_an_edited_approved_variant_is_stale(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    approved_variant(home)
    path = home / "profile" / "variants" / "7" / master.VARIANT_NAME
    record = json.loads(path.read_text())
    record["variant"]["skills"] = ["Python"]
    path.write_text(json.dumps(record))
    with pytest.raises(MasterError, match="changed since approval"):
        master.resume_for_job(home, 7)


def test_m5_an_edited_pdf_is_stale(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    pdf = approved_variant(home)
    pdf.write_bytes(b"something else")
    with pytest.raises(MasterError, match="changed since approval"):
        master.resume_for_job(home, 7)


def test_m5_tailoring_again_goes_back_to_pending_and_removes_the_pdf(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    pdf = approved_variant(home)
    master.save_variant(home, variant(skills=["Python"]))
    assert not pdf.exists()
    with pytest.raises(MasterError, match="not approved"):
        master.resume_for_job(home, 7)


def test_m5_a_master_change_that_breaks_the_variant_blocks_approval(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    master.save_variant(home, variant())
    smaller = fresh()
    smaller["sections"][0]["entries"][0]["bullets"].pop(1)  # e1b2 is gone
    master.propose_master(home, smaller)
    master.accept_master(home, lambda: NOW)
    with pytest.raises(MasterError, match="e1b2"):
        master.approve_variant(home, 7, fake_render, lambda: NOW)


def test_m5_drop_goes_back_to_the_original(tmp_path: Path) -> None:
    home = accepted_home(tmp_path)
    approved_variant(home)
    master.drop_variant(home, 7)
    assert master.resume_for_job(home, 7) == home / "profile" / "resume.txt"
    with pytest.raises(MasterError, match="no tailored resume"):
        master.drop_variant(home, 7)


def test_m5_html_is_escaped_and_loads_nothing_from_outside() -> None:
    data = fresh()
    data["name"] = "Ada <script>alert(1)</script>"
    html = master.render_html(data, None)
    assert "<script>" not in html
    assert "default-src 'none'" in html


def test_m3_an_empty_field_is_not_a_change() -> None:
    lines = master.diff_master(None, master.parse_master(fresh()))
    assert not any("summary" in line for line in lines)
    gone = fresh()
    gone["skills"].remove("Docker")
    gone_lines = master.diff_master(master.parse_master(fresh()), master.parse_master(gone))
    assert gone_lines == ["- skill docker: Docker"]


def test_m4_a_skill_is_not_a_fact_about_a_bullet(tmp_path: Path) -> None:
    """Docker is a master skill, but the Acme bullets never say Docker was used there."""
    home = accepted_home(tmp_path)
    bad = variant()
    bad["sections"][0]["entries"][0]["bullets"][1]["text"] = (
        "Reduced report time by 30% with PostgreSQL indexes in Docker."
    )
    with pytest.raises(MasterError, match="'docker'"):
        master.save_variant(home, bad)
