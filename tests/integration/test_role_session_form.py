"""Real private command grants and loopback TLS for opt-in role-session issuance."""

import asyncio
import hashlib
import json
import sys
import unittest

from aiohttp import web
from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
from ygl_test_subject.services.player_form import PlayerAccountForm, role_session_digest
from ygl_test_subject.services.player_source import PlayerReadPolicy

from tests.fixtures.player_delivery import player_peer
from tests.fixtures.player_form import HOST, PATH, SOURCE, UA
from tests.fixtures.player_session import SESSION_PATH, RoleSessionPeer
from tests.host.test_astrbot_runtime import _Event
from tests.integration import test_player_core_ingress as ingress


class RoleSessions(unittest.IsolatedAsyncioTestCase):
    prepare = ingress.CoreIngress.prepare
    enable = ingress.CoreIngress.enable

    async def test_private_form(self):
        form = PlayerAccountForm(PATH, "gameId", ("3", "2"), UA, "ios", SESSION_PATH)
        policy = PlayerReadPolicy(
            ingress.OWNER, SOURCE, HOST, SESSION_PATH, "status", delivery=form
        )
        transport = AioHttpTransport()
        self.addAsyncCleanup(transport.close)
        async with player_peer(policy, peer_class=RoleSessionPeer) as peer:
            profiles = {
                k: (
                    role_session_digest(*peer.known[k][:2], peer.client_metadata),
                    r,
                    peer.region,
                )
                for k, r in peer.roles.items()
            }

            def transform(src):
                code = src.decode().replace(
                    "        del services", "        global S\n        S=services"
                )
                code += "\nimport json,hashlib\nfrom yomihime_game_link_sdk import HttpRequest, PlayerReadExpectation\nOBS=[]\n"
                code = code.replace(
                    "        del context, parameters",
                    """
        action=parameters['action']
        try:
            if action=='begin':
                val=await S.accounts.begin_login(context)
            elif action=='confirm':
                val=bool(await S.accounts.confirm_player_login(context,parameters['sid'],parameters['code']))
            elif action=='revoke':
                await S.accounts.revoke(context,await S.accounts.status(context))
                val=True
            else:
                digest,role,region=PROFILES[parameters['sid']]
                if action=='wrongregion': region+='x'
                if action=='wrongrole': role+='0'
                if action=='wrongdevice': digest='0'*64
                val=[]
                for _ in range(2 if action=='twice' else 1):
                    scope=await S.scopes.bind(context)
                    try:
                        answer=await scope.http.fetch_player(HttpRequest(SOURCE,PATH,'POST'),
                            expected=PlayerReadExpectation(None,digest,role,region))
                        body=json.loads(answer.body)
                        assert set(body)=={'code','data'} and set(body['data'])=={'accessToken'}
                        assert 'X-Private-Detail' not in answer.headers
                        val.append(hashlib.sha256(json.loads(answer.body)['data']['accessToken'].encode()).hexdigest())
                    except Exception as exc:
                        val.append(getattr(exc,'code',type(exc).__name__))
        except Exception as exc:
            val=type(exc).__name__
        OBS.append(val)
""".replace("PROFILES", repr(profiles))
                    .replace("SOURCE", repr(SOURCE))
                    .replace("PATH", repr(SESSION_PATH)),
                )
                return code.encode()

            receiver = await self.prepare(transform, peer.config, transport)
            handler = (
                self.core.registry.snapshot()
                .module(ingress.OWNER)
                .handlers.capabilities["status"]
            )
            obs = sys.modules[type(handler).__module__].OBS

            async def call(who, action, sid="", code=""):
                ev = _Event("FriendMessage", message="/ygl minimal status")
                ev.sender = ev.conversation = who
                n = len(obs)
                await self.core.invoke_command(
                    ingress.OWNER,
                    "status",
                    dict(action=action, sid=sid, code=code),
                    ingress=receiver.make(ev),
                )
                self.assertGreater(len(obs), n)
                return obs[-1]

            for who, sub, granted in (
                ("alice", "91", True),
                ("bob", "92", False),
                ("carol", "92", True),
            ):
                sid = await call(who, "begin")
                self.assertIs(
                    await call(
                        who,
                        "confirm",
                        sid,
                        peer.confirmation(sid, sub, sessions=granted),
                    ),
                    True,
                )
            for who, action, sub in (
                ("bob", "read", "92"),
                ("alice", "read", "92"),
                ("alice", "wrongregion", "91"),
                ("alice", "wrongrole", "91"),
                ("alice", "wrongdevice", "91"),
            ):
                self.assertEqual(
                    await call(who, action, sub), ["credentials_unavailable"]
                )
            self.assertFalse(peer.receipts)
            for who, sub in (("alice", "91"), ("carol", "92")):
                result = await call(who, "twice", sub)
                digest = hashlib.sha256(peer.session_values[sub].encode()).hexdigest()
                self.assertEqual(result, [digest, "request_rejected"])

            def extra_fields(sub):
                return web.json_response(
                    {
                        "code": 200,
                        "msg": "publisher detail",
                        "data": {
                            "accessToken": peer.session_values[sub],
                            "internal": "publisher only",
                        },
                    },
                    headers={"X-Private-Detail": "discard"},
                )

            peer.reply_factory = extra_fields
            answer = await call("alice", "read", "91")
            self.assertEqual(
                answer, [hashlib.sha256(peer.session_values["91"].encode()).hexdigest()]
            )
            peer.reply_factory = lambda sub: web.json_response(
                {"code": 200, "data": json.dumps({"accessToken": peer.known[sub][0]})}
            )
            self.assertEqual(await call("alice", "read", "91"), ["invalid_response"])
            peer.reply_factory = None
            peer.fail_status = 503
            self.assertEqual(
                await call("alice", "twice", "91"),
                ["upstream_error", "request_rejected"],
            )
            peer.fail_status = None
            peer.release.clear()
            peer.received.clear()
            task = asyncio.create_task(call("alice", "read", "91"))
            try:
                await asyncio.wait_for(peer.received.wait(), 4)
                self.assertIs(await call("alice", "revoke"), True)
            finally:
                peer.release.set()
            self.assertEqual(await task, ["request_rejected"])
            self.assertEqual(
                await call("alice", "read", "91"), ["credentials_unavailable"]
            )
            peer.received.clear()
            peer.release.clear()
            cancelled = asyncio.create_task(call("carol", "read", "92"))
            await asyncio.wait_for(peer.received.wait(), 4)
            before = len(obs)
            cancelled.cancel()
            try:
                with self.assertRaises(asyncio.CancelledError):
                    await cancelled
            finally:
                peer.release.set()
            self.assertEqual(len(obs), before)
            self.assertEqual(len(peer.requests), 7)
            self.assertEqual(len(peer.receipts), 7)
