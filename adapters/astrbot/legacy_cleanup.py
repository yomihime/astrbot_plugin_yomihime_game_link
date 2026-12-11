"""One-shot compatibility maintenance requested by the native plugin config."""

import asyncio
import logging

from ...infrastructure.legacy_resources import migrate_legacy_resources
from ...infrastructure.sqlite.legacy_observations import prune_legacy_observations
from ...services.nightly_gc import maintenance_error

log = logging.getLogger(__name__)
OPTION = "cleanup_legacy_cache"


async def cleanup_after_ready(config, data_root, runtime, require_current):
    if config is None or config.get(OPTION, True) is not True:
        return
    revision = getattr(config, "_save_revision", None)
    logger = getattr(runtime, "_diagnostic_logger", log)

    def check_current():
        require_current()
        if config.get(OPTION, True) is not True or not runtime.ready:
            raise asyncio.CancelledError

    logger.info("旧缓存整理开始")
    stage = "确认运行环境"
    removed = None
    files = {}

    def result():
        return (
            "删除旧观测 %s，删除旧文件 %s（%s 字节），迁移受管文件 %s，"
            "保留无法确认的旧缓存项 %s，未验证旧资源文件 %s，缺少可用内容的旧资源 %s"
            % (
                "未确认" if removed is None else removed,
                files.get("files", "未确认"),
                files.get("bytes", "未确认"),
                files.get("moved_assets", "未确认"),
                sum(files["retained"].values()) if "retained" in files else "未确认",
                files.get("unverified_legacy_files", "未确认"),
                files.get("unavailable_legacy_assets", "未确认"),
            )
        )

    try:
        check_current()
        stage = "删除无引用旧观测"
        try:
            removed = await prune_legacy_observations(
                runtime._core.database.executor, check_current
            )
        except Exception as exc:
            logger.warning("旧缓存整理失败（%s，%s）", stage, maintenance_error(exc))
        stage = "删除已确认的旧缓存文件"
        from ...infrastructure.legacy_artifacts import prune_legacy_artifacts

        files = await prune_legacy_artifacts(data_root, check_current)
        check_current()
        stage = "迁移旧受管文件"
        files["moved_assets"] = await migrate_legacy_resources(
            runtime._core.file_store,
            runtime._core.database.executor,
            check_current,
            maintenance=runtime._core.repositories.resources.managed_cache.maintenance,
            report=files,
        )
        files.setdefault("unverified_legacy_files", 0)
        files.setdefault("unavailable_legacy_assets", 0)
        check_current()
        if removed is None:
            logger.warning("旧缓存整理部分完成，旧观测留待重载重试。%s", result())
            return
        stage = "保存清理开关"
        save_async = getattr(config, "save_config_async", None)
        save = getattr(config, "save_config", None)
        if not callable(save_async) and not callable(save):
            logger.warning(
                "旧缓存整理部分完成（%s，宿主未提供配置保存接口）。%s",
                stage,
                result(),
            )
            return
        # Let AstrBot merge this single field with its current configuration.
        # Its async writer orders snapshots by revision on concurrent saves.
        patch = {OPTION: False}

        async def save_if_current():
            check_current()
            if getattr(config, "_save_revision", None) != revision:
                return False
            if callable(save_async):
                return await save_async(patch)
            return save(patch)

        work = asyncio.create_task(save_if_current())
        try:
            saved = await asyncio.shield(work)
        except asyncio.CancelledError:
            await work
            raise
        except Exception:
            require_current()
            current_revision = getattr(config, "_save_revision", None)
            if config.get(OPTION) is False and (
                revision is None or current_revision == revision + 1
            ):
                config[OPTION] = True
            raise
        if saved is False:
            logger.warning(
                "旧缓存整理部分完成（%s，较新的配置保存已取代本次复位）。%s",
                stage,
                result(),
            )
        else:
            logger.info("旧缓存整理完成，清理开关已关闭。%s", result())
    except asyncio.CancelledError:
        logger.warning("旧缓存整理中断（%s）。%s", stage, result())
        raise
    except Exception as exc:
        # An unacknowledged request remains pending on disk on the next load.
        logger.warning(
            "旧缓存整理未完成（%s，%s），重载可重试。%s",
            stage,
            maintenance_error(exc),
            result(),
        )
