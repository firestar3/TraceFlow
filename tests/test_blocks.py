import asyncio
import io
import json
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout

import traceflow
from traceflow import watch, watch_block


def records(output):
    return [json.loads(line) for line in output.getvalue().splitlines()]


class BlockTests(unittest.TestCase):
    def test_nested_reuse_restores_outer_capture_and_depth_after_failure(self):
        block = watch_block("step", export_json=True, capture_prints=True, thread_safe=True)
        with redirect_stdout(io.StringIO()) as output:
            with block as outer:
                self.assertIs(outer, block)
                print("before", end="")
                with self.assertRaises(ValueError), block:
                    print("inner")
                    raise ValueError("failed")
                self.assertEqual(output.getvalue(), "")
                print(" after")
            self.assertIs(sys.stdout, output)
            with block:
                print("again")
        inner, outer, again = records(output)
        self.assertEqual([inner["depth"], outer["depth"], again["depth"]], [1, 0, 0])
        self.assertEqual(inner["exception"], "ValueError")
        self.assertEqual(inner["prints"], ["inner"])
        self.assertEqual(outer["prints"], ["before after"])
        self.assertEqual(again["prints"], ["again"])

    def test_disabled_entry_does_not_displace_enabled_entry(self):
        self.addCleanup(traceflow.enable)
        block = watch_block("step", track_time=False)
        with redirect_stdout(io.StringIO()) as output:
            with block:
                traceflow.disable()
                with block:
                    traceflow.enable()
            traceflow.disable()
            with block:
                traceflow.enable()
                with block:
                    pass
            with block:
                pass
        self.assertEqual(output.getvalue().splitlines(), ["step", "└── done"] * 3)

    def test_overlapping_tasks_and_cancellation(self):
        block = watch_block("step", export_json=True, capture_prints=True, thread_safe=True)

        async def run():
            entered = asyncio.Event()

            async def worker():
                try:
                    with block:
                        print("cancelled", end="")
                        entered.set()
                        await asyncio.Event().wait()
                finally:
                    with block:
                        print("reused")

            task = asyncio.create_task(worker())
            await asyncio.wait_for(entered.wait(), timeout=10)
            with block:
                print("other", end="")
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                print(" task")

        with redirect_stdout(io.StringIO()) as output:
            asyncio.run(run())
            self.assertIs(sys.stdout, output)
        cancelled, reused, other = records(output)
        self.assertEqual(cancelled["exception"], "CancelledError")
        self.assertEqual([r["prints"] for r in (cancelled, reused, other)],
                         [["cancelled"], ["reused"], ["other task"]])
        self.assertEqual([r["depth"] for r in (cancelled, reused, other)], [0, 0, 0])

    def test_overlapping_threads_keep_separate_capture_and_buffers(self):
        block = watch_block("step", export_json=True, capture_prints=True, thread_safe=True)
        barrier = threading.Barrier(2, timeout=10)

        @watch(export_json=True)
        def inner(value):
            return value

        def worker(value):
            with block:
                print(value, end="")
                inner(value)
                barrier.wait()
                print("!")

        with redirect_stdout(io.StringIO()) as output:
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(worker, ["one", "two"]))
            self.assertIs(sys.stdout, output)
        rows = records(output)
        self.assertEqual(len(rows), 4)
        self.assertEqual({row["prints"][0] for row in rows if row["depth"] == 0},
                         {"one!", "two!"})
        for thread_id in {row["thread_id"] for row in rows}:
            child, parent = [r for r in rows if r["thread_id"] == thread_id]
            self.assertEqual((child["depth"], parent["depth"]), (1, 0))
            self.assertEqual(child["return"], repr(parent["prints"][0][:-1]))

    def test_slow_stream_keeps_buffered_trees_and_json_records_together(self):
        class SlowStream(io.StringIO):
            def write(self, text):
                length = super().write(text)
                time.sleep(0.001)
                return length

        start = threading.Barrier(4, timeout=10)
        for as_json in (False, True):
            @watch(track_time=False, export_json=as_json)
            def inner(n):
                return n

            @watch(thread_safe=True, track_time=False, export_json=as_json)
            def outer(n):
                start.wait()
                return inner(n)

            with self.subTest(as_json=as_json), redirect_stdout(SlowStream()) as output:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    self.assertEqual(list(pool.map(outer, range(4))), list(range(4)))
                if as_json:
                    rows = records(output)
                    self.assertEqual(len(rows), 8)
                    for child, parent in zip(rows[::2], rows[1::2]):
                        self.assertEqual((child["name"], parent["name"]), ("inner", "outer"))
                        self.assertEqual(child["return"], parent["return"])
                else:
                    lines = output.getvalue().splitlines()
                    trees = [lines[i:i + 4] for i in range(0, len(lines), 4)]
                    self.assertCountEqual(trees, [
                        [f"outer(n={n})", f"├── inner(n={n})", f"│   └── return {n}", f"└── return {n}"]
                        for n in range(4)
                    ])

    def test_buffered_logger_can_wait_for_a_traced_worker(self):
        @watch(thread_safe=True, track_time=False)
        def worker():
            return 42

        completed = []

        class Logger:
            def log(self, level, message):
                completed.append(pool.submit(worker).result(timeout=10))

        block = watch_block("batch", logger=Logger(), thread_safe=True)
        with redirect_stdout(io.StringIO()) as out, ThreadPoolExecutor(max_workers=1) as pool, block:
            pass
        self.assertEqual(completed, [42, 42])
        self.assertEqual(out.getvalue().splitlines(), ["worker()", "└── return 42"] * 2)
