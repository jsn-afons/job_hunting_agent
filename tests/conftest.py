"""Shared test setup. Owned by the lead.

The autouse fixture below makes any real network connection fail during tests.
That is how we prove the code under test never phones home: if some code path
tried to reach a host (telemetry, an un-mocked API call), the test would crash.
Use httpx.MockTransport to fake HTTP responses instead.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


class NetworkUsedInTest(RuntimeError):
    pass


LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def _host_of(address: Any) -> str | None:
    if isinstance(address, tuple) and address:
        return str(address[0])
    return None


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Refuse every connection except to this machine (the practice-form server)."""
    real_create = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        if _host_of(address) in LOOPBACK:
            return real_create(address, *args, **kwargs)
        raise NetworkUsedInTest(f"tests must not use the real network ({address!r})")

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host in LOOPBACK:
            return real_getaddrinfo(host, *args, **kwargs)
        raise NetworkUsedInTest(f"tests must not use the real network ({host!r})")

    def connect(self: socket.socket, address: Any) -> Any:
        # Unix sockets (str/bytes paths) are local by definition.
        if isinstance(address, str | bytes) or _host_of(address) in LOOPBACK:
            return real_connect(self, address)
        raise NetworkUsedInTest(f"tests must not use the real network ({address!r})")

    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "browser: drives the installed Google Chrome against local practice forms"
    )


# Chrome is a separate process, so the socket blocker above can't see it. These flags make
# Chrome resolve every host name except localhost to "not found", so browser tests stay offline.
CHROME_OFFLINE_ARGS: tuple[str, ...] = (
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE localhost , EXCLUDE 127.0.0.1",
    "--disable-background-networking",
    "--disable-component-update",
    "--no-first-run",
)


def load_fixture(name: str) -> Any:
    """Load tests/fixtures/<name> as JSON. These are trimmed copies of real API responses."""
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def fixture_json():
    return load_fixture


@pytest.fixture(autouse=True)
def _short_verify_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """A practice page that never answers should not cost a test a full minute."""
    from jobhunt import browser

    monkeypatch.setattr(browser, "_VERIFY_WAIT_MS", 5_000)
    monkeypatch.setattr(browser, "_CODE_WAIT_MS", 5_000)
    monkeypatch.setattr(browser, "_SETTLE_MS", 300)
