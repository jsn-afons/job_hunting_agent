"""The allowlist: the only hosts jobhunt may ever contact or store as a link.

Owned by the lead. This is the single place that decides "is this URL trusted?".
Every other module must call check_url / is_allowed; never re-implement the check.

Rules (each one has a test in tests/test_hosts.py):
- HTTPS only.
- The host must match an entry exactly. No subdomain or suffix matching:
  "evil.api.lever.co" and "api.lever.co.evil.com" are both refused.
- No username/password in the URL ("https://api.lever.co@evil.com" tricks).
- No port except 443.
- No whitespace, control characters or backslashes anywhere in the URL.
"""

from __future__ import annotations

from urllib.parse import urlsplit

# Hosts we read job data from (JSON APIs).
READ_HOSTS: frozenset[str] = frozenset(
    {
        "boards-api.greenhouse.io",
        "api.lever.co",
        "api.eu.lever.co",
        "api.ashbyhq.com",
    }
)

# Hosts where postings and application forms live.
APPLY_HOSTS: frozenset[str] = frozenset(
    {
        "boards.greenhouse.io",
        "job-boards.greenhouse.io",
        "jobs.lever.co",
        "jobs.eu.lever.co",
        "jobs.ashbyhq.com",
    }
)


class BlockedURL(ValueError):
    """Raised when a URL is not on the allowlist. The message says why."""


def check_url(url: str, allowed: frozenset[str]) -> str:
    """Return the URL unchanged if it is allowed, else raise BlockedURL."""
    if not isinstance(url, str) or not url:
        raise BlockedURL("empty or non-string URL")
    if any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in url):
        raise BlockedURL(f"URL contains whitespace, control characters or backslashes: {url!r}")

    parts = urlsplit(url)
    if parts.scheme != "https":
        raise BlockedURL(f"only https is allowed, got {parts.scheme or 'no scheme'!r}: {url}")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise BlockedURL(f"URLs with a username or password are refused: {url}")
    try:
        port = parts.port
    except ValueError as exc:  # e.g. a port that is not a number
        raise BlockedURL(f"invalid port: {url}") from exc
    if port not in (None, 443):
        raise BlockedURL(f"only port 443 is allowed: {url}")

    host = parts.hostname  # urlsplit lowercases this
    if host is None or host not in allowed:
        raise BlockedURL(f"host {host!r} is not on the allowlist: {url}")
    return url


def is_allowed(url: str, allowed: frozenset[str]) -> bool:
    """True if check_url would accept the URL."""
    try:
        check_url(url, allowed)
    except BlockedURL:
        return False
    return True
