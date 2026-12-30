"""Thin native AstrBot entrypoint; business code loads from the current installation."""

from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Star, register

from .bootstrap.dependencies import (
    RUNTIME_REQUIREMENTS,
    missing_requirements,
    refresh_installed_health,
    restore_requirements,
)
from .bootstrap.loader import CoreGeneration, load_installed_core
from .extensions.hot_update_protocol import HOST_RELEASE_SCHEMA
from .extensions.release_limits import RuntimeBundleError


def _startup_error_origin(error, runtime_namespace):
    """Keep the innermost frame owned by this shell or its mounted Core."""
    entry = error.__traceback__
    origin = None
    while entry is not None:
        frame = entry.tb_frame
        module = frame.f_globals.get("__name__")
        if type(module) is str and (
            module.startswith(__package__ + ".")
            or (
                type(runtime_namespace) is str
                and module.startswith(runtime_namespace + ".")
                and not module.startswith(runtime_namespace + ".packages.p_")
            )
        ):
            component = module.rsplit(".", 1)[-1]
            function = frame.f_code.co_name
            if (
                component.isascii()
                and component.isidentifier()
                and len(component) <= 96
                and function.isascii()
                and (function.isidentifier() or function == "<module>")
                and len(function) <= 96
            ):
                origin = f"{component}.{function}:{entry.tb_lineno}"
        entry = entry.tb_next
    return origin


def _sqlite_readonly_details(error):
    facts = vars(error).get("ygl_readonly_facts")
    if type(facts) is not dict:
        return []
    fields = []
    for key, allowed in (
        ("db_file", ("runtime.sqlite3", "other")),
        ("storage_layout", ("private", "legacy_review_required", "unspecified")),
    ):
        value = facts.get(key)
        if type(value) is str and value in allowed:
            fields.append(f"{key}={value}")

    def add_number(key, expected, minimum, maximum):
        if key not in facts:
            return
        value = facts[key]
        if value is None:
            fields.append(f"{key}=unknown")
        elif type(value) is expected and minimum <= value <= maximum:
            fields.append(f"{key}={value}")

    add_number("db_bytes", int, 0, 2**63 - 1)
    add_number("win_readonly", bool, 0, 1)
    add_number("query_only", int, 0, 1)
    add_number("win_db_write", int, 0, 0xFFFFFFFF)
    add_number("win_dir_add_file", int, 0, 0xFFFFFFFF)
    for sidecar in ("journal", "wal", "shm"):
        readonly_key = f"{sidecar}_readonly"
        write_key = f"win_{sidecar}_write"
        write = facts.get(write_key)
        absent = type(write) is int and write == -1
        if not absent or facts.get(readonly_key) is not None:
            add_number(readonly_key, bool, 0, 1)
        add_number(write_key, int, -1, 0xFFFFFFFF)
    return fields


def _startup_cause(error):
    cause = error.__cause__
    if cause is None and not error.__suppress_context__:
        cause = error.__context__
    return cause


def _missing_dependency(exc):
    if isinstance(exc, ModuleNotFoundError) and type(exc.name) is str:
        return RUNTIME_REQUIREMENTS.get(exc.name)
    return None


def _startup_error_details(error, runtime_namespace=None):
    """Describe startup failures without copying messages, paths or arbitrary codes."""
    sqlite3 = sys.modules.get("sqlite3")
    cause = _startup_cause(error)
    fields = []
    for label, exc in (("type", error), ("cause", cause)):
        if exc is None:
            continue
        name = type(exc).__name__
        if len(name) > 96 or not name.isascii() or not name.isidentifier():
            name = "Exception"
        fields.append(f"{label}={name}")
        if spec := _missing_dependency(exc):
            fields.append(f"missing={spec}")
        if sqlite3 is not None and isinstance(exc, getattr(sqlite3, "Error", ())):
            sqlite_name = getattr(exc, "sqlite_errorname", None)
            if (
                type(sqlite_name) is str
                and sqlite_name.startswith("SQLITE_")
                and type(vars(sqlite3).get(sqlite_name)) is int
            ):
                fields.append(f"sqlite_errorname={sqlite_name}")
            sqlite_code = getattr(exc, "sqlite_errorcode", None)
            if (
                type(sqlite_code) is int
                and sqlite_code & 0xFF == sqlite3.SQLITE_READONLY
            ):
                fields.extend(_sqlite_readonly_details(exc))
        if isinstance(exc, OSError):
            winerror = getattr(exc, "winerror", None)
            if type(winerror) is int and 0 <= winerror <= 0xFFFFFFFF:
                fields.append(f"winerror={winerror}")
    code = vars(error).get("code")
    if type(code) is str and code in {
        "artifact_tampered",
        "bundle_budget_exceeded",
        "bundle_changed",
        "bundle_file_invalid",
        "bundle_file_missing",
        "bundle_link_rejected",
        "bundle_tree_budget_exceeded",
        "cache_changed",
        "cache_core_head_migration_required",
        "cache_identity_unavailable",
        "cache_key_rejected",
        "cache_metadata_budget_exceeded",
        "cache_path_rejected",
        "cache_pins_invalid",
        "cache_tree_budget_exceeded",
        "coordinator_conflict",
        "core_identity_mismatch",
        "core_installation_changed",
        "core_release_invalid",
        "core_release_replay",
        "core_release_sequence_conflict",
        "core_signature_invalid",
        "core_signature_missing",
        "installation_changed",
        "installation_root_unavailable",
        "invalid_package_mount",
        "private_sdk_missing",
        "release_head_limit",
        "reserved_package_path",
        "resource_unavailable",
        "unlisted_file",
    }:
        fields.append(f"code={code}")
    for label, exc in (("cause_at", cause), ("at", error)):
        if exc is not None:
            origin = _startup_error_origin(exc, runtime_namespace)
            if origin is not None:
                fields.append(f"{label}={origin}")
                break
    return " ".join(fields)


@register(
    "astrbot_plugin_yomihime_game_link",
    "yomihime",
    "如月怜的游戏连结：聚合游戏角色、战绩与资讯。",
    "0.2.17",
)
class YomihimeGameLink(Star):
    """Hold no canonical SDK, business objects or mutable resource imports."""

    def __init__(self, context, config=None):
        super().__init__(context, config)
        from astrbot.api.star import StarTools

        self._host_context = context
        self._host_config = config
        self._plugin_root = Path(__file__).resolve().parent
        self._data_root = Path(
            StarTools.get_data_dir("astrbot_plugin_yomihime_game_link")
        )
        self._runtime = None
        self._generation = None
        self._pages = None
        self._admin_pages = None
        self._start_task = None
        self._cleanup_task = None
        self._stage = "初始化"
        self._dependency_failure = False
        self._stopping = False
        self._state = "initializing"

    async def initialize(self):
        await super().initialize()
        if self._start_task is None:
            self._start_task = asyncio.create_task(
                self._start_generation(), name="ygl-core-acquire"
            )
            self._start_task.add_done_callback(self._observe_start)
        # Native Host callbacks may hold their own management lock. A parked
        # predecessor must never make initialize wait on that lock's release.
        await asyncio.sleep(0)

    def _observe_start(self, work):
        if not work.cancelled():
            work.exception()  # Failure was reported before cleanup began.

    def _start_stage(self, stage):
        self._stage = stage
        logger.info("游戏连结启动中（%s）。", stage)

    async def _start_generation(self):
        identity = {"author": "yomihime", "name": "astrbot_plugin_yomihime_game_link"}
        bundle = None
        try:
            self._start_stage("安装清单")
            bundle = await asyncio.to_thread(load_installed_core, self._plugin_root)
            if bundle.release_doc["plugin_id"] != identity:
                raise RuntimeBundleError("core_identity_mismatch")
            self._installed_version = bundle.release_doc["release"]
            self._installed_digest = bundle.release_digest
            guard = self._host_installation_guard(identity, self._installed_version)
            if not guard():
                raise RuntimeBundleError("core_installation_changed")
            self._start_stage("运行所有权")
            await self._run_installed(bundle, guard)
        except BaseException as exc:
            self._state = "failed"
            namespace = getattr(bundle, "namespace", None)
            if not isinstance(exc, asyncio.CancelledError):
                self._dependency_failure = any(
                    _missing_dependency(item) for item in (exc, _startup_cause(exc))
                )
                logger.error(
                    "游戏连结在%s阶段启动失败（%s）。",
                    self._stage,
                    _startup_error_details(exc, namespace),
                )
            try:
                generation = self._generation
                if generation is not None and generation.receipt is not None:
                    generation.sync_fence()
                    if not self._stopping:
                        # The coordinator retains the task and only releases after
                        # a successful quiet proof. A failed task stays fenced.
                        result = await generation.terminate(timeout=0.25)
                        if result["state"] != "quiet":
                            logger.warning(
                                "游戏连结启动清理尚未完成，运行所有权仍受保护。"
                            )
                elif bundle is not None:
                    bundle.release()
            except Exception as cleanup_error:
                logger.error(
                    "游戏连结启动清理失败（%s）。",
                    _startup_error_details(cleanup_error, namespace),
                )
            raise

    def _host_installation_guard(self, identity, version):
        def matching_registration():
            matches = tuple(
                item
                for item in self._host_context.get_all_stars()
                if item.activated is True
                and item.author == identity["author"]
                and item.name == identity["name"]
            )
            if len(matches) != 1:
                return None
            item = matches[0]
            if (
                item.star_cls is self
                and item.root_dir_name == self._plugin_root.name
                and type(item.version) is str
                and item.version.removeprefix("v") == version
            ):
                return item
            return None

        authorized = matching_registration()
        path = getattr(getattr(authorized, "module", None), "__file__", None)
        if (
            type(path) is not str
            or Path(path).resolve() != self._plugin_root / "main.py"
        ):
            return lambda: False

        def check():
            return (
                matching_registration() is authorized
                and getattr(getattr(authorized, "module", None), "__file__", None)
                == path
            )

        return check

    async def _run_installed(self, bundle, host_is_current):
        generation = CoreGeneration(
            self,
            self._host_context,
            self._data_root,
            bundle,
            host_is_current=host_is_current,
            close_host_pages=self._close_pages,
        )
        self._generation = generation
        while not self._stopping:
            generation.require_installation()
            result = await generation.acquire()
            if result["state"] == "acquired":
                break
            if result["state"] == "rejected":
                reason = result.get("error")
                if type(reason) is str and reason in (
                    "invalid_input",
                    "invalid_data_dir",
                    "unsafe_lock_file",
                    "data_dir_busy",
                    "lock_unavailable",
                    "coordinator_conflict",
                    "stale_epoch",
                ):
                    logger.warning("游戏连结无法取得运行所有权（%s）。", reason)
                raise RuntimeError("core_owner_rejected")
            if self._state != result["state"]:
                logger.info("游戏连结正在等待上一代释放运行所有权。")
            self._state = result["state"]
            await asyncio.sleep(0.25)
        if self._stopping:
            if generation.receipt is None:
                bundle.release()
            else:
                generation.sync_fence()
            return
        self._state = "booting"
        self._start_stage("已取得所有权，核对安装清单")
        generation.require_installation()
        await generation.read_installed(bundle.require_current_metadata)
        if self._stopping:
            return
        generation.require_installation()
        if bundle.release_doc["schema"] != HOST_RELEASE_SCHEMA:
            self._start_stage("签名发布校验")
            await generation.read_installed(bundle.verify_signed_inventory)
            if self._stopping:
                return
            generation.require_installation()
            from .bootstrap.release_heads import admit_signed_core

            admit_signed_core(self._data_root, bundle)
        if missing_requirements():
            self._start_stage("恢复运行依赖")
            requirements = await generation.read_installed(
                bundle.read_resource, "requirements.txt"
            )
            if self._stopping:
                return
            generation.require_installation()
            await restore_requirements(generation, requirements, logger)
            if self._stopping:
                return
            generation.require_installation()
            await generation.read_installed(bundle.require_current_metadata)
            if self._stopping:
                return
            generation.require_installation()
        self._start_stage("载入已安装模块")
        namespace = bundle.mount_core()
        runtime_module = await generation.read_installed(
            importlib.import_module, namespace + ".adapters.astrbot.runtime"
        )
        if self._stopping:
            return
        generation.require_installation()
        self._runtime = runtime_module.AstrBotRuntime(
            self._host_context,
            plugin_root=bundle.resource_root,
            installed_release=bundle,
            data_dir=self._data_root,
            config=self._host_config,
        )
        generation.attach(self._runtime)
        self._pages = importlib.import_module(
            namespace + ".adapters.astrbot.public_pages"
        ).PublicPages(self._host_context, self._runtime)
        self._admin_pages = importlib.import_module(
            namespace + ".adapters.astrbot.admin_pages"
        ).AdminPages(self._host_context, self._runtime)
        self._start_stage("初始化服务")
        await self._runtime.initialize()
        if self._stopping:
            generation.sync_fence()
            return
        generation.require_installation()
        await generation.read_installed(bundle.require_current_metadata)
        if self._stopping:
            return
        generation.require_installation()
        self._start_stage("注册页面")
        self._pages.register()
        self._admin_pages.register()
        self._running_version = self._installed_version
        self._running_digest = self._installed_digest
        self._state = generation.state = "active"
        await refresh_installed_health(generation, logger)
        if self._stopping or generation.state != "active":
            return
        logger.info("游戏连结已注册页面，Core Ready=%s。", self._runtime.ready is True)
        if (
            not self._runtime.ready
            or self._host_config is None
            or self._host_config.get("cleanup_legacy_cache", True) is not True
        ):
            return
        cleanup_after_ready = importlib.import_module(
            namespace + ".adapters.astrbot.legacy_cleanup"
        ).cleanup_after_ready

        self._cleanup_task = asyncio.create_task(
            cleanup_after_ready(
                self._host_config,
                self._data_root,
                self._runtime,
                generation.require_installation,
            ),
            name="ygl-legacy-cleanup",
        )

    def _accepting(self):
        return (
            self._state == "active"
            and not self._stopping
            and self._runtime is not None
            and self._runtime.ready
        )

    def get_ygl_endpoint_v1(self):
        return (
            getattr(self._runtime, "_control_endpoint", None)
            if self._accepting()
            else None
        )

    @filter.on_plugin_loaded()
    async def plugin_loaded(self, *args, **kwargs):
        self._schedule_reconcile()

    @filter.on_plugin_unloaded()
    async def plugin_unloaded(self, *args, **kwargs):
        self._schedule_reconcile()

    def _schedule_reconcile(self):
        runtime = self._runtime
        callback = getattr(runtime, "schedule_extension_reconcile", None)
        if callable(callback):
            callback()

    def _close_pages(self):
        try:
            if self._pages is not None:
                self._pages.close()
        finally:
            if self._admin_pages is not None:
                self._admin_pages.close()

    async def terminate(self):
        self._stopping = True
        # All old gates close synchronously before the first await.
        if self._generation is not None:
            self._generation.sync_fence()
        cleanup = getattr(self, "_cleanup_task", None)
        if cleanup is not None:
            await asyncio.gather(cleanup, return_exceptions=True)
        try:
            if self._generation is not None:
                await self._generation.terminate(timeout=5.0)
        finally:
            await super().terminate()

    @filter.on_llm_request()
    async def scope_model_tools(self, event: AstrMessageEvent, req):
        if self._accepting():
            await self._runtime.scope_model_tools(event, req)

    @filter.command("ygl")
    async def game_link(self, event: AstrMessageEvent):
        if not self._accepting():
            if self._state == "failed" and self._dependency_failure:
                yield event.plain_result(
                    "游戏连结启动时缺少模块，请管理员检查当前 AstrBot 实例的"
                    "插件依赖并在补齐后重载。"
                )
                return
            status = {
                "failed": f"游戏连结在{self._stage}阶段启动失败，请管理员查看启动日志。",
                "cleanup_pending": "游戏连结正在等待上一代清理。",
                "parked": "游戏连结正在等待运行所有权。",
            }.get(self._state, "游戏连结正在初始化。")
            yield event.plain_result(status)
            return
        event.should_call_llm(True)
        text = await self._runtime.handle_event(event)
        if text is not None:
            if type(text) is str:
                yield event.plain_result(text)
            else:
                # The response belongs to the current private runtime graph.
                await self._runtime.send_help(event, text)
