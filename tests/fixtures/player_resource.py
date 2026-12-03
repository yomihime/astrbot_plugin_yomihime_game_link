"""Cooperating loopback publisher with its own role sessions and consent store."""

import hashlib
import json
import time
from urllib.parse import urlencode

import jwt
from aiohttp import web

from .player_session import RoleSessionPeer


class ResourcePeer(RoleSessionPeer):
    def confirmation(self, sid, account, *, sessions=True, resources=True):
        code = super().confirmation(sid, account, sessions=sessions)
        if resources:
            self.codes[code][1]["resource_forms"] = [
                {"path": r.path}
                if r.mode == "account-status"
                else {
                    "path": r.path,
                    "region": self.region,
                    "role_id": self.roles[account],
                }
                for r in self.policy.delivery.resources
            ]
        return code

    def _expected_wire(self, account, resource):
        token, device, _ = self.known[account]
        headers = {
            "source": self.policy.delivery.source_label,
            "User-Agent": self.expected_user_agent,
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
        }
        if resource.mode == "account-status":
            headers.update(token=token, devCode=device, version=resource.value)
            form = []
        else:
            headers.update(did=device, devCode=self.client_metadata)
            headers["b-at"] = self.session_values[account]
            form = [
                ["gameId", resource.value],
                ["serverId", self.region],
                ["roleId", self.roles[account]],
            ]
            if resource.mode == "role-widget":
                headers["token"] = token
                form = [["type", "2"], ["sizeType", "1"]] + form
        raw = [
            "player-resource-form-v1",
            resource.path,
            headers.get("token"),
            device,
            headers["devCode"],
            headers.get("b-at"),
        ]
        digest = hashlib.sha256(
            json.dumps(raw, ensure_ascii=True, separators=(",", ":")).encode()
        ).hexdigest()
        return headers, form, digest

    async def issue(self, request):
        target = await request.json()
        resource = self.policy.delivery.resource(target["path"])
        if not resource:
            return await super().issue(request)
        claims = jwt.decode(
            request.headers["Authorization"].removeprefix("Bearer "),
            self.key.public_key(),
            algorithms=["EdDSA"],
            issuer=self.config.issuer,
            audience="https://" + self.expected_host,
        )
        account = claims["sub"]
        if resource.mode != "account-status" and account not in self.session_values:
            raise web.HTTPForbidden()
        headers, form, digest = self._expected_wire(account, resource)
        entry = {"path": resource.path}
        if resource.mode != "account-status":
            entry.update(role_id=self.roles[account], region=self.region)
        expected = dict(
            nonce=target["nonce"],
            client_id=self.config.client_id,
            source=self.policy.source_id,
            module=self.policy.module_id,
            capability=self.policy.capability_id,
            purpose=self.config.scope,
            contract=self.policy.scope,
            method="POST",
            origin="https://" + self.expected_host,
            path=resource.path,
            query=[],
            form=form,
            account=account,
            credential_sha256=digest,
        )
        if (
            target != expected
            or claims["read_contract"] != self.policy.scope
            or claims["scope"] != self.config.scope
            or claims["client_id"] != self.config.client_id
            or entry not in claims.get("resource_forms", [])
        ):
            raise web.HTTPForbidden()
        body = dict(
            target=target,
            expires_at=int(time.time()) + 25,
            token=self.known[account][0],
            device=self.known[account][1],
        )
        if resource.mode != "account-status":
            body.update(session=headers["b-at"], client_metadata=headers["devCode"])
        self.pending[
            resource.path, headers["devCode"], headers.get("token"), headers.get("b-at")
        ] = (account, form, headers)
        self.receipts.append(("resource_material", account, resource.path))
        return web.json_response(body)

    async def resource(self, request):
        resource = self.policy.delivery.resource(request.path)
        if not resource:
            return await super().resource(request)
        key = (
            request.path,
            request.headers.get("devCode"),
            request.headers.get("token"),
            request.headers.get("b-at"),
        )
        confirmed = self.pending.pop(key, None)
        if confirmed is None:
            raise web.HTTPForbidden()
        account, form, headers = confirmed
        protected = {
            "cookie",
            "authorization",
            "token",
            "did",
            "devcode",
            "b-at",
            "version",
        }
        actual = {n.lower() for n in request.headers}
        if (
            request.url.host != self.expected_host
            or request.query_string
            or request.method != "POST"
            or actual & protected != {n.lower() for n in headers} & protected
            or any(request.headers.getall(k, []) != [v] for k, v in headers.items())
            or await request.read() != urlencode([tuple(x) for x in form]).encode()
        ):
            raise web.HTTPForbidden()
        self.requests.append(
            dict(
                path=request.path, account=account, headers_match=True, form_match=True
            )
        )
        self.received.set()
        await self.release.wait()
        if self.fail_status:
            return web.Response(status=self.fail_status)
        return self.resource_reply(account, resource.path)

    def resource_reply(self, account, path):
        return web.json_response({"code": 200, "data": {"test": True}})
