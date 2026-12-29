"""Host-reviewed fixed publisher resource forms under explicit per-player grants."""

import hashlib
import hmac
import ipaddress
import json
import re
from dataclasses import dataclass

from ..yomihime_game_link_sdk.errors import SourceHttpError
from ..yomihime_game_link_sdk.services import HttpResponse, PlayerReadExpectation

MODES = ("account-status", "role-data", "role-widget")


def resource_digest(path, token, device, metadata, session):
    raw = json.dumps(
        ["player-resource-form-v1", path, token, device, metadata, session],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True, slots=True)
class PlayerResourceForm:
    path: str
    mode: str
    value: str

    def __post_init__(self):
        if (
            type(self.path) is not str
            or not re.fullmatch(r"/[A-Za-z0-9_/-]+", self.path)
            or self.mode not in MODES
            or type(self.value) is not str
            or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,3}", self.value)
            or len(self.value) > 16
        ):
            raise ValueError("invalid protected form")

    def query(self, expected, claims):
        if (
            type(expected) is not PlayerReadExpectation
            or expected.form_choice is not None
            or expected.account_id != claims["sub"]
            or type(expected.credential_sha256) is not str
            or not re.fullmatch("[0-9a-f]{64}", expected.credential_sha256)
        ):
            raise ValueError("invalid protected form")
        account = self.mode == "account-status"
        if account:
            if expected.role_id is not None or expected.region is not None:
                raise ValueError("unexpected role")
            query = ()
        else:
            if (
                type(expected.role_id) is not str
                or not re.fullmatch("[0-9]{1,32}", expected.role_id)
                or type(expected.region) is not str
                or not re.fullmatch("[A-Za-z0-9_-]{1,64}", expected.region)
            ):
                raise ValueError("invalid role")
            query = (
                ("gameId", self.value),
                ("serverId", expected.region),
                ("roleId", expected.role_id),
            )
            if self.mode == "role-widget":
                query = (("type", "2"), ("sizeType", "1")) + query
        entries = claims.get("resource_forms")
        wanted = {"path": self.path}
        if not account:
            wanted.update(role_id=expected.role_id, region=expected.region)
        if type(entries) is not list or len(entries) > 32 or wanted not in entries:
            raise ValueError("missing resource consent")
        return query

    def material(self, form, body, expected, enrollment):
        from .player_form import CONTENT_TYPE, credential_digest

        token, device = body["token"], body["device"]
        if (
            type(token) is not str
            or not re.fullmatch("[A-Za-z0-9._~+=/-]{16,1024}", token)
            or type(device) is not str
            or len(device) not in (32, 36, 40)
            or not re.fullmatch("[A-Za-z0-9:_.-]+", device)
            or not hmac.compare_digest(credential_digest(token, device), enrollment)
        ):
            raise ValueError("invalid enrolled account material")
        headers = {
            "User-Agent": form.user_agent,
            "source": form.source_label,
            "Content-Type": CONTENT_TYPE,
        }
        private = [token, device]
        session = None
        metadata = device
        if self.mode == "account-status":
            headers.update(token=token, devCode=device, version=self.value)
        else:
            session, metadata = body["session"], body["client_metadata"]
            if (
                type(session) is not str
                or not re.fullmatch("[A-Za-z0-9._~+/=-]{16,2048}", session)
                or type(metadata) is not str
                or len(metadata) > 320
            ):
                raise ValueError("invalid current role material")
            addr, _, ua = metadata.partition(", ")
            if ua != form.user_agent or "%" in addr:
                raise ValueError("invalid client metadata")
            ipaddress.ip_address(addr)
            headers.update(did=device, devCode=metadata)
            headers["b-at"] = session
            private.extend((metadata, session))
            if self.mode == "role-widget":
                headers["token"] = token
        digest = resource_digest(
            self.path, headers.get("token"), device, metadata, session
        )
        if not hmac.compare_digest(digest, expected.credential_sha256):
            raise ValueError("resource expectation differs")
        return tuple(headers.items()), tuple(private)


def resource_response(response):
    try:
        if not any(
            k.lower() == "content-type"
            and v.partition(";")[0].lower().strip() == "application/json"
            for k, v in response.headers.items()
        ):
            raise ValueError
        raw = json.loads(response.body)
        if type(raw) is not dict or type(raw.get("code")) is not int:
            raise ValueError
        data = raw.get("data")
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                pass
        msg = raw.get("msg", "")
        if type(msg) is not str:
            raise ValueError
        body = json.dumps(
            {"code": raw["code"], "msg": msg, "data": data},
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
        return HttpResponse(
            response.status_code, {"Content-Type": "application/json"}, body
        )
    except (ValueError, TypeError, RecursionError):
        raise SourceHttpError("invalid_response") from None


def session_outcome(response, issuing, used_session):
    """Give the invocation issuer only fingerprints from an accepted response."""
    doc = json.loads(response.body)
    if issuing:
        issued = (doc["data"] or {}).get("accessToken")
        return hashlib.sha256(issued.encode()).digest() if issued else None, None
    if used_session and (
        doc["code"] == 10903
        or doc["msg"] == "\u6570\u636e\u4ee4\u724c\u5df2\u5931\u6548"
    ):
        return None, hashlib.sha256(used_session.encode()).digest()
    return None, None
