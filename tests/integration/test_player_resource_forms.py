"""Verified command -> real grants -> isolated issuer and protected role resources."""

import asyncio
import sys
import unittest

from aiohttp import web
from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
from ygl_test_subject.services.player_form import PlayerAccountForm, role_session_digest
from ygl_test_subject.services.player_resources import PlayerResourceForm
from ygl_test_subject.services.player_source import PlayerReadPolicy

from tests.fixtures.player_delivery import player_peer
from tests.fixtures.player_form import HOST, PATH, SOURCE, UA
from tests.fixtures.player_resource import ResourcePeer
from tests.fixtures.player_session import SESSION_PATH
from tests.host.test_astrbot_runtime import _Event
from tests.integration import test_player_core_ingress as ingress


class ResourceForms(unittest.IsolatedAsyncioTestCase):
    prepare = ingress.CoreIngress.prepare
    enable = ingress.CoreIngress.enable

    async def test_scoped_expiry_and_complete_reads(self):
        routes = (
            PlayerResourceForm("/login", "account-status", "3.5.0"),
            PlayerResourceForm("/refresh", "role-data", "3"),
            PlayerResourceForm("/base", "role-data", "3"),
            PlayerResourceForm("/daily", "role-widget", "3"),
        )
        form = PlayerAccountForm(
            PATH, "gameId", ("3", "2"), UA, "ios", SESSION_PATH, routes
        )
        policy = PlayerReadPolicy(
            ingress.OWNER, SOURCE, HOST, SESSION_PATH, "status", delivery=form
        )

        class Publisher(ResourcePeer):
            invalid = False

            def resource_reply(self, account, path):
                if path == "/refresh" and self.invalid:
                    self.invalid = False
                    return web.json_response({"code": 10903, "data": None})
                return super().resource_reply(account, path)

        transport = AioHttpTransport()
        self.addAsyncCleanup(transport.close)
        async with player_peer(policy, peer_class=Publisher) as peer:
            token, device, _ = peer.known["91"]
            values = {
                "token": token,
                "did": device,
                "meta": peer.client_metadata,
                "role": peer.roles["91"],
                "region": peer.region,
                "session_digest": role_session_digest(
                    token, device, peer.client_metadata
                ),
            }

            def transform(src):
                code = src.decode().replace(
                    "        del services", "        global S\n        S=services"
                )
                code += (
                    "\nimport json,hashlib\nfrom yomihime_game_link_sdk import HttpRequest,PlayerReadExpectation\nOBS=[]\nV="
                    + repr(values)
                    + "\n"
                )
                return code.replace(
                    "        del context, parameters",
                    """
        action=parameters["action"]
        if action=="revoke":
            await S.accounts.revoke(context,await S.accounts.status(context))
            result=True
        elif action=="begin": result=await S.accounts.begin_login(context)
        elif action=="confirm": result=bool(await S.accounts.confirm_player_login(context,parameters["sid"],parameters["code"]))
        else:
            result=[]
            session=None
            for path in action.split(','):
                role,region=V["role"],V["region"]
                wrong=path=="/wrongprevious"
                if wrong: path="/base"
                if path==SESSION_PATH:
                    digest=V["session_digest"]
                else:
                    account=path=="/login"
                    if account: role=region=None
                    args=["player-resource-form-v1",path,V["token"] if account or path=="/daily" else None,
                          V["did"],V["did"] if account else V["meta"],None if account else ("unexpected-session" if wrong else session)]
                    digest=hashlib.sha256(json.dumps(args,separators=(",",":")).encode()).hexdigest()
                try:
                    scope=await S.scopes.bind(context)
                    reply=await scope.http.fetch_player(HttpRequest(SOURCE,path,"POST"),
                        expected=PlayerReadExpectation(None,digest,role,region))
                    body=json.loads(reply.body)
                    if path==SESSION_PATH: session=body["data"]["accessToken"]
                    result.append(body["code"])
                except Exception as exc:
                    result.append(getattr(exc,"code",type(exc).__name__))
        OBS.append(result)
""".replace("SESSION_PATH", repr(SESSION_PATH)).replace("SOURCE", repr(SOURCE)),
                ).encode()

            receiver = await self.prepare(transform, peer.config, transport)
            handler = (
                self.core.registry.snapshot()
                .module(ingress.OWNER)
                .handlers.capabilities["status"]
            )
            obs = sys.modules[type(handler).__module__].OBS

            async def send(who, action, **args):
                ev = _Event("FriendMessage", message="/ygl minimal status")
                ev.sender = ev.conversation = who
                await self.core.invoke_command(
                    ingress.OWNER,
                    "status",
                    dict(action=action, **args),
                    ingress=receiver.make(ev),
                )
                return obs[-1]

            for who, sub, resources in (
                ("alice", "91", True),
                ("bob", "92", True),
                ("guest", "91", False),
            ):
                sid = await send(who, "begin")
                self.assertTrue(
                    await send(
                        who,
                        "confirm",
                        sid=sid,
                        code=peer.confirmation(sid, sub, resources=resources),
                    )
                )
            self.assertEqual(await send("guest", "/login"), ["credentials_unavailable"])
            self.assertEqual(await send("bob", "/refresh"), ["credentials_unavailable"])
            self.assertFalse(peer.requests)
            peer.invalid = True
            actions = [
                "/login",
                "/login",
                SESSION_PATH,
                "/refresh",
                SESSION_PATH,
                "/refresh",
                "/base",
                "/daily",
                SESSION_PATH,
            ]
            self.assertEqual(
                await send("alice", ",".join(actions)),
                [200, 200, 200, 10903, 200, 200, 200, 200, "request_rejected"],
            )
            self.assertEqual([r["path"] for r in peer.requests], actions[:-1])
            peer.fail_status = 503
            self.assertEqual(
                await send("alice", "/login,/login"),
                ["upstream_error", "request_rejected"],
            )
            self.assertEqual(len(peer.requests), 9)
            peer.fail_status = None
            self.assertEqual(
                await send("alice", "/not-registered"), ["request_rejected"]
            )
            self.assertEqual(
                await send("alice", "/wrongprevious"), ["credentials_unavailable"]
            )
            self.assertEqual(len(peer.requests), 9)
            peer.received.clear()
            peer.release.clear()
            pending = asyncio.create_task(send("alice", "/login"))
            try:
                await asyncio.wait_for(peer.received.wait(), 4)
                self.assertTrue(await send("alice", "revoke"))
            finally:
                peer.release.set()
            self.assertEqual(await pending, ["request_rejected"])
            self.assertEqual(await send("alice", "/login"), ["credentials_unavailable"])
            self.assertEqual(len(peer.requests), 10)
