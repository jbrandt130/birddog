import os
import random
import threading
import time
import unittest
import uuid

from birddog.task import (
    TaskManager,
    _now_ms,
    _STALLED_TASK_THRESHOLD_MS,
    )

# ------------------ UTILITY UNIT TESTS ------------------

task_register = {
    "a": {"length": 5, "complete": False},
    "b": {"length": 25, "complete": False},
    "c": {"length": 9, "complete": False},
    "d": {"length": 1, "complete": False},
}

class TaskTest(TaskManager):
    def __init__(self):
        super().__init__("Unit Test", auto_start=True)

    def execute_subtask(self, subtask):
        if random.uniform(0, 1) > .8:
            raise ValueError(f"failed on {subtask['payload']}")
        time.sleep(random.uniform(0, 1))
        print("subtask:", subtask['payload'])

    def complete_task(self, task_desc, subtasks, is_cancelled=False):
        global task_register
        task_register[task_desc['name']]['complete'] = True
        print("complete:", task_desc['name'])

class Test(unittest.TestCase):
    def test_task(self):
        mgr = TaskTest()
        for name, value in task_register.items():
            #mgr.create(name, list(range(value["length"])))
            mgr.create(name, [f"{name}-{x}" for x in range(value["length"])])
        while mgr.is_active():
            time.sleep(1)
            active = mgr.active_tasks()
            if not active:
                break
            for task in active:
                print(f"{task['name']}: {task['completed']}/{task['length']}")
        self.assertTrue(not mgr.active_tasks())
        for name, value in task_register.items():
            self.assertTrue(task_register[name]['complete'])

# ------------------ CANCELLATION TESTS ------------------

class BlockingTaskManager(TaskManager):
    """TaskManager whose subtasks block until released, for deterministic cancel testing."""
    def __init__(self):
        self.complete_task_called = False
        self.complete_task_subtasks = None
        self.complete_task_is_cancelled = None
        self._proceed = threading.Event()
        super().__init__("CancellationTest", auto_start=True)

    def execute_subtask(self, subtask):
        self._proceed.wait()

    def complete_task(self, task_desc, subtasks, is_cancelled=False):
        self.complete_task_called = True
        self.complete_task_subtasks = subtasks
        self.complete_task_is_cancelled = is_cancelled

    def wait_until_inactive(self, timeout=10):
        deadline = time.time() + timeout
        while self.is_active() and time.time() < deadline:
            time.sleep(0.1)


class TestCancellation(unittest.TestCase):
    def test_cancel_calls_complete_task_with_flag(self):
        """Cancelling a task should call complete_task() with is_cancelled=True."""
        mgr = BlockingTaskManager()
        task_id = mgr.create("cancel-test", list(range(5)))
        mgr.cancel(task_id)
        mgr._proceed.set()  # let subtasks run (they will be skipped as cancelled)
        mgr.wait_until_inactive()
        self.assertFalse(mgr.is_active())
        self.assertTrue(mgr.complete_task_called)
        self.assertTrue(mgr.complete_task_is_cancelled)

    def test_cancel_removes_task_from_active(self):
        """Cancelled task should be removed from active tasks after finalization."""
        mgr = BlockingTaskManager()
        task_id = mgr.create("cancel-remove-test", list(range(3)))
        mgr.cancel(task_id)
        mgr._proceed.set()
        mgr.wait_until_inactive()
        active_ids = {t["task_id"] for t in mgr.active_tasks()}
        self.assertNotIn(task_id, active_ids)

    def test_cancel_nonexistent_task(self):
        """cancel() on an unknown task_id should be a no-op (no exception)."""
        mgr = BlockingTaskManager()
        mgr._proceed.set()
        mgr.cancel("nonexistent-task-id")  # should not raise

    def test_cancel_subtask_statuses(self):
        """Subtasks of a cancelled task should have status 'cancelled' in the complete_task callback."""
        mgr = BlockingTaskManager()
        task_id = mgr.create("cancel-status-test", list(range(4)))
        mgr.cancel(task_id)
        mgr._proceed.set()
        mgr.wait_until_inactive()
        self.assertTrue(mgr.complete_task_called)
        self.assertTrue(mgr.complete_task_is_cancelled)
        cancelled_statuses = [s.get("status") for s in (mgr.complete_task_subtasks or [])]
        self.assertTrue(all(s == "cancelled" for s in cancelled_statuses))

    def test_cancel_clears_cancel_flag(self):
        """Cancel flag should be cleaned up after the task is finalized."""
        mgr = BlockingTaskManager()
        task_id = mgr.create("cancel-flag-cleanup-test", list(range(2)))
        mgr.cancel(task_id)
        mgr._proceed.set()
        mgr.wait_until_inactive()
        # After finalization the cancel flag KV entry should be gone
        self.assertFalse(mgr._is_task_cancelled(task_id))

    def test_cancel_after_completion_is_noop(self):
        """cancel() after a task already completed should be a no-op."""
        mgr = BlockingTaskManager()
        task_id = mgr.create("cancel-late-test", list(range(2)))
        mgr._proceed.set()
        mgr.wait_until_inactive()
        self.assertTrue(mgr.complete_task_called)
        mgr.cancel(task_id)  # task already gone — should not raise or do anything


# ------------------ HOLD (PAUSE) TESTS ------------------

class CountingTaskManager(TaskManager):
    """Records every subtask it executes, so a hold can be observed.

    Each instance takes its own manager name: these tests deliberately leave
    work queued, and the queue/key-value stores are shared by name, so a
    fixed name would leak state into the next test (and the next run).
    """
    def __init__(self):
        self.executed = []
        self._lock = threading.Lock()
        super().__init__(f"HoldTest-{uuid.uuid4().hex[:12]}", auto_start=True)

    def execute_subtask(self, subtask):
        with self._lock:
            self.executed.append(subtask["payload"])

    def complete_task(self, task_desc, subtasks, is_cancelled=False):
        pass

    def wait_until_inactive(self, timeout=20):
        deadline = time.time() + timeout
        while self.is_active() and time.time() < deadline:
            time.sleep(0.1)


class TestHold(unittest.TestCase):
    """Runtime.pause() calls hold() on each manager. Before this, hold() only
    gated new heartbeats, so a worker already in the loop drained the whole
    queue anyway -- which against a large backlog never ends.
    """

    def _manager(self):
        mgr = CountingTaskManager()
        self.addCleanup(self._cleanup, mgr)
        return mgr

    @staticmethod
    def _cleanup(mgr):
        """Drain whatever the test left queued, so nothing persists."""
        for task in mgr.active_tasks():
            mgr.cancel(task["task_id"])
        mgr.release()
        mgr._spawn_worker()
        mgr.wait_until_inactive()
        mgr.stop()

    def test_held_manager_starts_no_worker(self):
        mgr = self._manager()
        mgr.hold()
        mgr.create("held-task", list(range(5)))
        time.sleep(1)
        self.assertEqual(mgr.executed, [])
        # the work is queued, not lost
        self.assertEqual([t["name"] for t in mgr.active_tasks()], ["held-task"])

    def test_release_resumes_the_queued_work(self):
        mgr = self._manager()
        mgr.hold()
        mgr.create("resumed-task", list(range(5)))
        time.sleep(1)
        self.assertEqual(mgr.executed, [])
        mgr.release()
        mgr._spawn_worker()
        mgr.wait_until_inactive()
        self.assertEqual(sorted(mgr.executed), sorted(range(5)))

    def test_running_worker_exits_when_held(self):
        mgr = self._manager()
        mgr.create("exit-task", list(range(60)))
        # let the worker get into its loop, then pause mid-drain
        time.sleep(0.3)
        mgr.hold()
        deadline = time.time() + 10
        while mgr._active_workers and time.time() < deadline:
            time.sleep(0.1)
        self.assertEqual(mgr._active_workers, 0, "worker kept draining through a hold")
        self.assertLess(len(mgr.executed), 60, "worker drained the whole queue anyway")



class StallTaskManager(TaskManager):
    """Records what finalizes, and never runs a subtask unless asked.

    Its own manager name per instance: these tests leave work queued and the
    queue/key-value stores are shared by name.
    """
    def __init__(self):
        self.completed = []
        self.executed = []
        self._lock = threading.Lock()
        super().__init__(f"StallTest-{uuid.uuid4().hex[:12]}", auto_start=False)

    def execute_subtask(self, subtask):
        with self._lock:
            self.executed.append(subtask["payload"])

    def complete_task(self, task_desc, subtasks, is_cancelled=False):
        with self._lock:
            self.completed.append((task_desc, subtasks, is_cancelled))


class TestStalledTaskExpiry(unittest.TestCase):
    """A subtask that is never claimed never fails, so its task never reaches
    its length and never finalizes: complete_task() does not run, the caller is
    never told the work did not land, and the queued items stay queued. That is
    what let a ten-day backlog and 366,941 queue items build up in Dec 2026.
    """

    def _manager(self):
        mgr = StallTaskManager()
        mgr.hold()              # so create() starts no worker
        self.addCleanup(self._cleanup, mgr)
        return mgr

    @staticmethod
    def _cleanup(mgr):
        for task in mgr.active_tasks():
            mgr.cancel(task["task_id"])
        mgr.release()
        mgr._spawn_worker()
        deadline = time.time() + 20
        while mgr.is_active() and time.time() < deadline:
            time.sleep(0.1)
        mgr.stop()

    @staticmethod
    def _backdate(mgr, task_id):
        """Put task_id's last progress far enough back to count as stalled."""
        task = mgr.lookup_task(task_id)
        task["progress_ms"] = _now_ms() - (_STALLED_TASK_THRESHOLD_MS + 1000)
        mgr._update_task_progress(task)

    def test_stalled_task_fails_its_unreached_subtasks(self):
        mgr = self._manager()
        task_id = mgr.create("stalled", [{"n": i} for i in range(4)])
        self.assertEqual(mgr.executed, [])

        self._backdate(mgr, task_id)
        mgr._reap_completed_tasks()

        self.assertEqual(mgr.active_tasks(), [], "task should have finalized")
        self.assertEqual(len(mgr.completed), 1)
        _, subtasks, is_cancelled = mgr.completed[0]
        self.assertFalse(is_cancelled, "a stall is not a cancellation")
        self.assertEqual(len(subtasks), 4)
        self.assertEqual([s["status"] for s in subtasks], ["failed"] * 4)

    def test_expired_subtasks_are_marked_unreached(self):
        # the caller must be able to tell "never ran" from "ran and failed":
        # DatabaseUpdateManager refuses to spend a page's retry budget on the
        # first, and counting it anyway discarded 1,372 titles on 2027-01-01
        mgr = self._manager()
        task_id = mgr.create("stalled", [{"n": i} for i in range(4)])
        self._backdate(mgr, task_id)
        mgr._reap_completed_tasks()

        _, subtasks, _ = mgr.completed[0]
        self.assertTrue(all(s.get("unreached") for s in subtasks),
                        "a subtask the expiry failed never ran")

    def test_failed_subtasks_keep_their_payload(self):
        # complete_task reads payload["titles"] to know what did not land, so a
        # synthesized failure with no payload would lose the titles silently
        mgr = self._manager()
        task_id = mgr.create("stalled", [{"n": i} for i in range(4)])
        self._backdate(mgr, task_id)
        mgr._reap_completed_tasks()

        _, subtasks, _ = mgr.completed[0]
        self.assertEqual(sorted(s["payload"]["n"] for s in subtasks), [0, 1, 2, 3])
        for subtask in subtasks:
            self.assertIn("stalled", subtask.get("error", ""))

    def test_expiry_drains_the_queue(self):
        # the queue is only ever emptied by ack; finalizing does not touch it,
        # so an expiry that failed the subtasks without acking would leave the
        # items behind for good
        mgr = self._manager()
        task_id = mgr.create("stalled", [{"n": i} for i in range(6)])
        queue_id = mgr._pending_queue_id(task_id)
        self.assertEqual(mgr._queue_store.length(queue_id), 6)

        self._backdate(mgr, task_id)
        mgr._reap_completed_tasks()

        self.assertEqual(mgr._queue_store.length(queue_id), 0)

    def test_task_still_making_progress_is_left_alone(self):
        mgr = self._manager()
        task_id = mgr.create("fresh", [{"n": i} for i in range(3)])
        mgr._reap_completed_tasks()
        self.assertEqual(mgr.completed, [])
        self.assertEqual([t["task_id"] for t in mgr.active_tasks()], [task_id])

    def test_task_without_a_progress_stamp_is_stamped_not_expired(self):
        # tasks created before the stamp existed must not be failed on sight
        mgr = self._manager()
        task_id = mgr.create("undated", [{"n": 0}])
        task = mgr.lookup_task(task_id)
        del task["progress_ms"]
        mgr._update_task_progress(task)
        self.assertNotIn("progress_ms", mgr.lookup_task(task_id))

        mgr._reap_completed_tasks()

        self.assertEqual(mgr.completed, [], "should be stamped, not expired")
        self.assertIn("progress_ms", mgr.lookup_task(task_id))

    def test_stalled_task_outside_the_finalize_slice_is_still_found(self):
        # the finalize check is capped at a slice taken in stored order, so a
        # stall pass that honoured the same cap would never reach the tasks
        # beyond it
        mgr = self._manager()
        task_ids = [mgr.create(f"stalled-{i}", [{"n": 0}]) for i in range(6)]
        for task_id in task_ids:
            self._backdate(mgr, task_id)

        mgr._reap_completed_tasks(max_tasks=2, max_expire=10)

        self.assertEqual(len(mgr.completed), 6)
        self.assertEqual(mgr.active_tasks(), [])

    def test_expiry_is_bounded_per_sweep(self):
        mgr = self._manager()
        task_ids = [mgr.create(f"stalled-{i}", [{"n": 0}]) for i in range(5)]
        for task_id in task_ids:
            self._backdate(mgr, task_id)

        mgr._reap_completed_tasks(max_expire=2)
        self.assertEqual(len(mgr.completed), 2)
        self.assertEqual(len(mgr.active_tasks()), 3)

        mgr._reap_completed_tasks(max_expire=2)
        self.assertEqual(len(mgr.completed), 4)


if __name__ == "__main__":
    unittest.main()