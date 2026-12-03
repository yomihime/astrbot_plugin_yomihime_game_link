"""Trusted loopback publisher for the fixed account-form integration fixture."""

import hashlib
import secrets
import time

import jwt
from aiohttp import web
from ygl_test_subject.services.player_form import credential_digest

from tests.fixtures.player_delivery import PlayerPeer

PATH = "/gamer/role/list"
SOURCE = "role_catalog"
UA = "TestPublisher/1.0"
HOST = "roles.example.test"


# This fixture stands in for the enrolled publisher. Only its enrollment registry
# supplies material; the module receives and compares no raw credentials.
class FormPeer(PlayerPeer):
    region = "test-server"
    expected_host = HOST
    expected_user_agent = UA

    def __init__(self, *args):
        super().__init__(*args)
        # These role identifiers exist only for this loopback server instance.
        self.roles = {
            subject: str(slot * 100_000_000 + secrets.randbelow(100_000_000))
            for slot, subject in enumerate(("91", "92"), start=1)
        }
        self.known = {
            "91": (secrets.token_urlsafe(32), secrets.token_hex(16), ("3", "2")),
            "92": (secrets.token_urlsafe(32), secrets.token_hex(16), ("3",)),
            "93": (secrets.token_urlsafe(32), "3", ("3",)),
        }
        self.requests = []
        self.body_hashes = []

    def confirmation(self, sid, account):
        token, device, granted = self.known[account]
        code = secrets.token_urlsafe(32)
        self.codes[code] = (
            sid,
            {
                "sub": account,
                "form_choices": list(granted),
                "credential_sha256": credential_digest(token, device),
            },
        )
        return code

    async def issue(self, request):
        target = await request.json()
        claims = jwt.decode(
            request.headers["Authorization"].removeprefix("Bearer "),
            self.key.public_key(),
            algorithms=["EdDSA"],
            issuer=self.config.issuer,
            audience="https://" + self.policy.host,
        )
        subject = claims["sub"]
        token, device, granted = self.known[subject]
        form = target["form"]
        if not (
            len(form) == 1
            and form[0][0] == "gameId"
            and form[0][1] in granted
            and form[0][1] in claims["form_choices"]
        ):
            raise web.HTTPForbidden()
        expect = {
            "nonce": target["nonce"],
            "client_id": self.config.client_id,
            "source": self.policy.source_id,
            "module": self.policy.module_id,
            "capability": self.policy.capability_id,
            "purpose": self.config.scope,
            "contract": self.policy.scope,
            "method": "POST",
            "origin": "https://" + self.policy.host,
            "path": PATH,
            "form": form,
            "query": [],
            "account": subject,
            "credential_sha256": credential_digest(token, device),
        }
        if (
            target != expect
            or claims["credential_sha256"] != expect["credential_sha256"]
            or claims["read_contract"] != expect["contract"]
            or claims["scope"] != expect["purpose"]
            or claims["client_id"] != expect["client_id"]
        ):
            raise web.HTTPForbidden()
        self.pending[(token, form[0][1])] = (device, subject)
        self.receipts.append(("material", subject, form[0][1]))
        return web.json_response(
            {
                "target": target,
                "expires_at": int(time.time()) + 30,
                "token": token,
                "device": device,
            }
        )

    async def resource(self, request):
        wire = await request.read()
        choice = next((v for v in ("2", "3") if wire == f"gameId={v}".encode()), None)
        token = request.headers.get("token")
        pending = self.pending.pop((token, choice), None)
        if not pending:
            raise web.HTTPForbidden()
        device, subject = pending
        if (
            request.method != "POST"
            or request.url.host != self.expected_host
            or request.path != PATH
            or request.query_string
            or request.headers.getall("devCode", []) != [device]
            or request.headers.getall("token", []) != [token]
            or request.headers.getall("source", []) != ["ios"]
            or request.headers.getall("User-Agent", []) != [self.expected_user_agent]
            or request.headers.getall("Content-Type", [])
            != ["application/x-www-form-urlencoded; charset=utf-8"]
            or request.cookies
            or request.headers.get("Authorization")
        ):
            raise web.HTTPForbidden()
        self.requests.append(
            {
                "account": subject,
                "form": wire.decode(),
                "device_match": True,
                "token_match": True,
                "static_headers_match": True,
                "path": request.path,
                "query": False,
            }
        )
        self.received.set()
        await self.release.wait()
        roles = []
        if choice == "3":
            owner = ({"91": 2, "92": 4}[subject], self.roles[subject])
            roles.append(
                {
                    "id": 1,
                    "userId": owner[0],
                    "gameId": 3,
                    "serverId": self.region,
                    "roleId": owner[1],
                    "roleName": "测试旅人",
                }
            )
        response = web.json_response({"code": 200, "data": roles})
        self.body_hashes.append(hashlib.sha256(response.body).hexdigest())
        return response
