"""Check Why against monitoring tools that start after a test has begun."""

import sys
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import CodeType, FunctionType, MethodType, ModuleType
from unittest.mock import patch

from traceflow._why.model import Sources
from traceflow._why.model import Test as RecordedTest
from traceflow._why.monitor import Monitor
from traceflow._why.state import State

BASE = RATE = SAVED = cfg = ready = None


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
    def listener(self, *functions, on_line=None, extra_events=0, on_start=False):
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

        def start(code, offset):
            api.set_local_events(slot, code, mask | api.events.PY_START)
            return api.DISABLE

        api.use_tool_id(slot, "one-shot coverage")
        event = api.events.LINE
        try:
            api.register_callback(slot, event, cover)
            mask = event | extra_events
            if on_start:
                api.register_callback(slot, api.events.PY_START, start)
            for function in functions:
                api.set_local_events(slot, function.__code__, api.events.PY_START if on_start else mask)
            yield seen
        finally:
            for function in functions:
                api.set_local_events(slot, function.__code__, 0)
            api.register_callback(slot, event, None)
            if on_start:
                api.register_callback(slot, api.events.PY_START, None)
            api.free_tool_id(slot)

    @contextmanager
    def late_coverage(self, *functions):
        with ExitStack() as listeners:
            def start():
                listeners.enter_context(self.listener(*functions))
                listeners.enter_context(self.listener(*functions))

            yield start

    @contextmanager
    def builtin_listener(self, helper, event, activate):
        api = sys.monitoring
        if api.get_tool(0) is not None:
            self.skipTest("requires a listener that runs after Why")

        def callback(code, offset, function, first):
            activate()

        api.use_tool_id(0, "collect during helper exit")
        try:
            api.register_callback(0, event, callback)
            api.set_local_events(0, helper.__code__, api.events.CALL)
            yield
        finally:
            api.set_local_events(0, helper.__code__, 0)
            api.register_callback(0, event, None)
            api.free_tool_id(0)

    def check_assignment(self, function, offset, target="BASE"):
        line = function.__code__.co_firstlineno + offset
        self.assertEqual(self.monitor.reads["global", "rates.shop.RATE"]["site"]["line"], line)
        self.assertEqual(self.monitor.writes["global", "rates.shop." + target]["site"]["line"], line)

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

    def warm_guarded_return(self):
        def quote(express):
            if express:
                return RATE
            return 0

        reader = self.bind(quote)
        self.start(self.shop)
        self.assertEqual(reader(False), 0)
        self.assertFalse(self.monitor.reads)
        self.assertEqual(reader(True), 1)
        self.assertIn(("global", "rates.shop.RATE"), self.monitor.reads)
        self.monitor.active = False
        return reader

    def test_single_read_keeps_a_guarded_return_armed_until_it_repeats(self):
        reader = self.warm_guarded_return()
        code = reader.__code__
        api = sys.monitoring
        mask = api.get_local_events(self.monitor.tool, code)
        self.assertTrue(mask & api.events.PY_RETURN)
        self.monitor.begin()
        self.assertEqual(reader(False), 0)
        self.assertFalse(self.monitor.reads)
        for _ in range(8):
            self.assertEqual(reader(True), 1)
        self.assertIn(("global", "rates.shop.RATE"), self.monitor.reads)
        self.assertEqual(api.get_local_events(self.monitor.tool, code), 0)
        self.monitor.active = False
        self.monitor.begin()
        self.assertEqual(reader(True), 1)
        self.assertIn(("global", "rates.shop.RATE"), self.monitor.reads)

    def test_line_listener_between_tests_is_known_before_the_next_guarded_read(self):
        reader = self.warm_guarded_return()
        with self.listener(reader) as lines:
            self.monitor.begin()
            self.assertEqual(reader(False), 0)
            self.assertFalse(self.monitor.reads)
            self.assertEqual(reader(True), 1)
            site = self.monitor.reads["global", "rates.shop.RATE"]["site"]
            self.assertEqual(site["line"], reader.__code__.co_firstlineno + 2)
            self.assertEqual(lines.count(site["line"]), 1)
            self.assertFalse(self.monitor.capture_limits())

    def test_instruction_listener_between_tests_takes_priority_over_a_warm_read(self):
        reader = self.warm_guarded_return()
        api = sys.monitoring
        slot = next((i for i in (2, 1, 5) if api.get_tool(i) is None), None)
        if slot is None:
            self.skipTest("no free slot for another listener")
        seen = []
        event = api.events.INSTRUCTION
        api.use_tool_id(slot, "debugger")
        try:
            api.register_callback(slot, event, lambda code, offset: seen.append(offset))
            api.set_local_events(slot, reader.__code__, event)
            self.monitor.begin()
            self.assertEqual(reader(True), 1)
            self.assertTrue(seen)
            self.assertFalse(self.monitor.reads)
            self.assertIn("instruction events busy", self.monitor.capture_limits())
        finally:
            api.set_local_events(slot, reader.__code__, 0)
            api.register_callback(slot, event, None)
            api.free_tool_id(slot)
        self.monitor.active = False
        self.monitor.begin()
        self.assertEqual(reader(True), 1)
        self.assertIn(("global", "rates.shop.RATE"), self.monitor.reads)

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
            with self.listener(reader, extra_events=sys.monitoring.events.PY_RETURN) as first:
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

    def test_truth_test_cannot_replace_an_earlier_read_or_lose_a_later_write(self):
        def update(start, condition):
            global BASE
            start()
            BASE = RATE
            if condition:
                return BASE

        def override():
            global BASE
            BASE = 77
            return RATE

        class Condition:
            def __bool__(self):
                return bool(override())

        update, override = self.bind(update), self.bind(override)
        self.shop.BASE = 0
        self.start(self.shop)
        with self.late_coverage(update) as start:
            self.assertEqual(update(start, Condition()), 77)
        read = self.monitor.reads["global", "rates.shop.RATE"]
        write = self.monitor.writes["global", "rates.shop.BASE"]
        self.assertEqual(read["site"]["line"], update.__code__.co_firstlineno + 3)
        self.assertEqual(write["site"]["line"], override.__code__.co_firstlineno + 2)

    def test_formatting_a_value_cannot_claim_an_earlier_global_read(self):
        def quote(start, amount):
            start()
            rate = RATE
            return f"{rate}:{amount}"

        def price():
            return RATE

        class Amount:
            def __format__(self, spec):
                return str(price())

        quote, price = self.bind(quote), self.bind(price)
        with self.listener(quote), ExitStack() as listeners:
            self.start(self.shop)
            self.assertEqual(quote(lambda: listeners.enter_context(self.listener(quote)), Amount()), "1:1")
        read = self.monitor.reads["global", "rates.shop.RATE"]
        self.assertEqual(read["site"]["line"], quote.__code__.co_firstlineno + 2)

    def test_listener_start_in_finally_keeps_the_loaded_alias_and_original_error(self):
        def update(start, denominator):
            global BASE
            try:
                return 1 // denominator
            finally:
                start()
                BASE = cfg.RATE

        update = self.bind(update)
        self.shop.BASE = 0
        self.start(self.east, self.west)
        with self.late_coverage(update) as start:
            def switch():
                start()
                self.shop.cfg = self.west

            with self.assertRaises(ZeroDivisionError):
                update(switch, 0)
        self.assertEqual(self.shop.BASE, 2)
        self.assertEqual(set(self.monitor.reads), {("global", "rates.west.RATE")})
        self.assertEqual(self.monitor.writes["global", "rates.shop.BASE"]["site"]["line"],
                         update.__code__.co_firstlineno + 6)

    def check_coverage_on_builtin_outcome(self, event, item, error):
        def update(helper, value):
            global BASE
            try:
                return helper(value)
            finally:
                BASE = RATE

        def size(value):
            return 1 // len(value)

        api = sys.monitoring
        update, size = self.bind(update), self.bind(size)
        self.shop.BASE = 0
        self.start(self.shop)
        with self.late_coverage(update) as start, self.builtin_listener(size, event, start):
            with self.assertRaises(error):
                update(size, item)
            self.assertIn("late line coverage may hide source locations", self.monitor.capture_limits())
        self.assertEqual(self.shop.BASE, 1)
        self.check_assignment(update, 5)
        self.assertFalse(self.monitor.pending_calls)
        self.assertFalse(api.get_local_events(self.monitor.tool, size.__code__))
        self.assertFalse(api.get_events(self.monitor.tool))

    def test_coverage_on_last_builtin_return_before_an_exception(self):
        self.check_coverage_on_builtin_outcome(sys.monitoring.events.C_RETURN, (), ZeroDivisionError)

    def test_coverage_on_last_builtin_error_before_an_exception(self):
        self.check_coverage_on_builtin_outcome(sys.monitoring.events.C_RAISE, 0, TypeError)

    def test_finally_raising_a_replacement_error_keeps_its_write(self):
        def update(start, divisor, replacement):
            global BASE
            try:
                start()
                return 1 // divisor
            finally:
                BASE = RATE
                raise replacement

        update = self.bind(update)
        self.shop.BASE = 0
        self.start(self.shop)
        replacement = ValueError("cleanup")
        with self.late_coverage(update) as start, self.assertRaises(ValueError) as raised:
            update(start, 0, replacement)
        self.assertIs(raised.exception, replacement)
        self.assertIsInstance(replacement.__context__, ZeroDivisionError)
        self.assertEqual(self.shop.BASE, 1)
        self.check_assignment(update, 6)

    def test_assignment_that_triggers_a_finalizer_preserves_the_final_write(self):
        def update(start, make):
            global BASE
            BASE = make()
            start()
            BASE = RATE

        def overwrite():
            global BASE
            BASE = 77
            return RATE

        class Reset:
            def __del__(self):
                overwrite()

        update, overwrite = self.bind(update), self.bind(overwrite)
        self.shop.BASE = 0
        self.start(self.shop)
        with self.late_coverage(update) as start:
            update(start, Reset)
        self.assertEqual(self.shop.BASE, 77)
        read = self.monitor.reads["global", "rates.shop.RATE"]
        write = self.monitor.writes["global", "rates.shop.BASE"]
        self.assertEqual(read["site"]["line"], update.__code__.co_firstlineno + 4)
        self.assertEqual(write["site"]["line"], overwrite.__code__.co_firstlineno + 2)

    def test_interrupted_cleanup_cannot_leave_a_line_hook_in_the_next_test(self):
        def update(helper, value):
            global BASE
            try:
                return helper(value)
            finally:
                BASE = RATE

        def size(value):
            return len(value)

        api = sys.monitoring
        if api.get_tool(0) is not None or api.get_tool(5) is not None:
            self.skipTest("requires listeners on either side of Why")
        update, size = self.bind(update), self.bind(size)
        self.shop.BASE = 0
        self.start(self.shop)
        with ExitStack() as stack:
            def interrupt(code, line):
                raise LookupError("collector stopped")

            def activate():
                api.use_tool_id(5, "interrupt")
                stack.callback(api.free_tool_id, 5)
                api.register_callback(5, api.events.LINE, interrupt)
                stack.callback(api.register_callback, 5, api.events.LINE, None)
                api.set_local_events(5, update.__code__, api.events.LINE)
                stack.callback(api.set_local_events, 5, update.__code__, 0)

            with self.builtin_listener(size, api.events.C_RAISE, activate), self.assertRaisesRegex(
                    LookupError, "collector stopped"):
                update(size, 0)
        self.monitor.active = False
        self.monitor.begin()
        mask = api.get_local_events(self.monitor.tool, update.__code__)
        self.assertFalse(mask & api.events.LINE)
        self.assertTrue(mask & api.events.INSTRUCTION)
        self.assertFalse(self.monitor.pending_calls)
        self.assertEqual(update(size, (1,)), 1)
        self.assertIn(("global", "rates.shop.RATE"), self.monitor.reads)
        self.assertIn(("global", "rates.shop.BASE"), self.monitor.writes)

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

    def test_cleanup_does_not_inspect_code_on_a_bound_callable(self):
        def update(helper):
            global RATE
            try:
                return helper(2)
            finally:
                RATE = 8

        inspected = []

        class Callback:
            def __call__(self, owner, value):
                return value + 1

            @property
            def __code__(self):
                inspected.append(self)
                raise AssertionError("unexpected __code__ lookup")

        update = self.bind(update)
        self.start(self.shop)
        self.assertEqual(update(MethodType(Callback(), self.shop)), 3)
        self.assertFalse(inspected)
        self.assertFalse(self.monitor.capture_limits())
        self.assertIn(("global", "rates.shop.RATE"), self.monitor.writes)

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

    def test_first_access_is_preserved_when_the_next_expression_raises(self):
        def update(start, denominator):
            global BASE
            start()
            BASE = RATE
            return 1 // denominator

        update = self.bind(update)
        self.shop.BASE = 0
        self.start(self.shop)
        self.assertEqual(update(lambda: None, 1), 1)
        self.monitor.active = False
        self.monitor.begin()
        with self.late_coverage(update) as start, self.assertRaises(ZeroDivisionError):
            update(start, 0)
        self.check_assignment(update, 3)

    def test_coverage_starts_after_a_warm_call_before_the_helper_runs(self):
        def update(helper, error):
            global BASE
            helper()
            BASE = RATE
            raise error

        def helper():
            return None

        update, helper = self.bind(update), self.bind(helper)
        self.shop.BASE = 0
        self.start(self.shop)
        with self.assertRaises(LookupError):
            update(helper, LookupError())
        self.monitor.active = False
        self.monitor.begin()
        with self.listener(update), self.listener(update), self.assertRaises(ValueError):
            update(helper, ValueError())
        self.check_assignment(update, 3)

    def test_nested_calls_of_the_same_helper_keep_both_cleanup_paths(self):
        def outer(worker, item):
            try:
                return worker(item) + BASE
            except LookupError:
                return BASE

        def inner(worker, item):
            global SAVED
            try:
                return worker(item)
            finally:
                SAVED = RATE

        def size(item):
            return len(item)

        class Container:
            def __len__(self):
                return inner(size, Missing())

        class Missing:
            def __len__(self):
                start()
                raise LookupError("no inventory")

        outer, inner, size = self.bind(outer), self.bind(inner), self.bind(size)
        self.shop.SAVED = self.shop.BASE = 0
        self.start(self.shop)
        self.monitor.active = False
        self.shop.BASE = 2
        self.monitor.state.advance(RecordedTest("test_inventory", {"order": 2}), {})
        self.monitor.begin()
        with self.late_coverage(inner, outer) as start:
            self.assertEqual(outer(size, Container()), 2)
        self.assertEqual(self.shop.SAVED, 1)
        read = self.monitor.reads["global", "rates.shop.BASE"]
        self.assertEqual(read["site"]["line"], outer.__code__.co_firstlineno + 4)
        self.check_assignment(inner, 5, "SAVED")
        self.assertFalse(self.monitor.pending_calls)

    def test_property_starts_coverage_before_an_exception_in_the_caller(self):
        def update(product, failure):
            global BASE
            try:
                _ = product.available
                BASE = RATE
                raise failure
            finally:
                product.finished = True

        class Product:
            @property
            def available(self):
                start()
                return True

        update = self.bind(update)
        self.shop.BASE = 0
        self.start(self.shop)
        product = Product()
        with self.late_coverage(update) as start, self.assertRaises(ValueError):
            update(product, ValueError("inventory changed"))
        self.assertTrue(product.finished)
        self.check_assignment(update, 4)

    def test_reentrant_call_cannot_blame_a_restored_alias(self):
        def quote(gate, amount):
            _ = -gate
            return cfg.RATE + amount

        def notify():
            global BASE
            BASE = 9

        shop, east, west = self.shop, self.east, self.west
        seen = []

        class Gate:
            def __neg__(self):
                start()
                shop.cfg = west

        class Amount:
            def __radd__(self, price):
                seen.append(price)
                shop.cfg = east
                notify()
                raise ValueError("cancel")

        quote, notify = self.bind(quote), self.bind(notify)
        self.shop.BASE = 0
        self.start(self.east)
        with self.late_coverage(quote) as start, self.assertRaisesRegex(ValueError, "cancel"):
            quote(Gate(), Amount())
        self.assertEqual(seen, [0])
        self.assertIs(self.shop.cfg, self.east)
        self.assertFalse(self.monitor.reads)
        self.assertIn(("global", "rates.shop.BASE"), self.monitor.writes)

    def test_branch_listener_cannot_credit_a_restored_receiver(self):
        def quote(skip):
            if skip:
                return 0
            return cfg.RATE

        reader = self.bind(quote)
        self.start(self.east)
        for _ in range(16):
            self.assertEqual(reader(True), 0)

        shop, east = self.shop, self.east

        class Proxy:
            @property
            def RATE(self):
                shop.cfg = east
                return 17

        def replace(line):
            if line == quote.__code__.co_firstlineno + 3:
                shop.cfg = Proxy()
                listeners.enter_context(self.listener(reader))

        with ExitStack() as listeners, self.listener(reader, on_line=replace):
            self.assertEqual(reader(False), 17)
            self.assertIs(shop.cfg, east)
            self.assertFalse(self.monitor.reads)
        self.assertEqual(reader(False), 1)
        self.assertIn(("global", "rates.east.RATE"), self.monitor.reads)

    def test_multiline_reader_keeps_both_branches_after_a_test_reset(self):
        def quote(discount):
            if discount:
                return (
                    cfg
                    .RATE
                )
            return (
                cfg
                .BASE
            )

        reader = self.bind(quote)
        self.east.BASE = 0
        self.start(self.east)
        self.monitor.active = False
        self.east.BASE = 7
        self.monitor.state.advance(RecordedTest("prices", {}), {})
        self.monitor.begin()
        self.assertEqual(reader(False), 7)
        with self.listener(reader):
            self.assertEqual(reader(True), 1)
            self.assertEqual(reader(True), 1)
            self.monitor.active = False
            self.monitor.begin()
            self.assertEqual(reader(True), 1)
            self.assertEqual(reader(False), 7)
        expected = {("global", "rates.east.BASE"), ("global", "rates.east.RATE")}
        self.assertEqual(set(self.monitor.reads), expected)

    def test_rebound_owner_on_the_taken_branch_is_not_confirmed_at_unwind(self):
        def quote(active):
            if not active:
                return 0
            return cfg.RATE // 0

        shop, east = self.shop, self.east

        class Proxy:
            @property
            def RATE(self):
                shop.cfg = east
                seen.append("proxy")
                return 17

        seen = []
        quote = self.bind(quote)
        target = quote.__code__.co_firstlineno + 3

        def replace(line):
            if line == target:
                self.shop.cfg = Proxy()

        with self.listener(quote):
            self.start(self.east)
            self.assertEqual(quote(False), 0)
            with self.listener(quote, on_line=replace), self.assertRaises(ZeroDivisionError):
                quote(True)
        self.assertEqual(seen, ["proxy"])
        self.assertFalse(self.monitor.reads)

    def test_exception_in_a_handler_does_not_confirm_the_skipped_assignment(self):
        def update(start, error):
            global BASE
            try:
                start()
                raise error
            except ValueError:
                BASE = 1 // 0 + RATE
            finally:
                BASE = 19

        self.shop.BASE = 0
        update = self.bind(update)
        self.start(self.shop)
        with self.late_coverage(update) as start, self.assertRaises(ZeroDivisionError):
            update(start, ValueError())
        self.assertFalse(self.monitor.reads)
        self.assertEqual(self.shop.BASE, 19)
        self.assertEqual(self.monitor.writes["global", "rates.shop.BASE"]["site"]["line"],
                         update.__code__.co_firstlineno + 8)

    def test_guarded_handler_keeps_the_first_read_and_peer_events(self):
        def quote(enabled, work):
            if enabled:
                try:
                    return work()
                except LookupError:
                    if RATE:
                        return 7
            return 0

        def run(reader):
            with self.listener(reader) as first, ExitStack() as listeners:
                def work():
                    second = listeners.enter_context(self.listener(reader))
                    captured.append(second)
                    raise LookupError

                captured = [first]
                self.assertEqual(reader(False, work), 0)
                self.assertEqual(reader(True, work), 7)
            return captured

        self.shop.RATE = 1
        expected = run(self.bind(quote))
        self.shop.RATE = 0
        quote = self.bind(quote)
        self.start(self.shop)
        self.assertEqual(run(quote), expected)
        self.assertEqual(self.monitor.reads["global", "rates.shop.RATE"]["site"]["line"],
                         quote.__code__.co_firstlineno + 5)

    def test_handler_read_at_return_survives_a_second_collector(self):
        def quote(active, work):
            if not active:
                return 0
            try:
                return work()
            except:  # noqa: E722 - a typed handler adds a branch event before the read
                return RATE

        def run(reader, fail):
            extra = sys.monitoring.events.EXCEPTION_HANDLED if sys.version_info >= (3, 15) else 0
            with self.listener(reader, extra_events=extra) as first, ExitStack() as stack:
                def work():
                    collected.append(stack.enter_context(self.listener(reader)))
                    if fail:
                        raise LookupError
                    return 9

                collected = [first]
                self.assertEqual(reader(False, work), 0)
                self.assertEqual(reader(True, work), 1 if fail else 9)
            return collected

        self.shop.RATE = 1
        expected = run(self.bind(quote), True)
        self.shop.RATE = 0
        quote = self.bind(quote)
        self.start(self.shop)
        self.assertEqual(run(quote, True), expected)
        self.assertEqual(self.monitor.reads["global", "rates.shop.RATE"]["site"]["line"],
                         quote.__code__.co_firstlineno + 6)
        self.monitor.active = False
        self.monitor.begin()
        run(quote, False)
        self.assertFalse(self.monitor.reads)

    def test_short_circuit_releases_the_line_listener_before_the_next_call(self):
        def quote(box):
            return box.value and cfg.RATE

        class Box:
            value = False

        api = sys.monitoring
        quote = self.bind(quote)
        self.start(self.east)
        box = Box()
        for _ in range(4):
            self.assertFalse(quote(box))
            self.assertFalse(api.get_local_events(self.monitor.tool, quote.__code__) & api.events.LINE)
        self.assertFalse(self.monitor.reads)
        box.value = True
        self.assertEqual(quote(box), 1)
        self.assertEqual(set(self.monitor.reads), {("global", "rates.east.RATE")})
        self.assertFalse(api.get_local_events(self.monitor.tool, quote.__code__) & api.events.LINE)

    def test_brief_profiler_does_not_hide_the_next_module_read(self):
        def quote(product):
            return product.fee + cfg.RATE

        def restore(name):
            if name != "RATE":
                raise AttributeError(name)
            shop.cfg = east
            return 1

        class Product:
            @property
            def fee(self):
                sys.setprofile(lambda *args: None)
                sys.setprofile(previous)
                shop.cfg = other
                return 2

        previous = sys.getprofile()
        shop, east = self.shop, self.east
        other = ModuleType("other")
        other.__getattr__ = restore
        quote = self.bind(quote)
        self.start(east)
        self.assertEqual(quote(Product()), 3)
        self.assertIs(shop.cfg, east)
        self.assertFalse(self.monitor.reads)
        self.assertIs(sys.getprofile(), previous)

        shop.fee = 2
        self.assertEqual(quote(shop), 3)
        self.assertIn(("global", "rates.east.RATE"), self.monitor.reads)

    def swapping_product(self):
        shop, east = self.shop, self.east

        class Other:
            @property
            def RATE(self):
                shop.cfg = east
                return 17

            @RATE.setter
            def RATE(self, value):
                shop.cfg = east

        class Product:
            @property
            def fee(self):
                previous = sys.getprofile()
                sys.setprofile(lambda *args: None)
                sys.setprofile(previous)
                shop.cfg = Other()
                return 2

        return Product()

    def test_generator_does_not_credit_a_restored_receiver_at_yield(self):
        def prices(product):
            yield product.fee + cfg.RATE
            cfg.RATE = product.fee
            yield 0

        prices = self.bind(prices)
        self.start(self.east)
        self.assertEqual(list(prices(self.swapping_product())), [19, 0])
        self.assertIs(self.shop.cfg, self.east)
        self.assertEqual(self.east.RATE, 1)
        self.assertFalse(self.monitor.reads)
        self.assertFalse(self.monitor.writes)

        self.shop.fee = 3
        self.assertEqual(list(prices(self.shop)), [4, 0])
        key = ("global", "rates.east.RATE")
        self.assertEqual(self.monitor.reads[key]["site"]["line"], prices.__code__.co_firstlineno + 1)
        self.assertEqual(self.monitor.writes[key]["site"]["line"], prices.__code__.co_firstlineno + 2)

    def test_coroutine_retries_a_hidden_receiver_after_await(self):
        class Wait:
            def __await__(self):
                yield

        async def quote(wait, product):
            await wait
            return product.fee + cfg.RATE

        def run(product):
            task = quote(Wait(), product)
            self.addCleanup(task.close)
            self.assertIsNone(task.send(None))
            with self.assertRaises(StopIteration) as done:
                task.send(None)
            return done.exception.value

        quote = self.bind(quote)
        self.start(self.east)
        self.assertEqual(run(self.swapping_product()), 19)
        self.assertIs(self.shop.cfg, self.east)
        self.assertFalse(self.monitor.reads)
        self.shop.fee = 3
        self.assertEqual(run(self.shop), 4)
        self.assertIn(("global", "rates.east.RATE"), self.monitor.reads)

    def test_profiler_started_in_a_property_does_not_hide_later_writes(self):
        def update(product):
            cfg.RATE = product.fee

        def profile(*args):
            pass

        class Product:
            @property
            def fee(self):
                sys.setprofile(profile)
                return 2

        update = self.bind(update)
        self.start(self.east)
        previous = sys.getprofile()
        self.shop.fee = 3
        with self.listener(update):
            try:
                update(Product())
                self.assertEqual(self.east.RATE, 2)
                update(self.shop)
                self.assertIs(sys.getprofile(), profile)
            finally:
                sys.setprofile(previous)
        self.assertEqual(self.east.RATE, 3)
        self.assertIn(("global", "rates.east.RATE"), self.monitor.writes)

    def test_temporary_profiler_preserves_the_receiver_on_error(self):
        def quote(change, amount):
            change()
            return cfg.RATE + amount

        def switch():
            sys.setprofile(lambda *args: None)
            try:
                shop.cfg = self.west
            finally:
                sys.setprofile(previous)

        class Amount:
            def __radd__(self, price):
                seen.append(price)
                shop.cfg = east
                raise ValueError("cancel")

        shop, east = self.shop, self.east
        previous = sys.getprofile()
        seen = []
        quote = self.bind(quote)
        self.start(east, self.west)
        with self.assertRaisesRegex(ValueError, "cancel"):
            quote(switch, Amount())
        self.assertIs(sys.getprofile(), previous)
        self.assertIs(shop.cfg, east)
        self.assertEqual(seen, [2])
        self.assertEqual(set(self.monitor.reads), {("global", "rates.west.RATE")})

    def check_after_interruption(self, quote):
        class Product:
            @property
            def fee(self):
                if first:
                    start()
                    raise LookupError("unavailable")
                return 2

        quote = self.bind(quote)
        product = Product()
        self.start(self.east)
        first = True
        with self.late_coverage(quote) as start, self.assertRaises(LookupError):
            quote(product)
        self.assertFalse(self.monitor.reads)
        first = False
        self.assertEqual(quote(product), 3)
        self.assertEqual(set(self.monitor.reads), {("global", "rates.east.RATE")})
        self.assertFalse(self.monitor.capture_limits())
        api = sys.monitoring
        self.assertFalse(api.get_local_events(self.monitor.tool, quote.__code__) & api.events.LINE)

    def test_detached_coverage_after_a_property_raises_retries_the_next_call(self):
        def quote(product):
            return product.fee + cfg.RATE

        self.check_after_interruption(quote)

    def test_detached_coverage_before_a_branch_retries_the_taken_path(self):
        def quote(product):
            return product.fee and cfg.RATE + 2

        self.check_after_interruption(quote)

    def multiline_quote(self):
        def quote(start):
            start()
            return (
                cfg
                .RATE
            )

        return self.bind(quote)

    def test_multiline_attribute_after_coverage_starts_in_a_helper(self):
        quote = self.multiline_quote()
        self.start(self.east)
        with ExitStack() as listeners:
            def start():
                listeners.enter_context(self.listener(quote))

            self.assertEqual(quote(start), 1)
        read = self.monitor.reads["global", "rates.east.RATE"]
        self.assertEqual(read["site"]["line"], quote.__code__.co_firstlineno + 4)
        self.assertFalse(self.monitor.capture_limits())

    def test_warmed_lines_stay_disabled_when_why_starts(self):
        quote = self.multiline_quote()
        with self.listener(quote) as calls:
            self.assertEqual(quote(lambda: None), 0)
            visited = calls.copy()
            self.assertTrue(visited)
            self.start(self.east)
            self.assertEqual(quote(lambda: None), 1)
            self.assertEqual(calls, visited)
        self.assertIn(("global", "rates.east.RATE"), self.monitor.reads)

    def test_partially_covered_setting_is_retried_without_restarting_the_collector(self):
        def unavailable():
            raise LookupError

        quote = self.multiline_quote()
        with self.listener(quote) as calls:
            with self.assertRaises(LookupError):
                quote(unavailable)
            self.start(self.east)
            self.assertEqual(quote(lambda: None), 1)
            if not self.monitor.reads:
                self.assertIn("attribute receiver not confirmed", self.monitor.capture_limits())
            self.assertEqual(quote(lambda: None), 1)
            self.assertEqual(len(calls), len(set(calls)))
        read = self.monitor.reads["global", "rates.east.RATE"]
        self.assertEqual(read["site"]["line"], quote.__code__.co_firstlineno + 4)

    def test_listener_replacing_a_multiline_receiver_is_not_a_read_of_the_original(self):
        class Offer:
            @property
            def RATE(self):
                shop.cfg = east
                return 4

        def replace(line):
            if line == owner_line:
                shop.cfg = Offer()

        quote = self.multiline_quote()
        shop, east = self.shop, self.east
        owner_line = quote.__code__.co_firstlineno + 3
        self.start(east)
        with self.listener(quote, on_line=replace):
            self.assertEqual(quote(lambda: None), 4)
        self.assertIs(shop.cfg, east)
        self.assertFalse(self.monitor.reads)

    def test_interrupted_class_write_in_finally_preserves_visited_lines(self):
        def update(denominator):
            try:
                return 1 // 0
            finally:
                (
                    cfg
                    .amount
                ) = 0 // denominator + RATE

        update = self.bind(update)
        policy = self.shop.cfg = type("Policy", (), {"__module__": self.shop.__name__, "amount": 0})
        self.start(self.shop)
        self.monitor.active = False
        with self.listener(update) as calls:
            with self.assertRaises(ZeroDivisionError):
                update(0)
            visited = set(calls)
            self.monitor.begin()
            calls.clear()
            with self.assertRaises(ZeroDivisionError):
                update(1)
            self.assertTrue(visited.isdisjoint(calls))
        self.assertEqual(policy.amount, 1)
        write = self.monitor.writes["class", "rates.shop.cfg.amount"]
        self.assertEqual(write["site"]["line"], update.__code__.co_firstlineno + 6)
        self.assertEqual(set(self.monitor.reads), {("global", "rates.shop.RATE")})

    def test_trace_hook_started_after_warmup_preserves_the_first_taken_attribute(self):
        if sys.gettrace() is not None:
            self.skipTest("requires an unused trace hook")

        def quote(start, enabled):
            start()
            ready()
            return (
                enabled
                and cfg.RATE
            )

        def fallback():
            return cfg.RATE

        def prepare():
            return None

        def trace(frame, event, arg):
            return trace

        def start():
            sys.settrace(trace)

        quote, fallback = self.bind(quote), self.bind(fallback)
        self.shop.ready = self.bind(prepare)
        self.start(self.east)
        for _ in range(10):
            self.assertFalse(quote(prepare, False))
        self.assertFalse(self.monitor.reads)
        try:
            self.assertEqual(quote(start, True), 1)
            self.assertIs(sys.gettrace(), trace)
        finally:
            sys.settrace(None)
        self.assertEqual(fallback(), 1)
        read = self.monitor.reads["global", "rates.east.RATE"]
        self.assertEqual(read["site"]["line"], quote.__code__.co_firstlineno + 5)

    def test_reusing_a_reader_preserves_a_collectors_disabled_lines(self):
        quote = self.multiline_quote()
        self.start(self.east)
        for _ in range(5):
            self.assertEqual(quote(lambda: None), 1)
        self.monitor.active = False
        with self.listener(quote) as calls:
            self.assertEqual(quote(lambda: None), 1)
            visited = calls.copy()
            self.assertTrue(visited)
            for discover in (False, True):
                if discover:
                    sys.modules["rates.extra"] = ModuleType("rates.extra")
                    self.monitor.state.discover()
                self.monitor.begin()
                for _ in range(5):
                    self.assertEqual(quote(lambda: None), 1)
                self.assertIn(("global", "rates.east.RATE"), self.monitor.reads)
                self.assertEqual(calls, visited)
                self.monitor.active = False

    def test_multiline_write_when_a_new_collector_replaces_the_previous_one(self):
        def update(start):
            start()
            (
                cfg
                .amount
            ) = 9

        update = self.bind(update)
        policy = self.shop.cfg = type("Policy", (), {"__module__": self.shop.__name__, "amount": 0})
        with self.listener(update):
            self.start(self.shop)
            update(lambda: None)
        self.monitor.active = False
        self.monitor.begin()
        with ExitStack() as listeners:
            def start():
                listeners.enter_context(self.listener(update))

            update(start)
        self.assertEqual(policy.amount, 9)
        write = self.monitor.writes["class", "rates.shop.cfg.amount"]
        self.assertEqual(write["site"]["line"], update.__code__.co_firstlineno + 4)

    def quote_with_cleanup(self):
        def quote(worker, item):
            global SAVED
            try:
                value = worker(item)
                return (
                    cfg
                    .RATE
                ) + value
            finally:
                SAVED = RATE

        return self.bind(quote)

    def test_repeated_cleanup_after_a_builtin_error_still_records_the_write(self):
        def measure(item):
            return len(item)

        quote, measure = self.quote_with_cleanup(), self.bind(measure)
        self.start(self.shop, self.east)
        with self.assertRaises(TypeError):
            quote(measure, None)
        self.monitor.active = False
        self.monitor.begin()
        listener = self.builtin_listener(measure, sys.monitoring.events.C_RAISE, lambda: None)
        with listener, self.assertRaises(TypeError):
            quote(measure, None)
        self.check_assignment(quote, 9, "SAVED")
        self.assertFalse(self.monitor.cleanup.waiting)
        self.assertFalse(self.monitor.pending_calls)

    def test_repeated_cleanup_when_a_property_enables_profiling(self):
        def profile(frame, event, arg):
            return None

        class Item:
            enabled = False

            @property
            def amount(self):
                if self.enabled:
                    sys.setprofile(profile)
                raise LookupError

        def quote(item):
            global SAVED
            try:
                value = item.amount
                return (
                    cfg
                    .RATE
                ) + value
            finally:
                SAVED = RATE

        quote, item = self.bind(quote), Item()
        self.start(self.shop, self.east)
        with self.assertRaises(LookupError):
            quote(item)
        self.monitor.active = False
        self.monitor.begin()
        item.enabled = True
        previous = sys.getprofile()
        try:
            with self.assertRaises(LookupError):
                quote(item)
            self.assertIs(sys.getprofile(), profile)
        finally:
            sys.setprofile(previous)
        self.check_assignment(quote, 9, "SAVED")
        self.assertFalse(self.monitor.cleanup.waiting)

    def test_property_starting_coverage_in_a_helper_preserves_the_callers_cleanup(self):
        def measure(item):
            return item.amount

        class Item:
            @property
            def amount(self):
                listeners.enter_context(collect(quote))
                raise LookupError

        collect = self.listener
        quote = self.quote_with_cleanup()
        measure = self.bind(measure)
        self.start(self.shop, self.east)
        with ExitStack() as listeners, self.assertRaises(LookupError):
            quote(measure, Item())
        self.check_assignment(quote, 9, "SAVED")
        self.assertNotIn(("global", "rates.east.RATE"), self.monitor.reads)

    def test_nested_subscription_can_start_and_stop_coverage_before_cleanup(self):
        def quote(measure, item):
            global SAVED
            try:
                return measure(item)
            finally:
                SAVED = RATE

        def measure(item):
            return item[0]

        class Item:
            def __getitem__(self, key):
                with collect(quote) as start:
                    start()
                raise LookupError

        collect = self.late_coverage
        quote, measure = self.bind(quote), self.bind(measure)
        self.start(self.shop)
        with self.assertRaises(LookupError):
            quote(measure, Item())
        self.check_assignment(quote, 5, "SAVED")

    def test_read_observed_at_return_still_checks_for_a_new_listener(self):
        def quote(enabled):
            if enabled:
                return RATE
            return 0

        quote = self.bind(quote)
        with self.listener(quote, on_start=True) as early:
            self.start(self.shop)
            self.assertEqual(quote(False), 0)
            self.assertEqual(quote(True), 1)
            self.assertIn(("global", "rates.shop.RATE"), self.monitor.reads)
            visited = set(early)
            self.assertTrue(visited)
            self.monitor.active = False
            with self.listener(quote) as late:
                self.monitor.begin()
                self.assertEqual(quote(True), 1)
                self.assertTrue(late)
                self.assertEqual(set(early), visited)
                self.assertFalse(self.monitor.capture_limits())
                self.assertIn(("global", "rates.shop.RATE"), self.monitor.reads)
