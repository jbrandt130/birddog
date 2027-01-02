"""Tests for the service-call log's write buffer.

Every service call is logged as one row, so a burst of queue work used to
drive thousands of single put_item calls a minute -- 6,126 in one minute
during the 2027-01-01 task drain, which exhausted boto3's connection pool and
raced the KillSwitch's query on the shared Table resource. Rows are now
buffered and written in batches, and any read of the log writes what is
buffered first so the window it reports on is complete.
"""

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, UTC

from birddog.log import (
    DynamoDBServiceLogger,
    SQLLiteServiceLogger,
    ServiceLogger,
    _ServiceLogBuffer,
    _RateHistory,
    _LOG_TTL_ATTRIBUTE,
)


class _FakeBatch:
    def __init__(self, sink):
        self._sink = sink

    def put_item(self, Item):
        self._sink.append(Item)

    def delete_item(self, Key):
        self._sink.append(("delete", Key))


class _FakeTable:
    """Records what was written and answers queries from what it holds."""

    def __init__(self, fail_writes=False):
        self.written = []
        self.queries = []
        self.fail_writes = fail_writes

    def batch_writer(self):
        table = self

        class _Ctx:
            def __enter__(self):
                if table.fail_writes:
                    raise RuntimeError("table unreachable")
                return _FakeBatch(table.written)

            def __exit__(self, *exc):
                return False
        return _Ctx()

    def query(self, **kwargs):
        self.queries.append(kwargs)
        return {"Items": []}


def _logger_with(table):
    """A service logger wired to a fake table, bypassing AWS setup."""
    log = DynamoDBServiceLogger.__new__(DynamoDBServiceLogger)
    log._table = table
    log._lock = threading.Lock()
    log._buffer = _ServiceLogBuffer()
    log._rate_history = _RateHistory()
    return log


class ServiceLogBufferTests(unittest.TestCase):
    """The bounds that force a flush."""

    def test_a_row_below_both_bounds_does_not_ask_for_a_flush(self):
        buf = _ServiceLogBuffer(max_age_s=60.0, max_rows=10)
        self.assertFalse(buf.add({"n": 1}))
        self.assertEqual(len(buf), 1)

    def test_the_row_cap_forces_a_flush(self):
        # the backstop: without it a burst with no intervening read would grow
        # the buffer without bound
        buf = _ServiceLogBuffer(max_age_s=3600.0, max_rows=3)
        self.assertEqual([buf.add({"n": i}) for i in range(3)],
                         [False, False, True])

    def test_age_forces_a_flush(self):
        buf = _ServiceLogBuffer(max_age_s=0.05, max_rows=10_000)
        self.assertFalse(buf.add({"n": 1}))
        time.sleep(0.06)
        self.assertTrue(buf.add({"n": 2}),
                        "a quiet spell must not leave rows unwritten")

    def test_age_is_measured_from_the_oldest_row(self):
        buf = _ServiceLogBuffer(max_age_s=0.05, max_rows=10_000)
        buf.add({"n": 1})
        time.sleep(0.06)
        buf.add({"n": 2})
        buf.drain()
        # the clock restarts with the next row, not from the drained batch
        self.assertFalse(buf.add({"n": 3}))

    def test_drain_empties_the_buffer(self):
        buf = _ServiceLogBuffer()
        buf.add({"n": 1})
        buf.add({"n": 2})
        self.assertEqual(buf.drain(), [{"n": 1}, {"n": 2}])
        self.assertEqual(len(buf), 0)
        self.assertEqual(buf.drain(), [])

    def test_put_back_restores_rows_in_order(self):
        buf = _ServiceLogBuffer()
        buf.add({"n": 3})
        buf.put_back([{"n": 1}, {"n": 2}])
        self.assertEqual(buf.drain(), [{"n": 1}, {"n": 2}, {"n": 3}])

    def test_put_back_past_the_cap_drops_the_oldest(self):
        # the KillSwitch reads recent rates, so the recent end is what matters
        buf = _ServiceLogBuffer(max_rows=2)
        buf.add({"n": 3})
        buf.put_back([{"n": 1}, {"n": 2}])
        self.assertEqual(buf.drain(), [{"n": 2}, {"n": 3}])


class ServiceLoggerBufferingTests(unittest.TestCase):
    """What reaches the table, and when."""

    def _call(self, log, resource="KVStore"):
        log.log_service_call(resource, "get", "p", 10, 0.5)

    def test_a_call_is_buffered_not_written(self):
        table = _FakeTable()
        log = _logger_with(table)
        self._call(log)
        self.assertEqual(table.written, [], "the row should still be buffered")
        self.assertEqual(len(log._buffer), 1)

    def test_flush_writes_the_batch(self):
        table = _FakeTable()
        log = _logger_with(table)
        for _ in range(3):
            self._call(log)
        self.assertEqual(log.flush(), 3)
        self.assertEqual(len(table.written), 3)
        self.assertEqual(len(log._buffer), 0)

    def test_flush_of_an_empty_buffer_writes_nothing(self):
        table = _FakeTable()
        log = _logger_with(table)
        self.assertEqual(log.flush(), 0)
        self.assertEqual(table.written, [])

    def test_reading_the_log_flushes_first(self):
        """The invariant the KillSwitch depends on.

        load_logs() must not report on a window whose most recent rows are
        still sitting in memory -- at a 1-minute buffer against the shortest
        5-minute threshold window that is a rate up to a fifth low.
        """
        table = _FakeTable()
        log = _logger_with(table)
        self._call(log)
        now = datetime.utcnow()
        log.load_logs(now - timedelta(minutes=5), now)
        self.assertEqual(len(table.written), 1, "the buffered row must be written")
        self.assertTrue(table.queries, "and the query must still run")

    def test_truncate_flushes_first(self):
        table = _FakeTable()
        log = _logger_with(table)
        self._call(log)
        log.truncate(datetime.utcnow() - timedelta(days=15))
        self.assertEqual(len(table.written), 1)

    def test_a_failed_flush_keeps_the_rows(self):
        table = _FakeTable(fail_writes=True)
        log = _logger_with(table)
        self._call(log)
        self.assertEqual(log.flush(), 0)
        self.assertEqual(len(log._buffer), 1, "rows must survive for the next try")
        # and go out once the table is reachable again
        table.fail_writes = False
        self.assertEqual(log.flush(), 1)
        self.assertEqual(len(table.written), 1)

    def test_a_failed_flush_does_not_stop_the_threshold_check(self):
        # the KillSwitch flushes before it evaluates and must evaluate either
        # way, so a write failure cannot propagate out of load_logs()
        table = _FakeTable(fail_writes=True)
        log = _logger_with(table)
        self._call(log)
        now = datetime.utcnow()
        log.load_logs(now - timedelta(minutes=5), now)   # must not raise
        self.assertTrue(table.queries)

    def test_the_timestamp_is_taken_when_the_call_happened(self):
        # not when it is written, so retention and the query window both
        # measure from the call
        table = _FakeTable()
        log = _logger_with(table)
        self._call(log)
        time.sleep(0.05)
        before_flush = datetime.utcnow().isoformat()
        log.flush()
        self.assertLess(table.written[0]["timestamp"], before_flush)

    def test_the_ttl_stamp_is_carried_on_each_row(self):
        table = _FakeTable()
        log = _logger_with(table)
        self._call(log)
        log.flush()
        self.assertIn(_LOG_TTL_ATTRIBUTE, table.written[0])


class SQLiteServiceLoggerBufferingTests(unittest.TestCase):
    """The development backend buffers the same way.

    Buffering lives on ServiceLogger rather than the DynamoDB subclass so the
    local backend exercises it: an ordering mistake around the flush would
    otherwise only ever appear in production.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = SQLLiteServiceLogger(db_path=os.path.join(tmp.name, "svc.db"))

    def _call(self, resource="KVStore"):
        self.log.log_service_call(resource, "get", "p", 10, 0.5)

    def _rows_on_disk(self):
        """Row count read directly, bypassing load_logs() and its flush."""
        conn = sqlite3.connect(self.log._db_path)
        try:
            return conn.execute("SELECT COUNT(*) FROM service_logs").fetchone()[0]
        finally:
            conn.close()

    def test_a_call_is_buffered_not_written(self):
        self._call()
        self.assertEqual(self._rows_on_disk(), 0)
        self.assertEqual(len(self.log._buffer), 1)

    def test_flush_writes_every_buffered_row(self):
        for _ in range(5):
            self._call()
        self.assertEqual(self.log.flush(), 5)
        self.assertEqual(self._rows_on_disk(), 5)

    def test_reading_the_log_flushes_first(self):
        self._call()
        now = datetime.now(UTC)
        df = self.log.load_logs(now - timedelta(minutes=5), now + timedelta(minutes=1))
        self.assertEqual(self._rows_on_disk(), 1)
        self.assertEqual(len(df), 1, "the call must appear in the window it happened in")

    def test_truncate_flushes_first(self):
        self._call()
        self.log.truncate(datetime.now(UTC) - timedelta(days=15))
        self.assertEqual(self._rows_on_disk(), 1, "a fresh row must survive the trim")

    def test_the_row_cap_forces_a_write_without_any_read(self):
        # the backstop, on the backend a developer actually runs
        self.log._buffer = _ServiceLogBuffer(max_age_s=3600.0, max_rows=3)
        for _ in range(3):
            self._call()
        self.assertEqual(self._rows_on_disk(), 3)


class RateHistoryTests(unittest.TestCase):
    """Per-minute counts the KillSwitch reads its windows from."""

    def setUp(self):
        self.history = _RateHistory()
        self.now = time.time()

    def _fill(self, resource, per_minute, minutes, size=0):
        for m in range(minutes):
            at = self.now - (minutes - 1 - m) * 60
            for _ in range(per_minute):
                self.history.record(resource, size, now=at)

    def test_counts_and_sizes_accumulate(self):
        self._fill("KVStore", 3, 1, size=10)
        self.assertEqual(self.history.totals(5, now=self.now), {"KVStore": (3, 30)})

    def test_resources_are_counted_separately(self):
        self.history.record("KVStore", 1, now=self.now)
        self.history.record("StringQueue", 2, now=self.now)
        self.assertEqual(self.history.totals(5, now=self.now),
                         {"KVStore": (1, 1), "StringQueue": (1, 2)})

    def test_minutes_outside_the_window_are_excluded(self):
        self.history.record("KVStore", 0, now=self.now - 600)   # 10 min ago
        self.history.record("KVStore", 0, now=self.now)
        self.assertEqual(self.history.totals(5, now=self.now)["KVStore"][0], 1)
        self.assertEqual(self.history.totals(30, now=self.now)["KVStore"][0], 2)

    def test_a_partial_window_reports_only_what_happened(self):
        """Absent minutes count as zero.

        This is what lets one rule serve both jobs: the long window cannot be
        tripped by a burst, because the burst must supply the whole window's
        worth of volume on its own.
        """
        self._fill("KVStore", 25000, 1)
        count = self.history.totals(360, now=self.now)["KVStore"][0]
        self.assertEqual(int(count / 360), 69)

    def test_minutes_past_the_span_are_forgotten(self):
        history = _RateHistory(max_minutes=5)
        for m in range(20):
            history.record("KVStore", 0, now=self.now + m * 60)
        self.assertLessEqual(len(history._minutes), 5, "memory must stay bounded")
        self.assertEqual(history.totals(5, now=self.now + 19 * 60)["KVStore"][0], 5)

    def test_ensure_span_only_grows(self):
        history = _RateHistory(max_minutes=60)
        history.ensure_span(360)
        self.assertEqual(history._max_minutes, 360)
        history.ensure_span(5)
        self.assertEqual(history._max_minutes, 360, "a shorter window must not shrink it")

    def test_clear_empties_it(self):
        self._fill("KVStore", 10, 3)
        self.history.clear()
        self.assertEqual(self.history.totals(360, now=self.now), {})

    def test_an_unseen_resource_is_absent_rather_than_an_error(self):
        self.assertEqual(self.history.totals(5, now=self.now).get("KVStore"), None)

    def test_concurrent_records_are_not_lost(self):
        # every service call lands here, from 32+ worker threads
        def work():
            for _ in range(500):
                self.history.record("KVStore", 1, now=self.now)
        threads = [threading.Thread(target=work) for _ in range(8)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(self.history.totals(5, now=self.now), {"KVStore": (4000, 4000)})


class RateHistoryWiringTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = SQLLiteServiceLogger(db_path=os.path.join(tmp.name, "svc.db"))

    def test_a_service_call_is_counted_as_it_happens(self):
        """Counted on the shared base, so both backends feed the KillSwitch."""
        self.log.log_service_call("KVStore", "get", "p", 40, 0.1)
        self.log.log_service_call("KVStore", "get", "p", 60, 0.1)
        self.assertEqual(self.log.rate_history.totals(5), {"KVStore": (2, 100)})

    def test_counting_does_not_depend_on_the_row_being_written(self):
        # the row is still buffered; the rate is readable regardless
        self.log.log_service_call("KVStore", "get", "p", 10, 0.1)
        self.assertEqual(len(self.log._buffer), 1)
        self.assertEqual(self.log.rate_history.totals(5)["KVStore"][0], 1)


class BackendParityTests(unittest.TestCase):
    def test_both_backends_share_the_buffering(self):
        for cls in (SQLLiteServiceLogger, DynamoDBServiceLogger):
            for name in ("log_service_call", "flush", "rate_history"):
                self.assertIs(
                    getattr(cls, name), getattr(ServiceLogger, name),
                    f"{cls.__name__}.{name} must come from ServiceLogger so both "
                    f"backends buffer identically")
            for name in ("_row", "_write_rows"):
                self.assertIsNot(
                    getattr(cls, name), getattr(ServiceLogger, name),
                    f"{cls.__name__} must supply its own {name}")


if __name__ == "__main__":
    unittest.main()
