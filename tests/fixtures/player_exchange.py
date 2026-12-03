"""Cooperating loopback issuer with durable per-operation reservations and receipts."""

import secrets
import sqlite3
from contextlib import closing
from hashlib import sha256

import jwt
from aiohttp import web


class LiveIssuer:
    def __init__(self, database, issue):
        self.database, self.issue = database, issue
        self.actions = []
        self.disconnect = False
        self.unconfirmed = False
        self.receipt_mutator = None
        with closing(sqlite3.connect(database)) as db:
            db.execute(
                "CREATE TABLE exchanges(operation TEXT PRIMARY KEY, parent TEXT, permit TEXT, receipt TEXT)"
            )
            db.commit()

    def configure(self, app, peer):
        async def dispatch(request):
            policy = peer.config.policy
            token = request.headers["Authorization"].removeprefix("Bearer ")
            grant = jwt.decode(
                token,
                peer.key.public_key(),
                algorithms=["EdDSA"],
                issuer=peer.config.issuer,
                audience="https://" + policy.host,
            )
            body = await request.json()
            action = body["action"]
            keys = {
                "action",
                "operation",
                "account",
                "kind",
                "input_sha256",
                "source",
                "module",
                "capability",
                "contract",
                "purpose",
                "parent",
            }
            if action == "exchange":
                keys.add("permit")
            if (
                set(body) != keys
                or action not in ("exchange", "status")
                or grant["sub"] != body["account"]
                or grant["read_contract"] != body["contract"]
                or body["module"] != policy.module_id
                or body["source"] != policy.source_id
                or body["capability"] != policy.capability_id
                or body["purpose"] != grant["scope"]
                or body["kind"] not in ("cookie", "session")
                or body["input_sha256"] not in grant["exchange_inputs"][body["kind"]]
                or sha256(token.encode("ascii")).hexdigest() != body["parent"]
            ):
                raise web.HTTPForbidden()
            self.actions.append((action, body["kind"]))
            with closing(sqlite3.connect(self.database)) as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT parent,permit,receipt FROM exchanges WHERE operation=?",
                    (body["operation"],),
                ).fetchone()
                if action == "status":
                    if row is not None:
                        if row[0] == body["parent"] and row[1]:
                            return web.json_response({"permit": row[1]})
                        return web.json_response(
                            {"receipt": row[2]}
                            if row[0] == body["parent"] and row[2]
                            else {"pending": True}
                        )
                    permit = secrets.token_urlsafe(32)
                    db.execute(
                        "INSERT INTO exchanges VALUES (?,?,?,NULL)",
                        (body["operation"], body["parent"], permit),
                    )
                    db.commit()
                    return web.json_response({"permit": permit})
                if row is None or row[:2] != (body["parent"], body["permit"]):
                    raise web.HTTPConflict()
                db.execute(
                    "UPDATE exchanges SET permit=NULL WHERE operation=?",
                    (body["operation"],),
                )
                # Consumed before performing the one-time business exchange.
                db.commit()
                code, reference, inputs, credential = self.issue(
                    body["kind"], body["input_sha256"], grant
                )
                fresh = dict(
                    grant,
                    exchange_inputs=inputs,
                    credential_sha256=credential,
                    exchange_result={
                        "parent": body["parent"],
                        "operation": body["operation"],
                        "code": code,
                        "reference": reference,
                    },
                )
                if self.receipt_mutator:
                    self.receipt_mutator(fresh)
                receipt = jwt.encode(fresh, peer.key, algorithm="EdDSA")
                if not self.unconfirmed:
                    db.execute(
                        "UPDATE exchanges SET receipt=? WHERE operation=?",
                        (receipt, body["operation"]),
                    )
                    db.commit()
                if self.disconnect or self.unconfirmed:
                    request.transport.close()
                    return web.Response(status=503)
                return web.json_response({"receipt": receipt})

        app.router.add_post(peer.policy.delivery.exchange_path, dispatch)
