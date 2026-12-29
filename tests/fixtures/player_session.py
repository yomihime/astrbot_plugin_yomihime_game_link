"""Loopback-only publisher supporting explicit, per-role session issuance."""

import secrets
import time

import jwt
from aiohttp import web
from ygl_test_subject.services.player_form import role_session_digest

from tests.fixtures.player_form import FormPeer

SESSION_PATH = "/aki/roleBox/requestToken"


class RoleSessionPeer(FormPeer):
    region = "test-server"
    client_address = "192.0.2.10"

    def __init__(self, *args):
        super().__init__(*args)
        self.session_values = {}
        self.fail_status = None
        self.reply_factory = None

    @property
    def client_metadata(self):
        return f"{self.client_address}, {self.expected_user_agent}"

    def confirmation(self, sid, account, *, sessions=True):
        code = super().confirmation(sid, account)
        if sessions:
            token, device, _ = self.known[account]
            self.codes[code][1]["role_sessions"] = [
                {
                    "role_id": self.roles[account],
                    "region": self.region,
                    "credential_sha256": role_session_digest(
                        token, device, self.client_metadata
                    ),
                }
            ]
        return code

    async def issue(self, request):
        target = await request.json()
        if target["path"] == self.policy.delivery.account_path:
            return await super().issue(request)
        claims = jwt.decode(
            request.headers["Authorization"].removeprefix("Bearer "),
            self.key.public_key(),
            algorithms=["EdDSA"],
            issuer=self.config.issuer,
            audience="https://" + self.policy.host,
        )
        account = claims["sub"]
        token, device, _ = self.known[account]
        digest = role_session_digest(token, device, self.client_metadata)
        role = self.roles[account]
        expected = {
            "nonce": target["nonce"],
            "client_id": self.config.client_id,
            "source": self.policy.source_id,
            "module": self.policy.module_id,
            "capability": self.policy.capability_id,
            "purpose": self.config.scope,
            "contract": self.policy.scope,
            "method": "POST",
            "origin": "https://" + self.policy.host,
            "path": self.policy.delivery.session_path,
            "query": [],
            "form": [["serverId", self.region], ["roleId", role]],
            "account": account,
            "credential_sha256": digest,
        }
        if (
            target != expected
            or claims["scope"] != expected["purpose"]
            or claims["read_contract"] != expected["contract"]
            or claims["client_id"] != expected["client_id"]
            or {"role_id": role, "region": self.region, "credential_sha256": digest}
            not in claims.get("role_sessions", [])
        ):
            raise web.HTTPForbidden()
        self.pending[token, role] = (device, account)
        self.receipts.append(("session_material", account, role))
        return web.json_response(
            dict(
                target=target,
                expires_at=int(time.time()) + 25,
                token=token,
                device=device,
                client_metadata=self.client_metadata,
            )
        )

    async def resource(self, request):
        if request.path == self.policy.delivery.account_path:
            return await super().resource(request)
        token = request.headers.get("token")
        form = await request.post()
        role = form.get("roleId")
        pair = self.pending.pop((token, role), None)
        if not pair:
            raise web.HTTPForbidden()
        device, account = pair
        expected_headers = {
            "token": token,
            "devCode": self.client_metadata,
            "did": device,
            "source": self.policy.delivery.source_label,
            "b-at": "",
            "User-Agent": self.expected_user_agent,
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        }
        if (
            request.method != "POST"
            or request.path != self.policy.delivery.session_path
            or request.url.host != self.expected_host
            or request.query_string
            or request.cookies
            or "Authorization" in request.headers
            or list(form.items())
            != [("serverId", self.region), ("roleId", self.roles[account])]
            or any(
                request.headers.getall(k, []) != [v]
                for k, v in expected_headers.items()
            )
        ):
            raise web.HTTPForbidden()
        self.requests.append(
            dict(path=request.path, account=account, role=role, headers_match=True)
        )
        self.received.set()
        await self.release.wait()
        if self.fail_status:
            return web.Response(status=self.fail_status)
        self.session_values[account] = secrets.token_urlsafe(32)
        if self.reply_factory:
            return self.reply_factory(account)
        return web.json_response(
            {"code": 200, "data": {"accessToken": self.session_values[account]}}
        )
