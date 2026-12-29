import os
import random
import threading
import time
import unittest
import uuid

from birddog.task import (
    TaskManager,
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


if __name__ == "__main__":
    unittest.main()
