from __future__ import annotations

import asyncio
import sys
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest import mock

from ygl_test_subject.modules.ff14.features.cal_eval import (
    calendar_source_spec,
)
from ygl_test_subject.modules.ff14.features.cal_ics import MAX_BYTES
from ygl_test_subject.modules.ff14.features.cal_snapshots import (
    MANUAL_COOLDOWN_SECONDS,
    CalendarSnapshots,
    source_key,
)
from ygl_test_subject.modules.ff14.features.calendar import (
    CalendarCollector,
    CalendarQuery,
)

from tests.modules.ff14.test_calendar import (
    _ConfigView,
    _event,
    _FakeHttp,
    _ics,
    _invocation,
    _Scopes,
)
from yomihime_game_link_sdk.errors import ServiceUnavailable, SourceHttpError
from yomihime_game_link_sdk.results import ErrorCode, ResultStatus
from yomihime_game_link_sdk.storage import OwnerScope
from yomihime_game_link_sdk.subscriptions import (
    CollectionKey,
    CollectionView,
    NormalizedInput,
    ObservationCompleteness,
)

BASE = datetime(2026, 9, 30, 0, tzinfo=UTC)


def feed(title="Local event", *, floating=False):
    zone = "" if floating else "Z"
    return _ics(
        _event(
            "persistent",
            f"SUMMARY:{title}",
            f"DTSTART:20260930T120000{zone}",
            f"DTEND:20260930T130000{zone}",
            "RRULE:FREQ=DAILY;COUNT=100",
        )
    )


class CalendarSnapshotsTests(unittest.IsolatedAsyncioTestCase):
    def setup_services(self, responses):
        self.now = BASE
        self.http = _FakeHttp(responses)
        self.scopes = _Scopes(self.http)
        self.services = type(
            "Services", (), {"config": _ConfigView(), "scopes": self.scopes}
        )()
        self.store = CalendarSnapshots(self.services, clock=lambda: self.now)
        self.query = CalendarQuery(
            self.services, clock=lambda: self.now, snapshots=self.store
        )
        self.records = self.scopes.bound.records

    async def sync(self, *, mode="due", region="cn"):
        return await self.store.synchronize(
            _invocation(), region, interval_seconds=21600, mode=mode
        )

    async def query_cn(self, **parameters):
        return await self.query.invoke(_invocation(), {"region": "cn", **parameters})

    async def observe(self):
        parameters = NormalizedInput({"region": "cn"})
        context = CollectionView(
            CollectionKey(
                "ff14/ff14",
                "ff14.calendar.collect",
                1,
                "ff14_calendar_primary",
                parameters,
                OwnerScope.public(),
            ),
            deadline_monotonic=1000,
            invocation=_invocation(),
        )
        return await CalendarCollector(
            self.services, clock=lambda: self.now, snapshots=self.store
        ).collect(context, parameters, None)

    async def test_missing_parser_never_claims_fetches_or_replaces_a_snapshot(self):
        self.setup_services([feed(), feed("Recovered")])
        with mock.patch.dict(sys.modules, {"icalendar": None}):
            result = await self.query_cn()
            self.assertEqual(result.error.code, ErrorCode.MODULE_UNAVAILABLE)
            self.assertFalse(self.records.rows)
            self.assertFalse(self.http.requests)
        await self.sync()
        original = self.records.rows.copy()
        self.now += timedelta(days=1)
        for name in ("icalendar", "dateutil"):
            with self.subTest(name=name), mock.patch.dict(sys.modules, {name: None}):
                with self.assertRaises(ServiceUnavailable):
                    await self.sync()
                with self.assertRaises(ServiceUnavailable):
                    await self.observe()
                result = await self.query_cn(refresh=True)
                self.assertEqual(result.error.code, ErrorCode.MODULE_UNAVAILABLE)
                self.assertEqual(self.records.rows, original)
                self.assertEqual(len(self.http.requests), 1)
        result = await self.query_cn(refresh=True)
        self.assertIn("Recovered", repr(result.document))
        self.assertEqual(len(self.http.requests), 2)

    async def test_cold_once_hot_and_expired_query_never_refetch(self):
        self.setup_services([feed()])
        first = await self.query_cn(days=30)
        self.assertIs(first.status, ResultStatus.SUCCESS)
        self.assertIn("Local event", repr(first.document))
        await self.query_cn()
        self.now += timedelta(hours=13)
        stale = await self.query_cn()
        self.assertEqual(len(self.http.requests), 1)
        self.assertIn("本地日历已陈旧", str(stale.warnings))
        self.assertEqual(stale.document.timestamps[0].value, BASE)

    async def test_query_background_and_manual_share_singleflight(self):
        self.setup_services([feed()])
        original = self.http.fetch
        entered, release = asyncio.Event(), asyncio.Event()

        async def delayed(request):
            entered.set()
            await release.wait()
            return await original(request)

        self.http.fetch = delayed
        first = asyncio.create_task(self.query_cn())
        await entered.wait()
        others = [asyncio.create_task(self.query_cn(refresh=True)) for _ in range(5)]
        background = asyncio.create_task(self.sync())
        release.set()
        results = await asyncio.gather(first, *others, background)
        self.assertTrue(all(r.status is ResultStatus.SUCCESS for r in results[:-1]))
        self.assertEqual(len(self.http.requests), 1)

    async def test_manual_cooldown_is_persistent_and_boundary_is_inclusive(self):
        self.setup_services([feed("Old"), feed("New")])
        await self.query_cn()
        restarted = CalendarSnapshots(self.services, clock=lambda: self.now)
        self.query = CalendarQuery(
            self.services, clock=lambda: self.now, snapshots=restarted
        )
        self.now += timedelta(seconds=MANUAL_COOLDOWN_SECONDS - 1)
        limited = await self.query_cn(refresh=True)
        self.assertIn("刷新间隔为5分钟", str(limited.warnings))
        self.assertEqual(len(self.http.requests), 1)
        self.now += timedelta(seconds=1)
        refreshed = await self.query_cn(refresh=True)
        self.assertIn("New", repr(refreshed.document))
        self.assertEqual(len(self.http.requests), 2)

    async def test_next_due_survives_restart(self):
        self.setup_services([feed(), feed("Later")])
        await self.sync()
        self.store = CalendarSnapshots(self.services, clock=lambda: self.now)
        self.now += timedelta(hours=6) - timedelta(seconds=1)
        await self.sync()
        self.assertEqual(len(self.http.requests), 1)
        self.now += timedelta(seconds=1)
        await self.sync()
        self.assertEqual(len(self.http.requests), 2)

    async def test_manual_refresh_does_not_postpone_background_anchor(self):
        self.setup_services([feed("Initial"), feed("Manual"), feed("Scheduled")])
        await self.sync()
        self.now += timedelta(hours=6, minutes=-1)
        await self.query_cn(refresh=True)
        self.now = BASE + timedelta(hours=6)
        await self.sync()
        self.assertEqual(len(self.http.requests), 3)
        self.assertIn("Scheduled", repr((await self.query_cn()).document))

    async def test_interval_change_reuses_anchor_and_preserves_success_time(self):
        self.setup_services([feed(), feed("Later")])
        await self.sync()
        self.now += timedelta(hours=6)
        await self.store.synchronize(_invocation(), "cn", interval_seconds=86400)
        self.assertEqual(len(self.http.requests), 1)
        self.assertEqual((await self.query_cn()).document.timestamps[0].value, BASE)
        self.now += timedelta(hours=18)
        await self.store.synchronize(_invocation(), "cn", interval_seconds=86400)
        self.assertEqual(len(self.http.requests), 2)

    async def test_failure_retains_same_source_complete_snapshot(self):
        self.setup_services(
            [
                feed("Keep"),
                SourceHttpError("timeout"),
                SourceHttpError("upstream_error"),
            ]
        )
        await self.sync()
        self.now += timedelta(hours=6)
        await self.sync()
        result = await self.query_cn()
        self.assertIs(result.status, ResultStatus.SUCCESS)
        self.assertIn("Keep", repr(result.document))
        self.assertIn("同步未成功", str(result.warnings))
        self.assertEqual(result.document.timestamps[0].value, BASE)
        self.assertEqual(len(self.http.requests), 3)

    async def test_partial_is_separate_and_empty_complete_replaces_full(self):
        partial = _ics(_event("bad", "DTSTART:INVALID", "SUMMARY:Partial"))
        self.setup_services(
            [feed("Keep"), partial, SourceHttpError("upstream_error"), _ics()]
        )
        await self.sync()
        self.now += timedelta(hours=6)
        await self.sync()
        key = source_key("cn", calendar_source_spec("cn", "ff14_calendar_primary"))
        row = self.records.rows[key]
        self.assertIn("complete", row.value)
        self.assertIn("partial", row.value)
        self.assertIn("Keep", repr((await self.query_cn()).document))
        self.now += timedelta(hours=6)
        await self.sync()
        row = self.records.rows[key]
        self.assertNotIn("partial", row.value)
        empty = await self.query_cn()
        self.assertNotIn("Keep", repr(empty.document))
        self.assertIn("当前窗口未返回活动", repr(empty.document))

    async def test_fallback_uses_reserved_budget_and_primary_success_skips_it(self):
        self.setup_services([feed("Fallback")])
        original = self.http.fetch

        async def slow_primary(request):
            if request.source_id == "ff14_calendar_primary":
                self.http.requests.append(request)
                await asyncio.Event().wait()
            return await original(request)

        self.http.fetch = slow_primary
        with mock.patch(
            "ygl_test_subject.modules.ff14.features.cal_snapshots.SOURCE_TIMEOUT_SECONDS",
            0.01,
        ):
            await self.sync()
        self.assertEqual(
            [r.source_id for r in self.http.requests],
            ["ff14_calendar_primary", "ff14_calendar_fallback"],
        )
        self.assertIn("Fallback", repr((await self.query_cn()).document))

    async def test_no_cache_failure_retries_are_bounded_across_restart(self):
        self.setup_services(
            [SourceHttpError("timeout"), SourceHttpError("timeout"), feed()]
        )
        self.assertIs((await self.query_cn()).status, ResultStatus.ERROR)
        self.query = CalendarQuery(self.services, clock=lambda: self.now)
        for _ in range(5):
            self.assertIs((await self.query_cn()).status, ResultStatus.ERROR)
        self.assertEqual(len(self.http.requests), 2)
        self.now += timedelta(minutes=5)
        self.assertIs((await self.query_cn()).status, ResultStatus.SUCCESS)
        self.assertEqual(len(self.http.requests), 3)

    async def test_transient_failure_cold_retry_and_longer_source_delay(self):
        self.setup_services(
            [
                SourceHttpError(
                    "upstream_error", status_code=503, retry_after_seconds=120
                ),
                SourceHttpError("transport_failed"),
                SourceHttpError("timeout"),
                feed("Recovered"),
            ]
        )
        self.assertIs((await self.query_cn()).error.code, ErrorCode.UPSTREAM_ERROR)
        self.query = CalendarQuery(self.services, clock=lambda: self.now)
        self.now += timedelta(seconds=59)
        blocked = await self.query_cn()
        self.assertIs(blocked.error.code, ErrorCode.RATE_LIMITED)
        self.assertEqual(blocked.error.retry_after_seconds, 1)
        self.assertEqual(len(self.http.requests), 2)
        self.now += timedelta(seconds=1)
        # Primary still cooling, but fallback actually attempted the fetch.
        self.assertIs((await self.query_cn()).error.code, ErrorCode.UPSTREAM_ERROR)
        self.assertEqual(self.http.requests[-1].source_id, "ff14_calendar_fallback")
        self.assertEqual(len(self.http.requests), 3)
        self.now += timedelta(seconds=60)
        self.assertIs((await self.query_cn()).status, ResultStatus.SUCCESS)
        self.assertEqual(self.http.requests[-1].source_id, "ff14_calendar_primary")

    async def test_429_just_before_scheduled_refresh_blocks_both_sources(self):
        failure = SourceHttpError("timeout")
        self.setup_services(
            [
                failure,
                failure,
                SourceHttpError("upstream_error", status_code=429),
                SourceHttpError(
                    "upstream_error", status_code=429, retry_after_seconds=5
                ),
                feed("Recovered"),
            ]
        )
        await self.sync()
        self.now += timedelta(hours=6) - timedelta(seconds=1)
        await self.query_cn(refresh=True)
        self.now += timedelta(seconds=1)
        await self.sync()
        blocked = await self.query_cn()
        self.assertEqual(blocked.error.retry_after_seconds, 299)
        self.assertEqual(len(self.http.requests), 4)
        self.now += timedelta(seconds=299)
        await self.sync()
        self.assertEqual(len(self.http.requests), 5)
        self.assertIn("Recovered", repr((await self.query_cn()).document))

    async def test_429_respects_longest_upstream_delay(self):
        error = SourceHttpError(
            "upstream_error", status_code=429, retry_after_seconds=600
        )
        self.setup_services([error, error, feed()])
        self.assertIs((await self.query_cn()).error.code, ErrorCode.UPSTREAM_ERROR)
        self.now += timedelta(minutes=5)
        for params in ({}, {"refresh": True}):
            blocked = await self.query_cn(**params)
            self.assertIs(blocked.error.code, ErrorCode.RATE_LIMITED)
            self.assertEqual(blocked.error.retry_after_seconds, 300)
        self.now += timedelta(minutes=5)
        self.assertIs((await self.query_cn()).status, ResultStatus.SUCCESS)

    async def test_reminder_prioritizes_completeness_in_its_own_timezone_policy(self):
        self.setup_services(
            [
                SourceHttpError("timeout"),
                feed("Usable fallback"),
                feed("Floating primary", floating=True),
            ]
        )
        await self.sync()
        self.now += timedelta(hours=6)
        await self.sync()
        observation = await self.observe()
        self.assertIs(observation.completeness, ObservationCompleteness.COMPLETE)
        self.assertEqual(observation.payload["source_id"], "ff14_calendar_fallback")
        self.assertIn("Usable fallback", repr(observation.payload["occurrences"]))
        self.assertIn("Floating primary", repr((await self.query_cn()).document))
        self.assertEqual(len(self.http.requests), 3)

    async def test_regions_and_url_fingerprints_do_not_reuse_other_data(self):
        self.setup_services([feed("CN"), feed("GLOBAL"), feed("NEW URL")])
        await self.sync()
        await self.sync(region="global")
        self.assertIn("CN", repr((await self.query_cn()).document))
        result = await self.query.invoke(_invocation(), {"region": "global"})
        self.assertIn("GLOBAL", repr(result.document))

        def changed(region, source):
            spec = calendar_source_spec(region, source)
            return replace(spec, url=spec.url + "?revision=2") if spec else None

        with mock.patch(
            "ygl_test_subject.modules.ff14.features.cal_snapshots.calendar_source_spec",
            side_effect=changed,
        ):
            result = await self.query_cn()
        self.assertIn("NEW URL", repr(result.document))
        self.assertEqual(len(self.records.rows), 2)

    async def test_raw_snapshot_preserves_floating_query_timezone_and_30_day_window(
        self,
    ):
        self.setup_services([feed(floating=True)])
        utc = await self.query_cn(days=30, timezone="UTC")
        tokyo = await self.query_cn(days=30, timezone="Asia/Tokyo")
        self.assertIs(utc.status, ResultStatus.SUCCESS)
        self.assertIs(tokyo.status, ResultStatus.SUCCESS)
        self.assertIn("12:00", repr(tokyo.document))
        self.assertEqual(len(self.http.requests), 1)
        observation = await self.observe()
        self.assertIsNot(observation.completeness, ObservationCompleteness.COMPLETE)
        self.assertEqual(len(self.http.requests), 1)

    async def test_reminders_never_fetch_and_reject_snapshot_over_48_hours(self):
        self.setup_services([feed()])
        missing = await self.observe()
        self.assertIs(missing.completeness, ObservationCompleteness.FAILED)
        self.assertEqual(self.http.requests, [])
        await self.sync()
        self.now += timedelta(hours=48)
        exact = await self.observe()
        self.assertIs(exact.completeness, ObservationCompleteness.COMPLETE)
        self.assertEqual(exact.payload["source_fetched_at"], BASE.isoformat())
        self.now += timedelta(microseconds=1)
        old = await self.observe()
        self.assertIs(old.completeness, ObservationCompleteness.FAILED)
        self.assertEqual(len(self.http.requests), 1)

    async def test_invalid_or_oversize_content_cannot_replace_complete(self):
        self.setup_services(
            [feed("Keep"), b"x" * (MAX_BYTES + 1), SourceHttpError("timeout")]
        )
        await self.sync()
        self.now += timedelta(hours=6)
        await self.sync()
        self.assertIn("Keep", repr((await self.query_cn()).document))
        self.assertTrue(
            all(
                len(str(row.value)) < MAX_BYTES + 5000
                for row in self.records.rows.values()
            )
        )

    async def test_invalid_refresh_parameter_does_not_fetch(self):
        self.setup_services([])
        self.assertIs((await self.query_cn(refresh="true")).status, ResultStatus.ERROR)
        self.assertEqual(self.http.requests, [])


class CalendarRealDiagnosticPortTests(unittest.IsolatedAsyncioTestCase):
    setup_services = CalendarSnapshotsTests.setup_services
    sync = CalendarSnapshotsTests.sync
    query_cn = CalendarSnapshotsTests.query_cn

    async def test_transport_failure_without_status_preserves_committed_fallback(self):
        from types import SimpleNamespace

        from ygl_test_subject.core.contracts.validation_boundary import (
            validate_contract,
        )
        from ygl_test_subject.modules.ff14.features.cal_diag import (
            DECLARATION,
        )
        from ygl_test_subject.services.diagnostics import (
            BoundDiagnostics,
            DiagnosticPolicy,
            DiagnosticStore,
        )

        self.setup_services([SourceHttpError("transport_failed"), feed("Fallback")])

        async def current():
            pass

        sink = DiagnosticStore()
        view = SimpleNamespace(
            invocation_id="d" * 32, module_id="ff14/ff14", module_epoch=1
        )
        self.scopes.bound.diagnostics = BoundDiagnostics(
            view,
            (validate_contract(DECLARATION),),
            DiagnosticPolicy(frozenset({"CalendarSync"})),
            sink,
            current,
        )
        await self.sync()
        collection = await self.records.collection("calendar_snapshots")
        primary = calendar_source_spec("cn", "ff14_calendar_primary")
        row = await collection.get(source_key("cn", primary))
        self.assertEqual(row.value["last_status"], "failed")
        self.assertEqual(len(self.http.requests), 2)
        result = await self.query_cn()
        self.assertIn("Fallback", repr(result.document))
        self.assertEqual(len(self.http.requests), 2)
        events = sink.snapshot()
        self.assertTrue(
            any(event["payload"].get("code") == "transport_failed" for event in events)
        )

    async def test_real_diagnostic_control_failure_stops_without_fallback(self):
        from types import SimpleNamespace

        from ygl_test_subject.core.contracts.validation_boundary import (
            validate_contract,
        )
        from ygl_test_subject.modules.ff14.features.cal_diag import (
            DECLARATION,
        )
        from ygl_test_subject.services.diagnostics import (
            BoundDiagnostics,
            DiagnosticPolicy,
            DiagnosticStore,
        )

        from yomihime_game_link_sdk import InvalidInvocation

        for failure in (InvalidInvocation(), asyncio.CancelledError()):
            with self.subTest(control=type(failure).__name__):
                self.setup_services(
                    [SourceHttpError("transport_failed"), feed("Must not fetch")]
                )
                active = True

                async def current():
                    if not active:
                        raise failure

                original = self.http.fetch

                async def revoked(request):
                    nonlocal active
                    active = False
                    return await original(request)

                self.http.fetch = revoked
                port = BoundDiagnostics(
                    SimpleNamespace(
                        invocation_id="e" * 32, module_id="ff14/ff14", module_epoch=1
                    ),
                    (validate_contract(DECLARATION),),
                    DiagnosticPolicy(frozenset({"CalendarSync"})),
                    DiagnosticStore(),
                    current,
                )
                self.scopes.bound.diagnostics = port
                with self.assertRaises(type(failure)):
                    await self.sync()
                self.assertEqual(len(self.http.requests), 1)
