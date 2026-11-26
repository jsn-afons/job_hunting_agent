"""Lead-owned guard tests: the source code itself must not reach unknown hosts.

The network blocker in conftest.py catches calls at runtime, but only on code paths
the tests run. These tests scan every source file, so an untested code path that
points at a new host still fails the build.
"""

from __future__ import annotations

import re
from pathlib import Path

from jobhunt.hosts import APPLY_HOSTS, READ_HOSTS

SRC = Path(__file__).parent.parent / "src" / "jobhunt"
URL_RE = re.compile(r"""https?://([A-Za-z0-9.\-]+)""")
TELEMETRY = (
    "posthog",
    "sentry",
    "segment",
    "mixpanel",
    "amplitude",
    "datadog",
    "rollbar",
    "bugsnag",
    "telemetry",  # also catches opentelemetry
    "analytics",
)


def _py_files() -> list[Path]:
    files = sorted(SRC.rglob("*.py"))
    assert files, "no source files found"
    return files


# Hosts that appear in code only as identifiers and are never contacted. Each entry needs a
# reason, and the file that may use it, so the exemption can't quietly spread.
NOT_FETCHED = {
    # Word's XML namespace name, used to read .docx resumes. It is a label, not a link.
    "schemas.openxmlformats.org": {"profile.py"},
}


def test_t1_every_url_in_code_is_allowlisted() -> None:
    offenders = []
    for path in _py_files():
        for host in URL_RE.findall(path.read_text()):
            if path.name in NOT_FETCHED.get(host.lower(), set()):
                continue
            if host.lower() not in READ_HOSTS | APPLY_HOSTS:
                offenders.append(f"{path.relative_to(SRC)}: {host}")
    assert not offenders, "URLs to hosts outside the allowlist:\n" + "\n".join(offenders)


def test_t2_no_telemetry_libraries() -> None:
    # Import lines only: words like "segment" are normal in code ("path segment").
    imports = re.compile(r"^\s*(?:import|from)\s+([A-Za-z0-9_.]+)", re.M)
    offenders = []
    for path in _py_files():
        for module in imports.findall(path.read_text()):
            if any(word in module.lower() for word in TELEMETRY):
                offenders.append(f"{path.relative_to(SRC)}: {module}")
    assert not offenders, "telemetry-like imports found:\n" + "\n".join(offenders)


def test_t3_only_net_py_imports_an_http_library() -> None:
    pattern = re.compile(
        r"^\s*(import|from)\s+(httpx|requests|urllib\.request|http\.client|aiohttp)\b", re.M
    )
    offenders = [
        str(p.relative_to(SRC))
        for p in _py_files()
        if p.name != "net.py" and pattern.search(p.read_text())
    ]
    assert not offenders, "only net.py may import an HTTP library: " + ", ".join(offenders)


def test_t4_only_browser_py_imports_playwright() -> None:
    pattern = re.compile(r"^\s*(import|from)\s+playwright\b", re.M)
    offenders = [
        str(p.relative_to(SRC))
        for p in _py_files()
        if p.name != "browser.py" and pattern.search(p.read_text())
    ]
    assert not offenders, "only browser.py may import playwright: " + ", ".join(offenders)


def test_t5_nothing_outside_gate_calls_click_submit() -> None:
    offenders = [
        str(p.relative_to(SRC))
        for p in _py_files()
        if p.name not in ("gate.py", "browser.py") and "_click_submit" in p.read_text()
    ]
    assert not offenders, "only gate.py may call _click_submit: " + ", ".join(offenders)
