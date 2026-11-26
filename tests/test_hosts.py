"""Tests for the allowlist (lead-owned). Spec IDs H1-H10 in docs/SPEC.md."""

from __future__ import annotations

import pytest

from jobhunt.hosts import APPLY_HOSTS, READ_HOSTS, BlockedURL, check_url, is_allowed


@pytest.mark.parametrize(
    "url",
    [
        "https://boards-api.greenhouse.io/v1/boards/anthropic/jobs",
        "https://api.lever.co/v0/postings/palantir?mode=json",
        "https://API.LEVER.CO/v0/postings/x",  # host case does not matter
        "https://api.ashbyhq.com:443/posting-api/job-board/ramp",
    ],
)
def test_h1_allowed_read_urls(url: str) -> None:
    assert check_url(url, READ_HOSTS) == url


@pytest.mark.parametrize(
    ("url", "why"),
    [
        ("http://api.lever.co/v0/postings/x", "plain http"),
        ("ftp://api.lever.co/x", "other scheme"),
        ("//api.lever.co/x", "no scheme"),
        ("https://evil.api.lever.co/x", "subdomain of allowed host"),
        ("https://api.lever.co.evil.com/x", "allowed host as prefix"),
        ("https://api.lever.co./x", "trailing dot"),
        ("https://api.lever.co@evil.com/x", "userinfo trick"),
        ("https://user:pw@api.lever.co/x", "credentials in URL"),
        ("https://api.lever.co:8443/x", "non-443 port"),
        ("https://api.lever.co:abc/x", "bad port"),
        ("https://api.lever.co\\@evil.com/x", "backslash trick"),
        ("https://api.lever.co/x y", "space"),
        ("https://api.lever.co/x\n", "newline"),
        ("https://evil.com/#@api.lever.co", "fragment trick"),
        ("https://evil.com/?next=https://api.lever.co", "allowed host only in query"),
        ("", "empty"),
    ],
)
def test_h2_blocked_urls(url: str, why: str) -> None:
    with pytest.raises(BlockedURL):
        check_url(url, READ_HOSTS)


def test_h3_read_and_apply_lists_are_separate() -> None:
    assert not is_allowed("https://jobs.lever.co/palantir/123", READ_HOSTS)
    assert not is_allowed("https://api.lever.co/v0/postings/palantir", APPLY_HOSTS)
    assert READ_HOSTS.isdisjoint(APPLY_HOSTS)


def test_h4_no_aggregators_or_linkedin() -> None:
    for host in ("www.linkedin.com", "linkedin.com", "www.indeed.com", "data.usajobs.gov"):
        assert host not in READ_HOSTS | APPLY_HOSTS


def test_h5_non_string_is_blocked() -> None:
    with pytest.raises(BlockedURL):
        check_url(None, READ_HOSTS)  # type: ignore[arg-type]
