"""Fixed account form dispatched via real command admission, grants, and loopback TLS."""

import asyncio
import sys
import unittest

from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
from ygl_test_subject.services.player_form import PlayerAccountForm, credential_digest
from ygl_test_subject.services.player_source import PlayerReadPolicy

from tests.fixtures.player_delivery import player_peer
from tests.fixtures.player_form import HOST, PATH, SOURCE, UA, FormPeer
from tests.host.test_astrbot_runtime import _Event
from tests.integration import test_player_core_ingress as ingress


class FormIngress(unittest.IsolatedAsyncioTestCase):
    peer_class = FormPeer
    prepare = ingress.CoreIngress.prepare
    enable = ingress.CoreIngress.enable

    async def test_fixed_form_signed_choices_and_revocation(self):
        await self.exercise_form(HOST, UA)

    async def test_publisher_supplies_its_own_public_wire_contract(self):
        class AlternatePublisher(FormPeer):
            expected_host = "alternate.example.test"
            expected_user_agent = "AlternatePublisher/2.0"

        self.peer_class = AlternatePublisher
        await self.exercise_form(
            AlternatePublisher.expected_host, AlternatePublisher.expected_user_agent
        )

    async def exercise_form(self, host, user_agent):
        policy = PlayerReadPolicy(
            ingress.OWNER,
            SOURCE,
            host,
            PATH,
            "status",
            delivery=PlayerAccountForm(PATH, "gameId", ("3", "2"), user_agent, "ios"),
        )
        transport = AioHttpTransport()
        self.addAsyncCleanup(transport.close)
        async with player_peer(policy, peer_class=self.peer_class) as peer:
            digests = {
                sub: credential_digest(token, device)
                for sub, (token, device, _) in peer.known.items()
            }

            def transform(src):
                program = src.decode().replace(
                    "        del services",
                    "        global SERVICES\n        SERVICES=services",
                )
                program += "\nimport json,hashlib\nfrom yomihime_game_link_sdk import HttpRequest, PlayerReadExpectation\nOBS=[]\nBODY_HASHES=[]\n"
                return program.replace(
                    "        del context, parameters",
                    """
        action=parameters['action']
        try:
            if action=='begin':
                result=await SERVICES.accounts.begin_login(context)
            elif action=='confirm':
                result=bool(await SERVICES.accounts.confirm_player_login(context,parameters['sid'],parameters['code']))
            elif action=='revoke':
                await SERVICES.accounts.revoke(context,await SERVICES.accounts.status(context))
                result=True
            else:
                scope=await SERVICES.scopes.bind(context)
                expected=PlayerReadExpectation(None,DIGESTS[parameters['sid']],form_choice=parameters['code'])
                response=await scope.http.fetch_player(HttpRequest('role_catalog','/gamer/role/list','POST'),expected=expected)
                BODY_HASHES.append(hashlib.sha256(response.body).hexdigest())
                result=json.loads(response.body)
        except Exception as exc:
            result='denied:'+type(exc).__name__
        OBS.append(result)
""".replace("DIGESTS", repr(digests)),
                ).encode()

            receiver = await self.prepare(transform, peer.config, transport)

            async def send(who, action, **kwargs):
                ev = _Event("FriendMessage", message="/ygl minimal status")
                ev.sender = ev.conversation = who
                obs = sys.modules[
                    type(
                        self.core.registry.snapshot()
                        .module(ingress.OWNER)
                        .handlers.capabilities["status"]
                    ).__module__
                ].OBS
                await self.core.invoke_command(
                    ingress.OWNER,
                    "status",
                    dict(action=action, **kwargs),
                    ingress=receiver.make(ev),
                )
                return obs[-1]

            async def get(who, sub, game):
                return await send(who, "read", sid=sub, code=game)

            # Bob is only granted game 3. Alice is explicitly granted both.
            self.assertEqual(await get("alice", "91", "3"), "denied:SourceHttpError")
            for who, sub in (("alice", "91"), ("bob", "92")):
                sid = await send(who, "begin")
                self.assertIs(
                    await send(
                        who, "confirm", sid=sid, code=peer.confirmation(sid, sub)
                    ),
                    True,
                )
            alice_role = {
                "id": 1,
                "userId": 2,
                "gameId": 3,
                "serverId": "test-server",
                "roleId": peer.roles["91"],
                "roleName": "测试旅人",
            }
            self.assertEqual(
                await get("alice", "91", "3"), {"code": 200, "data": [alice_role]}
            )
            self.assertEqual(await get("alice", "91", "2"), {"code": 200, "data": []})
            self.assertEqual(
                await get("bob", "92", "3"),
                {
                    "code": 200,
                    "data": [dict(alice_role, userId=4, roleId=peer.roles["92"])],
                },
            )
            self.assertEqual(await get("bob", "92", "2"), "denied:SourceHttpError")
            self.assertEqual(
                peer.receipts,
                [
                    ("material", "91", "3"),
                    ("material", "91", "2"),
                    ("material", "92", "3"),
                ],
            )
            self.assertEqual(
                [(r["account"], r["form"]) for r in peer.requests],
                [("91", "gameId=3"), ("91", "gameId=2"), ("92", "gameId=3")],
            )
            peer.received.clear()
            peer.release.clear()
            pending = asyncio.create_task(get("alice", "91", "2"))
            try:
                await asyncio.wait_for(peer.received.wait(), 4)
                self.assertIs(await send("alice", "revoke"), True)
                peer.release.set()
                self.assertEqual(await pending, "denied:SourceHttpError")
            finally:
                peer.release.set()
                await asyncio.gather(pending, return_exceptions=True)
            self.assertEqual(await get("alice", "91", "3"), "denied:SourceHttpError")
            self.assertEqual(len(peer.requests), 4)
            self.assertEqual(len(peer.receipts), 4)
            # The issuer owns a separate deliberately short legacy enrollment.
            # Even an attested one-character device cannot become a wire credential.
            sid = await send("charlie", "begin")
            self.assertIs(
                await send(
                    "charlie", "confirm", sid=sid, code=peer.confirmation(sid, "93")
                ),
                True,
            )
            self.assertEqual(await get("charlie", "93", "3"), "denied:SourceHttpError")
            self.assertEqual(len(peer.requests), 4)
            self.assertEqual(peer.receipts[-1], ("material", "93", "3"))
            handler = (
                self.core.registry.snapshot()
                .module(ingress.OWNER)
                .handlers.capabilities["status"]
            )
            self.assertEqual(
                sys.modules[type(handler).__module__].BODY_HASHES, peer.body_hashes[:3]
            )
            self.observations = {
                "short_attested_device": {
                    "length": 1,
                    "issuer_material_fetches": 1,
                    "resource_requests": 0,
                },
                "exact_business_body_hashes": peer.body_hashes[:3],
                "wire": peer.requests,
                "issuer_requests": peer.receipts,
                "initial_without_grant": 0,
                "ungranted_selector_reads": 0,
                "during_revoke_resource_requests": 1,
                "during_revoke_returned": False,
                "post_revoke_requests": 0,
                "module_submitted_account_id": False,
            }
