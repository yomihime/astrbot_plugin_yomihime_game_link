"""Narrow public web facts, exact Host proof ownership and pure JSON projection."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from time import monotonic, time
from urllib.parse import urlsplit

from ...core.contracts.validation_boundary import validate_contract
from ...core.invocation_budget import freeze_execution_timeouts
from ...core.ports import PublicWebBinding
from ...core.public_result import public_fact_strings
from ...yomihime_game_link_sdk.display import (
    DisplayDocument,
    FieldsBlock,
    Link,
    LinksBlock,
    MetricsBlock,
    MoneyValue,
    NumberValue,
    Privacy,
    TableBlock,
    TextBlock,
    TimeValue,
)
from ...yomihime_game_link_sdk.results import CapabilityResult, ErrorCode, ResultStatus

REQUEST_LIMIT = 4096  # Processing limit, not a bound on Host's underlying allocation.
RESPONSE_LIMIT = 256 * 1024
PROOF_TTL = 30.0


class WebPublicRejected(ValueError):
    """Only a fixed public code leaves this boundary."""


def normalize_origin(value: object) -> str:
    if (
        type(value) is not str
        or not value
        or len(value) > 2048
        or value != value.strip()
    ):
        raise WebPublicRejected("origin_invalid")
    if any(char.isspace() or ord(char) < 32 for char in value) or any(
        char in value for char in ("*", "\\", "?", "#", "%")
    ):
        raise WebPublicRejected("origin_invalid")
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError
        hostname = parsed.hostname.encode("idna").decode("ascii").lower()
        if ":" in hostname:
            import ipaddress

            hostname = "[" + str(ipaddress.IPv6Address(hostname)) + "]"
        elif not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", hostname):
            raise ValueError
        port = parsed.port
        if port is not None and not 1 <= port <= 65535:
            raise ValueError
        suffix = (
            ""
            if port is None or (parsed.scheme, port) in (("http", 80), ("https", 443))
            else f":{port}"
        )
        return f"{parsed.scheme}://{hostname}{suffix}"
    except (ValueError, UnicodeError):
        raise WebPublicRejected("origin_invalid") from None


def origin_configuration(config: object) -> tuple[str, str | None]:
    value = config.get("web_public_origin", "") if isinstance(config, Mapping) else ""
    if value == "":
        return "unconfigured", None
    try:
        return "configured", normalize_origin(value)
    except WebPublicRejected:
        return "invalid", None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise WebPublicRejected("request_rejected")
        result[key] = value
    return result


def validated_bearer(
    request: object, origin: str | None, legacy_path: str
) -> tuple[str, int]:
    """Read exp only AFTER the exact legacy Host-authenticated Bearer gate.

    This does not verify JWT or authorize its claims. The public Host legacy
    endpoint has already established username from the ordinary signed JWT.
    """
    if (
        not origin
        or request.path != legacy_path
        or request.method != "POST"
        or type(request.username) is not str
        or not request.username.strip()
    ):
        raise WebPublicRejected("request_rejected")
    headers = request.headers
    authorization = headers.getlist("authorization")
    origins = headers.getlist("origin")
    if len(authorization) != 1 or len(origins) != 1 or headers.getlist("x-api-key"):
        raise WebPublicRejected("request_rejected")
    if normalize_origin(origins[0]) != origin:
        raise WebPublicRejected("origin_mismatch")
    match = re.fullmatch(
        r"Bearer ([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)", authorization[0]
    )
    if match is None or len(match[1]) > 8192:
        raise WebPublicRejected("request_rejected")
    token = match[1]
    try:
        payload = token.split(".")[1]
        claims = json.loads(
            base64.b64decode(
                payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True
            ).decode("utf-8"),
            object_pairs_hook=_unique_object,
        )
        expiry = claims.get("exp") if type(claims) is dict else None
        if type(expiry) is not int or expiry <= 0 or expiry <= time():
            raise ValueError
    except (ValueError, UnicodeError, TypeError):
        raise WebPublicRejected("session_expired") from None
    return token, expiry


@dataclass(slots=True)
class _RequestFacts:
    endpoint: str | tuple[str, str, str]
    generation: int
    key: str
    expiry: float | int
    deadline: float
    route: _PublicWebRoute
    current: object = None
    minted: bool = False
    binding: PublicWebBinding | None = None


@dataclass(frozen=True, slots=True)
class _PublicWebRoute:
    target: tuple[str, str]
    owner: object = None
    current: object = None


class HostPublicWebValidator:
    """One Core's exact proof table. No raw Bearer bytes are retained."""

    def __init__(
        self,
        generation: int,
        current,
        *,
        bindings=None,
        capability_timeouts=None,
        clock=monotonic,
        wall_clock=time,
    ):
        self._generation = generation
        self._bindings = dict(bindings or {})
        self._bundled_bindings = dict(self._bindings)
        self._routes = {
            key: _PublicWebRoute(value) for key, value in self._bindings.items()
        }
        self._capability_timeouts = freeze_execution_timeouts(
            capability_timeouts, targets=set(self._bindings.values())
        )
        self._bundled_capability_timeouts = self._capability_timeouts
        self._current = current
        self._clock, self._wall_clock = clock, wall_clock
        self._salt = secrets.token_bytes(32)
        self._core = None
        self._closed = False
        self._requests: dict[object, _RequestFacts] = {}

    def replace_external_bindings(self, bindings, *, capability_timeouts=None) -> None:
        """Publish only trusted Host-selected page declarations, never aliases."""
        routes = {key: self._routes[key] for key in self._bundled_bindings}
        bundled_targets = set(self._bundled_bindings.values())
        for endpoint, (target, owner, current) in bindings.items():
            if (
                type(endpoint) is not tuple
                or len(endpoint) != 3
                or any(type(value) is not str or not value for value in endpoint)
                or type(target) is not tuple
                or any(type(value) is not str for value in target)
                or target != (endpoint[0], endpoint[2])
                or endpoint in self._bundled_bindings
                or target in bundled_targets
                or owner is None
                or not callable(current)
            ):
                raise ValueError("external public web binding rejected")
            old = self._routes.get(endpoint)
            routes[endpoint] = (
                old
                if old is not None and old.owner is owner and old.target == target
                else _PublicWebRoute(target, owner, current)
            )
        # Build everything first: rejected input must not partly publish routes.
        targets = {key: route.target for key, route in routes.items()}
        extra_timeouts = freeze_execution_timeouts(
            capability_timeouts,
            targets={
                route.target
                for key, route in routes.items()
                if key not in self._bundled_bindings
            },
        )
        timeouts = freeze_execution_timeouts(
            {**self._bundled_capability_timeouts, **extra_timeouts}
        )
        self._capability_timeouts = timeouts
        self._routes, self._bindings = routes, targets
        for ticket, facts in tuple(self._requests.items()):
            if routes.get(facts.endpoint) is not facts.route:
                self.revoke(ticket)

    def require_route_current(self, endpoint, route) -> None:
        """Also usable at Host's final hop, after Core intentionally revokes proof."""
        try:
            current = (
                not self._closed
                and self._core is not None
                and self._current(self._core, self._generation) is True
                and self._routes.get(endpoint) is route
                and (route.current is None or route.current() is True)
            )
        except Exception:
            current = False
        if not current:
            raise WebPublicRejected("entry_unavailable")

    def route_for(self, ticket, endpoint):
        facts = self._require(ticket)
        if facts.endpoint != endpoint:
            raise WebPublicRejected("request_rejected")
        return facts.route

    def attach(self, core: object) -> None:
        if self._core is not None or self._closed:
            raise WebPublicRejected("entry_unavailable")
        self._core = core

    def _require(self, proof: object) -> _RequestFacts:
        if type(proof) is not object:
            raise WebPublicRejected("request_rejected")
        facts = self._requests.get(proof)
        try:
            request_current = facts is not None and (
                facts.current is None or facts.current() is True
            )
        except Exception:
            request_current = False
        if (
            self._closed
            or facts is None
            or not request_current
            or self._core is None
            or self._current(self._core, self._generation) is not True
            or facts.generation != self._generation
            or self._clock() >= facts.deadline
            or self._wall_clock() >= facts.expiry
        ):
            raise WebPublicRejected("entry_unavailable")
        self.require_route_current(facts.endpoint, facts.route)
        return facts

    def begin(
        self,
        endpoint: str | tuple[str, str, str],
        token: str,
        expiry: int,
        *,
        started_at: float | None = None,
        current=None,
    ) -> object:
        if (
            endpoint not in self._bindings
            or (
                type(expiry) is not int
                and not (
                    callable(current) and type(expiry) is float and isfinite(expiry)
                )
            )
            or current is not None
            and not callable(current)
        ):
            raise WebPublicRejected("request_rejected")
        route = self._routes[endpoint]
        self.require_route_current(endpoint, route)
        now = self._clock()
        ttl = self._capability_timeouts.get(route.target, PROOF_TTL)
        deadline = min(
            (now if started_at is None else started_at) + ttl,
            now + expiry - self._wall_clock(),
        )
        ticket = object()
        self._requests[ticket] = _RequestFacts(
            endpoint,
            self._generation,
            hmac.new(self._salt, token.encode("ascii"), hashlib.sha256).hexdigest(),
            expiry,
            deadline,
            route,
            current,
        )
        try:
            self._require(ticket)
        except BaseException:
            self.revoke(ticket)
            raise
        return ticket

    def remaining(self, ticket: object) -> float:
        facts = self._require(ticket)
        return min(facts.deadline - self._clock(), facts.expiry - self._wall_clock())

    def deadline_facts(self, ticket: object) -> tuple[float, int]:
        facts = self._require(ticket)
        return facts.deadline, facts.expiry

    def mint(self, ticket: object) -> object:
        facts = self._require(ticket)
        if facts.minted:
            raise WebPublicRejected("request_rejected")
        facts.minted = True
        return ticket

    def consume(
        self, proof: object, *, module_id: str, capability_id: str, generation: int
    ) -> PublicWebBinding:
        facts = self._require(proof)
        if (
            not facts.minted
            or facts.binding is not None
            or (module_id, capability_id) != facts.route.target
        ):
            raise WebPublicRejected("request_rejected")
        # The Core-supplied generation is distinct from the Host generation.
        binding = PublicWebBinding(
            module_id, capability_id, generation, facts.key, facts.deadline
        )
        facts.binding = binding
        return binding

    def is_current(self, proof: object, binding: PublicWebBinding) -> bool:
        try:
            facts = self._require(proof)
            return facts.minted and facts.binding is binding
        except WebPublicRejected:
            return False

    def revoke(self, proof: object) -> None:
        if type(proof) is object:
            self._requests.pop(proof, None)

    def close(self) -> None:
        self._closed = True
        self._requests.clear()

    def revoke_owner(self, module_id):
        for ticket, facts in tuple(self._requests.items()):
            if facts.route.target[0] == module_id:
                self.revoke(ticket)


def _value(value: object, depth: int = 0):
    if depth > 8:
        raise WebPublicRejected("result_rejected")
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is Decimal:
        if not value.is_finite():
            raise WebPublicRejected("result_rejected")
        return str(value)
    if type(value) is float and isfinite(value):
        return value
    if type(value) in (NumberValue, MoneyValue):
        if type(value.value) not in (Decimal, int, str):
            raise WebPublicRejected("result_rejected")
        try:
            validate_contract(NumberValue(value.value, precision=value.precision))
        except (TypeError, ValueError):
            raise WebPublicRejected("result_rejected") from None
        data = {"value": str(value.value), "precision": value.precision}
        data["currency" if type(value) is MoneyValue else "unit"] = _value(
            value.currency if type(value) is MoneyValue else value.unit, depth + 1
        )
        return data
    if type(value) is TimeValue and type(value.value) in (date, datetime):
        return {
            "value": value.value.isoformat(),
            "timezone": _value(value.timezone_name, depth + 1),
        }
    if isinstance(value, Mapping) and len(value) <= 256:
        if any(
            type(key) is not str
            or key.lower() in ("path", "resource_id", "asset_id", "html")
            for key in value
        ):
            raise WebPublicRejected("result_rejected")
        return {key: _value(item, depth + 1) for key, item in value.items()}
    if type(value) in (tuple, list) and len(value) <= 512:
        return [_value(item, depth + 1) for item in value]
    raise WebPublicRejected("result_rejected")


def _block(block: object) -> dict:
    if type(block) is TextBlock:
        if type(block.text) is not str:
            raise WebPublicRejected("result_rejected")
        return {"kind": "text", "text": block.text}
    if type(block) in (FieldsBlock, MetricsBlock):
        key = "fields" if type(block) is FieldsBlock else "metrics"
        return {"kind": key, key: _value(getattr(block, key))}
    if type(block) is TableBlock:
        return {
            "kind": "table",
            "columns": _value(block.columns),
            "rows": _value(block.rows),
        }
    if type(block) is LinksBlock and all(type(link) is Link for link in block.links):
        return {
            "kind": "links",
            "links": [
                {"label": _value(link.label), "url": _value(link.url)}
                for link in block.links
            ],
        }
    raise WebPublicRejected("result_rejected")


def project_result(result: CapabilityResult) -> dict:
    try:
        validate_contract(result)
    except (TypeError, ValueError):
        raise WebPublicRejected("result_rejected") from None
    if (
        type(result) is not CapabilityResult
        or result.privacy is not Privacy.PUBLIC
        or type(result.status) is not ResultStatus
    ):
        raise WebPublicRejected("result_rejected")
    document = result.document
    if document is not None:
        if (
            type(document) is not DisplayDocument
            or document.privacy is not Privacy.PUBLIC
            or len(document.ordered_blocks) > 32
        ):
            raise WebPublicRejected("result_rejected")
        projected = {
            "title": _value(document.title),
            "subject": _value(document.subject),
            "blocks": [_block(block) for block in document.ordered_blocks],
            "sources": _value(document.sources),
            "timestamps": _value(document.timestamps),
        }
    else:
        projected = None
    data = {
        "schema_version": 1,
        "status": result.status.value,
        "privacy": "public",
        "document": projected,
        "provenance": _value(result.provenance),
        "timestamps": _value(result.timestamps),
        "warnings": _value(result.warnings),
        "model_facts": None,
        "error": None,
    }
    if result.model_facts is not None:
        try:
            tuple(public_fact_strings(result.model_facts))
        except ValueError:
            raise WebPublicRejected("result_rejected") from None
        data["model_facts"] = _value(result.model_facts.facts)
    if result.status is ResultStatus.ERROR:
        if result.error is None or type(result.error.code) is not ErrorCode:
            raise WebPublicRejected("result_rejected")
        data["error"] = {
            "code": result.error.code.value,
            "message": "查询未完成，请检查输入或稍后重试。",
        }
    try:
        encoded = json.dumps(
            {"status": "ok", "message": "", "data": data},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        raise WebPublicRejected("result_rejected") from None
    if len(encoded) > RESPONSE_LIMIT:
        raise WebPublicRejected("result_rejected")
    return data


def invocation_envelope(body):
    """Closed routing envelope; registered SDK schema validates module inputs."""
    if type(body) is not bytes or len(body) > REQUEST_LIMIT:
        raise WebPublicRejected("request_rejected")
    try:
        data = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise WebPublicRejected("request_rejected") from None
    return _validate_invocation(data)


def page_invocation(data):
    """Reuse the decoded Dashboard request, preserving the original inner byte limit."""
    payload = {
        key: data[key] for key in ("owner", "page", "capability_id", "parameters")
    }
    try:
        size = len(json.dumps(payload, allow_nan=False).encode("utf-8"))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise WebPublicRejected("request_rejected") from None
    if size > REQUEST_LIMIT:
        raise WebPublicRejected("request_rejected")
    return _validate_invocation(payload)


def _validate_invocation(data):
    try:
        if type(data) is not dict or set(data) != {
            "owner",
            "page",
            "capability_id",
            "parameters",
        }:
            raise ValueError
        if any(
            type(data[key]) is not str
            or not 1 <= len(data[key]) <= 256
            or any(ord(c) < 32 for c in data[key])
            for key in ("owner", "page", "capability_id")
        ):
            raise ValueError
        if type(data["parameters"]) is not dict:
            raise ValueError
        count = 0

        def walk(value, depth=0):
            nonlocal count
            count += 1
            if count > 512 or depth > 8:
                raise ValueError
            if type(value) is dict:
                for key, item in value.items():
                    if type(key) is not str:
                        raise ValueError
                    walk(item, depth + 1)
            elif type(value) is list:
                for item in value:
                    walk(item, depth + 1)
            elif value is not None and type(value) not in (str, int, float, bool):
                raise ValueError

        walk(data)
        return data["owner"], data["page"], data["capability_id"], data["parameters"]
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise WebPublicRejected("request_rejected") from None
