"""Option matching: how a saved answer is compared with the choices a page offers."""

from __future__ import annotations

from jobhunt.browser import _fold, _pick_option


def test_m1_curly_and_straight_apostrophes_match() -> None:
    assert _fold("Bachelor’s Degree") == _fold("bachelor's degree")


def test_m2_long_dashes_match_hyphens() -> None:
    assert _fold("Full–time") == _fold("full-time")


def test_m3_exact_match_beats_prefix_match() -> None:
    assert _pick_option(["Yes, with conditions", "Yes"], "yes") == 1


def test_m4_unique_prefix_is_accepted() -> None:
    options = ["High School", "Bachelor’s Degree or Equivalent", "Master’s Degree"]
    assert _pick_option(options, "Bachelor's degree") == 1


def test_m5_unique_contains_is_accepted_when_nothing_starts_with_it() -> None:
    assert _pick_option(["Appian Careers Website", "Facebook Ad"], "careers website") == 0


def test_m6_ambiguous_values_pick_nothing() -> None:
    assert _pick_option(["Facebook", "Facebook/Instagram Ad"], "face") is None
    assert _pick_option(["Google Ad", "Bing Ad"], "ad") is None


def test_m7_no_match_and_empty_value() -> None:
    assert _pick_option(["Yes", "No"], "maybe") is None
    assert _pick_option(["Yes", "No"], "") is None


def test_m8_shorter_queries_drop_trailing_comma_parts() -> None:
    from jobhunt.browser import _shorter_queries

    assert _shorter_queries("Springfield, IL, USA") == [
        "Springfield, IL, USA",
        "Springfield, IL",
        "Springfield",
    ]
    assert _shorter_queries("Yes") == ["Yes"]
    assert _shorter_queries("A, B") == ["A, B"]  # "A" is too short to be a useful search
