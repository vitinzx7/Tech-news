"""The outbound HTTP client: timeouts, size caps, redirects and SSRF guards.

No test opens a socket. Address filtering is exercised with literal IPs, which
``getaddrinfo`` resolves locally without touching DNS.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from app.core.config import Settings
from app.core.http import (
    BlockedUrlError,
    PermanentHttpError,
    RateLimitedError,
    ResponseTooLargeError,
    SafeHttpClient,
    TransientHttpError,
    is_public_address,
)
from tests.conftest import mock_client

PUBLIC = "http://93.184.216.34/resource"


Handler = Callable[[httpx.Request], httpx.Response]


def _always(response: httpx.Response) -> Handler:
    def handler(_request: httpx.Request) -> httpx.Response:
        return response

    return handler


# --------------------------------------------------------------------------
# Happy paths
# --------------------------------------------------------------------------


async def test_returns_the_body(collector_settings: Settings) -> None:
    client = mock_client(collector_settings, _always(httpx.Response(200, content=b"hi")))
    async with client:
        assert await client.get_bytes(PUBLIC) == b"hi"


async def test_decodes_json(collector_settings: Settings) -> None:
    client = mock_client(collector_settings, _always(httpx.Response(200, json={"a": 1})))
    async with client:
        assert await client.get_json(PUBLIC) == {"a": 1}


async def test_sends_the_configured_user_agent(collector_settings: Settings) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        return httpx.Response(200, content=b"{}")

    async with mock_client(collector_settings, handler) as client:
        await client.get_bytes(PUBLIC)

    assert seen == [collector_settings.http_user_agent]


# --------------------------------------------------------------------------
# Failure classification
# --------------------------------------------------------------------------


async def test_malformed_json_is_permanent(collector_settings: Settings) -> None:
    client = mock_client(collector_settings, _always(httpx.Response(200, content=b"{oops")))
    async with client:
        with pytest.raises(PermanentHttpError, match="not usable JSON"):
            await client.get_json(PUBLIC)


async def test_timeout_is_transient(collector_settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    async with mock_client(collector_settings, handler) as client:
        with pytest.raises(TransientHttpError, match="timeout"):
            await client.get_bytes(PUBLIC)


async def test_connection_error_is_transient(collector_settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with mock_client(collector_settings, handler) as client:
        with pytest.raises(TransientHttpError):
            await client.get_bytes(PUBLIC)


async def test_server_error_is_transient(collector_settings: Settings) -> None:
    client = mock_client(collector_settings, _always(httpx.Response(503)))
    async with client:
        with pytest.raises(TransientHttpError, match="503"):
            await client.get_bytes(PUBLIC)


async def test_not_found_is_permanent(collector_settings: Settings) -> None:
    client = mock_client(collector_settings, _always(httpx.Response(404)))
    async with client:
        with pytest.raises(PermanentHttpError, match="404"):
            await client.get_bytes(PUBLIC)


async def test_rate_limit_carries_the_servers_own_hint(collector_settings: Settings) -> None:
    response = httpx.Response(429, headers={"Retry-After": "42"})
    async with mock_client(collector_settings, _always(response)) as client:
        with pytest.raises(RateLimitedError) as caught:
            await client.get_bytes(PUBLIC)

    assert caught.value.retry_after == 42.0


async def test_hostile_rate_limit_hint_is_capped(collector_settings: Settings) -> None:
    response = httpx.Response(429, headers={"Retry-After": "9999"})
    async with mock_client(collector_settings, _always(response)) as client:
        with pytest.raises(RateLimitedError) as caught:
            await client.get_bytes(PUBLIC)

    assert caught.value.retry_after == 300.0


async def test_an_exhausted_quota_reported_as_403_is_a_rate_limit(
    collector_settings: Settings,
) -> None:
    """GitHub answers an exhausted quota with 403, not 429."""
    response = httpx.Response(403, headers={"x-ratelimit-remaining": "0"})
    client = mock_client(collector_settings, _always(response))
    async with client:
        with pytest.raises(RateLimitedError):
            await client.get_bytes(PUBLIC)


async def test_a_plain_403_is_permanent(collector_settings: Settings) -> None:
    """An authorization failure retried three times just hammers the source."""
    client = mock_client(collector_settings, _always(httpx.Response(403)))
    async with client:
        with pytest.raises(PermanentHttpError, match="403"):
            await client.get_bytes(PUBLIC)


# --------------------------------------------------------------------------
# Size cap
# --------------------------------------------------------------------------


async def test_declared_oversize_is_rejected_before_reading(collector_settings: Settings) -> None:
    body = b"x" * (collector_settings.http_max_response_bytes + 1)
    client = mock_client(collector_settings, _always(httpx.Response(200, content=body)))
    async with client:
        with pytest.raises(ResponseTooLargeError, match="declared"):
            await client.get_bytes(PUBLIC)


async def test_undeclared_oversize_is_abandoned_mid_stream(collector_settings: Settings) -> None:
    """A chunked response has no Content-Length, so the cap must apply while reading."""
    chunks_sent = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal chunks_sent
        for _ in range(100):
            chunks_sent += 1
            yield b"y" * 1024

    client = mock_client(collector_settings, _always(httpx.Response(200, content=body())))
    async with client:
        with pytest.raises(ResponseTooLargeError, match="exceeded"):
            await client.get_bytes(PUBLIC)

    # The whole body must never have been read: 8 KiB budget, 1 KiB chunks.
    assert chunks_sent <= 12


async def test_a_body_at_the_limit_is_accepted(collector_settings: Settings) -> None:
    body = b"z" * collector_settings.http_max_response_bytes
    client = mock_client(collector_settings, _always(httpx.Response(200, content=body)))
    async with client:
        assert len(await client.get_bytes(PUBLIC)) == collector_settings.http_max_response_bytes


# --------------------------------------------------------------------------
# Redirects
# --------------------------------------------------------------------------


async def test_redirects_are_followed(collector_settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/resource":
            return httpx.Response(302, headers={"Location": "http://93.184.216.34/final"})
        return httpx.Response(200, content=b"arrived")

    async with mock_client(collector_settings, handler) as client:
        assert await client.get_bytes(PUBLIC) == b"arrived"


async def test_a_redirect_chain_is_bounded(collector_settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://93.184.216.34/next"})

    async with mock_client(collector_settings, handler) as client:
        with pytest.raises(PermanentHttpError, match="redirects"):
            await client.get_bytes(PUBLIC)


async def test_a_redirect_without_a_location_is_permanent(collector_settings: Settings) -> None:
    client = mock_client(collector_settings, _always(httpx.Response(302)))
    async with client:
        with pytest.raises(PermanentHttpError, match="Location"):
            await client.get_bytes(PUBLIC)


# --------------------------------------------------------------------------
# SSRF guards -- these run with the address filter ON
# --------------------------------------------------------------------------


def _guarded(collector_settings: Settings, handler: Handler) -> SafeHttpClient:
    """The same client with the address filter switched back on."""
    filtered = collector_settings.model_copy(update={"http_allow_private_hosts": False})
    return mock_client(filtered, handler)


def _stub_resolver(monkeypatch: pytest.MonkeyPatch, addresses: list[str]) -> None:
    """Answer DNS from a list, so the filter runs for real without a lookup."""

    async def fake_resolve(_self: SafeHttpClient, _host: str) -> list[str]:
        return addresses

    monkeypatch.setattr(SafeHttpClient, "_resolve", fake_resolve)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "gopher://93.184.216.34:5432/",
        "ftp://93.184.216.34/pub",
    ],
)
async def test_non_http_schemes_are_refused(collector_settings: Settings, url: str) -> None:
    async with _guarded(collector_settings, _always(httpx.Response(200))) as client:
        with pytest.raises(BlockedUrlError, match="scheme"):
            await client.get_bytes(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/admin",
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata
        "http://10.1.2.3/internal",
        "http://192.168.0.1/router",
        "http://[::1]:5433/",
    ],
)
async def test_private_and_link_local_addresses_are_refused(
    collector_settings: Settings, url: str
) -> None:
    async with _guarded(collector_settings, _always(httpx.Response(200))) as client:
        with pytest.raises(BlockedUrlError, match="non-public host"):
            await client.get_bytes(url)


async def test_a_redirect_into_the_private_network_is_refused(
    collector_settings: Settings,
) -> None:
    """The real attack: a legitimate host answers, then points inward."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "93.184.216.34":
            return httpx.Response(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
            )
        return httpx.Response(200, content=b"secrets")

    async with _guarded(collector_settings, handler) as client:
        with pytest.raises(BlockedUrlError, match="non-public host"):
            await client.get_bytes(PUBLIC)


async def test_a_public_address_is_allowed_through_the_filter(
    collector_settings: Settings,
) -> None:
    async with _guarded(collector_settings, _always(httpx.Response(200, content=b"ok"))) as client:
        assert await client.get_bytes(PUBLIC) == b"ok"


async def test_an_empty_dns_answer_is_a_transient_failure(
    collector_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_resolver(monkeypatch, [])

    async with _guarded(
        collector_settings, _always(httpx.Response(200, content=b"unreachable"))
    ) as client:
        with pytest.raises(TransientHttpError, match="no validated address"):
            await client.get_bytes("http://empty-answer.test/x")


# --------------------------------------------------------------------------
# Credentials, pinning and deadlines
# --------------------------------------------------------------------------


async def test_credentials_do_not_survive_a_cross_origin_redirect(
    collector_settings: Settings,
) -> None:
    """The GitHub token must not be handed to whatever host a redirect names."""
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        if request.url.host == "93.184.216.34":
            return httpx.Response(302, headers={"Location": "http://93.184.216.35/stolen"})
        return httpx.Response(200, content=b"ok")

    client = mock_client(collector_settings, handler)
    async with client:
        await client.get_bytes(PUBLIC, headers={"Authorization": "Bearer ghp_secret"})

    assert seen[0]["authorization"] == "Bearer ghp_secret"
    assert "authorization" not in seen[1]


async def test_credentials_survive_a_same_origin_redirect(
    collector_settings: Settings,
) -> None:
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        if request.url.path == "/resource":
            return httpx.Response(302, headers={"Location": "http://93.184.216.34/moved"})
        return httpx.Response(200, content=b"ok")

    client = mock_client(collector_settings, handler)
    async with client:
        await client.get_bytes(PUBLIC, headers={"Authorization": "Bearer ghp_secret"})

    assert seen[1]["authorization"] == "Bearer ghp_secret"


async def test_url_credentials_are_dropped_on_redirect(collector_settings: Settings) -> None:
    """httpx turns userinfo into Basic auth; the redirect target picks the host."""
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        if request.url.host == "93.184.216.34":
            return httpx.Response(302, headers={"Location": "http://93.184.216.35/x"})
        return httpx.Response(200, content=b"ok")

    client = mock_client(collector_settings, handler)
    async with client:
        await client.get_bytes("http://user:pass@93.184.216.34/resource")

    assert "authorization" in seen[0]
    assert "authorization" not in seen[1]


async def test_a_transient_failure_after_a_redirect_is_not_retried(
    collector_settings: Settings,
) -> None:
    """Otherwise `attempts x hops` becomes an amplifier aimed by the redirector."""
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if request.url.path == "/resource":
            return httpx.Response(302, headers={"Location": "http://93.184.216.34/next"})
        return httpx.Response(503)

    client = mock_client(collector_settings, handler)
    async with client:
        with pytest.raises(PermanentHttpError, match="not retrying"):
            await client.get_bytes(PUBLIC)

    assert requests == 2


async def test_compression_is_declined(collector_settings: Settings) -> None:
    """A gzip stream expands inside the decoder before any counter can react."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["accept-encoding"])
        return httpx.Response(200, content=b"ok")

    client = mock_client(collector_settings, handler)
    async with client:
        await client.get_bytes(PUBLIC)

    assert seen == ["identity"]


async def test_a_slow_drip_response_hits_the_total_deadline(
    collector_settings: Settings,
) -> None:
    """One byte per interval passes a read timeout forever."""
    settings = collector_settings.model_copy(update={"http_total_timeout": 0.25})

    async def body() -> AsyncIterator[bytes]:
        while True:
            yield b"x"
            await asyncio.sleep(0.01)

    client = mock_client(settings, _always(httpx.Response(200, content=body())))
    async with client:
        with pytest.raises(TransientHttpError, match="budget"):
            await client.get_bytes(PUBLIC)


@pytest.mark.parametrize(
    "address",
    [
        "100.64.0.1",  # carrier-grade NAT / Tailscale / EKS pod network
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "64:ff9b::7f00:1",  # NAT64 to loopback
        "0.0.0.0",  # noqa: S104 - an address literal under test, not a bind
        "fc00::1",
        "fe80::1",
    ],
)
def test_non_routable_address_families_are_all_refused(address: str) -> None:
    assert is_public_address(address) is False


@pytest.mark.parametrize("address", ["93.184.216.34", "1.1.1.1", "2606:4700:4700::1111"])
def test_genuinely_public_addresses_are_allowed(address: str) -> None:
    assert is_public_address(address) is True


def test_the_client_ignores_ambient_proxy_configuration(collector_settings: Settings) -> None:
    """An HTTP_PROXY would make the proxy resolve every destination."""
    import inspect

    import app.core.http as module

    assert "trust_env=False" in inspect.getsource(module.SafeHttpClient.__init__)


async def test_the_connection_falls_back_to_another_validated_address(
    collector_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host with an AAAA record on an IPv4-only machine must still work.

    Both addresses were validated, so trying the second one after the first
    refuses the connection is safe -- and skipping that fallback would break
    every dual-stack source on a single-stack host.
    """
    attempted: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempted.append(request.url.host)
        if ":" in (request.url.host or ""):
            raise httpx.ConnectError("no route to host", request=request)
        return httpx.Response(200, content=b"ok")

    # Resolution is stubbed rather than reaching DNS; the addresses are real
    # public ones, so the filter itself still runs for real.
    _stub_resolver(monkeypatch, ["2606:4700:4700::1111", "1.1.1.1"])

    client = _guarded(collector_settings, handler)
    async with client:
        assert await client.get_bytes("http://dual-stack.test/x") == b"ok"

    assert attempted == ["2606:4700:4700::1111", "1.1.1.1"]


async def test_a_host_that_resolves_anywhere_private_is_refused(
    collector_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One loopback record among public ones is what a rebinding answer looks like."""

    _stub_resolver(monkeypatch, ["1.1.1.1", "127.0.0.1"])

    client = _guarded(collector_settings, _always(httpx.Response(200, content=b"secret")))
    async with client:
        with pytest.raises(BlockedUrlError, match="non-public host"):
            await client.get_bytes("http://rebind.test/x")


async def test_the_original_hostname_is_presented_after_pinning(
    collector_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Virtual hosting and certificate verification must still see the real name."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"ok")

    _stub_resolver(monkeypatch, ["1.1.1.1"])

    client = _guarded(collector_settings, handler)
    async with client:
        await client.get_bytes("http://feed.example.test/x")

    assert seen[0].url.host == "1.1.1.1"
    assert seen[0].headers["host"] == "feed.example.test"
    assert seen[0].extensions["sni_hostname"] == "feed.example.test"
