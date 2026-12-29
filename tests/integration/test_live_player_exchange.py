import asyncio
import json
import secrets
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
from ygl_test_subject.infrastructure.secret_store import SQLiteSecretStore
from ygl_test_subject.services.authorization import AuthorizationPermissionError
from ygl_test_subject.services.player_delivery import PlayerDelivery
from ygl_test_subject.services.player_live_exchange import (
    digest,
    exchange,
    verify_cookie_applications,
)
from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

from tests.fixtures.b03_runtime import build_runtime
from tests.fixtures.player_delivery import player_peer
from tests.fixtures.player_exchange import LiveIssuer
from yomihime_game_link_sdk import SourceHttpError


class ExchangeCase(unittest.IsolatedAsyncioTestCase):
    role_bound = False
    standalone = False
    bind_application = False
    distinct_applications = False

    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd())))
        runtime = await build_runtime(root)
        self.addAsyncCleanup(runtime.database.executor.close)
        self.grants = runtime.repositories.authorization
        encryption_key = secrets.token_bytes(32)
        self.store = SQLiteSecretStore(
            runtime.database,
            root / "private",
            codec=AESGCMSecretCodec(SimpleNamespace(get_key=lambda: encryption_key)),
        )
        self.selector = digest("unit input")
        self.reference = "yglc1_" + secrets.token_hex(32)
        policy = PlayerReadPolicy(
            "sample/alpha",
            "catalog",
            "record.example.test",
            "/items",
            "private.read",
            delivery=PlayerDelivery(
                "/items",
                exchange_path="/exchange",
                bind_cookie_application=self.bind_application,
                device_enrollment=self.distinct_applications,
            ),
        )
        if self.role_bound:
            policy = replace(
                policy,
                role_query=PlayerRoleQuery("uid", "region", ("test",)),
                delivery=PlayerDelivery(
                    None,
                    exchange_path="/exchange",
                    role_exchange="device_initialize" if self.standalone else "cookie",
                ),
            )
        self.issued = 0

        def issue(kind, selector, claims):
            if self.standalone:
                self.assertEqual((kind, selector), ("device_initialize", self.selector))
                self.issued += 1
                return (
                    0,
                    dict(
                        device_id="sample-device",
                        fingerprint="sample-fp",
                        seed_id="sample-seed",
                        seed_time="1700000000000",
                    ),
                    claims["exchange_inputs"],
                    claims["credential_sha256"],
                )
            self.assertEqual((kind, selector), ("cookie", self.selector))
            self.issued += 1
            credential = (
                claims["credential_sha256"]
                if self.role_bound
                else digest(self.reference)
            )
            return 0, self.reference, claims["exchange_inputs"], credential

        self.live = LiveIssuer(root / "partner.sqlite", issue)
        peer = await self.enterAsyncContext(
            player_peer(policy, configure_app=self.live.configure)
        )
        self.issuer = peer.config.verifier(self.store, self.grants)
        session = SimpleNamespace(
            source_id=policy.source_id,
            module_id=policy.module_id,
            principal_id="alice",
            session_id=secrets.token_hex(16),
        )
        identity = {"role": "27", "region": "test"} if self.role_bound else {}
        code = peer.confirm(
            session.session_id, "19", b"initial signed read", **identity
        )
        peer.codes[code][1]["exchange_inputs"] = {
            "session": [],
            "cookie": [self.selector],
        }
        if self.standalone:
            claims = peer.codes[code][1]
            claims["exchange_inputs"]["cookie"] = []
            claims["device_input_sha256"] = self.selector
        if self.distinct_applications:
            claims = peer.codes[code][1]
            self.other = digest("independent input")
            claims["exchange_inputs"]["cookie"].append(self.other)
            claims["cookie_applications"] = {
                self.selector: dict(
                    sha256=digest("authorized application"), device_enrollment=False
                ),
                self.other: dict(sha256=digest("second"), device_enrollment=True),
            }
        elif self.bind_application:
            peer.codes[code][1]["cookie_application_sha256"] = digest(
                "authorized application"
            )
        initial = await self.issuer(session, code)
        self.grant = await self.grants.create_grant(initial, expected_revision=0)

        async def current(invocation, **kw):
            return await self.grants.current_grant(self.grant.grant_id)

        self.auth = SimpleNamespace(
            _player_verifier=lambda source: self.issuer
            if source == policy.source_id
            else None,
            _secret_store=self.store,
            _grants=self.grants,
            require_player_read_grant=current,
        )
        self.invocation = SimpleNamespace(
            module_id=policy.module_id, capability_id=policy.capability_id
        )

    async def run_exchange(self):
        return await exchange(
            self.auth,
            self.invocation,
            "catalog",
            account_id="19",
            kind="cookie",
            input_sha256=self.selector,
        )


class ApplicationCase(ExchangeCase):
    bind_application = True

    async def submit(self, application="authorized application", selector=None):
        bound = [
            "cookie-application-v1",
            "19",
            selector or self.selector,
            digest(application),
        ]
        return await exchange(
            self.auth,
            self.invocation,
            "catalog",
            account_id="19",
            kind="cookie",
            input_sha256=digest(json.dumps(bound, separators=(",", ":"))),
        )


class DistinctApplicationsTests(ApplicationCase):
    distinct_applications = True

    async def test_swapped_templates_denied_before_and_after_receipt(self):
        for count in range(2):
            for selector, template in (
                (self.other, "authorized application"),
                (self.selector, "second"),
            ):
                with self.assertRaises(AuthorizationPermissionError):
                    await self.submit(template, selector)
            self.assertEqual(self.issued, count)
            self.assertEqual((await self.submit()).reference, self.reference)
            with self.assertRaises(AuthorizationPermissionError):
                await exchange(
                    self.auth,
                    self.invocation,
                    "catalog",
                    account_id="19",
                    kind="device_register",
                    device=True,
                    input_sha256=self.selector,
                )
        self.assertEqual(
            self.live.actions, [("status", "cookie"), ("exchange", "cookie")]
        )

    async def test_cannot_change_another_binding_in_receipt(self):
        def alter(data):
            data["cookie_applications"][self.other]["device_enrollment"] = False

        self.live.receipt_mutator = alter
        with self.assertRaises(SourceHttpError) as cm:
            await self.submit()
        self.assertEqual(cm.exception.code, "outcome_unknown")
        self.assertEqual(
            await self.grants.current_grant(self.grant.grant_id), self.grant
        )

    async def test_exact_binding_set_and_policy(self):
        policy = self.issuer.policy.delivery
        inputs = {"cookie": [self.selector]}
        entry = dict(sha256=digest("first"), device_enrollment=False)
        valid = {"cookie_applications": {self.selector: entry}}
        verify_cookie_applications(valid, policy, inputs)
        for bad in (
            None,
            {},
            {self.other: entry},
            {self.selector: entry, self.other: entry},
            {self.selector: dict(entry, device_enrollment=1)},
            {self.selector: dict(entry, sha256="invalid")},
            {self.selector: {}},
        ):
            with self.assertRaises(ValueError):
                verify_cookie_applications({"cookie_applications": bad}, policy, inputs)
        with self.assertRaises(ValueError):
            verify_cookie_applications(
                dict(valid, cookie_application_sha256=digest("second")), policy, inputs
            )
        with self.assertRaises(ValueError):
            verify_cookie_applications(
                valid, replace(policy, bind_cookie_application=False), inputs
            )
        with self.assertRaises(ValueError):
            verify_cookie_applications(
                {
                    "cookie_applications": {
                        self.selector: dict(entry, device_enrollment=True)
                    }
                },
                replace(policy, device_enrollment=False),
                inputs,
            )


class CookieApplicationTests(ApplicationCase):
    async def test_binding_checked_before_submission_and_on_replay(self):
        for attempt in range(2):
            with self.assertRaises(AuthorizationPermissionError):
                await self.run_exchange()
            with self.assertRaises(AuthorizationPermissionError):
                await self.submit("other application")
            with self.assertRaises(AuthorizationPermissionError):
                await self.submit(selector=digest("other session"))
            self.assertEqual(self.issued, attempt)
            self.assertEqual((await self.submit()).reference, self.reference)
        self.assertEqual(
            self.live.actions, [("status", "cookie"), ("exchange", "cookie")]
        )

    async def test_cannot_rotate_application_with_cookie(self):
        self.live.receipt_mutator = lambda data: data.update(
            cookie_application_sha256=digest("replacement")
        )
        with self.assertRaises(SourceHttpError) as cm:
            await self.submit()
        self.assertEqual(cm.exception.code, "outcome_unknown")
        self.assertEqual(
            await self.grants.current_grant(self.grant.grant_id), self.grant
        )

    async def test_exclusive_policy_and_different_source_scope(self):
        policy = self.issuer.policy
        plain = replace(
            policy, delivery=replace(policy.delivery, bind_cookie_application=False)
        )
        self.assertNotEqual(plain.scope, policy.scope)
        for changes in (
            {"exchange_path": None},
            {"bind_cookie_application": 1},
            {"account_path": None, "role_exchange": "cookie"},
        ):
            with self.assertRaises(ValueError):
                replace(policy.delivery, **changes)


class RoleExchangeTests(ExchangeCase):
    role_bound = True

    async def submit(
        self, role="27", credential="initial signed read", kind="cookie", **options
    ):
        bound = [
            "role-exchange-v1",
            kind,
            "19",
            role,
            "test",
            digest(credential),
            self.selector,
        ]
        return await exchange(
            self.auth,
            self.invocation,
            "catalog",
            account_id="19",
            kind=kind,
            input_sha256=digest(json.dumps(bound, separators=(",", ":"))),
            **options,
        )

    async def test_exact_consent_only_and_confirmed_replay(self):
        for invalid in (
            {"role": "28"},
            {"credential": "different"},
            {"kind": "session"},
            {"fields": True},
        ):
            with self.assertRaises(AuthorizationPermissionError):
                await self.submit(**invalid)
        with self.assertRaises(AuthorizationPermissionError):
            await self.run_exchange()
        self.assertFalse(self.live.actions)
        for _ in range(2):
            self.assertEqual((await self.submit()).reference, self.reference)
        self.assertEqual(self.issued, 1)
        with self.assertRaises(AuthorizationPermissionError):
            await self.submit(role="28")

    async def test_no_read_server_or_credential_rotation(self):
        with self.assertRaises(ValueError):
            replace(
                self.issuer.config,
                delivery_endpoint="https://record.example.test/material",
            )
        with self.assertRaises(ValueError):
            replace(self.issuer.policy.delivery, account_path="/items")
        with self.assertRaises(SourceHttpError):
            await self.issuer.policy.acquire(None, None, None, None, owner_command=True)
        self.live.receipt_mutator = lambda data: data.update(
            credential_sha256=digest("other")
        )
        with self.assertRaises(SourceHttpError) as cm:
            await self.submit()
        self.assertEqual(cm.exception.code, "outcome_unknown")
        self.assertEqual(
            await self.grants.current_grant(self.grant.grant_id), self.grant
        )


class StandaloneDeviceTests(ExchangeCase):
    role_bound = True
    standalone = True

    async def submit(
        self,
        *,
        subject="19",
        role="27",
        region="test",
        selector=None,
        kind="device_initialize",
        device=True,
        **kwargs,
    ):
        bound = ["role-device-v1", subject, role, region, selector or self.selector]
        return await exchange(
            self.auth,
            self.invocation,
            "catalog",
            account_id=subject,
            kind=kind,
            device=device,
            input_sha256=digest(json.dumps(bound, separators=(",", ":"))),
            **kwargs,
        )

    async def test_exact_initialization_no_cookie_or_resource_access(self):
        for invalid in (
            {"role": "28"},
            {"region": "other"},
            {"subject": "20"},
            {"selector": digest("wrong")},
            {"device": False},
            {"fields": True},
            {"kind": "device_register"},
            {"kind": "device_login"},
            {"kind": "device_save"},
        ):
            with self.assertRaises(AuthorizationPermissionError):
                await self.submit(**invalid)
        with self.assertRaises(AuthorizationPermissionError):
            await self.run_exchange()
        with self.assertRaises(SourceHttpError):
            await self.issuer.policy.acquire(None, None, None, None, owner_command=True)
        self.assertFalse(self.live.actions)
        self.assertEqual((await self.submit()).fingerprint, "sample-fp")
        self.issuer = self.issuer.config.verifier(self.store, self.grants)
        self.assertEqual((await self.submit()).device_id, "sample-device")
        self.assertEqual(self.issued, 1)
        with self.assertRaises(AuthorizationPermissionError):
            await self.submit(role="28")

    async def test_no_extra_authority_in_device_receipt(self):
        self.live.receipt_mutator = lambda data: data["exchange_inputs"][
            "session"
        ].append(self.selector)
        with self.assertRaises(SourceHttpError) as cm:
            await self.submit()
        self.assertEqual(cm.exception.code, "outcome_unknown")
        self.assertEqual(
            await self.grants.current_grant(self.grant.grant_id), self.grant
        )

    async def test_changed_device_approval_is_not_committed(self):
        self.live.receipt_mutator = lambda data: data.update(
            device_input_sha256=digest("changed")
        )
        with self.assertRaises(SourceHttpError) as cm:
            await self.submit()
        self.assertEqual(cm.exception.code, "outcome_unknown")
        self.assertEqual(
            await self.grants.current_grant(self.grant.grant_id), self.grant
        )


class LivePlayerExchangeTests(ExchangeCase):
    async def test_cancel_before_business_transport_can_retry(self):
        accepted = self.grants.reserve_player_exchange

        async def abort(grant, operation, attempt):
            self.assertTrue(await accepted(grant, operation, attempt))
            raise asyncio.CancelledError()

        with (
            patch.object(self.grants, "reserve_player_exchange", abort),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.run_exchange()
        self.assertEqual(self.issued, 0)
        self.assertEqual((await self.run_exchange()).reference, self.reference)
        self.assertEqual(self.issued, 1)

    async def test_cancel_after_committed_rotation_keeps_successor(self):
        commit = self.grants.rotate_grant

        async def abort(grant, *, expected_revision):
            await commit(grant, expected_revision=expected_revision)
            raise asyncio.CancelledError()

        with (
            patch.object(self.grants, "rotate_grant", abort),
            self.assertRaises(asyncio.CancelledError),
        ):
            await self.run_exchange()
        self.issuer = self.issuer.config.verifier(self.store, self.grants)
        self.assertEqual((await self.run_exchange()).reference, self.reference)
        self.assertEqual(self.issued, 1)

    async def test_post_commit_cleanup_failure_keeps_successor(self):
        async def fail(*_):
            raise RuntimeError("simulated recovery failure")

        with patch.object(self.issuer, "recover_failed_attempt", fail):
            with self.assertRaises(SourceHttpError) as cm:
                await self.run_exchange()
            self.assertEqual(cm.exception.code, "outcome_unknown")
        self.assertEqual((await self.run_exchange()).reference, self.reference)
        self.assertEqual(self.issued, 1)

    async def test_missing_receipt_even_if_peer_offers_new_permit_never_resubmits(self):
        self.live.unconfirmed = True
        with self.assertRaises(SourceHttpError):
            await self.run_exchange()
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.live.database)) as db:
            db.execute("DELETE FROM exchanges")
            db.commit()
        self.live.unconfirmed = False
        with self.assertRaises(SourceHttpError) as cm:
            await self.run_exchange()
        self.assertEqual(cm.exception.code, "outcome_unknown")
        self.assertEqual(self.issued, 1)

    async def test_concurrent_same_input_rotates_once(self):
        replies = await asyncio.gather(
            self.run_exchange(), self.run_exchange(), return_exceptions=True
        )
        self.assertTrue(
            any(
                getattr(result, "reference", None) == self.reference
                for result in replies
            )
        )
        self.assertEqual((await self.run_exchange()).reference, self.reference)
        self.assertEqual(self.issued, 1)
        self.assertEqual(
            (await self.grants.current_grant(self.grant.grant_id)).revision,
            self.grant.revision + 1,
        )

    async def test_signed_outcome_cannot_extend_the_scope(self):
        self.live.receipt_mutator = lambda data: data["exchange_inputs"][
            "cookie"
        ].append(digest("another input"))
        with self.assertRaises(SourceHttpError) as cm:
            await self.run_exchange()
        self.assertEqual(cm.exception.code, "outcome_unknown")
        self.assertEqual(
            await self.grants.current_grant(self.grant.grant_id), self.grant
        )
