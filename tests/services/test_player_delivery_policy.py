import hashlib
import unittest
from dataclasses import replace

from ygl_test_subject.services.player_delivery import (
    PlayerApplicationHeaders,
    PlayerDelivery,
)
from ygl_test_subject.services.player_issuer import PlayerTicketIssuer
from ygl_test_subject.services.player_references import resolve_reference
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

    def test_private_query_requires_a_committed_value_and_an_exact_layout(self):
        from ygl_test_subject.services.player_delivery import PlayerPrivateQuery
        from ygl_test_subject.services.player_source import PlayerQueryField

        layout = (
            ("version", "1"),
            ("key", "@credential"),
            ("region", "@server"),
            ("after", "@cursor"),
        )
        profile = PlayerPrivateQuery(layout)
        wide = PlayerQueryField("cursor", maximum=2**64 - 1, wide=True)
        role = replace(self.policy.role_query, fields=(wide,))
        headers = PlayerApplicationHeaders((("x-rpc-signgame", "sample"),))
        delivery = PlayerDelivery(
            None, role_headers=headers, private_query=profile, forward_proof=False
        )
        policy = replace(self.policy, role_query=role, delivery=delivery)
        changed = replace(delivery, private_query=PlayerPrivateQuery(layout[::-1]))
        self.assertNotEqual(policy.scope, replace(policy, delivery=changed).scope)
        value = "unit-test-query-only-" + "a" * 32
        reference = "ygls1_" + hashlib.sha256(value.encode()).hexdigest()
        digest = hashlib.sha256(reference.encode()).hexdigest()
        cursor = str(2**64 - 1)
        args = role.arguments((("cursor", cursor),))
        pairs = (("role_id", "17"), ("server", "asia"), *args)
        self.assertEqual(
            profile.wire(pairs, value, digest),
            (("version", "1"), ("key", value), ("region", "asia"), ("after", cursor)),
        )
        with self.assertRaises(ValueError):
            profile.wire(pairs, value + "b", digest)
        with self.assertRaises(ValueError):
            profile.wire(pairs + (("credential", "override"),), value, digest)
        for invalid in ("01", "-1", str(2**64), "1.0"):
            self.assertFalse(wide.accepts(invalid))
        for invalid in (
            layout[2:],
            layout + (("key", "2"),),
            layout + (("other", "@credential"),),
        ):
            with self.assertRaises(ValueError):
                PlayerPrivateQuery(invalid)
        with self.assertRaises(ValueError):
            replace(policy, role_query=self.policy.role_query)
        with self.assertRaises(ValueError):
            replace(delivery, account_path="/account")

    def test_role_profile_is_session_only(self):
        from ygl_test_subject.services.player_profile import PlayerExchangeProfile

        profile = PlayerExchangeProfile(
            "receipt", "local", "subject", "role", ("version",)
        )
        policy = PlayerDelivery(
            None,
            role_exchange="session",
            exchange_profile=profile,
            exchange_path="/exchange",
        )
        with self.assertRaises(ValueError):
            replace(policy, role_exchange="cookie")
        with self.assertRaises(ValueError):
            replace(policy, account_path="/account")

    def test_projected_get_keeps_identity_and_ordered_cookie_checks(self):
        from ygl_test_subject.services.player_source import (
            PlayerQueryField,
            PlayerRoleResource,
        )

        headers = PlayerApplicationHeaders((("x-rpc-signgame", "sample"),))
        delivery = PlayerDelivery(
            None, role_headers=headers, cookie_names=("id", "sid")
        )
        query = replace(
            self.policy.role_query, fields=(PlayerQueryField("lang", ("fr",)),)
        )
        original = replace(self.policy, delivery=delivery, role_query=query)
        credential = hashlib.sha256(b"id=19;sid=example").hexdigest()
        claims = dict(
            sub="19", credential_sha256=credential, role_id="12", region="asia"
        )
        expected = PlayerReadExpectation(
            "19", credential, role_id="12", region="asia", application_sha256="3" * 64
        )
        scopes = {original.scope}
        for role, proof in ((True, False), (False, True), (False, False)):
            selected = replace(delivery, forward_role=role, forward_proof=proof)
            policy = replace(original, delivery=selected)
            self.assertNotIn(policy.scope, scopes)
            scopes.add(policy.scope)
            self.assertEqual(
                selected.query(policy, policy.path, expected, claims),
                query.from_claims(claims) if role else (),
            )
            for change in (
                dict(role_id="13"),
                dict(region="eur"),
                dict(account_id="20"),
                dict(application_sha256=None),
                dict(credential_sha256="0" * 64),
            ):
                with self.assertRaises(ValueError):
                    selected.query(
                        policy, policy.path, replace(expected, **change), claims
                    )
            self.assertEqual(
                selected.cookie_profile(dict(sid="example", id="19"), credential),
                ("id", "sid"),
            )
            with self.assertRaises(ValueError):
                selected.cookie_profile(dict(sid="different", id="19"), credential)
            with self.assertRaises(ValueError):
                replace(policy, additional_roles=(PlayerRoleResource("/other", query),))
            with self.assertRaises(ValueError):
                replace(
                    policy,
                    role_query=replace(
                        query, fields=(PlayerQueryField("v", maximum=3),)
                    ),
                )
            with self.assertRaises(ValueError):
                replace(selected, account_path="/account")
        with self.assertRaises(ValueError):
            replace(delivery, forward_role=0)
        with self.assertRaises(ValueError):
            replace(delivery, forward_proof=False, role_headers=None)
        with self.assertRaises(ValueError):
            PlayerApplicationHeaders((("x-rpc-signgame", "bad value"),))

    def test_ordered_get_binds_fixed_prefix_role_and_cookie_profile(self):
        from ygl_test_subject.services.player_source import PlayerQueryField

        fields = (
            PlayerQueryField("lang", ("fr",)),
            PlayerQueryField("view", ("basic",)),
        )
        query = replace(self.policy.role_query, fields=fields)
        delivery = PlayerDelivery(
            None, cookie_names=("id", "sid"), forward_proof=False, role_prefix=("lang",)
        )
        policy = replace(self.policy, role_query=query, delivery=delivery)
        credential = hashlib.sha256(b"id=19;sid=example").hexdigest()
        claims = dict(
            sub="19", credential_sha256=credential, role_id="12", region="asia"
        )
        expected = PlayerReadExpectation(
            "19", credential, role_id="12", region="asia", application_sha256="3" * 64
        )
        role = delivery.query(policy, policy.path, expected, claims)
        extra = query.arguments((("view", "basic"), ("lang", "fr")))
        self.assertEqual(
            delivery.order_role_fields(role + extra),
            (("lang", "fr"), *role, ("view", "basic")),
        )
        changed = replace(delivery, role_prefix=("lang", "view"))
        self.assertNotEqual(policy.scope, replace(policy, delivery=changed).scope)
        with self.assertRaises(ValueError):
            delivery.query(
                policy, policy.path, replace(expected, application_sha256=None), claims
            )
        with self.assertRaises(ValueError):
            delivery.order_role_fields(role)
        with self.assertRaises(ValueError):
            delivery.cookie_profile(dict(id="19", sid="another"), credential)
        with self.assertRaises(ValueError):
            replace(delivery, forward_role=False)
        with self.assertRaises(ValueError):
            replace(delivery, forward_proof=True)
        for names in (
            ("view",),
            ("lang", "lang"),
            ("role_id",),
            ("lang", "view", "extra"),
            ["lang"],
        ):
            with self.assertRaises(ValueError):
                replace(policy, delivery=replace(delivery, role_prefix=names))

    def test_role_bound_session_has_no_query_and_requires_both_comparisons(self):
        from ygl_test_subject.services.player_source import PlayerRoleResource

        app = PlayerApplicationHeaders((("x-rpc-channel", "test"),), issuer_device=True)
        slot = PlayerRoleResource(
            "/session",
            self.policy.role_query,
            session_headers=app,
            session_fields=("account", "session"),
        )
        policy = replace(self.policy, additional_roles=(slot,))
        self.assertNotEqual(policy.scope, self.policy.scope)
        claims = dict(
            sub="19",
            role_id="12",
            region="asia",
            credential_sha256="1" * 64,
            session_sha256="2" * 64,
        )
        expected = PlayerReadExpectation(
            "19", "2" * 64, role_id="12", region="asia", application_sha256="3" * 64
        )
        self.assertEqual(self.delivery.query(policy, slot.path, expected, claims), ())
        for change in (
            dict(role_id="13"),
            dict(region="eur"),
            dict(credential_sha256="1" * 64),
            dict(application_sha256=None),
        ):
            with self.assertRaises(ValueError):
                self.delivery.query(
                    policy, slot.path, replace(expected, **change), claims
                )
        for fields in ((), ("duplicate", "duplicate"), ("a b",)):
            with self.assertRaises(ValueError):
                replace(slot, session_fields=fields)

    def test_session_parameters_must_be_fixed_and_in_scope(self):
        from ygl_test_subject.services.player_source import (
            PlayerQueryField,
            PlayerRoleResource,
        )

        application = PlayerApplicationHeaders((("X-App-Version", "1.0"),))
        fixed = PlayerQueryField("kind", ("item",))
        query = replace(self.policy.role_query, fields=(fixed,))
        slot = PlayerRoleResource(
            "/summary",
            query,
            session_headers=application,
            session_fields=("account", "session"),
        )
        scope = replace(self.policy, additional_roles=(slot,)).scope
        self.assertEqual(query.arguments((("kind", "item"),)), (("kind", "item"),))
        for pairs in ((), (("kind", "other"),), (("kind", "item"), ("role_id", "10"))):
            with self.assertRaises(ValueError):
                query.arguments(pairs)
        for field in (
            replace(fixed, optional=True),
            replace(fixed, choices=("item", "all")),
            PlayerQueryField("kind", maximum=4),
        ):
            with self.assertRaises(ValueError):
                replace(slot, query=replace(query, fields=(field,)))
        other = replace(
            slot, query=replace(query, fields=(replace(fixed, choices=("other",)),))
        )
        self.assertNotEqual(
            scope, replace(self.policy, additional_roles=(other,)).scope
        )

    def test_fixed_get_accepts_no_caller_material_and_binds_flags(self):
        from ygl_test_subject.services.player_source import PlayerRoleBody

        body = PlayerRoleBody(get_flags=(("extended", True),))
        self.assertEqual(body.arguments(None), body.get_flags)
        with self.assertRaises(ValueError):
            body.arguments(b"{}")
        scope = replace(self.policy, role_body=body).scope
        for different in (
            None,
            PlayerRoleBody(),
            PlayerRoleBody(get_flags=(("extended", False),)),
        ):
            self.assertNotEqual(scope, replace(self.policy, role_body=different).scope)
        for flags in (
            (("role_id", True),),
            (("server", False),),
            (("extended", 1),),
            (("extra", True), ("extra", False)),
            (("bad-key", True),),
            (["extra", True],),
        ):
            with self.assertRaises(ValueError):
                replace(self.policy, role_body=PlayerRoleBody(get_flags=flags))
        with self.assertRaises(ValueError):
            replace(body, ids_parameter="items")

    def test_role_resources_are_distinct_and_all_bound_to_the_grant(self):
        from ygl_test_subject.services.player_source import (
            PlayerQueryField,
            PlayerRoleBody,
            PlayerRoleResource,
        )

        base = self.policy.role_query
        page = PlayerQueryField("page", maximum=5)
        listing = PlayerRoleResource("/listing", replace(base, fields=(page,)))
        detail = PlayerRoleResource("/items", base, PlayerRoleBody("items"))
        policy = replace(self.policy, additional_roles=(listing, detail))
        self.assertEqual(policy.role_at("/listing"), listing)
        self.assertEqual(policy.role_at("/items"), detail)
        self.assertIsNone(policy.role_at("/account"))
        self.assertIsNone(policy.role_at("/unknown"))
        digest = hashlib.sha256(b"synthetic").hexdigest()
        claims = dict(sub="19", role_id="12", region="asia", credential_sha256=digest)
        expected = PlayerReadExpectation("19", digest, role_id="12", region="asia")
        for path in ("/note", "/listing", "/items"):
            self.assertEqual(
                self.delivery.query(policy, path, expected, claims),
                (("role_id", "12"), ("server", "asia")),
            )
        for path in ("/unknown", "/listing/extra", "/account"):
            with self.assertRaises(ValueError):
                self.delivery.query(policy, path, expected, claims)
        for resources in (
            (),
            (listing,),
            (replace(listing, path="/other"), detail),
            (replace(listing, query=base), detail),
            (listing, replace(detail, body=None)),
            (listing, replace(detail, body=PlayerRoleBody("items", 3))),
        ):
            other = replace(self.policy, additional_roles=resources)
            self.assertNotEqual(other.scope, policy.scope)
        for resources in (
            (listing, listing),
            (replace(listing, path="/account"),),
            (replace(listing, path="/note"),),
            (replace(listing, query=replace(base, regions=("asia",))),),
            [listing],
            (None,),
        ):
            with self.assertRaises(ValueError):
                replace(self.policy, additional_roles=resources)
        with self.assertRaises(ValueError):
            replace(policy, delivery=None)
        with self.assertRaises(ValueError):
            replace(listing, body=PlayerRoleBody())
        with self.assertRaises(ValueError):
            replace(detail, body=PlayerRoleBody("role_id"))

    def test_per_request_identifier_requires_explicit_host_policy_and_comparison(self):
        fixed = PlayerApplicationHeaders((("x-rpc-channel", "test"),))
        ephemeral = replace(fixed, request_id_header="x-rpc-device_id")
        self.assertNotIn("request_id_header", fixed.contract())
        self.assertEqual(ephemeral.contract()["request_id_header"], "x-rpc-device_id")
        for name in ("Cookie", "DS", "Host", "x-rpc-device_fp", "", 1):
            with self.assertRaises(ValueError):
                replace(fixed, request_id_header=name)
        with self.assertRaises(ValueError):
            replace(ephemeral, issuer_device=True)
        policy = replace(
            self.policy, delivery=replace(self.delivery, role_headers=ephemeral)
        )
        for headers in (fixed, replace(fixed, request_id_header="X-Request-Id")):
            self.assertNotEqual(
                policy.scope,
                replace(
                    self.policy, delivery=replace(self.delivery, role_headers=headers)
                ).scope,
            )
        claims = dict(sub="19", credential_sha256="1" * 64, role_id="12", region="asia")
        expected = PlayerReadExpectation("19", "1" * 64, "12", "asia")
        with self.assertRaises(ValueError):
            policy.delivery.query(policy, policy.path, expected, claims)
        result = policy.delivery.query(
            policy, policy.path, replace(expected, application_sha256="2" * 64), claims
        )
        self.assertEqual(result, (("role_id", "12"), ("server", "asia")))

    def test_role_only_delivery_has_no_account_or_exchange_authority(self):
        bare = PlayerDelivery(None)
        policy = replace(self.policy, delivery=bare)
        self.assertNotEqual(policy.scope, self.policy.scope)
        with self.assertRaises(ValueError):
            replace(policy, role_query=None)
        with self.assertRaises(ValueError):
            replace(bare, exchange_path="/exchange")
        with self.assertRaises(ValueError):
            replace(bare, issuer_references=True)

    def test_nested_role_records_are_scoped_and_closed(self):
        from ygl_test_subject.services.player_source import (
            PlayerRecord,
            PlayerRoleBody,
            PlayerRoleResource,
        )

        leaf = PlayerRecord((("label", "label"), ("active", "flag")))
        row = PlayerRecord(
            (("id", "id"), ("range", (2, 2, "uint"))), (("detail", leaf),)
        )
        body = PlayerRoleBody("items", 2, row)
        policy = replace(self.policy, role_body=body)
        flat = replace(body, record=None)
        self.assertNotEqual(policy.scope, replace(policy, role_body=flat).scope)
        second = PlayerRoleResource("/more", self.policy.role_query, body)
        self.assertNotEqual(
            replace(self.policy, additional_roles=(second,)).scope,
            replace(self.policy, additional_roles=(replace(second, body=flat),)).scope,
        )
        raw = b'{"items":["01",{"id":7,"range":[1,2],"detail":{"label":"A","active":false}}]}'
        values = dict(body.arguments(raw))["items"]
        self.assertEqual(values[0], "01")
        self.assertIs(values[1]["detail"]["active"], False)
        self.assertEqual(
            body.arguments(b'{"items":[' + b" " * 17000 + b"]}"), (("items", ()),)
        )
        for bad in (
            raw.replace(b'"id":7', b'"id":7,"id":7'),
            raw.replace(b'"id":7', b'"role_id":7'),
            raw.replace(b'"label"', b'"region":"x","label"'),
            raw.replace(b"false", b"0"),
            raw.replace(b'"A"', b"null"),
            raw.replace(b"[1,2]", b"[true,2]"),
            raw.replace(b"[1,2]", b"[1]"),
            raw.replace(b'"01"', b'"01",1'),
            raw + b" " * 524288,
        ):
            with self.assertRaises(ValueError):
                body.arguments(bad)
        with self.assertRaises(ValueError):
            flat.arguments(raw)
        with self.assertRaises(ValueError):
            PlayerRecord((("id", "uint"), ("id", "flag")))
        with self.assertRaises(ValueError):
            PlayerRecord((("item", (0, 33, "id")),))
        with self.assertRaises(ValueError):
            PlayerRecord((("data", "any"),))
        with self.assertRaises(ValueError):
            PlayerRoleBody(record=row)

    def test_role_json_requires_declared_identifiers_and_verified_role(self):
        from ygl_test_subject.services.player_source import PlayerRoleBody

        body = PlayerRoleBody("items", 2)
        policy = replace(self.policy, role_body=body)
        self.assertNotEqual(policy.scope, self.policy.scope)
        self.assertEqual(
            body.arguments(b'{"items":[1,"002"]}'), (("items", (1, "002")),)
        )
        self.assertEqual(PlayerRoleBody().arguments(b"{}"), ())
        for invalid in (
            None,
            b'{"items":[true]}',
            b'{"items":[1,2,3]}',
            b'{"items":[1.0]}',
            b'{"items":[],"items":[1]}',
            b'{"items":[],"role_id":"1"}',
            b"[]",
            b'{"items":["a"]}',
            b'{"items":null}',
            b'{"items":[-1]}',
        ):
            with self.assertRaises(ValueError):
                body.arguments(invalid)
        for overrides in (
            {"role_query": None},
            {"delivery": None},
            {"role_body": PlayerRoleBody("server")},
        ):
            with self.assertRaises(ValueError):
                replace(policy, **overrides)

    def test_role_arguments_are_ordered_bounded_and_part_of_the_grant(self):
        from ygl_test_subject.services.player_source import PlayerQueryField

        flag = PlayerQueryField("detail", choices=("true",))
        page = PlayerQueryField("page", maximum=12, optional=True)
        role = replace(self.policy.role_query, fields=(flag, page))
        scoped = replace(self.policy, role_query=role)
        self.assertNotEqual(scoped.scope, self.policy.scope)
        self.assertNotEqual(
            scoped.scope,
            replace(self.policy, role_query=replace(role, fields=(flag,))).scope,
        )
        detail = (("detail", "true"),)
        self.assertEqual(role.arguments(detail), detail)
        self.assertEqual(
            role.arguments((("page", "12"),) + detail), detail + (("page", "12"),)
        )
        for invalid in (
            (),
            detail * 2,
            (("detail", "false"),),
            detail + (("role_id", "1"),),
            detail + (("page", "13"),),
            detail + (("page", "03"),),
            detail + (("page", "1&other=2"),),
        ):
            with self.assertRaises(ValueError):
                role.arguments(invalid)
        for fields in ((flag, flag), (replace(flag, name="server"),)):
            with self.assertRaises(ValueError):
                replace(role, fields=fields)
        with self.assertRaises(ValueError):
            replace(scoped, delivery=None)

    def test_query_field_spelling_is_exact_and_cannot_shadow_identity(self):
        from ygl_test_subject.services.player_source import PlayerQueryField

        flag = PlayerQueryField("isPrevious", choices=("true",))
        role = replace(self.policy.role_query, fields=(flag,))
        original = (("isPrevious", "true"),)
        self.assertEqual(role.arguments(original), original)
        lower = replace(flag, name="isprevious")
        self.assertNotEqual(
            replace(self.policy, role_query=role).scope,
            replace(self.policy, role_query=replace(role, fields=(lower,))).scope,
        )
        with self.assertRaises(ValueError):
            role.arguments((("isprevious", "true"),))
        for fields in (
            (flag, lower),
            (replace(flag, name="role_Id"),),
            (replace(flag, name="sErver"),),
        ):
            with self.assertRaises(ValueError):
                replace(role, fields=fields)
        for name in ("Name", "a&b", "a=b", "a" * 33):
            with self.assertRaises(ValueError):
                replace(flag, name=name)

    def test_rotated_profiles_bind_the_entire_ordered_bundle_and_scope(self):
        from ygl_test_subject.services.player_fields import PlayerExchangeSchema
        from ygl_test_subject.services.player_live_exchange import digest

        base = replace(
            self.delivery,
            exchange_path="/exchange",
            exchange_fields=PlayerExchangeSchema(
                "os", "cookie", ("cookie",), ("session", "login"), True
            ),
        )
        extra = (("owner", "refresh"), ("refresh", "owner"))
        policy = replace(base, additional_cookie_profiles=extra)
        self.assertNotEqual(
            replace(self.policy, delivery=base).scope,
            replace(self.policy, delivery=policy).scope,
        )
        self.assertEqual(
            policy.cookie_profile({"session": "a"}, digest("session=a")), ("session",)
        )
        cookies = {"refresh": "a", "owner": "b"}
        self.assertEqual(
            policy.cookie_profile(cookies, digest("owner=b;refresh=a")), extra[0]
        )
        self.assertEqual(
            policy.cookie_profile(cookies, digest("refresh=a;owner=b")), extra[1]
        )
        for bad in (
            {"refresh": "a"},
            {**cookies, "session": "a"},
            {**cookies, "owner": "c"},
        ):
            with self.assertRaises(ValueError):
                policy.cookie_profile(bad, digest("owner=b;refresh=a"))
        with self.assertRaises(ValueError):
            replace(self.delivery, additional_cookie_profiles=extra)
        for profiles in (
            [("a",)],
            (("session",),),
            (("a", "a"),),
            ((),),
            (("invalid=",),),
            (("a",),) * 8,
        ):
            with self.assertRaises(ValueError):
                replace(base, additional_cookie_profiles=profiles)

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

    def test_private_reference_is_subject_operation_and_input_bound(self):
        session = "ygls1_" + "1" * 64
        cookie = "yglc1_" + "2" * 64
        ticket_input = hashlib.sha256(b"fixture ticket").hexdigest()
        session_input = hashlib.sha256(b"fixture session").hexdigest()
        claims = {
            "sub": "19",
            "private_references": {
                "ticket_sha256": ticket_input,
                "session_sha256": session_input,
                "session": session,
                "cookie": cookie,
            },
        }
        self.assertEqual(
            resolve_reference(claims, "19", "session", ticket_input), session
        )
        self.assertEqual(
            resolve_reference(claims, "19", "cookie", session_input), cookie
        )
        self.assertEqual(
            resolve_reference(
                claims, "19", "cookie", hashlib.sha256(session.encode()).hexdigest()
            ),
            cookie,
        )
        for target in (
            ("20", "session", ticket_input),
            ("19", "cookie", ticket_input),
            ("19", "session", session_input),
            ("19", "other", session_input),
        ):
            with self.subTest(target=target[:2]), self.assertRaises(ValueError):
                resolve_reference(claims, *target)
        with self.assertRaises(ValueError):
            resolve_reference({"sub": "19"}, "19", "cookie", session_input)
        with self.assertRaises(ValueError):
            resolve_reference(
                {
                    **claims,
                    "private_references": {
                        **claims["private_references"],
                        "cookie": "raw",
                    },
                },
                "19",
                "cookie",
                session_input,
            )
        self.assertNotEqual(
            self.policy.scope,
            replace(
                self.policy, delivery=replace(self.delivery, issuer_references=True)
            ).scope,
        )

    def test_application_comparison_requires_destination_profile(self):
        digest = hashlib.sha256(b"fixture credential").hexdigest()
        expectation = PlayerReadExpectation("19", digest, application_sha256="0" * 64)
        claims = {"sub": "19", "credential_sha256": digest}
        with self.assertRaises(ValueError):
            self.delivery.query(self.policy, "/account", expectation, claims)
        configured = replace(
            self.delivery,
            account_headers=PlayerApplicationHeaders((("User-Agent", "Sample"),)),
        )
        self.assertEqual(
            configured.query(self.policy, "/account", expectation, claims),
            (("uid", "19"),),
        )
        with self.assertRaises(ValueError):
            configured.query(
                self.policy,
                "/account",
                replace(expectation, application_sha256="bad"),
                claims,
            )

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
