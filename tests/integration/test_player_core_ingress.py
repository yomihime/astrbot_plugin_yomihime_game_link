import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from random import SystemRandom
from types import SimpleNamespace
from uuid import uuid4

from ygl_test_subject.adapters.astrbot.runtime import (
    _AstrBotMessageIngress,
    _MessageReceipts,
)
from ygl_test_subject.core.contracts.administration import AdminOperation
from ygl_test_subject.core.contracts.validation_boundary import validate_contract
from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
from ygl_test_subject.services.core_runtime import CoreRuntime
from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

from tests.host.test_astrbot_runtime import _Event
from tests.host.test_player_source_ingress import manifest, probe
from tests.modules.minimal import test_formal_chain as minimal
from tests.modules.minimal.test_formal_chain import OWNER, SOURCE
from tests.services.test_admin_operations import _MessagePort, _Renderer
from yomihime_game_link_sdk.display import DisplayLimits


def synthetic_roles(count):
    numbers = SystemRandom().sample(range(10_000, 100_000), count)
    return tuple(map(str, numbers))


class CoreIngress(unittest.IsolatedAsyncioTestCase):
    enable = minimal.MinimalFormalChainTests.enable

    async def prepare(
        self, transform=probe, issuer=None, transport_override=None, *, other_issuers=()
    ):
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd()))
        root = Path(tmp)
        pkg = root / "extensions/minimal"
        shutil.copytree(SOURCE, pkg)
        spec = pkg / "yomihime.manifest.json"
        data = json.loads(spec.read_bytes())
        manifest(data)
        if issuer:
            if issuer.policy.delivery is not None:
                data["modules"][0]["sources"][0].update(
                    source_id=issuer.policy.source_id,
                    host=issuer.policy.host,
                    authorization_only=True,
                    max_redirects=0,
                )
                data["modules"][0]["capabilities"][0]["required_sources"] = [
                    issuer.policy.source_id
                ]
            for additional in other_issuers:
                data["modules"][0]["sources"].append(
                    dict(
                        data["modules"][0]["sources"][0],
                        source_id=additional.policy.source_id,
                        host=additional.policy.host,
                    )
                )
                data["modules"][0]["capabilities"][0]["required_sources"].append(
                    additional.policy.source_id
                )
            if getattr(issuer.policy.delivery, "session_path", None) or getattr(
                issuer.policy.delivery, "exchange_path", None
            ):
                data["modules"][0]["capabilities"][0]["effect"] = "write"
            data["modules"][0]["commands"][0]["parameter_mapping"] = {
                k: k for k in ("action", "code", "sid", "path")
            }
            data["modules"][0]["capabilities"][0]["input_schema"] = {
                "type": "object",
                "properties": {
                    "action": {"type": "string"},
                    "code": {"type": "string"},
                    "sid": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["action"],
                "additionalProperties": False,
            }
        data["modules"][0]["pages"] = []
        data["modules"][0]["resources"] = []
        spec.write_text(json.dumps(data), "utf8")
        source = pkg / "module.py"
        source.write_bytes(
            transform(source.read_bytes()).replace(
                b"from ._api_v2.services import HttpRequest",
                b"from yomihime_game_link_sdk.services import HttpRequest",
            )
        )
        receiver = _AstrBotMessageIngress(
            object(), _MessageReceipts(), lambda *_: False
        )
        self.external = 0

        async def transport(*a, **kw):
            self.external += 1
            raise AssertionError("unexpected external request")

        import secrets

        key = secrets.token_bytes(32)
        from yomihime_game_link_sdk.services import CapabilityHealth, HealthStatus

        async def source_health(module, source):
            self.assertEqual(module, OWNER)
            self.assertIn(
                source,
                {i.policy.source_id for i in ((issuer,) + other_issuers)}
                if issuer
                else {"catalog"},
            )
            return CapabilityHealth(HealthStatus.AVAILABLE)

        from ygl_test_subject.extensions.discovery import discover_packages

        discovered = discover_packages(root / "extensions")
        self.assertTrue(
            discovered and discovered[0].valid,
            str(getattr(discovered[0], "diagnostic", None)),
        )
        options = dict(
            source_health=source_health,
            database=root / "db.sqlite",
            extension_root=root / "extensions",
            file_root=root / "files",
            secret_root=root / "secrets",
            secret_codec=AESGCMSecretCodec(SimpleNamespace(get_key=lambda: key)),
            http_transport=transport_override or transport,
            renderer=_Renderer(),
            display_limits=validate_contract(DisplayLimits(2, 4096)),
            message_port=_MessagePort(),
            admin_context_validator=lambda *_: False,
            host_ingress_validator=receiver.validate,
            host_message_current_validator=receiver.current,
            config_principal_id="fixture",
            identity_namespace="fixture",
            pump_interval=3600,
            cleanup_timeout=1,
            managed_module_owners={OWNER},
            player_issuers=(issuer,) + other_issuers if issuer else (),
            player_read_policies=(
                issuer.policy
                if issuer
                else PlayerReadPolicy(
                    OWNER, "catalog", "source.example.test", "/profile", "status"
                ),
                *(i.policy for i in other_issuers),
            ),
        )

        async def start_core(**overrides):
            self.core = CoreRuntime(**(options | overrides))
            await self.core.start()
            self.addAsyncCleanup(self.core.close, timeout=1)
            self.source = self.core.admin_authorization.register_source(
                "player-test",
                resources=self.core.admin_operations.module_resources(),
                operations={AdminOperation.SET_ENABLED},
            )
            await self.enable(True)

        self.start_core = start_core
        await self.start_core()
        return receiver

    async def test_two_real_ingresses_no_automatic_grant(self):
        receiver = await self.prepare()
        for who in ("alice", "bob"):
            ev = _Event("FriendMessage", message="/ygl minimal status")
            ev.sender = who
            ev.conversation = who
            ingress = receiver.make(ev)
            self.assertIsNone(ingress.grant_reference)
            await self.core.invoke_command(OWNER, "status", {}, ingress=ingress)
        mod = self.core.registry.snapshot().module(OWNER)
        handler = mod.handlers.capabilities["status"]
        import sys

        observed = sys.modules[type(handler).__module__].OBS
        self.assertEqual(len(observed), 2, observed)
        for row, who in zip(observed, ("alice", "bob")):
            self.assertEqual(
                row,
                dict(
                    has_grant=False,
                    kind="direct",
                    actor="test-platform-1:" + who,
                    has_status=False,
                    began=True,
                    denied="SourceHttpError",
                ),
            )
        self.assertEqual(self.external, 0)

    async def test_real_issuer_http_two_players_rotation_and_purpose(self):
        await self.exercise_issuer(None)

    async def test_tls_player_delivery_matches_input_and_current_private_owner(self):
        await self.exercise_player_delivery(application=None)

    async def test_application_headers_bound_to_verified_player_and_endpoint(self):
        await self.exercise_player_delivery(application="rpc")

    async def test_other_source_uses_its_own_application_and_device_fields(self):
        await self.exercise_player_delivery(application="app")

    async def exercise_player_delivery(self, *, application):
        import hashlib
        import sys

        from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
        from ygl_test_subject.services.player_delivery import (
            PlayerApplicationHeaders,
            PlayerDelivery,
        )
        from ygl_test_subject.services.player_source import (
            PlayerQueryField,
            PlayerRoleBody,
            PlayerRoleResource,
        )

        from tests.fixtures.player_delivery import player_peer

        role = PlayerRoleQuery("role_id", "server", ("asia", "eur"))
        first_role, second_role = synthetic_roles(2)
        generic = application == "app"
        source_id = "archive" if generic else "catalog"
        other_source = "catalog" if generic else "archive"
        origin = (
            "https://archive.example.test" if generic else "https://source.example.test"
        )
        constants = (
            (("User-Agent", "Archive/3"), ("X-App-Version", "3.0"))
            if generic
            else (
                ("User-Agent", "TestApp/1.5"),
                ("x-rpc-app_version", "1.5.0"),
                ("x-rpc-client_type", "5"),
                ("x-rpc-language", "zh-cn"),
            )
        )
        device_names = (
            ("X-App-Device-Id", "X-App-Device-Fingerprint")
            if generic
            else ("x-rpc-device_id", "x-rpc-device_fp")
        )
        policy = PlayerReadPolicy(
            OWNER,
            source_id,
            origin.removeprefix("https://"),
            "/note",
            "status",
            role,
            PlayerDelivery(
                "/card",
                cookie_names=("account_id", "session"),
                proof_header="X-Test-Signature",
                account_headers=PlayerApplicationHeaders(
                    constants,
                    device_format=application,
                    issuer_device=True,
                )
                if application
                else None,
                role_headers=PlayerApplicationHeaders((("User-Agent", "TestRole/2"),))
                if application
                else None,
            ),
        )
        if application is None:
            from dataclasses import replace

            page = PlayerQueryField("page", maximum=5)
            policy = replace(
                policy,
                additional_roles=(
                    PlayerRoleResource("/list", replace(role, fields=(page,))),
                    PlayerRoleResource("/detail", role, PlayerRoleBody("items")),
                    PlayerRoleResource(
                        "/summary",
                        role,
                        PlayerRoleBody(get_flags=(("extended", True),)),
                    ),
                ),
            )
        digest = hashlib.sha256(b"synthetic-credential-of-a").hexdigest()

        def program(source):
            text = source.decode().replace(
                "        del services",
                "        global SERVICES\n        SERVICES=services",
            )
            text += "\nfrom yomihime_game_link_sdk import HttpRequest,PlayerReadExpectation\nOBS=[]\n"
            return text.replace(
                "        del context, parameters",
                """
        scope=await SERVICES.scopes.bind(context)
        action=parameters['action']
        try:
            if action=='begin':
                result=await SERVICES.accounts.begin_login(context)
            elif action=='confirm':
                result=bool(await SERVICES.accounts.confirm_player_login(context,parameters['sid'],parameters['code']))
            elif action=='revoke':
                ref=await SERVICES.accounts.status(context)
                await SERVICES.accounts.revoke(context,ref)
                result=True
            else:
                path = parameters.get('path','/note')
                role = (FIRST_ROLE,'asia') if path!='/card' else (None,None)
                if action=='role': role=(SECOND_ROLE,'asia')
                if action=='region': role=(FIRST_ROLE,'eur')
                if action=='extra_role': role=(FIRST_ROLE,'asia')
                expected=PlayerReadExpectation('91' if action not in ('account','own92') else '92',
                    SECOND_CREDENTIAL if action=='own92' else (DIGEST if action!='cookie' else '0'*64),*role)
                req=HttpRequest(OTHER_SOURCE if action=='source' else APPROVED_SOURCE,path,query=(('uid','92'),) if action=='query' else (),
                    headers={'X-Other':'bad'} if action=='header' else None)
                if action=='page': req=HttpRequest(APPROVED_SOURCE,path,query=(('page','2'),))
                if action=='detail': req=HttpRequest(APPROVED_SOURCE,path,method='POST',body=b'{"items":[3,"002"]}')
                if action=='ordinary': result=await scope.http.fetch(req)
                elif action=='missing': result=await scope.http.fetch_player(req)
                else: result=await scope.http.fetch_player(req,expected=expected)
                result=(result.body.decode(),result.final_url)
        except Exception as error:
            result='denied:'+type(error).__name__
        OBS.append(result)
""".replace("FIRST_ROLE", repr(first_role))
                .replace("SECOND_ROLE", repr(second_role))
                .replace("DIGEST", repr(digest))
                .replace(
                    "SECOND_CREDENTIAL",
                    repr(hashlib.sha256(b"different-synthetic-credential").hexdigest()),
                )
                .replace("OTHER_SOURCE", repr(other_source))
                .replace("APPROVED_SOURCE", repr(source_id)),
            ).encode()

        transport = AioHttpTransport()
        self.addAsyncCleanup(transport.close)
        async with player_peer(policy) as peer:
            device = {
                "id": str(uuid4()),
                "fp": "a" * 64 if generic else "a" * 13,
            }
            second = {
                "id": str(uuid4()),
                "fp": "b" * (64 if generic else 13),
            }
            peer.device_for_account = {"91": device, "92": second}.get
            receiver = await self.prepare(program, peer.config, transport)

            async def send(who, action, *, kind="FriendMessage", **args):
                ev = _Event(kind, message="/ygl minimal status")
                ev.sender = ev.conversation = who
                ingress = receiver.make(ev)
                handler = (
                    self.core.registry.snapshot()
                    .module(OWNER)
                    .handlers.capabilities["status"]
                )
                seen = sys.modules[type(handler).__module__].OBS
                n = len(seen)
                await self.core.invoke_command(
                    OWNER, "status", dict(action=action, **args), ingress=ingress
                )
                return seen[-1] if len(seen) > n else "denied:ingress"

            for name, claims in (
                ("alice", (first_role, "asia")),
                ("bob", (None, None)),
            ):
                sid = await send(name, "begin")
                self.assertIs(
                    await send(
                        name,
                        "confirm",
                        sid=sid,
                        code=peer.confirm(
                            sid, "91", b"synthetic-credential-of-a", *claims
                        ),
                    ),
                    True,
                )
            for path in ("/note", "/card"):
                self.assertEqual(
                    await send("alice", "read", path=path),
                    ('{"ok":true}', origin + path),
                )
            if application:
                self.assertEqual(
                    peer.application_receipts,
                    [
                        ("91", "/note", {"User-Agent": "TestRole/2"}),
                        (
                            "91",
                            "/card",
                            {
                                **dict(constants),
                                device_names[0]: device["id"],
                                device_names[1]: device["fp"],
                            },
                        ),
                    ],
                )
            sid = await send("charlie", "begin")
            self.assertIs(
                await send(
                    "charlie",
                    "confirm",
                    sid=sid,
                    code=peer.confirm(
                        sid, "92", b"different-synthetic-credential", second_role, "eur"
                    ),
                ),
                True,
            )
            self.assertTrue(
                (await send("charlie", "read", path="/card")).startswith("denied:")
            )
            self.assertEqual(
                peer.receipts[1],
                ("resource", "/note", (("role_id", first_role), ("server", "asia"))),
            )
            self.assertEqual(peer.receipts[3], ("resource", "/card", (("uid", "91"),)))
            self.assertTrue((await send("bob", "read")).startswith("denied:"))
            self.assertTrue((await send("unknown", "read")).startswith("denied:"))
            from ygl_test_subject.services.identity import IdentityBindingUnavailable

            with self.assertRaises(IdentityBindingUnavailable):
                await send("alice", "read", kind="GroupMessage")
            for op in (
                "account",
                "cookie",
                "role",
                "region",
                "ordinary",
                "missing",
                "header",
                "query",
                "source",
            ):
                self.assertTrue((await send("alice", op)).startswith("denied:"), op)
            self.assertTrue(
                (await send("alice", "extra_role", path="/card")).startswith("denied:")
            )
            self.assertEqual(len(peer.receipts), 4)
            self.assertEqual(
                await send("bob", "read", path="/card"),
                ('{"ok":true}', origin + "/card"),
            )
            if application:
                self.assertTrue(
                    (await send("alice", "own92", path="/card")).startswith("denied:")
                )
                self.assertEqual(
                    await send("charlie", "own92", path="/card"),
                    ('{"ok":true}', origin + "/card"),
                )
                self.assertEqual(
                    peer.application_receipts[-1],
                    (
                        "92",
                        "/card",
                        {
                            **dict(constants),
                            device_names[0]: second["id"],
                            device_names[1]: second["fp"],
                        },
                    ),
                )
            for mutate in (
                lambda b: b["target"].update(account="92"),
                lambda b: b["target"].update(nonce="old"),
                lambda b: b["target"].update(path="/card"),
                lambda b: b["target"].update(purpose="unrelated"),
                lambda b: b["target"].update(origin="https://other.example.test"),
                lambda b: b["cookies"].update(unapproved="value"),
                lambda b: b.update(expires_at=0),
                lambda b: b.update(proof="bad\r\nInjected: 1"),
            ):
                peer.mutate_material = mutate
                self.assertTrue((await send("alice", "read")).startswith("denied:"))
                self.assertEqual(peer.receipts[-1][0], "material")
            peer.mutate_material = None
            if application:
                for mutate in (
                    lambda b: b.pop("device"),
                    lambda b: b["device"].update(fp="not-a-fingerprint"),
                    lambda b: b["device"].update(id="bad\r\nInjected: 1"),
                    lambda b: b["device"].update(Authorization="injected"),
                    lambda b: b["target"]["application"].update(issuer_device=1),
                    lambda b: b["target"]["application"].update(
                        device_format="rpc" if generic else "app"
                    ),
                    lambda b: b["target"].update(source="unrelated"),
                    lambda b: b.update(headers={"User-Agent": "injected"}),
                ):
                    peer.mutate_material = mutate
                    offset = len(peer.receipts)
                    self.assertTrue(
                        (await send("alice", "read", path="/card")).startswith(
                            "denied:"
                        )
                    )
                    self.assertEqual(
                        [r[0] for r in peer.receipts[offset:]], ["material"]
                    )
                peer.mutate_material = None
                peer.reply = lambda *_: dict(device)
                self.assertEqual(
                    json.loads((await send("alice", "read", path="/card"))[0]),
                    {"id": "[redacted]", "fp": "[redacted]"},
                )
                peer.reply = None
            if application is None:
                before = len(peer.receipts)
                for action, path in (
                    ("page", "/note"),
                    ("read", "/list"),
                    ("detail", "/list"),
                    ("read", "/detail"),
                    ("page", "/unknown"),
                    ("query", "/summary"),
                    ("detail", "/summary"),
                    ("header", "/summary"),
                    ("role", "/summary"),
                ):
                    self.assertTrue(
                        (await send("alice", action, path=path)).startswith("denied:")
                    )
                self.assertEqual(len(peer.receipts), before)
                peer.role_arguments = (("page", "2"),)
                self.assertEqual(
                    await send("alice", "page", path="/list"),
                    ('{"ok":true}', origin + "/list"),
                )
                peer.role_arguments = ()
                peer.role_json = {"items": [3, "002"]}
                self.assertEqual(
                    await send("alice", "detail", path="/detail"),
                    ('{"ok":true}', origin + "/detail"),
                )
                peer.role_json_method = "GET"
                peer.role_json = {"extended": True}
                self.assertEqual(
                    await send("alice", "read", path="/summary"),
                    ('{"ok":true}', origin + "/summary"),
                )
                self.assertEqual(len(peer.receipts), before + 6)
                peer.mutate_material = lambda reply: reply["target"]["json"].update(
                    extended=1
                )
                self.assertTrue(
                    (await send("alice", "read", path="/summary")).startswith("denied:")
                )
                self.assertEqual(len(peer.receipts), before + 7)
                peer.mutate_material = None
                peer.role_json = None
            token_value = "synthetic_ephemeral_cookie_value"
            proof_value = "synthetic_ephemeral_proof_value"
            peer.material = lambda target: (
                {"account_id": target["account"], "session": token_value},
                proof_value,
            )
            peer.reply = lambda *_: {
                "account": "91",
                "cookie": token_value,
                "proof": proof_value,
                "hash": digest,
            }
            data = json.loads((await send("alice", "read"))[0])
            self.assertEqual(
                data,
                {
                    "account": "91",
                    "cookie": "[redacted]",
                    "proof": "[redacted]",
                    "hash": "[redacted]",
                },
            )
            peer.material = peer.reply = None
            await self.core.close(timeout=2)
            await self.start_core()
            self.assertEqual(
                await send("alice", "read"),
                ('{"ok":true}', origin + "/note"),
            )
            from unittest.mock import patch

            import aiohttp
            from ygl_test_subject.services import player_delivery

            waiting, resume = asyncio.Event(), asyncio.Event()
            connect = aiohttp.TCPConnector.connect

            async def hold(connector, req, *args, **kw):
                if req.url.path == gated_path:
                    waiting.set()
                    await resume.wait()
                return await connect(connector, req, *args, **kw)

            gated_path = "/note"
            before = len(peer.receipts)
            with patch.object(aiohttp.TCPConnector, "connect", hold):
                blocked = asyncio.create_task(send("alice", "read"))
                try:
                    await asyncio.wait_for(waiting.wait(), 5)
                    clock = SimpleNamespace(time=lambda: 9_999_999_999)
                    with patch.object(player_delivery, "time", clock):
                        resume.set()
                        self.assertTrue((await blocked).startswith("denied:"))
                finally:
                    resume.set()
            self.assertEqual([r[0] for r in peer.receipts[before:]], ["material"])
            if application:
                gated_path = "/card"
                waiting.clear()
                resume.clear()
                before = len(peer.receipts)
                with patch.object(aiohttp.TCPConnector, "connect", hold):
                    blocked = asyncio.create_task(send("bob", "read", path="/card"))
                    try:
                        await asyncio.wait_for(waiting.wait(), 5)
                        self.assertIs(await send("bob", "revoke"), True)
                    finally:
                        resume.set()
                    self.assertTrue((await blocked).startswith("denied:"))
                self.assertEqual([r[0] for r in peer.receipts[before:]], ["material"])
            peer.received.clear()
            peer.release.clear()
            task = asyncio.create_task(
                send("alice", "read", path="/card" if application else "/note")
            )
            try:
                await asyncio.wait_for(peer.received.wait(), 5)
                self.assertIs(await send("alice", "revoke"), True)
            finally:
                peer.release.set()
            self.assertTrue((await task).startswith("denied:"))
            count = len(peer.receipts)
            self.assertTrue((await send("alice", "read")).startswith("denied:"))
            self.assertEqual(len(peer.receipts), count)

    async def test_issuer_role_query_two_players_rotation_and_reload(self):
        await self.exercise_issuer(
            PlayerRoleQuery("role_id", "server", ("eur", "asia"))
        )

    async def exercise_issuer(self, role_query):
        import datetime
        import secrets
        import socket
        import ssl
        import sys
        import time
        from unittest.mock import patch

        import aiohttp
        import jwt
        from aiohttp import web
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519
        from cryptography.x509.oid import NameOID
        from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
        from ygl_test_subject.services.player_issuer import PlayerTicketIssuer

        policy = PlayerReadPolicy(
            OWNER, "catalog", "source.example.test", "/profile", "status", role_query
        )
        key = ed25519.Ed25519PrivateKey.generate()
        cert_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "source.example.test")]
        )
        now = datetime.datetime.now(datetime.UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(cert_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.DNSName("identity.example.test"),
                        x509.DNSName("source.example.test"),
                    ]
                ),
                False,
            )
            .sign(cert_key, hashes.SHA256())
        )
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        certfile, keyfile = temp / "test-ca.pem", temp / "peer-key.pem"
        certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        keyfile.write_bytes(
            cert_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(certfile, keyfile)
        client_tls = ssl.create_default_context(cafile=str(certfile))
        codes = {}
        hits = []
        received = asyncio.Event()
        release = asyncio.Event()
        late = False
        first_role, second_role, third_role = synthetic_roles(3)
        attested = {
            "remote-alice": {"role_id": first_role, "region": "eur"},
            "remote-bob": {"role_id": second_role, "region": "asia"},
            "remote-other": {"role_id": third_role, "region": "eur"},
            "bad-region": {"role_id": first_role, "region": "unknown"},
            "many-roles": {"role_id": [first_role, second_role], "region": "eur"},
            "no-region": {"role_id": first_role},
        }

        async def exchange(request):
            values = await request.post()
            code = codes.pop(values.get("code"), None)
            if (
                code is None
                or values.get("nonce") != code[0]
                or values.get("client_id") != "test-client"
            ):
                return web.json_response({}, status=403)
            sid, sub, purpose = code
            stamp = int(time.time())
            token = jwt.encode(
                {
                    "sub": sub,
                    "iss": issuer_url,
                    "aud": "https://source.example.test",
                    "nonce": sid,
                    "client_id": "test-client",
                    "scope": purpose,
                    "iat": stamp,
                    "exp": stamp + 300,
                    **(attested[sub] if role_query else {}),
                },
                key,
                algorithm="EdDSA",
            )
            return web.json_response({"access_token": token, "token_type": "Bearer"})

        async def profile(request):
            self.assertNotIn("Cookie", request.headers)
            self.assertNotIn("X-Custom-Role", request.headers)
            token = request.headers["Authorization"].removeprefix("Bearer ")
            claims = jwt.decode(
                token,
                key.public_key(),
                algorithms=["EdDSA"],
                audience="https://source.example.test",
                issuer=issuer_url,
            )
            target = "/profile"
            if role_query:
                expected = attested[claims["sub"]]
                target += (
                    "?role_id=" + expected["role_id"] + "&server=" + expected["region"]
                )
            self.assertEqual(request.path_qs, target)
            hits.append(claims["sub"])
            if late:
                received.set()
                await release.wait()
            return web.json_response({"owned": claims["sub"]})

        app = web.Application()
        app.router.add_post("/confirm", exchange)
        app.router.add_get("/profile", profile)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server_tls)
        await site.start()
        port = runner.addresses[0][1]
        issuer_url = f"https://identity.example.test:{port}"
        config = PlayerTicketIssuer(
            policy,
            issuer_url,
            issuer_url + "/confirm",
            "test-client",
            "profile.read",
            key.public_key().public_bytes_raw(),
            client_tls,
        )

        async def resolve_local(connector, host, port_arg, traces=None):
            if host not in ("identity.example.test", "source.example.test"):
                raise AssertionError("unexpected origin")
            return [
                {
                    "hostname": host,
                    "host": "127.0.0.1",
                    "port": port,
                    "family": socket.AF_INET,
                    "proto": socket.IPPROTO_TCP,
                    "flags": 0,
                }
            ]

        self.enterContext(
            patch.object(aiohttp.TCPConnector, "_resolve_host", resolve_local)
        )
        self.enterContext(
            patch.object(aiohttp.connector, "_SSL_CONTEXT_VERIFIED", client_tls)
        )

        def program(b):
            b = b.decode().replace(
                "        del services",
                "        global SERVICES\n        SERVICES=services",
            )
            b += "\nfrom yomihime_game_link_sdk.services import HttpRequest\nOBS=[]\n"
            return b.replace(
                "        del context, parameters",
                """        scope=await SERVICES.scopes.bind(context)
        assert context.grant_id is None
        op=parameters['action']
        try:
            if op=='begin':
                result=await SERVICES.accounts.begin_login(context)
            elif op=='confirm':
                result=await SERVICES.accounts.confirm_player_login(context,parameters['sid'],parameters['code'])
                result=bool(result)
            elif op=='revoke':
                ref=await SERVICES.accounts.status(context)
                await SERVICES.accounts.revoke(context,ref)
                result='revoked'
            else:
                req=HttpRequest("catalog",parameters.get("path","/profile"),
                    method="POST" if op=="post" else "GET",
                    query=(("role_id",SECOND_ROLE),) if op=="query" else (),
                    headers={"X-Custom-Role":SECOND_ROLE} if op=="header" else None)
                response=await (scope.http.fetch(req) if op=="ordinary" else scope.http.fetch_player(req))
                result=response.body.decode()
        except Exception as error:
            result="denied:"+type(error).__name__
        OBS.append((context.actor_id,op,result))
""".replace("SECOND_ROLE", repr(second_role)),
            ).encode()

        transport = AioHttpTransport()
        receiver = await self.prepare(program, config, transport)
        self.addAsyncCleanup(transport.close)

        async def send(who, op, **values):
            ev = _Event("FriendMessage", message="/ygl minimal status")
            ev.sender = who
            ev.conversation = who
            ingress = receiver.make(ev)
            assert ingress.grant_reference is None
            await self.core.invoke_command(
                OWNER, "status", dict(action=op, **values), ingress=ingress
            )
            h = (
                self.core.registry.snapshot()
                .module(OWNER)
                .handlers.capabilities["status"]
            )
            observed = sys.modules[type(h).__module__].OBS
            return next(
                row[2]
                for row in reversed(observed)
                if row[:2] == (ingress.actor_id, op)
            )

        alice = await send("alice", "begin")
        bob = await send("bob", "begin")

        def issue(sid, sub, scope="profile.read"):
            code = secrets.token_urlsafe()
            codes[code] = (sid, sub, scope)
            return code

        a = issue(alice, "remote-alice")
        b = issue(bob, "remote-bob")
        self.assertTrue(
            (await send("bob", "confirm", sid=alice, code=a)).startswith("denied:")
        )
        self.assertTrue(
            (
                await send(
                    "bob",
                    "confirm",
                    sid=bob,
                    code=issue(bob, "remote-bob", "billing.write"),
                )
            ).startswith("denied:")
        )
        if role_query:
            for name in ("bad-region", "many-roles", "no-region"):
                self.assertTrue(
                    (
                        await send(
                            "alice", "confirm", sid=alice, code=issue(alice, name)
                        )
                    ).startswith("denied:")
                )
        self.assertIs(await send("alice", "confirm", sid=alice, code=a), True)
        self.assertIs(await send("bob", "confirm", sid=bob, code=b), True)
        self.assertTrue(
            (await send("alice", "confirm", sid=alice, code=a)).startswith("denied:")
        )
        self.assertEqual(
            json.loads(await send("alice", "read")), {"owned": "remote-alice"}
        )
        self.assertEqual(json.loads(await send("bob", "read")), {"owned": "remote-bob"})
        self.assertTrue((await send("alice", "ordinary")).startswith("denied:"))
        self.assertTrue(
            (await send("alice", "read", path="/identity/remote-bob")).startswith(
                "denied:"
            )
        )
        self.assertEqual(hits, ["remote-alice", "remote-bob"])
        for op in ("header", "query", "post"):
            self.assertTrue((await send("alice", op)).startswith("denied:"))
        if role_query:
            from dataclasses import replace

            # A new verifier must reject a ticket stored under the prior key.
            rotated = replace(
                config,
                public_key=ed25519.Ed25519PrivateKey.generate()
                .public_key()
                .public_bytes_raw(),
            )
            await self.core.close(timeout=2)
            await self.start_core(player_issuers=(rotated,))
            self.assertTrue((await send("bob", "read")).startswith("denied:"))
            self.assertEqual(hits, ["remote-alice", "remote-bob"])
            await self.core.close(timeout=2)
            await self.start_core()
            self.assertEqual(
                json.loads(await send("bob", "read")), {"owned": "remote-bob"}
            )
        before_revocation = list(hits)
        # The SQL grant transaction rejects a second active account for this owner.
        # Its newly staged receipt must be compensated without deleting either live grant.
        conflicting = await send("alice", "begin")
        self.assertTrue(
            (
                await send(
                    "alice",
                    "confirm",
                    sid=conflicting,
                    code=issue(conflicting, "remote-other"),
                )
            ).startswith("denied:")
        )
        state = await self.core.database.executor.run_read(
            lambda unit: [
                row[0]
                for row in unit.execute(
                    "SELECT state FROM secret_receipts WHERE operation_id GLOB ?",
                    (conflicting + ".*",),
                )
            ]
        )
        self.assertEqual(state, ["tombstoned"])
        # A wait for an actual connector precedes serialization of request headers.
        waiting, resume = asyncio.Event(), asyncio.Event()
        connect = aiohttp.TCPConnector.connect

        async def gated(connector, request, *args, **kwargs):
            if request.url.host == "source.example.test":
                waiting.set()
                await resume.wait()
            return await connect(connector, request, *args, **kwargs)

        if role_query:
            # Advance only the ticket verifier. The persisted grant and Core's
            # own clock remain active during both waits.
            class ExpiredTicketClock(datetime.datetime):
                @classmethod
                def now(cls, tz=None):
                    return super().now(tz) + datetime.timedelta(hours=1)

            with patch.object(aiohttp.TCPConnector, "connect", gated):
                blocked = asyncio.create_task(send("alice", "read"))
                try:
                    await asyncio.wait_for(waiting.wait(), 5)
                    with patch("jwt.api_jwt.datetime", ExpiredTicketClock):
                        resume.set()
                        self.assertTrue((await blocked).startswith("denied:"))
                finally:
                    resume.set()
                self.assertEqual(hits, before_revocation)
            waiting.clear()
            resume.clear()

            late = True
            blocked = asyncio.create_task(send("alice", "read"))
            try:
                await asyncio.wait_for(received.wait(), 5)
                with patch("jwt.api_jwt.datetime", ExpiredTicketClock):
                    release.set()
                    self.assertTrue((await blocked).startswith("denied:"))
            finally:
                release.set()
            self.assertEqual(hits, before_revocation + ["remote-alice"])
            before_revocation = list(hits)
            late = False
            received.clear()
            release.clear()

        with patch.object(aiohttp.TCPConnector, "connect", gated):
            pending = asyncio.create_task(send("alice", "read"))
            try:
                await asyncio.wait_for(waiting.wait(), 5)
                self.assertEqual(await send("alice", "revoke"), "revoked")
            finally:
                resume.set()
            self.assertTrue((await pending).startswith("denied:"))
        self.assertEqual(hits, before_revocation)
        renewed = await send("alice", "begin")
        self.assertIs(
            await send(
                "alice", "confirm", sid=renewed, code=issue(renewed, "remote-alice")
            ),
            True,
        )
        late = True
        task = asyncio.create_task(send("alice", "read"))
        try:
            await asyncio.wait_for(received.wait(), 5)
            self.assertEqual(await send("alice", "revoke"), "revoked")
        finally:
            release.set()
        self.assertTrue((await task).startswith("denied:"))
        self.assertTrue((await send("alice", "read")).startswith("denied:"))
        self.assertEqual(json.loads(await send("bob", "read")), {"owned": "remote-bob"})
        self.assertEqual(hits, before_revocation + ["remote-alice", "remote-bob"])
