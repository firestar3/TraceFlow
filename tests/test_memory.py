import asyncio
import io
import json
import tracemalloc
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from traceflow import watch, watch_block


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.was_tracing = tracemalloc.is_tracing()
        if not self.was_tracing:
            self.addCleanup(tracemalloc.stop)
        capture = patch("sys.stdout", new_callable=io.StringIO)
        self.output = capture.start()
        self.addCleanup(capture.stop)

    def test_nested_measurements_record_deltas_until_outer_exit(self):
        @watch(track_memory=True, export_json=True)
        def allocate():
            self.assertTrue(tracemalloc.is_tracing())
            return bytearray(64)

        with watch_block("outer", track_memory=True, export_json=True):
            self.assertEqual(len(allocate()), 64)
            self.assertTrue(tracemalloc.is_tracing())

        self.assertEqual(tracemalloc.is_tracing(), self.was_tracing)
        records = [json.loads(line) for line in self.output.getvalue().splitlines()]
        self.assertEqual([r["name"] for r in records], ["allocate", "outer"])
        for record in records:
            self.assertIsInstance(record["memory_diff_mb"], float)

    def test_caller_owns_preexisting_session(self):
        if not self.was_tracing:
            tracemalloc.start(7)
        limit = tracemalloc.get_traceback_limit()

        @watch(track_memory=True)
        def work():
            with watch_block("inner", track_memory=True):
                self.assertEqual(tracemalloc.get_traceback_limit(), limit)

        with patch.object(tracemalloc, "stop", wraps=tracemalloc.stop) as stop:
            work()
            stop.assert_not_called()
        self.assertTrue(tracemalloc.is_tracing())
        self.assertEqual(tracemalloc.get_traceback_limit(), limit)

    def test_exception_releases_decorator_and_block(self):
        @watch(track_memory=True)
        def fail():
            raise LookupError("missing")

        with self.assertRaises(LookupError):
            fail()
        self.assertEqual(tracemalloc.is_tracing(), self.was_tracing)
        with self.assertRaises(KeyboardInterrupt):
            with watch_block("interrupted", track_memory=True):
                raise KeyboardInterrupt
        self.assertEqual(tracemalloc.is_tracing(), self.was_tracing)
        self.assertEqual(self.output.getvalue().count(" MB]"), 2)

    def test_threads_can_exit_in_order_of_entry(self):
        entered, release = Event(), Event()

        @watch(track_memory=True)
        def worker():
            entered.set()
            self.assertTrue(release.wait(10))
            return tracemalloc.is_tracing()

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                with watch_block("first", track_memory=True):
                    future = pool.submit(worker)
                    self.assertTrue(entered.wait(10))
            finally:
                release.set()
            self.assertTrue(future.result(timeout=10))
        self.assertEqual(tracemalloc.is_tracing(), self.was_tracing)

    def test_cancelling_one_task_preserves_other_measurements(self):
        async def run():
            entered = asyncio.Event()

            @watch(track_memory=True)
            async def worker():
                entered.set()
                await asyncio.Event().wait()

            task = asyncio.create_task(worker())
            await asyncio.wait_for(entered.wait(), timeout=10)
            with watch_block("second", track_memory=True):
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(tracemalloc.is_tracing())

        asyncio.run(run())
        self.assertEqual(tracemalloc.is_tracing(), self.was_tracing)

    def test_sample_failure_releases_measurement(self):
        from traceflow._memory import finish_memory, start_memory

        with patch.object(tracemalloc, "get_traced_memory", side_effect=MemoryError):
            with self.assertRaises(MemoryError):
                start_memory()
        self.assertEqual(tracemalloc.is_tracing(), self.was_tracing)
        start = start_memory()
        with patch.object(tracemalloc, "get_traced_memory", side_effect=MemoryError):
            with self.assertRaises(MemoryError):
                finish_memory(start)
        self.assertEqual(tracemalloc.is_tracing(), self.was_tracing)
