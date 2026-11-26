"""One de-duplication key per posting URL, so two links to the same job compare equal."""

from __future__ import annotations

from urllib.parse import unquote_plus, urlsplit

from jobhunt.hosts import APPLY_HOSTS

_TRACKING_PARAMS = frozenset(
    {"gclid", "fbclid", "ref", "source", "src", "gh_src", "lever-source", "lever-origin"}
)
_SUFFIXES = ("/application", "/apply")


def _is_tracking(name: str) -> bool:
    """True for query parameter names that only record where a visitor came from."""
    name = unquote_plus(name).lower()
    return name.startswith("utm_") or name in _TRACKING_PARAMS


def _clean_query(query: str) -> str:
    """Drop tracking parameters and sort the rest. Pieces are kept as written (no re-encoding)."""
    pieces = [p for p in query.split("&") if p and not _is_tracking(p.split("=", 1)[0])]
    return "&".join(sorted(pieces))


def url_key(url: str) -> str:
    """Return host + path [+ "?" + query] for a posting URL (no scheme, no fragment)."""
    parts = urlsplit(url.strip())
    host = parts.hostname or ""  # urlsplit lowercases this
    host = host.removeprefix("www.")
    if parts.port not in (None, 80, 443):  # a different port is a different server
        host = f"{host}:{parts.port}"

    path = parts.path.rstrip("/")
    for suffix in _SUFFIXES:
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break

    query = "" if host in APPLY_HOSTS else _clean_query(parts.query)
    return f"{host}{path}?{query}" if query else f"{host}{path}"
