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
                return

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
        self.assertEqual(c.duration_ms, c.self_ms)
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

    def test_generator_returns_line_events_to_debugger_after_yield(self):
        def values():
            yield 1
            n = 2
            yield n

        events = []

        def debugger(frame, event, arg):
            if frame.f_code is values.__code__:
                events.append(event)
            return debugger

        previous = sys.gettrace()
        it = values()
        try:
            sys.settrace(debugger)
            with Recorder(SCRIPT):
                self.assertEqual(next(it), 1)
            self.assertIs(sys.gettrace(), debugger)
            self.assertEqual(next(it), 2)
            self.assertIn("line", events)
        finally:
            sys.settrace(previous)
            it.close()

    def test_exception_logging_does_not_call_exception_metaclass(self):
        class Meta(type):
            def __getattribute__(cls, name):
                if name == "__name__":
                    raise RuntimeError("observer accessed exception name")
                return super().__getattribute__(name)

        class Expected(Exception, metaclass=Meta):
            pass

        def fail():
            raise Expected

        with Recorder(SCRIPT) as trace:
            try:
                fail()
            except Expected:
                pass
        self.assertEqual(trace.calls[0].exception, "Expected")

    def test_generator_throw_distinguishes_escaped_and_handled_exceptions(self):
        def escape():
            yield None

        def handle():
            while True:
                try:
                    yield None
                except ValueError:
                    pass

        first, second = escape(), handle()
        next(first)
        next(second)
        with Recorder(SCRIPT) as trace:
            with self.assertRaises(ValueError):
                first.throw(ValueError())
            self.assertIsNone(second.throw(ValueError()))
        second.close()
        self.assertEqual([(c.name, c.exception) for c in trace.calls],
                         [("escape", "ValueError"), ("handle", None)])

    def test_limit_waits_for_open_calls_then_releases_the_hook(self):
        def child():
            return 5

        def parent():
            return child() + child()

        previous = sys.gettrace()
        with Recorder(SCRIPT, max_calls=2, timeline=True) as trace:
            self.assertEqual(parent(), 10)
            if previous is None:
                self.assertIsNone(sys.gettrace())
            self.assertEqual(parent(), 10)
        self.assertIs(sys.gettrace(), previous)
        self.assertTrue(trace.truncated)
        self.assertFalse(trace.interrupted)
        self.assertEqual([e[0] for e in trace.timeline], list("OOCC"))
        self.assertEqual([c.name for c in trace.calls], ["parent", "child"])
        self.assertGreaterEqual(trace.calls[0].duration_ms, trace.calls[1].duration_ms)
