"""Host-reviewed POST form for account-wide, read-only publisher resources."""

import hashlib
import hmac
import ipaddress
import json
import re
from dataclasses import dataclass

from ..yomihime_game_link_sdk.errors import SourceHttpError
from ..yomihime_game_link_sdk.services import HttpResponse, PlayerReadExpectation
from .player_resources import PlayerResourceForm

# Only these reviewed wire fields can carry issuer material. Module input never
# supplies these names or values. New secret layouts require host-side review.
CREDENTIAL_HEADERS = ("token", "devCode")
CONTENT_TYPE = "application/x-www-form-urlencoded; charset=utf-8"


def credential_digest(token, device):
    wire = json.dumps(
        ["player-form-v1", token, device], separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(wire.encode("ascii")).hexdigest()


def role_session_digest(token, device, client_metadata):
    wire = json.dumps(
        ["player-role-session-v1", token, device, client_metadata],
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(wire.encode("ascii")).hexdigest()


def role_session_response(response):
    """Release the scoped result, omitting private issuer extensions and headers."""
    try:
        if not any(
            name.lower() == "content-type"
            and value.partition(";")[0].strip().lower() == "application/json"
            for name, value in response.headers.items()
        ):
            raise ValueError
        doc = json.loads(response.body)
        code = doc["code"]
        if type(code) is not int:
            raise ValueError
        data = None
        if code in (0, 200):
            payload = doc.get("data")
            if type(payload) is str:
                payload = json.loads(payload)
            token = payload.get("accessToken") if type(payload) is dict else None
            if token is not None and token != "":
                if type(token) is not str or not re.fullmatch(
                    r"[A-Za-z0-9._~+/=-]{16,2048}", token
                ):
                    raise ValueError
                data = {"accessToken": token}
        safe = json.dumps({"code": code, "data": data}, separators=(",", ":")).encode(
            "ascii"
        )
        return HttpResponse(
            response.status_code, {"Content-Type": "application/json"}, safe
        )
    except (ValueError, TypeError, KeyError, RecursionError):
        raise SourceHttpError("invalid_response") from None


def granted_sessions(claims):
    entries = claims.get("role_sessions", [])
    if type(entries) is not list or len(entries) > 8:
        raise ValueError("invalid role session authority")
    result = {}
    for entry in entries:
        if type(entry) is not dict or set(entry) != {
            "role_id",
            "region",
            "credential_sha256",
        }:
            raise ValueError("invalid role session authority")
        role, region, digest = (
            entry["role_id"],
            entry["region"],
            entry["credential_sha256"],
        )
        if (
            type(role) is not str
            or not re.fullmatch(r"[0-9]{1,32}", role)
            or type(region) is not str
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", region)
            or type(digest) is not str
            or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or (role, region) in result
        ):
            raise ValueError("invalid role session authority")
        result[role, region] = digest
    return result


@dataclass(frozen=True, slots=True)
class PlayerAccountForm:
    account_path: str
    parameter: str
    choices: tuple[str, ...]
    user_agent: str
    source_label: str
    session_path: str | None = None
    resources: tuple[PlayerResourceForm, ...] = ()

    def resource(self, path):
        return next((r for r in self.resources if r.path == path), None)

    def __post_init__(self):
        if (
            type(self.resources) is not tuple
            or len(self.resources) > 8
            or any(type(r) is not PlayerResourceForm for r in self.resources)
            or len({r.path for r in self.resources}) != len(self.resources)
            or any(
                r.path in (self.account_path, self.session_path) for r in self.resources
            )
            or self.resources
            and not self.session_path
        ):
            raise ValueError("invalid protected resource policy")
        if self.session_path is not None and (
            type(self.session_path) is not str
            or not re.fullmatch(r"/[A-Za-z0-9_/-]+", self.session_path)
            or self.session_path == self.account_path
        ):
            raise ValueError("invalid role session endpoint")
        if (
            type(self.account_path) is not str
            or not re.fullmatch(r"/[A-Za-z0-9_/-]+", self.account_path)
            or type(self.parameter) is not str
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", self.parameter)
            or type(self.choices) is not tuple
            or not 1 <= len(self.choices) <= 16
            or any(
                type(v) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", v)
                for v in self.choices
            )
            or len(set(self.choices)) != len(self.choices)
            or type(self.source_label) is not str
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", self.source_label)
            or type(self.user_agent) is not str
            or self.user_agent.strip() != self.user_agent
            or not re.fullmatch(r"[\x20-\x7e]{1,256}", self.user_agent)
        ):
            raise ValueError("invalid fixed player form")

    def scope(self, policy):
        contract = [
            policy.module_id,
            policy.source_id,
            policy.capability_id,
            policy.host,
            self.account_path,
            "POST",
            self.parameter,
            sorted(self.choices),
            self.user_agent,
            self.source_label,
            CONTENT_TYPE,
            CREDENTIAL_HEADERS,
        ]
        if self.session_path is not None:
            contract.append(
                [
                    "role-session-v1",
                    self.session_path,
                    "POST",
                    "serverId",
                    "roleId",
                    "token",
                    "did",
                    "devCode",
                    "b-at",
                    "",
                ]
            )
        if self.resources:
            contract.append(
                [
                    "protected-form-v1",
                    sorted((r.path, r.mode, r.value) for r in self.resources),
                ]
            )
        raw = json.dumps(contract, ensure_ascii=True, separators=(",", ":")).encode(
            "ascii"
        )
        return "player-form-v1:" + hashlib.sha256(raw).hexdigest()

    def granted_choices(self, claims):
        choices = claims.get("form_choices")
        if (
            type(choices) is not list
            or not 1 <= len(choices) <= len(self.choices)
            or any(type(v) is not str or v not in self.choices for v in choices)
            or len(set(choices)) != len(choices)
        ):
            raise ValueError("missing issuer form authority")
        return choices

    def query(self, policy, path, expected, claims):
        if (
            type(expected) is PlayerReadExpectation
            and expected.application_sha256 is not None
        ):
            raise ValueError("unexpected application profile for a form")
        resource = self.resource(path)
        if resource:
            return resource.query(expected, claims)
        if self.session_path is not None and path == self.session_path:
            if (
                type(expected) is not PlayerReadExpectation
                or expected.form_choice is not None
                or expected.account_id != claims["sub"]
                or type(expected.region) is not str
                or type(expected.role_id) is not str
                or type(expected.credential_sha256) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", expected.credential_sha256)
            ):
                raise ValueError("unverified role session")
            digest = granted_sessions(claims).get((expected.role_id, expected.region))
            if digest is None or not hmac.compare_digest(
                expected.credential_sha256, digest
            ):
                raise ValueError("unverified role session")
            return (("serverId", expected.region), ("roleId", expected.role_id))
        if (
            path != self.account_path
            or type(expected) is not PlayerReadExpectation
            or type(expected.account_id) is not str
            or expected.account_id != claims["sub"]
            or type(expected.credential_sha256) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", expected.credential_sha256)
            or not hmac.compare_digest(
                expected.credential_sha256, claims["credential_sha256"]
            )
            or expected.role_id is not None
            or expected.region is not None
            or type(expected.form_choice) is not str
            or expected.form_choice not in self.granted_choices(claims)
        ):
            raise ValueError("unverified fixed player form")
        return ((self.parameter, expected.form_choice),)

    def wire_material(self, body, expected, *, session=False):
        token, device = body["token"], body["device"]
        if (
            type(token) is not str
            or not re.fullmatch(r"[a-zA-Z0-9._~+=/-]{16,1024}", token)
            or type(device) is not str
            or len(device) not in (32, 36, 40)
            or not re.fullmatch(r"[a-zA-Z0-9:_.-]+", device)
        ):
            raise ValueError("issuer form material does not match enrolled input")
        if session:
            metadata = body["client_metadata"]
            if type(metadata) is not str or len(metadata) > 320:
                raise ValueError("invalid role client metadata")
            address, _, agent = metadata.partition(", ")
            if agent != self.user_agent or "%" in address:
                raise ValueError("invalid role client metadata")
            ipaddress.ip_address(address)
            digest = role_session_digest(token, device, metadata)
            credentials = (
                ("token", token),
                ("devCode", metadata),
                ("did", device),
                ("b-at", ""),
            )
            private = (token, device, metadata)
        else:
            digest = credential_digest(token, device)
            credentials = tuple(zip(CREDENTIAL_HEADERS, (token, device)))
            private = (token, device)
        if not hmac.compare_digest(digest, expected.credential_sha256):
            raise ValueError("issuer material differs from enrollment")
        headers = (
            ("User-Agent", self.user_agent),
            ("source", self.source_label),
            ("Content-Type", CONTENT_TYPE),
            *credentials,
        )
        return headers, private
