"""Automatic mapping of common form fields to saved answers."""

from __future__ import annotations

import pytest

from jobhunt.apply import validate_mapping
from jobhunt.automap import build_mapping
from jobhunt.models import FormField, FormSnapshot

SAVED = {
    "first_name": "Sam",
    "last_name": "Sample",
    "email": "sam@example.com",
    "phone": "555-0100",
    "location": "Springfield, IL, USA",
    "linkedin_url": "https://www.linkedin.com/in/sam-sample",
    "work_authorization_us": "yes",
    "needs_sponsorship": "yes",
}


def field(key: str, kind: str, label: str, required: bool = False, **extra) -> FormField:
    return FormField(key=key, kind=kind, label=label, required=required, **extra)  # type: ignore[arg-type]


def snapshot(*fields: FormField) -> FormSnapshot:
    return FormSnapshot(
        url="https://job-boards.greenhouse.io/x/jobs/1",
        fields=fields,
        captcha="none",
        login_wall=False,
        code_prompt=False,
        submit_found=True,
        form_hash="h",
    )


def mapped(*fields: FormField, saved: dict[str, str] | None = None):
    have = (SAVED if saved is None else saved).get
    snap = snapshot(*fields)
    mapping, notes = build_mapping(snap, have)
    problems, _ = validate_mapping(mapping, snap)
    assert problems == [], problems  # the result is always a mapping the CLI would accept
    return mapping["fields"], notes


APPIAN = (
    field("id:first_name", "text", "First Name", True),
    field("id:last_name", "text", "Last Name", True),
    field("id:preferred_name", "text", "Preferred First Name"),
    field("id:email", "text", "Email", True),
    field("id:country", "combobox", "Country", True),
    field("id:phone", "text", "Phone", True),
    field("id:candidate-location", "combobox", "Location (City)", True),
    field("id:resume", "file", "Attach"),
    field("id:cover_letter", "file", "Attach"),
    field("id:q1", "text", "LinkedIn Profile"),
    field("id:q2", "text", "Website"),
    field("id:q3", "combobox", "Are you currently authorized to work in the city/country?", True),
    field(
        "id:q4",
        "combobox",
        "If yes, will you now or in the future require Appian to file a petition or application "
        "for employment-based visa status on your behalf?",
        True,
    ),
    field("id:q5", "combobox", "How did you hear about Appian?", True),
    field("id:gender", "combobox", "Gender"),
    field("id:veteran", "combobox", "Veteran Status"),
)


def test_a1_standard_fields_map_to_saved_answers() -> None:
    fields, _ = mapped(*APPIAN)
    assert fields["id:first_name"]["answer"] == "first_name"
    assert fields["id:last_name"]["answer"] == "last_name"
    assert fields["id:email"]["answer"] == "email"
    assert fields["id:phone"]["answer"] == "phone"
    assert fields["id:candidate-location"]["answer"] == "location"
    assert fields["id:q1"]["answer"] == "linkedin_url"
    assert fields["id:q3"]["answer"] == "work_authorization_us"
    assert fields["id:q4"]["answer"] == "needs_sponsorship"


def test_a2_resume_is_attached_and_other_files_are_skipped() -> None:
    fields, _ = mapped(
        field("id:resume", "file", "Resume/CV", True),
        field("id:cover_letter", "file", "Cover Letter"),
    )
    assert fields["id:resume"] == {"file": "resume"}
    assert fields["id:cover_letter"] == {"skip": True}


def test_a3_optional_fields_without_a_saved_answer_are_skipped() -> None:
    fields, notes = mapped(*APPIAN)
    assert fields["id:q2"] == {"skip": True}  # website: nothing saved, not required
    assert fields["id:gender"] == {"skip": True}
    assert fields["id:veteran"] == {"skip": True}
    assert not any("Gender" in n for n in notes)


def test_a4_a_required_field_without_a_saved_answer_becomes_a_question() -> None:
    fields, notes = mapped(*APPIAN)
    assert fields["id:country"]["answer"] == "country"  # recognised, but nothing saved
    assert fields["id:q5"]["answer"] == "how_did_you_hear"
    assert any("country" in n for n in notes)


def test_a5_an_unrecognised_required_field_asks_a_person_and_an_optional_one_is_skipped() -> None:
    fields, _ = mapped(
        field("id:a", "text", "What is your favourite programming language?", True),
        field("id:b", "text", "Anything else we should know?"),
    )
    assert fields["id:a"]["answer"].startswith("q_what_is_your_favourite")
    assert fields["id:a"]["question"] == "What is your favourite programming language?"
    assert fields["id:b"] == {"skip": True}


def test_a6_consent_checkboxes_are_never_ticked_for_you() -> None:
    optional, _ = mapped(
        field("name:i-ack", "checkbox", "I Acknowledge"),
        field("name:priv", "checkbox", "I have read and agree to the Privacy Notice."),
    )
    assert optional == {"name:i-ack": {"skip": True}, "name:priv": {"skip": True}}
    required, notes = mapped(field("name:terms", "checkbox", "I agree to the terms", True))
    assert required["name:terms"]["answer"].startswith("q_i_agree")  # a question, not an answer
    assert notes


def test_a7_full_name_is_drafted_from_first_and_last_for_a_person_to_confirm() -> None:
    fields, _ = mapped(field("id:name", "text", "Full Name", True))
    assert fields["id:name"]["answer"] == "full_name"
    assert fields["id:name"]["draft"] == "Sam Sample"


def test_a8_no_draft_when_the_parts_are_missing() -> None:
    fields, _ = mapped(field("id:name", "text", "Legal Name", True), saved={})
    assert "draft" not in fields["id:name"]


def test_a9_required_demographic_question_is_asked_not_assumed() -> None:
    fields, notes = mapped(field("id:g", "combobox", "Gender", True))
    assert fields["id:g"]["answer"] == "gender"
    assert notes


def test_a10_an_unknown_kind_is_skipped_unless_required() -> None:
    optional, _ = mapped(field("id:u", "unknown", "Pick a card"))
    assert optional["id:u"] == {"skip": True}


@pytest.mark.parametrize(
    ("label", "key"),
    [
        ("Phone Number", "phone"),
        ("Mobile phone", "phone"),
        ("LinkedIn Profile, if available", "linkedin_url"),
        ("GitHub URL", "github_url"),
        ("Will you now or in the future require visa sponsorship?", "needs_sponsorship"),
        ("Are you legally authorized to work in the United States?", "work_authorization_us"),
        ("Are you willing to relocate?", "willing_to_relocate"),
        ("Earliest start date", "earliest_start_date"),
        ("Last Name", "last_name"),
    ],
)
def test_a11_label_wording_variants(label: str, key: str) -> None:
    saved = {**SAVED, key: "x"}
    fields, _ = mapped(field("id:f", "text", label, True), saved=saved)
    assert fields["id:f"]["answer"] == key


def test_a12_a_saved_blank_answer_counts_as_nothing_saved_for_an_optional_field() -> None:
    fields, _ = mapped(field("id:w", "text", "Website"), saved={**SAVED, "website": ""})
    assert fields["id:w"] == {"skip": True}


def test_a13_an_earlier_answer_key_for_the_same_field_is_reused() -> None:
    question = field("id:q9", "combobox", "Have you been employed by Appian before?", True)
    snap = snapshot(question)
    saved = {**SAVED, "worked_at_appian_before": "No"}
    mapping, notes = build_mapping(snap, saved.get, {"id:q9": "worked_at_appian_before"})
    assert mapping["fields"]["id:q9"]["answer"] == "worked_at_appian_before"
    assert notes == []  # nothing left to ask


def test_a14_a_known_key_without_an_answer_is_not_used() -> None:
    question = field("id:q9", "combobox", "Have you been employed by Appian before?", True)
    mapping, _ = build_mapping(snapshot(question), SAVED.get, {"id:q9": "gone"})
    assert mapping["fields"]["id:q9"]["answer"].startswith("q_have_you_been")


def test_a15_an_optional_if_follow_up_is_not_answered_from_a_word_inside_it() -> None:
    follow_up = field(
        "id:q1",
        "text",
        "If you're not authorized to work at this location, what sponsorship would you require?",
        False,
    )
    mapping, _ = build_mapping(snapshot(follow_up), SAVED.get)
    assert mapping["fields"]["id:q1"] == {"skip": True}


def test_a16_the_hispanic_question_is_not_answered_with_a_race() -> None:
    hispanic = field("id:h", "combobox", "Are you Hispanic/Latino?", False)
    saved = {**SAVED, "race_ethnicity": "Black or African American"}
    mapping, _ = build_mapping(snapshot(hispanic), saved.get)
    assert mapping["fields"]["id:h"] == {"skip": True}


def test_a17_a_sponsorship_question_that_mentions_work_authorization_is_about_sponsorship() -> None:
    q = "Will you require company sponsorship to extend your current work authorization status?"
    other = "Are you authorized to work in the US without sponsorship?"
    mapping, _ = build_mapping(
        snapshot(field("id:s", "radio", q, True), field("id:a", "radio", other, True)), SAVED.get
    )
    assert mapping["fields"]["id:s"]["answer"] == "needs_sponsorship"
    assert mapping["fields"]["id:a"]["answer"] == "work_authorization_us"
