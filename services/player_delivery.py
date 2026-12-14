"""Host-only read assertions for a cooperating resource server."""

import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass

from ..infrastructure.http import CredentialLease
from ..yomihime_game_link_sdk.services import PlayerReadExpectation
from .player_fields import PlayerExchangeSchema
from .player_form import PlayerAccountForm, role_session_response
from .player_profile import PlayerExchangeProfile
from .player_resources import resource_response

_ORIGIN = r"https://(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}/?"
_APPLICATION_FIELDS = {
    "User-Agent": r"[A-Za-z0-9][A-Za-z0-9 .,;_()/+-]{0,255}",
    "Origin": _ORIGIN,
    "Referer": _ORIGIN,
    "X-Requested-With": r"[a-z][a-z0-9]*(?:\.[a-z][a-z0-9]*)+",
    "X-App-Version": r"[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}",
    "x-rpc-app_version": r"[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}",
    "x-rpc-channel": r"[a-z][a-z0-9_-]{0,31}",
    "x-rpc-signgame": r"[a-z][a-z0-9_]{0,15}",
    "x-rpc-client_type": r"[0-9]{1,3}",
    "x-rpc-language": r"[a-z]{2}(?:-[a-z]{2})?",
    "x-rpc-device_model": r"[A-Za-z0-9][ A-Za-z0-9_-]{0,47}",
    "x-rpc-sys_version": r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}",
}
_DEVICE_FORMATS = {
    "rpc": ("x-rpc-device_id", "x-rpc-device_fp", r"[0-9a-f]{13}"),
    "app": ("X-App-Device-Id", "X-App-Device-Fingerprint", r"[0-9a-f]{64}"),
}


@dataclass(frozen=True, slots=True)
class PlayerApplicationHeaders:
    """Application metadata fixed by the host for one approved GET endpoint."""

    constants: tuple[tuple[str, str], ...] = ()
    issuer_device: bool = False
    device_format: str = "rpc"
    request_id_header: str | None = None

    def __post_init__(self):
        if self.request_id_header is not None and (
            type(self.request_id_header) is not str
            or self.request_id_header not in ("X-Request-Id", "x-rpc-device_id")
            or self.issuer_device
        ):
            raise ValueError("invalid per-request identifier policy")
        if (
            type(self.constants) is not tuple
            or len(self.constants) > len(_APPLICATION_FIELDS)
            or type(self.issuer_device) is not bool
            or type(self.device_format) is not str
            or self.device_format not in _DEVICE_FORMATS
            or (not self.issuer_device and self.device_format != "rpc")
            or not (self.constants or self.issuer_device)
        ):
            raise ValueError("invalid player application profile")
        seen = set()
        for pair in self.constants:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("invalid player application header")
            key, value = pair
            if (
                type(key) is not str
                or key not in _APPLICATION_FIELDS
                or key in seen
                or type(value) is not str
                or len(value) > 256
                or not re.fullmatch(_APPLICATION_FIELDS[key], value)
            ):
                raise ValueError("invalid player application header")
            seen.add(key)
        object.__setattr__(self, "constants", tuple(sorted(self.constants)))

    def contract(self):
        contract = {
            "constants": dict(self.constants),
            "issuer_device": self.issuer_device,
        }
        if self.issuer_device:
            contract["device_format"] = self.device_format
        if self.request_id_header:
            contract["request_id_header"] = self.request_id_header
        return contract


@dataclass(frozen=True, slots=True)
class PlayerPrivateQuery:
    """A read-only ordered wire layout. Only the host can fill @credential."""

    layout: tuple[tuple[str, str], ...]

    def __post_init__(self):
        if type(self.layout) is not tuple or not 1 <= len(self.layout) <= 24:
            raise ValueError("invalid private query layout")
        names = set()
        for pair in self.layout:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("invalid private query pair")
            key, value = pair
            if (
                type(key) is not str
                or not re.fullmatch("[a-z][a-z0-9_]{0,31}", key)
                or key in names
                or type(value) is not str
                or not re.fullmatch(
                    r"@[a-z][A-Za-z0-9_]{0,31}|[A-Za-z0-9_-]{1,96}", value
                )
            ):
                raise ValueError("invalid private query field")
            names.add(key)
        if sum(v == "@credential" for _, v in self.layout) != 1:
            raise ValueError("expected exactly one private field")

    def bind(self, role):
        keys = {
            role.role_parameter,
            role.region_parameter,
            *(f.name for f in role.fields),
        }
        uses = {
            v[1:] for _, v in self.layout if v.startswith("@") and v != "@credential"
        }
        if (
            "credential" in keys
            or not uses <= keys
            or any(f.optional or f.name not in uses for f in role.fields)
        ):
            raise ValueError("unbound private query")

    def wire(self, pairs, value, expected):
        if type(value) is not str or not re.fullmatch(
            r"[a-zA-Z0-9_./+=~-]{24,2048}", value
        ):
            raise ValueError("invalid private query material")
        # The opaque SDK reference is a commitment to the high-entropy wire
        # value. The grant binds its digest independently of the material peer.
        ref = "ygls1_" + hashlib.sha256(value.encode("ascii")).hexdigest()
        if not hmac.compare_digest(
            hashlib.sha256(ref.encode("ascii")).hexdigest(), expected
        ):
            raise ValueError("private query material changed")
        fields = dict(pairs)
        if len(fields) != len(pairs) or "credential" in fields:
            raise ValueError("ambiguous private query")
        fields["credential"] = value
        return tuple(
            (key, fields[v[1:]] if v.startswith("@") else v) for key, v in self.layout
        )


@dataclass(frozen=True, slots=True)
class PlayerDelivery:
    """Fixed account and/or role endpoints at a single resource server."""

    account_path: str | None
    account_parameter: str = "uid"
    cookie_names: tuple[str, ...] = ("__Host-ygl-read",)
    proof_header: str = "X-YGL-Read-Proof"
    account_headers: PlayerApplicationHeaders | None = None
    role_headers: PlayerApplicationHeaders | None = None
    issuer_references: bool = False
    exchange_path: str | None = None
    exchange_fields: PlayerExchangeSchema | None = None
    device_enrollment: bool = False
    stored_device_profiles: bool = False
    initialize_stored_fingerprint: bool = False
    additional_cookie_profiles: tuple[tuple[str, ...], ...] = ()
    forward_role: bool = True
    forward_proof: bool = True
    exchange_profile: PlayerExchangeProfile | None = None
    role_prefix: tuple[str, ...] = ()
    role_exchange: str | None = None
    private_query: PlayerPrivateQuery | None = None
    bind_cookie_application: bool = False

    @property
    def projection(self):
        if self.private_query:
            return [
                "private-query-v1",
                [list(pair) for pair in self.private_query.layout],
                self.forward_proof,
            ]
        if self.role_prefix:
            return ["ordered-role-get-v1", list(self.role_prefix), self.forward_proof]
        if self.forward_role and self.forward_proof:
            return None
        return ["role-get-v1", self.forward_role, self.forward_proof]

    def __post_init__(self):
        if self.private_query is not None and (
            type(self.private_query) is not PlayerPrivateQuery
            or self.role_prefix
            or not self.forward_role
            or self.account_path is not None
            or self.role_headers is None
            or self.cookie_names != ("__Host-ygl-read",)
        ):
            raise ValueError("private query requires a dedicated role application")
        if type(self.forward_role) is not bool or type(self.forward_proof) is not bool:
            raise ValueError("invalid role projection")
        if type(self.role_prefix) is not tuple or (
            self.role_prefix
            and (
                not self.forward_role
                or len(self.role_prefix) > 8
                or any(
                    type(k) is not str or not re.fullmatch("[a-z][a-z0-9_]{0,31}", k)
                    for k in self.role_prefix
                )
                or len(set(self.role_prefix)) != len(self.role_prefix)
            )
        ):
            raise ValueError("invalid fixed role query prefix")
        if self.projection and (
            self.account_path is not None
            or self.role_headers is None
            and (not self.role_prefix or self.forward_proof)
        ):
            raise ValueError("projection requires a dedicated role application")
        if type(self.initialize_stored_fingerprint) is not bool or (
            self.initialize_stored_fingerprint and not self.stored_device_profiles
        ):
            raise ValueError("fingerprint initialization requires stored profiles")
        if type(self.stored_device_profiles) is not bool or (
            self.stored_device_profiles and not self.device_enrollment
        ):
            raise ValueError("stored device profiles require device enrollment")
        if type(self.device_enrollment) is not bool or (
            self.device_enrollment
            and (not self.exchange_path or self.exchange_fields is not None)
        ):
            raise ValueError("device operations require a scalar exchange policy")
        if self.exchange_profile is not None and (
            type(self.exchange_profile) is not PlayerExchangeProfile
            or not self.exchange_path
            or self.device_enrollment
        ):
            raise ValueError("missing profile exchange policy")
        if self.exchange_fields is not None and (
            type(self.exchange_fields) is not PlayerExchangeSchema
            or self.exchange_path is None
        ):
            raise ValueError("missing live exchange policy")
        if type(self.bind_cookie_application) is not bool or (
            self.bind_cookie_application
            and (not self.exchange_path or self.role_exchange or self.exchange_fields)
        ):
            raise ValueError(
                "application binding requires scalar account cookie exchange"
            )
        if type(self.issuer_references) is not bool:
            raise ValueError("invalid issuer reference policy")
        if self.exchange_path is not None and (
            self.issuer_references
            or type(self.exchange_path) is not str
            or len(self.exchange_path) > 128
            or not re.fullmatch(r"(?:/[a-z][a-z0-9_-]*)+", self.exchange_path)
        ):
            raise ValueError("invalid live exchange policy")
        if any(
            p is not None and type(p) is not PlayerApplicationHeaders
            for p in (self.account_headers, self.role_headers)
        ):
            raise TypeError("invalid player application profile")
        if self.role_exchange is not None:
            if (
                type(self.role_exchange) is not str
                or self.role_exchange not in {"cookie", "session", "device_initialize"}
                or not self.exchange_path
                or self.account_path is not None
                or self.account_headers
                or self.role_headers
                or self.device_enrollment
                or self.exchange_fields
                or (self.exchange_profile and self.role_exchange != "session")
                or self.projection
            ):
                raise ValueError("role exchange requires a dedicated source")
        elif self.account_path is None:
            if self.account_headers or self.exchange_path or self.issuer_references:
                raise ValueError("role-only delivery excludes account operations")
        elif type(self.account_path) is not str or not re.fullmatch(
            r"/[A-Za-z0-9_./-]+", self.account_path
        ):
            raise ValueError("invalid player account endpoint")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", self.account_parameter):
            raise ValueError("invalid player account endpoint")
        if (
            type(self.additional_cookie_profiles) is not tuple
            or len(self.additional_cookie_profiles) > 7
            or (self.additional_cookie_profiles and self.exchange_fields is None)
            or type(self.proof_header) is not str
            or not re.fullmatch(
                r"(?:DS|Signature|X-(?:[A-Za-z0-9]+-){0,5}(?:Proof|Signature))",
                self.proof_header,
            )
        ):
            raise ValueError("invalid credential field policy")

        seen = set()
        for names in (self.cookie_names, *self.additional_cookie_profiles):
            if (
                type(names) is not tuple
                or not 1 <= len(names) <= (10 if self.exchange_fields else 8)
                or not all(
                    type(n) is str and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,47}", n)
                    for n in names
                )
                or len(set(names)) != len(names)
                or names in seen
            ):
                raise ValueError("invalid credential field policy")
            seen.add(names)

    def order_role_fields(self, pairs):
        # Input is the two verified claims followed by policy-validated
        # arguments. No module-supplied ordering participates in the proof.
        end = 2 + len(self.role_prefix)
        if tuple(k for k, _ in pairs[2:end]) != self.role_prefix:
            raise ValueError("missing fixed role prefix")
        return pairs[2:end] + pairs[:2] + pairs[end:]

    def cookie_profile(self, cookies, digest):
        if not self.additional_cookie_profiles and not self.projection:
            return self.cookie_names
        # Field order is part of the signed credential. Never combine layouts
        # or let the issuer response pick the order by JSON insertion order.
        for names in (self.cookie_names, *self.additional_cookie_profiles):
            if cookies.keys() != set(names):
                continue
            bundle = ";".join(f"{name}={cookies[name]}" for name in names)
            if hmac.compare_digest(
                hashlib.sha256(bundle.encode("ascii")).hexdigest(), digest
            ):
                return names
        raise ValueError("unverified credential profile")

    def scope(self, policy):
        role = policy.role_query
        contract = [
            policy.module_id,
            policy.source_id,
            policy.capability_id,
            ["role-exchange-v1", self.role_exchange] if self.role_exchange else "GET",
            policy.host,
            self.account_path,
            self.account_parameter,
            policy.path,
            [role.role_parameter, role.region_parameter, role.regions]
            if role
            else None,
            self.cookie_names,
            self.proof_header,
        ]
        if self.projection:
            contract.append(self.projection)
        if self.additional_cookie_profiles:
            contract.append(["cookie-profiles-v1", self.additional_cookie_profiles])
        if policy.role_body:
            contract.append(
                [
                    "role-json-get-v1"
                    if policy.role_body.get_flags
                    else "role-json-post-v1",
                    *policy.role_body.contract(),
                ]
            )
        if role and role.fields:
            contract.append(
                [
                    "role-arguments-v1",
                    [
                        [field.name, field.choices, field.maximum, field.optional]
                        for field in role.fields
                    ],
                ]
            )
        if policy.additional_roles:
            contract.append(
                [
                    "role-resources-v1",
                    [resource.contract() for resource in policy.additional_roles],
                ]
            )
        if self.issuer_references is True:
            contract.append("private-account-references-v1")
        if self.exchange_path is not None:
            contract.extend(("private-live-exchange-v1", self.exchange_path))
        if self.exchange_fields is not None:
            contract.append(self.exchange_fields.contract())
        if self.exchange_profile is not None:
            contract.append(self.exchange_profile.contract())
        if self.bind_cookie_application:
            contract.append("cookie-application-v1")
        if self.device_enrollment:
            contract.append("private-device-enrollment-v1")
        if self.stored_device_profiles:
            contract.append("private-stored-device-v1")
        if self.initialize_stored_fingerprint:
            contract.append("private-initialize-fingerprint-v1")
        if self.account_headers or self.role_headers:
            contract.append(
                [
                    p.contract() if p else None
                    for p in (self.account_headers, self.role_headers)
                ]
            )
        encoded = json.dumps(contract, ensure_ascii=True, separators=(",", ":")).encode(
            "ascii"
        )
        return "player-read-v1:" + hashlib.sha256(encoded).hexdigest()

    def query(self, policy, path, expected, claims):
        role = policy.role_at(path)
        session = role is not None and role.session_headers is not None
        # The session endpoint takes no query parameters. Still compare the
        # selected role with the signed grant before requesting any material.
        credential = claims.get("session_sha256" if session else "credential_sha256")
        if (
            type(expected) is not PlayerReadExpectation
            or expected.form_choice is not None
            or type(expected.account_id) is not str
            or expected.account_id != claims["sub"]
            or type(expected.credential_sha256) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", expected.credential_sha256)
            or type(credential) is not str
            or not re.fullmatch("[0-9a-f]{64}", credential)
            or not hmac.compare_digest(credential, expected.credential_sha256)
            or (session or self.projection)
            and expected.application_sha256 is None
        ):
            raise ValueError("unverified player credential")
        application = (
            role.session_headers
            if session
            else self.account_headers
            if path == self.account_path
            else self.role_headers
        )
        if (
            application
            and application.request_id_header
            and expected.application_sha256 is None
        ):
            raise ValueError("request identifier requires an application comparison")
        if expected.application_sha256 is not None:
            if (
                (application is None and not self.role_prefix)
                or type(expected.application_sha256) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", expected.application_sha256)
            ):
                raise ValueError("unverified application profile")
        if (
            self.account_path is not None
            and path == self.account_path
            and expected.role_id is None
            and expected.region is None
        ):
            return ((self.account_parameter, claims["sub"]),)
        if role is not None:
            query = role.query.from_claims(claims)
            if (
                type(expected.role_id) is str
                and type(expected.region) is str
                and (expected.role_id, expected.region) == (query[0][1], query[1][1])
            ):
                return () if session or not self.forward_role else query
        raise ValueError("unverified player role")

    @staticmethod
    def check_expiry(expiry):
        if time.time() >= expiry:
            raise ValueError("expired player material")


def distinct_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate material field")
    return fields


async def obtain_material(
    config, grant, token, path, query, expected, check, *, enrolled=None
):
    """Obtain one request's material from the resource server over verified TLS."""
    import aiohttp

    nonce = secrets.token_urlsafe(32)
    role = config.policy.role_at(path)
    role_json = role is not None and role.body is not None
    target = {
        "nonce": nonce,
        "client_id": config.client_id,
        "source": config.policy.source_id,
        "module": config.policy.module_id,
        "capability": config.policy.capability_id,
        "purpose": config.scope,
        "contract": config.policy.scope,
        "method": "GET",
        "origin": "https://" + config.policy.host,
        "path": path,
        "query": [] if role_json else [list(pair) for pair in query],
        "account": expected.account_id,
        "credential_sha256": expected.credential_sha256,
    }
    if role_json:
        if not role.body.get_flags:
            target["method"] = "POST"
        target["json"] = json.loads(query)
    policy = config.policy.delivery
    form = type(policy) is PlayerAccountForm
    if form:
        target["method"] = "POST"
        target["form"] = target["query"]
        target["query"] = []
        application = None
    else:
        application = (
            role.session_headers
            if role is not None and role.session_headers
            else policy.account_headers
            if path == policy.account_path
            else policy.role_headers
        )
    if not form and policy.projection:
        target["projection"] = policy.projection
    if application:
        target["application"] = application.contract()
        if application.request_id_header:
            # Bind the same host-generated value to the issuer's target and
            # the resource. The module never supplies an identifier or header.
            target["request_id"] = secrets.token_hex(16).upper()
    # The connector may queue after the grant was checked. Recheck immediately
    # before aiohttp writes the request carrying the encrypted-store ticket.
    trace = aiohttp.TraceConfig()

    async def headers_sent(*_):
        await check()

    trace.on_request_headers_sent.append(headers_sent)
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.DummyCookieJar(),
        trust_env=False,
        auto_decompress=False,
        timeout=aiohttp.ClientTimeout(total=5),
        trace_configs=[trace],
    ) as client:
        async with client.post(
            config.delivery_endpoint,
            json=target,
            headers={"Authorization": "Bearer " + token},
            allow_redirects=False,
            ssl=config.tls,
        ) as response:
            if response.status != 200 or response.content_type != "application/json":
                raise ValueError("player material unavailable")
            limit = 16384
            if role_json and role.body.record is not None:
                # The issuer echoes the exact target, including the approved
                # records. Bound the extra space to that serialized request.
                limit += len(json.dumps(target))
            data = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                if len(data) + len(chunk) > limit:
                    raise ValueError("player material unavailable")
                data.extend(chunk)
    await check()
    body = json.loads(data, object_pairs_hook=distinct_fields)
    fields = (
        {"target", "expires_at", "token", "device"}
        if form
        else {"target", "expires_at", "cookies", "proof"}
    )
    session = form and path == policy.session_path
    resource = policy.resource(path) if form else None
    private_query = None if form else policy.private_query
    if private_query:
        fields.remove("cookies")
        fields.add("query_value")
    if resource and resource.mode != "account-status":
        fields.update(("session", "client_metadata"))
    if session:
        fields.add("client_metadata")
    if application and application.issuer_device:
        fields.add("device")
    if (
        type(body) is not dict
        or set(body) != fields
        or json.dumps(body["target"], sort_keys=True)
        != json.dumps(target, sort_keys=True)
    ):
        raise ValueError("player material targets another request")
    expiry = body["expires_at"]
    now = time.time()
    if type(expiry) is not int or not now < expiry <= now + 60:
        raise ValueError("invalid player material lifetime")
    if form:
        if resource:
            headers, private = resource.material(policy, body, expected, enrolled())
        else:
            headers, private = policy.wire_material(body, expected, session=session)
        return CredentialLease(
            "",
            grant.revision,
            grant.secret_ref.token,
            headers=headers,
            kind="static",
            redactions=(token, expected.credential_sha256, *private),
            exact_body=True,
            project_response=role_session_response
            if session
            else resource_response
            if resource
            else None,
        ), expiry
    cookies, proof = body.get("cookies"), body["proof"]
    session_read = role is not None and role.session_headers is not None
    if type(proof) is not str or not re.fullmatch(
        r"[A-Za-z0-9_.,/+=:~-]{16,1024}", proof
    ):
        raise ValueError("invalid player proof")
    wire_query = ()
    if private_query:
        from urllib.parse import quote

        from yarl import URL

        value = body["query_value"]
        wire_query = private_query.wire(query, value, expected.credential_sha256)

        encoded = URL("/").with_query({"v": value}).raw_query_string[2:]
        private_values = (
            value,
            quote(value, safe=""),
            quote(value, safe="/:"),
            encoded,
        )
        headers = []
    else:
        if (
            type(cookies) is not dict
            or not 1 <= len(cookies) <= 10
            or not all(
                type(v) is str and re.fullmatch(r"[A-Za-z0-9_./+=~-]{1,1024}", v)
                for v in cookies.values()
            )
        ):
            raise ValueError("invalid player material")
        names = (
            role.session_fields
            if session_read
            else policy.cookie_profile(cookies, expected.credential_sha256)
        )
        if cookies.keys() != set(names):
            raise ValueError("invalid player material")
        # The compare-only account ID may itself be a public cookie field. Other
        # cookie fields are secrets; redact each separately as well as the bundle.
        private_values = tuple(v for v in cookies.values() if v != expected.account_id)
        if not private_values:
            raise ValueError("missing player credential")
        cookie_header = "; ".join(f"{name}={cookies[name]}" for name in names)
        if session_read:
            # This endpoint uses the enrolled session directly. Verify the actual
            # wire material as well as the issuer's signed input digest.
            bundle = ";".join(f"{name}={cookies[name]}" for name in names)
            if not hmac.compare_digest(
                hashlib.sha256(bundle.encode("ascii")).hexdigest(),
                expected.credential_sha256,
            ):
                raise ValueError("session material changed")
        if len(names) > 8 and len(cookie_header) > 8192:
            raise ValueError("invalid player cookie header size")
        headers = [("Cookie", cookie_header)]
        private_values = (cookie_header, *private_values)
    # Always require and validate issuer proof above. Only an enrolled GET
    # projection can keep the proof off the resource's wire.
    if policy.forward_proof:
        headers.append((policy.proof_header, proof))
    application_start = len(headers)
    device_values = ()
    if application:
        headers.extend(application.constants)
        if application.issuer_device:
            device = body["device"]
            id_name, fp_name, fp_format = _DEVICE_FORMATS[application.device_format]
            if (
                type(device) is not dict
                or set(device) != {"id", "fp"}
                or type(device["id"]) is not str
                or not re.fullmatch(
                    r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", device["id"]
                )
                or type(device["fp"]) is not str
                or not re.fullmatch(fp_format, device["fp"])
            ):
                raise ValueError("invalid player device material")
            device_values = (device["id"], device["fp"])
            headers.extend(zip((id_name, fp_name), device_values))
    if expected.application_sha256 is not None:
        values = sorted(
            (name.lower(), value) for name, value in headers[application_start:]
        )
        comparison = [policy.proof_header.lower(), values]
        if policy.projection:
            comparison.append(policy.projection)
        if role_json and role.body.get_flags:
            comparison.append(role.body.contract())
        if application and application.request_id_header:
            comparison.append(["request-id-v1", application.request_id_header.lower()])
        encoded = json.dumps(
            comparison,
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("ascii")
        if not hmac.compare_digest(
            hashlib.sha256(encoded).hexdigest(), expected.application_sha256
        ):
            raise ValueError("unverified application profile")
    if application and application.request_id_header:
        headers.append((application.request_id_header, target["request_id"]))
        device_values = (target["request_id"],)
    if role_json:
        headers.append(("Content-Type", "application/json"))
        if role.body.get_flags:
            headers.append(("Cache-Control", "no-store"))
    result = CredentialLease(
        "",
        grant.revision,
        grant.secret_ref.token,
        headers=tuple(headers),
        kind="static",
        private_query=wire_query,
        exact_body=bool(wire_query),
        redactions=(
            token,
            *private_values,
            proof,
            expected.credential_sha256,
            *device_values,
        ),
    )
    return result, expiry
