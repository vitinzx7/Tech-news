"""The single outbound HTTP client every collector must use.

Collectors fetch URLs that operators configure and that remote servers can
redirect. That makes plain ``httpx.get`` -- or worse, handing a URL to a
parsing library that does its own I/O -- an SSRF primitive against the
container network, the loopback database and cloud metadata endpoints, plus an
unbounded read that a hostile server can turn into an OOM.

Everything here exists because of a concrete failure mode:

* **scheme allow-list** -- ``file://`` reads local files, ``gopher://`` reaches
  arbitrary TCP ports.
* **address pinning** (see :mod:`app.core.netguard`) -- checking that a *name*
  resolves to a public address and then letting the transport resolve it again
  is a DNS-rebinding hole: a low-TTL record answers public for the check and
  loopback for the connection. The validated address is what gets connected
  to; the original name is restored in the ``Host`` header and in the TLS SNI
  so certificate verification is unaffected.
* **per-hop revalidation** -- a public host may legitimately answer and then
  redirect inward.
* **credential stripping across origins** -- following redirects by hand means
  httpx's own ``Authorization``-dropping no longer runs, and the GitHub token
  would otherwise be handed to whatever host a redirect names.
* **uncompressed transfers** -- a 1 MB gzip stream expands to gigabytes inside
  the decoder before any byte counter can react, so compression is declined
  rather than policed.
* **a total deadline** -- a read timeout bounds the gap between reads, not the
  transfer. One byte every 14 seconds passes a 15-second read timeout forever.
* **no environment trust** -- an ambient ``HTTP_PROXY`` would make the proxy,
  not this process, resolve every destination, turning the address checks into
  decoration.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any, Self

import httpx

from app.core.config import Settings
from app.core.netguard import ALLOWED_SCHEMES, is_literal_address, is_public_address, resolve

logger = logging.getLogger(__name__)

#: Headers that must never survive a redirect to a different origin.
CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})
#: However long a server asks us to wait, never wait longer than this.
MAX_RETRY_AFTER = 300.0


class HttpError(Exception):
    """Base class for every failure this client reports."""


class TransientHttpError(HttpError):
    """Worth retrying: timeout, connection reset, 5xx."""


class PermanentHttpError(HttpError):
    """Not worth retrying: 4xx, a blocked URL, an unreadable payload."""


class RateLimitedError(TransientHttpError):
    """The remote asked us to slow down."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class BlockedUrlError(PermanentHttpError):
    """The URL points somewhere this service refuses to fetch from."""


class ResponseTooLargeError(PermanentHttpError):
    """The response exceeded the size budget and was abandoned mid-stream."""


class SafeHttpClient:
    """An ``httpx.AsyncClient`` with the guarantees above bolted on."""

    def __init__(
        self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._max_bytes = settings.http_max_response_bytes
        self._max_redirects = settings.http_max_redirects
        self._allow_private_hosts = settings.http_allow_private_hosts
        self._total_timeout = settings.http_total_timeout
        self._resolve_timeout = settings.http_connect_timeout
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=settings.http_connect_timeout,
                read=settings.http_read_timeout,
                write=settings.http_read_timeout,
                pool=settings.http_connect_timeout,
            ),
            # Redirects are followed by hand so each hop can be re-validated.
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=settings.http_max_connections,
                max_keepalive_connections=settings.http_max_connections,
            ),
            headers={
                "User-Agent": settings.http_user_agent,
                # Compression is declined on purpose; see the module docstring.
                "Accept-Encoding": "identity",
            },
            trust_env=False,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- public API ----------------------------------------------------

    async def get_bytes(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        """Fetch a URL, returning at most ``http_max_response_bytes`` of body.

        The whole exchange -- resolution, every redirect hop and the streamed
        read -- shares one wall-clock budget.
        """
        target = httpx.URL(url)
        if params:
            # copy_merge_params, not the `params=` argument: the latter
            # *replaces* any query string the URL already carries.
            target = target.copy_merge_params(params)
        try:
            async with asyncio.timeout(self._total_timeout):
                return await self._fetch(target, headers)
        except TimeoutError as exc:
            raise TransientHttpError(
                f"exceeded the {self._total_timeout}s budget for {target.host}"
            ) from exc

    async def get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Fetch and decode JSON. A malformed body is a permanent failure."""
        payload = await self.get_bytes(url, params=params, headers=headers)
        try:
            return json.loads(payload)
        except (ValueError, RecursionError) as exc:
            # RecursionError is what a deeply nested array produces; it is a
            # hostile payload, not a bug in this process.
            raise PermanentHttpError(f"response was not usable JSON: {type(exc).__name__}") from exc

    # -- internals -----------------------------------------------------

    async def _fetch(self, target: httpx.URL, headers: dict[str, str] | None) -> bytes:
        request_headers = dict(headers or {})
        redirects = 0

        while True:
            try:
                outcome = await self._one_hop(target, request_headers)
            except TransientHttpError as exc:
                if not redirects:
                    raise
                # Retrying a chain re-walks every hop, and each hop's
                # destination is chosen by the redirecting server: that turns
                # `attempts x hops` into a request amplifier aimed wherever it
                # likes. One walk per poll is enough.
                raise PermanentHttpError(
                    f"transient failure after {redirects} redirect(s), not retrying: {exc}"
                ) from exc

            if isinstance(outcome, bytes):
                return outcome

            redirects += 1
            if redirects > self._max_redirects:
                raise PermanentHttpError(f"more than {self._max_redirects} redirects")
            next_target = target.join(outcome)
            request_headers = _headers_for_next_hop(request_headers, target, next_target)
            # Any userinfo is dropped: httpx would turn it into a Basic auth
            # header aimed at a host the previous server chose.
            target = next_target.copy_with(userinfo=b"")

    async def _one_hop(self, target: httpx.URL, headers: dict[str, str]) -> bytes | str:
        """Fetch one hop: either the body, or the Location to follow next."""
        candidates = await self._connect_targets(target)
        response = await self._send_to_first_reachable(target, candidates, headers)
        try:
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    raise PermanentHttpError("redirect without a Location header")
                return location
            self._raise_for_status(response, target)
            return await self._read_capped(response, target)
        finally:
            await response.aclose()

    async def _connect_targets(self, url: httpx.URL) -> list[httpx.URL]:
        """Validate the URL and return the addresses that may be connected to.

        Every candidate has already passed the address filter, so connecting
        to any of them is safe -- and returning all of them rather than just
        the first preserves the fallback the OS would normally do. A host with
        an AAAA record on a machine with no IPv6 route would otherwise fail
        every time.
        """
        if url.scheme not in ALLOWED_SCHEMES:
            raise BlockedUrlError(f"refusing scheme {url.scheme!r}")
        host = url.host
        if not host:
            raise BlockedUrlError("refusing URL without a host")
        if self._allow_private_hosts:
            return [url]

        if is_literal_address(host):
            if not is_public_address(host):
                raise BlockedUrlError(f"refusing non-public host {host!r}")
            return [url]

        addresses = await self._resolve(host)
        # One private record among public ones is enough to refuse: that is
        # what a rebinding answer looks like.
        if not all(is_public_address(address) for address in addresses):
            raise BlockedUrlError(f"refusing non-public host {host!r}")
        # Pin the answer: whatever DNS says on a second lookup is irrelevant.
        return [url.copy_with(host=address) for address in addresses]

    async def _send_to_first_reachable(
        self, original: httpx.URL, candidates: list[httpx.URL], headers: dict[str, str]
    ) -> httpx.Response:
        last_error: TransientHttpError | None = None
        for candidate in candidates:
            try:
                return await self._send(original, candidate, headers)
            except TransientHttpError as exc:
                last_error = exc
        if last_error is None:
            raise TransientHttpError("no validated address was available")
        raise last_error

    async def _resolve(self, host: str) -> list[str]:
        try:
            async with asyncio.timeout(self._resolve_timeout):
                return await resolve(host)
        except TimeoutError as exc:
            raise TransientHttpError(f"DNS lookup for {host!r} timed out") from exc
        except OSError as exc:
            raise TransientHttpError(f"cannot resolve {host!r}") from exc

    async def _send(
        self, original: httpx.URL, connect_to: httpx.URL, headers: dict[str, str]
    ) -> httpx.Response:
        request = self._client.build_request("GET", connect_to, headers=headers)
        if connect_to.host != original.host:
            # Connecting to the pinned address, but presenting the real name
            # so virtual hosting and certificate verification still work.
            request.headers["Host"] = original.netloc.decode("ascii")
            request.extensions = dict(request.extensions) | {"sni_hostname": original.host}
        try:
            return await self._client.send(request, stream=True)
        except httpx.TimeoutException as exc:
            raise TransientHttpError(f"timeout fetching {original.host}") from exc
        except httpx.TransportError as exc:
            raise TransientHttpError(
                f"transport error fetching {original.host}: {type(exc).__name__}"
            ) from exc

    @staticmethod
    def _raise_for_status(response: httpx.Response, url: httpx.URL) -> None:
        status = response.status_code
        if status < 400:
            return
        retry_after = _retry_after(response.headers)
        if status == 429:
            raise RateLimitedError(f"{url.host} answered 429", retry_after)
        if status == 403:
            # GitHub answers an exhausted quota with 403. A 403 with no
            # rate-limit evidence is an authorization failure: retrying it
            # just hammers a service that already said no.
            if retry_after is not None or response.headers.get("x-ratelimit-remaining") == "0":
                raise RateLimitedError(f"{url.host} answered 403 with a quota hint", retry_after)
            raise PermanentHttpError(f"{url.host} answered 403")
        if status >= 500:
            raise TransientHttpError(f"{url.host} answered {status}")
        raise PermanentHttpError(f"{url.host} answered {status}")

    async def _read_capped(self, response: httpx.Response, url: httpx.URL) -> bytes:
        declared = response.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > self._max_bytes:
            raise ResponseTooLargeError(f"{url.host} declared {declared} bytes")

        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > self._max_bytes:
                # Abandon mid-stream: the point is never to hold the whole
                # body, so reading it fully and then rejecting is no defence.
                raise ResponseTooLargeError(f"{url.host} exceeded {self._max_bytes} bytes")
        return bytes(body)


def _headers_for_next_hop(
    headers: dict[str, str], current: httpx.URL, following: httpx.URL
) -> dict[str, str]:
    """Drop credentials when the origin changes."""
    same_origin = (current.scheme, current.host, current.port) == (
        following.scheme,
        following.host,
        following.port,
    )
    if same_origin:
        return headers
    return {key: value for key, value in headers.items() if key.lower() not in CREDENTIAL_HEADERS}


def _retry_after(headers: httpx.Headers) -> float | None:
    """Read a delay hint, from either the standard or GitHub's header."""
    raw = headers.get("retry-after")
    if raw:
        if raw.isdigit():
            return min(float(raw), MAX_RETRY_AFTER)
        try:
            # RFC 9110 also permits an HTTP-date, which some CDNs use.
            delay = parsedate_to_datetime(raw).timestamp() - time.time()
        except (TypeError, ValueError):
            delay = 0.0
        if delay > 0:
            return min(delay, MAX_RETRY_AFTER)
    reset = headers.get("x-ratelimit-reset")
    if reset and reset.isdigit():
        # An absolute epoch, unlike retry-after.
        return min(max(0.0, float(reset) - time.time()), MAX_RETRY_AFTER)
    return None
