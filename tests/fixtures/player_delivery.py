"""Cooperating TLS origin for player-delivery tests. All DNS resolves to loopback."""

import asyncio
import hashlib
import json
import secrets
import socket
import ssl
import tempfile
import time
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import aiohttp
import jwt
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.x509.oid import NameOID
from ygl_test_subject.services.player_issuer import PlayerTicketIssuer


class PlayerPeer:
    def __init__(self, policy, reply, material):
        self.policy, self.reply, self.material = policy, reply, material
        self.codes = {}
        self.login_attempts = []
        self.ticket_ttl = 300
        self.pending = {}
        self.role_arguments = ()
        self.role_prefix = ()
        self.role_json = None
        self.role_json_method = "POST"
        self.receipts = []
        self.key = ed25519.Ed25519PrivateKey.generate()
        self.mutate_material = None
        self.device_for_account = None
        self.application_receipts = []
        self.received = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    def confirm(self, sid, account, cookie, role=None, region=None):
        code = secrets.token_urlsafe(32)
        claims = {
            "sub": account,
            "credential_sha256": hashlib.sha256(cookie).hexdigest(),
        }
        if role is not None:
            claims.update(role_id=role, region=region)
        self.codes[code] = (sid, claims)
        return code

    async def login(self, request):
        form = await request.post()
        self.login_attempts.append(True)
        value = self.codes.pop(form.get("code"), None)
        if (
            value is None
            or value[0] != form.get("nonce")
            or form.get("client_id") != "test-client"
        ):
            raise web.HTTPForbidden()
        stamp = int(time.time())
        token = jwt.encode(
            dict(
                value[1],
                iss=self.config.issuer,
                aud="https://" + self.policy.host,
                nonce=value[0],
                client_id="test-client",
                scope=self.config.scope,
                read_contract=self.policy.scope,
                iat=stamp,
                exp=stamp + self.ticket_ttl,
            ),
            self.key,
            algorithm="EdDSA",
        )
        return web.json_response({"access_token": token, "token_type": "Bearer"})

    async def issue(self, request):
        target = await request.json()
        claims = jwt.decode(
            request.headers["Authorization"].removeprefix("Bearer "),
            self.key.public_key(),
            algorithms=["EdDSA"],
            issuer=self.config.issuer,
            audience="https://" + self.policy.host,
        )
        role_json = None
        role = self.policy.role_at(target["path"])
        session_read = role is not None and role.session_headers is not None
        if session_read:
            pairs = [[f.name, f.choices[0]] for f in role.query.fields]
        elif target["path"] == self.policy.delivery.account_path:
            pairs = [[self.policy.delivery.account_parameter, claims["sub"]]]
        elif role := self.policy.role_at(target["path"]):
            pairs = [list(pair) for pair in role.query.from_claims(claims)]
            if target.get("projection") != self.policy.delivery.projection:
                raise web.HTTPForbidden()
            if not self.policy.delivery.forward_role:
                pairs = []
            pairs = [list(pair) for pair in self.role_prefix] + pairs
            pairs.extend(list(pair) for pair in self.role_arguments)
            role_json = self.role_json
        else:
            raise web.HTTPForbidden()
        if role_json is not None:
            if target.get("json") != {**dict(pairs), **role_json}:
                raise web.HTTPForbidden()
            pairs = []
        fields = {
            "scope": "purpose",
            "sub": "account",
            (
                "session_sha256" if session_read else "credential_sha256"
            ): "credential_sha256",
            "client_id": "client_id",
        }
        if (
            any(claims[k] != target[v] for k, v in fields.items())
            or target["query"] != pairs
            or target["origin"] != "https://" + self.policy.host
            or target["method"]
            != (self.role_json_method if role_json is not None else "GET")
            or target["contract"] != self.policy.scope
            or target["module"] != self.policy.module_id
            or target["source"] != self.policy.source_id
            or target["capability"] != self.policy.capability_id
        ):
            raise web.HTTPForbidden()
        cookies = {
            name: secrets.token_urlsafe(32)
            for name in self.policy.delivery.cookie_names
        }
        proof = secrets.token_urlsafe(32)
        if self.material:
            cookies, proof = self.material(target)
        expiry = int(time.time()) + 30
        application = (
            role.session_headers
            if session_read
            else self.policy.delivery.account_headers
            if target["path"] == self.policy.delivery.account_path
            else self.policy.delivery.role_headers
        )
        if application:
            if target.get("application") != application.contract():
                raise web.HTTPForbidden()
        elif "application" in target:
            raise web.HTTPForbidden()
        device = (
            self.device_for_account(claims["sub"])
            if application and application.issuer_device
            else None
        )
        self.pending[proof] = (dict(cookies), target, expiry, application, device)
        self.receipts.append(("material", target["path"], tuple(map(tuple, pairs))))
        body = {
            "target": target,
            "cookies": cookies,
            "proof": proof,
            "expires_at": expiry,
        }
        if device is not None:
            body["device"] = dict(device)
        if self.mutate_material:
            self.mutate_material(body)
        return web.json_response(body)

    async def resource(self, request):
        proof = request.headers.get(self.policy.delivery.proof_header)
        if not self.policy.delivery.forward_proof:
            if proof is not None:
                raise web.HTTPForbidden()
            matches = [
                key
                for key, (cookies, target, *_rest) in self.pending.items()
                if target["path"] == request.path and cookies == dict(request.cookies)
            ]
            if len(matches) != 1:
                raise web.HTTPForbidden()
            proof = matches[0]
        material = self.pending.pop(proof, None)
        if not material:
            raise web.HTTPForbidden()
        cookies, target, expiry, application, device = material
        if request.method != target["method"]:
            raise web.HTTPForbidden()
        if "json" in target:
            if (
                request.method == "GET"
                and request.headers.get("Cache-Control") != "no-store"
            ):
                raise web.HTTPForbidden()
            if (
                request.content_type != "application/json"
                or await request.read()
                != json.dumps(target["json"], separators=(",", ":")).encode("ascii")
            ):
                raise web.HTTPForbidden()
        pairs = tuple(request.query.items())
        if (
            dict(request.cookies) != cookies
            or request.headers.get("Authorization")
            or expiry <= time.time()
            or target["path"] != request.path
            or list(map(list, pairs)) != target["query"]
        ):
            raise web.HTTPForbidden()
        if application:
            wanted = dict(application.constants)
            if application.request_id_header:
                request_id = target["request_id"]
                if (
                    len(request_id) != 32
                    or bytes.fromhex(request_id).hex().upper() != request_id
                ):
                    raise web.HTTPForbidden()
                wanted[application.request_id_header] = request_id
            if device:
                names = (
                    ("x-rpc-device_id", "x-rpc-device_fp")
                    if application.device_format == "rpc"
                    else ("X-App-Device-Id", "X-App-Device-Fingerprint")
                )
                wanted.update(zip(names, (device["id"], device["fp"])))
            if any(request.headers.getall(k, []) != [v] for k, v in wanted.items()):
                raise web.HTTPForbidden()
            self.application_receipts.append(
                (
                    target["account"],
                    request.path,
                    {
                        k: request.headers[k]
                        for k in (
                            "x-rpc-app_version",
                            "x-rpc-client_type",
                            "x-rpc-language",
                            "X-Requested-With",
                            "Referer",
                            "Origin",
                            "x-rpc-device_id",
                            "x-rpc-device_fp",
                            "User-Agent",
                            "X-App-Version",
                            "X-App-Device-Id",
                            "X-App-Device-Fingerprint",
                        )
                        if k in request.headers
                    },
                )
            )
        self.receipts.append(("resource", request.path, pairs))
        self.received.set()
        await self.release.wait()
        data = self.reply(request.path, dict(pairs)) if self.reply else {"ok": True}
        return web.json_response(data)


@asynccontextmanager
async def player_peer(
    policy,
    *,
    reply=None,
    material=None,
    issuer_host="identity.example.test",
    peer_class=PlayerPeer,
    configure_app=None,
    local_routes=None,
):
    hosts = {issuer_host, policy.host}
    peer = peer_class(policy, reply, material)
    async with AsyncExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, policy.host)])
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(h) for h in hosts]), False
            )
            .sign(key, hashes.SHA256())
        )
        certfile, keyfile = folder / "cert.pem", folder / "key.pem"
        certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        keyfile.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(certfile, keyfile)
        client = ssl.create_default_context(cafile=str(certfile))
        app = web.Application()
        if configure_app is not None:
            configure_app(app, peer)
        app.router.add_post("/confirm", peer.login)
        app.router.add_post("/delivery", peer.issue)
        if peer_class is PlayerPeer:
            app.router.add_get("/{route:.*}", peer.resource)
            if policy.role_body:
                app.router.add_post(policy.path, peer.resource)
            for resource in policy.additional_roles:
                if resource.body:
                    app.router.add_post(resource.path, peer.resource)
        else:
            app.router.add_post(policy.path, peer.resource)
            if policy.path != policy.delivery.account_path:
                app.router.add_post(policy.delivery.account_path, peer.resource)
            for r in getattr(policy.delivery, "resources", ()):
                app.router.add_post(r.path, peer.resource)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        stack.push_async_callback(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server)
        await site.start()
        port = runner.addresses[0][1]

        if local_routes is not None:
            for host in hosts:
                if host in local_routes:
                    raise ValueError("duplicate test issuer or host")
                local_routes[host] = (port, certfile)
            for _, public_cert in local_routes.values():
                client.load_verify_locations(cafile=str(public_cert))

        async def resolve(connector, host, port_arg, traces=None):
            if host not in (local_routes if local_routes is not None else hosts):
                raise AssertionError("unexpected test origin")
            return [
                dict(
                    hostname=host,
                    host="127.0.0.1",
                    port=local_routes[host][0] if local_routes is not None else port,
                    family=socket.AF_INET,
                    proto=socket.IPPROTO_TCP,
                    flags=0,
                )
            ]

        stack.enter_context(
            patch.object(aiohttp.TCPConnector, "_resolve_host", resolve)
        )
        stack.enter_context(
            patch.object(aiohttp.connector, "_SSL_CONTEXT_VERIFIED", client)
        )
        origin = f"https://{issuer_host}:{port}"
        peer.config = PlayerTicketIssuer(
            policy,
            origin,
            origin + "/confirm",
            "test-client",
            "fixture.read",
            peer.key.public_key().public_bytes_raw(),
            client,
            None
            if getattr(policy.delivery, "role_exchange", None)
            else f"https://{policy.host}/delivery",
        )
        yield peer
