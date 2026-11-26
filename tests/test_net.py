"""Tests for SafeClient. Spec IDs N1-N12 in docs/SPEC.md."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import httpx
import pytest

from jobhunt import USER_AGENT
from jobhunt.hosts import BlockedURL
from jobhunt.net import FetchError, NotFound, SafeClient

BASE = "https://api.lever.co/v0/postings/acme"
OK = {"ok": True}

Responder = Callable[[httpx.Request], httpx.Response]


class Harness:
    """A SafeClient on a MockTransport that records every URL the transport receives."""

    def __init__(self, responder: Responder, **kwargs: object) -> None:
        self.urls: list[str] = []
        self.sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.urls.append(str(request.url))
            return responder(request)

        kwargs.setdefault("sleep", self.sleeps.append)
        self.client = SafeClient(transport=httpx.MockTransport(handler), **kwargs)  # type: ignore[arg-type]

    @property
    def hosts(self) -> list[str]:
        return [httpx.URL(u).host for u in self.urls]


def redirect(location: str, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers={"location": location})


def script(*responses: httpx.Response) -> Responder:
    """Answer requests with the given responses in order."""
    queue = list(responses)
    return lambda request: queue.pop(0)


class TrackedStream(httpx.SyncByteStream):
    """A body stream that remembers whether it was closed."""

    def __init__(self, data: bytes = b"") -> None:
        self.data = data
        self.closed = False

    def __iter__(self) -> Iterator[bytes]:
        yield self.data

    def close(self) -> None:
        self.closed = True


def test_n1_get_json_returns_data_and_sends_our_user_agent() -> None:
    seen: list[httpx.Request] = []

    def responder(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"jobs": [1, 2]})

    h = Harness(responder)
    assert h.client.get_json(BASE) == {"jobs": [1, 2]}
    assert seen[0].headers["user-agent"] == USER_AGENT
    assert seen[0].headers["accept"] == "application/json"


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example.com/x",
        "http://api.lever.co/v0/postings/acme",
        "https://api.lever.co@evil.com/x",
        "https://jobs.lever.co/acme/1",  # an apply host is not a read host
    ],
)
def test_n2_blocked_url_raises_and_nothing_is_requested(url: str) -> None:
    h = Harness(lambda r: httpx.Response(200, json=OK))
    with pytest.raises(BlockedURL):
        h.client.get_json(url)
    assert h.urls == []


def test_n3_redirect_to_allowed_host_is_followed() -> None:
    h = Harness(
        script(redirect("https://api.eu.lever.co/v0/postings/acme"), httpx.Response(200, json=OK))
    )
    assert h.client.get_json(BASE) == OK
    assert h.hosts == ["api.lever.co", "api.eu.lever.co"]


def test_n3_redirect_to_blocked_host_raises_and_is_never_requested() -> None:
    h = Harness(script(redirect("https://evil.example.com/steal"), httpx.Response(200, json=OK)))
    with pytest.raises(BlockedURL):
        h.client.get_json(BASE)
    assert h.hosts == ["api.lever.co"]


def test_n4_relative_location_resolves_against_current_host() -> None:
    h = Harness(script(redirect("/v0/postings/x"), httpx.Response(200, json=OK)))
    assert h.client.get_json(BASE) == OK
    assert h.urls == [BASE, "https://api.lever.co/v0/postings/x"]


def test_n5_redirect_to_http_of_same_host_is_blocked() -> None:
    h = Harness(script(redirect("http://api.lever.co/v0/postings/x"), httpx.Response(200, json=OK)))
    with pytest.raises(BlockedURL):
        h.client.get_json(BASE)
    assert h.urls == [BASE]


def test_n6_six_redirects_in_a_row_raise_fetch_error() -> None:
    h = Harness(lambda r: redirect("/next"), max_redirects=5)
    with pytest.raises(FetchError, match="redirects"):
        h.client.get_json(BASE)
    assert len(h.urls) == 6  # the first request plus five followed hops


def test_n6_exactly_five_redirects_are_allowed() -> None:
    responses = [redirect("/next") for _ in range(5)] + [httpx.Response(200, json=OK)]
    h = Harness(script(*responses), max_redirects=5)
    assert h.client.get_json(BASE) == OK


def test_n7_404_raises_not_found() -> None:
    h = Harness(lambda r: httpx.Response(404, text="nope"))
    with pytest.raises(NotFound) as info:
        h.client.get_json(BASE)
    assert info.value.status == 404
    assert info.value.url == BASE


def test_n7_400_raises_fetch_error_with_status() -> None:
    h = Harness(lambda r: httpx.Response(400, text="bad"))
    with pytest.raises(FetchError) as info:
        h.client.get_json(BASE)
    assert not isinstance(info.value, NotFound)
    assert info.value.status == 400


def test_n8_429_then_200_sleeps_once_with_retry_after() -> None:
    h = Harness(
        script(httpx.Response(429, headers={"retry-after": "7"}), httpx.Response(200, json=OK))
    )
    assert h.client.get_json(BASE) == OK
    assert h.sleeps == [7.0]
    assert len(h.urls) == 2


def test_n8_429_twice_raises_fetch_error_after_one_retry() -> None:
    h = Harness(lambda r: httpx.Response(429, headers={"retry-after": "1"}))
    with pytest.raises(FetchError) as info:
        h.client.get_json(BASE)
    assert info.value.status == 429
    assert h.sleeps == [1.0]
    assert len(h.urls) == 2


@pytest.mark.parametrize(
    ("status", "headers", "expected_wait"),
    [
        (429, {"retry-after": "999"}, 30.0),  # capped
        (429, {}, 5.0),  # no header
        (503, {"retry-after": "soon"}, 5.0),  # not a number
        (503, {"retry-after": "nan"}, 5.0),
        (503, {"retry-after": "-4"}, 0.0),
        (503, {"retry-after": "2.5"}, 2.5),
    ],
)
def test_n8_retry_after_rules(status: int, headers: dict[str, str], expected_wait: float) -> None:
    h = Harness(script(httpx.Response(status, headers=headers), httpx.Response(200, json=OK)))
    assert h.client.get_json(BASE) == OK
    assert h.sleeps == [expected_wait]


def test_n9_500_raises_fetch_error() -> None:
    h = Harness(lambda r: httpx.Response(500, text="boom"))
    with pytest.raises(FetchError) as info:
        h.client.get_json(BASE)
    assert info.value.status == 500
    assert h.sleeps == []  # 500 is not retried


def test_n9_transport_error_raises_fetch_error() -> None:
    def responder(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    h = Harness(responder)
    with pytest.raises(FetchError) as info:
        h.client.get_json(BASE)
    assert info.value.status is None


def test_n10_body_over_max_bytes_with_content_length() -> None:
    h = Harness(lambda r: httpx.Response(200, content=b"x" * 101), max_bytes=100)
    with pytest.raises(FetchError, match="larger"):
        h.client.get_json(BASE)


def test_n10_body_over_max_bytes_without_content_length_stops_reading_early() -> None:
    produced: list[int] = []

    def chunks() -> Iterator[bytes]:
        for i in range(1000):
            produced.append(i)
            yield b"x" * 10

    def responder(request: httpx.Request) -> httpx.Response:
        response = httpx.Response(200, content=chunks())
        assert "content-length" not in response.headers
        return response

    h = Harness(responder, max_bytes=100)
    with pytest.raises(FetchError, match="larger"):
        h.client.get_json(BASE)
    assert len(produced) < 20  # gave up after about 100 bytes, did not read all 10,000


def test_n10_lying_content_length_does_not_fool_the_cap() -> None:
    h = Harness(
        lambda r: httpx.Response(200, headers={"content-length": "5"}, content=b"x" * 500),
        max_bytes=100,
    )
    with pytest.raises(FetchError, match="larger"):
        h.client.get_json(BASE)


def test_n11_invalid_json_raises_fetch_error_without_echoing_the_body() -> None:
    h = Harness(lambda r: httpx.Response(200, text="SECRET-BODY is not json"))
    with pytest.raises(FetchError) as info:
        h.client.get_json(BASE)
    assert "SECRET-BODY" not in str(info.value)
    assert BASE in str(info.value)


def test_n12_proxy_environment_variables_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "https_proxy",
        "http_proxy",
        "all_proxy",
    ):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    h = Harness(lambda r: httpx.Response(200, json=OK))
    assert h.client.get_json(BASE) == OK
    assert h.urls == [BASE]
    assert h.client._client.trust_env is False


def test_n12_no_proxy_mounts_are_built_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MockTransport alone cannot prove this (httpx skips proxies when a transport is given),
    so build a client with the real default transport and look for proxy mounts."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    assert httpx.Client(trust_env=True)._mounts  # control: httpx WOULD pick the proxy up
    with SafeClient() as client:
        assert client._client._mounts == {}
        assert client._client.trust_env is False


def test_extra_params_are_added_to_the_requested_url() -> None:
    h = Harness(lambda r: httpx.Response(200, json=OK))
    h.client.get_json(BASE, params={"mode": "json", "skip": "10"})
    assert h.urls == [BASE + "?mode=json&skip=10"]


def test_extra_blocked_base_url_with_params_is_not_requested() -> None:
    h = Harness(lambda r: httpx.Response(200, json=OK))
    with pytest.raises(BlockedURL):
        h.client.get_json("https://evil.example.com/x", params={"a": "b"})
    assert h.urls == []


@pytest.mark.parametrize(
    "location",
    [
        "//evil.example.com/x",  # protocol-relative
        "https://api.lever.co@evil.example.com/x",  # userinfo trick
        "https://api.lever.co.evil.example.com/x",  # allowed host as prefix
        "https://api.lever.co:8443/x",  # wrong port
        "https://api.lever.co/x y",  # whitespace
    ],
)
def test_extra_tricky_locations_are_blocked(location: str) -> None:
    h = Harness(script(redirect(location), httpx.Response(200, json=OK)))
    with pytest.raises(BlockedURL):
        h.client.get_json(BASE)
    assert h.urls == [BASE]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_extra_every_redirect_status_is_followed(status: int) -> None:
    h = Harness(script(redirect("/v0/postings/x", status), httpx.Response(200, json=OK)))
    assert h.client.get_json(BASE) == OK
    assert len(h.urls) == 2


def test_extra_redirect_without_location_raises_fetch_error() -> None:
    h = Harness(lambda r: httpx.Response(302))
    with pytest.raises(FetchError, match="Location"):
        h.client.get_json(BASE)


def test_extra_non_redirect_3xx_raises_fetch_error() -> None:
    h = Harness(lambda r: httpx.Response(304))
    with pytest.raises(FetchError) as info:
        h.client.get_json(BASE)
    assert info.value.status == 304


def test_extra_only_one_retry_even_across_redirects() -> None:
    responses = [
        httpx.Response(503),
        redirect("/next"),
        httpx.Response(503),
        httpx.Response(200, json=OK),
    ]
    h = Harness(script(*responses))
    with pytest.raises(FetchError) as info:
        h.client.get_json(BASE)
    assert info.value.status == 503
    assert len(h.sleeps) == 1


def test_extra_content_length_equal_to_limit_is_accepted() -> None:
    body = b'{"a": 1}'
    h = Harness(lambda r: httpx.Response(200, content=body), max_bytes=len(body))
    assert h.client.get_json(BASE) == {"a": 1}


def test_extra_responses_are_closed_on_error_and_blocked_redirect() -> None:
    not_found = TrackedStream(b"nope")
    to_evil = TrackedStream()
    responses = [
        httpx.Response(404, stream=not_found),
        httpx.Response(302, headers={"location": "https://evil.example.com/"}, stream=to_evil),
    ]
    h = Harness(script(*responses))
    with pytest.raises(NotFound):
        h.client.get_json(BASE)
    with pytest.raises(BlockedURL):
        h.client.get_json(BASE)
    assert not_found.closed
    assert to_evil.closed


def test_extra_context_manager_closes_the_client() -> None:
    with SafeClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=OK))
    ) as client:
        assert client.get_json(BASE) == OK
    assert client._client.is_closed


def timeout_then(*responses: httpx.Response) -> Responder:
    """Time out on the first request, then answer with the given responses in order."""
    queue = list(responses)
    state = {"first": True}

    def responder(request: httpx.Request) -> httpx.Response:
        if state["first"]:
            state["first"] = False
            raise httpx.ReadTimeout("slow")
        return queue.pop(0)

    return responder


def test_n13_timeout_then_200_succeeds_with_one_sleep_of_2_seconds() -> None:
    h = Harness(timeout_then(httpx.Response(200, json=OK)))
    assert h.client.get_json(BASE) == OK
    assert h.sleeps == [2.0]
    assert len(h.urls) == 2


def test_n13_two_timeouts_raise_fetch_error_after_one_retry() -> None:
    def responder(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow")

    h = Harness(responder)
    with pytest.raises(FetchError) as info:
        h.client.get_json(BASE)
    assert info.value.status is None
    assert h.sleeps == [2.0]
    assert len(h.urls) == 2


def test_n13_retry_budget_is_shared_between_timeout_and_503() -> None:
    # 503 uses the budget, so a timeout afterwards is not retried
    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503)
        raise httpx.ReadTimeout("slow")

    h = Harness(responder)
    with pytest.raises(FetchError):
        h.client.get_json(BASE)
    assert h.sleeps == [5.0]
    assert calls["n"] == 2


def test_n13_timeout_while_reading_the_body_is_retried_too() -> None:
    class Stalls(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            raise httpx.ReadTimeout("stalled mid-body")
            yield b""  # pragma: no cover

    h = Harness(script(httpx.Response(200, stream=Stalls()), httpx.Response(200, json=OK)))
    assert h.client.get_json(BASE) == OK
    assert h.sleeps == [2.0]


def test_n13_default_timeout_is_30_seconds() -> None:
    with SafeClient() as client:
        assert client._client.timeout.read == 30.0
