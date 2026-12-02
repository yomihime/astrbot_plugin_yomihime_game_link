import hashlib
import unittest
from dataclasses import replace

from ygl_test_subject.services.player_delivery import (
    PlayerApplicationHeaders,
    PlayerDelivery,
)
from ygl_test_subject.services.player_issuer import PlayerTicketIssuer
from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

from yomihime_game_link_sdk import PlayerReadExpectation


class PlayerDeliveryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.delivery = PlayerDelivery("/account", cookie_names=("session",))
        self.policy = PlayerReadPolicy(
            "sample/profile",
            "stats",
            "source.example.test",
            "/note",
            "private.stats",
            PlayerRoleQuery("role_id", "server", ("asia", "eur")),
            self.delivery,
        )

    def test_input_credential_is_required_for_account_read_without_role(self):
        digest = hashlib.sha256(b"one synthetic value").hexdigest()
        claims = {"sub": "19", "credential_sha256": digest}
        expected = PlayerReadExpectation("19", digest)
        self.assertEqual(
            self.delivery.query(self.policy, "/account", expected, claims),
            (("uid", "19"),),
        )
        targets = (
            replace(expected, account_id="20"),
            replace(expected, credential_sha256="0" * 64),
            replace(expected, region="asia"),
            replace(expected, role_id="10"),
        )
        for item in targets:
            with self.subTest(target=item), self.assertRaises(ValueError):
                self.delivery.query(self.policy, "/account", item, claims)
        self.assertNotIn(digest, repr(expected))

    def test_issuance_is_pinned_to_destination_origin(self):
        issuer = PlayerTicketIssuer(
            self.policy,
            "https://identity.example.test",
            "https://identity.example.test/confirm",
            "client",
            "read",
            bytes(32),
            delivery_endpoint="https://source.example.test/delivery",
        )
        for url in (
            "https://other.example.test/delivery",
            "http://source.example.test/delivery",
            "https://source.example.test:8443/delivery",
            "https://a@source.example.test/delivery",
            "https://source.example.test/delivery?q=x",
            "https://source.example.test/delivery#x",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                replace(issuer, delivery_endpoint=url)

    def test_only_bounded_application_fields_and_values_are_accepted(self):
        allowed = (
            ("User-Agent", "Sample/2.0 (test, environment)"),
            ("Origin", "https://source.example/"),
            ("Referer", "https://source.example/"),
            ("X-Requested-With", "org.example.app"),
            ("x-rpc-language", "zh-cn"),
            ("x-rpc-client_type", "5"),
            ("x-rpc-app_version", "2.0.1"),
        )
        headers = PlayerApplicationHeaders(allowed, issuer_device=True)
        self.assertEqual(
            headers, PlayerApplicationHeaders(tuple(reversed(allowed)), True)
        )
        for field in (
            "Authorization",
            "Cookie",
            "Host",
            "DS",
            "X-Forwarded-For",
            "x-rpc-device_id",
            "X-App-Device-Id",
            "X-App-Device-Fingerprint",
            "X-Unknown",
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                PlayerApplicationHeaders(((field, "one"),))
        for pair in (
            ("User-Agent", "a\r\nb"),
            ("User-Agent", "x" * 257),
            ("Referer", "https://a.test/?q=x"),
            ("Origin", "https://owner@a.test"),
            ("x-rpc-client_type", "abc"),
            ("x-rpc-app_version", "abc"),
        ):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                PlayerApplicationHeaders((pair,))
        for pairs in ([], (allowed[0], allowed[0]), (["User-Agent", "app"],)):
            with self.assertRaises(ValueError):
                PlayerApplicationHeaders(pairs)
        with self.assertRaises(ValueError):
            PlayerApplicationHeaders((), issuer_device=1)
        with self.assertRaises(ValueError):
            replace(
                self.policy,
                role_query=None,
                path="/account",
                delivery=replace(self.delivery, role_headers=headers),
            )
        with self.assertRaises(ValueError):
            PlayerApplicationHeaders((), issuer_device=True, device_format="custom")
        account = replace(
            self.policy, delivery=replace(self.delivery, account_headers=headers)
        )
        role = replace(
            self.policy, delivery=replace(self.delivery, role_headers=headers)
        )
        other = replace(account, host="second.example.test")
        alternate = replace(
            account,
            delivery=replace(
                self.delivery, account_headers=replace(headers, device_format="app")
            ),
        )
        self.assertEqual(
            len(
                {
                    self.policy.scope,
                    account.scope,
                    role.scope,
                    other.scope,
                    alternate.scope,
                }
            ),
            5,
        )

    def test_header_policy_cannot_select_transport_or_identity_controls(self):
        for field in (
            "Host",
            "Cookie",
            "Authorization",
            "X-Forwarded-For",
            "Connection",
            "Content-Length",
            "\r\n",
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                replace(self.delivery, proof_header=field)
        for names in ((), ("a", "a"), ("x=y",), ("a\r\n",)):
            with self.subTest(names=names), self.assertRaises(ValueError):
                replace(self.delivery, cookie_names=names)
        self.assertNotEqual(
            replace(
                self.policy, delivery=replace(self.delivery, proof_header="Signature")
            ).scope,
            self.policy.scope,
        )
