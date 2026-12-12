"""Controlled HTTP service for manifest-declared sources.

The adapter intentionally has no network implementation.  A host supplies a
small transport callable, which makes the policy boundary testable without
making a test fake look like a successful production connection.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import math
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from time import monotonic
from types import MappingProxyType
from typing import Protocol
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlsplit

from ..core.contracts.validation_boundary import validate_contract
from ..core.public_errors import public_boundary
from ..services.runtime_effect_gate import (
    check_current_effect,
    current_effect_guard,
    run_effect,
)
from ..yomihime_game_link_sdk.declarations import SourceDeclaration
from ..yomihime_game_link_sdk.errors import SourceHttpError
from ..yomihime_game_link_sdk.services import HttpRequest, HttpResponse, SourceHttp
from .sync_diagnostics import emit as diagnostic
from .sync_diagnostics import measure_stage


def _retry_after_seconds(response: HttpResponse) -> int | None:
    raw = next(
        (
            value
            for key, value in response.headers.items()
            if key.lower() == "retry-after"
        ),
        None,
    )
    if not isinstance(raw, str) or len(raw) > 128:
        return None
    raw = raw.strip()
    try:
        if raw.isascii() and raw.isdigit():
            seconds = int(raw)
        else:
            instant = parsedate_to_datetime(raw)
            if instant.tzinfo is None:
                return None
            seconds = max(
                0,
                math.ceil(
                    (instant.astimezone(UTC) - datetime.now(UTC)).total_seconds()
                ),
            )
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if 0 <= seconds <= 86400 else None


def _redact_response_body(
    body: bytes,
    secrets: tuple[str, ...],
    *,
    json_response: bool = False,
    exact: bool = False,
) -> bytes:
    """Redact decoded JSON strings as well as literal non-JSON echoes.

    JSON permits multiple spellings of the same string (including mixed
    unicode escapes). Matching only serialized bytes cannot enforce the
    credential boundary seen by a module calling json.loads.
    """

    def checked_object(pairs):
        result = {}
        for key, value in pairs:
            # Check decoded keys before a dict can discard an earlier value.
            if key in result:
                raise SourceHttpError("invalid_response")
            result[key] = value
        return result

    def redact(value):
        if isinstance(value, str):
            for secret in secrets:
                if exact and secret in value:
                    raise SourceHttpError("invalid_response")
                value = value.replace(secret, "[redacted]")
            return value
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                safe_key = redact(key)
                if safe_key in result:
                    raise SourceHttpError("invalid_response")
                result[safe_key] = redact(item)
            return result
        # Keep literal numeric/null/bool echoes from bypassing the previous
        # raw-byte protection merely because JSON assigned them a scalar type.
        literal = json.dumps(value, allow_nan=False)
        if any(secret in literal for secret in secrets):
            if exact:
                raise SourceHttpError("invalid_response")
            return "[redacted]"
        return value

    try:
        parsed = json.loads(body, object_pairs_hook=checked_object)
    except (json.JSONDecodeError, UnicodeError):
        if json_response or body.lstrip().startswith(
            (b"{", b"[", b'"', b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")
        ):
            raise SourceHttpError("invalid_response") from None
    except (ValueError, RecursionError, OverflowError):
        # A decoder limit must not turn valid but expensive JSON into a raw
        # byte bypass that a different module decoder could still consume.
        raise SourceHttpError("invalid_response") from None
    else:
        try:
            canonical = json.dumps(
                redact(parsed),
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            return body if exact else canonical
        except (ValueError, RecursionError, OverflowError):
            raise SourceHttpError("invalid_response") from None
    for secret in secrets:
        if exact and secret.encode("utf-8") in body:
            raise SourceHttpError("invalid_response")
        body = body.replace(secret.encode("utf-8"), b"[redacted]")
        escaped = json.dumps(secret, ensure_ascii=True)[1:-1].encode("ascii")
        body = body.replace(escaped, b"[redacted]")
    return body


class HttpTransport(Protocol):
    """The only execution port used by :class:`SourceHttpService`.

    A transport receives a fully policy-checked ``TransportRequest`` and must
    return a public ``HttpResponse``.  It must not follow redirects itself;
    the service applies the declaration's redirect policy one hop at a time.
    """

    async def request(self, request: "TransportRequest") -> HttpResponse: ...

    async def request_credential_exchange(
        self, request: "CredentialExchangeRequest"
    ) -> HttpResponse: ...


@dataclass(frozen=True, slots=True)
class TransportRequest:
    """Network-neutral request data passed to an injected transport."""

    source_id: str
    host: str
    url: str
    path: str
    method: str
    query: tuple[tuple[str, str], ...]
    body: bytes | None = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)
    credential_ref: str | None
    timeout_seconds: float
    max_response_bytes: int = 4_194_304
    module_id: str | None = None
    _credential_proof: object | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))

    def __repr__(self) -> str:
        return (
            "TransportRequest("
            f"module_id={self.module_id!r}, source_id={self.source_id!r}, "
            f"host={self.host!r}, path={self.path!r}, "
            f"method={self.method!r}, credentialed={self.credential_ref is not None}, "
            f"body_bytes={len(self.body) if self.body is not None else 0})"
        )


@dataclass(frozen=True, slots=True, repr=False)
class CredentialLease:
    """Core-only short-lived authorization; never returned through the SDK."""

    authorization: str = field(repr=False)
    generation: int
    secret_token: str = field(repr=False)
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    body_fields: tuple[tuple[str, str | bool], ...] = field(default=(), repr=False)
    kind: str = "resource"
    redactions: tuple[str, ...] = field(default=(), repr=False)
    exact_body: bool = False
    project_response: Callable[[HttpResponse], HttpResponse] | None = field(
        default=None, repr=False
    )

    completed: Callable[[HttpResponse], None] | None = field(default=None, repr=False)
    private_query: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def __repr__(self) -> str:
        return f"CredentialLease(generation={self.generation})"


@dataclass(frozen=True, slots=True, repr=False)
class CredentialExchangeRequest:
    """Internal, proof-bearing request for the fixed OAuth token endpoint."""

    module_id: str
    source_id: str
    credential_ref: str
    host: str
    path: str
    body: bytes = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)
    timeout_seconds: float
    max_response_bytes: int
    _proof: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))

    def __repr__(self) -> str:
        return "CredentialExchangeRequest(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False)
class _AuthenticatedRequestProof:
    """Per-request capability bound to one transport and exact request fields."""

    channel: object = field(repr=False, compare=False)
    kind: str
    module_id: str
    source_id: str
    credential_ref: str
    host: str
    path: str
    method: str
    query: tuple[tuple[str, str], ...]
    body_digest: bytes = field(repr=False)
    headers_digest: bytes = field(repr=False)
    authorization_digest: bytes = field(repr=False)
    timeout_seconds: float
    max_response_bytes: int
    before_send: Callable[[], Awaitable[None]] | None = field(
        default=None, repr=False, compare=False
    )

    def __repr__(self) -> str:
        return f"_AuthenticatedRequestProof(kind={self.kind!r})"

    def matches_resource(
        self, channel: object, request: TransportRequest, authorization: str
    ) -> bool:
        return (
            self.channel is channel
            and self.kind in {"resource", "static"}
            and self.module_id == request.module_id
            and self.source_id == request.source_id
            and self.credential_ref == request.credential_ref
            and self.host == request.host
            and self.path == request.path
            and self.method == request.method
            and self.query == request.query
            and self.body_digest == _body_digest(request.body)
            and self.headers_digest == _headers_digest(request.headers)
            and self.authorization_digest == _text_digest(authorization)
            and self.timeout_seconds == request.timeout_seconds
            and self.max_response_bytes == request.max_response_bytes
        )

    def matches_exchange(
        self, channel: object, request: CredentialExchangeRequest
    ) -> bool:
        authorization = request.headers.get("Authorization")
        return (
            self.channel is channel
            and self.kind == "oauth"
            and self.module_id == request.module_id
            and self.source_id == request.source_id
            and self.credential_ref == request.credential_ref
            and self.host == request.host
            and self.path == request.path
            and self.method == "POST"
            and self.query == ()
            and self.body_digest == _body_digest(request.body)
            and self.headers_digest == _headers_digest(request.headers)
            and type(authorization) is str
            and self.authorization_digest == _text_digest(authorization)
            and self.timeout_seconds == request.timeout_seconds
            and self.max_response_bytes == request.max_response_bytes
        )


def _body_digest(body: bytes | None) -> bytes:
    if body is None:
        return hashlib.sha256(b"\x00").digest()
    return hashlib.sha256(b"\x01" + body).digest()


def _text_digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _headers_digest(headers: Mapping[str, str]) -> bytes:
    digest = hashlib.sha256()
    pairs = []
    for key, value in headers.items():
        if type(key) is not str or type(value) is not str:
            raise ValueError("HTTP headers must be text")
        pairs.append((key.lower().encode("ascii"), value.encode("utf-8")))
    for key, value in sorted(pairs):
        digest.update(len(key).to_bytes(4, "big"))
        digest.update(key)
        digest.update(len(value).to_bytes(4, "big"))
        digest.update(value)
    return digest.digest()


def _make_authenticated_request_proof(
    channel: object,
    *,
    kind: str,
    module_id: str,
    source_id: str,
    credential_ref: str,
    host: str,
    path: str,
    method: str,
    query: tuple[tuple[str, str], ...],
    body: bytes | None,
    headers: Mapping[str, str],
    authorization: str,
    timeout_seconds: float,
    max_response_bytes: int,
    before_send=None,
) -> _AuthenticatedRequestProof:
    if channel is None:
        raise SourceHttpError("credentials_unavailable") from None
    return _AuthenticatedRequestProof(
        channel,
        kind,
        module_id,
        source_id,
        credential_ref,
        host,
        path,
        method,
        query,
        _body_digest(body),
        _headers_digest(headers),
        _text_digest(authorization),
        timeout_seconds,
        max_response_bytes,
        before_send,
    )


def _create_credential_exchange_request(
    channel: object,
    module_id: str,
    source_id: str,
    credential_ref: str,
    host: str,
    path: str,
    client_id: str,
    client_secret: str,
    scope: str | None,
    timeout_seconds: float,
) -> CredentialExchangeRequest:
    """Build the only supported internal Basic-auth request shape."""

    try:
        declaration = validate_contract(SourceDeclaration("oauth_token", host))
        if (
            type(module_id) is not str
            or not module_id.strip()
            or type(source_id) is not str
            or not source_id.strip()
            or type(credential_ref) is not str
            or not credential_ref.startswith("credential_")
        ):
            raise ValueError
        if (
            type(client_id) is not str
            or not client_id
            or len(client_id) > 512
            or type(client_secret) is not str
            or not client_secret
            or len(client_secret) > 512
            or any(ord(char) < 32 or 0x7F <= ord(char) <= 0x9F for char in client_id)
            or any(
                ord(char) < 32 or 0x7F <= ord(char) <= 0x9F for char in client_secret
            )
            or isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds <= 0
        ):
            raise ValueError
        body_fields = {"grant_type": "client_credentials"}
        if scope is not None:
            if (
                type(scope) is not str
                or not scope
                or len(scope) > 512
                or any(ord(char) < 32 or 0x7F <= ord(char) <= 0x9F for char in scope)
            ):
                raise ValueError
            body_fields["scope"] = scope
        body = urlencode(body_fields).encode("ascii")
        # RFC 6749 requires form-encoding the client id and secret before HTTP
        # Basic authentication. Neither value is included in the request repr.
        encoded_id = quote_plus(client_id, safe="~")
        encoded_secret = quote_plus(client_secret, safe="~")
        basic = base64.b64encode(
            f"{encoded_id}:{encoded_secret}".encode("utf-8")
        ).decode("ascii")
        validate_contract(HttpRequest("oauth_token", path, "POST", body=body))
        headers = {
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        }
        proof = _make_authenticated_request_proof(
            channel,
            kind="oauth",
            module_id=module_id,
            source_id=source_id,
            credential_ref=credential_ref,
            host=declaration.host,
            path=path,
            method="POST",
            query=(),
            body=body,
            headers=headers,
            authorization=headers["Authorization"],
            timeout_seconds=float(timeout_seconds),
            max_response_bytes=64 * 1024,
        )
        return CredentialExchangeRequest(
            module_id,
            source_id,
            credential_ref,
            declaration.host,
            path,
            body,
            headers,
            float(timeout_seconds),
            64 * 1024,
            proof,
        )
    except Exception:
        raise SourceHttpError("request_rejected") from None


@dataclass(slots=True)
class _SourceState:
    declaration: SourceDeclaration
    semaphore: asyncio.Semaphore
    request_times: deque[float]
    quota_lock: asyncio.Lock


TransportCallable = Callable[[TransportRequest], Awaitable[HttpResponse]]


class SourceCredentialAuthorizer(Protocol):
    async def authorize(
        self,
        module_id: str,
        declaration: SourceDeclaration,
        request: HttpRequest,
        deadline: float,
    ) -> CredentialLease: ...

    async def invalidate(
        self,
        module_id: str,
        declaration: SourceDeclaration,
        lease: CredentialLease,
    ) -> None: ...


class SourceHttpService(SourceHttp):
    """Apply source declarations before handing a request to a transport.

    ``transport`` may expose ``request(TransportRequest)``, ``fetch`` with the
    same signature, or be an async callable.  It is intentionally injected so
    this class never opens a production socket by itself.
    """

    def __init__(
        self,
        declarations: Sequence[SourceDeclaration] | Mapping[str, SourceDeclaration],
        transport: HttpTransport | TransportCallable,
        *,
        max_concurrency: int = 16,
        max_source_concurrency: int = 4,
        max_body_bytes: int = 1_048_576,
        max_response_bytes: int = 4_194_304,
        max_path_length: int = 2_048,
        max_query_items: int = 32,
        max_query_value_length: int = 512,
        clock: Callable[[], float] = monotonic,
        module_id: str | None = None,
        credential_service: SourceCredentialAuthorizer | None = None,
        player_policies=None,
        request_budget=None,
        budget_config=None,
    ) -> None:
        validate_contract(declarations)
        if isinstance(declarations, Mapping):
            if any(type(key) is not str for key in declarations):
                raise TypeError("HTTP declaration keys must be built-in strings")
            values = tuple(declarations.values())
            if any(
                key != value.source_id
                for key, value in declarations.items()
                if isinstance(value, SourceDeclaration)
            ):
                raise ValueError("HTTP declaration keys must match source_id")
        else:
            values = tuple(declarations)
        if any(not isinstance(item, SourceDeclaration) for item in values):
            raise TypeError("HTTP declarations must contain SourceDeclaration values")
        if len({item.source_id for item in values}) != len(values):
            raise ValueError("HTTP source declarations must be unique")
        if not callable(clock):
            raise TypeError("HTTP clock must be callable")
        if module_id is not None and (
            type(module_id) is not str or not module_id.strip()
        ):
            raise ValueError("HTTP module ID must be non-empty text")
        if credential_service is not None and module_id is None:
            raise ValueError("credential HTTP requires a trusted module ID")
        for name, value in (
            ("max_concurrency", max_concurrency),
            ("max_source_concurrency", max_source_concurrency),
            ("max_body_bytes", max_body_bytes),
            ("max_response_bytes", max_response_bytes),
            ("max_path_length", max_path_length),
            ("max_query_items", max_query_items),
            ("max_query_value_length", max_query_value_length),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if not any(
            callable(getattr(transport, name, None)) for name in ("request", "fetch")
        ) and not callable(transport):
            raise TypeError(
                "HTTP transport must provide request, fetch, or be callable"
            )

        self._transport = transport
        self._clock = clock
        self._module_id = module_id
        self._credential_service = credential_service
        self._player_policies = dict(player_policies or {})
        self._request_budget = request_budget
        self._budget_config = budget_config
        self._credential_channel = getattr(transport, "_credential_channel", None)
        self._max_body_bytes = max_body_bytes
        self._max_response_bytes = max_response_bytes
        self._max_path_length = max_path_length
        self._max_query_items = max_query_items
        self._max_query_value_length = max_query_value_length
        self._global_semaphore = asyncio.Semaphore(max_concurrency)
        self._sources = {
            declaration.source_id: _SourceState(
                declaration,
                asyncio.Semaphore(max_source_concurrency),
                deque(),
                asyncio.Lock(),
            )
            for declaration in values
        }

    async def close_credentials(self) -> None:
        """Clear this HTTP binding's token cache without closing shared transport."""

        service = self._credential_service
        close = getattr(service, "close", None)
        if callable(close):
            await close()

    async def _hourly_limit(self, declaration):
        limit = declaration.requests_per_hour
        if (
            declaration.request_budget_config is not None
            and self._budget_config is not None
        ):
            snapshot = await self._budget_config.current()
            value = snapshot.values.get(declaration.request_budget_config)
            if value is not None and value != "":
                if type(value) is not int or not 1 <= value <= 1000000:
                    raise SourceHttpError("request_rejected")
                limit = value
        return limit

    async def budget(self, source_id):
        from ..yomihime_game_link_sdk import HttpBudgetStatus

        if type(source_id) is not str or source_id not in self._sources:
            raise SourceHttpError("source_not_declared")
        declaration = self._sources[source_id].declaration
        limit = await self._hourly_limit(declaration)
        if self._request_budget is None:
            return HttpBudgetStatus(source_id, limit, 0, limit)
        return await self._request_budget.status(declaration, limit)

    @public_boundary("service")
    async def fetch(
        self,
        request: HttpRequest,
        *,
        _check_authority: Callable[[], Awaitable[None]] | None = None,
        _authorization_request: bool = False,
        _player=None,
    ) -> HttpResponse:
        """Fetch one request after enforcing the declared source policy."""

        checked = self._validate_request(request)
        source = self._sources.get(checked.source_id)
        if source is None:
            raise SourceHttpError("source_not_declared") from None
        if source.declaration.authorization_only and _authorization_request is not True:
            raise SourceHttpError("request_rejected") from None
        if _player is not None and checked.source_id not in self._player_policies:
            raise SourceHttpError("request_rejected")
        self._validate_limits(checked)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(source.declaration.timeout_seconds)

        # Acquire in a fixed order.  Each wait shares the request deadline;
        # cancellation while waiting releases only resources already held and
        # does not consume a quota reservation.
        global_acquired = False
        source_acquired = False

        try:
            diagnostic(
                "http_queue", budget_ms=int(source.declaration.timeout_seconds * 1000)
            )
            await self._wait_for_deadline(self._global_semaphore.acquire(), deadline)
            global_acquired = True
            await self._wait_for_deadline(source.semaphore.acquire(), deadline)
            source_acquired = True
            await self._check_authority(_check_authority, deadline)
            diagnostic("http_quota")
            player_policy = self._player_policies.get(checked.source_id)
            before_send = None
            if player_policy is None:
                lease = await self._credential_lease(
                    source.declaration, checked, deadline
                )
            else:
                if _player is None or _check_authority is None:
                    raise SourceHttpError("credentials_unavailable")
                lease, still_granted, player_query = await self._wait_for_deadline(
                    _player(player_policy, checked), deadline
                )
                # The module's bounded logical arguments were already verified.
                # A private lease supplies the whole wire query at send time.
                # Explicitly clear the logical query even when the projection
                # contains no public fields.
                if player_query or lease.private_query:
                    if checked.method == "POST":
                        checked = self._validate_request(
                            replace(
                                checked,
                                body=player_query
                                if type(player_query) is bytes
                                else urlencode(player_query).encode("ascii"),
                            )
                        )
                    else:
                        checked = self._validate_request(
                            replace(checked, query=player_query)
                        )
                    self._validate_limits(checked)

                async def before_send():
                    try:
                        await _check_authority()
                        await still_granted()
                    except Exception:
                        raise SourceHttpError("request_rejected") from None

            await self._check_authority(_check_authority, deadline)
            result = await self._perform_resource_request(
                source.declaration, checked, lease, deadline, before_send=before_send
            )
            response = self._validate_response(result)
            await self._check_authority(_check_authority, deadline)
            diagnostic(
                "http_response",
                source=checked.source_id,
                http_status=response.status_code,
            )
            self._ensure_remaining(deadline)
            if before_send is not None:
                await self._check_authority(before_send, deadline)
            if (
                response.status_code == 401
                and lease is not None
                and before_send is None
            ):
                await self._invalidate_credential(source.declaration, lease, deadline)
                if checked.method == "GET":
                    refreshed = await self._credential_lease(
                        source.declaration, checked, deadline
                    )
                    await self._check_authority(_check_authority, deadline)
                    response = self._validate_response(
                        await self._perform_resource_request(
                            source.declaration, checked, refreshed, deadline
                        )
                    )
                    if response.status_code == 401:
                        await self._invalidate_credential(
                            source.declaration, refreshed, deadline
                        )
                    self._ensure_remaining(deadline)
                    await self._check_authority(_check_authority, deadline)
            visited = {(checked.path, checked.query)}
            redirect_count = 0
            while 300 <= response.status_code <= 399:
                redirected = self._redirect_request(
                    source.declaration, checked, response, redirect_count, visited
                )
                await self._check_authority(_check_authority, deadline)
                await self._check_authority(_check_authority, deadline)
                response = await self._perform_resource_request(
                    source.declaration, redirected, None, deadline
                )
                await self._check_authority(_check_authority, deadline)
                checked = redirected
                redirect_count += 1
                visited.add((checked.path, checked.query))
            if 400 <= response.status_code <= 499:
                status = (
                    await self.budget(source.declaration.source_id)
                    if response.status_code == 429 and self._request_budget is not None
                    else None
                )
                raise SourceHttpError(
                    "upstream_error",
                    status_code=response.status_code,
                    retry_after_seconds=_retry_after_seconds(response)
                    if response.status_code == 429
                    else None,
                    next_available_at=status.next_available_at
                    if status is not None
                    else None,
                ) from None
            if 500 <= response.status_code <= 599:
                raise SourceHttpError(
                    "upstream_error",
                    status_code=response.status_code,
                    retry_after_seconds=_retry_after_seconds(response)
                    if response.status_code == 503
                    else None,
                ) from None
            diagnostic(
                "http_end",
                source=checked.source_id,
                code="ok",
                http_status=response.status_code,
            )
            # The service owns this provenance. Never trust a transport's URL,
            # and never expose a query that could contain upstream secrets.
            response = self._validate_response(
                HttpResponse(
                    response.status_code,
                    response.headers,
                    response.body,
                    f"https://{source.declaration.host}{checked.path}",
                )
            )
            if lease and lease.completed:
                lease.completed(response)
            return response
        except asyncio.CancelledError:
            diagnostic("http_end", source=checked.source_id, code="cancelled")
            raise
        except SourceHttpError as exc:
            diagnostic(
                "http_end",
                source=checked.source_id,
                code=exc.code,
                http_status=exc.status_code,
            )
            raise
        except Exception:
            diagnostic("http_end", source=checked.source_id, code="error")
            raise
        finally:
            if source_acquired:
                # A quota entry is deliberately retained after failure or
                # cancellation.  It represents an attempted upstream request
                # and cannot be returned to another caller's quota.
                source.semaphore.release()
            if global_acquired:
                self._global_semaphore.release()

    async def _check_authority(
        self, check: Callable[[], Awaitable[None]] | None, deadline: float
    ) -> None:
        if check is not None:
            await self._wait_for_deadline(check(), deadline)
        self._ensure_remaining(deadline)

    def _redirect_request(
        self,
        declaration: SourceDeclaration,
        current: HttpRequest,
        response: HttpResponse,
        count: int,
        visited: set[tuple[str, tuple[tuple[str, str], ...]]],
    ) -> HttpRequest:
        try:
            if (
                declaration.credential_ref is not None
                or current.method != "GET"
                or response.status_code not in {301, 302, 303, 307, 308}
                or count >= declaration.max_redirects
            ):
                raise ValueError
            locations = [
                value
                for key, value in response.headers.items()
                if key.lower() == "location"
            ]
            if len(locations) != 1:
                raise ValueError
            location = locations[0]
            if (
                not location
                or len(location) > 8192
                or "#" in location
                or "\\" in location
                or location.startswith("//")
                or any(
                    char.isspace() or ord(char) < 32 or 127 <= ord(char) <= 159
                    for char in location
                )
            ):
                raise ValueError
            raw = urlsplit(location)
            # Check before urljoin normalizes away traversal segments.
            if "%" in raw.path or any(
                part in {".", ".."} for part in raw.path.split("/")
            ):
                raise ValueError
            base = f"https://{declaration.host}{current.path}"
            if current.query:
                base += "?" + urlencode(current.query)
            target = urlsplit(urljoin(base, location))
            if (
                target.scheme != "https"
                or target.netloc not in {declaration.host, declaration.host + ":443"}
                or target.username is not None
                or target.password is not None
                or target.port not in (None, 443)
                or target.fragment
            ):
                raise ValueError
            path = target.path or "/"
            if not any(
                path == prefix
                or path.startswith(prefix if prefix.endswith("/") else prefix + "/")
                for prefix in declaration.redirect_path_prefixes
            ):
                raise ValueError
            redirected = self._validate_request(
                HttpRequest(
                    declaration.source_id,
                    path,
                    "GET",
                    tuple(parse_qsl(target.query, keep_blank_values=True)),
                    headers=current.headers,
                )
            )
            self._validate_limits(redirected)
            if (redirected.path, redirected.query) in visited:
                raise ValueError
            return redirected
        except Exception:
            raise SourceHttpError(
                "redirect_disallowed", status_code=response.status_code
            ) from None

    async def _credential_lease(
        self,
        declaration: SourceDeclaration,
        request: HttpRequest,
        deadline: float,
    ) -> CredentialLease | None:
        validate_contract(declaration)
        validate_contract(request)
        if declaration.credential_ref is None:
            return None
        service = self._credential_service
        module_id = self._module_id
        if service is None or module_id is None:
            diagnostic(
                "auth_failure", source=request.source_id, code="credentials_unavailable"
            )
            raise SourceHttpError("credentials_unavailable") from None
        try:
            with measure_stage("auth"):
                return await self._wait_for_deadline(
                    service.authorize(module_id, declaration, request, deadline),
                    deadline,
                )
        except asyncio.CancelledError:
            raise
        except SourceHttpError as error:
            diagnostic(
                "auth_failure",
                source=request.source_id,
                code=error.code,
                http_status=error.status_code,
            )
            raise
        except Exception:
            diagnostic(
                "auth_failure", source=request.source_id, code="credentials_unavailable"
            )
            raise SourceHttpError("credentials_unavailable") from None

    async def _invalidate_credential(
        self,
        declaration: SourceDeclaration,
        lease: CredentialLease,
        deadline: float,
    ) -> None:
        validate_contract(declaration)
        service = self._credential_service
        module_id = self._module_id
        if service is None or module_id is None:
            raise SourceHttpError("credentials_unavailable") from None
        try:
            await self._wait_for_deadline(
                service.invalidate(module_id, declaration, lease), deadline
            )
        except asyncio.CancelledError:
            raise
        except SourceHttpError:
            raise
        except Exception:
            raise SourceHttpError("credentials_unavailable") from None

    async def _perform_resource_request(
        self,
        declaration: SourceDeclaration,
        checked: HttpRequest,
        lease: CredentialLease | None,
        deadline: float,
        *,
        before_send=None,
    ) -> HttpResponse:
        validate_contract(declaration)
        validate_contract(checked)
        check_current_effect()
        headers = dict(checked.headers)
        body = checked.body
        query = checked.query
        remaining = deadline - asyncio.get_running_loop().time()
        self._ensure_remaining(deadline)
        proof = None
        if lease is not None:
            module_id = self._module_id
            if declaration.credential_ref is None or module_id is None:
                raise SourceHttpError("credentials_unavailable") from None
            if lease.kind == "static":
                headers.update(lease.headers)
                if lease.private_query:
                    if (
                        query
                        or checked.method != "GET"
                        or body is not None
                        or lease.body_fields
                        or declaration.max_redirects
                        or len(lease.private_query) > self._max_query_items
                        or any(
                            max(len(k), len(v)) > self._max_query_value_length
                            for k, v in lease.private_query
                        )
                    ):
                        raise SourceHttpError("request_rejected")
                    query = lease.private_query
                if lease.body_fields:
                    try:
                        payload = json.loads(body or b"{}")
                        if type(payload) is not dict or any(
                            key in payload for key, _ in lease.body_fields
                        ):
                            raise ValueError
                        payload.update(lease.body_fields)
                        body = json.dumps(
                            payload, ensure_ascii=False, separators=(",", ":")
                        ).encode("utf-8")
                        headers["Content-Type"] = "application/json"
                    except Exception:
                        raise SourceHttpError("request_rejected") from None
            else:
                headers["Authorization"] = lease.authorization
            proof = _make_authenticated_request_proof(
                self._credential_channel,
                kind=lease.kind,
                module_id=module_id,
                source_id=declaration.source_id,
                credential_ref=declaration.credential_ref,
                host=declaration.host,
                path=checked.path,
                method=checked.method,
                query=query,
                body=body,
                headers=headers,
                authorization=lease.authorization,
                timeout_seconds=remaining,
                max_response_bytes=self._max_response_bytes,
                before_send=before_send,
            )
        transport_request = TransportRequest(
            declaration.source_id,
            declaration.host,
            f"https://{declaration.host}{checked.path}",
            checked.path,
            checked.method,
            query,
            body,
            headers,
            declaration.credential_ref if lease is not None else None,
            remaining,
            self._max_response_bytes,
            self._module_id,
            proof,
        )
        try:
            source = self._sources[declaration.source_id]
            if self._request_budget is not None:
                limit = await self._hourly_limit(declaration)
                await self._request_budget.reserve(declaration, limit)
            else:
                await self._reserve_quota(source, deadline)
            diagnostic("http_transport")
            if before_send is not None:
                await self._check_authority(before_send, deadline)
            response = self._validate_response(
                await self._wait_for_deadline(
                    self._invoke_transport(transport_request), deadline
                )
            )
            if response.status_code == 429 and self._request_budget is not None:
                await self._request_budget.cool_down(
                    declaration, _retry_after_seconds(response) or 60
                )
            if lease is not None and lease.redactions:
                safe_body = _redact_response_body(
                    response.body,
                    lease.redactions,
                    exact=lease.exact_body,
                    json_response=any(
                        name.lower() == "content-type"
                        and (
                            value.split(";", 1)[0].strip().lower() == "application/json"
                            or value.split(";", 1)[0].strip().lower().endswith("+json")
                        )
                        for name, value in response.headers.items()
                    ),
                )
                safe_headers = dict(response.headers)
                if len(safe_body) > self._max_response_bytes:
                    raise SourceHttpError("response_too_large")
                for secret in lease.redactions:
                    safe_headers = {
                        name: value.replace(secret, "[redacted]")
                        for name, value in safe_headers.items()
                        if secret not in name
                    }
                response = HttpResponse(response.status_code, safe_headers, safe_body)
            if lease and lease.project_response and 200 <= response.status_code < 300:
                response = lease.project_response(response)
                # A publisher may encode an inner JSON document as a string.
                # Check the decoded result after projection as well.
                _redact_response_body(
                    response.body, lease.redactions, exact=True, json_response=True
                )
            return response
        except asyncio.CancelledError:
            raise
        except SourceHttpError:
            raise
        except Exception:
            raise SourceHttpError("transport_failed") from None

    async def _invoke_transport(self, request: TransportRequest) -> HttpResponse:
        method = getattr(self._transport, "request", None)
        if not callable(method):
            method = getattr(self._transport, "fetch", None)
        if not callable(method):
            method = self._transport

        async def invoke():
            check_current_effect()
            value = method(request)
            if inspect.isawaitable(value):
                return await value
            raise SourceHttpError("invalid_response") from None

        return await run_effect(
            invoke,
            guard=current_effect_guard()
            or getattr(self._transport, "_effect_guard", None),
        )

    async def _reserve_quota(self, source: _SourceState, deadline: float) -> None:
        now = float(self._clock())
        if not now == now or now in (float("inf"), float("-inf")):
            raise SourceHttpError("request_rejected") from None
        await self._wait_for_deadline(source.quota_lock.acquire(), deadline)
        try:
            cutoff = now - 60.0
            while source.request_times and source.request_times[0] <= cutoff:
                source.request_times.popleft()
            if len(source.request_times) >= source.declaration.requests_per_minute:
                raise SourceHttpError("rate_limited") from None
            source.request_times.append(now)
        finally:
            source.quota_lock.release()

    @staticmethod
    async def _wait_for_deadline(awaitable, deadline: float):
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            if inspect.iscoroutine(awaitable):
                awaitable.close()
            diagnostic("http_end", code="http_deadline")
            raise SourceHttpError("timeout") from None
        try:
            return await asyncio.wait_for(awaitable, timeout=remaining)
        except asyncio.TimeoutError:
            diagnostic("http_end", code="http_deadline")
            raise SourceHttpError("timeout") from None

    @staticmethod
    def _ensure_remaining(deadline: float) -> None:
        if asyncio.get_running_loop().time() >= deadline:
            diagnostic("http_end", code="http_deadline")
            raise SourceHttpError("timeout") from None

    def _validate_request(self, request: HttpRequest) -> HttpRequest:
        if type(request) is not HttpRequest:
            raise SourceHttpError("request_rejected") from None
        try:
            validate_contract(request)
            return validate_contract(
                HttpRequest(
                    request.source_id,
                    request.path,
                    request.method,
                    request.query,
                    request.body,
                    request.headers,
                )
            )
        except Exception:
            raise SourceHttpError("request_rejected") from None

    def _validate_limits(self, request: HttpRequest) -> None:
        validate_contract(request)
        if len(request.path) > self._max_path_length:
            raise SourceHttpError("request_too_large") from None
        if len(request.query) > self._max_query_items or any(
            len(key) > self._max_query_value_length
            or len(value) > self._max_query_value_length
            for key, value in request.query
        ):
            raise SourceHttpError("request_too_large") from None
        if request.body is not None and len(request.body) > self._max_body_bytes:
            raise SourceHttpError("request_too_large") from None

    def _validate_response(self, response: object) -> HttpResponse:
        if type(response) is not HttpResponse:
            raise SourceHttpError("invalid_response") from None
        try:
            validate_contract(response)
            checked = validate_contract(
                HttpResponse(
                    response.status_code,
                    response.headers,
                    response.body,
                    response.final_url,
                )
            )
        except Exception:
            raise SourceHttpError("invalid_response") from None
        if len(checked.body) > self._max_response_bytes:
            raise SourceHttpError("response_too_large") from None
        return checked


# Names used by assemblers can describe either the policy service or its role.
SourceHttpAdapter = SourceHttpService
ControlledSourceHttp = SourceHttpService
SourceHttp = SourceHttpService

__all__ = [
    "ControlledSourceHttp",
    "HttpTransport",
    "SourceHttpAdapter",
    "SourceHttpError",
    "SourceHttpService",
    "SourceHttp",
    "TransportRequest",
]
