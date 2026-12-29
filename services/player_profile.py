"""Bounded profile disclosure coupled to a confirmed issuer session."""

import hashlib
import json
import re
from dataclasses import dataclass, replace

from ..core.contracts.services import check_PlayerExchangeFieldsResult
from .player_fields import PlayerExchangeSchema


def _name(value):
    return type(value) is str and re.fullmatch("[a-z][a-z0-9_]{0,47}", value)


def _scalar(value):
    return (
        type(value) is str
        and len(value) <= 256
        and (not value or value.isprintable())
        or type(value) is int
        and -(2**31) <= value < 2**31
    )


@dataclass(frozen=True, slots=True)
class PlayerExchangeProfile:
    """Consent binds the exact data, session selectors and field policy."""

    name: str
    territory: str
    subject: str
    alias: str
    attributes: tuple[str, ...] = ()
    collection: str | None = None
    item_keys: tuple[str, ...] = ()

    @property
    def fields(self):
        return PlayerExchangeSchema(
            self.territory, "session", ("session",), account_alias=True
        )

    def __post_init__(self):
        if (
            not _name(self.name)
            or type(self.attributes) is not tuple
            or type(self.item_keys) is not tuple
            or len(self.item_keys) > 8
            or (self.collection is None) != (not self.item_keys)
        ):
            raise ValueError("invalid profile policy")
        keys = (self.subject, self.alias, *self.attributes)
        if self.collection is not None:
            keys += (self.collection,)
        if (
            len(keys) > 32
            or not all(_name(k) for k in (*keys, *self.item_keys))
            or len(set(keys)) != len(keys)
            or len(set(self.item_keys)) != len(self.item_keys)
        ):
            raise ValueError("invalid profile fields")
        self.fields.contract()

    def contract(self):
        return [
            "issuer-profile-v1",
            self.name,
            self.fields.contract(),
            self.subject,
            self.alias,
            sorted(self.attributes),
            self.collection,
            sorted(self.item_keys),
        ]

    def consent(self, claims):
        grant = claims.get("profile_consent")
        if grant is None:
            return None
        if (
            type(grant) is not dict
            or set(grant) != {"inputs", "sha256", "alias"}
            or type(grant["alias"]) is not str
            or not re.fullmatch("[A-Za-z0-9_-]{1,64}", grant["alias"])
            or type(grant["inputs"]) is not list
            or not 1 <= len(grant["inputs"]) <= 8
            or any(
                type(item) is not str or not re.fullmatch("[0-9a-f]{64}", item)
                for item in [*grant["inputs"], grant["sha256"]]
            )
            or len(set(grant["inputs"])) != len(grant["inputs"])
            or any(
                set(grant["inputs"]).intersection(values)
                for values in claims["exchange_inputs"].values()
            )
        ):
            raise ValueError("invalid profile consent")
        return grant

    def result(self, receipt, claims):
        grant = self.consent(claims)
        if grant is None or receipt["profile_id"] != self.name:
            raise ValueError("unapproved profile")
        result = self.fields.result(receipt, {"exchange_account_alias": grant["alias"]})
        data = receipt["profile"]
        if result.code < 0:
            if data is not None:
                raise ValueError("unexpected rejected profile")
            return result
        if (
            result.account_alias != grant["alias"]
            or type(data) is not dict
            or data.get(self.subject) != claims["sub"]
            or data.get(self.alias) != grant["alias"]
            or any(
                key not in (self.subject, self.alias, *self.attributes)
                or not _scalar(value)
                for key, value in data.items()
                if key != self.collection
            )
        ):
            raise ValueError("unapproved profile data")
        if self.collection in data:
            rows = data[self.collection]
            if (
                type(rows) is not list
                or len(rows) > 8
                or any(
                    type(row) is not dict
                    or set(row) != set(self.item_keys)
                    or not all(_scalar(value) for value in row.values())
                    for row in rows
                )
            ):
                raise ValueError("invalid profile collection")
        encoded = json.dumps(
            data, ensure_ascii=True, sort_keys=True, separators=(",", ":")
        )
        if hashlib.sha256(encoded.encode("ascii")).hexdigest() != grant["sha256"]:
            raise ValueError("profile consent changed")
        result = replace(result, profile_json=encoded)
        check_PlayerExchangeFieldsResult(result)
        return result
