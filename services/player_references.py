"""Resolve only non-bearer references attested by the configured account issuer."""

import hashlib
import hmac
import re


def issuer_references(claims):
    data = claims.get("private_references")
    if (
        type(data) is not dict
        or set(data) != {"ticket_sha256", "session_sha256", "session", "cookie"}
        or any(
            type(data[key]) is not str or not re.fullmatch("[0-9a-f]{64}", data[key])
            for key in ("ticket_sha256", "session_sha256")
        )
    ):
        raise ValueError("missing issuer reference authority")
    for kind, prefix in (("session", "ygls1_"), ("cookie", "yglc1_")):
        if type(data[kind]) is not str or not re.fullmatch(
            prefix + "[0-9a-f]{64}", data[kind]
        ):
            raise ValueError("invalid issuer-private reference")
    return data


def resolve_reference(claims, account_id, kind, input_sha256):
    data = issuer_references(claims)
    if (
        type(account_id) is not str
        or account_id != claims["sub"]
        or type(kind) is not str
        or kind not in ("session", "cookie")
        or type(input_sha256) is not str
        or not re.fullmatch("[0-9a-f]{64}", input_sha256)
    ):
        raise ValueError("invalid issuer reference request")
    expected = (
        (data["ticket_sha256"],)
        if kind == "session"
        else (
            data["session_sha256"],
            hashlib.sha256(data["session"].encode("ascii")).hexdigest(),
        )
    )
    if not any(hmac.compare_digest(input_sha256, value) for value in expected):
        raise ValueError("unverified issuer reference input")
    return data[kind]
