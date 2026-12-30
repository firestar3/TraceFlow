"""A cached namespace must still reflect the bindings present after teardown."""

import gc
import sys
import types
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch

from traceflow._why.model import Sources
from traceflow._why.model import Test as RecordedTest
from traceflow._why.state import _MAX_BINDINGS, State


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

    def test_class_move_without_rebinding_changes_the_index(self):
        prefix = self.name + ".Policy"
        for original, other in ((self.name, "outside"), ("outside", self.name)):
            with self.subTest(owner=original):
                policy = type("Policy", (), {"__module__": original, "rate": 1})
                self.module.Policy = policy
                state = self.track()
                revision = state.revision
                policy.__module__ = other
                state.advance(self.test, {})
                self.assertEqual(prefix in state.namespaces, other == self.name)
                self.assertGreater(state.revision, revision)
                policy.__module__ = original
                state.advance(self.test, {})
                self.assertEqual(prefix in state.namespaces, original == self.name)
                self.assertFalse(state.changes)

    def test_class_and_mutable_lookups_skip_colliding_keys(self):
        calls = []

        class Key:
            def __init__(self, name):
                self.name = name

            def __hash__(self):
                return hash(self.name)

            def __eq__(self, other):
                calls.append(self.name)
                return False

        namespace = vars(self.module)
        namespace[Key("registry")] = namespace[Key("Policy")] = None
        values = self.module.registry = []
        policy = self.module.Policy = type("Policy", (), {"__module__": self.name, "limit": 0})
        calls.clear()
        state = self.track()
        self.assertFalse(state.advance(self.test, {}))
        values.append(1)
        policy.limit = 1
        self.assertTrue(state.advance(self.test, {}))
        self.assertEqual(set(state.changes), {
            ("global", self.name + ".registry"),
            ("class", self.name + ".Policy.limit"),
        })
        self.assertFalse(calls)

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

    def test_recycled_class_address_does_not_remove_live_settings(self):
        self.check_recycled_class()

    def test_cached_helpers_do_not_hide_a_recycled_class_address(self):
        def price():
            return 0

        for n in range(80):
            setattr(self.module, f"price_{n}", price)
        self.check_recycled_class()

    def check_recycled_class(self):
        def policy(rate):
            return type("Policy", (), {"__module__": self.name, "rate": rate})

        self.module.Policy = policy(1)
        self.module.active = False
        address = id(self.module.Policy)
        state = self.track()
        self.module.active = True
        self.assertTrue(state.advance(self.test, {}))
        prefix = self.name + ".Policy"
        name = "global", prefix
        setting = "class", prefix + ".rate"
        site = {"phase": "call", "site": {"file": "pricing.py", "line": 9}}

        def identity(obj):
            return address if obj is self.module.Policy else id(obj)

        with patch("traceflow._why.state.id", identity, create=True):
            for n, rate in enumerate((7, 7, 1), 2):
                previous = weakref.ref(self.module.Policy)
                self.module.Policy = None
                gc.collect()
                self.assertIsNone(previous())
                self.module.Policy = policy(rate)
                test = RecordedTest("swap", {"order": n})
                revision = state.revision
                self.assertTrue(state.advance(test, {setting: site}))
                self.assertGreater(state.revision, revision)
                self.assertIs(state.namespaces[prefix](), self.module.Policy)
                self.assertIs(state.changes[name].test, test)
                if rate == 1:
                    self.assertNotIn(setting, state.changes)
                else:
                    self.assertEqual(state.changes[setting].action, "changed")
                    self.assertIs(state.changes[setting].test, test)
                    self.assertFalse(state.changes[setting].write)
                self.assertFalse(state.advance(test, {}))
            self.module.Policy.rate = 8
            self.assertTrue(state.advance(self.test, {setting: site}))
            self.assertEqual(state.changes[setting].write, site)

    def test_restoring_a_live_class_does_not_compare_or_hash_it(self):
        class Meta(type):
            def __eq__(cls, other):
                raise AssertionError("compared an application class")

            def __hash__(cls):
                raise AssertionError("hashed an application class")

        original = self.module.Policy = Meta("Policy", (), {"__module__": self.name})
        state = self.track()
        self.module.Policy = Meta("Policy", (), {"__module__": self.name})
        self.assertTrue(state.advance(self.test, {}))
        self.module.Policy = original
        self.assertFalse(state.advance(self.test, {}))
        self.assertFalse(state.changes)

    def test_recycled_module_alias_refreshes_the_index(self):
        self.module.cfg = types.ModuleType("prices")
        previous = weakref.ref(self.module.cfg)
        address = id(self.module.cfg)
        state = self.track()
        revision = state.revision
        self.module.cfg = types.ModuleType("prices")
        gc.collect()
        self.assertIsNone(previous())

        def identity(obj):
            return address if obj is self.module.cfg else id(obj)

        with patch("traceflow._why.state.id", identity, create=True):
            self.assertTrue(state.advance(self.test, {}))
            self.assertGreater(state.revision, revision)
            self.assertFalse(state.advance(self.test, {}))
        self.assertEqual(list(state.changes), [("global", self.name + ".cfg")])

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

    def test_pytest_rewrite_aliases_do_not_hide_a_replaced_function(self):
        space = vars(self.module)
        space["@py_builtins"] = sys.modules["builtins"]
        space["@pytest_ar"] = types.ModuleType("rewrite")
        self.module.read = lambda: 1
        state = self.track()
        revision = state.revision
        space["@pytest_ar"] = types.ModuleType("another_rewrite")
        self.assertFalse(state.advance(self.test, {}))
        self.assertEqual(state.revision, revision)
        self.module.read = lambda: 2
        self.assertTrue(state.advance(self.test, {}))
        self.assertGreater(state.revision, revision)
        self.assertEqual(list(state.changes), [("global", self.name + ".read")])

    def test_dictionary_tracks_keys_and_their_associated_values(self):
        first, second = object(), object()
        registry = self.module.registry = {"a": first, "b": second}
        state = self.track()
        registry.update(a=second, b=first)
        self.assertTrue(state.advance(self.test, {}))
        registry.update(a=first, b=second)
        self.assertFalse(state.advance(self.test, {}))
        self.assertFalse(state.changes)
        registry["c"] = registry.pop("b")
        self.assertTrue(state.advance(self.test, {}))

    def test_same_names_track_type_changes_and_mutations_together(self):
        self.module.code = "free"
        self.module.rates = [1]
        self.module.total = 0
        state = self.track()
        self.module.code = {"coupon": 1}
        self.module.rates.append(2)
        self.module.total = lambda: 10
        self.assertTrue(state.advance(self.test, {}))
        for attr in ("code", "rates", "total"):
            self.assertIn(("global", self.name + "." + attr), state.changes)

        second = RecordedTest("second", {"order": 2})
        self.module.code["coupon"] = 2
        self.module.total = 0
        self.assertTrue(state.advance(second, {}))
        self.assertNotIn(("global", self.name + ".total"), state.changes)
        self.assertIs(state.changes["global", self.name + ".rates"].test, self.test)
        self.assertIs(state.changes["global", self.name + ".code"].test, second)

        self.module.rates = [1]
        self.module.code = "free"
        self.assertFalse(state.advance(second, {}))
        self.assertFalse(state.changes)

    def test_intermediate_snapshot_does_not_replace_the_last_test_boundary(self):
        self.module.fee = self.module.tax = 0
        state = self.track()
        self.module.fee = 1
        state.snapshot()
        self.module.tax = 2
        self.assertTrue(state.advance(self.test, {}))
        self.assertEqual(set(state.changes), {
            ("global", self.name + ".fee"),
            ("global", self.name + ".tax"),
        })

    def test_a_reused_list_address_cannot_trigger_application_length_checks(self):
        class Replacement:
            def __len__(self):
                raise AssertionError("called user __len__")

        self.module.items = []
        state = self.track()
        address = id(self.module.items)
        replacement = self.module.items = Replacement()

        def identity(obj):
            return address if obj is replacement else id(obj)

        with patch("traceflow._why.state.id", identity, create=True):
            self.assertTrue(state.advance(self.test, {}))
            self.assertFalse(state.advance(self.test, {}))
        self.assertEqual(list(state.changes), [("global", self.name + ".items")])

    def test_helper_cache_detects_function_changes_and_rechecks_class_ownership(self):
        def quote():
            return 1

        for index in range(80):
            setattr(self.module, f"quote_{index}", quote)
        self.module.fee = 0
        self.module.history = []
        self.module.Policy = type("Policy", (), {"__module__": self.name, "fee": 0})
        state = self.track()
        revision = state.revision
        for fee in (1, 2, 3):
            self.module.fee = fee
            self.module.history.append(fee)
            self.assertTrue(state.advance(self.test, {}))
            self.assertEqual(state.revision, revision)
        self.assertEqual(set(state.changes), {
            ("global", self.name + ".fee"),
            ("global", self.name + ".history"),
        })
        self.module.fee = 0
        self.module.Policy.__module__ = "another"
        self.assertTrue(state.advance(self.test, {}))
        self.assertNotIn(self.name + ".Policy", state.namespaces)
        self.assertGreater(state.revision, revision)
        revision = state.revision
        self.module.quote_79 = lambda: 2
        self.assertTrue(state.advance(self.test, {}))
        self.assertIn(("global", self.name + ".quote_79"), state.changes)
        self.assertGreater(state.revision, revision)

    def test_binding_limit_does_not_rehash_application_keys(self):
        class Key:
            calls = 0

            def __hash__(self):
                self.calls += 1
                return object.__hash__(self)

        key = Key()
        space = vars(self.module)
        space[key] = None
        self.module.first = 1
        space.update((f"setting_{i}", None) for i in range(_MAX_BINDINGS))
        self.module.last = 1
        calls = key.calls
        state = self.track()
        self.assertIn("binding limit", state.limits)
        self.module.last = 2
        self.assertFalse(state.advance(self.test, {}))
        self.module.first = 2
        self.assertTrue(state.advance(self.test, {}))
        self.assertEqual(list(state.changes), [("global", self.name + ".first")])
        self.assertEqual(key.calls, calls)
