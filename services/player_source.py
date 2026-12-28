"""Host-approved reads of fixed resources for the current player."""

import hashlib
import json
import re
import time
from dataclasses import dataclass, replace

from ..core.contracts.validation_boundary import validate_contract
from ..core.ports import SecretOwner, validate_module_id
from ..infrastructure.http import CredentialLease
from ..yomihime_game_link_sdk.contexts import (
    InvocationConversationKind,
    InvocationOrigin,
)
from ..yomihime_game_link_sdk.declarations import (
    CapabilityEffect,
    PrivacyFloor,
    SourceDeclaration,
)
from ..yomihime_game_link_sdk.errors import SourceHttpError
from ..yomihime_game_link_sdk.services import HttpRequest, PlayerReadExpectation
from ..yomihime_game_link_sdk.subscriptions import ConversationKind
from .authorization import AuthorizationError
from .player_delivery import PlayerApplicationHeaders, PlayerDelivery, distinct_fields
from .player_form import PlayerAccountForm
from .player_record import PlayerRecord, identifier
from .player_resources import session_outcome


@dataclass(frozen=True, slots=True)
class PlayerQueryField:
    """One bounded, non-identity argument on a verified role GET."""

    name: str
    choices: tuple[str, ...] = ()
    maximum: int | None = None
    optional: bool = False
    wide: bool = False

    def __post_init__(self):
        if (
            type(self.name) is not str
            or not re.fullmatch(r"[a-z][A-Za-z0-9_]{0,31}", self.name)
            or type(self.optional) is not bool
            or type(self.wide) is not bool
            or (self.wide and self.maximum is None)
            or type(self.choices) is not tuple
            or (bool(self.choices) == (self.maximum is not None))
        ):
            raise ValueError("invalid role query field")
        if self.choices:
            if (
                len(self.choices) > 32
                or not all(
                    type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value)
                    for value in self.choices
                )
                or len(set(self.choices)) != len(self.choices)
            ):
                raise ValueError("invalid role query choices")
        elif type(self.maximum) is not int or not 0 <= self.maximum <= (
            2**64 - 1 if self.wide else 2**31 - 1
        ):
            raise ValueError("invalid role query limit")

    def accepts(self, value):
        if type(value) is not str:
            return False
        if self.choices:
            return value in self.choices
        return (
            bool(
                re.fullmatch(
                    r"0|[1-9][0-9]{0,19}" if self.wide else r"0|[1-9][0-9]{0,9}", value
                )
            )
            and int(value) <= self.maximum
        )


@dataclass(frozen=True, slots=True)
class PlayerRoleQuery:
    """Host mapping of a single issuer-attested role and region to query fields."""

    role_parameter: str
    region_parameter: str
    regions: tuple[str, ...]
    fields: tuple[PlayerQueryField, ...] = ()

    def __post_init__(self):
        names = (self.role_parameter, self.region_parameter)
        if (
            not all(
                type(name) is str and re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name)
                for name in names
            )
            or names[0] == names[1]
            or type(self.regions) is not tuple
            or not 1 <= len(self.regions) <= 32
            or not all(
                type(r) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", r)
                for r in self.regions
            )
            or len(set(self.regions)) != len(self.regions)
        ):
            raise ValueError("invalid player role query mapping")

        if (
            type(self.fields) is not tuple
            or len(self.fields) > 8
            or any(type(field) is not PlayerQueryField for field in self.fields)
            or len(set(names).union(field.name.lower() for field in self.fields))
            != 2 + len(self.fields)
        ):
            raise ValueError("invalid role query fields")

    def arguments(self, pairs):
        supplied = dict(pairs)
        if len(supplied) != len(pairs):
            raise ValueError("duplicate role argument")
        ordered = []
        for field in self.fields:
            if field.optional and field.name not in supplied:
                continue
            value = supplied.pop(field.name, None)
            if not field.accepts(value):
                raise ValueError("invalid role argument")
            ordered.append((field.name, value))
        if supplied:
            raise ValueError("unknown role argument")
        return tuple(ordered)

    def from_claims(self, claims):
        role, region = claims.get("role_id"), claims.get("region")
        if (
            type(role) is not str
            or not re.fullmatch(r"[0-9]{1,32}", role)
            or type(region) is not str
            or region not in self.regions
        ):
            raise ValueError("invalid player role claims")
        return ((self.role_parameter, role), (self.region_parameter, region))


@dataclass(frozen=True, slots=True)
class PlayerRoleBody:
    """A role-scoped JSON read with a declared list of IDs or typed records."""

    ids_parameter: str | None = None
    max_items: int = 128
    record: PlayerRecord | None = None
    # Nonempty flags opt in to a host-built GET body. No module bytes or
    # arguments are accepted for these reads.
    get_flags: tuple[tuple[str, bool], ...] = ()

    def contract(self):
        if self.get_flags:
            return ["fixed-role-get-v1", self.get_flags]
        contract = [self.ids_parameter, self.max_items]
        if self.record is not None:
            contract.extend(["record-or-id-v1", self.record.contract()])
        return contract

    def __post_init__(self):
        if type(self.get_flags) is not tuple or len(self.get_flags) > 8:
            raise ValueError("invalid fixed GET fields")
        names = set()
        for pair in self.get_flags:
            if (
                self.ids_parameter is not None
                or type(pair) is not tuple
                or len(pair) != 2
                or type(pair[0]) is not str
                or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", pair[0])
                or type(pair[1]) is not bool
                or pair[0] in names
            ):
                raise ValueError("invalid fixed GET flag")
            names.add(pair[0])
        if self.ids_parameter is not None and (
            type(self.ids_parameter) is not str
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", self.ids_parameter)
        ):
            raise ValueError("invalid role JSON field")
        if self.record is not None and (
            type(self.record) is not PlayerRecord or self.ids_parameter is None
        ):
            raise ValueError("invalid role JSON record policy")
        if type(self.max_items) is not int or not 1 <= self.max_items <= 256:
            raise ValueError("invalid role JSON size")

    def arguments(self, body):
        if self.get_flags:
            if body is not None:
                raise ValueError("fixed GET has no caller body")
            return self.get_flags
        limit = 524288 if self.record is not None else 16384
        if type(body) is not bytes or len(body) > limit:
            raise ValueError("invalid role JSON body")
        values = json.loads(body.decode("utf8"), object_pairs_hook=distinct_fields)
        if type(values) is not dict:
            raise ValueError("expected role JSON object")
        if self.ids_parameter is None and not values:
            return ()
        if set(values) != {self.ids_parameter}:
            raise ValueError("unexpected role JSON fields")
        ids = values[self.ids_parameter]
        if (
            type(ids) is not list
            or len(ids) > self.max_items
            or not all(
                identifier(item)
                or (self.record is not None and self.record.accepts(item))
                for item in ids
            )
        ):
            raise ValueError("invalid role JSON identifiers")
        if self.record and len(json.dumps(values, separators=(",", ":"))) > limit:
            raise ValueError("role JSON serialization exceeds delivery limit")
        return ((self.ids_parameter, tuple(ids)),)


@dataclass(frozen=True, slots=True)
class PlayerRoleResource:
    """A fixed role read sharing the source's issuer, account and device policy."""

    path: str
    query: PlayerRoleQuery
    body: PlayerRoleBody | None = None
    session_headers: PlayerApplicationHeaders | None = None
    session_fields: tuple[str, ...] = ()

    def __post_init__(self):
        if (
            type(self.path) is not str
            or not re.fullmatch(r"/[A-Za-z0-9_./-]*", self.path)
            or type(self.query) is not PlayerRoleQuery
        ):
            raise ValueError("invalid role resource")
        if type(self.session_fields) is not tuple or bool(self.session_fields) != (
            self.session_headers is not None
        ):
            raise ValueError("session profile and cookie fields are required together")
        if self.session_headers is not None and (
            type(self.session_headers) is not PlayerApplicationHeaders
            or self.body is not None
            or any(f.optional or len(f.choices) != 1 for f in self.query.fields)
            or len(self.session_fields) > 8
            or any(
                type(n) is not str
                or not re.fullmatch("[A-Za-z_][A-Za-z0-9_-]{0,47}", n)
                for n in self.session_fields
            )
            or len(set(self.session_fields)) != len(self.session_fields)
        ):
            raise ValueError("invalid role-bound session profile")
        if self.body is not None and (
            type(self.body) is not PlayerRoleBody
            or self.query.fields
            or any(
                name in (self.query.role_parameter, self.query.region_parameter)
                for name, _ in self.body.get_flags
            )
            or self.body.ids_parameter
            in (self.query.role_parameter, self.query.region_parameter)
        ):
            raise ValueError("JSON reads require distinct verified role fields")

    def contract(self):
        return [
            self.path,
            self.query.role_parameter,
            self.query.region_parameter,
            self.query.regions,
            [[f.name, f.choices, f.maximum, f.optional] for f in self.query.fields],
            self.body.contract() if self.body else None,
            *(
                [
                    [
                        "session-get-v1",
                        self.session_fields,
                        self.session_headers.contract(),
                    ]
                ]
                if self.session_headers
                else []
            ),
        ]


@dataclass(frozen=True, slots=True)
class PlayerReadPolicy:
    module_id: str
    source_id: str
    host: str
    path: str
    capability_id: str
    role_query: PlayerRoleQuery | None = None
    delivery: PlayerDelivery | PlayerAccountForm | None = None
    role_body: PlayerRoleBody | None = None
    additional_roles: tuple[PlayerRoleResource, ...] = ()

    def __post_init__(self):
        validate_module_id(self.module_id, "player source module")
        validate_contract(SourceDeclaration(self.source_id, self.host, self.field))
        validate_contract(HttpRequest(self.source_id, self.path))
        if not self.capability_id or not re.fullmatch(r"/[A-Za-z0-9_./-]*", self.path):
            raise ValueError("expected a fixed resource and capability")
        if self.role_query is not None and type(self.role_query) is not PlayerRoleQuery:
            raise TypeError("invalid player role policy")
        if (
            self.role_query
            and self.role_query.fields
            and type(self.delivery) is not PlayerDelivery
        ):
            raise ValueError("role arguments require verified player delivery")
        if self.role_body is not None and (
            type(self.delivery) is not PlayerDelivery or not self.role_query
        ):
            raise ValueError("JSON reads require verified role delivery")
        if self.role_query:
            PlayerRoleResource(self.path, self.role_query, self.role_body)
        if type(self.additional_roles) is not tuple or len(self.additional_roles) > 31:
            raise ValueError("invalid role resource list")
        if self.additional_roles:
            if type(self.delivery) is not PlayerDelivery or not self.role_query:
                raise ValueError("multiple resources require verified role delivery")
            paths = {self.path, self.delivery.account_path, self.delivery.exchange_path}
            for resource in self.additional_roles:
                if (
                    type(resource) is not PlayerRoleResource
                    or resource.path in paths
                    or resource.query.regions != self.role_query.regions
                ):
                    raise ValueError("ambiguous role resource or different regions")
                validate_contract(HttpRequest(self.source_id, resource.path))
                paths.add(resource.path)
        if self.delivery is not None:
            if type(self.delivery) is PlayerAccountForm:
                if self.role_query is not None or self.path != (
                    self.delivery.session_path or self.delivery.account_path
                ):
                    raise ValueError(
                        "account form requires a single unambiguous resource"
                    )
                return
            if type(self.delivery) is not PlayerDelivery:
                raise TypeError("invalid player delivery policy")
            if self.delivery.role_exchange and (
                not self.role_query
                or self.role_query.fields
                or self.role_body
                or self.additional_roles
            ):
                raise ValueError("role exchange excludes resource reads")
            if self.delivery.private_query:
                if not self.role_query or self.role_body or self.additional_roles:
                    raise ValueError("private query requires one role GET")
                self.delivery.private_query.bind(self.role_query)
            elif self.delivery.projection and (
                not self.role_query
                or (
                    self.role_body
                    and (not self.role_body.get_flags or not self.delivery.forward_role)
                )
                or self.additional_roles
                or self.delivery.role_prefix
                != tuple(
                    f.name
                    for f in self.role_query.fields[: len(self.delivery.role_prefix)]
                )
                or any(
                    f.optional or len(f.choices) != 1 for f in self.role_query.fields
                )
            ):
                raise ValueError("projection requires one fixed role GET")
            if (self.path == self.delivery.account_path) != (self.role_query is None):
                raise ValueError("account and role reads require distinct paths")
            if self.delivery.role_headers is not None and self.role_query is None:
                raise ValueError("a role application profile requires a role endpoint")
            if self.delivery.account_path is not None:
                validate_contract(
                    HttpRequest(self.source_id, self.delivery.account_path)
                )

    def role_at(self, path):
        if self.role_query and path == self.path:
            return PlayerRoleResource(self.path, self.role_query, self.role_body)
        return next((r for r in self.additional_roles if r.path == path), None)

    @property
    def field(self):
        return f"credential_{self.source_id}"

    @property
    def scope(self):
        resource = f"GET https://{self.host}{self.path}"
        if self.delivery:
            return self.delivery.scope(self)
        if self.role_query is None:
            return resource
        return (
            f"{resource}?{self.role_query.role_parameter}={{role_id}}"
            f"&{self.role_query.region_parameter}={{region}} [{self.capability_id}]"
        )

    def bind(self, manifest, source):
        capability = next(
            (c for c in manifest.capabilities if c.capability_id == self.capability_id),
            None,
        )
        if (
            source.credential_ref is not None
            or source.authorization_only != bool(self.delivery)
            or source.host != self.host
            or capability is None
            or (
                type(self.delivery) is PlayerAccountForm
                and self.delivery.session_path is not None
                and capability.effect is not CapabilityEffect.WRITE
            )
            or (
                (
                    getattr(self.delivery, "device_enrollment", False)
                    or getattr(self.delivery, "role_exchange", None)
                )
                and capability.effect is not CapabilityEffect.WRITE
            )
            or self.source_id not in capability.required_sources
            or capability.privacy_floor
            not in (PrivacyFloor.PRIVATE, PrivacyFloor.OWNER)
        ):
            raise ValueError(
                "player source does not match a declared private capability and host"
            )
        return validate_contract(
            replace(
                source,
                credential_ref=self.field,
                authorization_only=False,
                max_redirects=0,
                redirect_path_prefixes=(),
            )
        )

    async def acquire(
        self,
        invocation,
        request,
        authorization,
        repositories,
        *,
        owner_command,
        reserve_session=None,
        finish_request=None,
        check_invocation=None,
        expected=None,
        capture_read=None,
    ):
        if getattr(self.delivery, "role_exchange", None):
            raise SourceHttpError("request_rejected")
        role = self.role_at(request.path)
        role_json = role is not None and role.body is not None
        fixed_get = role_json and bool(role.body.get_flags)
        if (
            (invocation.grant_id is None) != owner_command
            or invocation.module_id != self.module_id
            or invocation.capability_id != self.capability_id
            or invocation.origin is not InvocationOrigin.COMMAND
            or invocation.conversation_kind is not InvocationConversationKind.DIRECT
            or invocation.parent_id is not None
            or request.method
            != (
                "POST"
                if (role_json and not fixed_get)
                or type(self.delivery) is PlayerAccountForm
                else "GET"
            )
            or (
                role is None
                and request.path
                not in (
                    self.path,
                    self.delivery.account_path if self.delivery else self.path,
                )
                and not (
                    type(self.delivery) is PlayerAccountForm
                    and self.delivery.resource(request.path)
                )
            )
            or (self.delivery is None) != (expected is None)
            or request.source_id != self.source_id
            or request.headers
            or (request.body is not None and not role_json)
            or (role_json and request.query)
        ):
            raise SourceHttpError("request_rejected")

        arguments = ()
        if role is not None:
            try:
                arguments = (
                    role.body.arguments(request.body)
                    if role_json
                    else role.query.arguments(request.query)
                )
            except (ValueError, RecursionError):
                raise SourceHttpError("request_rejected") from None
        elif request.query:
            raise SourceHttpError("request_rejected")

        async def current(invocation):
            room = await repositories.conversations.current(
                invocation.adapter_id, invocation.conversation_id
            )
            if room is None or room.kind is not ConversationKind.DIRECT:
                raise SourceHttpError("request_rejected")
            try:
                if invocation.grant_id is None:
                    grant = await authorization.require_player_read_grant(
                        invocation, source_scope=self.scope, credential_field=self.field
                    )
                else:
                    grant = await authorization.require_current_grant(invocation)
            except AuthorizationError:
                raise SourceHttpError("credentials_unavailable") from None
            if (
                grant.source_id not in (None, self.source_id)
                or self.scope not in grant.scopes
                or not grant.secret_ref
                or grant.secret_ref.field != self.field
            ):
                raise SourceHttpError("credentials_unavailable")
            return grant

        grant = await current(invocation)
        if (
            type(self.delivery) is PlayerAccountForm
            and type(expected) is PlayerReadExpectation
            and expected.account_id is None
        ):
            # Discovery precedes role selection. Bind the subject from the current
            # verified login; the module only compares its input credential bundle.
            expected = replace(expected, account_id=grant.account_id)
        ref = grant.secret_ref

        async def read_ticket(grant):
            ref = grant.secret_ref
            return await repositories.secret_store.read(
                ref,
                owner=SecretOwner(
                    grant.principal_id, self.module_id, self.field, ref.operation_id
                ),
            )

        material = await read_ticket(grant)
        if (
            getattr(self.delivery, "exchange_profile", None) is not None
            or getattr(self.delivery, "exchange_fields", None) is not None
            or getattr(self.delivery, "device_enrollment", False)
        ):
            from .player_fields import MAX_SIGNED_RECEIPT_BYTES

            valid_material = (
                type(material) is bytes
                and len(material) <= MAX_SIGNED_RECEIPT_BYTES
                and re.fullmatch(
                    rb"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", material
                )
            )
        else:
            valid_material = type(material) is bytes and re.fullmatch(
                rb"[A-Za-z0-9._~+/-]{1,2048}={0,2}", material
            )
        if not valid_material:
            raise SourceHttpError("credentials_unavailable")
        token = material.decode("ascii")

        def verified_query(grant, token):
            if self.delivery:
                pairs = (
                    authorization.player_query_for_grant(
                        self, grant, token, path=request.path, expected=expected
                    )
                    + arguments
                )
                if type(self.delivery) is PlayerDelivery and self.delivery.role_prefix:
                    return self.delivery.order_role_fields(pairs)
                if role_json:
                    return json.dumps(dict(pairs), separators=(",", ":")).encode(
                        "ascii"
                    )
                return pairs
            if self.role_query is None:
                return ()
            try:
                return authorization.player_query_for_grant(self, grant, token)
            except AuthorizationError:
                raise SourceHttpError("credentials_unavailable") from None

        try:
            query = verified_query(grant, token)
        except AuthorizationError:
            raise SourceHttpError("credentials_unavailable") from None

        session_form = (
            type(self.delivery) is PlayerAccountForm
            and request.path == self.delivery.session_path
        )
        resource = (
            self.delivery.resource(request.path)
            if type(self.delivery) is PlayerAccountForm
            else None
        )
        protected = session_form or bool(resource)
        if protected and (
            check_invocation is None
            or reserve_session is None
            or finish_request is None
            or not reserve_session(
                invocation,
                self.source_id,
                expected.role_id,
                expected.region,
                request.path,
            )
        ):
            raise SourceHttpError("request_rejected")

        async def grant_check():
            if protected:
                await check_invocation()
            if (
                await current(invocation) != grant
                or verified_query(grant, token) != query
            ):
                raise SourceHttpError("credentials_unavailable")

        if self.delivery:
            lease, expiry = await authorization.player_material_for_grant(
                self, grant, token, request.path, query, expected, grant_check
            )
        else:
            lease = CredentialLease(
                f"Bearer {token}", grant.revision, ref.token, redactions=(token,)
            )

        if (
            capture_read is not None
            and type(self.delivery) is PlayerDelivery
            and request.method == "GET"
            and not role_json
            and expected is not None
        ):
            # Remember only the identity of the completed read. Never retain a
            # bearer, the one-shot headers, or the transport's lease in a module.
            identity = grant.grant_id, grant.revision, ref.operation_id
            fingerprint = hashlib.sha256(material).digest()

            async def revalidate(context):
                live = await current(context)
                if (
                    live.grant_id,
                    live.revision,
                    live.secret_ref.operation_id,
                ) != identity:
                    # The caller has a valid but different grant. Only a new
                    # checked GET may supply data for this generation.
                    return False
                ticket = await read_ticket(live)
                if (
                    type(ticket) is not bytes
                    or hashlib.sha256(ticket).digest() != fingerprint
                    or await current(context) != live
                ):
                    raise SourceHttpError("credentials_unavailable")
                try:
                    if verified_query(live, ticket.decode("ascii")) != query:
                        raise SourceHttpError("credentials_unavailable")
                except AuthorizationError:
                    raise SourceHttpError("credentials_unavailable") from None
                return time.time() < expiry

            capture_read(revalidate)

        if protected:
            session_value = dict(lease.headers).get("b-at")

            def complete(response):
                finish_request(
                    invocation,
                    self.source_id,
                    expected.role_id,
                    expected.region,
                    request.path,
                    session_form,
                    *session_outcome(response, session_form, session_value),
                )

            lease = replace(lease, completed=complete)

        async def check():
            await grant_check()
            if self.delivery:
                PlayerDelivery.check_expiry(expiry)

        # The public request remains bodyless. Only the exact fields approved
        # by the issuer enter the static lease and transport proof.
        if fixed_get:
            return (
                replace(lease, body_fields=tuple(json.loads(query).items())),
                check,
                (),
            )
        return lease, check, () if lease.private_query else query
