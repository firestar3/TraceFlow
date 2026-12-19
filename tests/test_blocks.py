import asyncio
import io
import json
import sys
import threading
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
                with self.assertRaises(ValueError):
                    with block:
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
