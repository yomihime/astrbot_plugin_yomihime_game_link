"""Generic management and public envelopes; only synthetic keys and isolated data."""

import base64
import json
import os
import unittest
from unittest.mock import patch

from ygl_test_subject.adapters.astrbot.web_public import (
    HostPublicWebValidator,
    WebPublicRejected,
    invocation_envelope,
    page_invocation,
)
from ygl_test_subject.core.contracts.validation_boundary import validate_contract
from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
from ygl_test_subject.infrastructure.secret_store import SQLiteSecretStore
from ygl_test_subject.services.configuration.defaults import IMAGE_THEME

from tests.fixtures.managed_font import OfflineManagedFont
from tests.host import test_admin_pages as admin_fixture


class GenericEnvelopeTests(unittest.TestCase):
    def test_dashboard_uses_same_inner_budget_without_decoding_twice(self):
        data = {
            "owner": "a/b",
            "page": "p",
            "capability_id": "c",
            "parameters": {"q": "字"},
        }
        size = len(json.dumps(data).encode())
        data["parameters"]["q"] += "a" * (4096 - size)
        expected = invocation_envelope(json.dumps(data).encode())
        with patch("json.loads", side_effect=AssertionError("already decoded")):
            self.assertEqual(
                page_invocation({**data, "page_session": "proof"}), expected
            )
        data["parameters"]["q"] += "a"
        with self.assertRaises(WebPublicRejected):
            page_invocation(data)
        data["parameters"]["q"] = [0] * 512
        with self.assertRaises(WebPublicRejected):
            page_invocation(data)

    def test_closed_bounded_envelope_and_same_local_page_are_owner_isolated(self):
        payload = {
            "owner": "example/demo",
            "page": "items",
            "capability_id": "lookup",
            "parameters": {"query": "safe"},
        }
        self.assertEqual(
            invocation_envelope(json.dumps(payload).encode()),
            ("example/demo", "items", "lookup", {"query": "safe"}),
        )
        for field in ("role", "endpoint", "grant"):
            with self.assertRaises(WebPublicRejected):
                invocation_envelope(json.dumps({**payload, field: "admin"}).encode())
        with self.assertRaises(WebPublicRejected):
            invocation_envelope(b'{"owner":"example/demo","owner":"other/demo"}')
        validator = HostPublicWebValidator(
            1,
            lambda *_: True,
            bindings={
                ("example/demo", "items", "lookup"): ("example/demo", "lookup"),
                ("other/demo", "items", "lookup"): ("other/demo", "lookup"),
            },
            clock=lambda: 0,
            wall_clock=lambda: 0,
        )
        validator.attach(object())
        ticket = validator.begin(("example/demo", "items", "lookup"), "synthetic", 100)
        proof = validator.mint(ticket)
        with self.assertRaises(WebPublicRejected):
            validator.consume(
                proof, module_id="other/demo", capability_id="lookup", generation=1
            )
        binding = validator.consume(
            proof, module_id="example/demo", capability_id="lookup", generation=1
        )
        self.assertTrue(validator.is_current(proof, binding))
        validator.revoke(proof)
        self.assertFalse(validator.is_current(proof, binding))

    def test_current_injected_codec_readiness_has_no_file_or_old_secret_access(self):
        class Provider:
            def get_key(self):
                return bytes(range(32))

        store = object.__new__(SQLiteSecretStore)
        store.codec = AESGCMSecretCodec(Provider())
        self.assertEqual(
            store.encryption_readiness(),
            {"ready": True, "state": "ready", "reason_code": "ready"},
        )
        store.codec = None
        self.assertEqual(store.encryption_readiness()["state"], "unavailable")


class UnifiedManagementHostTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = admin_fixture.AdminPagesTests.asyncSetUp
    asyncTearDown = admin_fixture.AdminPagesTests.asyncTearDown
    call = admin_fixture.AdminPagesTests.call

    async def configure_ready_core(self):
        rows = (await self.call("read", {})).json()["data"]
        response = await self.call(
            "update",
            {
                "module_id": "game_link/core",
                "expected_revision": rows["game_link/core"]["revision"],
                "updates": [
                    {
                        "field": IMAGE_THEME.name,
                        "mode": "replace",
                        "value": IMAGE_THEME.default,
                    }
                ],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        rows = (await self.call("read", {})).json()["data"]
        response = await self.call(
            "recover",
            {
                "expected_revisions": {
                    owner: row["revision"] for owner, row in rows.items()
                },
            },
        )
        # A fresh current configuration is already running; recovery is only
        # authorized while configuration-blocked, never as an extra restart API.
        self.assertEqual(response.status_code, 403, response.text)
        self.assertTrue(self.runtime.core_runtime.started)
        self.assertFalse(self.runtime.core_runtime.configuration_blocked)

    async def test_disable_unload_preserves_configuration_and_trusted_restore(self):
        await self.configure_ready_core()
        core = self.runtime.core_runtime
        with patch.dict(
            os.environ,
            {
                "YGL_SECRET_KEY": base64.b64encode(
                    self.runtime.core_runtime.managed_keys.get_key()
                ).decode()
            },
        ):
            credential = (await self.call("credential-status", {})).json()["data"][
                "ff14/ff14"
            ]
            saved = await self.call(
                "credential-update",
                {
                    "module_id": "ff14/ff14",
                    "expected_revision": credential["revision"],
                    "updates": [
                        {
                            "field": "credential_fflogs_cn",
                            "mode": "replace",
                            "value": {
                                "client_id": "synthetic-id",
                                "client_secret": "synthetic-secret",
                            },
                        }
                    ],
                },
            )
            self.assertEqual(saved.status_code, 200, saved.text)
        from yomihime_game_link_sdk.services import ConfigTarget

        target = validate_contract(
            ConfigTarget("astrbot_plugin_yomihime_game_link", "ff14/ff14")
        )
        saved_metadata = (await core.config_repository.current(target)).secret_metadata
        before = (await self.call("read", {})).json()["data"]
        response = await self.call("modules", {})
        self.assertEqual(response.status_code, 200, response.text)
        row = response.json()["data"]
        response = await self.call(
            "module-enabled",
            {
                "module_id": "ff14/ff14",
                "enabled": False,
                "expected_registry_revision": row["registry_revision"],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(core.registry.is_active("ff14/ff14"))
        self.assertEqual((await self.call("read", {})).json()["data"], before)
        response = await self.call(
            "module-unload",
            {
                "module_id": "ff14/ff14",
                "expected_registry_revision": core.registry.snapshot().revision,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["data"]["data_retained"])
        self.assertNotIn("ff14/ff14", core.registry.snapshot().modules)
        self.assertEqual(
            (await core.config_repository.current(target)).secret_metadata,
            saved_metadata,
        )
        self.assertEqual(
            (await self.call("read", {})).json()["data"],
            {"game_link/core": before["game_link/core"]},
        )
        self.assertEqual(
            (await self.call("credential-catalog", {})).json()["data"]["fields"], []
        )
        self.assertEqual((await self.call("credential-status", {})).json()["data"], {})
        denied = await self.call(
            "credential-update",
            {
                "module_id": "ff14/ff14",
                "expected_revision": before["ff14/ff14"]["revision"],
                "updates": [{"field": "credential_fflogs_cn", "mode": "clear"}],
            },
        )
        self.assertEqual(denied.status_code, 403)
        self.assertFalse(
            any(
                f["module_id"] == "ff14/ff14"
                for f in (await self.call("catalog", {})).json()["data"]["fields"]
            )
        )
        response = await self.call(
            "module-enabled",
            {
                "module_id": "ff14/ff14",
                "enabled": True,
                "expected_registry_revision": core.registry.snapshot().revision,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(core.registry.is_active("ff14/ff14"))
        self.assertEqual(
            (await core.config_repository.current(target)).secret_metadata,
            saved_metadata,
        )
        self.assertEqual(
            (await self.call("credential-status", {})).json()["data"]["ff14/ff14"][
                "fields"
            ]["credential_fflogs_cn"],
            "configured",
        )
        response = await self.call(
            "module-enabled",
            {
                "module_id": "other/demo",
                "enabled": True,
                "expected_registry_revision": core.registry.snapshot().revision,
            },
        )
        self.assertEqual(response.status_code, 403)

    async def test_late_ordinary_and_credential_update_cannot_commit_after_unload(self):
        import asyncio

        from ygl_test_subject.core.contracts.administration import AdminOperation

        from yomihime_game_link_sdk.services import ConfigTarget

        await self.configure_ready_core()
        for endpoint, updates in (
            (
                "update",
                [
                    {
                        "field": "ff14_calendar_default_days",
                        "mode": "replace",
                        "value": 12,
                    }
                ],
            ),
            ("credential-update", [{"field": "credential_fflogs_cn", "mode": "clear"}]),
        ):
            core = self.runtime.core_runtime
            ops = core.admin_operations
            target = validate_contract(
                ConfigTarget("astrbot_plugin_yomihime_game_link", "ff14/ff14")
            )
            before = await core.config_repository.current(target)
            entered, release = asyncio.Event(), asyncio.Event()
            original = ops.authorization.authorize

            async def paused(operation, **kwargs):
                grant = await original(operation, **kwargs)
                if operation is AdminOperation.UPDATE_CONFIG:
                    entered.set()
                    await release.wait()
                return grant

            with patch.object(ops.authorization, "authorize", paused):
                pending = asyncio.create_task(
                    self.call(
                        endpoint,
                        {
                            "module_id": "ff14/ff14",
                            "expected_revision": before.revision,
                            "updates": updates,
                        },
                    )
                )
                await asyncio.wait_for(entered.wait(), 5)
                result = await self.call(
                    "module-unload",
                    {
                        "module_id": "ff14/ff14",
                        "expected_registry_revision": core.registry.snapshot().revision,
                    },
                )
                self.assertEqual(result.status_code, 200, result.text)
                release.set()
                result = await pending
                self.assertEqual(result.status_code, 403, result.text)
            after = await core.config_repository.current(target)
            self.assertEqual(after.values, before.values)
            self.assertEqual(after.secret_metadata, before.secret_metadata)
            result = await self.call(
                "module-enabled",
                {
                    "module_id": "ff14/ff14",
                    "enabled": True,
                    "expected_registry_revision": core.registry.snapshot().revision,
                },
            )
            self.assertEqual(result.status_code, 200, result.text)

    async def test_preflight_current_codec_only_and_no_credential_projection(self):
        key = self.runtime.core_runtime.managed_keys.get_key()
        with patch.dict(os.environ, {}, clear=True):
            response = await self.call("credential-readiness", {})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json()["data"],
                {"ready": True, "state": "ready", "reason_code": "ready"},
            )
        conflicting = bytes([key[0] ^ 1]) + key[1:]
        with patch.dict(
            os.environ, {"YGL_SECRET_KEY": base64.b64encode(conflicting).decode()}
        ):
            self.assertEqual(
                (await self.runtime.core_runtime.managed_keys.status())["state"],
                "source_conflict",
            )
            response = await self.call("credential-readiness", {})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json()["data"],
                {
                    "ready": False,
                    "state": "unavailable",
                    "reason_code": "secret_encryption_unavailable",
                },
            )
        with patch.dict(os.environ, {"YGL_SECRET_KEY": base64.b64encode(key).decode()}):
            response = await self.call("credential-readiness", {})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json()["data"],
                {"ready": True, "state": "ready", "reason_code": "ready"},
            )
        self.assertEqual(
            (await self.call("credential-readiness", {"key": "synthetic"})).status_code,
            400,
        )


class NeutralPublicHostTests(unittest.IsolatedAsyncioTestCase):
    """Actual fixed Host handler, Runtime, Core and disk handlers; no game gate."""

    async def asyncSetUp(self):
        import tempfile
        from pathlib import Path

        from ygl_test_subject.adapters.astrbot.runtime import AstrBotRuntime
        from ygl_test_subject.services.core_runtime import CoreRuntime

        from tests.fixtures.settings_module import write_settings_module
        from tests.host.test_ff14_pages import _Context
        from tests.services.test_admin_operations import _Codec, _MessagePort, _Renderer
        from tests.services.test_unified_settings import NeutralModuleSettingsTests
        from yomihime_game_link_sdk.display import DisplayLimits

        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.root = Path(self.temp.name)
        extensions = self.root / "extensions"
        self.owners = tuple(
            write_settings_module(extensions, p, p)
            for p in ("first", "second", "denied")
        )
        self.runtime = AstrBotRuntime(
            _Context(),
            font_manager_factory=OfflineManagedFont,
            plugin_root=self.root,
            data_dir=self.root,
            config={"web_public_origin": "https://ui.test"},
        )
        self.runtime._generation = 1
        self.runtime._ready = True
        self.validator = HostPublicWebValidator(
            1,
            self.runtime._web_current,
            bindings={
                (owner, "items", "inspect"): (owner, "inspect") for owner in self.owners
            },
        )
        self.core = CoreRuntime(
            database=self.root / "runtime.sqlite3",
            extension_root=extensions,
            file_root=self.root / "files",
            secret_root=self.root / "secrets",
            secret_codec=_Codec(),
            http_transport=lambda r: r,
            renderer=_Renderer(),
            display_limits=validate_contract(DisplayLimits(2, 4096)),
            message_port=_MessagePort(),
            admin_context_validator=lambda *_: False,
            host_ingress_validator=lambda *_: False,
            config_principal_id="fixture",
            identity_namespace="fixture",
            pump_interval=3600,
            cleanup_timeout=1,
            managed_module_owners=set(self.owners),
            public_web_validator=self.validator,
            public_web_capabilities=frozenset(
                (owner, capability)
                for owner in self.owners[:2]
                for capability in ("inspect", "private.inspect", "write.change")
            ),
        )
        self.runtime._core = self.core
        self.runtime._web_validator = self.validator
        self.validator.attach(self.core)
        await self.core.start()
        from ygl_test_subject.core.contracts.administration import AdminOperation

        self.modules = self.core.admin_authorization.register_source(
            "modules",
            resources=self.core.admin_operations.module_resources(),
            operations={
                AdminOperation.LIST_MODULES,
                AdminOperation.SET_ENABLED,
                AdminOperation.UNLOAD_MODULE,
            },
        )
        self.proof = NeutralModuleSettingsTests.proof.__get__(self)
        context = self.proof(self.modules)
        for owner in self.owners:
            await self.core.admin_operations.set_enabled(
                None,
                owner,
                True,
                expected_registry_revision=self.core.registry.snapshot().revision,
                authorization=context,
            )
        self.modules.end(context)
        from ygl_test_subject.adapters.astrbot.public_pages import PublicPages

        self.pages = PublicPages(_Context(), self.runtime)
        self.pages.register()

    async def asyncTearDown(self):
        self.pages.close()
        await self.core.close(timeout=1)
        self.temp.cleanup()

    async def call(self, owner, parameters=None, *, page="items", capability="inspect"):
        import sys

        from tests.host.test_ff14_pages import _host_contracts, _request

        web, _ = _host_contracts()
        request = _request(
            web,
            body={
                "owner": owner,
                "page": page,
                "capability_id": capability,
                "parameters": parameters or {},
            },
            path="/api/plug/astrbot_plugin_yomihime_game_link/invoke",
        )
        handler = next(
            h for route, h in self.pages._registrations if route.endswith("/invoke")
        )
        with (
            patch.dict(sys.modules, {"astrbot.api.web": web}),
            web.bind_request_context(request),
        ):
            return await handler()

    async def test_two_owners_same_page_and_declaration_cannot_authorize(self):
        for owner in self.owners[:2]:
            result = await self.call(owner)
            self.assertEqual(result.status_code, 200, result.body)
            self.assertEqual(
                json.loads(result.body)["data"]["model_facts"], {"owner": owner}
            )
        result = await self.call(self.owners[2])
        self.assertNotEqual(
            json.loads(result.body).get("data", {}).get("status"), "success"
        )
        for page, cap in (
            ("other", "inspect"),
            ("items", "undeclared.write"),
            ("items", "private.read"),
        ):
            result = await self.call(self.owners[0], page=page, capability=cap)
            self.assertGreaterEqual(result.status_code, 400)
        for capability in ("private.inspect", "write.change"):
            rejected = await self.call(self.owners[0], capability=capability)
            self.assertNotEqual(
                json.loads(rejected.body).get("data", {}).get("status"), "success"
            )
        ticket = self.validator.begin(
            (self.owners[0], "items", "inspect"),
            "synthetic",
            int(__import__("time").time()) + 30,
        )
        proof = self.validator.mint(ticket)
        result = await self.core.invoke_public_web(
            self.owners[1], "inspect", {}, proof=proof
        )
        self.assertNotEqual(result.status.value, "success")
        self.validator.revoke(ticket)

    async def test_public_facts_512_513_and_document_32_33_boundaries(self):
        for parameters, allowed in (
            ({"nodes": 509}, True),
            ({"nodes": 510}, False),
            ({"blocks": 32}, True),
            ({"blocks": 33}, False),
            ({"privacy": "private"}, False),
        ):
            result = await self.call(self.owners[0], parameters)
            data = json.loads(result.body).get("data", {})
            self.assertEqual(
                data.get("status") == "success", allowed, (parameters, result.body)
            )
        from ygl_test_subject.adapters.astrbot.web_public import (
            WebPublicRejected,
            project_result,
        )

        from yomihime_game_link_sdk.display import DisplayDocument, TextBlock
        from yomihime_game_link_sdk.results import (
            CapabilityResult,
            FactDocument,
            ResultStatus,
        )

        nested = validate_contract(
            CapabilityResult(
                "neutral",
                ResultStatus.SUCCESS,
                validate_contract(
                    DisplayDocument("N", "N", (validate_contract(TextBlock("N")),))
                ),
                model_facts=validate_contract(
                    FactDocument(
                        {"rows": [{"a": 1, "b": 2, "c": 3} for _ in range(200)]}
                    )
                ),
            )
        )
        with self.assertRaises(WebPublicRejected):
            project_result(nested)
        original = self.core.resource_visibility.contains_non_public_resource_reference

        async def private(value):
            return value == "private-fixture-resource"

        self.core.resource_visibility.contains_non_public_resource_reference = private
        try:
            result = await self.call(
                self.owners[0], {"reference": "private-fixture-resource"}
            )
            self.assertNotEqual(json.loads(result.body)["data"]["status"], "success")
        finally:
            self.core.resource_visibility.contains_non_public_resource_reference = (
                original
            )

    async def test_old_epoch_disable_and_unload_deny_public_execution(self):
        owner = self.owners[0]
        context = self.proof(self.modules)
        ticket = self.validator.begin(
            (owner, "items", "inspect"),
            "synthetic",
            int(__import__("time").time()) + 30,
        )
        proof = self.validator.mint(ticket)
        await self.core.admin_operations.set_enabled(
            None,
            owner,
            False,
            expected_registry_revision=self.core.registry.snapshot().revision,
            authorization=context,
        )
        result = await self.core.invoke_public_web(owner, "inspect", {}, proof=proof)
        self.assertNotEqual(result.status.value, "success")
        self.validator.revoke(ticket)
        result = await self.call(owner)
        self.assertNotEqual(
            json.loads(result.body).get("data", {}).get("status"), "success"
        )
        await self.core.admin_operations.unload_module(
            None,
            owner,
            expected_registry_revision=self.core.registry.snapshot().revision,
            authorization=context,
        )
        result = await self.call(owner)
        self.assertNotEqual(
            json.loads(result.body).get("data", {}).get("status"), "success"
        )
        self.modules.end(context)
