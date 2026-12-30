"""Check Why against monitoring tools that start after a test has begun."""

import sys
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import CodeType, FunctionType, ModuleType
from unittest.mock import patch

from traceflow._why.model import Sources
from traceflow._why.model import Test as RecordedTest
from traceflow._why.monitor import Monitor
from traceflow._why.state import State

BASE = RATE = cfg = None


@unittest.skipUnless(hasattr(sys, "monitoring"), "requires local monitoring")
class CoverageStartTests(unittest.TestCase):
    def setUp(self):
        self.shop = ModuleType("rates.shop")
        self.east = ModuleType("rates.east")
        self.west = ModuleType("rates.west")
        self.shop.cfg = self.east
        self.shop.RATE = self.east.RATE = self.west.RATE = 0
        modules = {m.__name__: m for m in (self.shop, self.east, self.west)}
        registry = patch.dict(sys.modules, modules)
        registry.start()
        self.addCleanup(registry.stop)

    def bind(self, function):
        # One-shot coverage remembers visited sites on the code object itself.
        reader = FunctionType(function.__code__.replace(), vars(self.shop))
        setattr(self.shop, function.__name__, reader)
        return reader

    def start(self, *changed):
        state = State(Sources(Path(__file__).parent), ["rates"])
        self.monitor = Monitor(state)
        self.monitor.install()
        self.addCleanup(self.monitor.close)
        if self.monitor.tool is None:
            self.skipTest("monitoring slots busy")
        for value, module in enumerate(changed, 1):
            module.RATE = value
        state.advance(RecordedTest("test_seed", {"order": 1}), {})
        self.monitor.begin()

    @contextmanager
    def listener(self, *functions, on_line=None, returns=False):
        api = sys.monitoring
        slot = next((i for i in (2, 1, 5) if api.get_tool(i) is None), None)
        if slot is None:
            self.skipTest("no free slot for a line collector")
        seen = []

        def cover(code, line):
            seen.append(line)
            if on_line:
                on_line(line)
            return api.DISABLE

        api.use_tool_id(slot, "one-shot coverage")
        event = api.events.LINE
        try:
            api.register_callback(slot, event, cover)
            mask = event | api.events.PY_RETURN if returns else event
            for function in functions:
                api.set_local_events(slot, function.__code__, mask)
            yield seen
        finally:
            for function in functions:
                api.set_local_events(slot, function.__code__, 0)
            api.register_callback(slot, event, None)
            api.free_tool_id(slot)

    def check_price_branches(self, quote, prices):
        prices.BASE = 0
        reader = self.bind(quote)
        first = ("global", prices.__name__ + ".BASE")
        second = ("global", prices.__name__ + ".RATE")
        with self.listener(reader):
            self.start(prices)
            self.monitor.active = False
            prices.BASE = 7
            self.monitor.state.advance(RecordedTest("test_prices", {"order": 2}), {})
            self.monitor.begin()
            for _ in range(32):
                self.assertEqual(reader(False), 7)
            self.assertEqual(set(self.monitor.reads), {first})

            self.monitor.active = False
            self.monitor.begin()
            with self.listener(reader):
                self.assertEqual(reader(False), 7)
                self.assertEqual(set(self.monitor.reads), {first})
                self.assertEqual(reader(True), 1)
                self.assertEqual(set(self.monitor.reads), {first, second})
                self.monitor.active = False
                self.monitor.begin()
                self.assertEqual(reader(True), 1)
                self.assertEqual(set(self.monitor.reads), {second})

    def test_hot_global_return_rearms_before_a_second_collector(self):
        def quote(alternate):
            return RATE if alternate else BASE

        self.check_price_branches(quote, self.shop)

    def test_hot_attribute_return_rearms_before_a_second_collector(self):
        def quote(alternate):
            return cfg.RATE if alternate else cfg.BASE

        self.check_price_branches(quote, self.east)

    def test_coverage_between_tests_reopens_a_quiet_attribute_reader(self):
        def quote():
            return cfg.RATE

        reader = self.bind(quote)
        self.start(self.east)
        key = ("global", "rates.east.RATE")
        for _ in range(8):
            self.assertEqual(reader(), 1)
        self.assertIn(key, self.monitor.reads)
        self.monitor.active = False
        with self.listener(reader):
            self.monitor.begin()
            self.assertEqual(reader(), 1)
            self.assertIn(key, self.monitor.reads)

    def test_hidden_attribute_cannot_credit_a_module_rebound_by_getattr(self):
        self.check_rebound_attribute(self.west, 99)

    def test_lookup_can_restore_the_original_module_and_return_the_same_value(self):
        self.check_rebound_attribute(self.east, 1)

    def check_rebound_attribute(self, target, result):
        def quote():
            return cfg.RATE

        def replace(name):
            if name != "RATE":
                raise AttributeError(name)
            self.shop.cfg = target
            return result

        other = ModuleType("other")
        other.__getattr__ = replace
        readers = self.bind(quote), self.bind(lambda: cfg.RATE)
        self.start(target)
        key = ("global", target.__name__ + ".RATE")
        for reader in readers:
            self.monitor.active = False
            self.monitor.begin()
            self.shop.cfg = other
            with self.listener(reader), self.listener(reader):
                self.assertEqual(reader(), result)
                self.assertNotIn(key, self.monitor.reads)
                self.assertEqual(reader(), 1)
                self.assertIn(key, self.monitor.reads)

    def test_two_late_listeners_follow_the_module_selected_before_the_call(self):
        def quote():
            return cfg.RATE

        reader = self.bind(quote)
        self.start(self.west)
        self.shop.cfg = self.west
        with self.listener(reader), self.listener(reader):
            self.assertEqual(reader(), 1)
        read = self.monitor.reads["global", "rates.west.RATE"]
        self.assertEqual(read["site"]["line"], quote.__code__.co_firstlineno + 1)

    def test_hidden_inline_receiver_is_reported_only_for_the_affected_test(self):
        reader = self.bind(lambda: cfg.RATE)
        key = ("global", "rates.east.RATE")
        self.start(self.east)
        with self.listener(reader), self.listener(reader):
            self.assertEqual(reader(), 1)
        expected = set() if key in self.monitor.reads else {"attribute receiver not confirmed"}
        self.assertEqual(self.monitor.capture_limits(), expected)

        self.monitor.active = False
        self.monitor.begin()
        self.assertFalse(self.monitor.capture_limits())
        self.assertEqual(reader(), 1)
        self.assertIn(key, self.monitor.reads)

    def test_distinct_global_returns_preserve_existing_coverage(self):
        def quote(select):
            if select is None:
                return None
            if select:
                return RATE
            return BASE

        def collect(reader):
            with self.listener(reader, returns=True) as first:
                self.assertIsNone(reader(None))
                with self.listener(reader) as second:
                    self.assertEqual(reader(True), 1)
                    self.assertEqual(reader(False), 7)
            return first, second

        self.shop.BASE = 7
        control = FunctionType(quote.__code__.replace(), vars(self.shop))
        reader = self.bind(quote)
        self.start(self.shop)
        expected = collect(control)
        self.assertFalse(self.monitor.reads)
        self.assertEqual(collect(reader), expected)
        self.assertIn(("global", "rates.shop.RATE"), self.monitor.reads)

    def test_second_listener_tracks_only_the_taken_path_after_yield(self):
        def quote(enabled):
            yield 0
            if enabled:
                yield RATE

        quote = self.bind(quote)
        with self.listener(quote):
            self.start(self.shop)
            self.assertEqual(list(quote(False)), [0])
            result = quote(True)
            self.addCleanup(result.close)
            self.assertEqual(next(result), 0)
            self.assertFalse(self.monitor.reads)
            with self.listener(quote) as later:
                self.assertEqual(next(result), 1)
                self.assertIn(quote.__code__.co_firstlineno + 3, later)
        self.assertEqual(self.monitor.reads["global", "rates.shop.RATE"]["site"]["line"],
                         quote.__code__.co_firstlineno + 3)

    def test_nested_resumes_of_shared_code_preserve_both_reads(self):
        def stream(callback):
            yield 0
            callback()
            yield cfg.RATE

        stream = self.bind(stream)
        other = FunctionType(stream.__code__, {"cfg": self.west})
        with self.listener(stream), ExitStack() as stack:
            self.start(self.east, self.west)
            right = other(lambda: None)

            def resume_other():
                stack.enter_context(self.listener(stream))
                self.assertEqual(next(right), 2)

            left = stream(resume_other)
            self.addCleanup(left.close)
            self.addCleanup(right.close)
            self.assertEqual((next(left), next(right)), (0, 0))
            self.assertFalse(self.monitor.reads)
            self.assertEqual(next(left), 1)
        self.assertEqual(set(self.monitor.reads), {
            ("global", "rates.east.RATE"),
            ("global", "rates.west.RATE"),
        })

    def test_collector_starts_inside_the_expression_before_a_read(self):
        def quote(enabled, start):
            return start() + RATE if enabled else 0

        quote = self.bind(quote)
        self.start(self.shop)
        self.assertEqual(quote(False, None), 0)
        self.assertFalse(self.monitor.reads)
        with ExitStack() as stack:
            def start():
                stack.enter_context(self.listener(quote))
                return 3

            self.assertEqual(quote(True, start), 4)
        self.assertEqual(self.monitor.reads["global", "rates.shop.RATE"]["site"]["line"],
                         quote.__code__.co_firstlineno + 1)

    def test_two_late_collectors_receive_the_same_lines_as_without_why(self):
        def quote(enabled):
            if enabled:
                return RATE
            return 0

        def collect(reader):
            self.assertEqual(reader(False), 0)
            with self.listener(reader) as first:
                self.assertEqual(reader(True), 1)
                with self.listener(reader) as second:
                    self.assertEqual(reader(True), 1)
                    self.assertEqual(reader(False), 0)
            return first, second

        control = FunctionType(quote.__code__.replace(), vars(self.shop))
        quote = self.bind(quote)
        self.start(self.shop)
        expected = collect(control)
        self.assertFalse(self.monitor.reads)
        self.assertTrue(all(expected))
        self.assertEqual(collect(quote), expected)
        self.assertEqual(self.monitor.reads["global", "rates.shop.RATE"]["site"]["line"],
                         quote.__code__.co_firstlineno + 2)

    def test_first_read_before_a_branch_beats_a_later_use_at_the_join(self):
        def quote(enabled):
            return (
                (1 if enabled else 2)
                + RATE
                if RATE
                else 0
            )

        quote = self.bind(quote)
        with self.listener(quote):
            self.start(self.shop)
            self.assertEqual(quote(False), 3)
            with self.listener(quote):
                for enabled in (True, False):
                    self.monitor.active = False
                    self.monitor.begin()
                    self.assertEqual(quote(enabled), 2 if enabled else 3)
                    read = self.monitor.reads["global", "rates.shop.RATE"]
                    self.assertEqual(read["site"]["line"], quote.__code__.co_firstlineno + 4)

    def test_loop_exit_does_not_count_an_unexecuted_read(self):
        def quote(items):
            total = 0
            for item in items:
                if item:
                    total += RATE
            return total

        quote = self.bind(quote)
        with self.listener(quote):
            self.start(self.shop)
            self.assertEqual(quote([]), 0)
            with self.listener(quote):
                self.assertEqual(quote([False]), 0)
                self.assertFalse(self.monitor.reads)
                self.assertEqual(quote([False, True]), 1)
                self.assertIn(("global", "rates.shop.RATE"), self.monitor.reads)

    def test_skipped_call_after_an_interruption_cannot_confirm_a_read(self):
        def quote(enabled, check):
            return enabled and (check(), RATE)

        def interrupt():
            raise LookupError

        quote = self.bind(quote)
        self.start(self.shop)
        for _ in range(5):
            self.assertIs(quote(False, interrupt), False)
        with self.assertRaises(LookupError):
            quote(True, interrupt)
        self.assertFalse(self.monitor.reads)
        self.assertIs(quote(False, interrupt), False)
        self.assertFalse(self.monitor.reads)
        self.assertEqual(quote(True, lambda: None), (None, 1))
        self.assertEqual(self.monitor.reads["global", "rates.shop.RATE"]["site"]["line"],
                         quote.__code__.co_firstlineno + 1)

    def test_wide_bytecode_arguments_keep_the_module_receiver(self):
        # Force EXTENDED_ARG on both the global and attribute instructions.
        names = ", ".join(f"unused_{i}" for i in range(260))
        source = (
            "def quote(verbose):\n"
            f"    if verbose: return ({names})\n"
            "    return (cfg\n"
            "            .RATE)\n"
            "def update(verbose):\n"
            f"    if verbose: return ({names})\n"
            "    cfg.RATE = 3\n"
        )
        for code in compile(source, __file__, "exec").co_consts:
            if isinstance(code, CodeType):
                setattr(self.shop, code.co_name, FunctionType(code, vars(self.shop)))
        with self.listener(self.shop.quote, self.shop.update):
            self.start(self.east)
            self.assertEqual(self.shop.quote(False), 1)
            self.shop.update(False)
        key = "global", "rates.east.RATE"
        self.assertEqual(self.monitor.reads[key]["site"]["line"], 4)
        self.assertEqual(self.monitor.writes[key]["site"]["line"], 7)

    def test_trace_hook_attaches_while_coroutine_is_suspended(self):
        if sys.gettrace() is not None:
            self.skipTest("requires an unused trace hook")

        class Wait:
            def __await__(self):
                yield

        async def quote(wait, enabled):
            await wait
            return enabled and RATE

        def trace(frame, event, arg):
            return trace

        quote = self.bind(quote)
        self.start(self.shop)
        result = quote(Wait(), True)
        self.addCleanup(result.close)
        self.assertIsNone(result.send(None))
        self.assertFalse(self.monitor.reads)
        sys.settrace(trace)
        try:
            with self.assertRaises(StopIteration) as done:
                result.send(None)
            self.assertEqual(done.exception.value, 1)
            self.assertIs(sys.gettrace(), trace)
        finally:
            sys.settrace(None)
        self.assertEqual(self.monitor.reads["global", "rates.shop.RATE"]["site"]["line"],
                         quote.__code__.co_firstlineno + 2)

    def test_shared_code_keeps_both_module_reads_when_coverage_changes(self):
        def quote():
            return (
                cfg
                .RATE
                + 5
            )

        quote = self.bind(quote)
        other = FunctionType(quote.__code__, {"cfg": self.west})
        with self.listener(quote):
            self.start(self.east, self.west)
            self.assertEqual(quote(), 6)
            east = "global", "rates.east.RATE"
            west = "global", "rates.west.RATE"
            self.assertEqual(set(self.monitor.reads), {east})
            with self.listener(quote):
                self.assertEqual(other(), 7)
                self.assertEqual(set(self.monitor.reads), {east, west})
                for read in self.monitor.reads.values():
                    self.assertEqual(read["site"]["line"], quote.__code__.co_firstlineno + 3)

    def test_reindex_checks_how_the_same_function_is_bound(self):
        def quote(cls):
            return RATE + cls.RATE

        quote = self.bind(quote)
        policy = type("Policy", (), {"__module__": self.shop.__name__, "RATE": 0})
        self.shop.Policy = policy
        bound, unbound = classmethod(quote), staticmethod(quote)
        policy.quote = bound
        self.start(self.shop, policy)
        for method in (bound, unbound, bound):
            self.monitor.active = False
            policy.quote = method
            self.monitor.state.advance(RecordedTest("reset", {}), {})
            self.monitor.begin()
            args = () if method is bound else (policy,)
            self.assertEqual(policy.quote(*args), 3)
            self.assertIn(("global", "rates.shop.RATE"), self.monitor.reads)
            self.assertEqual(("class", "rates.shop.Policy.RATE") in self.monitor.reads, method is bound)

    def test_index_does_not_compare_attribute_names_with_unrelated_module_keys(self):
        calls = []

        class Key:
            def __hash__(self):
                return hash("RATE")

            def __eq__(self, other):
                calls.append(other)
                return False

        def quote():
            return cfg.RATE

        del self.shop.RATE
        vars(self.shop)[Key()] = None
        quote = self.bind(quote)
        calls.clear()
        self.start(self.east)
        self.assertEqual(quote(), 1)
        self.assertIn(("global", "rates.east.RATE"), self.monitor.reads)
        self.assertFalse(calls)

    def test_listener_rebinding_a_loaded_receiver_cannot_blame_its_replacement(self):
        def quote():
            return (
                cfg
                .RATE
            )

        def switch(line):
            if line == quote.__code__.co_firstlineno + 3:
                self.shop.cfg = self.west

        quote = self.bind(quote)
        with self.listener(quote, on_line=switch):
            self.start(self.east, self.west)
            self.assertEqual(quote(), 1)
            self.assertIs(self.shop.cfg, self.west)
            self.assertNotIn(("global", "rates.west.RATE"), self.monitor.reads)
            self.assertEqual(quote(), 2)
            self.assertIn(("global", "rates.west.RATE"), self.monitor.reads)

    def test_return_cannot_replace_a_nested_write_with_an_earlier_assignment(self):
        def later():
            global RATE
            RATE = 3

        def first(update):
            global RATE
            RATE = 2
            update()

        first, later = self.bind(first), self.bind(later)
        with self.listener(first):
            self.start(self.shop)
            first(later)
        self.assertEqual(self.shop.RATE, 3)
        self.assertEqual(self.monitor.writes["global", "rates.shop.RATE"]["site"]["line"],
                         later.__code__.co_firstlineno + 2)

    def test_overloaded_operation_cannot_redirect_an_earlier_read(self):
        def quote(amount):
            return amount + cfg.RATE

        class Amount:
            def __add__(inner, value):
                self.shop.cfg = self.west
                return value

        quote = self.bind(quote)
        self.start(self.east, self.west)
        with self.listener(quote), self.listener(quote):
            self.assertEqual(quote(Amount()), 1)
        self.assertIs(self.shop.cfg, self.west)
        self.assertNotIn(("global", "rates.west.RATE"), self.monitor.reads)

    def test_implicit_call_observes_the_earlier_write_in_execution_order(self):
        def update(start, amount):
            start()
            cfg.RATE = 3
            return amount + 1

        def adjust():
            rate = cfg.RATE
            cfg.RATE = 4
            return rate

        class Amount:
            def __add__(self, other):
                return adjust()

        update, adjust = self.bind(update), self.bind(adjust)
        with self.listener(update), ExitStack() as stack:
            self.start(self.east)
            self.assertEqual(update(lambda: stack.enter_context(self.listener(update)), Amount()), 3)
        self.assertEqual(self.east.RATE, 4)
        self.assertFalse(self.monitor.reads)
        self.assertEqual(self.monitor.writes["global", "rates.east.RATE"]["site"]["line"],
                         adjust.__code__.co_firstlineno + 2)

    def test_reentrant_writer_keeps_the_outer_assignment_before_an_operator(self):
        def update(callback, amount):
            global RATE, started
            started = True
            callback()
            RATE = 3
            return amount + 1

        def adjust():
            global RATE
            result = RATE
            RATE = 4
            return result

        class Amount:
            def __add__(self, other):
                return adjust()

        update, adjust = self.bind(update), self.bind(adjust)
        self.west.update = FunctionType(update.__code__, vars(self.west))
        with self.listener(update), ExitStack() as stack:
            self.start(self.shop, self.west)

            def nested():
                self.west.update(lambda: None, 0)
                stack.enter_context(self.listener(update))

            self.assertEqual(update(nested, Amount()), 3)
        self.assertEqual((self.shop.RATE, self.west.RATE), (4, 3))
        self.assertFalse(self.monitor.reads)
        self.assertEqual(self.monitor.writes["global", "rates.shop.RATE"]["site"]["line"],
                         adjust.__code__.co_firstlineno + 3)

    def test_first_load_counts_even_if_the_next_global_is_missing(self):
        def quote():
            return RATE, cfg

        quote = self.bind(quote)
        del self.shop.cfg
        self.start(self.shop)
        with self.assertRaises(NameError):
            quote()
        self.assertEqual(self.monitor.reads["global", "rates.shop.RATE"]["site"]["line"],
                         quote.__code__.co_firstlineno + 1)

    def test_late_trace_hook_keeps_finally_write_and_original_exception(self):
        if sys.gettrace() is not None:
            self.skipTest("requires an unused trace hook")

        def update(start, divisor):
            global RATE
            try:
                start()
                return 12 // divisor
            finally:
                RATE = (
                    10
                )

        def trace(frame, event, arg):
            return trace

        update = self.bind(update)
        self.start(self.shop)
        self.assertEqual(update(lambda: None, 2), 6)
        self.monitor.active = False
        self.shop.RATE = 1
        self.monitor.begin()
        try:
            with self.assertRaises(ZeroDivisionError):
                update(lambda: sys.settrace(trace), 0)
            self.assertIs(sys.gettrace(), trace)
        finally:
            sys.settrace(None)
        self.assertEqual(self.shop.RATE, 10)
        self.assertFalse(self.monitor.reads)
        self.assertEqual(self.monitor.writes["global", "rates.shop.RATE"]["site"]["line"],
                         update.__code__.co_firstlineno + 6)

    def test_second_collector_inside_a_helper_preserves_the_finally_write(self):
        def update(start, divisor):
            try:
                start()
                return 12 // divisor
            finally:
                cfg.RATE = 7

        update = self.bind(update)
        with self.listener(update), ExitStack() as stack:
            self.start(self.east)

            def start():
                stack.enter_context(self.listener(update))

            with self.assertRaises(ZeroDivisionError):
                update(start, 0)
            self.assertFalse(sys.monitoring.get_local_events(self.monitor.tool, start.__code__))
        self.assertEqual(self.east.RATE, 7)
        self.assertEqual(self.monitor.writes["global", "rates.east.RATE"]["site"]["line"],
                         update.__code__.co_firstlineno + 5)

    def test_second_collector_and_immediate_exception_keep_cleanup_and_peer_events(self):
        def update(callback):
            global RATE
            try:
                callback()
            finally:
                RATE = 7

        def collect(writer):
            with self.listener(writer) as first, ExitStack() as stack:
                second = None

                def attach():
                    return stack.enter_context(self.listener(writer))

                def interrupt():
                    nonlocal second
                    second = attach()
                    raise LookupError("interrupted")

                with self.assertRaisesRegex(LookupError, "interrupted"):
                    writer(interrupt)
                return first, second, interrupt, attach

        control = FunctionType(update.__code__.replace(), vars(self.shop))
        expected = collect(control)[:2]
        writer = self.bind(update)
        self.start(self.shop)
        first, second, interrupt, attach = collect(writer)
        self.assertEqual((first, second), expected)
        self.assertTrue(second)
        self.assertEqual(self.shop.RATE, 7)
        self.assertEqual(self.monitor.writes["global", "rates.shop.RATE"]["site"]["line"],
                         writer.__code__.co_firstlineno + 5)
        for helper in interrupt, attach:
            self.assertFalse(sys.monitoring.get_local_events(self.monitor.tool, helper.__code__))

    def test_nested_finally_blocks_both_keep_their_reads_and_writes(self):
        def inner(start):
            try:
                start()
                raise LookupError("interrupted")
            finally:
                cfg.total = cfg.RATE

        def outer(run, start):
            global total
            try:
                return run(start)
            finally:
                total = RATE

        inner, outer = self.bind(inner), self.bind(outer)
        with self.listener(inner, outer), ExitStack() as stack:
            self.start(self.shop, self.east)

            def start():
                stack.enter_context(self.listener(inner, outer))

            with self.assertRaisesRegex(LookupError, "interrupted"):
                outer(inner, start)
            self.assertEqual((self.shop.total, self.east.total), (1, 2))
            for module, func, line in ((self.shop, outer, 5), (self.east, inner, 5)):
                for events, name in ((self.monitor.reads, "RATE"), (self.monitor.writes, "total")):
                    event = events["global", module.__name__ + "." + name]
                    self.assertEqual(event["site"]["line"], func.__code__.co_firstlineno + line)
            self.assertFalse(self.monitor.pending_calls)

    def test_callback_raising_inside_a_builtin_preserves_the_finally_site(self):
        def update(compare):
            global RATE
            try:
                return sorted([3, 1], key=compare)
            finally:
                RATE = 7

        update = self.bind(update)
        with self.listener(update), ExitStack() as stack:
            self.start(self.shop)
            failure = LookupError("comparison failed")

            def compare(value):
                stack.enter_context(self.listener(update))
                raise failure

            with self.assertRaises(LookupError) as caught:
                update(compare)
            self.assertIs(caught.exception, failure)
            self.assertFalse(self.monitor.reads)
            self.assertEqual(self.shop.RATE, 7)
            self.assertEqual(self.monitor.writes["global", "rates.shop.RATE"]["site"]["line"],
                             update.__code__.co_firstlineno + 5)

    def test_warmed_arithmetic_helper_can_still_start_coverage(self):
        def add_one(value):
            return value + 1

        def update(add, value):
            global RATE
            try:
                return 1 // add(value)
            finally:
                RATE = 8

        def activate(line=None):
            stack.enter_context(self.listener(update))

        class Amount(int):
            def __add__(self, other):
                activate()
                return 0

        update = self.bind(update)
        with self.listener(update):
            self.start(self.shop)
            self.assertEqual(update(add_one, 0), 1)
            for value in (Amount(1), -1):
                with self.subTest(kind=type(value).__name__), ExitStack() as stack:
                    self.shop.RATE = 1
                    self.monitor.active = False
                    self.monitor.begin()
                    if type(value) is int:
                        stack.enter_context(self.listener(add_one, on_line=activate))
                    with self.assertRaises(ZeroDivisionError):
                        update(add_one, value)
                    self.assertEqual(self.shop.RATE, 8)
                    self.assertEqual(self.monitor.writes["global", "rates.shop.RATE"]["site"]["line"],
                                     update.__code__.co_firstlineno + 5)

    def test_same_helper_can_start_coverage_after_its_code_changes(self):
        def increment(value):
            return value + 1

        def replacement(value):
            cfg.start_coverage()
            return value

        def inputs():
            yield 1
            helper.__code__ = replacement.__code__
            yield 0

        def update(apply, values):
            global RATE
            total = 0
            try:
                for value in values:
                    total += 10 // apply(value)
                return total
            finally:
                RATE = 9

        update, helper = self.bind(update), self.bind(increment)
        with self.listener(update), ExitStack() as stack:
            def start_coverage():
                stack.enter_context(self.listener(update))

            self.east.start_coverage = start_coverage
            self.start(self.shop)
            with self.assertRaises(ZeroDivisionError):
                update(helper, inputs())
            self.assertEqual(self.shop.RATE, 9)
            site = self.monitor.writes["global", "rates.shop.RATE"]["site"]
            self.assertEqual(site["line"], update.__code__.co_firstlineno + 8)
            self.assertFalse(self.monitor.pending_calls)

    def test_warmed_skip_in_a_helper_still_confirms_the_callers_cleanup(self):
        def quote(start, enabled):
            start()
            if enabled:
                return RATE
            return 0

        def update(reader, start):
            try:
                return 1 // reader(start, False)
            finally:
                cfg.RATE = 7

        quote, update = self.bind(quote), self.bind(update)
        with self.listener(update), ExitStack() as stack:
            self.start(self.shop, self.east)
            self.assertEqual(quote(lambda: None, False), 0)

            def start():
                stack.enter_context(self.listener(update))

            with self.assertRaises(ZeroDivisionError):
                update(quote, start)
        self.assertFalse(self.monitor.reads)
        self.assertEqual(self.monitor.writes["global", "rates.east.RATE"]["site"]["line"],
                         update.__code__.co_firstlineno + 4)
        self.assertEqual(quote(lambda: None, True), 1)
        self.assertEqual(self.monitor.reads["global", "rates.shop.RATE"]["site"]["line"],
                         quote.__code__.co_firstlineno + 3)

    def test_helper_raising_after_trace_start_releases_return_event(self):
        if sys.gettrace() is not None:
            self.skipTest("requires an unused trace hook")

        def update(start):
            global RATE
            try:
                start()
            finally:
                RATE = 3

        def trace(frame, event, arg):
            return trace

        def start():
            sys.settrace(trace)
            raise LookupError("interrupted")

        update = self.bind(update)
        self.start(self.shop)
        try:
            with self.assertRaisesRegex(LookupError, "interrupted"):
                update(start)
            self.assertIs(sys.gettrace(), trace)
        finally:
            sys.settrace(None)
        self.assertFalse(sys.monitoring.get_local_events(self.monitor.tool, start.__code__))
        self.assertEqual(self.shop.RATE, 3)
        self.assertEqual(self.monitor.writes["global", "rates.shop.RATE"]["site"]["line"],
                         update.__code__.co_firstlineno + 5)

    def test_recursive_cleanup_still_records_the_following_tests(self):
        if sys.gettrace() is not None:
            self.skipTest("requires an unused trace hook")

        def update(recur, start, depth):
            global RATE
            try:
                if depth:
                    return recur(recur, start, depth - 1)
                start()
            finally:
                if depth:
                    RATE = depth
                else:
                    cfg.RATE = 5

        def trace(frame, event, arg):
            return trace

        def interrupt():
            sys.settrace(trace)
            raise LookupError

        update = self.bind(update)
        self.start(self.shop, self.east)
        for index in range(3):
            if index == 0:
                try:
                    with self.assertRaises(LookupError):
                        update(update, interrupt, 2)
                finally:
                    sys.settrace(None)
            else:
                self.monitor.active = False
                self.monitor.state.advance(RecordedTest(str(index), {}), self.monitor.writes)
                self.monitor.begin()
                update(update, lambda: None, 2)
            self.assertEqual(set(self.monitor.writes), {
                ("global", "rates.shop.RATE"),
                ("global", "rates.east.RATE"),
            })

    def test_first_read_survives_a_late_trace_hook_and_a_second_line_tool(self):
        if sys.gettrace() is not None:
            self.skipTest("requires an unused trace hook")

        def quote(enabled):
            return enabled and RATE

        quote = self.bind(quote)
        inline = self.bind(lambda enabled: enabled and RATE)
        self.start(self.shop)
        key = "global", "rates.shop.RATE"

        def trace(frame, event, arg):
            if frame.f_code in (quote.__code__, inline.__code__):
                return trace

        for reader in (quote, inline):
            with self.subTest(reader=reader.__name__):
                self.monitor.active = False
                self.monitor.begin()
                sys.settrace(trace)
                try:
                    with self.listener(reader):
                        self.assertFalse(reader(False))
                        self.assertNotIn(key, self.monitor.reads)
                        self.assertEqual(reader(True), 1)
                        self.assertIs(sys.gettrace(), trace)
                finally:
                    sys.settrace(None)
                self.assertIn(key, self.monitor.reads)
