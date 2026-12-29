import sys
import unittest
from pathlib import Path
from types import FunctionType, ModuleType, SimpleNamespace
from unittest.mock import patch

from traceflow._why.model import Sources
from traceflow._why.model import Test as RecordedTest
from traceflow._why.monitor import Monitor
from traceflow._why.state import State

cfg = other = runtime = None


def update(value):
    cfg.RATE = value


def quote(enabled=True):
    return enabled and cfg.RATE


def discard():
    del cfg.RATE


def discard_alias():
    global cfg
    del cfg


def platform():
    return runtime.platform


def set_platform(value):
    runtime.platform = value


def choose(left):
    return (other if left else cfg).RATE


def read():
    return (
        cfg
        .RATE
    )


def write():
    (
        cfg
        .RATE
    ) = 0


@unittest.skipUnless(hasattr(sys, "monitoring"), "requires local monitoring")
class ModuleAccessTests(unittest.TestCase):
    def setUp(self):
        self.east = ModuleType("shop.east")
        self.west = ModuleType("shop.west")
        self.east.RATE = self.west.RATE = 1
        self.client = ModuleType("shop.checkout")
        self.client.cfg = self.east
        self.client.other = self.west
        self.client.runtime = sys
        modules = {m.__name__: m for m in (self.east, self.west, self.client)}
        registry = patch.dict(sys.modules, modules)
        registry.start()
        self.addCleanup(registry.stop)
        for func in (update, quote, discard, discard_alias, platform, set_platform, choose, read, write):
            bound = FunctionType(func.__code__, vars(self.client), argdefs=func.__defaults__)
            setattr(self.client, func.__name__, bound)
        self.state = State(Sources(Path(__file__).parent), ["shop"])
        self.monitor = Monitor(self.state)
        self.monitor.install()
        self.addCleanup(self.monitor.close)
        if self.monitor.tool is None:
            self.skipTest("monitoring slots busy")
        self.monitor.begin()

    def next_test(self):
        self.monitor.active = False
        self.state.advance(RecordedTest("test_writer", {"order": 1}), self.monitor.writes)
        self.monitor.begin()

    def test_alias_write_in_fixture_and_first_read_after_skipped_branch(self):
        key = ("global", "shop.east.RATE")
        fixture = {"name": "offer", "scope": "function"}
        self.monitor.fixture = fixture
        self.client.update(0)
        self.next_test()
        site = self.state.changes[key].write
        self.assertEqual(site["site"]["line"], update.__code__.co_firstlineno + 1)
        self.assertEqual(site["fixture"], fixture)
        for _ in range(120):
            self.assertFalse(self.client.quote(False))
        self.assertNotIn(key, self.monitor.reads)
        self.monitor.phase = "call"
        self.assertEqual(self.client.quote(), 0)
        self.assertEqual(self.monitor.reads[key], {
            "phase": "call", "site": {"file": Path(__file__).name, "line": quote.__code__.co_firstlineno + 1},
        })
        self.monitor.phase = "teardown"
        self.client.discard()
        self.assertEqual(self.monitor.writes[key]["site"]["line"], discard.__code__.co_firstlineno + 1)
        self.assertEqual(self.monitor.reads[key]["phase"], "call")
        self.next_test()
        self.assertEqual(self.state.changes[key].action, "removed")
        self.client.update(1)
        self.next_test()
        self.assertNotIn(key, self.state.changes)

    def test_rebound_alias_and_shared_code_use_live_globals(self):
        east = ("global", "shop.east.RATE")
        west = ("global", "shop.west.RATE")
        self.east.RATE, self.west.RATE = 2, 3
        self.next_test()
        other = FunctionType(self.client.quote.__code__, {"cfg": self.west}, argdefs=(True,))
        for _ in range(5):
            self.assertEqual(self.client.quote(), 2)
        self.assertEqual(set(self.monitor.reads), {east})
        self.assertEqual(other(), 3)
        self.assertEqual(set(self.monitor.reads), {east, west})
        self.next_test()
        self.client.cfg = self.west
        self.assertEqual(self.client.quote(), 3)
        self.assertEqual(set(self.monitor.reads), {west})
        self.client.cfg = self.east
        self.client.update(4)
        self.assertNotIn(east, self.monitor.reads)
        self.assertEqual(set(self.monitor.writes), {east})
        self.assertEqual(self.client.quote(), 4)
        self.assertNotIn(east, self.monitor.reads)

    def test_failed_cleanup_keeps_the_fixture_that_removed_the_binding(self):
        setup = {"name": "sale", "scope": "function"}
        cleanup = {"name": "cleanup", "scope": "function"}
        targets = (
            (self.client.discard, AttributeError, ("global", "shop.east.RATE")),
            (self.client.discard_alias, NameError, ("global", "shop.checkout.cfg")),
        )
        for remove, error, key in targets:
            self.monitor.phase, self.monitor.fixture = "setup", setup
            remove()
            self.assertIn(key, self.monitor.writes)
            self.monitor.phase, self.monitor.fixture = "teardown", cleanup
            with self.assertRaises(error):
                remove()
        self.next_test()
        for _, _, key in targets:
            change = self.state.changes[key]
            self.assertEqual(change.action, "removed")
            self.assertEqual(change.write["fixture"], setup)
            self.assertEqual(change.write["phase"], "setup")
        with self.assertRaises(NameError):
            self.client.discard_alias()
        self.assertFalse(self.monitor.writes)
        self.assertFalse(self.state.limits)

    def test_delete_of_inherited_attribute_does_not_replace_the_shadow_removal(self):
        calls = []

        class Descriptor:
            def __get__(self, instance, owner):
                calls.append(owner)
                return 7

        class Base:
            RATE = Descriptor()

        settings = type("Settings", (Base,), {"__module__": self.east.__name__, "RATE": 3})
        self.east.Settings = self.client.cfg = settings
        self.next_test()
        key = ("class", "shop.east.Settings.RATE")
        self.client.discard()
        self.assertNotIn("RATE", vars(settings))
        self.monitor.phase = "teardown"
        with self.assertRaises(AttributeError):
            self.client.discard()
        self.assertEqual(self.monitor.writes[key]["phase"], "setup")
        self.assertFalse(calls)
        self.assertFalse(self.state.limits)

    def test_missing_delete_never_probes_module_getattr_or_custom_key_equality(self):
        calls = []

        class Key:
            def __hash__(self):
                return hash("RATE")

            def __eq__(self, other):
                calls.append(other)
                return False

        del self.east.RATE
        self.east.__getattr__ = lambda name: calls.append(name)
        vars(self.east)[Key()] = None
        with self.assertRaises(AttributeError):
            del self.east.RATE
        expected = calls.copy()
        calls.clear()
        with self.assertRaises(AttributeError):
            self.client.discard()
        self.assertEqual(calls, expected)
        self.assertFalse(self.monitor.writes)
        self.assertFalse(self.state.limits)

    def test_replaced_module_and_lookalike_are_not_the_tracked_owner(self):
        self.client.update(2)
        self.next_test()
        impostor = ModuleType(self.east.__name__)
        impostor.RATE = 3
        self.client.cfg = impostor
        self.assertEqual(self.client.quote(), 3)
        self.client.update(4)
        self.client.cfg = self.east
        sys.modules[impostor.__name__] = impostor
        self.assertEqual(self.client.quote(), 2)
        self.client.update(5)
        self.assertFalse(self.monitor.reads)
        self.assertFalse(self.monitor.writes)
        self.next_test()
        self.client.cfg = impostor
        self.assertEqual(self.client.quote(), 4)
        self.assertIn(("global", "shop.east.RATE"), self.monitor.reads)

    def test_same_attribute_on_class_and_module_stays_distinct(self):
        settings = type("Settings", (), {"__module__": self.east.__name__, "RATE": 1})
        self.east.Settings = settings
        self.next_test()
        settings.RATE = 2
        self.east.RATE = 3
        self.next_test()
        self.assertEqual(self.client.quote(), 3)
        self.assertEqual(set(self.monitor.reads), {("global", "shop.east.RATE")})
        self.client.cfg = settings
        self.assertEqual(self.client.quote(), 2)
        self.assertIn(("class", "shop.east.Settings.RATE"), self.monitor.reads)

    def test_exact_sys_module_records_the_process_setting_only(self):
        key = ("process", "sys.platform")
        with patch.object(sys, "platform", sys.platform):
            self.client.set_platform("traceflow-platform")
            self.next_test()
            self.assertEqual(self.state.changes[key].write["site"]["line"], set_platform.__code__.co_firstlineno + 1)
            self.assertEqual(self.client.platform(), "traceflow-platform")
            self.assertEqual(self.monitor.reads[key]["site"]["line"], platform.__code__.co_firstlineno + 1)

    def test_receiver_that_depends_on_a_branch_is_not_guessed(self):
        self.east.RATE = 2
        self.next_test()
        self.assertEqual(self.client.choose(True), 1)
        self.assertFalse(self.monitor.reads)

    def test_unrelated_objects_are_quiet_and_new_imports_work_next_test(self):
        self.east.RATE = 8
        for other in (SimpleNamespace(), ModuleType("outside")):
            other.RATE = 2
            self.client.cfg = other
            self.next_test()
            for func in (self.client.update, self.client.discard):
                self.assertNotIn(id(func.__code__), self.monitor.stores)
            self.client.update(9)
            self.assertEqual(self.client.quote(), 9)
            self.assertEqual(set(self.monitor.reads), {("global", "shop.checkout.cfg")})
            self.assertNotIn(("global", "shop.east.RATE"), self.monitor.reads)
            self.client.cfg = self.east
            self.next_test()
            self.assertEqual(self.client.quote(), self.east.RATE)
            self.assertIn(("global", "shop.east.RATE"), self.monitor.reads)
            self.client.update(7)
            self.assertIn(("global", "shop.east.RATE"), self.monitor.writes)

    def test_attribute_on_its_own_line_under_one_shot_coverage(self):
        api = sys.monitoring
        self.monitor.close()
        if any(api.get_tool(i) is not None for i in (3, 4)):
            self.skipTest("requires two free monitoring slots")
        recorded = []

        def cover(code, line):
            recorded.append((code.co_name, line))
            return api.DISABLE

        api.use_tool_id(3, "line coverage")
        self.addCleanup(api.free_tool_id, 3)
        api.register_callback(3, api.events.LINE, cover)
        self.addCleanup(api.register_callback, 3, api.events.LINE, None)
        for func in (self.client.read, self.client.write):
            api.set_local_events(3, func.__code__, api.events.LINE)
            self.addCleanup(api.set_local_events, 3, func.__code__, 0)
        self.monitor.install()
        self.addCleanup(self.monitor.close)
        self.monitor.begin()
        self.client.write()
        key = ("global", "shop.east.RATE")
        self.assertEqual(self.monitor.writes[key]["site"]["line"], write.__code__.co_firstlineno + 3)
        self.next_test()
        self.assertEqual(self.client.read(), 0)
        self.assertEqual(self.monitor.reads[key]["site"]["line"], read.__code__.co_firstlineno + 3)
        before = recorded.copy()
        self.assertIn(("read", read.__code__.co_firstlineno + 3), before)
        self.assertIn(("write", write.__code__.co_firstlineno + 3), before)
        self.assertEqual(self.client.read(), 0)
        self.assertEqual(recorded, before)
