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
        self.before_response = None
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
            schema = policy.delivery.exchange_fields
            projection = (
                policy.delivery.exchange_profile if "profile_id" in body else None
            )
            if projection:
                if (
                    projection.name != body["profile_id"]
                    or body.get("kind") != "session"
                    or "profile_consent" not in grant
                ):
                    raise web.HTTPForbidden()
                keys.add("profile_id")
                schema = projection.fields
            device = policy.delivery.device_enrollment and body.get("kind") in (
                "device_register",
                "device_login",
                "device_save",
                "device_initialize",
            )
            permitted = grant["exchange_inputs"].get(
                "cookie" if device else body["kind"], []
            )
            if projection:
                permitted = grant["profile_consent"]["inputs"]
            if device and "device_profile" in grant:
                profile = grant["device_profile"]
                value = (
                    "device-profile-v1:"
                    + profile["session_sha256"]
                    + ":"
                    + profile["profile_sha256"]
                )
                permitted = [sha256(value.encode("ascii")).hexdigest()]
                if profile["fingerprint_sha256"] and body["kind"] == "device_register":
                    raise web.HTTPForbidden()
            standalone = policy.delivery.role_exchange == "device_initialize"
            if standalone:
                if body.get("kind") != "device_initialize":
                    raise web.HTTPForbidden()
                permitted = [grant["device_input_sha256"]]
            elif body.get("kind") == "device_initialize":
                permitted = [grant["device_profile"]["initialize_sha256"]]
            typed = schema is not None and schema.kind == body.get("kind")
            if typed:
                keys |= {"territory", "result_format"}
            if action == "exchange":
                keys.add("permit")
            if (
                set(body) != keys
                or typed
                and (
                    body["territory"] != schema.territory
                    or body["result_format"]
                    != ("profile-v1" if projection else "fields-v1")
                )
                or action not in ("exchange", "status")
                or grant["sub"] != body["account"]
                or grant["read_contract"] != body["contract"]
                or body["module"] != policy.module_id
                or body["source"] != policy.source_id
                or body["capability"] != policy.capability_id
                or body["purpose"] != grant["scope"]
                or not (device or standalone)
                and body["kind"] not in ("cookie", "session")
                or body["input_sha256"] not in permitted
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
                details = (
                    {"territory": schema.territory, "kind": schema.kind, **reference}
                    if typed
                    else {"reference": reference}
                )
                if projection:
                    details["profile_id"] = body["profile_id"]
                fresh = dict(
                    grant,
                    exchange_inputs=inputs,
                    credential_sha256=credential,
                    exchange_result={
                        "parent": body["parent"],
                        "operation": body["operation"],
                        "code": code,
                        **details,
                    },
                )
                if standalone:
                    result = fresh["exchange_result"]
                    result["metadata"] = result.pop("reference")
                elif device:
                    previous = grant["exchange_result"]
                    details = fresh["exchange_result"]
                    del details["code"]
                    details.update(
                        reference=previous["reference"],
                        metadata=reference,
                        codes=[*previous.get("codes", []), code],
                    )
                    if body["kind"] == "device_initialize":
                        details.update(
                            metadata=previous["metadata"], initialization=reference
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
                if self.before_response is not None:
                    await self.before_response()
                return web.json_response({"receipt": receipt})

        app.router.add_post(peer.policy.delivery.exchange_path, dispatch)
