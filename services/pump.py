"""Own the independent scheduler workers and bounded, generation-local status."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime

from .nightly_gc import MaintenanceFailureLog, NightlyGC
from .runtime_effect_gate import EffectRejected

_CACHE_MAINTENANCE_INTERVAL = 60


@dataclass(slots=True)
class WorkerStatus:
    state: str = "waiting"
    failure: str | None = None
    exit_reason: str | None = None
    last_success_at: str | None = None
    successful_scans: int = 0

    def succeeded(self, now: datetime):
        self.state = "running"
        self.failure = None
        self.last_success_at = now.isoformat()
        self.successful_scans = min(2**31 - 1, self.successful_scans + 1)

    def failed(self, code):
        self.state = "failed"
        self.failure = code


class BackgroundPump:
    def __init__(self, core):
        self.core = core
        self.workers = {
            name: WorkerStatus()
            for name in ("collections", "events", "digests", "maintenance")
        }
        self.gc_completed_day = None
        self.gc_pending = 0

    def snapshot(self):
        return {
            "schema_version": 1,
            "tasks": {name: asdict(status) for name, status in self.workers.items()},
            "gc_completed_day": self.gc_completed_day,
            "gc_pending_stages": self.gc_pending,
        }

    async def _watch(self, name, work, *args, ready=None):
        status = self.workers[name]
        status.exit_reason = None
        try:
            if ready is not None:
                status.state = "waiting"
                await ready.wait()
            status.state = "running"
            reason = await work(*args)
        except asyncio.CancelledError:
            status.exit_reason = "cancelled"
            raise
        except Exception:
            status.failed("operation_failed")
            status.exit_reason = "operation_failed"
            raise
        else:
            status.exit_reason = reason or "stopped"
            if reason:
                status.failed(reason)
        finally:
            status.state = "stopped"

    async def _deliver(self, status, dispatch):
        while self.core._accepting:
            try:
                await dispatch(one_page=True)
            except (PermissionError, EffectRejected):
                return "authority_rejected"
            except Exception:
                status.failed("operation_failed")
                self.core._pump_logger.warning(
                    "delivery page failed code=operation_failed"
                )
                await asyncio.sleep(max(1, self.core._pump_interval))
                continue
            status.succeeded(self.core._utc_clock())
            await asyncio.sleep(self.core._pump_interval)

    async def maintain_caches(self) -> str | None:
        core = self.core
        nightly = NightlyGC(core)
        budget_log = MaintenanceFailureLog(core._pump_logger, "缓存容量清理")
        budget_stage = "回收超出预算的查询缓存"
        budget_pending = False
        next_budget = 0.0
        reason = "插件停止或重载"
        try:
            while core._accepting:
                tick = core._monotonic_clock()
                if tick >= next_budget:
                    try:
                        budget_pending = await core.repositories.cache.maintain_budget()
                    except (PermissionError, EffectRejected) as exc:
                        budget_log.failed(budget_stage, exc)
                        reason = "缓存容量清理权限已失效"
                        return "authority_rejected"
                    except Exception as exc:
                        budget_pending = True
                        budget_log.failed(budget_stage, exc)
                        next_budget = tick + _CACHE_MAINTENANCE_INTERVAL
                    else:
                        budget_log.recovered(budget_stage)
                        next_budget = tick + (
                            0.25 if budget_pending else _CACHE_MAINTENANCE_INTERVAL
                        )
                try:
                    more = await nightly.step(budget_pending=budget_pending)
                except (PermissionError, EffectRejected):
                    reason = "夜间清理权限已失效"
                    return "authority_rejected"
                maintenance = self.workers["maintenance"]
                if budget_log.failed_stages or nightly.failures.failed_stages:
                    maintenance.failed("operation_failed")
                else:
                    maintenance.succeeded(core._utc_clock())
                self.gc_completed_day = nightly.completed_day or None
                self.gc_pending = len(nightly.pending)
                delay = 0.25 if more else _CACHE_MAINTENANCE_INTERVAL
                await asyncio.sleep(
                    min(delay, max(0, next_budget - core._monotonic_clock()))
                )
        finally:
            nightly.interrupt(reason)

    async def run(self):
        core = self.core
        ready = asyncio.Event()
        tasks = [
            asyncio.create_task(
                self._watch("maintenance", self.maintain_caches),
                name="ygl-cache-maintenance",
            )
        ]
        for name, dispatch in (
            ("events", core.delivery.dispatch_due_events),
            ("digests", core.delivery.dispatch_due_digests),
        ):
            tasks.append(
                asyncio.create_task(
                    self._watch(
                        name, self._deliver, self.workers[name], dispatch, ready=ready
                    ),
                    name=f"ygl-{name}-delivery",
                )
            )
        try:
            await self._watch("collections", core._pump_collections, ready)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
