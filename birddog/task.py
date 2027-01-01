from datetime import datetime, UTC
import json
import random
import threading
import time
from threading import Thread
from typing import Optional

from birddog.utility import HeartbeatManager, new_id

from birddog.log import get_logger
_logger = get_logger()


from birddog.store import StringQueue, KeyValueStore
from birddog.env import env_table_name

_DDB_TASK_MGR_TEST=0
if _DDB_TASK_MGR_TEST:
    from birddog.store import DynamoDBKeyValueStore, DynamoDBStringQueue
    _logger.info("Using DDB task manager store")

    StringQueue = DynamoDBStringQueue
    KeyValueStore = DynamoDBKeyValueStore

_QUEUE_TABLE_NAME       = "bd_task_queue"
_KV_STORE_TABLE_NAME    = "bd_task_kv_store"

_TASK_MANAGER_HEARTBEAT_INTERVAL    = 15.0 # seconds
_IN_PROCESS_SUBTASK_LIMIT           = 5

# Queue-lease extension times. The lease toucher extends the item
# lease every _QUEUE_TOUCH_INTERVAL_MS as long as the worker thread
# is alive, preventing lease expiry during normal execution. If a
# worker dies, the lease expires after _QUEUE_LEASE_MS and the item
# becomes visible for re-claim. The heartbeat independently detects
# stale in_process entries after _STALE_SUBTASK_THRESHOLD_MS and
# removes them so the worker slot is not permanently occupied.

_QUEUE_LEASE_MS             = 30 * 1000   # 30 seconds
_QUEUE_TOUCH_INTERVAL_MS    = 10 * 1000   # 10 seconds
_STALE_SUBTASK_THRESHOLD_MS = 30 * 1000   # 30 seconds

# How often the stuck-task reap runs, independent of the heartbeat. The worker
# path finalizes a task inline as its last subtask lands, so the reap is only a
# safety net for a worker that died mid-flight.
_REAP_INTERVAL_S                    = 300.0  # 5 minutes

# Every Nth reap ignores the stored progress counters and checks every active
# task, so a task whose counters went stale cannot be skipped forever.
_REAP_FULL_EVERY                    = 10

# A task whose done-count has not advanced in this long is treated as stalled
# and its remaining subtasks are failed, so that it can finalize at all. Long
# enough that ordinary slowness -- a deep update crawling through a rate-limited
# database -- is never mistaken for a stall. See _expire_stalled_task.
_STALLED_TASK_THRESHOLD_MS          = 2 * 60 * 60 * 1000   # 2 hours

# Items claimed per round while draining a stalled task.
_EXPIRE_CLAIM_BATCH                 = 25

# Retry defaults
_DEFAULT_MAX_ATTEMPTS = 5

# helper for queue diagnostics

_DIAGNOSE_TASK_QUEUE=0
if _DIAGNOSE_TASK_QUEUE:
    class QueueGuard:
        """
        Context manager to check subtask queue integrity on entry and exit.

        If task_mgr._check_subtask_queue(id_string) returns True,
        a warning is logged indicating possible corruption.
        """

        def __init__(self, task_mgr, id_string: str):
            self._task_mgr = task_mgr
            self._id = id_string

        def __enter__(self):
            try:
                if self._task_mgr._check_subtask_queue(self._id):
                    _logger.warning(
                        "Task queue '%s' appears corrupt on entry (task_mgr=%s)",
                        self._id,
                        type(self._task_mgr).__name__,
                    )
            except Exception as e:
                _logger.warning(
                    "Failed to check task queue '%s' on entry: %r",
                    self._id,
                    e,
                )
            return self

        def __exit__(self, exc_type, exc, tb):
            try:
                if self._task_mgr._check_subtask_queue(self._id):
                    _logger.warning(
                        "Task queue '%s' appears corrupt on exit (task_mgr=%s)",
                        self._id,
                        type(self._task_mgr).__name__,
                    )
            except Exception as e:
                _logger.warning(
                    "Failed to check task queue '%s' on exit: %r",
                    self._id,
                    e,
                )
            # Never suppress exceptions
            return False
else:
    class QueueGuard:
        def __init__(self, task_mgr, id_string: str):
            pass
        def __enter__(self):
            return self
        def __exit__(self, exc_type, exc, tb):
            return False

def _now_ms():
    return int(datetime.now(UTC).timestamp() * 1000)

class TaskManager(HeartbeatManager):
    """
    TaskManager backed by:
      - StringQueue (pending queue) with claim/ack/extend lease semantics
      - KeyValueStore for:
          * active tasks
          * in-process bookkeeping (for worker capacity + observability)
          * completed subtasks (by index)
          * failed subtasks (by index) [new]

    Key properties:
      - No destructive pop: items are only deleted from the queue on ack().
      - Long-running healthy subtasks: queue lease is renewed while executing.
      - Worker death: lease expires, item becomes visible again and is retried.
      - Retry cap: after max attempts, subtask is marked failed and acked so the task can complete.
    """

    def __init__(self, manager_name, auto_start=False):
        self._queue_store = StringQueue(table_name=env_table_name(_QUEUE_TABLE_NAME))
        self._key_value_store = KeyValueStore(table_name=env_table_name(_KV_STORE_TABLE_NAME))
        self._name = manager_name

        # ---- KV Store namespaces

        # active tasks keyed on task id
        self._active_id = f"{self._name}:active"

        # in process subtasks keyed on task_id.subtask_index
        self._in_process_id = f"{self._name}:in_process"

        # completed subtasks (namespace = manager_name:completed.task_id, key = subtask_index)
        self._completed_prefix = f"{self._name}:completed"

        # failed subtasks (namespace = manager_name:completed.task_id, key = subtask_index)
        self._failed_prefix = f"{self._name}:failed"

        # cancelled subtasks (namespace = manager_name:cancelled.task_id, key = subtask_index)
        self._cancelled_prefix = f"{self._name}:cancelled"

        # cancel flags keyed on task_id (separate from task_desc to avoid read-modify-write races)
        self._cancel_flags_id = f"{self._name}:cancel_flags"

        # attempt count for subtasks
        self._attempts_prefix = f"{self._name}:attempts"

        # ---- String queue identifiers

        # Each task gets its own pending queue: {name}:pending.{task_id}
        self._pending_prefix = f"{self._name}:pending"

        # Identify this manager instance for queue lease ownership
        self._consumer_id = f"{self._name}:{new_id()}"

        # Retry cap
        self._max_attempts = _DEFAULT_MAX_ATTEMPTS

        # worker throttling
        self._worker_sem = threading.BoundedSemaphore(_IN_PROCESS_SUBTASK_LIMIT)
        self._active_workers = 0
        self._active_workers_lock = threading.Lock()

        # stuck-task reap pacing (see _REAP_INTERVAL_S). Starts a full interval
        # back so the first heartbeat still reaps.
        self._last_reap_s = time.monotonic() - _REAP_INTERVAL_S
        self._reap_count = 0

        super().__init__(interval=_TASK_MANAGER_HEARTBEAT_INTERVAL)
        if auto_start:
            self.start()

    # diagnostic queue check
    def _check_subtask_queue(self, message):
        contents = []
        for task in self.active_tasks():
            contents.extend(self._queue_store.dump(self._pending_queue_id(task["task_id"])))
        flagged = False
        for item in contents:
            if not item.get("value"):
                flagged = True
                _logger.warning(f"[{message}] empty pending item: {item}")
        return flagged

    # -------------------------
    # Helpers
    # -------------------------

    @staticmethod
    def _subtask_id(subtask: dict) -> str:
        return f"{subtask['task_id']}.{subtask['index']}"

    def _pending_queue_id(self, task_id: str) -> str:
        return f"{self._pending_prefix}.{task_id}"

    def _completed_id(self, task_id: str) -> str:
        return f"{self._completed_prefix}.{task_id}"

    def _failed_id(self, task_id: str) -> str:
        return f"{self._failed_prefix}.{task_id}"

    def _cancelled_id(self, task_id: str) -> str:
        return f"{self._cancelled_prefix}.{task_id}"

    def _attempts_id(self, task_id: str) -> str:
        return f"{self._attempts_prefix}.{task_id}"

    @staticmethod
    def _form_subtask(payload, index: int, task_id: str) -> dict:
        return {
            "task_id": task_id,
            "index": index,
            "payload": payload,
        }

    def _queue_subtasks(self, batch: list[dict], task_id: str):
        with QueueGuard(self, "_queue_subtasks"):
            self._queue_store.append(self._pending_queue_id(task_id), [json.dumps(item) for item in batch])

    # -------------------------
    # Queue operations (claim/ack/extend)
    # -------------------------

    def _get_attempts(self, subtask):
        try:
            return int(self._key_value_store.get(
                self._attempts_id(subtask["task_id"]),
                str(subtask["index"])))
        except KeyError:
            return 0

    def _set_attempts(self, subtask, attempts):
        self._key_value_store.insert(
            self._attempts_id(subtask["task_id"]),
            str(subtask["index"]), str(attempts))

    def _clear_attempts(self, subtask):
        try:
            self._key_value_store.remove(
                self._attempts_id(subtask["task_id"]),
                str(subtask["index"]))
        except KeyError:
            pass

    def _any_pending(self) -> bool:
        try:
            for task in self.active_tasks():
                if self._queue_store.peek(self._pending_queue_id(task["task_id"]), 1):
                    return True
            return False
        except Exception:
            return False

    def _claim_next(self) -> Optional[dict]:
        """
        Claim one visible queue item using random task sampling for fairness.

        Shuffles the active task list so each worker independently picks a random
        starting task, then tries each task's queue in order until one yields a
        claimable item. Returns a decoded subtask dict augmented with _receipt.
        """
        tasks = self.active_tasks()
        if not tasks:
            return None

        random.shuffle(tasks)
        for task in tasks:
            queue_id = self._pending_queue_id(task["task_id"])
            with QueueGuard(self, "_claim_next"):
                claimed = self._queue_store.claim(
                    queue_id,
                    n=1,
                    lease_ms=_QUEUE_LEASE_MS,
                    consumer_id=self._consumer_id,
                )
            if not claimed:
                continue

            item = claimed[0]
            try:
                subtask = json.loads(item.value)
            except Exception as e:
                _logger.error(f"TaskManager: corrupt queue payload, acking. err={e}")
                try:
                    with QueueGuard(self, "_claim_next.ack"):
                        self._queue_store.ack(queue_id, [item.receipt], consumer_id=self._consumer_id)
                except Exception as e2:
                    _logger.error(f"TaskManager: failed to ack corrupt payload: {e2}")
                continue

            subtask["_receipt"] = item.receipt
            return subtask

        return None

    def _ack_subtask(self, subtask: dict):
        receipt = subtask.get("_receipt")
        if receipt:
            #_logger.info(f"_ack_subtask: {self._subtask_id(subtask)}")
            queue_id = self._pending_queue_id(subtask["task_id"])
            with QueueGuard(self, "_ack_subtask"):
                self._queue_store.ack(queue_id, [receipt], consumer_id=self._consumer_id)

    def _release_subtask(self, subtask: dict):
        """
        Best-effort: make the claimed item visible ASAP by setting lease to 0.
        If extend fails, it'll become visible when lease expires.
        """
        receipt = subtask.get("_receipt")
        if receipt:
            try:
                #_logger.info(f"_release_subtask: {self._subtask_id(subtask)}")
                queue_id = self._pending_queue_id(subtask["task_id"])
                with QueueGuard(self, "_release_subtask"):
                    self._queue_store.extend(queue_id, [receipt], lease_ms=0, consumer_id=self._consumer_id)
            except Exception:
                pass

    # -------------------------
    # Subtask bookkeeping (in_process)
    # -------------------------

    def _mark_subtask_in_process(self, subtask: dict):
        now = _now_ms()
        subtask["start_ms"] = now
        subtask["last_touch_ms"] = now
        #_logger.info(f"_mark_subtask_in_process: {self._subtask_id(subtask)}")

        self._key_value_store.insert(
            self._in_process_id,
            self._subtask_id(subtask),
            json.dumps(subtask)
        )

    def _touch_subtask_in_process(self, subtask: dict):
        subtask["last_touch_ms"] = _now_ms()
        #_logger.info(f"_touch_subtask_in_process: {self._subtask_id(subtask)}")
        self._key_value_store.insert(
            self._in_process_id,
            self._subtask_id(subtask),
            json.dumps(subtask)
        )

    def _unmark_subtask_in_process(self, subtask: dict):
        #_logger.info(f"_unmark_subtask_in_process: {self._subtask_id(subtask)}")
        self._key_value_store.remove(self._in_process_id, self._subtask_id(subtask))

    def _is_task_cancelled(self, task_id: str) -> bool:
        try:
            self._key_value_store.get(self._cancel_flags_id, task_id)
            return True
        except KeyError:
            return False

    # -------------------------
    # Completion / failure bookkeeping
    # -------------------------

    def _insert_task(self, task_desc: dict):
        self._key_value_store.insert(self._active_id, task_desc["task_id"], json.dumps(task_desc))

    def _update_task_progress(self, task_desc: dict):
        """Update task progress in the active store only if the entry still exists.
        Prevents re-creating an entry that was already removed by a concurrent finalization."""
        self._key_value_store.update_if_exists(self._active_id, task_desc["task_id"], json.dumps(task_desc))

    def _remove_task(self, task_id) -> bool:
        return self._key_value_store.remove_if_exists(self._active_id, task_id)

    def _task_progress_counts(self, task_id: str) -> tuple[int, int, int]:
        """
        Returns (completed_count, failed_count, cancelled_count).
        """
        completed = self._key_value_store.count(self._completed_id(task_id))
        failed = self._key_value_store.count(self._failed_id(task_id))
        cancelled = self._key_value_store.count(self._cancelled_id(task_id))
        return completed, failed, cancelled

    def _maybe_finalize_task(self, task_id: str, caller: str = "worker"):
        """
        Finalize when completed + failed + cancelled == length.
        Passes a single list of subtask dicts to complete_task(), including failures.
        Each failed subtask will include: {"status": "failed", "error": "..."}.
        """
        try:
            task = self.lookup_task(task_id)
        except KeyError:
            _logger.info(f"_maybe_finalize_task [{caller}]: task {task_id} not in active (already removed or never inserted)")
            return

        # read the stored counts before overwriting them, so that an advance
        # can be told from a task sitting still (see _expire_stalled_task)
        try:
            was_done = (int(task.get("completed", 0))
                        + int(task.get("failed", 0))
                        + int(task.get("cancelled", 0)))
        except (TypeError, ValueError):
            was_done = -1

        completed_count, failed_count, cancelled_count = self._task_progress_counts(task_id)
        task["completed"] = completed_count
        task["failed"] = failed_count
        task["cancelled"] = cancelled_count
        if (completed_count + failed_count + cancelled_count) != was_done or not task.get("progress_ms"):
            task["progress_ms"] = _now_ms()
        self._update_task_progress(task)

        if (completed_count + failed_count + cancelled_count) != task["length"]:
            return

        completed_items = self._key_value_store.get_all(self._completed_id(task_id))
        failed_items = self._key_value_store.get_all(self._failed_id(task_id))
        cancelled_items = self._key_value_store.get_all(self._cancelled_id(task_id))

        item_count = len(completed_items) + len(failed_items) + len(cancelled_items)
        if item_count != task["length"]:
            # Another manager may be mid-write; try again next time.
            _logger.info(
                f"_maybe_finalize_task [{caller}]: task {task_id} count mismatch "
                f"(kv_items={item_count} count={completed_count+failed_count+cancelled_count} length={task['length']}) — deferring"
            )
            return

        # Atomically claim finalization by removing the task from the active store.
        # Only one concurrent caller can win this; others see False and return.
        if not self._remove_task(task_id):
            _logger.info(f"_maybe_finalize_task [{caller}]: task {task_id} already claimed by another finalizer — skipping")
            return

        _logger.info(
            f"_maybe_finalize_task [{caller}]: finalizing task {task_id} "
            f"(completed={completed_count} failed={failed_count} cancelled={cancelled_count} length={task['length']})"
        )

        is_cancelled = self._is_task_cancelled(task_id)

        subtasks = (
            [json.loads(v) for (_, v) in completed_items]
            + [json.loads(v) for (_, v) in failed_items]
            + [json.loads(v) for (_, v) in cancelled_items]
        )
        try:
            self.complete_task(task, subtasks, is_cancelled=is_cancelled)
        except Exception:
            _logger.exception("complete_task failed for task_id=%s", task_id)

        # Cleanup subtasks, cancel flag, and per-task queue
        self._key_value_store.remove_all(self._completed_id(task_id))
        self._key_value_store.remove_all(self._failed_id(task_id))
        self._key_value_store.remove_all(self._cancelled_id(task_id))
        try:
            self._key_value_store.remove(self._cancel_flags_id, task_id)
        except KeyError:
            pass

        _logger.info(f"TaskManager {'cancelled' if is_cancelled else 'completed'} task {task_id} (completed={completed_count}, failed={failed_count}, cancelled={cancelled_count})")

    def _mark_subtask_completed(self, subtask: dict, failed=False, cancelled=False,
                                finalize=True):
        subtask_id = self._subtask_id(subtask)
        _logger.info(f"_mark_subtask_completed: {subtask_id} failed={failed} cancelled={cancelled}")

        # remove from in-process
        try:
            self._unmark_subtask_in_process(subtask)
        except Exception:
            _logger.warning(f"exception during _unmark_subtask_in_process: {subtask_id}")

        task_id = subtask["task_id"]

        # Mark status
        if cancelled:
            subtask["status"] = "cancelled"
        elif failed:
            subtask["status"] = "failed"
        else:
            subtask["status"] = "completed"

        # store result for final processing
        if cancelled:
            namespace_id = self._cancelled_id(task_id)
        elif failed:
            namespace_id = self._failed_id(task_id)
        else:
            namespace_id = self._completed_id(task_id)
        self._key_value_store.insert(
            namespace_id,
            str(subtask["index"]),
            json.dumps(subtask)
        )

        # clear subtask from the queue
        receipt = subtask.get("_receipt")
        self._ack_subtask(subtask)
        # Note: ack is conditional on still owning the lease. If the lease expired and
        # another worker reclaimed the item, ack silently no-ops. Log to detect this.
        if not receipt:
            _logger.warning(f"_mark_subtask_completed: {subtask_id} has no receipt — subtask may never be acked")

        # remove attempts counter, if any
        self._clear_attempts(subtask)

        # check if all subtasks are done and run final processing if so.
        # finalize=False is for a caller marking a run of subtasks at once: the
        # check costs three count() round trips and only the last one in the
        # run can succeed, so that caller does it once when it is done.
        if finalize:
            self._maybe_finalize_task(task_id)

    def _mark_subtask_failed(self, subtask: dict, error: str, finalize=True):
        subtask["error"] = str(error)
        self._mark_subtask_completed(subtask, failed=True, finalize=finalize)

    def _check_finished(self, subtask):
        task_id = subtask["task_id"]
        index = str(subtask["index"])
        for ns in (self._completed_id(task_id), self._failed_id(task_id), self._cancelled_id(task_id)):
            try:
                self._key_value_store.get(ns, index)
                return True
            except KeyError:
                pass
        return False

    # -------------------------
    # Worker execution
    # -------------------------

    def _lease_toucher(self, subtask: dict, stop_event: threading.Event):
        """
        Periodically:
          - extend queue lease
          - update in_process KV heartbeat

        If extend fails (lost ownership), we keep trying KV touch but do not crash.
        """
        receipt = subtask.get("_receipt")
        if not receipt:
            return

        interval_sec = max(1, int(_QUEUE_TOUCH_INTERVAL_MS)) * 0.001
        while True:
            try:
                # touch immediately on entry
                queue_id = self._pending_queue_id(subtask["task_id"])
                with QueueGuard(self, "_lease_toucher"):
                    self._queue_store.extend(
                        queue_id,
                        [receipt],
                        lease_ms=_QUEUE_LEASE_MS,
                        consumer_id=self._consumer_id,
                    )
            except Exception as e:
                _logger.warning(f"TaskManager: lease extend failed for {self._subtask_id(subtask)}: {e}")

            try:
                self._touch_subtask_in_process(subtask)
            except Exception as e:
                _logger.warning(f"TaskManager: in_process touch failed for {self._subtask_id(subtask)}: {e}")

            # wait for heartbeat interval
            if stop_event.wait(interval_sec):
                break

    def _run_worker(self):
        #_logger.info(f"{self._name}: starting new worker")
        while True:
            # hold() (Runtime.pause()) only gates new heartbeats, so without
            # this a worker already in the loop keeps draining the queue for
            # as long as there is work -- which, against a large backlog, is
            # forever. Checked before claiming so nothing is left in process.
            if self._held:
                _logger.info(f"{self._name}: held - exiting")
                return

            subtask = self._claim_next()
            if not subtask:
                _logger.info(f"{self._name}: nothing claimed - exiting")
                return

            task_id = subtask["task_id"]
            subtask_key = self._subtask_id(subtask)

            # If task is already gone, ack and skip (prevents zombie work after completion).
            try:
                task = self.lookup_task(task_id)
            except KeyError:
                _logger.info(f"_run_worker: removing zombie subtask: {subtask_key}")
                try:
                    self._ack_subtask(subtask)
                except Exception:
                    pass
                continue

            # If the task is cancelled, mark subtask cancelled and skip execution.
            if self._is_task_cancelled(task_id):
                _logger.info(f"_run_worker: task {task_id} is cancelled, skipping subtask {subtask_key}")
                self._mark_subtask_completed(subtask, cancelled=True)
                continue

            # check if subtask is already completed or failed, skip if so and check for task completion
            if self._check_finished(subtask):
                self._ack_subtask(subtask)
                self._maybe_finalize_task(subtask["task_id"])
                continue

            # If we've now exhausted retries, mark failed + ack
            attempt = self._get_attempts(subtask) + 1
            self._set_attempts(subtask, attempt)
            if attempt > int(self._max_attempts):
                self._mark_subtask_failed(subtask, error=f"retry cap exceeded (attempt={attempt})")
                continue

            # Mark in process and start toucher
            self._mark_subtask_in_process(subtask)
            stop = threading.Event()
            toucher = Thread(
                target=self._lease_toucher,
                args=(subtask, stop),
                name="task-lease-toucher",
                daemon=True
            )
            toucher.start()

            # execute against a receipt-free dict so subclass can't break ack
            work_subtask = {
                "task_id": subtask["task_id"],
                "index": subtask["index"],
                "payload": subtask.get("payload"),
            }

            try:
                #_logger.info(f"running subtask {self._subtask_id(work_subtask)}, receipt={subtask.get('_receipt')}")
                self.execute_subtask(work_subtask)
            except Exception as e:
                _logger.error(f"Exception in worker subtask {subtask_key}: {e}")

                stop.set()
                try:
                    # remove subtask from in_process kv store
                    self._unmark_subtask_in_process(subtask)
                except Exception:
                    pass

                # Do NOT ack on transient failure: let it be retried.
                # But release lease early to speed retry.
                try:
                    self._release_subtask(subtask)
                except Exception:
                    pass
                continue
            finally:
                stop.set()

            # Copy results back onto the original (which still has _receipt)
            subtask["payload"] = work_subtask.get("payload")

            # Success: mark completed and ack
            try:
                self._mark_subtask_completed(subtask)
            except Exception as e:
                _logger.exception("Failed to mark subtask completed: %s (task=%s index=%s)",
                                  e, subtask.get("task_id"), subtask.get("index"))
                # best-effort: let it retry by releasing lease early
                try:
                    self._release_subtask(subtask)
                except Exception:
                    pass
                continue

    def _run_worker_wrapper(self):
        try:
            self._run_worker()
        finally:
            # Always release capacity, even if worker crashes.
            with self._active_workers_lock:
                self._active_workers -= 1
                n = self._active_workers
            self._worker_sem.release()
            _logger.info(f"{self._name} worker exit (active_workers={n})")

    def _spawn_worker(self):
        # Paused: create() still queues the subtasks, but nothing starts on
        # them until release(). heartbeat() is already gated by hold().
        if self._held:
            return

        # Non-blocking acquire: if at capacity, do nothing.
        if not self._worker_sem.acquire(blocking=False):
            return

        with self._active_workers_lock:
            self._active_workers += 1
            n = self._active_workers

        _logger.info(f"{self._name} spawning worker (active_workers={n})")

        thread = Thread(target=self._run_worker_wrapper, name=f"{self._name}-worker", daemon=True)
        thread.start()

    def _stalled_for_ms(self, task):
        """How long task has gone without its done-count advancing.

        None when the task carries no progress stamp, which is only true of a
        task created before the stamp existed.
        """
        try:
            return _now_ms() - int(task["progress_ms"])
        except (KeyError, TypeError, ValueError):
            return None

    def _expire_stalled_task(self, task_id: str, stalled_ms: int, length: int = 0):
        """Fail whatever is still queued for a task that has stopped progressing.

        A subtask that is never claimed never fails, so a task that outlives
        its workers never reaches its length and never finalizes: the queued
        items stay queued, complete_task() never runs, and the caller is never
        told the work did not land. PendingPageUpdates depends on that call --
        record_failure() is what spends a title's retry budget -- so without it
        a title stays pending for ever and PageUpdateManager issues a fresh
        task for it on every heartbeat. That is what produced a ten-day backlog
        and 366,941 queue items in December 2026.

        The remaining items are claimed rather than read, so each arrives with
        its payload and its receipt. Failing them through the ordinary path
        then records the payload for complete_task(), acks the queue item, and
        finalizes the task once the last one lands.
        """
        queue_id = self._pending_queue_id(task_id)
        error = f"task stalled: no progress in {stalled_ms // 60000} minute(s)"
        _logger.warning(
            f"{self._name}: task {task_id} stalled for {stalled_ms // 60000} minute(s) "
            f"- failing whatever is still queued"
        )

        failed = 0
        # bounded so a queue that keeps handing back unackable items cannot
        # spin here; whatever is left is picked up by a later reap
        max_rounds = max(4, (int(length) // _EXPIRE_CLAIM_BATCH) + 4)
        for _ in range(max_rounds):
            try:
                with QueueGuard(self, "_expire_stalled_task"):
                    claimed = self._queue_store.claim(
                        queue_id,
                        n=_EXPIRE_CLAIM_BATCH,
                        lease_ms=_QUEUE_LEASE_MS,
                        consumer_id=self._consumer_id,
                    )
            except Exception:
                _logger.exception(f"{self._name}: claim failed while expiring {task_id}")
                return failed
            if not claimed:
                break

            for item in claimed:
                try:
                    subtask = json.loads(item.value)
                except Exception:
                    _logger.error(f"{self._name}: corrupt payload while expiring {task_id}, acking")
                    try:
                        with QueueGuard(self, "_expire_stalled_task.ack"):
                            self._queue_store.ack(queue_id, [item.receipt],
                                                  consumer_id=self._consumer_id)
                    except Exception:
                        pass
                    continue

                subtask["_receipt"] = item.receipt
                # a subtask that already landed just needs its queue item gone
                if self._check_finished(subtask):
                    self._ack_subtask(subtask)
                    continue
                try:
                    # the caller needs to tell this apart from a subtask that
                    # ran and failed: this one never ran, so it is evidence
                    # about the queue, not about the work in it
                    subtask["unreached"] = True
                    self._mark_subtask_failed(subtask, error=error, finalize=False)
                    failed += 1
                except Exception:
                    _logger.exception(
                        f"{self._name}: could not fail {self._subtask_id(subtask)} while expiring")

        if failed:
            _logger.error(
                f"{self._name}: failed {failed} unreached subtask(s) of stalled task {task_id}"
            )
        # once, now the whole run is marked (see _mark_subtask_completed)
        self._maybe_finalize_task(task_id, caller="expire")
        return failed

    def _too_far_from_done(self, task) -> bool:
        """True when task's own counters put it too far from done for a lost
        finalize to explain the gap, so the full check can be skipped.

        _maybe_finalize_task() costs three count() round trips per task, and
        the reap ran it over every active task on every heartbeat -- 150 blocking
        calls every 15s against a 50-task slice (measured 2026-12-29: 525 of
        every ~1000 service-log rows a minute).

        A worker refreshes these counters each time it finalizes, and a task
        that is far from done keeps getting its subtasks re-delivered (the
        queue lease expires and they become visible again), so the counters
        stay current through ordinary operation. The gap a dead worker can
        leave is bounded by how many can be in flight at once.
        """
        try:
            done = (int(task.get("completed", 0))
                    + int(task.get("failed", 0))
                    + int(task.get("cancelled", 0)))
            length = int(task["length"])
        except (KeyError, TypeError, ValueError):
            return False   # malformed: let the full check decide
        return done < length - _IN_PROCESS_SUBTASK_LIMIT

    def _reap_completed_tasks(self, max_tasks: int = 50, full: bool = False,
                              max_expire: int = 5):
        """Finalize tasks the worker path left behind.

        Two different checks, with different costs:

        The stall check only reads the task dict that is already in hand, so it
        is free and runs over every active task. It has to: the slice below is
        taken in stored order, so with more active tasks than the slice holds
        the same ones would be examined for ever and a stalled task outside it
        would never be found. Expiring one is not free, so only a few are done
        per sweep; the rest follow on later sweeps.

        The finalize check costs three count() round trips per task, so it
        stays capped at a slice of the active tasks.
        """
        try:
            active = self._key_value_store.get_all(self._active_id)
        except Exception as e:
            _logger.warning("TaskManager: failed to list active tasks for reap: %s", e)
            return

        tasks = []
        for _, v in active:
            try:
                task = json.loads(v)
            except Exception:
                _logger.exception("TaskManager: corrupt active task record")
                continue
            if task.get("task_id"):
                tasks.append(task)

        # pass 1: stalled tasks, over all of them
        running = []
        expired = 0
        for task in tasks:
            stalled_ms = self._stalled_for_ms(task)
            if stalled_ms is None:
                # created before the progress stamp existed: start its clock
                # now rather than leave it unexpirable. Bounded like an expiry,
                # since each one is a write.
                if expired < max_expire:
                    task["progress_ms"] = _now_ms()
                    try:
                        self._update_task_progress(task)
                    except Exception:
                        _logger.exception("TaskManager: could not stamp task progress")
                    expired += 1
                continue
            if stalled_ms >= _STALLED_TASK_THRESHOLD_MS:
                if expired < max_expire:
                    try:
                        self._expire_stalled_task(task["task_id"], stalled_ms,
                                                  length=task.get("length", 0))
                    except Exception:
                        _logger.exception("TaskManager: expiry failed")
                    expired += 1
                continue
            running.append(task)

        # pass 2: the ordinary finalize check, on a slice
        for task in running[:max_tasks]:
            try:
                # full sweeps ignore the counters, so a task whose stored
                # progress went stale cannot be skipped forever
                if not full and self._too_far_from_done(task):
                    continue
                self._maybe_finalize_task(task["task_id"], caller="reap")
            except Exception:
                _logger.exception("TaskManager: reap failed")

    def heartbeat(self):
        now = _now_ms()
        #_logger.info(f"{self._name} heartbeat: {now}")

        # 1) Prune stale in_process entries (worker died) so worker_count doesn't get stuck.
        try:
            in_process = [json.loads(item[1]) for item in self._key_value_store.get_all(self._in_process_id)]
        except Exception as e:
            _logger.warning(f"TaskManager heartbeat: failed to read in_process: {e}")
            in_process = []

        for subtask in in_process:
            last = subtask.get("last_touch_ms") or subtask.get("start_ms") or 0
            #_logger.info(f"TaskManager checking for stale in process subtask: {self._subtask_id(subtask)}, now-last={now-last}, thresh={_STALE_SUBTASK_THRESHOLD_MS}")
            if last and (now - last) >= _STALE_SUBTASK_THRESHOLD_MS:
                try:
                    _logger.info(f"TaskManager pruning stale in_process entry: {self._subtask_id(subtask)}")
                    self._unmark_subtask_in_process(subtask)
                except Exception:
                    pass

        # 2) Spawn workers if there is visible work and we have capacity.
        if self._any_pending():
            self._spawn_worker()

        # 3) Reap/finalize completed tasks that may have gotten stuck. The
        # worker path finalizes inline, so this only has to catch stragglers
        # -- running it every heartbeat bought nothing and cost three count()
        # calls per active task each time.
        now_s = time.monotonic()
        if now_s - self._last_reap_s >= _REAP_INTERVAL_S:
            self._reap_count += 1
            full = self._reap_count % _REAP_FULL_EVERY == 0
            self._last_reap_s = now_s
            self._reap_completed_tasks(full=full)

    # ========
    # subclass methods
    def execute_subtask(self, subtask):
        raise NotImplementedError

    def complete_task(self, task_desc, subtasks, is_cancelled=False):
        raise NotImplementedError
    # ========

    # ========
    # PUBLIC METHODS

    def lookup_task(self, task_id):
        # KeyValueStore.get raises KeyError if missing
        item = self._key_value_store.get(self._active_id, task_id)
        task = json.loads(item)
        return task

    def lookup_by_name(self, task_name):
        for task in self.active_tasks():
            if task['name'] == task_name:
                return task
        raise KeyError("Unknown task name")

    def active_tasks(self):
        items = self._key_value_store.get_all(self._active_id)
        return [json.loads(item[1]) for item in items]

    def is_active(self):
        return any(self._key_value_store.get_all(self._active_id))

    def cancel(self, task_id):
        try:
            self.lookup_task(task_id)  # raises KeyError if not active
        except KeyError:
            _logger.info(f"TaskManager.cancel: task {task_id} not found (already completed or never created)")
            return
        self._key_value_store.insert(self._cancel_flags_id, task_id, "true")
        _logger.info(f"TaskManager.cancel: task {task_id} marked cancelled")

    def create(self, task_name, subtasks):
        if not subtasks:
            raise ValueError("Empty task")

        task_id = new_id()
        task_desc = {
            "task_id": task_id,
            "name": task_name,
            "length": len(subtasks),
            "completed": 0,
            "failed": 0,
            # when the done-count last advanced; see _expire_stalled_task
            "progress_ms": _now_ms(),
        }
        self._insert_task(task_desc)
        _logger.info(f"TaskManager.create: task {task_id} inserted (name={task_name!r} length={len(subtasks)}) — queuing subtasks")

        batch = [self._form_subtask(item, i, task_id) for i, item in enumerate(subtasks)]
        self._queue_subtasks(batch, task_id)

        _logger.info(f"TaskManager.create: task {task_id} fully queued — spawning worker")
        self._spawn_worker()
        return task_id

