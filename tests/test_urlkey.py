"""Tests for url_key. Spec IDs U1-U6 in docs/SPEC.md."""

from __future__ import annotations

import pytest

from jobhunt.urlkey import url_key

LEVER_ID = "9e0b1c2d-1111-4222-8333-444455556666"


def test_u1_lever_hosted_and_apply_url_match() -> None:
    hosted = f"https://jobs.lever.co/palantir/{LEVER_ID}"
    apply = f"https://jobs.lever.co/palantir/{LEVER_ID}/apply?lever-source=Site"
    assert url_key(hosted) == url_key(apply) == f"jobs.lever.co/palantir/{LEVER_ID}"


def test_u2_ashby_job_url_and_application_url_match() -> None:
    job = f"https://jobs.ashbyhq.com/ramp/{LEVER_ID}"
    apply = f"https://jobs.ashbyhq.com/ramp/{LEVER_ID}/application"
    assert url_key(job) == url_key(apply) == f"jobs.ashbyhq.com/ramp/{LEVER_ID}"


def test_u3_normalises_case_www_slash_tracking_and_fragment() -> None:
    assert url_key("https://WWW.Example.com/a/?utm_source=x&id=7#top") == "example.com/a?id=7"


def test_u4_query_dropped_for_apply_hosts() -> None:
    plain = "https://boards.greenhouse.io/x/jobs/1"
    assert url_key(plain + "?gh_src=abc") == url_key(plain) == "boards.greenhouse.io/x/jobs/1"


def test_u5_different_job_ids_differ() -> None:
    assert url_key("https://jobs.lever.co/acme/1") != url_key("https://jobs.lever.co/acme/2")
    assert url_key("https://example.com/jobs?id=1") != url_key("https://example.com/jobs?id=2")


def test_u6_apply_in_the_middle_of_a_path_is_not_cut() -> None:
    assert url_key("https://example.com/apply-now/5") == "example.com/apply-now/5"
    assert url_key("https://example.com/apply/5") == "example.com/apply/5"


def test_extra_scheme_does_not_matter() -> None:
    assert url_key("http://example.com/a") == url_key("https://example.com/a")


def test_extra_other_hosts_keep_non_tracking_params_sorted() -> None:
    key = url_key("https://example.com/j?z=1&ref=x&UTM_Medium=m&gclid=g&a=2&src=s&fbclid=f")
    assert key == "example.com/j?a=2&z=1"


def test_extra_only_one_trailing_apply_suffix_is_removed() -> None:
    assert url_key("https://example.com/job/apply/apply") == "example.com/job/apply"
    assert url_key("https://example.com/job/apply/") == "example.com/job"
    assert url_key("https://example.com/job/application/") == "example.com/job"


def test_extra_percent_encoding_in_path_is_left_alone() -> None:
    assert url_key("https://example.com/a%20b/c") == "example.com/a%20b/c"


def test_extra_query_with_only_tracking_params_has_no_question_mark() -> None:
    assert url_key("https://example.com/a?utm_source=x&gclid=1") == "example.com/a"


def test_extra_www_is_dropped_before_apply_host_lookup() -> None:
    assert url_key("https://www.jobs.lever.co/acme/1?x=1") == "jobs.lever.co/acme/1"


@pytest.mark.parametrize("url", ["https://example.com", "https://example.com/"])
def test_extra_bare_host(url: str) -> None:
    assert url_key(url) == "example.com"
