"""Signed local issuer, registered plugin, actual bound SDK and SQLite journals."""

import asyncio
import json
import secrets
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from ygl_test_subject.core.contracts.validation_boundary import validate_contract
from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
from ygl_test_subject.services.player_delivery import (
    PlayerDelivery,
    PlayerExchangeSchema,
)
from ygl_test_subject.services.player_live_exchange import digest
from ygl_test_subject.services.player_profile import PlayerExchangeProfile
from ygl_test_subject.services.player_source import PlayerReadPolicy

from tests.fixtures.player_delivery import player_peer
from tests.fixtures.player_exchange import LiveIssuer
from tests.host.test_astrbot_runtime import _Event
from tests.integration import test_player_core_ingress as ingress_tests
from tests.modules.minimal.test_formal_chain import OWNER
from yomihime_game_link_sdk import PlayerExchangeFieldsResult, PlayerReferenceField


def plugin(source):
    src = source.decode().replace(
        "        del services", "        global SERVICES\n        SERVICES=services"
    )
    return (
        src.replace(
            "        del context, parameters",
            """
        action=parameters['action']
        try:
            bound=await SERVICES.scopes.bind(context)
            if action=='begin': value=await SERVICES.accounts.begin_login(context)
            elif action=='confirm': value=bool(await SERVICES.accounts.confirm_player_login(context,parameters['sid'],parameters['code']))
            elif action=='revoke':
                await SERVICES.accounts.revoke(context,await SERVICES.accounts.status(context)); value=True
            elif action.startswith('device_'):
                value=await bound.http.exchange_player_device('catalog',stage=action[7:],account_id=parameters['sid'],input_sha256=parameters['code'])
            elif action in ('named','wrong_name'):
                value=await bound.http.exchange_player_fields('catalog',kind='session',account_id=parameters['sid'],input_sha256=parameters['code'],profile_id='owner' if action=='named' else 'other')
            elif action=='read':
                from yomihime_game_link_sdk import HttpRequest,PlayerReadExpectation
                reply=await bound.http.fetch_player(HttpRequest('catalog','/cards'),expected=PlayerReadExpectation(parameters['sid'],parameters['code']))
                value=reply.status_code
            else:
                call=bound.http.exchange_player_reference if action in ('scalar','ticket') else bound.http.exchange_player_fields
                value=await call('other' if action=='source' else 'catalog',kind='session' if action.startswith('ticket') else 'cookie',account_id=parameters['sid'],input_sha256=parameters['code'])
        except Exception as exc: value=getattr(exc,'code',type(exc).__name__)
        OBS.append(value)
""",
        )
        + "\nOBS=[]\n"
    ).encode()


class FieldExchangeTests(unittest.IsolatedAsyncioTestCase):
    prepare = ingress_tests.CoreIngress.prepare
    enable = ingress_tests.CoreIngress.enable

    async def setup_issuer(
        self,
        *,
        legacy=False,
        code=0,
        extra_inputs=0,
        devices=False,
        profile=None,
        initialize=False,
        ticket=False,
        disclose=False,
    ):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd())))
        schema = PlayerExchangeSchema(
            "os", "cookie", ("cookie",), ("session", "login"), True
        )
        self.policy = PlayerReadPolicy(
            OWNER,
            "catalog",
            "records.example.test",
            "/cards",
            "status",
            delivery=PlayerDelivery(
                "/cards",
                exchange_path="/exchange",
                exchange_fields=None if legacy else schema,
                exchange_profile=PlayerExchangeProfile(
                    "owner", "cn", "subject", "alias", ("level",), "links", ("label",)
                )
                if disclose
                else None,
                device_enrollment=devices,
                stored_device_profiles=profile is not None,
                initialize_stored_fingerprint=initialize,
            ),
        )
        self.account = str(secrets.randbelow(10**6) + 1)
        self.selector = digest(secrets.token_hex(16))
        self.alias = secrets.token_hex(8)
        self.cookie = ("yglc1_" if legacy else "v2_yglc1_") + secrets.token_hex(32)
        self.issued = 0
        if ticket:
            self.session = "v2_ygls1_" + secrets.token_hex(32)
            self.ticket_input = digest(secrets.token_hex(32))
            self.selector = digest(self.session + ":" + self.alias)
            self.extend_grant = False

        if disclose:
            self.private = dict(
                subject=self.account,
                alias=self.alias,
                level=7,
                links=[dict(label="fixture")],
            )
            self.private_json = json.dumps(
                self.private, sort_keys=True, separators=(",", ":")
            )
            self.named_input = digest(secrets.token_hex(16))

        self.metadata = dict(
            fingerprint=secrets.token_hex(7)[:13],
            device_id=secrets.token_hex(16),
            seed_id=secrets.token_hex(16),
            seed_time="1700000000000",
        )

        self.device_selector = self.selector
        if profile is not None:
            self.profile = {
                "session_sha256": self.selector,
                "profile_sha256": digest("fixture"),
                "fingerprint_sha256": digest(self.metadata["fingerprint"])
                if profile
                else None,
            }
            self.device_selector = digest(
                "device-profile-v1:" + self.selector + ":" + digest("fixture")
            )

        if initialize:
            self.initialize_selector = digest("fresh fingerprint")
            self.profile["initialize_sha256"] = self.initialize_selector
            self.initialized = dict(self.metadata, fingerprint=secrets.token_hex(7))

        def issue(kind, selector, claims):
            if kind.startswith("device_"):
                self.assertTrue(devices)
                fresh = kind == "device_initialize"
                self.assertEqual(
                    selector,
                    self.initialize_selector if fresh else self.device_selector,
                )
                return (
                    0 if initialize else -1,
                    self.initialized if fresh else self.metadata,
                    claims["exchange_inputs"],
                    claims["credential_sha256"],
                )
            if disclose and selector == self.named_input:
                self.assertEqual(kind, "session")
                self.issued += 1
                return (
                    code,
                    dict(
                        fields=[]
                        if code
                        else [
                            dict(purpose="session", version=2, reference=self.session)
                        ],
                        profile=None if code else self.private,
                        account_alias=None if code else self.alias,
                    ),
                    claims["exchange_inputs"],
                    claims["credential_sha256"],
                )
            if ticket and kind == "session":
                self.assertEqual(selector, self.ticket_input)
                inputs = {k: list(v) for k, v in claims["exchange_inputs"].items()}
                if self.extend_grant:
                    inputs["cookie"].append(digest(self.session))
                self.issued += 1
                return 0, self.session, inputs, claims["credential_sha256"]
            self.assertEqual((kind, selector), ("cookie", self.selector))
            self.issued += 1
            fields = [
                dict(purpose="cookie", version=2, reference=self.cookie),
                dict(
                    purpose="login",
                    version=1,
                    reference="ygll1_" + secrets.token_hex(32),
                ),
                dict(
                    purpose="session",
                    version=2,
                    reference="v2_ygls1_" + secrets.token_hex(32),
                ),
            ]
            details = (
                self.cookie
                if legacy
                else dict(
                    fields=fields if code == 0 else [],
                    account_alias=self.alias if code == 0 else None,
                )
            )
            return (
                code,
                details,
                claims["exchange_inputs"],
                digest(self.cookie) if code == 0 else claims["credential_sha256"],
            )

        self.live = LiveIssuer(root / "issuer.db", issue)
        self.peer = await self.enterAsyncContext(
            player_peer(self.policy, configure_app=self.live.configure)
        )
        transport = AioHttpTransport()
        self.addAsyncCleanup(transport.close)
        self.receiver = await self.prepare(plugin, self.peer.config, transport)
        sid = await self.send("begin")
        one_time = self.peer.confirm(sid, self.account, secrets.token_bytes(32))
        claims = self.peer.codes[one_time][1]
        claims["exchange_inputs"] = {
            "session": [self.ticket_input] if ticket else [],
            "cookie": [self.selector]
            + [digest(secrets.token_hex(16)) for _ in range(extra_inputs)],
        }
        if disclose:
            claims["profile_consent"] = dict(
                inputs=[self.named_input],
                sha256=digest(self.private_json),
                alias=self.alias,
            )
        if profile is not None:
            claims["device_profile"] = self.profile
        if not legacy:
            claims["exchange_account_alias"] = self.alias
        self.assertIs(await self.send("confirm", sid=sid, code=one_time), True)

    async def send(self, action, *, who="a", group=False, **parameters):
        event = _Event(
            "GroupMessage" if group else "FriendMessage", message="/ygl minimal status"
        )
        event.sender = event.conversation = who
        if group:
            event.conversation = "fixture-group"
        handler = (
            self.core.registry.snapshot().module(OWNER).handlers.capabilities["status"]
        )
        obs = sys.modules[type(handler).__module__].OBS
        before = len(obs)
        if action not in ("begin", "confirm", "revoke"):
            parameters = {"sid": self.account, "code": self.selector, **parameters}
        await self.core.invoke_command(
            OWNER,
            "status",
            {"action": action, **parameters},
            ingress=self.receiver.make(event),
        )
        return obs[-1] if len(obs) > before else "denied"

    async def test_named_session_requires_independent_consent_and_recovers(self):
        await self.setup_issuer(ticket=True, disclose=True)
        for action, inputs in (
            ("ticket", {}),
            ("ticket_fields", {}),
            ("wrong_name", {}),
            ("named", {"who": "other"}),
            ("named", {"group": True}),
            ("named", {"sid": self.account + "0"}),
            ("named", {"code": self.ticket_input}),
        ):
            with self.subTest(action=action, keys=list(inputs)):
                denial = await self.send(action, **{"code": self.named_input, **inputs})
                self.assertIn(
                    denial, ("denied", "credentials_unavailable", "request_rejected")
                )
                self.assertFalse(self.live.actions)
        self.assertEqual(
            (await self.send("ticket", code=self.ticket_input)).reference, self.session
        )
        self.live.disconnect = True
        self.assertEqual(
            await self.send("named", code=self.named_input), "outcome_unknown"
        )
        self.live.disconnect = False
        result = await self.send("named", code=self.named_input)
        self.assertEqual(result.profile_json, self.private_json)
        self.assertEqual(result.fields[0].reference, self.session)
        self.assertNotIn(self.alias, repr(result))
        self.assertNotIn(self.session, repr(result))
        prior = list(self.live.actions)
        self.assertEqual(await self.send("named", code=self.named_input), result)
        self.assertEqual(self.live.actions, prior)
        self.assertEqual(self.issued, 2)
        self.assertTrue(await self.send("revoke"))
        self.assertEqual(
            await self.send("named", code=self.named_input), "credentials_unavailable"
        )

    async def test_named_session_rejection_has_no_profile(self):
        await self.setup_issuer(ticket=True, disclose=True, code=-100)
        self.assertEqual(
            await self.send("named", code=self.named_input),
            PlayerExchangeFieldsResult(-100),
        )

    async def test_named_session_refuses_changed_consent_even_for_signed_result(self):
        await self.setup_issuer(ticket=True, disclose=True)

        def change(claims):
            data = claims["exchange_result"]["profile"]
            data["level"] += 1
            claims["profile_consent"]["sha256"] = digest(
                json.dumps(data, sort_keys=True, separators=(",", ":"))
            )

        self.live.receipt_mutator = change
        self.assertEqual(
            await self.send("named", code=self.named_input), "outcome_unknown"
        )
        self.assertEqual(
            await self.send("named", code=self.named_input), "outcome_unknown"
        )
        self.assertEqual(self.issued, 1)

    async def test_named_session_rejects_unauthorized_fields_and_changed_owner(self):
        await self.setup_issuer(ticket=True, disclose=True)
        policy = self.policy.delivery.exchange_profile
        for changes in (
            dict(subject="other"),
            dict(alias="changed"),
            dict(extra=3),
            dict(links=[dict(label="fixture", extra="value")]),
            dict(level=True),
        ):
            data = {**self.private, **changes}
            grant = dict(
                inputs=[self.named_input],
                alias=self.alias,
                sha256=digest(json.dumps(data, sort_keys=True, separators=(",", ":"))),
            )
            claims = dict(
                sub=self.account,
                profile_consent=grant,
                exchange_inputs=dict(session=[], cookie=[]),
            )
            with self.assertRaises(ValueError):
                policy.result(
                    dict(
                        code=0,
                        fields=[
                            dict(purpose="session", version=2, reference=self.session)
                        ],
                        account_alias=self.alias,
                        profile_id="owner",
                        profile=data,
                    ),
                    claims,
                )
        claims["exchange_inputs"]["cookie"] = [self.named_input]
        with self.assertRaises(ValueError):
            policy.consent(claims)

    async def test_ticket_session_version_and_preapproved_cookie_selector(self):
        await self.setup_issuer(legacy=True, ticket=True)
        result = await self.send("ticket", code=self.ticket_input)
        self.assertTrue(result.reference == self.session)
        projected = await self.send("ticket_fields", code=self.ticket_input)
        (field,) = projected.fields
        self.assertEqual((field.purpose, field.version), ("session", 2))
        self.assertTrue(field.reference == self.session)
        self.assertEqual(
            await self.send("scalar", code=digest(self.session)),
            "credentials_unavailable",
        )
        self.assertEqual(self.issued, 1)
        self.assertTrue((await self.send("scalar")).reference == self.cookie)
        self.assertEqual(self.issued, 2)

    async def test_ticket_receipt_cannot_add_bare_versioned_session(self):
        await self.setup_issuer(legacy=True, ticket=True)
        self.extend_grant = True
        self.assertEqual(
            await self.send("ticket", code=self.ticket_input), "outcome_unknown"
        )
        self.assertEqual(
            await self.send("scalar", code=digest(self.session)),
            "credentials_unavailable",
        )
        self.assertEqual(self.issued, 1)

    async def test_complete_receipt_is_private_atomic_and_recoverable(self):
        await self.setup_issuer()
        for action, params in [
            ("scalar", {}),
            ("fields", {"who": "other"}),
            ("fields", {"sid": self.account + "0"}),
            ("fields", {"code": digest("other")}),
            ("fields", {"group": True}),
            ("source", {}),
        ]:
            with self.subTest(action=action, params=list(params)):
                self.assertIn(
                    await self.send(action, **params),
                    ("denied", "credentials_unavailable", "request_rejected"),
                )
                self.assertFalse(self.live.actions)
        self.live.disconnect = True
        self.assertEqual(await self.send("fields"), "outcome_unknown")
        self.assertEqual(self.issued, 1)
        self.live.disconnect = False
        value = await self.send("fields")
        self.assertIs(type(value), PlayerExchangeFieldsResult)
        self.assertEqual(
            [(x.purpose, x.version) for x in value.fields],
            [("cookie", 2), ("login", 1), ("session", 2)],
        )
        self.assertEqual(value.account_alias, self.alias)
        self.assertTrue(value.fields[0].reference == self.cookie)
        self.assertFalse(any(x.reference in repr(value) for x in value.fields))
        self.assertNotIn(self.alias, repr(value))
        calls = list(self.live.actions)
        self.assertEqual(await self.send("fields"), value)
        self.assertEqual(self.live.actions, calls)
        self.assertTrue(await self.send("revoke"))
        self.assertEqual(await self.send("fields"), "credentials_unavailable")
        self.assertEqual(self.live.actions, calls)

    async def test_unconfirmed_operation_cannot_be_resubmitted_after_partner_reset(
        self,
    ):
        await self.setup_issuer()
        self.live.unconfirmed = True
        self.assertEqual(await self.send("fields"), "outcome_unknown")
        with closing(sqlite3.connect(self.live.database)) as db:
            db.execute("DELETE FROM exchanges")
            db.commit()
        self.live.unconfirmed = False
        self.assertEqual(await self.send("fields"), "outcome_unknown")
        self.assertEqual(self.issued, 1)

    async def test_revocation_invalidates_complete_late_field_receipt(self):
        await self.setup_issuer()
        arrived = asyncio.Event()
        release = asyncio.Event()

        async def wait_at_partner():
            arrived.set()
            await release.wait()

        self.live.before_response = wait_at_partner
        pending = asyncio.create_task(self.send("fields"))
        try:
            await asyncio.wait_for(arrived.wait(), 5)
            self.assertTrue(await self.send("revoke"))
        finally:
            release.set()
        self.assertEqual(await pending, "credentials_unavailable")
        self.assertEqual(self.issued, 1)

    async def test_revocation_while_superseded_ticket_is_being_cleaned(self):
        from ygl_test_subject.services.player_issuer import BoundPlayerIssuer

        await self.setup_issuer()
        arrived = asyncio.Event()
        release = asyncio.Event()
        cleanup = BoundPlayerIssuer.recover_failed_attempt

        async def paused(verifier, owner, failure):
            if str(failure) == "superseded exchange receipt":
                arrived.set()
                await release.wait()
            await cleanup(verifier, owner, failure)

        with patch.object(BoundPlayerIssuer, "recover_failed_attempt", paused):
            pending = asyncio.create_task(self.send("fields"))
            try:
                await asyncio.wait_for(arrived.wait(), 5)
                self.assertTrue(await self.send("revoke"))
            finally:
                release.set()
            self.assertEqual(await pending, "credentials_unavailable")
        self.assertEqual(self.issued, 1)

    async def test_rejected_outcome_has_no_fields(self):
        await self.setup_issuer(code=-999)
        self.assertEqual(await self.send("fields"), PlayerExchangeFieldsResult(-999))
        self.assertEqual(await self.send("fields"), PlayerExchangeFieldsResult(-999))
        self.assertEqual(self.issued, 1)

    async def test_legacy_policy_selects_confirmed_single_value_before_submission(self):
        await self.setup_issuer(legacy=True)
        self.assertEqual(
            await self.send("fields"),
            PlayerExchangeFieldsResult(
                0, (PlayerReferenceField("cookie", 1, self.cookie),)
            ),
        )
        self.assertTrue((await self.send("scalar")).reference == self.cookie)
        self.assertEqual(self.issued, 1)

    async def test_reject_signed_receipt_from_other_territory(self):
        await self.setup_issuer()
        self.live.receipt_mutator = lambda c: c["exchange_result"].update(
            territory="elsewhere"
        )
        self.assertEqual(await self.send("fields"), "outcome_unknown")
        self.assertEqual(await self.send("fields"), "outcome_unknown")
        self.assertEqual(self.issued, 1)

    async def test_reject_issuer_attempt_to_change_attested_alias(self):
        await self.setup_issuer()

        def change(claims):
            claims["exchange_account_alias"] = self.alias + "x"
            claims["exchange_result"]["account_alias"] = self.alias + "x"

        self.live.receipt_mutator = change
        self.assertEqual(await self.send("fields"), "outcome_unknown")
        self.assertEqual(self.issued, 1)

    async def test_persisted_field_receipt_authorizes_bounded_read(self):
        await self.setup_issuer(extra_inputs=5)
        result = await self.send("fields")
        self.assertIs(type(result), PlayerExchangeFieldsResult)
        with closing(sqlite3.connect(self.live.database)) as db:
            (length,) = db.execute("SELECT length(receipt) FROM exchanges").fetchone()
        self.assertGreater(length, 2048)
        self.assertLessEqual(length, 6000)
        self.assertEqual(
            await self.send("read", code=digest("wrong input")),
            "credentials_unavailable",
        )
        self.assertFalse(self.peer.receipts)
        self.assertEqual(await self.send("read", code=digest(self.cookie)), 200)
        self.assertEqual([r[0] for r in self.peer.receipts], ["material", "resource"])

    def test_invalid_public_shapes_and_unregistered_cookie_expansion(self):
        field = PlayerReferenceField("cookie", 1, "yglc1_" + secrets.token_hex(32))
        for result in (
            PlayerExchangeFieldsResult(0, ()),
            PlayerExchangeFieldsResult(0, (field, field)),
            PlayerExchangeFieldsResult(-1, (field,)),
            PlayerExchangeFieldsResult(
                0, (PlayerReferenceField("login", 1, field.reference),)
            ),
            PlayerExchangeFieldsResult(
                0, (PlayerReferenceField("cookie", 2, field.reference),)
            ),
            PlayerExchangeFieldsResult(0, (field,), "/"),
        ):
            with self.assertRaises((ValueError, TypeError)):
                validate_contract(result)
        names = tuple("test" + str(i) for i in range(10))
        schema = PlayerExchangeSchema("os", "cookie", ("cookie",))
        with self.assertRaises(ValueError):
            PlayerDelivery("/cards", cookie_names=names)
        d = PlayerDelivery(
            "/cards",
            cookie_names=names,
            exchange_path="/exchange",
            exchange_fields=schema,
        )
        self.assertEqual(d.cookie_names, names)
        with self.assertRaises(ValueError):
            PlayerDelivery(
                "/cards",
                cookie_names=names + ("extra",),
                exchange_path="/exchange",
                exchange_fields=schema,
            )

    async def test_device_chain_order_owner_recovery_and_revocation(self):
        await self.setup_issuer(legacy=True, devices=True)
        self.assertEqual(await self.send("device_register"), "credentials_unavailable")
        self.assertFalse(self.live.actions)
        self.assertEqual((await self.send("scalar")).reference, self.cookie)
        for action, kwargs in [
            ("device_login", {}),
            ("device_register", {"who": "other"}),
            ("device_register", {"code": digest("other")}),
            ("device_register", {"group": True}),
        ]:
            self.assertIn(
                await self.send(action, **kwargs), ("denied", "credentials_unavailable")
            )
        self.assertEqual(len(self.live.actions), 2)
        self.live.disconnect = True
        self.assertEqual(await self.send("device_register"), "outcome_unknown")
        self.live.disconnect = False
        for _ in range(2):
            for stage in ("register", "login", "save"):
                result = await self.send("device_" + stage)
                self.assertEqual(result.code, -1)
                for k, v in self.metadata.items():
                    self.assertEqual(getattr(result, k), v)
                    self.assertNotIn(v, repr(result))
        self.assertEqual((await self.send("scalar")).reference, self.cookie)
        self.assertEqual(
            [k for a, k in self.live.actions if a == "exchange"],
            ["cookie", "device_register", "device_login", "device_save"],
        )
        self.assertEqual(await self.send("read", code=digest(self.cookie)), 200)
        self.assertTrue(await self.send("revoke"))
        self.assertEqual(await self.send("device_save"), "credentials_unavailable")

    def test_stored_profile_requires_policy_and_a_single_bound_session(self):
        from ygl_test_subject.services.player_live_exchange import (
            verified_device_profile,
        )

        with self.assertRaises(ValueError):
            PlayerDelivery("/cards", stored_device_profiles=True)
        legacy = PlayerDelivery(
            "/cards", exchange_path="/exchange", device_enrollment=True
        )
        enabled = PlayerDelivery(
            "/cards",
            exchange_path="/exchange",
            device_enrollment=True,
            stored_device_profiles=True,
        )
        session = digest("fixture session")
        profile = dict(
            session_sha256=session,
            profile_sha256=digest("fixture profile"),
            fingerprint_sha256=None,
        )
        for delivery, inputs, value in (
            (legacy, [session], profile),
            (enabled, [session], None),
            (enabled, [session], dict(profile, fingerprint_sha256="invalid")),
            (enabled, [session], dict(profile, profile_sha256=None)),
            (enabled, [session], dict(profile, extra=True)),
            (enabled, [digest("other")], profile),
            (enabled, [session, digest("other")], profile),
        ):
            with self.assertRaises(ValueError):
                verified_device_profile(
                    {"exchange_inputs": {"cookie": inputs}, "device_profile": value},
                    delivery,
                )

    async def test_stored_profile_reuses_only_the_confirmed_fingerprint(self):
        await self.setup_issuer(legacy=True, devices=True, profile=True)
        selector = self.device_selector
        self.assertEqual(
            await self.send("device_login", code=selector), "credentials_unavailable"
        )
        self.assertEqual((await self.send("scalar")).reference, self.cookie)
        for stage, code in (
            ("register", selector),
            ("save", selector),
            ("login", self.selector),
            ("login", digest("another profile")),
        ):
            self.assertEqual(
                await self.send("device_" + stage, code=code), "credentials_unavailable"
            )
        for _ in range(2):
            for stage in ("login", "save"):
                result = await self.send("device_" + stage, code=selector)
                self.assertEqual(result.fingerprint, self.metadata["fingerprint"])
                self.assertEqual(result.code, -1)
        self.assertEqual((await self.send("scalar")).reference, self.cookie)
        self.assertEqual(
            await self.send("scalar", code=selector), "credentials_unavailable"
        )
        self.assertEqual(
            [k for a, k in self.live.actions if a == "exchange"],
            ["cookie", "device_login", "device_save"],
        )
        self.assertTrue(await self.send("revoke"))
        self.assertEqual(
            await self.send("device_save", code=selector), "credentials_unavailable"
        )

    async def test_missing_stored_fingerprint_still_requires_registration(self):
        await self.setup_issuer(legacy=True, devices=True, profile=False)
        await self.send("scalar")
        selector = self.device_selector
        self.assertEqual(
            await self.send("device_login", code=selector), "credentials_unavailable"
        )
        for stage in ("register", "login", "save"):
            self.assertEqual(
                (await self.send("device_" + stage, code=selector)).code, -1
            )

    async def test_confirmed_initialization_is_independent_and_keeps_history(self):
        await self.setup_issuer(
            legacy=True, devices=True, profile=False, initialize=True
        )
        await self.send("scalar")
        init = self.initialize_selector
        for stage in ("register", "login", "save"):
            self.assertEqual(
                await self.send("device_initialize", code=init),
                "credentials_unavailable",
            )
            result = await self.send("device_" + stage, code=self.device_selector)
            self.assertEqual(result.fingerprint, self.metadata["fingerprint"])
        self.assertEqual(
            await self.send("device_initialize", code=self.device_selector),
            "credentials_unavailable",
        )
        for _ in range(2):
            updated = await self.send("device_initialize", code=init)
            self.assertEqual(updated.fingerprint, self.initialized["fingerprint"])
            saved = await self.send("device_save", code=self.device_selector)
            self.assertEqual(saved.fingerprint, self.metadata["fingerprint"])
        self.assertEqual(self.live.actions.count(("exchange", "device_initialize")), 1)
        self.assertEqual((await self.send("scalar")).reference, self.cookie)

    async def test_initialization_cannot_replace_registered_identity(self):
        await self.setup_issuer(
            legacy=True, devices=True, profile=False, initialize=True
        )
        await self.send("scalar")
        for stage in ("register", "login", "save"):
            await self.send("device_" + stage, code=self.device_selector)
        self.initialized["device_id"] = secrets.token_hex(16)
        self.assertEqual(
            await self.send("device_initialize", code=self.initialize_selector),
            "outcome_unknown",
        )

    async def test_unconfirmed_profile_login_cannot_switch_paths_or_replay(self):
        await self.setup_issuer(legacy=True, devices=True, profile=True)
        await self.send("scalar")
        self.metadata["fingerprint"] = secrets.token_hex(8)
        for _ in range(2):
            self.assertEqual(
                await self.send("device_login", code=self.device_selector),
                "outcome_unknown",
            )
        self.assertEqual(await self.send("device_register"), "credentials_unavailable")
        self.assertEqual(
            await self.send("device_save", code=self.device_selector),
            "credentials_unavailable",
        )
        self.assertEqual(self.live.actions.count(("exchange", "device_login")), 1)

    async def test_profile_cannot_change_in_cookie_receipt(self):
        await self.setup_issuer(legacy=True, devices=True, profile=True)

        def change(claims):
            claims["device_profile"]["profile_sha256"] = digest("changed")

        self.live.receipt_mutator = change
        self.assertEqual(await self.send("scalar"), "outcome_unknown")
        self.assertEqual(
            await self.send("device_login", code=self.device_selector),
            "credentials_unavailable",
        )

    async def test_device_unknown_cannot_replay_or_advance(self):
        await self.setup_issuer(legacy=True, devices=True)
        await self.send("scalar")
        self.live.unconfirmed = True
        for _ in range(2):
            self.assertEqual(await self.send("device_register"), "outcome_unknown")
        self.assertEqual(self.live.actions.count(("exchange", "device_register")), 1)
        self.assertEqual(await self.send("device_login"), "credentials_unavailable")

    async def test_device_chain_rejects_changed_metadata(self):
        await self.setup_issuer(legacy=True, devices=True)
        await self.send("scalar")
        await self.send("device_register")
        self.metadata["device_id"] = secrets.token_hex(16)
        self.assertEqual(await self.send("device_login"), "outcome_unknown")
        self.assertEqual(await self.send("device_save"), "credentials_unavailable")

    async def test_scalar_policy_cannot_issue_device_metadata(self):
        await self.setup_issuer(legacy=True)
        await self.send("scalar")
        self.assertEqual(await self.send("device_register"), "credentials_unavailable")
        self.assertEqual(len(self.live.actions), 2)
