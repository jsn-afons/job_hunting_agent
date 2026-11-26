"""The only HTTP client in jobhunt: it cannot reach a host that is not on the allowlist.

Every URL is checked with hosts.check_url before it is requested, including the URL
built from `params` and every redirect hop. Redirects are followed by hand, proxy
environment variables are ignored, and response bodies are size-capped while streaming.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urljoin

import httpx

import jobhunt
from jobhunt.hosts import READ_HOSTS, check_url

logger = logging.getLogger(__name__)

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RETRY_STATUSES = frozenset({429, 503})
_DEFAULT_RETRY_WAIT = 5.0
_TIMEOUT_RETRY_WAIT = 2.0
_MAX_RETRY_WAIT = 30.0


class FetchError(Exception):
    """A request failed. Carries the URL and the HTTP status (None if there was none)."""

    def __init__(self, message: str, url: str, status: int | None = None) -> None:
        super().__init__(f"{message} ({url})")
        self.url = url
        self.status = status


class NotFound(FetchError):
    """HTTP 404."""


class _TimedOut(FetchError):
    """A timeout (connecting, sending or reading the body). Retried once, then raised as is."""


class SafeClient:
    """GET-JSON client restricted to an allowlist of hosts."""

    def __init__(
        self,
        allowed: frozenset[str] = READ_HOSTS,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 30.0,
        max_redirects: int = 5,
        max_bytes: int = 30_000_000,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._allowed = allowed
        self._max_redirects = max_redirects
        self._max_bytes = max_bytes
        self._sleep = sleep
        self._client = httpx.Client(
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            timeout=timeout,
            headers={"User-Agent": jobhunt.USER_AGENT, "Accept": "application/json"},
        )

    def __enter__(self) -> SafeClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying connection pool."""
        self._client.close()

    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any:
        """GET an allowed URL and return the parsed JSON body."""
        check_url(url, self._allowed)
        try:
            request = self._client.build_request("GET", url, params=params)
        except httpx.InvalidURL as exc:
            raise FetchError(f"invalid URL: {exc}", url) from exc
        current = check_url(str(request.url), self._allowed)  # final URL, params included

        redirects = 0
        retried = False
        while True:
            try:
                response = self._send(request, current)
                try:
                    status = response.status_code
                    if status in _REDIRECT_STATUSES:
                        current = self._next_url(response, current, redirects)
                        redirects += 1
                        request = self._client.build_request("GET", current)
                    elif status in _RETRY_STATUSES and not retried:
                        retried = True
                        wait = self._retry_wait(response)
                        logger.warning(
                            "HTTP %s from %s, retrying once in %.0fs", status, current, wait
                        )
                        self._sleep(wait)
                    elif 200 <= status < 300:
                        body = self._read_body(response, current)
                        break
                    else:
                        raise self._status_error(status, current)
                finally:
                    response.close()
            except _TimedOut:
                if retried:  # one retry per call, whatever caused it
                    raise
                retried = True
                logger.warning(
                    "timeout from %s, retrying once in %.0fs", current, _TIMEOUT_RETRY_WAIT
                )
                self._sleep(_TIMEOUT_RETRY_WAIT)

        try:
            return json.loads(body)
        except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError; never echo the body
            raise FetchError("response is not valid JSON", current, response.status_code) from exc

    def _send(self, request: httpx.Request, url: str) -> httpx.Response:
        """Send one request without following redirects or reading the body."""
        try:
            return self._client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise _TimedOut(f"request timed out: {type(exc).__name__}", url) from exc
        except httpx.TransportError as exc:
            raise FetchError(f"request failed: {type(exc).__name__}", url) from exc

    def _next_url(self, response: httpx.Response, current: str, redirects: int) -> str:
        """Resolve and check the Location header of a redirect, before it is requested."""
        location = response.headers.get("location")
        if not location:
            raise FetchError("redirect without a Location header", current, response.status_code)
        target = check_url(urljoin(current, location), self._allowed)
        if redirects >= self._max_redirects:
            raise FetchError(f"more than {self._max_redirects} redirects", current)
        logger.debug("redirect %s -> %s", current, target)
        return target

    def _retry_wait(self, response: httpx.Response) -> float:
        """Seconds to wait before the retry: Retry-After if numeric, else 5, capped at 30."""
        try:
            wait = float(response.headers.get("retry-after", ""))
        except ValueError:
            return _DEFAULT_RETRY_WAIT
        if not math.isfinite(wait):
            return _DEFAULT_RETRY_WAIT
        return min(max(wait, 0.0), _MAX_RETRY_WAIT)

    def _read_body(self, response: httpx.Response, url: str) -> bytes:
        """Read the body in chunks, refusing anything over max_bytes whatever the headers say."""
        try:
            declared = int(response.headers.get("content-length", ""))
        except ValueError:
            declared = None
        if declared is not None and declared > self._max_bytes:
            raise FetchError(f"response larger than {self._max_bytes} bytes", url)

        chunks: list[bytes] = []
        total = 0
        try:
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > self._max_bytes:
                    raise FetchError(f"response larger than {self._max_bytes} bytes", url)
                chunks.append(chunk)
        except httpx.TimeoutException as exc:
            raise _TimedOut(f"reading the response timed out: {type(exc).__name__}", url) from exc
        except (httpx.TransportError, httpx.DecodingError) as exc:
            raise FetchError(f"reading the response failed: {type(exc).__name__}", url) from exc
        return b"".join(chunks)

    @staticmethod
    def _status_error(status: int, url: str) -> FetchError:
        """Build the right exception for a non-success status."""
        if status == 404:
            return NotFound("not found (HTTP 404)", url, status)
        return FetchError(f"unexpected HTTP {status}", url, status)
