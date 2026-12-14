from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from jobhunt.risk import assess

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
LONG = "We build software for small businesses and work with customers every day. " * 12


def job(description: str = LONG, title: str = "Security Analyst", **fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "title": title,
        "description": description,
        "posted_at": "2026-12-01T00:00:00Z",
        "first_seen": "2026-12-01T00:00:00Z",
    }
    return {**base, **fields}


def codes(description: str = LONG, **fields: Any) -> set[str]:
    return {s.code for s in assess(job(description, **fields), now=NOW).signals}


def test_x1_ordinary_posting_is_ok() -> None:
    risk = assess(job(), now=NOW)
    assert risk.level == "ok"
    assert risk.signals == ()


@pytest.mark.parametrize(
    "text",
    [
        "You will need to pay a $200 training fee before your first day.",
        "A refundable deposit is required to ship your equipment.",
        "Purchase your own equipment from our vendor and we reimburse you later.",
    ],
)
def test_x2_asking_for_money_is_a_scam(text: str) -> None:
    risk = assess(job(LONG + text), now=NOW)
    assert risk.level == "scam"
    assert "asks_for_payment" in {s.code for s in risk.signals}


@pytest.mark.parametrize(
    "text",
    [
        "We will send you a check for equipment. Deposit it, then send back the rest.",
        "Your first task is to buy gift cards for clients.",
    ],
)
def test_x3_check_and_gift_card_schemes_are_a_scam(text: str) -> None:
    assert assess(job(LONG + text), now=NOW).level == "scam"


def test_x4_ssn_alone_is_only_a_warning_not_a_scam() -> None:
    # Real employers ask for an SSN, but only after an offer: a hint, not proof.
    risk = assess(job(LONG + "Send your social security number with your application."), now=NOW)
    assert risk.level == "caution"


def test_x5_off_platform_chat_and_personal_email_add_up_to_a_scam() -> None:
    text = (
        "Message us on WhatsApp to start your interview. "
        "Send your resume to hiring.team.jobs@gmail.com today."
    )
    risk = assess(job(LONG + text), now=NOW)
    assert {"off_platform_chat", "personal_email_contact"} <= {s.code for s in risk.signals}
    assert risk.score == 11  # 6 + 5: two strong hints together reach the scam line (10)
    assert risk.level == "scam"


def test_x6_company_email_is_not_flagged() -> None:
    assert "personal_email_contact" not in codes(LONG + "Email recruiting@example.com to apply.")


def test_x7_unrealistic_pay_is_flagged() -> None:
    assert "too_good_to_be_true" in codes(LONG + "Earn $5,000 per week with no experience needed.")


def test_x8_stale_posting_is_a_ghost_hint() -> None:
    old = "2026-09-01T00:00:00Z"
    assert "stale" in codes(posted_at=old, first_seen=old)
    assert "stale" not in codes()


def test_x9_thin_description_is_a_hint() -> None:
    assert "thin" in codes("Join our team.")


def test_x10_talent_pool_language_is_a_ghost_hint() -> None:
    assert "evergreen" in codes("Join our talent community for future opportunities. " + LONG)


def test_x11_entry_title_with_senior_years() -> None:
    risk = assess(job(LONG + "Requires 10+ years of experience.", title="Junior Analyst"), now=NOW)
    assert "mislabelled" in {s.code for s in risk.signals}


def test_x12_two_weak_signals_make_a_caution() -> None:
    old = "2026-09-01T00:00:00Z"
    risk = assess(job("Short post.", posted_at=old, first_seen=old), now=NOW)
    assert risk.level == "caution"  # thin 2 + stale 2


def test_x13_one_weak_signal_stays_ok() -> None:
    assert assess(job("Short post."), now=NOW).level == "ok"


def test_x14_undated_posting_is_not_called_stale() -> None:
    assert "stale" not in codes(posted_at=None, first_seen=None)


def test_x15_summary_lists_every_reason() -> None:
    risk = assess(job("You will need to pay a fee."), now=NOW)
    assert "pay" in risk.summary and "short" in risk.summary


def test_x16_future_dates_do_not_crash() -> None:
    assert "stale" not in codes(posted_at="2027-01-01T00:00:00Z")


def test_x17_talent_pool_wording_at_the_end_is_boilerplate() -> None:
    assert "evergreen" not in codes(LONG * 3 + "Join our talent community for future roles.")


def test_x18_senior_associate_is_not_an_entry_title() -> None:
    risk = assess(job(LONG + "Needs 8+ years of experience.", title="Senior Associate"), now=NOW)
    assert "mislabelled" not in {s.code for s in risk.signals}


def test_x19_company_age_is_not_required_experience() -> None:
    risk = assess(job(LONG + "We have served clients for 25+ years.", title="Associate"), now=NOW)
    assert "mislabelled" not in {s.code for s in risk.signals}
