"""Two loopback issuers for distinct declared sources of one owner capability."""

import hashlib
import sys
import unittest
from dataclasses import replace

from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
from ygl_test_subject.services.player_delivery import PlayerDelivery
from ygl_test_subject.services.player_source import PlayerReadPolicy

from tests.fixtures.player_delivery import player_peer
from tests.host.test_astrbot_runtime import _Event
from tests.integration import test_player_core_ingress as single
from tests.modules.minimal.test_formal_chain import OWNER


class SourceSelection(unittest.IsolatedAsyncioTestCase):
    enable = single.CoreIngress.enable
    prepare = single.CoreIngress.prepare

    async def test_two_issuers_same_subject_reopen_and_revoke(self):
        routes = {}
        peers = []
        for source in ("east", "west"):
            policy = PlayerReadPolicy(
                OWNER,
                source,
                source + ".example.test",
                "/profile",
                "status",
                delivery=PlayerDelivery("/profile"),
            )
            peer = await self.enterAsyncContext(
                player_peer(
                    policy,
                    issuer_host=f"identity-{source}.example.test",
                    local_routes=routes,
                )
            )
            peers.append(peer)
        east, west = peers
        credentials = {p.policy.source_id: p.policy.source_id.encode() for p in peers}
        digests = {k: hashlib.sha256(v).hexdigest() for k, v in credentials.items()}

        def program(data):
            text = data.decode().replace(
                "        del services",
                "        global SERVICES\n        SERVICES=services",
            )
            text += "\nfrom yomihime_game_link_sdk import HttpRequest, PlayerReadExpectation\nOBS=[]\nREFS={}\n"
            return text.replace(
                "        del context, parameters",
                """
        action=parameters['action']
        source=parameters.get('path')
        args={'source_id':source} if source else {}
        try:
            if action=='begin':
                value=await SERVICES.accounts.begin_login(context,**args)
            elif action=='confirm':
                value=await SERVICES.accounts.confirm_player_login(context,parameters['sid'],parameters['code'])
                REFS.setdefault((context.actor_id,source),value)
            elif action=='status':
                value=await SERVICES.accounts.status(context,**args)
            elif action=='revoke':
                ref=await SERVICES.accounts.status(context,**args)
                REFS.setdefault((context.actor_id,source),ref)
                await SERVICES.accounts.revoke(context,ref)
                value=True
            elif action=='stale':
                await SERVICES.accounts.revoke(context,REFS[(context.actor_id,source)])
                value=True
            else:
                scope=await SERVICES.scopes.bind(context)
                expected=PlayerReadExpectation('91',DIGESTS[parameters.get('code',source)])
                response=await scope.http.fetch_player(HttpRequest(source,'/profile'),expected=expected)
                value=response.status_code
        except Exception as exc:
            value='denied:'+type(exc).__name__
        OBS.append(value)
""".replace("DIGESTS", repr(digests)),
            ).encode()

        transport = AioHttpTransport()
        self.addAsyncCleanup(transport.close)
        receiver = await self.prepare(
            program, east.config, transport, other_issuers=(west.config,)
        )

        async def send(actor, action, **kwargs):
            event = _Event("FriendMessage", message="/ygl minimal status")
            event.sender = event.conversation = actor
            handler = (
                self.core.registry.snapshot()
                .module(OWNER)
                .handlers.capabilities["status"]
            )
            obs = sys.modules[type(handler).__module__].OBS
            n = len(obs)
            await self.core.invoke_command(
                OWNER,
                "status",
                dict(action=action, **kwargs),
                ingress=receiver.make(event),
            )
            self.assertEqual(len(obs), n + 1)
            return obs[-1]

        def denied(result):
            self.assertIsInstance(result, str)
            self.assertTrue(result.startswith("denied:"), str(type(result)))

        for choice in ({}, {"path": "missing"}):
            denied(await send("first", "begin", **choice))
        # Start both before confirming either to cover independent pending generations.
        sids = {
            p.policy.source_id: await send("first", "begin", path=p.policy.source_id)
            for p in peers
        }
        grants = {}
        wrong = west.confirm(sids["east"], "91", credentials["west"])
        attempts = [len(peer.login_attempts) for peer in peers]
        denied(
            await send("first", "confirm", sid=sids["east"], code=wrong, path="west")
        )
        self.assertEqual(
            [attempts[0] + 1, attempts[1]], [len(peer.login_attempts) for peer in peers]
        )
        self.assertIn(wrong, west.codes)
        for peer in peers:
            source = peer.policy.source_id
            sid = sids[source]
            code = peer.confirm(sid, "91", credentials[source])
            denied(await send("second", "confirm", sid=sid, code=code, path=source))
            self.assertIn(code, peer.codes)
            grants[source] = await send(
                "first", "confirm", sid=sid, code=code, path=source
            )
            self.assertNotIsInstance(grants[source], str)
            self.assertNotIn(code, peer.codes)
        self.assertNotEqual(grants["east"].grant_id, grants["west"].grant_id)
        self.assertIsNone(await send("first", "status"))
        self.assertIsNone(await send("second", "status", path="east"))
        for source in credentials:
            self.assertEqual(grants[source], await send("first", "status", path=source))
            self.assertEqual(await send("first", "fetch", path=source), 200)
            denied(await send("second", "fetch", path=source))
        count = tuple(len(p.receipts) for p in peers)
        denied(await send("first", "fetch", path="east", code="west"))
        self.assertEqual(count, tuple(len(p.receipts) for p in peers))

        pending = await send("first", "begin", path="east")
        code = east.confirm(pending, "91", credentials["east"])
        await self.core.close(timeout=2)
        replacement = replace(
            east.config,
            issuer=west.config.issuer,
            endpoint=west.config.endpoint,
            public_key=west.config.public_key,
            tls=west.config.tls,
        )
        await self.start_core(player_issuers=(replacement, west.config))
        before = [len(peer.login_attempts) for peer in peers]
        denied(await send("first", "confirm", sid=pending, code=code, path="east"))
        self.assertEqual(before, [len(peer.login_attempts) for peer in peers])
        self.assertIsNone(await send("first", "status", path="east"))
        denied(await send("first", "fetch", path="east"))
        self.assertEqual(await send("first", "fetch", path="west"), 200)
        await self.core.close(timeout=2)
        await self.start_core()
        denied(await send("first", "confirm", sid=pending, code=code, path="east"))
        self.assertIn(code, east.codes)
        for source in credentials:
            self.assertEqual(await send("first", "status", path=source), grants[source])
            self.assertEqual(await send("first", "fetch", path=source), 200)
        before = [len(peer.login_attempts) for peer in peers]
        duplicate = await send("first", "begin", path="east")
        self.assertFalse(duplicate.startswith("denied:"))
        self.assertEqual(before, [len(peer.login_attempts) for peer in peers])
        west_pending = await send("second", "begin", path="west")
        self.assertIs(await send("first", "revoke", path="east"), True)
        denied(await send("first", "fetch", path="east"))
        self.assertEqual(await send("first", "fetch", path="west"), 200)
        sid = await send("first", "begin", path="east")
        ref = await send(
            "first",
            "confirm",
            sid=sid,
            code=east.confirm(sid, "91", credentials["east"]),
            path="east",
        )
        self.assertEqual(ref.grant_id, grants["east"].grant_id)
        self.assertGreater(ref.revision, grants["east"].revision)
        denied(await send("first", "stale", path="east"))
        self.assertEqual(await send("first", "fetch", path="east"), 200)
        self.assertEqual(await send("first", "status", path="west"), grants["west"])
        other = await send(
            "second",
            "confirm",
            sid=west_pending,
            code=west.confirm(west_pending, "91", credentials["west"]),
            path="west",
        )
        self.assertNotEqual(other.grant_id, grants["west"].grant_id)
        self.assertEqual(await send("second", "fetch", path="west"), 200)
        await self.core.close(timeout=2)
        await self.start_core()
        self.assertIs(await send("first", "revoke", path="west"), True)
        same_actor_pending = await send("first", "begin", path="west")
        self.assertIs(await send("first", "revoke", path="east"), True)
        ref = await send(
            "first",
            "confirm",
            sid=same_actor_pending,
            code=west.confirm(same_actor_pending, "91", credentials["west"]),
            path="west",
        )
        self.assertEqual(ref.grant_id, grants["west"].grant_id)
        self.assertEqual(await send("first", "fetch", path="west"), 200)
        await self.core.close(timeout=2)
        with self.assertRaisesRegex(ValueError, "approved module policy"):
            await self.start_core(player_issuers=(east.config, east.config))
