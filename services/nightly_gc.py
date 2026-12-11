"""One restart-stable local-time maintenance round per installation and day."""

import hashlib
import sqlite3

from .runtime_effect_gate import EffectRejected


def _start_minute(seed, day):
    digest = hashlib.sha256(seed + day.encode("ascii")).digest()
    return 2 * 60 + int.from_bytes(digest[:8], "big") % 240


def maintenance_error(exc):
    name = type(exc).__name__
    original = (
        exc if isinstance(exc, sqlite3.Error) else exc.__cause__ or exc.__context__
    )
    if isinstance(original, sqlite3.Error):
        code = getattr(original, "sqlite_errorcode", None)
        if type(code) is int:
            return f"{name} sqlite_code={code}"
    return name


class MaintenanceFailureLog:
    def __init__(self, logger, operation):
        self.logger = logger
        self.operation = operation
        self.failed_stages = set()

    def failed(self, stage, exc):
        if stage not in self.failed_stages:
            self.failed_stages.add(stage)
            self.logger.warning(
                "%s失败（%s，%s）", self.operation, stage, maintenance_error(exc)
            )

    def recovered(self, stage):
        if stage in self.failed_stages:
            self.failed_stages.remove(stage)
            self.logger.info("%s已恢复（%s）", self.operation, stage)


class NightlyGC:
    def __init__(self, core):
        self.core = core
        self.executor = core.database.executor
        self.seed = None
        self.completed_day = ""
        self.day = ""
        self.continuing = False
        self.pending = {}
        self.next_space = 0.0
        self.logger = core._pump_logger
        self.failures = MaintenanceFailureLog(self.logger, "夜间清理")
        self.active = False
        self.stage = "读取调度状态"
        self.space_status = "not_run"
        self.reclaimed_bytes = 0

    def interrupt(self, reason):
        if self.active:
            self.active = False
            self.logger.warning(
                "夜间清理中断（%s，%s），待处理=%s，最近阶段=%s，"
                "SQLite=%s，已归还 %d 字节",
                self.day,
                reason,
                "、".join(self.pending) or "SQLite 回收或轮次登记",
                self.stage,
                self.space_status,
                self.reclaimed_bytes,
            )

    def _local_now(self):
        # Resolve the deployment timezone for this instant, including DST.
        return self.core._utc_clock().astimezone()

    async def _cache(self):
        # The byte limit may stop the page well before the row limit.
        return await self.core.repositories.cache.prune_expired() > 0

    async def _snapshots(self):
        scheduler = self.core.b04_repositories.scheduler
        await scheduler.prune_snapshots()
        return await scheduler.has_snapshot_backlog()

    async def _outputs(self):
        return (
            await self.core.root_output_repository.prune_expired(
                now=self.core._utc_clock()
            )
            >= 128
        )

    async def _history(self):
        return await self.core.b04_repositories.deliveries.prune_history(
            now=self.core._utc_clock()
        )

    async def step(self, *, budget_pending):
        """Start at most one bounded page. True asks for a short yielding tick."""
        try:
            return await self._step(budget_pending=budget_pending)
        except (PermissionError, EffectRejected) as exc:
            self.failures.failed(self.stage, exc)
            raise
        except Exception as exc:
            self.failures.failed(self.stage, exc)
            return False

    async def _step(self, *, budget_pending):
        now = self._local_now()
        in_window = 2 <= now.hour < 6
        if self.active and (not in_window or self.day != now.date().isoformat()):
            self.interrupt("02:00–06:00 窗口已结束")
        if not in_window:
            return False
        if self.seed is None:
            self.stage = "读取调度状态"
            (
                self.seed,
                self.completed_day,
                self.continuing,
            ) = await self.executor.run_read(
                lambda unit: tuple(
                    unit.execute(
                        "SELECT seed,completed_day,continuing_reclaim FROM nightly_gc_state WHERE singleton=1"
                    ).fetchone()
                )
            )
            self.failures.recovered(self.stage)
            now = self._local_now()
        day = now.date().isoformat()
        if (
            not 2 <= now.hour < 6
            or day <= self.completed_day
            or now.hour * 60 + now.minute < _start_minute(self.seed, day)
        ):
            return False
        if self.day != day:
            self.day = day
            self.next_space = 0.0
            self.space_status = "not_run"
            self.reclaimed_bytes = 0
            self.pending = {
                "过期查询缓存": (self._cache, 0.0),
                "历史投递": (self._history, 0.0),
                "过期输出": (self._outputs, 0.0),
                "无引用快照": (self._snapshots, 0.0),
                "过期受管资源": (
                    self.core.repositories.resources.managed_cache.prune_expired,
                    0.0,
                ),
                "过期任务": (self.core.jobs.prune_expired, 0.0),
            }
        if not self.active:
            self.active = True
            self.logger.info("夜间清理开始（%s）", day)
        tick = self.core._monotonic_clock()
        if self.pending:
            for stage, (work, retry_at) in self.pending.items():
                if tick >= retry_at:
                    break
            else:
                return False
            self.stage = stage
            try:
                backlog = await work()
            except (PermissionError, EffectRejected):
                raise
            except Exception as exc:
                del self.pending[stage]
                self.pending[stage] = (work, tick + 60)
                self.failures.failed(stage, exc)
            else:
                self.failures.recovered(stage)
                del self.pending[stage]
                if backlog:
                    # Rotate backlogs so a large class never monopolizes the window.
                    self.pending[stage] = (work, 0.0)
            return True

        self.stage = "等待缓存预算清理" if budget_pending else "回收 SQLite 空间"
        if budget_pending or tick < self.next_space:
            return False
        self.next_space = tick + 60
        status, reclaimed = await self.executor.reclaim_free_space(
            continuing=bool(self.continuing)
        )
        self.space_status = status
        self.reclaimed_bytes += reclaimed
        if status == "busy":
            return False
        self.failures.recovered(self.stage)
        if status == "partial":
            # SQLite commits the continuation bit together with the page moves.
            self.continuing = True
        else:
            continuing = self.continuing and status == "low_space"
            self.stage = "登记轮次结果"
            await self.executor.run_transaction(
                lambda unit: unit.execute(
                    "UPDATE nightly_gc_state SET completed_day=max(completed_day,?),"
                    "continuing_reclaim=? WHERE singleton=1",
                    (day, int(continuing)),
                ).rowcount,
                begin_mode="IMMEDIATE",
            )
            self.failures.recovered(self.stage)
            self.completed_day = day
            self.continuing = continuing
            self.active = False
            detail = {
                "idle": "未执行空间回收",
                "compacted": "空间回收完成",
                "offline_required": "空间回收需离线转换，参见 README 的旧缓存与大数据库",
                "low_space": "可用磁盘空间不足，未继续回收",
            }[status]
            if status == "idle" and self.reclaimed_bytes:
                detail = "空间回收完成"
            emit = (
                self.logger.warning
                if status in {"offline_required", "low_space"}
                else self.logger.info
            )
            emit(
                "夜间清理完成（%s），过期数据清理完成，SQLite=%s，归还 %d 字节",
                day,
                detail,
                self.reclaimed_bytes,
            )
        return False
