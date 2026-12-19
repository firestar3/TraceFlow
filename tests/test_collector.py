import io
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from traceflow._collector import Recorder
from traceflow.cli import _tree


SCRIPT = Path(__file__).resolve()


class RecorderTests(unittest.TestCase):
    def test_exception_propagation_stops_at_handler(self):
        def fail():
            raise LookupError("sample")

        def relay():
            try:
                fail()
            finally:
                pass

        def recover():
            try:
                relay()
            except LookupError:
                return None

        previous = sys.gettrace()
        with Recorder(SCRIPT) as trace:
            recover()
        self.assertIs(sys.gettrace(), previous)
        self.assertEqual([(c.name, c.exception) for c in trace.calls], [
            ("recover", None), ("relay", "LookupError"), ("fail", "LookupError"),
        ])

    def test_self_time_and_branch_connectors(self):
        def leaf():
            return None

        def branch():
            leaf()
            leaf()

        def root():
            branch()
            leaf()

        with Recorder(SCRIPT) as trace:
            root()
            leaf()
        first, inner, a, b, c, last = trace.calls
        self.assertAlmostEqual(first.duration_ms, sum(x.self_ms for x in trace.calls[:-1]))
        self.assertAlmostEqual(inner.duration_ms, inner.self_ms + a.duration_ms + b.duration_ms)
        self.assertEqual(last.duration_ms, last.self_ms)
        with redirect_stderr(io.StringIO()) as stream:
            _tree(trace.calls)
        self.assertEqual([s.split("(")[0] for s in stream.getvalue().splitlines()], [
            "root", "├── branch", "│   ├── leaf", "│   └── leaf", "└── leaf", "leaf",
        ])

    def test_root_omits_recorder_and_limits_do_not_change_results(self):
        def total(n):
            return n + total(n - 1) if n else 0

        with Recorder(SCRIPT, root=SCRIPT.parent.parent, max_depth=2) as trace:
            value = total(4)
        self.assertEqual(value, 10)
        self.assertEqual([(c.name, c.depth) for c in trace.calls], [("total", 0), ("total", 1)])
        self.assertFalse(trace.truncated)

    def test_coroutine_suspension_does_not_nest_unrelated_calls(self):
        class Pause:
            def __await__(self):
                yield

        async def work():
            await Pause()

        def unrelated():
            pass

        task = work()
        with Recorder(SCRIPT) as trace:
            task.send(None)
            unrelated()
            try:
                task.send(None)
            except StopIteration:
                pass
        self.assertEqual([c.name for c in trace.calls if not c.depth],
                         ["work", "unrelated", "work"])
        self.assertFalse(any(c.exception for c in trace.calls))
