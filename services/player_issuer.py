"""Trusted exchange of an opaque confirmation for a nonce-bound JWT access token."""

import asyncio
import json
import re
import secrets
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

import aiohttp
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from ..core.contracts.services import Grant, GrantStatus
from ..core.ports import SecretOwner
from .player_source import PlayerReadPolicy


@dataclass(frozen=True, slots=True)
class PlayerTicketIssuer:
    """Configured by trusted Host composition; the module sees only one-time codes."""

    policy: PlayerReadPolicy
    issuer: str
    endpoint: str
    client_id: str
    scope: str
    public_key: bytes
    tls: ssl.SSLContext | None = None
    delivery_endpoint: str | None = None

    def __post_init__(self):
        origin, url = urlsplit(self.issuer), urlsplit(self.endpoint)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or not re.fullmatch(r"[a-z][a-z0-9.-]*[.][a-z]{2,63}", origin.hostname)
            or origin.path not in ("", "/")
            or origin.username is not None
            or origin.password is not None
            or origin.query
            or origin.fragment
            or (url.scheme, url.netloc) != (origin.scheme, origin.netloc)
            or not re.fullmatch(r"/[A-Za-z0-9_/-]+", url.path)
            or url.query
            or url.fragment
            or len(self.public_key) != 32
            or not all(
                re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", x)
                for x in (self.scope, self.client_id)
            )
        ):
            raise ValueError("invalid player issuer configuration")
        if self.tls is not None and (
            not self.tls.check_hostname or self.tls.verify_mode != ssl.CERT_REQUIRED
        ):
            raise ValueError("issuer requires verified HTTPS")
        needs_server = self.policy.delivery is not None and not getattr(
            self.policy.delivery, "role_exchange", None
        )
        if (self.delivery_endpoint is not None) != needs_server:
            raise ValueError("player delivery requires a configured resource server")
        if self.delivery_endpoint is not None:
            target = urlsplit(self.delivery_endpoint)
            if (
                target.scheme != "https"
                or target.hostname != self.policy.host
                or target.port not in (None, 443)
                or target.username is not None
                or target.password is not None
                or target.query
                or target.fragment
                or not re.fullmatch(r"/[A-Za-z0-9_/-]+", target.path)
            ):
                raise ValueError(
                    "player material must come from the approved resource server"
                )

    def verifier(self, store, grants):
        return BoundPlayerIssuer(self, store, grants)


class BoundPlayerIssuer:
    def __init__(self, config, store, grants):
        # The base host does not require a ticket verifier.
        from jwt import decode

        self.config, self.store, self.policy = config, store, config.policy
        self._grants = grants
        self._decode = decode

    async def __call__(self, session, confirmation):
        cfg = self.config
        if (
            session.source_id != self.policy.source_id
            or session.module_id != self.policy.module_id
            or type(confirmation) is not str
            or not re.fullmatch(r"[A-Za-z0-9_-]{20,160}", confirmation)
        ):
            raise ValueError("invalid player confirmation")
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
            auto_decompress=False,
            timeout=aiohttp.ClientTimeout(total=5),
        ) as client:
            async with client.post(
                cfg.endpoint,
                data={
                    "code": confirmation,
                    "nonce": session.session_id,
                    "client_id": cfg.client_id,
                },
                ssl=cfg.tls,
                allow_redirects=False,
            ) as response:
                if (
                    response.status != 200
                    or response.content_type != "application/json"
                ):
                    raise ValueError("player verification rejected")
                data = bytearray()
                async for chunk in response.content.iter_chunked(4096):
                    if len(data) + len(chunk) > 16384:
                        raise ValueError("player verification rejected")
                    data.extend(chunk)
        body = json.loads(bytes(data))
        token = body["access_token"]
        if (
            body.get("token_type") != "Bearer"
            or type(token) is not str
            or len(token) > 2048
            or not re.fullmatch(
                r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token
            )
        ):
            raise ValueError("player verification rejected")
        claims = self._verified_claims(token, session.session_id)
        if getattr(self.policy.delivery, "exchange_path", None) is not None and (
            "exchange_result" in claims or "private_references" in claims
        ):
            raise ValueError("login cannot preissue an exchange result")
        owner = SecretOwner(
            session.principal_id,
            session.module_id,
            self.policy.field,
            f"{session.session_id}.{secrets.token_hex(16)}",
        )
        return await self._stage_grant(owner, claims, token)

    def _verified_claims(self, token, nonce, *, historical_expiry=None):
        cfg = self.config
        audience = "https://" + self.policy.host
        claims = self._decode(
            token,
            Ed25519PublicKey.from_public_bytes(cfg.public_key),
            algorithms=["EdDSA"],
            issuer=cfg.issuer,
            audience=audience,
            options={
                "require": [
                    "iss",
                    "aud",
                    "exp",
                    "iat",
                    "sub",
                    "nonce",
                    "client_id",
                    "scope",
                ],
                "strict_aud": True,
                "verify_exp": historical_expiry is None,
            },
        )
        if (
            claims["nonce"] != nonce
            or claims["client_id"] != cfg.client_id
            or claims["scope"] != cfg.scope
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", claims["sub"])
            or type(claims["exp"]) is not int
            or (
                historical_expiry is not None
                and claims["exp"] != historical_expiry.timestamp()
            )
            or type(claims["iat"]) is not int
            or not 0 < claims["exp"] - claims["iat"] <= 3600
        ):
            raise ValueError("player verification rejected")
        if self.policy.delivery:
            if (
                claims.get("read_contract") != self.policy.scope
                or not re.fullmatch(r"[0-9]{1,32}", claims["sub"])
                or not re.fullmatch(
                    r"[0-9a-f]{64}", claims.get("credential_sha256", "")
                )
            ):
                raise ValueError("unverified input credential")
        from .player_form import PlayerAccountForm, granted_sessions

        if type(self.policy.delivery) is PlayerAccountForm:
            self.policy.delivery.granted_choices(claims)
            if self.policy.delivery.session_path is not None:
                granted_sessions(claims)
        if self.policy.role_query is not None and (
            not self.policy.delivery
            or self.policy.delivery.role_exchange
            or "role_id" in claims
            or "region" in claims
        ):
            self.policy.role_query.from_claims(claims)
        if getattr(self.policy.delivery, "issuer_references", False) is True:
            from .player_references import issuer_references

            issuer_references(claims)
        if getattr(self.policy.delivery, "exchange_path", None) is not None:
            from .player_live_exchange import permitted_inputs, verified_device_profile

            inputs = permitted_inputs(claims)
            if self.policy.delivery.bind_cookie_application:
                application = claims.get("cookie_application_sha256")
                if type(application) is not str or not re.fullmatch(
                    "[a-f0-9]{64}", application
                ):
                    raise ValueError("missing signed application binding")
            elif "cookie_application_sha256" in claims:
                raise ValueError("unregistered application binding")
            kind = self.policy.delivery.role_exchange
            profile = self.policy.delivery.exchange_profile
            if kind == "device_initialize":
                selector = claims.get("device_input_sha256")
                if (
                    type(selector) is not str
                    or not re.fullmatch("[a-f0-9]{64}", selector)
                    or any(inputs.values())
                    or "session_sha256" in claims
                ):
                    raise ValueError("device initialization requires exclusive consent")
            elif "device_input_sha256" in claims:
                raise ValueError("unregistered device consent")
            elif kind and profile:
                consent = profile.consent(claims)
                if (
                    not consent
                    or len(consent["inputs"]) != 1
                    or consent["alias"] != claims["role_id"]
                    or any(inputs.values())
                ):
                    raise ValueError(
                        "role profile requires a single role-bound consent"
                    )
            elif kind and (
                len(inputs[kind]) != 1 or any(v for k, v in inputs.items() if k != kind)
            ):
                raise ValueError("role exchange requires one approved input")
            verified_device_profile(claims, self.policy.delivery)
            schema = self.policy.delivery.exchange_fields
            if schema is not None:
                schema.login_alias(claims)
            if profile is not None and not kind:
                profile.consent(claims)
            if profile is None and "profile_consent" in claims:
                raise ValueError("unregistered profile policy")
        return claims

    def grant_claims(self, grant, token):
        # Re-check the encrypted ticket with the currently configured issuer.
        # The secret's per-attempt owner preserves the original login nonce.
        nonce, _, attempt = grant.secret_ref.operation_id.rpartition(".")
        if not nonce or not re.fullmatch(r"[a-f0-9]{32}", attempt):
            raise ValueError("invalid player credential ownership")
        claims = self._verified_claims(token, nonce)
        if (
            grant.source_id not in (None, self.policy.source_id)
            or claims["sub"] != grant.account_id
        ):
            raise ValueError("invalid player credential ownership")
        return claims

    async def expired_predecessor(self, grant, now):
        """Identify a historical ticket solely for replacement of its expired row."""
        ref = grant.secret_ref
        if (
            grant.expires_at is None
            or grant.expires_at > now
            or grant.source_id != self.policy.source_id
            or ref is None
            or ref.field != self.policy.field
        ):
            return None
        nonce, _, attempt = ref.operation_id.rpartition(".")
        if not nonce or not re.fullmatch(r"[a-f0-9]{32}", attempt):
            return None
        owner = SecretOwner(
            grant.principal_id, grant.module_id, ref.field, ref.operation_id
        )
        ticket = await self.store.read(ref, owner=owner)
        if ticket is None:
            return None
        try:
            claims = self._verified_claims(
                ticket, nonce, historical_expiry=grant.expires_at
            )
        except Exception:
            return None
        return owner if claims["sub"] == grant.account_id else None

    def grant_query(self, grant, token, *, path=None, expected=None):
        claims = self.grant_claims(grant, token)
        if self.policy.delivery:
            return self.policy.delivery.query(self.policy, path, expected, claims)
        return self.policy.role_query.from_claims(claims)

    async def _stage_grant(self, owner, claims, token):
        try:
            receipt = await self.store.put(token.encode("ascii"), owner=owner)
            return Grant(
                secrets.token_hex(16),
                1,
                owner.principal_id,
                owner.module_id,
                claims["sub"],
                (self.policy.scope,),
                receipt.secret_ref,
                GrantStatus.ACTIVE,
                datetime.fromtimestamp(claims["exp"], UTC),
                self.policy.source_id,
            )
        except BaseException as failure:
            await self.recover_failed_attempt(owner, failure)
            raise

    async def recover_failed_attempt(self, owner, failure):
        """Drain compensating work for only this issuance, even on repeated cancellation."""

        async def recover():
            # A new private operation ID is allocated for every exchange. No other
            # confirmation can obtain its receipt or commit a future grant using it.
            transitions = await self.store.pending(owner)
            if not transitions:
                return
            rows = await self._grants.list_for(owner.principal_id, owner.module_id)
            for transition in transitions:
                if not any(row.secret_ref == transition.secret_ref for row in rows):
                    await self.store.recover(transition, owner=owner)

        cleanup = asyncio.create_task(recover())
        cancelled = None
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as exc:
                cancelled = exc
            except Exception:
                break
        try:
            cleanup.result()
        except Exception:
            # The original ledger keeps the exact private owner on storage errors.
            if isinstance(failure, asyncio.CancelledError) or cancelled is not None:
                cancellation = cancelled or failure
                cancellation.add_note("Player credential cleanup requires recovery.")
                raise cancellation from None
            raise
        if cancelled is not None:
            raise cancelled
