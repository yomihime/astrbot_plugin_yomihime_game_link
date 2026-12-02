"""Host-reviewed POST form for account-wide, read-only publisher resources."""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass

from ..yomihime_game_link_sdk.services import PlayerReadExpectation

# Only these reviewed wire fields can carry issuer material. Module input never
# supplies these names or values. New secret layouts require host-side review.
CREDENTIAL_HEADERS = ("token", "devCode")
CONTENT_TYPE = "application/x-www-form-urlencoded; charset=utf-8"


def credential_digest(token, device):
    wire = json.dumps(
        ["player-form-v1", token, device], separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(wire.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class PlayerAccountForm:
    account_path: str
    parameter: str
    choices: tuple[str, ...]
    user_agent: str
    source_label: str

    def __post_init__(self):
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

    def wire_material(self, body, expected):
        token, device = body["token"], body["device"]
        if (
            type(token) is not str
            or not re.fullmatch(r"[a-zA-Z0-9._~+=/-]{16,1024}", token)
            or type(device) is not str
            or len(device) not in (32, 36, 40)
            or not re.fullmatch(r"[a-zA-Z0-9:_.-]+", device)
            or not hmac.compare_digest(
                credential_digest(token, device), expected.credential_sha256
            )
        ):
            raise ValueError("issuer form material does not match enrolled input")
        headers = (
            ("User-Agent", self.user_agent),
            ("source", self.source_label),
            ("Content-Type", CONTENT_TYPE),
            (CREDENTIAL_HEADERS[0], token),
            (CREDENTIAL_HEADERS[1], device),
        )
        return headers, (token, device)
