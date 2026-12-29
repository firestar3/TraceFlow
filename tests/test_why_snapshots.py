"""A cached namespace must still reflect the bindings present after teardown."""

import gc
import sys
import types
import unittest
import weakref
from pathlib import Path

from traceflow._why.model import Sources
from traceflow._why.model import Test as RecordedTest
from traceflow._why.state import State


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.name = "_traceflow_snapshot_example"
        self.module = types.ModuleType(self.name)
        sys.modules[self.name] = self.module
        self.addCleanup(sys.modules.pop, self.name)
        self.test = RecordedTest("case", {"order": 1})

    def track(self):
        return State(Sources(Path(__file__).parent), [self.name])

    def test_write_to_retired_module_does_not_explain_replacement_value(self):
        self.module.rate = 1
        state = self.track()
        key = ("global", self.name + ".rate")
        site = {"phase": "call", "site": {"file": "pricing.py", "line": 8}}
        self.module.rate = 2
        replacement = types.ModuleType(self.name)
        replacement.rate = 3
        sys.modules[self.name] = replacement
        self.assertTrue(state.advance(self.test, {key: site}))
        self.assertEqual(state.changes[key].write, {})
        replacement.rate = 4
        self.assertTrue(state.advance(self.test, {key: site}))
        self.assertEqual(state.changes[key].write, site)

    def test_same_values_in_the_same_order_can_have_different_names(self):
        self.module.rate = 1
        self.module.tax = 2
        state = self.track()
        self.assertFalse(state.advance(self.test, {}))
        self.module.fee = vars(self.module).pop("tax")
        self.assertTrue(state.advance(self.test, {}))
        self.assertEqual(state.changes["global", self.name + ".tax"].action, "removed")
        self.assertEqual(state.changes["global", self.name + ".fee"].action, "added")
        self.module.tax = vars(self.module).pop("fee")
        self.assertFalse(state.advance(self.test, {}))
        self.assertFalse(state.changes)

    def test_equivalent_replacement_retires_the_previous_modules_write(self):
        self.module.rate = 1
        state = self.track()
        key = ("global", self.name + ".rate")
        site = {"phase": "call", "site": {"file": "pricing.py", "line": 8}}
        self.module.rate = 2
        self.assertTrue(state.advance(self.test, {key: site}))
        replacement = types.ModuleType(self.name)
        replacement.rate = 2
        sys.modules[self.name] = replacement
        swap = RecordedTest("swap", {"order": 2})
        self.assertTrue(state.advance(swap, {}))
        self.assertIs(state.changes[key].test, swap)
        self.assertFalse(state.changes[key].write)
        replacement.rate = 1
        self.assertFalse(state.advance(RecordedTest("restore", {"order": 3}), {}))
        self.assertFalse(state.changes)

    def test_class_replacement_only_retires_the_changed_owner(self):
        def settings(name):
            return type(name, (), {"__module__": self.name, "rate": 1})

        self.module.Tax = settings("Tax")
        self.module.Fee = settings("Fee")
        state = self.track()
        tax = ("class", self.name + ".Tax.rate")
        fee = ("class", self.name + ".Fee.rate")
        site = {"phase": "setup", "site": {"file": "conftest.py", "line": 9}}
        self.module.Tax.rate = self.module.Fee.rate = 2
        self.assertTrue(state.advance(self.test, {tax: site, fee: site}))
        retired = weakref.ref(self.module.Tax)
        self.module.Tax = settings("Tax")
        self.module.Tax.rate = 2
        swap = RecordedTest("swap", {"order": 2})
        self.assertTrue(state.advance(swap, {}))
        self.assertIs(state.changes[tax].test, swap)
        self.assertFalse(state.changes[tax].write)
        self.assertIs(state.changes[fee].test, self.test)
        self.assertEqual(state.changes[fee].write, site)
        gc.collect()
        self.assertIsNone(retired())

    def test_non_string_replacement_key_is_not_compared_or_kept_alive(self):
        class Key:
            __hash__ = object.__hash__

            def __eq__(self, other):
                raise AssertionError("compared an application key")

        self.module.tax = 2
        state = self.track()
        key = Key()
        ref = weakref.ref(key)
        space = vars(self.module)
        space[key] = space.pop("tax")
        self.assertTrue(state.advance(self.test, {}))
        self.assertEqual(state.changes["global", self.name + ".tax"].action, "removed")
        self.assertFalse(state.advance(self.test, {}))
        self.module.tax = space.pop(key)
        del key
        gc.collect()
        self.assertIsNone(ref())
        self.assertFalse(state.advance(self.test, {}))
        self.assertFalse(state.changes)
