import os
import sqlite3
import time
import uuid
import unittest
import tempfile

import botocore

from birddog.store import (
    # String queues
    SQLiteStringQueue,
    DynamoDBStringQueue,

    # Key-value stores
    SQLiteKeyValueStore,
    DynamoDBKeyValueStore,
)


# ------------------ STORE UNIT TESTS ------------------

class TestStores(unittest.TestCase):
    """
    Runs a common test suite against:
      - SQLiteStringQueue + DynamoDBStringQueue
      - SQLiteKeyValueStore + DynamoDBKeyValueStore

    DynamoDB tests are integration-ish: they require AWS creds/permissions.
    If DynamoDB is not reachable/authorized, those subtests are skipped.
    """

    # --------- helpers ---------

    def _assert_eventually(self, predicate, timeout_s=2.0, interval_s=0.05, msg="condition not met"):
        deadline = time.time() + timeout_s
        last_exc = None
        while time.time() < deadline:
            try:
                if predicate():
                    return
            except Exception as e:
                last_exc = e
            time.sleep(interval_s)
        if last_exc:
            raise last_exc
        self.fail(msg)

    # -------------------------
    # StringQueue common tests
    # -------------------------

    def _run_common_string_queue_tests(self, q, impl_name: str):
        queue_name = f"unittest:queue:{impl_name}:{uuid.uuid4().hex}"
        consumer_a = f"consumer-a:{uuid.uuid4().hex}"
        consumer_b = f"consumer-b:{uuid.uuid4().hex}"

        q.append(queue_name, ["a", "b", "c"])
        self.assertEqual(q.peek(queue_name, 2), ["a", "b"])
        self.assertGreaterEqual(q.length(queue_name), 3)

        # claim FIFO + invisibility
        claimed1 = q.claim(queue_name, n=1, lease_ms=10_000, consumer_id=consumer_a)
        self.assertEqual(len(claimed1), 1)
        self.assertEqual(claimed1[0].value, "a")
        self.assertEqual(q.peek(queue_name, 3), ["b", "c"])

        claimed2 = q.claim(queue_name, n=1, lease_ms=10_000, consumer_id=consumer_b)
        self.assertEqual(len(claimed2), 1)
        self.assertEqual(claimed2[0].value, "b")

        # extend keeps invisibility
        q.extend(queue_name, [claimed1[0].receipt], lease_ms=10_000, consumer_id=consumer_a)

        # ack deletes
        q.ack(queue_name, [claimed2[0].receipt], consumer_id=consumer_b)
        self.assertEqual(q.peek(queue_name, 5), ["c"])

        claimed3 = q.claim(queue_name, n=1, lease_ms=10_000, consumer_id=consumer_b)
        self.assertEqual(claimed3[0].value, "c")
        q.ack(queue_name, [claimed3[0].receipt], consumer_id=consumer_b)
        self.assertEqual(q.peek(queue_name, 5), [])

        # lease expiry causes visibility again
        q.append(queue_name, ["x"])
        short = q.claim(queue_name, n=1, lease_ms=2_000, consumer_id=consumer_a)
        self.assertEqual(len(short), 1)
        self.assertEqual(short[0].value, "x")

        # Immediately should be invisible (allow slight timing jitter)
        self._assert_eventually(
            lambda: q.peek(queue_name, 10) == [],
            timeout_s=1.0,
            interval_s=0.05,
            msg=f"peek still showed leased item for {impl_name}",
        )

        # Wait for lease to expire and ensure it becomes claimable again
        time.sleep(2.2)
        again = q.claim(queue_name, n=1, lease_ms=10_000, consumer_id=consumer_b)
        self.assertEqual(len(again), 1)
        self.assertEqual(again[0].value, "x")

        q.ack(queue_name, [again[0].receipt], consumer_id=consumer_b)
        self.assertEqual(q.peek(queue_name, 10), [])

    # -------------------------
    # KeyValueStore common tests
    # -------------------------

    def _run_common_kv_store_tests(self, kv, impl_name: str):
        # Use unique namespace per run
        ns = f"unittest:kv:{impl_name}:{uuid.uuid4().hex}"
        k1, v1 = "k1", "v1"
        k2, v2 = "k2", "v2"
        k3, v3 = "k3", "v3"
        k_empty, v_empty = "empty", ""

        # get() on missing key should raise KeyError (both implementations do)
        with self.assertRaises(KeyError):
            kv.get(ns, "missing")

        # insert/get
        kv.insert(ns, k1, v1)
        self.assertEqual(kv.get(ns, k1), v1)
        self.assertEqual(kv.count(ns), 1)

        # upsert overwrites
        kv.insert(ns, k1, "v1b")
        self.assertEqual(kv.get(ns, k1), "v1b")
        self.assertEqual(kv.count(ns), 1)

        # insert more keys
        kv.insert(ns, k2, v2)
        kv.insert(ns, k3, v3)
        self.assertEqual(kv.count(ns), 3)

        # get_all returns sorted by key (both implementations sort by key)
        items = kv.get_all(ns)
        self.assertEqual([k for (k, _) in items], sorted([k1, k2, k3]))
        d = dict(items)
        self.assertEqual(d[k1], "v1b")
        self.assertEqual(d[k2], v2)
        self.assertEqual(d[k3], v3)

        # empty string values should round-trip
        kv.insert(ns, k_empty, v_empty)
        self.assertEqual(kv.get(ns, k_empty), v_empty)

        # update_if_exists: no-op on missing key
        kv.update_if_exists(ns, "does-not-exist", "x")
        with self.assertRaises(KeyError):
            kv.get(ns, "does-not-exist")

        # update_if_exists: updates an existing key
        kv.update_if_exists(ns, k1, "v1c")
        self.assertEqual(kv.get(ns, k1), "v1c")
        self.assertEqual(kv.count(ns), 4)  # k1, k2, k3, empty

        # update_if_exists: no-op after key is removed
        kv.remove(ns, k3)
        kv.update_if_exists(ns, k3, "should-not-appear")
        with self.assertRaises(KeyError):
            kv.get(ns, k3)

        # remove missing key should be idempotent (no exception)
        kv.remove(ns, "does-not-exist")

        # remove existing key
        kv.remove(ns, k2)
        with self.assertRaises(KeyError):
            kv.get(ns, k2)
        self.assertEqual(kv.count(ns), 2)  # k1, empty (k3 already removed above)

        # remove_all wipes namespace
        kv.remove_all(ns)
        self.assertEqual(kv.count(ns), 0)
        self.assertEqual(kv.get_all(ns), [])
        with self.assertRaises(KeyError):
            kv.get(ns, k1)

        # --- bulk primitives ---

        # insert_many/get_many round trip
        kv.insert_many(ns, {k1: "b1", k2: "b2", k3: "b3"})
        self.assertEqual(kv.count(ns), 3)
        self.assertEqual(kv.get_many(ns, [k1, k2, k3]), {k1: "b1", k2: "b2", k3: "b3"})

        # get_many silently omits missing keys (no KeyError, no empty-string filler)
        self.assertEqual(kv.get_many(ns, [k1, "does-not-exist"]), {k1: "b1"})

        # get_many/insert_many with nothing to do are safe no-ops
        self.assertEqual(kv.get_many(ns, []), {})
        kv.insert_many(ns, {})
        self.assertEqual(kv.count(ns), 3)

        # insert_many upserts existing keys
        kv.insert_many(ns, {k1: "b1-updated"})
        self.assertEqual(kv.get(ns, k1), "b1-updated")
        self.assertEqual(kv.count(ns), 3)

        # remove_many removes exactly the given keys, ignoring ones that don't exist
        kv.remove_many(ns, [k2, "does-not-exist"])
        self.assertEqual(kv.count(ns), 2)
        with self.assertRaises(KeyError):
            kv.get(ns, k2)
        self.assertEqual(kv.get(ns, k1), "b1-updated")

        # remove_many with nothing to do is a safe no-op
        kv.remove_many(ns, [])
        self.assertEqual(kv.count(ns), 2)

        # final cleanup
        kv.remove_all(ns)
        self.assertEqual(kv.count(ns), 0)

    # -------------------------
    # The actual tests
    # -------------------------

    def test_string_queue(self):
        # SQLite queue
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "string_queues_test.db")
            sqlite_q = SQLiteStringQueue(db_path=db_path)
            with self.subTest(impl="sqlite"):
                self._run_common_string_queue_tests(sqlite_q, "sqlite")

        # DynamoDB queue
        table_name = f"birddog_string_queues_unittest"
        try:
            ddb_q = DynamoDBStringQueue(table_name=table_name)

            # Smoke check to validate creds/access early
            smoke_queue = f"smoke:{uuid.uuid4().hex}"
            ddb_q.append(smoke_queue, ["smoke"])
            claimed = ddb_q.claim(smoke_queue, n=1, lease_ms=5_000, consumer_id="smoke-consumer")
            if claimed:
                ddb_q.ack(smoke_queue, [claimed[0].receipt], consumer_id="smoke-consumer")

        except (
            botocore.exceptions.NoCredentialsError,
            botocore.exceptions.PartialCredentialsError,
            botocore.exceptions.EndpointConnectionError,
            botocore.exceptions.ClientError,
        ) as e:
            self.skipTest(f"DynamoDBStringQueue not available (skipping): {e}")
            return

        with self.subTest(impl="dynamodb"):
            self._run_common_string_queue_tests(ddb_q, "dynamodb")

    def test_key_value_store(self):
        # SQLite KV
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "key_value_store_test.db")
            sqlite_kv = SQLiteKeyValueStore(db_path=db_path)
            with self.subTest(impl="sqlite"):
                self._run_common_kv_store_tests(sqlite_kv, "sqlite")

        # DynamoDB KV
        table_name = f"birddog_key_value_store_unittest"
        try:
            ddb_kv = DynamoDBKeyValueStore(table_name=table_name)

            # Smoke check
            ns = f"smoke:{uuid.uuid4().hex}"
            ddb_kv.insert(ns, "k", "v")
            self.assertEqual(ddb_kv.get(ns, "k"), "v")
            ddb_kv.remove_all(ns)

        except (
            botocore.exceptions.NoCredentialsError,
            botocore.exceptions.PartialCredentialsError,
            botocore.exceptions.EndpointConnectionError,
            botocore.exceptions.ClientError,
        ) as e:
            self.skipTest(f"DynamoDBKeyValueStore not available (skipping): {e}")
            return

        with self.subTest(impl="dynamodb"):
            self._run_common_kv_store_tests(ddb_kv, "dynamodb")

    def test_sqlite_key_value_store_closes_connections(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "key_value_store_test.db")
            sqlite_kv = SQLiteKeyValueStore(db_path=db_path)
            conn = None
            try:
                with sqlite_kv._conn() as conn:
                    conn.execute("SELECT 1")
                with self.assertRaises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")
            finally:
                if conn is not None:
                    conn.close()

    def test_sqlite_key_value_store_closes_connections_after_errors(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "key_value_store_test.db")
            sqlite_kv = SQLiteKeyValueStore(db_path=db_path)
            conn = None
            try:
                with self.assertRaises(RuntimeError):
                    with sqlite_kv._conn() as conn:
                        raise RuntimeError("operation failed")
                with self.assertRaises(sqlite3.ProgrammingError):
                    conn.execute("SELECT 1")
            finally:
                if conn is not None:
                    conn.close()

    def test_dynamodb_batch_parallelism_correctness(self):
        # issue #83 follow-up: insert_many/get_many/remove_many now fan their
        # chunked BatchWriteItem/BatchGetItem calls out across a thread pool
        # instead of issuing them one at a time (see _DDB_BATCH_MAX_WORKERS
        # in store.py). _run_common_kv_store_tests above only ever exercises
        # 1-3 items, i.e. the single-chunk fast path -- this drives item
        # counts past both chunk caps (25 for writes, 100 for reads) to
        # cover the multi-chunk/multi-thread path for correctness.
        table_name = "birddog_key_value_store_unittest"
        try:
            ddb_kv = DynamoDBKeyValueStore(table_name=table_name)
            ns = f"unittest:kv:dynamodb-batch:{uuid.uuid4().hex}"
            ddb_kv.insert(ns, "smoke", "v")
            ddb_kv.remove_all(ns)
        except (
            botocore.exceptions.NoCredentialsError,
            botocore.exceptions.PartialCredentialsError,
            botocore.exceptions.EndpointConnectionError,
            botocore.exceptions.ClientError,
        ) as e:
            self.skipTest(f"DynamoDBKeyValueStore not available (skipping): {e}")
            return

        try:
            n = 130  # > 100 (get_many chunk) and > 25 (write chunk) with margin
            items = {f"k{i}": f"v{i}" for i in range(n)}

            ddb_kv.insert_many(ns, items)
            self.assertEqual(ddb_kv.count(ns), n)
            self.assertEqual(ddb_kv.get_many(ns, list(items.keys())), items)

            # a chunk boundary must not swallow or duplicate a missing key
            partial_keys = list(items.keys())[:5] + ["does-not-exist"]
            self.assertEqual(ddb_kv.get_many(ns, partial_keys), {f"k{i}": f"v{i}" for i in range(5)})

            # remove a span crossing more than one write chunk
            to_remove = list(items.keys())[:60]
            ddb_kv.remove_many(ns, to_remove)
            self.assertEqual(ddb_kv.count(ns), n - len(to_remove))
            remaining = ddb_kv.get_many(ns, list(items.keys()))
            self.assertEqual(set(remaining.keys()), set(items.keys()) - set(to_remove))
            self.assertEqual(remaining, {k: items[k] for k in remaining})
        finally:
            ddb_kv.remove_all(ns)
            self.assertEqual(ddb_kv.count(ns), 0)


if __name__ == "__main__":
    unittest.main()
