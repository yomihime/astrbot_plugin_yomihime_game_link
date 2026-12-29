"""Trusted, finite output contract for one cooperating issuer operation."""

import re
from dataclasses import dataclass

from ..core.contracts.services import check_PlayerExchangeFieldsResult
from ..yomihime_game_link_sdk.services import (
    PlayerExchangeFieldsResult,
    PlayerReferenceField,
)

MAX_SIGNED_RECEIPT_BYTES = 6000


@dataclass(frozen=True, slots=True)
class PlayerExchangeSchema:
    territory: str
    kind: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()
    account_alias: bool = False

    def __post_init__(self):
        if (
            type(self.territory) is not str
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,15}", self.territory)
            or self.kind not in ("cookie", "session")
            or type(self.account_alias) is not bool
            or type(self.required) is not tuple
            or type(self.optional) is not tuple
        ):
            raise ValueError("invalid exchange fields policy")
        purposes = self.required + self.optional
        if (
            self.kind not in self.required
            or len(purposes) > 3
            or any(
                type(p) is not str or p not in ("session", "login", "cookie")
                for p in purposes
            )
            or len(set(purposes)) != len(purposes)
        ):
            raise ValueError("invalid exchange field purposes")

    def contract(self):
        return [
            "private-exchange-fields-v1",
            self.territory,
            self.kind,
            sorted(self.required),
            sorted(self.optional),
            self.account_alias,
        ]

    def login_alias(self, claims):
        alias = claims.get("exchange_account_alias")
        if alias is not None and (
            not self.account_alias
            or type(alias) is not str
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", alias)
        ):
            raise ValueError("invalid issuer account alias")
        return alias

    def result(self, receipt, claims):
        rows = receipt["fields"]
        if (
            type(rows) is not list
            or len(rows) > 3
            or any(
                type(row) is not dict or set(row) != {"purpose", "reference", "version"}
                for row in rows
            )
        ):
            raise ValueError("invalid issuer fields")
        result = PlayerExchangeFieldsResult(
            receipt["code"],
            tuple(PlayerReferenceField(**row) for row in rows),
            receipt["account_alias"],
        )
        check_PlayerExchangeFieldsResult(result)
        if result.code == 0:
            seen = {field.purpose for field in result.fields}
            if not set(self.required) <= seen <= set(self.required + self.optional):
                raise ValueError("unapproved issuer fields")
            if (
                result.account_alias is not None
                and result.account_alias != self.login_alias(claims)
            ):
                raise ValueError("unapproved issuer alias")
        return result
