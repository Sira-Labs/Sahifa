"""The health probe without the database (spec 052, ADR-0021): what counts as healthy and when
the probe is off because the public `/healthz` sits behind the basic-auth gate."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from sahifa.services import uptime
from sahifa.services.uptime import probe
from sahifa.settings import Settings

URL = "https://sahifa.example.org/healthz"
Handler = Callable[[httpx.Request], httpx.Response]


def _transport(handler: Handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


async def test_the_ok_answer_is_the_only_healthy_one() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"status": "ok", "database": "ok"})

    ok, detail = await probe("https://sahifa.example.org/", transport=_transport(handler))
    assert (ok, detail) == (True, "ok")
    assert seen == [URL]


@pytest.mark.parametrize(
    ("status", "kwargs", "detail"),
    [
        (200, {"json": {"status": "ok", "database": "unavailable"}}, "healthz reported status degraded"),
        (
            200,
            {"json": {"status": "degraded", "database": "ok", "detail": "scan worker down"}},
            "healthz reported status scan worker down",
        ),
        (200, {"json": ["ok"]}, "healthz reported status not a JSON object"),
        (200, {"text": "ok"}, "healthz did not answer JSON"),
        (503, {"json": {"status": "degraded"}}, "healthz answered HTTP 503"),
        (401, {"text": "Unauthorized"}, "healthz answered HTTP 401"),
    ],
)
async def test_everything_but_ok_is_a_failure(status: int, kwargs: dict[str, Any], detail: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, **kwargs)

    ok, got = await probe("https://sahifa.example.org", transport=_transport(handler))
    assert (ok, got) == (False, detail)


async def test_a_redirect_is_not_followed() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path == "/healthz":
            return httpx.Response(302, headers={"location": "https://elsewhere.example.org/healthz"})
        return httpx.Response(200, json={"status": "ok", "database": "ok"})

    ok, detail = await probe("https://sahifa.example.org", transport=_transport(handler))
    assert (ok, detail) == (False, "healthz answered HTTP 302")
    assert calls == [URL]


@pytest.mark.parametrize("error", [httpx.ConnectTimeout, httpx.ConnectError])
async def test_an_unreachable_healthz_is_a_failure(error: type[httpx.HTTPError]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("no route to the host")

    ok, detail = await probe("https://sahifa.example.org", transport=_transport(handler))
    assert (ok, detail) == (False, f"healthz unreachable: {error.__name__}")


def test_a_basic_auth_gate_turns_the_probe_off() -> None:
    base: dict[str, Any] = {
        "ops_webhook": "https://hooks.example.org/ops",
        "public_url": "https://sahifa.example.org",
    }
    assert uptime.configured(Settings(**base)) is True
    assert uptime.gated(Settings(**base)) is False
    # The gate hides /healthz behind basic auth (spec 021): an unauthenticated probe gets 401.
    assert uptime.gated(Settings(**base, access_gate="basic-auth-at-proxy")) is True
    assert uptime.configured(Settings(**base, access_gate="basic-auth-at-proxy")) is False
    assert uptime.configured(Settings(**base, auth_mode="proxy")) is False
    assert uptime.configured(Settings(ops_webhook="https://hooks.example.org/ops")) is False
