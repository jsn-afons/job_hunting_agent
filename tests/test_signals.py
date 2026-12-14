"""Spec section 18.1: reading pay and visa sponsorship out of posting text."""

from __future__ import annotations

import pytest

from jobhunt.signals import extract_pay, extract_sponsorship


@pytest.mark.parametrize(
    ("text", "low", "high"),
    [
        ("The base salary range is $120,000 - $150,000 per year.", 120_000, 150_000),
        ("Compensation: $211.4K - $290.6K", 211_400, 290_600),
        ("Pay range: $120 - 150K USD", 120_000, 150_000),
        ("Hourly wage $50 to $60 per hour", 104_000, 124_800),
        ("Salary $100,000-$120,000. Another team: salary $130,000-$160,000.", 100_000, 160_000),
    ],
)
def test_v1_pay_is_read(text: str, low: int, high: int) -> None:
    pay = extract_pay(text)
    assert pay is not None and (pay.low, pay.high) == (low, high)


@pytest.mark.parametrize(
    "text",
    [
        "We raised $100M - $200M in funding.",
        "Our valuation is $275B.",
        "Annual bonus of $10,000 - $20,000 on top.",
        "Salary range CA$120,000 - CA$150,000",
        "Salary range 120,000 - 150,000 CAD",
        "Win $1 - $2 USD prizes",
        "No numbers here at all.",
        "Our team has 5 - 10 people",
    ],
)
def test_v1_pay_is_not_guessed(text: str) -> None:
    assert extract_pay(text) is None


@pytest.mark.parametrize(
    ("text", "verdict"),
    [
        ("We are unable to sponsor visas for this role.", "no"),
        ("Candidates must not require sponsorship now or later.", "no"),
        ("No visa sponsorship is available.", "no"),
        ("We do sponsor H-1B visas.", "yes"),
        ("Visa sponsorship is available for this role.", "yes"),
        ("We love Python. Remote friendly.", "unknown"),
        ("We sponsor an annual company event.", "unknown"),
    ],
)
def test_v2_sponsorship_verdicts(text: str, verdict: str) -> None:
    assert extract_sponsorship(text).verdict == verdict


def test_v2_hedge_text_is_mixed_and_shows_both_sentences() -> None:
    text = "We sponsor visas for some roles. We cannot sponsor visas for others."
    result = extract_sponsorship(text)
    assert result.verdict == "mixed"
    assert "sponsor visas for some" in result.evidence and "cannot sponsor" in result.evidence


def test_v2_refusal_wins_inside_one_sentence() -> None:
    assert extract_sponsorship("We do not sponsor visas.").verdict == "no"


def test_v2_evidence_is_short_and_empty_when_unknown() -> None:
    assert extract_sponsorship("Nothing here.").evidence == ""
    long = "We cannot sponsor a visa " + "x " * 400
    assert len(extract_sponsorship(long).evidence) <= 240
