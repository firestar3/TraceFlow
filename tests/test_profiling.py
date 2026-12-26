"""Deterministic samples for accounting and live checks for hook ownership."""

import gc
import json
import sys
import threading
import time
import unittest
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from traceflow._collector import Recorder
from traceflow._profile_report import (
    render_html,
    render_speedscope,
    render_timeline,
    summary,
)
from traceflow._sampling import Sampler, observation_stats
from traceflow.profiling import Profiler

HERE = Path(__file__).resolve()
ROOT = HERE.parent


def frame(name, line, caller=None, path=HERE):
    code = SimpleNamespace(co_filename=str(path), co_name=name, co_firstlineno=line - 1)
    return SimpleNamespace(f_code=code, f_globals={}, f_lineno=line, f_back=caller)


def sampler(threads=False, limit=100):
    return Sampler(None, ROOT, 5, threads, limit)


class SampleTests(unittest.TestCase):
    def test_single_thread_statistics_match_distinct_ticks(self):
        samples = []
        for end in [*range(1, 22), 500]:
            self.assertEqual(observation_stats(samples, threads=False), observation_stats(samples))
            samples.append({"end_us": end, "weight_us": end if end == 500 else 1})
        result = observation_stats(samples, threads=False)
        self.assertEqual(result, observation_stats(samples))
        self.assertIn("One interval", result["warnings"][0])

    def test_threads_at_one_instant_do_not_count_as_independent_observations(self):
        ticks = [{"thread": n, "end_us": 100, "weight_us": 100} for n in range(30)]
        stats = observation_stats(ticks)
        self.assertEqual(stats["observations"], 1)
        self.assertIn("Few samples", stats["warnings"][0])
        ticks.extend({"thread": 0, "end_us": n * 100, "weight_us": 100} for n in range(2, 21))
        self.assertFalse(observation_stats(ticks)["warnings"])
        ticks.append({"thread": 0, "end_us": 10000, "weight_us": 8000})
        stats = observation_stats(ticks)
        self.assertEqual(stats["longest_interval_us"], 8000)
        self.assertIn("80%", stats["warnings"][0])

    def test_sample_limit_does_not_record_a_later_frame(self):
        capture = sampler(limit=1)
        capture.tick({capture.owner: frame("first", 3)}, 200, 200)
        capture.tick({capture.owner: frame("beyond_limit", 6)}, 400, 200)
        self.assertEqual(len(capture.frames), 1)

    def test_discards_snapshot_if_stopped_during_frame_capture(self):
        capture = sampler()
        capture.stopped.set()
        self.assertFalse(capture.tick({capture.owner: frame("late", 7)}, 600, 600))
        self.assertFalse(capture.samples)
        self.assertFalse(capture.frames)

    def test_exact_export_marks_a_removed_trace_hook_even_with_no_open_calls(self):
        def turn_off():
            sys.settrace(None)

        for nested in (False, True):
            with Recorder(HERE, timeline=True) as recording:
                if nested:
                    turn_off()
                else:
                    sys.settrace(None)
            exported = json.loads(render_timeline("app", recording))
            self.assertEqual(exported["name"], "app (partial)")
            events = exported["profiles"][0]["events"]
            self.assertEqual([event["type"] for event in events], ["O", "C"] if nested else [])

    def test_leaf_line_and_self_time_use_measured_weights(self):
        capture = sampler()
        caller = frame("checkout", 3)
        external = frame("library", 12, caller, ROOT.parent / "outside.py")
        leaf = frame("lookup", 8, external)
        for index, current in enumerate([leaf, leaf, caller]):
            end = [2000, 5000, 25000][index]
            capture.tick({capture.owner: current}, end, [2000, 3000, 20000][index])
        capture.duration_us = 26000
        data = capture.report("orders.py", False)
        self.assertEqual(len(data["stacks"]), 2)
        self.assertEqual([f["name"] for f in data["frames"]], ["lookup", "checkout"])
        self.assertEqual(data["stacks"][0], [1, 0])
        self.assertEqual(data["samples"][0]["line"], 8)
        self.assertNotIn("outside.py", json.dumps(data))
        self.assertIn("80.0%  checkout", list(summary(data))[-2])
        self.assertIn("20.0%  lookup", list(summary(data))[-1])

    def test_thread_selection_gaps_and_export_frame_indices(self):
        first = frame("owner", 5)
        second = frame("worker", 7)
        capture = sampler(threads=True)
        owner = capture.owner
        capture.tick({owner: first}, 4000, 4000)
        capture.tick({owner: first, owner + 10: second}, 11000, 7000)
        capture.tick({owner + 10: second}, 18000, 7000)
        capture.tick({owner: first}, 21000, 3000)
        capture.duration_us = 25000
        data = capture.report("app", False)
        exported = json.loads(render_speedscope(data))
        self.assertEqual(exported["shared"]["frames"], data["frames"])
        main, worker = exported["profiles"]
        self.assertEqual(main["samples"], [[0], [0], [], [0], []])
        self.assertEqual(main["weights"], [4000, 7000, 7000, 3000, 4000])
        self.assertEqual(worker["samples"], [[], [1], [1], []])
        for profile in (main, worker):
            self.assertEqual(profile["unit"], "microseconds")
            self.assertEqual(sum(profile["weights"]), profile["endValue"])
            self.assertEqual(len(profile["samples"]), len(profile["weights"]))
        capture = sampler()
        capture.tick({owner + 10: second}, 100, 100)
        self.assertFalse(capture.samples)

    def test_empty_truncated_depth_and_limit_conditions(self):
        capture = sampler(limit=1)
        capture.duration_us = 500
        data = capture.report("empty", False)
        self.assertIn("No project samples", " ".join(summary(data)))
        self.assertEqual(json.loads(render_speedscope(data))["profiles"][0]["weights"], [500])
        current = None
        for _ in range(150):
            current = frame("recur", 9, current)
        capture.tick({capture.owner: current}, 200, 200)
        self.assertFalse(capture.tick({capture.owner: current}, 400, 200))
        data = capture.report("deep", False)
        self.assertEqual(data["limits"], ["sample limit", "stack depth limit"])
        self.assertEqual(len(data["stacks"][0]), 128)
        self.assertEqual(len(data["samples"]), 1)

    def test_report_cannot_inject_code_or_terminal_control_characters(self):
        capture = sampler()
        name = "</script><script>alert('bad')</script>"
        capture.tick({capture.owner: frame(name + "\x1b", 9)}, 100, 100)
        capture.duration_us = 110
        data = capture.report(name, False)
        page = render_html(data)
        self.assertNotIn(name, page)
        self.assertNotIn("innerHTML", page)
        self.assertNotIn("https://", page)
        self.assertNotIn("\x1b", " ".join(summary(data)))
        self.assertIn("default-src 'none'", page)
        payload = page.split('<script type="application/json" id="data">')[1].split("</script>")[0]
        self.assertEqual(json.loads(payload), data)


@unittest.skipUnless(hasattr(sys, "_current_frames"), "requires thread stack snapshots")
class ProfileTests(unittest.TestCase):
    def test_shared_profiler_rejects_concurrent_entry_during_startup(self):
        profiler = Profiler(ROOT, interval_ms=60000)
        entered = threading.Event()
        release = threading.Event()
        start = Sampler.start

        def pause_start(capture):
            start(capture)
            if not entered.is_set():
                entered.set()
                release.wait(timeout=5)

        def profile_once():
            with profiler:
                return profiler._sampler.worker

        with patch.object(Sampler, "start", pause_start), ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(profile_once)
            try:
                self.assertTrue(entered.wait(timeout=5))
                with self.assertRaisesRegex(RuntimeError, "already running"):
                    profile_once()
            finally:
                release.set()
            self.assertFalse(first.result(timeout=5).is_alive())
        self.assertFalse(profile_once().is_alive())

    def test_failed_start_stops_worker_and_allows_retry(self):
        profiler = Profiler(ROOT, interval_ms=60000)
        workers = []
        start = Sampler.start

        def interrupted(capture):
            start(capture)
            workers.append(capture.worker)
            raise RuntimeError("start failed")

        with patch.object(Sampler, "start", interrupted), self.assertRaisesRegex(RuntimeError, "start failed"):
            profiler.__enter__()
        workers[0].join(timeout=3)
        self.assertFalse(workers[0].is_alive())
        with patch.object(sys, "_current_frames", None), self.assertRaisesRegex(RuntimeError, "requires"):
            profiler.__enter__()
        with profiler:
            pass
        self.assertFalse(profiler.report()["incomplete"])

    def test_exit_status_never_compares_arbitrary_objects_with_zero(self):
        class Status:
            def __eq__(self, other):
                raise AssertionError("comparison ran")

        profiler = Profiler(ROOT, interval_ms=60000)
        for code, incomplete in ((None, False), (0, False), (False, False), (5, True), (0.0, True), (Status(), True)):
            with self.assertRaises(SystemExit) as caught, profiler:
                raise SystemExit(code)
            self.assertIs(caught.exception.code, code)
            self.assertIs(profiler.report()["incomplete"], incomplete)

    def test_sampler_releases_locals_and_preserves_active_debug_hooks(self):
        def observer(frame, event, arg):
            return None

        class Value:
            def __repr__(self):
                raise AssertionError("should never inspect a local value")

        def run():
            local = Value()
            profile._sampler.worker.join(timeout=3)
            return weakref.ref(local)

        original = sys.gettrace(), sys.getprofile()
        try:
            sys.settrace(observer)
            sys.setprofile(observer)
            with Profiler(ROOT, interval_ms=1, max_samples=2) as profile:
                ref = run()
                self.assertIs(sys.gettrace(), observer)
                self.assertIs(sys.getprofile(), observer)
        finally:
            sys.settrace(original[0])
            sys.setprofile(original[1])
        gc.collect()
        self.assertIsNone(ref())
        self.assertEqual(len(profile.report()["samples"]), 2)

    def test_context_reuses_no_frames_or_threads_and_preserves_hooks(self):
        profiler = Profiler(ROOT, interval_ms=1, max_samples=2)
        with self.assertRaises(RuntimeError):
            profiler.report()
        trace, profile = sys.gettrace(), sys.getprofile()
        threads = set(threading.enumerate())
        with profiler:
            with self.assertRaises(RuntimeError):
                profiler.report()
            with self.assertRaises(RuntimeError):
                profiler.__enter__()
            self.assertIs(sys.gettrace(), trace)
            self.assertIs(sys.getprofile(), profile)
            profiler._sampler.worker.join(timeout=3)
        self.assertIs(sys.gettrace(), trace)
        self.assertIs(sys.getprofile(), profile)
        self.assertFalse([t for t in set(threading.enumerate()) - threads if t.name == "TraceFlow sampler"])
        data = profiler.report()
        self.assertFalse(data["incomplete"])
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["samples"]), 2)
        data["samples"].clear()
        self.assertEqual(len(profiler.report()["samples"]), 2)
        self.assertIn("Flame graph", profiler.to_html())
        self.assertEqual(json.loads(profiler.to_speedscope())["profiles"][0]["type"], "sampled")
        with self.assertRaisesRegex(ValueError, "private"), profiler:
            raise ValueError("private")
        self.assertTrue(profiler.report()["incomplete"])
        self.assertNotIn("private", profiler.to_html())
        self.assertFalse(profiler._sampler.worker.is_alive())

    def test_report_mutations_cannot_change_future_exports(self):
        with Profiler(ROOT, interval_ms=1, max_samples=2) as profile:
            profile._sampler.worker.join(timeout=3)
        saved = profile.report()
        self.assertTrue(saved["samples"])
        html = profile.to_html()
        timeline = profile.to_speedscope()
        for _ in range(2):
            snapshot = profile.report()
            snapshot["samples"][0]["weight_us"] = 0
            snapshot["frames"][0]["name"] = "overwritten"
            snapshot["stacks"][0].clear()
            snapshot["warnings"].append("extra")
            self.assertEqual(profile.to_html(), html)
            self.assertEqual(profile.to_speedscope(), timeline)
            self.assertEqual(profile.report(), saved)

    def test_denied_observer_does_not_stop_program(self):
        completed = []
        denied = patch.object(sys, "_current_frames", side_effect=RuntimeError("private policy"))
        with denied, Profiler(ROOT, interval_ms=1) as profile:
            profile._sampler.worker.join(timeout=3)
            completed.append(1)
        self.assertEqual(completed, [1])
        self.assertEqual(profile.report()["limits"], ["sampling interrupted"])
        self.assertNotIn("private policy", profile.to_html())

    def test_worker_name_and_arguments_are_not_retained(self):
        stop = threading.Event()

        def serve(token):
            stop.wait(timeout=5)

        worker = threading.Thread(target=serve, args=("private-arg",), name="private-worker")
        worker.start()
        try:
            with Profiler(ROOT, threads=True, interval_ms=2) as profile:
                deadline = time.monotonic() + 3
                while len(profile._sampler.thread_ids) < 2 and time.monotonic() < deadline:
                    time.sleep(0.01)
        finally:
            stop.set()
            worker.join(timeout=3)
        data = profile.report()
        self.assertIn("serve", [f["name"] for f in data["frames"]])
        self.assertGreaterEqual(len({sample["thread"] for sample in data["samples"]}), 2)
        for output in [json.dumps(data), profile.to_html(), profile.to_speedscope()]:
            self.assertNotIn("private-", output)
            self.assertNotIn(ROOT.as_posix(), output)

    def test_configuration_rejected_before_sampling(self):
        for value in (0, -1, 0.01, 60001, True, None, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                Profiler(ROOT, interval_ms=value)
        for value in (None, 0, -5, True, 1.5):
            with self.assertRaises(ValueError):
                Profiler(ROOT, max_samples=value)
        with self.assertRaises(ValueError):
            Profiler(HERE)
        with self.assertRaises(TypeError):
            Profiler(ROOT, threads=1)
