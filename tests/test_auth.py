"""Spec section 18.4: the person's own work authorization statement."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from jobhunt import auth
from jobhunt.store import Store

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


@pytest.fixture
def store(tmp_path: Path):
    with Store(tmp_path / "jobhunt.db") as s:
        yield s


def test_w1_nothing_saved(store: Store) -> None:
    assert auth.get_auth(store, NOW) is None


def test_w2_visa_with_end_date_counts_days(store: Store) -> None:
    auth.set_auth(store, "f1_opt", "2027-06-30")
    status = auth.get_auth(store, NOW)
    assert status is not None and status.needs_visa
    assert status.days_left == 208
    assert "208 days left" in auth.one_line(status)


def test_w3_passed_date_is_negative_and_warned(store: Store) -> None:
    auth.set_auth(store, "h1b", "2026-12-01")
    status = auth.get_auth(store, NOW)
    assert status is not None and status.days_left == -3
    assert any("passed" in line for line in auth.notes(status))


def test_w4_soon_date_warns(store: Store) -> None:
    auth.set_auth(store, "f1_stem_opt", "2027-01-15")
    status = auth.get_auth(store, NOW)
    assert status is not None
    assert any("plan the next step" in line for line in auth.notes(status))


def test_w5_citizen_needs_no_visa_and_no_end(store: Store) -> None:
    auth.set_auth(store, "citizen", None)
    status = auth.get_auth(store, NOW)
    assert status is not None and not status.needs_visa and status.days_left is None
    with pytest.raises(auth.AuthError, match="no end date"):
        auth.set_auth(store, "citizen", "2030-01-01")


def test_w6_bad_input_is_refused(store: Store) -> None:
    with pytest.raises(auth.AuthError, match="one of"):
        auth.set_auth(store, "tourist", None)
    with pytest.raises(auth.AuthError, match="2027-06-30"):
        auth.set_auth(store, "f1_opt", "next June")
    assert auth.get_auth(store, NOW) is None


def test_w7_setting_again_replaces_the_end_date(store: Store) -> None:
    auth.set_auth(store, "f1_opt", "2027-06-30")
    auth.set_auth(store, "citizen", None)
    status = auth.get_auth(store, NOW)
    assert status is not None and status.ends is None
