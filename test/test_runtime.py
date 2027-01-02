import json
import os
import tempfile
import time
import unittest
from datetime import timedelta
from unittest import mock

from birddog.log import ServiceLogger, _RateHistory
from birddog.runtime import KillSwitch, PageUpdateManager, Runtime
from birddog.store import SQLiteKeyValueStore
from birddog.pending_updates import PendingPageUpdates


# ----------------------------------------------------------------------------
# Test doubles

class FakeTracker:
    def __init__(self, updates_by_prefix):
        self._updates_by_prefix = updates_by_prefix
        self.calls = []

    def get_updates(self, prefix, cutoff_date=None):
        self.calls.append((prefix, cutoff_date))
        return dict(self._updates_by_prefix.get(prefix, {}))


class _NoOpTracker:
    """Stands in for the PageTracker heartbeat() refreshes at the top of its
    own cycle -- returns no new updates so heartbeat() moves straight on to
    processing whatever's already been seeded into the pending-updates KV."""
    def refresh(self):
        return {}


class _FakePageLRU:
    def __init__(self):
        self.evicted = []

    def evict(self, title, runtime):
        self.evicted.append(title)


class _FakeRuntimeForHeartbeat:
    def __init__(self):
        self.database_update_enabled = False  # skip the DB-sync block entirely
        self.database_auto_update_enabled = False
        self.page_lru = _FakePageLRU()

    def trim_logs(self):
        pass


# ----------------------------------------------------------------------------
# PageUpdateManager.get_updates()

class PageUpdateManagerGetUpdatesTests(unittest.TestCase):
    def _manager(self, updates_by_prefix):
        manager = PageUpdateManager.__new__(PageUpdateManager)
        manager._tracker = FakeTracker(updates_by_prefix)
        return manager

    def test_filters_by_title_in_scope_boundary(self):
        # the tracker itself does a naive startswith(); get_updates must
        # still enforce the "/" boundary title_in_scope provides
        manager = self._manager({
            "Архів:ДААРК": {
                "Архів:ДААРК/1": {"timestamp": "2026-01-01T00:00:00Z"},
                "Архів:ДААРК2/9": {"timestamp": "2026-01-01T00:00:00Z"},
            },
        })
        result = manager.get_updates(["Архів:ДААРК"])
        self.assertEqual(list(result.keys()), ["Архів:ДААРК/1"])

    def test_applies_exclude(self):
        manager = self._manager({
            "Архів:ДААРК": {
                "Архів:ДААРК/1": {"timestamp": "2026-01-01T00:00:00Z"},
                "Архів:ДААРК/2": {"timestamp": "2026-01-01T00:00:00Z"},
            },
        })
        result = manager.get_updates(["Архів:ДААРК"], exclude=["Архів:ДААРК/2"])
        self.assertEqual(list(result.keys()), ["Архів:ДААРК/1"])

    def test_queries_each_include_prefix(self):
        manager = self._manager({
            "Архів:ДААРК": {"Архів:ДААРК/1": {"timestamp": "2026-01-01T00:00:00Z"}},
            "Архів:ДАЧгО": {"Архів:ДАЧгО/1": {"timestamp": "2026-01-01T00:00:00Z"}},
        })
        result = manager.get_updates(["Архів:ДААРК", "Архів:ДАЧгО"])
        self.assertEqual(set(result.keys()), {"Архів:ДААРК/1", "Архів:ДАЧгО/1"})
        self.assertEqual({prefix for prefix, _ in manager._tracker.calls}, {"Архів:ДААРК", "Архів:ДАЧгО"})


# ----------------------------------------------------------------------------
# PageUpdateManager.heartbeat() -- move-event handling (issue #136, step 3)

class PageUpdateManagerHeartbeatMoveTests(unittest.TestCase):
    def _manager(self):
        manager = PageUpdateManager.__new__(PageUpdateManager)
        manager._tracker = _NoOpTracker()
        manager._runtime = _FakeRuntimeForHeartbeat()
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        # a dedicated temp-file-backed store, independent of cwd -- avoids
        # the shared-local-cache contamination a chdir-based fixture risks
        # when tests run concurrently or the suite is invoked more than once
        manager._kv_store = SQLiteKeyValueStore(db_path=os.path.join(tmpdir.name, "kv.db"))
        manager._pending_db_updates = PendingPageUpdates(manager._kv_store)
        manager._last_redirect_sweep = None
        # the hourly archive-root redirect sweep would otherwise call the wiki
        patcher = mock.patch("birddog.runtime.sweep_archive_root_redirects", return_value=0)
        self.mock_sweep = patcher.start()
        self.addCleanup(patcher.stop)
        return manager

    def _seed_pending(self, manager, title, update):
        manager._kv_store.insert(manager._PENDING_TITLE_UPDATES, title, json.dumps(update))

    def test_move_of_root_title_removes_its_archive_root_registration(self):
        manager = self._manager()
        old_title = "Архів:Проєкт_\"Інвентаріум\""
        self._seed_pending(manager, old_title, {
            "timestamp": "2026-06-14T10:01:37Z",
            "user": "Madvin",
            "action": "move",
            "target_title": "Архів:Інвентаріум",
        })

        with mock.patch("birddog.runtime.remove_archive_root") as mock_remove:
            manager.heartbeat()

        mock_remove.assert_called_once_with(old_title)
        self.assertIn(old_title, manager._runtime.page_lru.evicted)

    def test_move_of_non_root_title_does_not_touch_archive_roots(self):
        manager = self._manager()
        old_title = "Архів:ДААРК/100/1/5"
        self._seed_pending(manager, old_title, {
            "timestamp": "2026-08-14T02:11:53Z",
            "user": "Boh.val",
            "action": "move",
            "target_title": "Архів:ДААРК/100/1/5-new",
        })

        with mock.patch("birddog.runtime.remove_archive_root") as mock_remove:
            manager.heartbeat()

        mock_remove.assert_not_called()
        self.assertIn(old_title, manager._runtime.page_lru.evicted)

    def test_move_clears_the_pending_update_once_processed(self):
        manager = self._manager()
        old_title = "Архів:Проєкт_\"Інвентаріум\""
        self._seed_pending(manager, old_title, {
            "timestamp": "2026-06-14T10:01:37Z",
            "user": "Madvin",
            "action": "move",
            "target_title": "Архів:Інвентаріум",
        })

        with mock.patch("birddog.runtime.remove_archive_root"):
            manager.heartbeat()

        self.assertEqual(manager._kv_store.get_all(manager._PENDING_TITLE_UPDATES), [])


    # -- archive-root redirect sweep (issue #173) --

    def test_redirect_sweep_runs_on_first_heartbeat_then_hourly(self):
        manager = self._manager()
        with mock.patch("birddog.runtime.time.monotonic", return_value=1000.0):
            manager.heartbeat()
        self.assertEqual(self.mock_sweep.call_count, 1)

        # a later heartbeat inside the hour skips it
        with mock.patch("birddog.runtime.time.monotonic", return_value=1000.0 + 300):
            manager.heartbeat()
        self.assertEqual(self.mock_sweep.call_count, 1)

        # once the hour has passed it runs again
        with mock.patch("birddog.runtime.time.monotonic",
                        return_value=1000.0 + manager._REDIRECT_SWEEP_INTERVAL):
            manager.heartbeat()
        self.assertEqual(self.mock_sweep.call_count, 2)

    def test_redirect_sweep_failure_does_not_break_the_heartbeat(self):
        manager = self._manager()
        self.mock_sweep.side_effect = RuntimeError("API down")
        title = "Архів:ДААРК/100/1/5"
        self._seed_pending(manager, title, {
            "timestamp": "2026-08-14T02:11:53Z",
            "action": "delete",
        })

        manager.heartbeat()

        self.mock_sweep.assert_called_once()
        self.assertEqual(manager._kv_store.get_all(manager._PENDING_TITLE_UPDATES), [])


class RuntimeDatabaseUpdateStatusTests(unittest.TestCase):
    def make_runtime(self, with_locations=True):
        runtime = Runtime.__new__(Runtime)
        runtime._database_update_manager = mock.MagicMock()
        runtime._database_update_manager.status.return_value = {"DBU_1": {"kind": "update_pages"}}
        runtime._location_update_manager = mock.MagicMock() if with_locations else None
        if with_locations:
            runtime._location_update_manager.status.return_value = {"LOC_1": {"kind": "update_locations"}}
        return runtime

    def test_status_includes_location_tasks(self):
        self.assertEqual(set(self.make_runtime().active_database_updates), {"DBU_1", "LOC_1"})

    def test_status_without_location_manager(self):
        self.assertEqual(set(self.make_runtime(False).active_database_updates), {"DBU_1"})

    def test_cancel_routes_by_owning_manager(self):
        runtime = self.make_runtime()
        runtime.cancel_update("LOC_1")
        runtime._location_update_manager.cancel.assert_called_once_with("LOC_1")
        runtime._database_update_manager.cancel.assert_not_called()
        runtime.cancel_update("DBU_1")
        runtime._database_update_manager.cancel.assert_called_once_with("DBU_1")


class _KillSwitchRuntime:
    """Just the part of Runtime the KillSwitch touches."""

    def __init__(self):
        self.pauses = 0

    def pause(self):
        self.pauses += 1


class _StubServiceLogger:
    """Stands in for the process-wide logger singleton.

    load_logs() raises: the KillSwitch must not query the log any more, and a
    queried 6h window measured 1,648 RCU per evaluation, so a regression that
    reintroduced the query would be expensive and silent.
    """

    def __init__(self, flush_error=None):
        self._rate_history = _RateHistory()
        self.flushes = 0
        self._flush_error = flush_error

    @property
    def rate_history(self):
        return self._rate_history

    def flush(self):
        self.flushes += 1
        if self._flush_error:
            raise self._flush_error

    def load_logs(self, *args, **kwargs):
        raise AssertionError("the KillSwitch must not query the service log")


class KillSwitchTests(unittest.TestCase):
    def setUp(self):
        self.stub = _StubServiceLogger()
        previous = ServiceLogger._logger
        ServiceLogger._logger = self.stub
        self.addCleanup(lambda: setattr(ServiceLogger, "_logger", previous))
        self.runtime = _KillSwitchRuntime()
        self.now = time.time()

    def _switch(self, thresholds=None, flush_error=None):
        if flush_error is not None:
            self.stub._flush_error = flush_error
        switch = KillSwitch(self.runtime)
        if thresholds is not None:
            switch._kill_thresholds = thresholds
        return switch

    def _spec(self, minutes, resource, metric, threshold):
        return {"timedelta": {"minutes": minutes},
                "limits": [{"resource": resource, "metric": metric, "threshold": threshold}]}

    def _record(self, resource, per_minute, minutes, size=0, end_offset=0):
        """Fill `minutes` whole minutes at `per_minute` calls each."""
        for m in range(minutes):
            at = self.now - (minutes - 1 - m + end_offset) * 60
            for _ in range(per_minute):
                self.stub.rate_history.record(resource, size, now=at)

    # -- one rule, both jobs ------------------------------------------------

    def test_a_burst_trips_a_short_window_before_the_window_fills(self):
        # the reason the KillSwitch exists: a catastrophic burst must be
        # caught on accumulated volume, not after the window has filled
        self._record("KVStore", 25000, 1)
        switch = self._switch([self._spec(5, "KVStore", "count_per_minute", 5000)])
        switch.heartbeat()
        self.assertEqual(self.runtime.pauses, 1)

    def test_the_same_burst_does_not_trip_the_long_window(self):
        # one minute at 25,000 is 69/min averaged over 6h, far under 600
        self._record("KVStore", 25000, 1)
        switch = self._switch([self._spec(360, "KVStore", "count_per_minute", 600)])
        switch.heartbeat()
        self.assertEqual(self.runtime.pauses, 0,
                         "a burst must not trip a window it cannot fill")

    def test_the_december_rate_trips_the_long_window(self):
        # measured: 921-937 KVStore calls/min, flat across three days, which
        # sat at 18% of the 5,000 burst threshold and was never caught
        self._record("KVStore", 930, 360)
        burst = self._spec(5, "KVStore", "count_per_minute", 5000)
        long = self._spec(360, "KVStore", "count_per_minute", 600)
        switch = self._switch([burst, long])
        switch.heartbeat()
        self.assertEqual(self.runtime.pauses, 1)

    def test_a_rate_under_the_long_threshold_is_left_alone(self):
        # the worst legitimate 6h span measured was 223/min
        self._record("KVStore", 223, 360)
        switch = self._switch([self._spec(360, "KVStore", "count_per_minute", 600)])
        switch.heartbeat()
        self.assertEqual(self.runtime.pauses, 0)

    def test_size_is_metered_as_well_as_count(self):
        self._record("GoogleCloudTranslate", 1, 360, size=30000)
        switch = self._switch(
            [self._spec(360, "GoogleCloudTranslate", "size_per_minute", 20000)])
        switch.heartbeat()
        self.assertEqual(self.runtime.pauses, 1)

    # -- bullet proof -------------------------------------------------------

    def test_a_failing_check_does_not_disable_the_ones_after_it(self):
        broken = {"timedelta": {"minutes": 5},
                  "limits": [{"resource": "KVStore", "metric": "not_a_metric",
                              "threshold": 1}]}
        self._record("KVStore", 25000, 1)
        switch = self._switch([broken, self._spec(5, "KVStore", "count_per_minute", 5000)])
        switch.heartbeat()
        self.assertEqual(self.runtime.pauses, 1,
                         "a bad spec must disable only itself")

    def test_a_malformed_spec_does_not_crash_the_heartbeat(self):
        switch = self._switch([{"nonsense": True}])
        switch.heartbeat()  # must not raise
        self.assertEqual(self.runtime.pauses, 0)

    def test_a_flush_failure_does_not_stop_the_checks(self):
        self._record("KVStore", 25000, 1)
        switch = self._switch([self._spec(5, "KVStore", "count_per_minute", 5000)],
                              flush_error=RuntimeError("dynamodb down"))
        switch.heartbeat()
        self.assertEqual(self.runtime.pauses, 1,
                         "the thresholds must be evaluated whether or not the flush worked")

    # -- the flush and the query --------------------------------------------

    def test_the_heartbeat_flushes_the_service_log(self):
        # the flush used to be a side effect of querying the log here
        switch = self._switch([])
        switch.heartbeat()
        self.assertEqual(self.stub.flushes, 1)

    def test_the_heartbeat_issues_no_log_query(self):
        self._record("KVStore", 100, 10)
        switch = self._switch()  # the real configured thresholds
        switch.heartbeat()       # _StubServiceLogger.load_logs would raise
        self.assertEqual(self.runtime.pauses, 0)

    # -- rearm --------------------------------------------------------------

    def test_rearm_clears_the_history(self):
        self._record("KVStore", 930, 360)
        switch = self._switch([self._spec(360, "KVStore", "count_per_minute", 600)])
        switch.rearm()
        switch.heartbeat()
        self.assertEqual(self.runtime.pauses, 0,
                         "a cleared history must let the runtime run again")

    def test_unpausing_the_runtime_rearms_the_switch(self):
        """Without this the runtime cannot be resumed until the window rolls off.

        unpause() puts the state back to running; a 6h window still holding
        six hours of elevated minutes would pause it again on the next beat.
        """
        class _Recorder:
            def __init__(self): self.rearms = 0
            def rearm(self): self.rearms += 1

        runtime = Runtime.__new__(Runtime)
        runtime._state = "paused"
        runtime._update_manager = mock.Mock()
        runtime._translation_manager = mock.Mock()
        for name in ("_database_update_manager", "_location_update_manager",
                     "_commons_doc_tracker", "_wikisource_doc_tracker",
                     "_ftp_manager", "_housekeeping_manager", "_significance_manager"):
            setattr(runtime, name, None)
        runtime._killswitch = _Recorder()

        runtime.unpause()

        self.assertEqual(runtime._killswitch.rearms, 1)
        self.assertEqual(runtime._state, "running")

    def test_the_configured_span_is_long_enough_for_every_window(self):
        switch = self._switch()
        longest = max(timedelta(**spec["timedelta"]).total_seconds() / 60.
                      for spec in switch._kill_thresholds)
        self.assertGreaterEqual(self.stub.rate_history._max_minutes, longest)


if __name__ == "__main__":
    unittest.main()
