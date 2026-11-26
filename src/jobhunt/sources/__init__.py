"""One adapter per job-board platform. Spec section 5."""

from __future__ import annotations

from types import ModuleType
from typing import Any, Protocol

from jobhunt.models import Platform
from jobhunt.sources import ashby, greenhouse, lever


class JsonGetter(Protocol):
    """Anything that can GET a URL and return parsed JSON (net.SafeClient, or a test fake)."""

    def get_json(self, url: str, params: dict[str, str] | None = None) -> Any: ...


# The adapters import JsonGetter only under TYPE_CHECKING, so there is no import cycle.
ADAPTERS: dict[Platform, ModuleType] = {
    "greenhouse": greenhouse,
    "lever": lever,
    "ashby": ashby,
}
