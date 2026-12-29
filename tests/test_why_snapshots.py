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
