"""Exchange one issuer-approved opaque input against its registered HTTPS service."""

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import replace
from datetime import UTC, datetime

import aiohttp

from ..core.contracts.validation_boundary import validate_contract
from ..core.ports import SecretOwner
from ..yomihime_game_link_sdk.errors import SourceHttpError
from ..yomihime_game_link_sdk.services import (
    PlayerDeviceResult,
    PlayerExchangeFieldsResult,
    PlayerExchangeResult,
    PlayerReferenceField,
)
from .player_delivery import distinct_fields
from .player_fields import MAX_SIGNED_RECEIPT_BYTES


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def permitted_inputs(claims):
    data = claims.get("exchange_inputs")
    if type(data) is not dict or set(data) != {"session", "cookie"}:
        raise ValueError("issuer did not authorize live exchange")
    for values in data.values():
        if (
            type(values) is not list
            or len(values) > 8
            or any(
                type(v) is not str or not re.fullmatch("[0-9a-f]{64}", v)
                for v in values
            )
            or len(set(values)) != len(values)
        ):
            raise ValueError("invalid live exchange grant")
    return data


def verify_cookie_applications(claims, delivery, inputs):
    """A grant binds all inputs to one template, or explicitly binds each input."""
    single = "cookie_application_sha256" in claims
    multiple = "cookie_applications" in claims
    if not delivery.bind_cookie_application:
        if single or multiple:
            raise ValueError("unregistered application binding")
        return
    if single == multiple:
        raise ValueError("expected exactly one application binding")
    if single:
        application = claims["cookie_application_sha256"]
        if type(application) is not str or not re.fullmatch(
            "[a-f0-9]{64}", application
        ):
            raise ValueError("invalid application binding")
        return
    entries = claims["cookie_applications"]
    if (
        type(entries) is not dict
        or not entries
        or set(entries) != set(inputs["cookie"])
    ):
        raise ValueError("application bindings must cover precisely the cookie inputs")
    for entry in entries.values():
        if (
            type(entry) is not dict
            or set(entry) != {"sha256", "device_enrollment"}
            or type(entry["sha256"]) is not str
            or not re.fullmatch("[a-f0-9]{64}", entry["sha256"])
            or type(entry["device_enrollment"]) is not bool
            or entry["device_enrollment"]
            and not delivery.device_enrollment
        ):
            raise ValueError("invalid per-input application binding")


def outcome(claims, operation, kind, schema=None, projection=None):
    result = claims.get("exchange_result")
    if (
        type(result) is not dict
        or set(result)
        != (
            {
                "operation",
                "parent",
                "code",
                "fields",
                "account_alias",
                "territory",
                "kind",
            }
            | ({"profile_id", "profile"} if projection else set())
            if schema
            else {"operation", "parent", "code", "reference"}
        )
        or result["operation"] != operation
        or type(result["parent"]) is not str
        or not re.fullmatch("[0-9a-f]{64}", result["parent"])
    ):
        raise ValueError("unverified exchange result")
    if schema is not None:
        if result["territory"] != schema.territory or result["kind"] != kind:
            raise ValueError("unverified field exchange target")
        return (projection or schema).result(result, claims)
    code, value = result["code"], result["reference"]
    if type(code) is int and -(2**31) <= code < 0 and value is None:
        return PlayerExchangeResult(code)
    prefix = "(?:v2_)?ygls1_" if kind == "session" else "yglc1_"
    if (
        type(code) is not int
        or code != 0
        or type(value) is not str
        or not re.fullmatch(prefix + "[0-9a-f]{64}", value)
    ):
        raise ValueError("unverified exchange result")
    return PlayerExchangeResult(0, value)


DEVICE_STAGES = ("device_register", "device_login", "device_save")


def verified_device_profile(claims, delivery):
    """Require separate issuer approval for a single session and device profile."""
    if "device_profile" not in claims:
        return None
    profile = claims["device_profile"]
    if (
        not delivery.stored_device_profiles
        or type(profile) is not dict
        or set(profile) - {"initialize_sha256"}
        != {"session_sha256", "profile_sha256", "fingerprint_sha256"}
        or "initialize_sha256" in profile
        and (
            not delivery.initialize_stored_fingerprint
            or profile["fingerprint_sha256"] is not None
        )
        or any(
            type(value) is not str or not re.fullmatch("[0-9a-f]{64}", value)
            for key, value in profile.items()
            if key != "fingerprint_sha256" or value is not None
        )
        or claims["exchange_inputs"]["cookie"] != [profile["session_sha256"]]
    ):
        raise ValueError("invalid stored device grant")
    return profile


def device_input(profile):
    return digest(
        "device-profile-v1:"
        + profile["session_sha256"]
        + ":"
        + profile["profile_sha256"]
    )


def initialized_device(result, operation):
    """A standalone device receipt grants no account or session reference."""
    if (
        type(result) is not dict
        or set(result) != {"operation", "parent", "code", "metadata"}
        or result["operation"] != operation
        or type(result["parent"]) is not str
        or not re.fullmatch("[a-f0-9]{64}", result["parent"])
        or type(result["metadata"]) is not dict
        or set(result["metadata"])
        != {"device_id", "fingerprint", "seed_id", "seed_time"}
    ):
        raise ValueError("invalid standalone device receipt")
    return validate_contract(PlayerDeviceResult(result["code"], **result["metadata"]))


def device_chain(result, operation_for, stages, fingerprint, previous=None):
    """Only a signed extension of this session's cookie receipt can advance."""
    if type(result) is not dict:
        raise ValueError("invalid device receipt")
    initialized = "initialization" in result
    if set(result) - {"initialization"} != {
        "operation",
        "parent",
        "reference",
        "codes",
        "metadata",
    }:
        raise ValueError("invalid device receipt")
    codes, metadata = result["codes"], result["metadata"]
    if (
        type(codes) is not list
        or not 1 <= len(codes) <= len(stages)
        or initialized != (stages[len(codes) - 1] == "device_initialize")
        or result["operation"] != operation_for(stages[len(codes) - 1])
        or type(result["reference"]) is not str
        or not re.fullmatch("yglc1_[0-9a-f]{64}", result["reference"])
        or type(metadata) is not dict
        or set(metadata) != {"device_id", "fingerprint", "seed_id", "seed_time"}
        or previous is not None
        and (
            result["reference"] != previous["reference"]
            or codes[:-1] != previous.get("codes", [])
            or metadata != previous.get("metadata", metadata)
        )
    ):
        raise ValueError("invalid device chain")
    fresh = metadata
    if initialized:
        fresh = result["initialization"]
        if (
            type(fresh) is not dict
            or set(fresh) != set(metadata)
            or fresh["device_id"] != metadata["device_id"]
        ):
            raise ValueError("initialization changed the enrolled device")
    results = [
        validate_contract(
            PlayerDeviceResult(code, **(fresh if i == len(codes) - 1 else metadata))
        )
        for i, code in enumerate(codes)
    ]
    if fingerprint is not None and not hmac.compare_digest(
        fingerprint, digest(results[0].fingerprint)
    ):
        raise ValueError("issuer changed the stored device fingerprint")
    return results


async def request_receipt(config, token, target, check, reserve):
    """Look up the operation, then fence any actual submission at the transport."""
    endpoint = config.issuer.rstrip("/") + config.policy.delivery.exchange_path
    trace = aiohttp.TraceConfig()

    async def check_transport(session, context, params):
        await check()
        if context.trace_request_ctx == "exchange":
            await reserve()

    trace.on_request_headers_sent.append(check_transport)
    async with aiohttp.ClientSession(
        cookie_jar=aiohttp.DummyCookieJar(),
        trust_env=False,
        auto_decompress=False,
        timeout=aiohttp.ClientTimeout(total=5),
        trace_configs=[trace],
    ) as client:

        async def post(action, **extra):
            await check()
            async with client.post(
                endpoint,
                ssl=config.tls,
                allow_redirects=False,
                headers={"Authorization": "Bearer " + token},
                json={"action": action, **target, **extra},
                trace_request_ctx=action,
            ) as response:
                if (
                    response.status != 200
                    or response.content_type != "application/json"
                ):
                    raise ValueError("unconfirmed exchange")
                raw = bytearray()
                async for chunk in response.content.iter_chunked(4096):
                    if len(raw) + len(chunk) > 8192:
                        raise ValueError("invalid issuer outcome")
                    raw.extend(chunk)
                return json.loads(raw, object_pairs_hook=distinct_fields)

        state = await post("status")
        if (
            type(state) is dict
            and set(state) == {"permit"}
            and type(state["permit"]) is str
            and re.fullmatch("[A-Za-z0-9_-]{32,128}", state["permit"])
        ):
            state = await post("exchange", permit=state["permit"])
        if (
            type(state) is not dict
            or set(state) != {"receipt"}
            or type(state["receipt"]) is not str
            or len(state["receipt"]) > MAX_SIGNED_RECEIPT_BYTES
            or not re.fullmatch(
                "[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+\\.[A-Za-z0-9_-]+", state["receipt"]
            )
        ):
            raise ValueError("unconfirmed exchange")
        return state["receipt"]


async def exchange(
    auth,
    invocation,
    source_id,
    *,
    account_id,
    kind,
    input_sha256,
    fields=False,
    device=False,
    profile_id=None,
):
    from .authorization import AuthorizationPermissionError
    from .player_issuer import BoundPlayerIssuer

    verifier = auth._player_verifier(source_id)
    if not isinstance(verifier, BoundPlayerIssuer) or auth._secret_store is None:
        raise AuthorizationPermissionError()
    policy = verifier.policy
    role_kind = getattr(policy.delivery, "role_exchange", None)
    standalone = role_kind == "device_initialize"
    if (
        source_id != policy.source_id
        or invocation.module_id != policy.module_id
        or invocation.capability_id != policy.capability_id
        or not getattr(policy.delivery, "exchange_path", None)
        or type(account_id) is not str
        or not re.fullmatch("[0-9]{1,32}", account_id)
        or type(kind) is not str
        or (
            kind not in (*DEVICE_STAGES, "device_initialize")
            if device
            else kind not in {"cookie", "session"}
        )
        or device
        and (fields or not (standalone or policy.delivery.device_enrollment))
        or type(input_sha256) is not str
        or not re.fullmatch("[0-9a-f]{64}", input_sha256)
    ):
        raise AuthorizationPermissionError()

    role_profile = role_kind and policy.delivery.exchange_profile is not None
    if role_kind and (
        role_kind != kind
        or device != standalone
        or bool(fields) != role_profile
        or (profile_id is not None) != role_profile
    ):
        raise AuthorizationPermissionError()

    projection = None
    if profile_id is not None:
        projection = policy.delivery.exchange_profile
        if (
            projection is None
            or type(profile_id) is not str
            or profile_id != projection.name
            or kind != "session"
            or not fields
            or device
        ):
            raise AuthorizationPermissionError()
    schema = projection.fields if projection else policy.delivery.exchange_fields
    if schema is not None and schema.kind != kind:
        schema = None
    if schema is not None and not fields:
        raise AuthorizationPermissionError()

    def project(result):
        if not fields or schema is not None:
            return result
        items = (
            (
                PlayerReferenceField(
                    kind,
                    2 if result.reference.startswith("v2_") else 1,
                    result.reference,
                ),
            )
            if result.code == 0
            else ()
        )
        return PlayerExchangeFieldsResult(result.code, items)

    async def current():
        return await auth.require_player_read_grant(
            invocation, source_scope=policy.scope, credential_field=policy.field
        )

    grant = await current()

    async def check():
        if await current() != grant:
            raise AuthorizationPermissionError()

    ref = grant.secret_ref
    old_owner = SecretOwner(
        grant.principal_id, policy.module_id, policy.field, ref.operation_id
    )
    raw = await auth._secret_store.read(ref, owner=old_owner)
    await check()
    if type(raw) is not bytes or grant.account_id != account_id:
        raise AuthorizationPermissionError()
    try:
        token = raw.decode("ascii")
        claims = verifier.grant_claims(grant, token)
    except Exception:
        raise AuthorizationPermissionError() from None

    # A role exchange never rotates the owner credential. Keep the outer
    # binding in the operation id and submit only the approved inner selector.
    approved = input_sha256
    applications = claims.get("cookie_applications")
    if policy.delivery.bind_cookie_application and kind == "cookie":
        # Validate the application even for a cached receipt. The issuer and
        # subsequent device operations use the original session selector.
        for candidate in claims["exchange_inputs"]["cookie"]:
            bound = json.dumps(
                [
                    "cookie-application-v1",
                    account_id,
                    candidate,
                    applications[candidate]["sha256"]
                    if applications is not None
                    else claims["cookie_application_sha256"],
                ],
                separators=(",", ":"),
            )
            if hmac.compare_digest(digest(bound), input_sha256):
                approved = input_sha256 = candidate
                break
        else:
            raise AuthorizationPermissionError()
    elif standalone:
        # The caller has no account credential yet. Only the issuer can
        # authorize the subject, exact role, region and application template.
        approved = claims["device_input_sha256"]
        bound = json.dumps(
            [
                "role-device-v1",
                account_id,
                claims["role_id"],
                claims["region"],
                approved,
            ],
            separators=(",", ":"),
        )
        if not hmac.compare_digest(digest(bound), input_sha256):
            raise AuthorizationPermissionError()
    elif role_kind:
        (approved,) = (
            claims["profile_consent"]["inputs"]
            if role_profile
            else claims["exchange_inputs"][kind]
        )
        bound = json.dumps(
            [
                "role-exchange-v1",
                kind,
                account_id,
                claims["role_id"],
                claims["region"],
                claims["credential_sha256"],
                approved,
            ],
            separators=(",", ":"),
        )
        if not hmac.compare_digest(digest(bound), input_sha256):
            raise AuthorizationPermissionError()
    if projection:
        consent = projection.consent(claims)
        if consent is None or approved not in consent["inputs"]:
            raise AuthorizationPermissionError()

    profile = claims.get("device_profile")
    if device and applications is not None:
        source = profile["session_sha256"] if profile else input_sha256
        if source not in applications or not applications[source]["device_enrollment"]:
            raise AuthorizationPermissionError()
    fingerprint = profile["fingerprint_sha256"] if profile else None
    stages = DEVICE_STAGES[1:] if fingerprint else DEVICE_STAGES
    device_selector = device_input(profile) if profile else input_sha256
    selectors = dict.fromkeys(stages, device_selector)
    if profile and "initialize_sha256" in profile:
        stages = (*stages, "device_initialize")
        selectors["device_initialize"] = profile["initialize_sha256"]
    if (
        device
        and not standalone
        and (
            kind not in stages or not hmac.compare_digest(selectors[kind], input_sha256)
        )
    ):
        raise AuthorizationPermissionError()

    # One business exchange per login grant, operation and original input.
    # Covers concurrent commands, process restart and delivery lost after CAS.
    def operation_for(action):
        selector = input_sha256
        if action in stages:
            selector = selectors[action]
        elif device and action == "cookie" and profile:
            selector = profile["session_sha256"]
        return digest(
            json.dumps(
                [
                    grant.grant_id,
                    claims["nonce"],
                    policy.scope,
                    account_id,
                    action,
                    *([profile_id] if projection else []),
                    selector,
                ],
                ensure_ascii=True,
                separators=(",", ":"),
            )
        )

    operation = operation_for(kind)
    previous = claims.get("exchange_result")
    if policy.delivery.device_enrollment and type(previous) is dict:
        if kind == "cookie" and profile and input_sha256 != profile["session_sha256"]:
            raise AuthorizationPermissionError()
        if previous.get("operation") in {operation_for(k) for k in stages}:
            chain = device_chain(previous, operation_for, stages, fingerprint)
            if kind == "cookie":
                return PlayerExchangeResult(0, previous["reference"])
            if device and stages.index(kind) < len(chain):
                return chain[stages.index(kind)]
    if standalone and previous is not None:
        return initialized_device(previous, operation)
    if device and not standalone:
        index = stages.index(kind)
        predecessor = stages[index - 1] if index else "cookie"
        if type(previous) is not dict or previous.get("operation") != operation_for(
            predecessor
        ):
            raise AuthorizationPermissionError()
        if kind == "device_initialize" and any(previous["codes"]):
            raise AuthorizationPermissionError()
        if not index and outcome(claims, operation_for("cookie"), "cookie").code != 0:
            raise AuthorizationPermissionError()
    if type(previous) is dict and previous.get("operation") == operation:
        return project(outcome(claims, operation, kind, schema, projection))
    selector = profile["session_sha256"] if device and profile else approved
    if (
        not standalone
        and not projection
        and not any(
            hmac.compare_digest(selector, value)
            for value in claims["exchange_inputs"]["cookie" if device else kind]
        )
    ):
        raise AuthorizationPermissionError()
    target = {
        "operation": operation,
        "account": account_id,
        "kind": kind,
        "input_sha256": approved,
        "source": source_id,
        "module": policy.module_id,
        "capability": policy.capability_id,
        "contract": policy.scope,
        "purpose": verifier.config.scope,
        "parent": digest(token),
    }
    if schema is not None:
        target["territory"] = schema.territory
        target["result_format"] = "fields-v1"
        if projection:
            target.update(profile_id=profile_id, result_format="profile-v1")
    staged = None
    try:

        async def reserve():
            attempt = secrets.token_hex(16)
            try:
                fresh = await auth._grants.reserve_player_exchange(
                    grant, operation, attempt
                )
            except BaseException:
                # This callback still holds the request's header write. Release
                # only this attempt if SQLite committed before cancellation.
                await auth._grants.cancel_unsent_player_exchange(operation, attempt)
                raise
            if not fresh:
                raise SourceHttpError("outcome_unknown")

        receipt = await request_receipt(verifier.config, token, target, check, reserve)
        await check()
        fresh = verifier._verified_claims(receipt, claims["nonce"])
        if standalone:
            result = initialized_device(fresh["exchange_result"], operation)
        elif device:
            chain = device_chain(
                fresh["exchange_result"], operation_for, stages, fingerprint, previous
            )
            if (
                len(chain) != index + 1
                or fresh["exchange_inputs"] != claims["exchange_inputs"]
            ):
                raise ValueError("issuer changed the device operation")
            result = chain[-1]
        else:
            result = outcome(fresh, operation, kind, schema, projection)
        if (
            fresh["exchange_result"]["parent"] != target["parent"]
            or fresh["exp"] > claims["exp"]
            or fresh.get("cookie_application_sha256")
            != claims.get("cookie_application_sha256")
            or fresh.get("cookie_applications") != applications
            or fresh.get("device_profile") != profile
            or fresh.get("device_input_sha256") != claims.get("device_input_sha256")
            or fresh.get("profile_consent") != claims.get("profile_consent")
            or (projection or role_kind)
            and fresh["exchange_inputs"] != claims["exchange_inputs"]
            or any(fresh.get(k) != claims.get(k) for k in ("sub", "role_id", "region"))
            or policy.delivery.exchange_fields is not None
            and fresh.get("exchange_account_alias")
            != claims.get("exchange_account_alias")
            or (role_kind or kind != "cookie" or result.code != 0)
            and (
                fresh["credential_sha256"] != claims["credential_sha256"]
                or fresh.get("session_sha256") != claims.get("session_sha256")
            )
        ):
            raise ValueError("issuer changed the exchange authority")
        for next_kind, values in fresh["exchange_inputs"].items():
            granted = set(claims["exchange_inputs"][next_kind])
            if next_kind == "cookie" and result.code == 0:
                if schema is not None:
                    granted.update(
                        digest(item.reference)
                        for item in result.fields
                        if item.purpose == "session"
                    )
                elif kind == "session" and not result.reference.startswith("v2_"):
                    # A versioned session requires a pre-authorized, complete
                    # selector. Its bare reference cannot expand cookie access.
                    granted.add(digest(result.reference))
            if not set(values) <= granted:
                raise ValueError("issuer changed the exchange authority")
        # A definite device refusal still advances the confirmed sequence.
        # None of these receipts can change resource credentials or role scope.
        if not device and result.code != 0:
            return project(result)
        staged = SecretOwner(
            grant.principal_id,
            policy.module_id,
            policy.field,
            claims["nonce"] + "." + secrets.token_hex(16),
        )
        stored = await auth._secret_store.put(receipt.encode("ascii"), owner=staged)
        await check()
        successor = replace(
            grant,
            secret_ref=stored.secret_ref,
            expires_at=datetime.fromtimestamp(fresh["exp"], UTC),
        )
        committed = await auth._grants.rotate_grant(
            successor, expected_revision=grant.revision
        )
        # The successful CAS transfers ownership of the staged reference.
        # Later cancellation or revocation cannot turn it back into a draft.
        staged = None
        if await current() != committed:
            raise AuthorizationPermissionError()
        await verifier.recover_failed_attempt(
            old_owner, ValueError("superseded exchange receipt")
        )
        if await current() != committed:
            raise AuthorizationPermissionError()
        return project(result)
    except BaseException as failure:
        if staged is not None:
            await verifier.recover_failed_attempt(staged, failure)
        if isinstance(failure, Exception) and not isinstance(failure, PermissionError):
            raise SourceHttpError("outcome_unknown") from None
        raise
