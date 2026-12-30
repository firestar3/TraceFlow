import gc
import io
import sys
import unittest
import weakref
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

    def test_immediate_coroutine_does_not_reserve_a_yield_hook(self):
        async def immediate():
            return 42

        with Recorder(SCRIPT) as trace:
            task = immediate()
            with self.assertRaises(StopIteration) as done:
                task.send(None)
            self.assertIsNone(trace._tool)
        self.assertEqual(done.exception.value, 42)
        self.assertEqual([c.name for c in trace.calls], ["immediate"])
        self.assertFalse(trace.interrupted)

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

    def test_replacement_hook_survives_nested_recorders_and_an_exception(self):
        def replacement(frame, event, arg):
            return None

        def replace():
            sys.settrace(replacement)
            raise KeyboardInterrupt

        previous = sys.gettrace()
        try:
            with self.assertRaises(KeyboardInterrupt), Recorder(SCRIPT) as outer, Recorder(SCRIPT) as inner:
                replace()
            self.assertIs(sys.gettrace(), replacement)
            self.assertTrue(outer.interrupted)
            self.assertTrue(inner.interrupted)
        finally:
            sys.settrace(previous)

    def test_saved_trace_hook_cannot_reopen_a_finished_recording(self):
        def values():
            yield 1

        def observer(frame, event, arg):
            return None

        previous = sys.gettrace()
        try:
            with Recorder(SCRIPT) as trace:
                saved = sys.gettrace()
                sys.settrace(observer)
            self.assertIs(sys.gettrace(), observer)
            saved(sys._getframe(), "call", None)
            self.assertIs(sys.gettrace(), observer)
            sys.settrace(saved)
            self.assertEqual(list(values()), [1])
            self.assertIsNone(sys.gettrace())
            self.assertFalse(trace.calls)
            self.assertIsNone(trace._tool)
            self.assertTrue(trace.interrupted)
        finally:
            sys.settrace(previous)

    def test_out_of_order_exit_preserves_the_hook_before_both_recordings(self):
        def observer(frame, event, arg):
            return None

        previous = sys.gettrace()
        try:
            sys.settrace(observer)
            first = Recorder(SCRIPT)
            first.__enter__()
            with Recorder(SCRIPT) as second:
                hook = sys.gettrace()
                first.__exit__(None, None, None)
                self.assertIs(sys.gettrace(), hook)
            self.assertIs(sys.gettrace(), observer)
            self.assertTrue(first.interrupted)
            self.assertFalse(second.interrupted)
        finally:
            sys.settrace(previous)

    def test_suspended_generator_releases_an_interrupted_recorder(self):
        def debugger(frame, event, arg):
            return None

        def stream():
            sys.settrace(None)
            yield 1
            yield 2

        previous = sys.gettrace()
        task = stream()
        try:
            sys.settrace(debugger)
            with Recorder(SCRIPT, timeline=True) as trace:
                self.assertEqual(next(task), 1)
            self.assertIsNone(sys.gettrace())
            self.assertTrue(trace.interrupted)
            self.assertEqual([entry[0] for entry in trace.timeline], ["O", "C"])
            self.assertIsNone(task.gi_frame.f_trace)
            self.assertTrue(task.gi_frame.f_trace_lines)
            ref = weakref.ref(trace)
            del trace
            gc.collect()
            self.assertIsNone(ref())
            self.assertEqual(next(task), 2)
        finally:
            sys.settrace(previous)
            task.close()

    def test_interrupted_recorder_leaves_a_new_frame_hook_alone(self):
        def debugger(frame, event, arg):
            return None

        def stream():
            sys.settrace(None)
            yield 1

        previous = sys.gettrace()
        task = stream()
        try:
            with Recorder(SCRIPT):
                next(task)
                task.gi_frame.f_trace = debugger
                task.gi_frame.f_trace_lines = False
            self.assertIs(task.gi_frame.f_trace, debugger)
            self.assertFalse(task.gi_frame.f_trace_lines)
        finally:
            task.close()
            sys.settrace(previous)

    def test_replacement_sees_lines_when_a_generator_resumes_before_exit(self):
        def values():
            sys.settrace(None)
            yield 1
            yield 2

        def observer(frame, event, arg):
            if frame.f_code is values.__code__:
                if event == "line":
                    lines.append(frame.f_lineno)
                return observer

        previous = sys.gettrace()
        for busy in (False, True) if hasattr(sys, "monitoring") else (False,):
            with self.subTest(busy=busy):
                slots = []
                lines = []
                stream = values()
                try:
                    if busy:
                        for slot in (3, 4):
                            if sys.monitoring.get_tool(slot) is None:
                                sys.monitoring.use_tool_id(slot, "peer")
                                slots.append(slot)
                    with Recorder(SCRIPT) as trace:
                        self.assertEqual(next(stream), 1)
                        sys.settrace(observer)
                        self.assertEqual(next(stream), 2)
                    self.assertIs(sys.gettrace(), observer)
                    self.assertTrue(trace.interrupted)
                    self.assertEqual(lines, [values.__code__.co_firstlineno + 3])
                    for slot in slots:
                        self.assertEqual(sys.monitoring.get_tool(slot), "peer")
                finally:
                    sys.settrace(previous)
                    stream.close()
                    for slot in slots:
                        sys.monitoring.free_tool_id(slot)

    @unittest.skipUnless(hasattr(sys, "monitoring"), "requires local monitoring")
    def test_instruction_peer_and_replacement_observer_after_throw(self):
        api = sys.monitoring
        if api.get_tool(5) is not None or all(api.get_tool(i) is not None for i in (3, 4)):
            self.skipTest("requires a free peer slot and a free recorder slot")

        def sibling():
            yield 0

        def values():
            try:
                yield 1
            except ValueError:
                sys.settrace(None)
                yield 2
                yield 3

        offsets, lines = [], []

        def once(code, offset):
            offsets.append(offset)
            return api.DISABLE

        def observer(frame, event, arg):
            if frame.f_code is values.__code__:
                if event == "line":
                    lines.append(frame.f_lineno)
                return observer

        event = api.events.INSTRUCTION
        api.use_tool_id(5, "peer")
        self.addCleanup(api.free_tool_id, 5)
        api.register_callback(5, event, once)
        self.addCleanup(api.register_callback, 5, event, None)
        api.set_local_events(5, values.__code__, event)
        self.addCleanup(api.set_local_events, 5, values.__code__, 0)
        previous = sys.gettrace()
        stream = values()
        try:
            with Recorder(SCRIPT):
                self.assertEqual(list(sibling()), [0])
                self.assertEqual(next(stream), 1)
                self.assertTrue(offsets)
                self.assertEqual(stream.throw(ValueError()), 2)
                sys.settrace(observer)
                self.assertEqual(next(stream), 3)
            self.assertEqual(lines, [values.__code__.co_firstlineno + 6])
            self.assertIs(sys.gettrace(), observer)
            self.assertEqual(api.get_local_events(5, values.__code__), event)
        finally:
            sys.settrace(previous)
            stream.close()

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
