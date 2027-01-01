"""Tests for the pending-database-update set (and the two call sites that
drive it), which keeps a page update from being dropped silently when the
database is unreachable for longer than the task queue's retry budget.
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from birddog.database_updater import DatabaseUpdateManager, _normalize_title
from birddog.pending_updates import PendingPageUpdates, _MAX_REQUEUES, _NAMESPACE
from birddog.runtime import PageUpdateManager
from birddog.store import SQLiteKeyValueStore


def _store(testcase):
    tmpdir = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmpdir.cleanup)
    return SQLiteKeyValueStore(db_path=os.path.join(tmpdir.name, "kv.db"))


class PendingPageUpdatesKeyTests(unittest.TestCase):
    """Keys are canonical, and pre-fix keys migrate themselves."""

    NAMESPACED = "\u0410\u0440\u0445\u0456\u0432:\u0414\u0410\u0416\u041e/1/90"
    CANONICAL = "\u0414\u0410\u0416\u041e/1/90"

    def setUp(self):
        self.kv = _store(self)
        self.pending = PendingPageUpdates(self.kv)

    def test_add_stores_the_canonical_key(self):
        self.pending.add([self.NAMESPACED])
        self.assertEqual(self.pending.titles(), [self.CANONICAL])

    def test_either_form_clears_the_entry(self):
        for given in (self.NAMESPACED, self.CANONICAL):
            self.pending.add([self.NAMESPACED])
            self.pending.clear([given])
            self.assertEqual(self.pending.titles(), [], f"clear({given!r}) did not match")

    def test_both_forms_are_one_entry(self):
        self.pending.add([self.NAMESPACED, self.CANONICAL])
        self.assertEqual(self.pending.titles(), [self.CANONICAL])

    def test_either_form_counts_one_failure(self):
        self.pending.add([self.NAMESPACED])
        self.pending.record_failure([self.CANONICAL])
        self.assertEqual(self.pending._entry(self.NAMESPACED)["requeues"], 1)

    def test_a_pre_fix_key_is_migrated(self):
        # written the way the deployed code wrote it before the fix
        self.kv.insert(_NAMESPACE, self.NAMESPACED, json.dumps({"requeues": 2}))
        self.assertEqual(self.pending.titles(), [self.CANONICAL])
        # and the count it had accrued survives the move
        self.assertEqual(self.pending._entry(self.CANONICAL)["requeues"], 2)

    def test_migration_keeps_the_canonical_entry_when_both_exist(self):
        self.kv.insert(_NAMESPACE, self.NAMESPACED, json.dumps({"requeues": 2}))
        self.kv.insert(_NAMESPACE, self.CANONICAL, json.dumps({"requeues": 1}))
        self.assertEqual(self.pending.titles(), [self.CANONICAL])
        self.assertEqual(self.pending._entry(self.CANONICAL)["requeues"], 1)

    def test_migration_writes_nothing_once_canonical(self):
        self.pending.add([self.NAMESPACED])
        counting = _CountingStore(self.kv)
        PendingPageUpdates(counting).titles()
        self.assertEqual(counting.calls, ["get_all"])


# ----------------------------------------------------------------------------
# PendingPageUpdates

class PendingPageUpdatesTests(unittest.TestCase):
    def setUp(self):
        self.kv = _store(self)
        self.pending = PendingPageUpdates(self.kv)

    def test_add_then_titles_round_trips(self):
        self.pending.add(["A", "B"])
        self.assertEqual(sorted(self.pending.titles()), ["A", "B"])

    def test_titles_is_empty_to_start(self):
        self.assertEqual(self.pending.titles(), [])

    def test_clear_removes_only_named_titles(self):
        self.pending.add(["A", "B"])
        self.pending.clear(["A"])
        self.assertEqual(self.pending.titles(), ["B"])

    def test_clear_of_untracked_title_is_a_no_op(self):
        self.pending.add(["A"])
        self.pending.clear(["nope"])
        self.assertEqual(self.pending.titles(), ["A"])

    def test_failure_keeps_the_title_pending(self):
        self.pending.add(["A"])
        still_pending, given_up = self.pending.record_failure(["A"])
        self.assertEqual(still_pending, ["A"])
        self.assertEqual(given_up, [])
        self.assertEqual(self.pending.titles(), ["A"])

    def test_repeated_failure_eventually_gives_up(self):
        self.pending.add(["A"])
        for _ in range(_MAX_REQUEUES - 1):
            still_pending, given_up = self.pending.record_failure(["A"])
            self.assertEqual(still_pending, ["A"])
            self.assertEqual(given_up, [])
        still_pending, given_up = self.pending.record_failure(["A"])
        self.assertEqual(still_pending, [])
        self.assertEqual(given_up, ["A"])
        self.assertEqual(self.pending.titles(), [])

    def test_re_adding_does_not_reset_the_retry_budget(self):
        # repeated wiki edits to a page that cannot be written must not let it
        # retry forever
        self.pending.add(["A"])
        self.pending.record_failure(["A"])
        self.pending.add(["A"])
        entry = json.loads(self.kv.get(_NAMESPACE, "A"))
        self.assertEqual(entry["requeues"], 1)

    def test_failure_for_untracked_title_is_ignored(self):
        # a manual /database_update isn't tracked here; nobody asked for a retry
        still_pending, given_up = self.pending.record_failure(["manual"])
        self.assertEqual(still_pending, [])
        self.assertEqual(given_up, [])

    def test_success_after_a_failure_clears_the_title(self):
        self.pending.add(["A"])
        self.pending.record_failure(["A"])
        self.pending.clear(["A"])
        self.assertEqual(self.pending.titles(), [])

    def test_corrupt_entry_is_discarded_rather_than_raising(self):
        self.kv.insert(_NAMESPACE, "A", "not json")
        self.assertEqual(self.pending._entry("A"), None)
        self.assertEqual(self.pending.titles(), [])

    def test_add_rewrites_a_corrupt_entry_cleanly(self):
        self.kv.insert(_NAMESPACE, "A", "not json")
        self.pending.add(["A"])
        self.assertEqual(json.loads(self.kv.get(_NAMESPACE, "A")), {"requeues": 0})

    def test_failure_ignores_a_corrupt_entry_and_drops_it(self):
        self.kv.insert(_NAMESPACE, "A", "not json")
        still_pending, given_up = self.pending.record_failure(["A"])
        self.assertEqual((still_pending, given_up), ([], []))
        self.assertEqual(self.pending.titles(), [])

    def test_repeated_titles_in_one_call_are_handled_once(self):
        self.pending.add(["A", "A", "B"])
        self.assertEqual(sorted(self.pending.titles()), ["A", "B"])
        still_pending, given_up = self.pending.record_failure(["A", "A"])
        self.assertEqual(still_pending, ["A"])
        self.assertEqual(self.pending._entry("A")["requeues"], 1)

    def test_empty_input_does_not_touch_the_store(self):
        counting = _CountingStore(self.kv)
        pending = PendingPageUpdates(counting)
        pending.add([])
        pending.clear([])
        self.assertEqual(pending.record_failure([]), ([], []))
        self.assertEqual(counting.calls, [])


class _CountingStore:
    """Wraps a key-value store and records which methods were called.

    Used to pin the batching down: these paths run over the whole pending set
    on every heartbeat, so a per-title round trip is thousands of calls a
    minute against DynamoDB.
    """

    def __init__(self, inner):
        self._inner = inner
        self.calls = []

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def recorded(*args, **kwargs):
            self.calls.append(name)
            return attr(*args, **kwargs)
        return recorded


class PendingPageUpdatesBatchingTests(unittest.TestCase):
    """One call per operation, whatever the number of titles."""

    TITLES = [f"Архів:ДАЖО/1/{n}" for n in range(250)]

    def setUp(self):
        self.inner = _store(self)
        self.kv = _CountingStore(self.inner)
        self.pending = PendingPageUpdates(self.kv)

    def test_add_reads_and_writes_once(self):
        self.pending.add(self.TITLES)
        self.assertEqual(self.kv.calls, ["get_many", "insert_many"])
        self.assertEqual(len(self.pending.titles()), len(self.TITLES))

    def test_add_of_already_tracked_titles_writes_nothing(self):
        self.pending.add(self.TITLES)
        self.kv.calls.clear()
        self.pending.add(self.TITLES)
        self.assertEqual(self.kv.calls, ["get_many"])

    def test_unissued_reads_once(self):
        self.pending.add(self.TITLES)
        self.kv.calls.clear()
        self.pending.unissued(["DBU_x"])
        self.assertEqual(self.kv.calls, ["get_all"])

    def test_mark_issued_reads_and_writes_once(self):
        self.pending.add(self.TITLES)
        self.kv.calls.clear()
        self.pending.mark_issued(self.TITLES, "DBU_x")
        self.assertEqual(self.kv.calls, ["get_many", "insert_many"])

    def test_clear_removes_in_one_call(self):
        self.pending.add(self.TITLES)
        self.kv.calls.clear()
        self.pending.clear(self.TITLES)
        self.assertEqual(self.kv.calls, ["remove_many"])
        self.assertEqual(self.pending.titles(), [])

    def test_record_failure_reads_and_writes_once(self):
        self.pending.add(self.TITLES)
        self.kv.calls.clear()
        still_pending, given_up = self.pending.record_failure(self.TITLES)
        self.assertEqual(self.kv.calls, ["get_many", "insert_many"])
        self.assertEqual(len(still_pending), len(self.TITLES))
        self.assertEqual(given_up, [])

    def test_record_failure_gives_up_in_one_call(self):
        self.pending.add(self.TITLES)
        for _ in range(_MAX_REQUEUES - 1):
            self.pending.record_failure(self.TITLES)
        self.kv.calls.clear()
        still_pending, given_up = self.pending.record_failure(self.TITLES)
        # the extra write is the stale record: giving up keeps the list rather
        # than leaving it to a log line that truncates
        self.assertEqual(self.kv.calls, ["get_many", "remove_many", "insert_many"])
        self.assertEqual(still_pending, [])
        self.assertEqual(len(given_up), len(self.TITLES))
        self.assertEqual(self.pending.titles(), [])


# ----------------------------------------------------------------------------
# DatabaseUpdateManager._settle_pending_page_updates

class SettlePendingPageUpdatesTests(unittest.TestCase):
    def setUp(self):
        self.kv = _store(self)
        self.pending = PendingPageUpdates(self.kv)
        self.manager = DatabaseUpdateManager.__new__(DatabaseUpdateManager)
        self.manager._pending_page_updates = self.pending

    def _subtask(self, status, titles, kind=None, unreached=False, error=None):
        subtask = {
            "status": status,
            "payload": {
                "kind": kind or DatabaseUpdateManager._PAGE_UPDATE_KIND,
                "titles": titles,
            },
        }
        if unreached:
            subtask["unreached"] = True
        if error:
            subtask["error"] = error
        return subtask

    def test_completed_subtask_retires_its_titles(self):
        self.pending.add(["A", "B"])
        self.manager._settle_pending_page_updates(
            [self._subtask("completed", ["A"])], is_cancelled=False)
        self.assertEqual(self.pending.titles(), ["B"])

    def test_failed_subtask_leaves_its_titles_pending(self):
        self.pending.add(["A"])
        self.manager._settle_pending_page_updates(
            [self._subtask("failed", ["A"])], is_cancelled=False)
        self.assertEqual(self.pending.titles(), ["A"])

    def test_failed_subtask_consumes_one_round_of_the_budget(self):
        self.pending.add(["A"])
        for _ in range(_MAX_REQUEUES):
            self.manager._settle_pending_page_updates(
                [self._subtask("failed", ["A"])], is_cancelled=False)
        self.assertEqual(self.pending.titles(), [])

    def test_title_completed_in_one_batch_is_not_penalised_by_another(self):
        self.pending.add(["A"])
        self.manager._settle_pending_page_updates([
            self._subtask("completed", ["A"]),
            self._subtask("failed", ["A"]),
        ], is_cancelled=False)
        self.assertEqual(self.pending.titles(), [])
        # and it did not also burn a retry on the way out
        self.assertEqual(self.pending._entry("A"), None)

    def test_unreached_subtask_does_not_spend_the_budget(self):
        """The guard.

        A subtask the stall expiry failed never ran, so nothing was attempted
        against the database and it says nothing about these pages. Counting
        it is what discarded 1,372 titles on 2027-01-01: three stalled
        duplicates of one task, minutes apart, spent the whole budget.
        """
        self.pending.add(["A"])
        for _ in range(_MAX_REQUEUES * 3):
            self.manager._settle_pending_page_updates(
                [self._subtask("failed", ["A"], unreached=True)], is_cancelled=False)
        self.assertEqual(self.pending.titles(), ["A"])
        self.assertEqual(self.pending._entry("A"), {"requeues": 0})
        self.assertEqual(self.pending.stale(), {})

    def test_a_real_failure_still_spends_the_budget(self):
        # the guard must not disarm the budget for work that did run
        self.pending.add(["A"])
        for _ in range(_MAX_REQUEUES):
            self.manager._settle_pending_page_updates(
                [self._subtask("failed", ["A"])], is_cancelled=False)
        self.assertEqual(self.pending.titles(), [])

    def test_a_title_that_also_really_failed_is_counted_once(self):
        self.pending.add(["A"])
        self.manager._settle_pending_page_updates([
            self._subtask("failed", ["A"], unreached=True),
            self._subtask("failed", ["A"]),
        ], is_cancelled=False)
        self.assertEqual(self.pending._entry("A"), {"requeues": 1})

    def test_unreached_title_completed_in_another_batch_is_retired(self):
        self.pending.add(["A"])
        self.manager._settle_pending_page_updates([
            self._subtask("completed", ["A"]),
            self._subtask("failed", ["A"], unreached=True),
        ], is_cancelled=False)
        self.assertEqual(self.pending.titles(), [])

    def test_giving_up_records_the_title_as_stale(self):
        # the list must outlive the log line, which truncated when it mattered
        self.pending.add(["A"])
        for _ in range(_MAX_REQUEUES):
            self.manager._settle_pending_page_updates(
                [self._subtask("failed", ["A"], error="HTTP 503")], is_cancelled=False)
        self.assertEqual(self.pending.titles(), [])
        stale = self.pending.stale()
        self.assertEqual(list(stale), ["A"])
        self.assertEqual(stale["A"]["reason"], "HTTP 503")
        self.assertTrue(stale["A"]["at"])

    def test_cancelled_task_retires_its_titles(self):
        # a cancel is deliberate; don't keep retrying it
        self.pending.add(["A"])
        self.manager._settle_pending_page_updates(
            [self._subtask("failed", ["A"])], is_cancelled=True)
        self.assertEqual(self.pending.titles(), [])

    def test_document_subtasks_are_ignored(self):
        self.pending.add(["A"])
        self.manager._settle_pending_page_updates(
            [self._subtask("failed", ["A"], kind=DatabaseUpdateManager._DOC_UPDATE_KIND)],
            is_cancelled=False)
        self.assertEqual(self.pending.titles(), ["A"])
        self.assertEqual(self.pending._entry("A")["requeues"], 0)


# ----------------------------------------------------------------------------
# PageUpdateManager.heartbeat() -- the re-issue half

class _FakeLRU:
    def __init__(self):
        self.evicted = []

    def evict(self, title, runtime):
        self.evicted.append(title)


class _FakeRuntime:
    def __init__(self):
        self.database_update_enabled = False
        self.database_auto_update_enabled = True
        self.page_lru = _FakeLRU()
        self.update_calls = []
        self.live_tasks = []
        self._issued = 0

    def update_to_database(self, titles, deep=False, update_locations=False):
        self.update_calls.append(list(titles))
        self._issued += 1
        name = f"DBU_test{self._issued}"
        self.live_tasks.append(name)
        return name

    def active_database_update_names(self):
        return list(self.live_tasks)

    def finish_updates(self):
        """Every task queued so far has left the active set."""
        self.live_tasks = []

    def lookup_by_title(self, title):
        return None

    def trim_logs(self):
        pass


class _NoOpTracker:
    def refresh(self):
        return {}


class HeartbeatReissuesUnconfirmedTests(unittest.TestCase):
    def setUp(self):
        self.kv = _store(self)
        self.manager = PageUpdateManager.__new__(PageUpdateManager)
        self.manager._tracker = _NoOpTracker()
        self.manager._runtime = _FakeRuntime()
        self.manager._kv_store = self.kv
        self.manager._pending_db_updates = PendingPageUpdates(self.kv)
        self.manager._last_redirect_sweep = None
        patcher = mock.patch("birddog.runtime.sweep_archive_root_redirects", return_value=0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _seed_pending_title(self, title):
        self.manager._kv_store.insert(
            self.manager._PENDING_TITLE_UPDATES, title,
            json.dumps({"timestamp": "2026-12-16T06:00:00Z", "action": "edit"}))

    def test_new_title_is_queued_and_tracked(self):
        # titles are stored, and handed on, without the namespace: that is the
        # form start_update() reduces them to anyway, and keying on it is what
        # lets clear() match later (see PendingPageUpdates._key)
        self._seed_pending_title("Архів:ДАЖО/1/90")
        self.manager.heartbeat()
        self.assertEqual(self.manager._runtime.update_calls, [["ДАЖО/1/90"]])
        self.assertEqual(self.manager._pending_db_updates.titles(), ["ДАЖО/1/90"])

    def test_unconfirmed_title_is_re_issued_on_a_later_heartbeat(self):
        # this is the regression: the title's own pending entry is gone (the
        # child-link work retired it), but the database write never landed
        self._seed_pending_title("Архів:ДАЖО/1/90")
        self.manager.heartbeat()
        self.assertEqual(len(self.manager._runtime.update_calls), 1)

        # nothing new from the wiki, and the title is no longer in the
        # child-link pending list -- it must still go out again once the task
        # that was carrying it is no longer in flight
        self.assertEqual(
            self.manager._kv_store.get_all(self.manager._PENDING_TITLE_UPDATES), [])
        self.manager._runtime.finish_updates()
        self.manager.heartbeat()
        self.assertEqual(self.manager._runtime.update_calls,
                         [["ДАЖО/1/90"], ["ДАЖО/1/90"]])

    def test_confirmed_title_is_not_re_issued(self):
        self._seed_pending_title("Архів:ДАЖО/1/90")
        self.manager.heartbeat()
        self.manager._pending_db_updates.clear(["Архів:ДАЖО/1/90"])
        self.manager.heartbeat()
        self.assertEqual(len(self.manager._runtime.update_calls), 1)

    def test_title_is_retired_by_the_form_the_task_reports(self):
        """The regression this whole class exists for.

        PageUpdateManager hands add() a namespaced title; start_update() strips
        the namespace, so complete_task() reports the stripped form and that is
        what clear() receives. Keyed on the raw title, clear() never matched, so
        the title was re-issued as a task on every heartbeat for ever.
        """
        self._seed_pending_title("Архів:ДАЖО/1/90")
        self.manager.heartbeat()
        self.assertEqual(len(self.manager._runtime.update_calls), 1)

        # exactly what DatabaseUpdateManager._settle_pending_page_updates does
        self.manager._pending_db_updates.clear([_normalize_title("Архів:ДАЖО/1/90")])
        self.assertEqual(self.manager._pending_db_updates.titles(), [])

        self.manager.heartbeat()
        self.assertEqual(len(self.manager._runtime.update_calls), 1,
                         "a confirmed title must not be re-issued")

    def test_failure_counts_against_a_title_the_task_reports(self):
        # record_failure() takes its titles from the same payload, so it could
        # not find them either: _MAX_REQUEUES never counted and the give-up
        # path was unreachable
        self._seed_pending_title("Архів:ДАЖО/1/90")
        self.manager.heartbeat()
        pending = self.manager._pending_db_updates
        reported = _normalize_title("Архів:ДАЖО/1/90")

        still_pending, given_up = pending.record_failure([reported])
        self.assertEqual((still_pending, given_up), ([reported], []))
        self.assertEqual(pending._entry(reported)["requeues"], 1)

    def test_no_duplicate_task_while_one_is_live(self):
        """The 2026-12-29 amplifier.

        The heartbeat re-issues its whole pending set, so a title waiting
        behind a long task used to collect a fresh copy of that task every
        five minutes -- 42 live DBU_ tasks for one batch of ~1,440 titles,
        2,841 subtasks of identical work, which starved the queue until the
        copies stalled each other and 1,372 titles were discarded.
        """
        self._seed_pending_title("Архів:ДАЖО/1/90")
        self.manager.heartbeat()
        for _ in range(5):
            self.manager.heartbeat()
        self.assertEqual(self.manager._runtime.update_calls, [["ДАЖО/1/90"]],
                         "a title already held by a live task must not be re-issued")

    def test_a_new_title_goes_out_while_another_task_is_live(self):
        # the guard is per title, not a global lock: work must keep flowing
        self._seed_pending_title("Архів:ДАЖО/1/90")
        self.manager.heartbeat()
        self._seed_pending_title("Архів:ДАЖО/1/91")
        self.manager.heartbeat()
        self.assertEqual(self.manager._runtime.update_calls,
                         [["ДАЖО/1/90"], ["ДАЖО/1/91"]])

    def test_a_failed_title_goes_out_again_while_other_tasks_live(self):
        # record_failure() drops the stamp, so a title whose round failed is
        # re-issuable even though the task that carried it is still listed
        self._seed_pending_title("Архів:ДАЖО/1/90")
        self.manager.heartbeat()
        self.manager._pending_db_updates.record_failure([_normalize_title("Архів:ДАЖО/1/90")])
        self.manager.heartbeat()
        self.assertEqual(len(self.manager._runtime.update_calls), 2)

    def test_nothing_queued_when_auto_update_is_disabled(self):
        self.manager._runtime.database_auto_update_enabled = False
        self._seed_pending_title("Архів:ДАЖО/1/90")
        self.manager.heartbeat()
        self.assertEqual(self.manager._runtime.update_calls, [])
        self.assertEqual(self.manager._pending_db_updates.titles(), [])


class PendingPageUpdatesIssueTests(unittest.TestCase):
    """unissued() and mark_issued(): one live task per title, liveness-checked."""

    def setUp(self):
        self.kv = _store(self)
        self.pending = PendingPageUpdates(self.kv)
        self.pending.add(["a/1/1", "a/1/2"])

    def test_unstamped_titles_are_all_issuable(self):
        self.assertEqual(sorted(self.pending.unissued([])), ["a/1/1", "a/1/2"])

    def test_a_title_held_by_a_live_task_is_not_issuable(self):
        self.pending.mark_issued(["a/1/1"], "DBU_x")
        self.assertEqual(self.pending.unissued(["DBU_x"]), ["a/1/2"])

    def test_a_title_whose_task_died_is_issuable_again(self):
        self.pending.mark_issued(["a/1/1"], "DBU_x")
        # the stamp is checked against what is live, not treated as a flag, so
        # a task that died without settling its titles cannot strand them
        self.assertEqual(sorted(self.pending.unissued(["DBU_other"])),
                         ["a/1/1", "a/1/2"])

    def test_mark_issued_keeps_the_requeue_count(self):
        self.pending.record_failure(["a/1/1"])
        self.pending.mark_issued(["a/1/1"], "DBU_x")
        self.assertEqual(self.pending._entry("a/1/1"),
                         {"requeues": 1, "task": "DBU_x"})

    def test_mark_issued_does_not_resurrect_a_cleared_title(self):
        # a title confirmed between being issued and being stamped stays gone
        self.pending.clear(["a/1/1"])
        self.pending.mark_issued(["a/1/1", "a/1/2"], "DBU_x")
        self.assertEqual(self.pending.titles(), ["a/1/2"])

    def test_mark_issued_without_a_task_name_is_a_no_op(self):
        self.pending.mark_issued(["a/1/1"], None)
        self.assertEqual(self.pending._entry("a/1/1"), {"requeues": 0})

    def test_a_title_still_pending_is_not_recorded_stale(self):
        self.pending.record_failure(["a/1/1"])
        self.assertEqual(self.pending.stale(), {})

    def test_clear_stale_forgets_the_record(self):
        for _ in range(_MAX_REQUEUES):
            self.pending.record_failure(["a/1/1"])
        self.assertEqual(list(self.pending.stale()), ["a/1/1"])
        self.pending.clear_stale(["a/1/1"])
        self.assertEqual(self.pending.stale(), {})

    def test_a_later_success_leaves_the_stale_record_alone(self):
        # it is a record of what went stale and when, not live state
        for _ in range(_MAX_REQUEUES):
            self.pending.record_failure(["a/1/1"])
        self.pending.add(["a/1/1"])
        self.pending.clear(["a/1/1"])
        self.assertEqual(list(self.pending.stale()), ["a/1/1"])

    def test_record_failure_drops_the_stamp(self):
        self.pending.mark_issued(["a/1/1"], "DBU_x")
        self.pending.record_failure(["a/1/1"])
        self.assertEqual(self.pending._entry("a/1/1"), {"requeues": 1})


if __name__ == "__main__":
    unittest.main()
