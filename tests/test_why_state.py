"""Boundary tracking must leave the observed program alone."""

import functools
import gc
import os
import sys
import types
import unittest
import weakref
from pathlib import Path
from unittest import mock

from traceflow._why.model import Sources, command
from traceflow._why.model import Test as RecordedTest
from traceflow._why.state import State


def test_ref(index):
    name = f"tests/test_demo.py::test_{index}"
    return RecordedTest(name, {"name": name, "order": index, "file": "tests/test_demo.py"})


test_ref.__test__ = False


class StateTests(unittest.TestCase):
    def setUp(self):
        self.name = "_traceflow_example_module"
        self.module = types.ModuleType(self.name)
        self.module.__file__ = __file__
        self.module.Options = type("Options", (), {"__module__": self.name})
        sys.modules[self.name] = self.module
        self.addCleanup(sys.modules.pop, self.name)
        self.sources = Sources(Path(__file__).parent)

    def track(self):
        return State(self.sources, [self.name], ["TF_STATE_EXAMPLE"])

    def test_same_size_import_starts_a_baseline_then_tracks_changes(self):
        name = self.name + ".late"
        late = types.ModuleType(name)
        late.ready = False
        unrelated = "_traceflow_discarded"
        sys.modules[unrelated] = types.ModuleType(unrelated)
        self.addCleanup(sys.modules.pop, unrelated, None)
        state = self.track()
        count = len(sys.modules)
        del sys.modules[unrelated]
        sys.modules[name] = late
        self.addCleanup(sys.modules.pop, name)
        self.assertEqual(len(sys.modules), count)
        self.assertFalse(state.advance(test_ref(1), {}))
        late.ready = True
        self.assertTrue(state.advance(test_ref(2), {}))
        self.assertEqual(state.changes["global", name + ".ready"].test.public["order"], 2)

    def test_rebinding_a_class_retires_its_original_namespace(self):
        original = self.module.Options
        original.limit = 1
        state = self.track()
        self.module.Options = type("Options", (), {"__module__": self.name, "limit": 2})
        self.assertTrue(state.advance(test_ref(1), {}))
        key = ("class", self.name + ".Options.limit")
        self.assertEqual(state.changes[key].action, "changed")
        original.limit = 3
        self.assertFalse(state.advance(test_ref(2), {}))
        self.module.Options.limit = 4
        self.assertTrue(state.advance(test_ref(3), {}))
        self.assertEqual(state.changes[key].test.public["order"], 3)
        original.limit = 1
        self.module.Options = original
        state.advance(test_ref(4), {})
        self.assertEqual(state.changes, {})

    def test_mutable_values_keep_separate_baselines_across_module_and_class(self):
        self.module.data = []
        self.module.Options.index = {}
        state = self.track()
        self.module.data.append(1)
        self.module.Options.index["item"] = 1
        state.advance(test_ref(1), {})
        self.module.data.append(2)
        state.advance(test_ref(2), {})
        self.assertEqual(state.changes["global", self.name + ".data"].test.public["order"], 2)
        self.assertEqual(state.changes["class", self.name + ".Options.index"].test.public["order"], 1)
        self.module.data.clear()
        self.module.Options.index.clear()
        state.advance(test_ref(3), {})
        self.assertEqual(state.changes, {})

    def test_module_swap_tracks_new_bindings_and_retires_old_classes(self):
        self.module.flag = 1
        self.module.Options.limit = 10
        state = self.track()
        replacement = types.ModuleType(self.name)
        replacement.flag = 2
        replacement.Options = type("Options", (), {"__module__": self.name, "limit": 20})
        sys.modules[self.name] = replacement
        with mock.patch.object(state, "discover", wraps=state.discover) as discover:
            self.assertTrue(state.advance(test_ref(1), {}))
            discover.assert_not_called()
        self.assertIn(("global", self.name + ".flag"), state.changes)
        key = ("class", self.name + ".Options.limit")
        self.assertEqual(state.changes[key].action, "changed")
        self.module.Options.limit = 11
        self.assertFalse(state.advance(test_ref(2), {}))
        replacement.Options.limit = 30
        self.assertTrue(state.advance(test_ref(3), {}))
        self.assertEqual(state.changes[key].test.public["order"], 3)
        self.module.Options.limit = 10
        sys.modules[self.name] = self.module
        state.advance(test_ref(4), {})
        self.assertEqual(state.changes, {})

    def test_module_removal_and_return_preserve_the_original_baseline(self):
        self.module.Options.limit = 10
        state = self.track()
        del sys.modules[self.name]
        try:
            state.advance(test_ref(1), {})
            key = ("class", self.name + ".Options.limit")
            self.assertEqual(state.changes[key].action, "removed")
            self.module.Options.limit = 11
            self.assertFalse(state.advance(test_ref(2), {}))
        finally:
            sys.modules[self.name] = self.module
        state.advance(test_ref(3), {})
        self.assertEqual(state.changes[key].test.public["order"], 3)
        self.module.Options.limit = 10
        state.advance(test_ref(4), {})
        self.assertEqual(state.changes, {})

    def test_initial_import_is_quiet_and_module_replacement_does_not_run_descriptors(self):
        class Meta(type):
            @property
            def __dict__(cls):
                raise AssertionError("inspected a metaclass property")

        name = self.name + ".sub"
        state = self.track()
        module = types.ModuleType(name)
        module.Options = Meta("Options", (), {"__module__": name, "limit": 10})
        sys.modules[name] = module
        self.addCleanup(sys.modules.pop, name)
        self.assertFalse(state.advance(test_ref(1), {}))
        sys.modules[name] = types.ModuleType(name)
        self.assertTrue(state.advance(test_ref(2), {}))
        self.assertEqual(state.changes["class", name + ".Options.limit"].action, "removed")
        sys.modules[name] = module
        state.advance(test_ref(3), {})
        self.assertEqual(state.changes, {})

    def test_container_type_changes_and_large_integers(self):
        for original, replacement in (([], set()), (set(), []), (0, sys.hash_info.modulus)):
            with self.subTest(original=original):
                self.module.setting = original
                state = self.track()
                self.module.setting = replacement
                self.assertTrue(state.advance(test_ref(1), {}))
                self.assertIn(("global", self.name + ".setting"), state.changes)
                self.module.setting = original
                state.advance(test_ref(2), {})
                self.assertEqual(state.changes, {})

    def test_unchanged_intermediate_then_restored_removes_writer(self):
        self.module.count = 0
        state = self.track()
        self.module.count = 1
        state.advance(test_ref(1), {})
        state.advance(test_ref(2), {})
        self.assertEqual(state.candidates({}, test_ref(3))[0][0].nodeid, test_ref(1).nodeid)
        self.module.count = 2
        state.advance(test_ref(3), {})
        self.assertEqual(state.candidates({}, test_ref(4))[0][0].nodeid, test_ref(3).nodeid)
        self.module.count = 0
        state.advance(test_ref(4), {})
        self.assertEqual(state.changes, {})

    def test_container_class_cache_and_unreleased_mock(self):
        self.module.items = []
        self.module.registry = {}
        self.module.flags = set()
        self.module.read = functools.lru_cache()(lambda x: x)
        self.module.query = lambda: False
        state = self.track()
        self.module.items.append(5)
        self.module.flags.add("new")
        self.module.registry["entry"] = object()
        self.module.Options._name = "new"
        self.module.read(1)
        with mock.patch.object(self.module, "query"):
            state.advance(test_ref(1), {})
            changes = {k[1].split(".")[-1]: v.kind for k, v in state.changes.items()}
            self.assertEqual(changes, {"items": "global", "flags": "global", "registry": "global",
                                        "_name": "class", "read": "cache", "query": "mock"})
        self.module.items.clear()
        self.module.flags.clear()
        self.module.registry.clear()
        self.module.read.cache_clear()
        del self.module.Options._name
        state.advance(test_ref(2), {})
        self.assertEqual(state.changes, {})

    def test_environment_allowlist_value_change_deletion_restoration(self):
        name = "TF_STATE_EXAMPLE"
        with mock.patch.dict(os.environ, {name: "before"}):
            state = self.track()
            os.environ["TF_STATE_UNRELATED"] = "ignore"
            os.environ[name] = "after"
            state.advance(test_ref(1), {})
            self.assertEqual(list(state.changes), [("env", name)])
            self.assertEqual(state.changes["env", name].action, "changed")
            del os.environ[name]
            state.advance(test_ref(2), {})
            self.assertEqual(state.changes["env", name].action, "removed")
            os.environ[name] = "before"
            state.advance(test_ref(3), {})
            self.assertEqual(state.changes, {})

    def test_mock_detection_does_not_call_a_replacement_modules_getattr(self):
        def unexpected_lookup(name):
            raise AssertionError(name)

        replacement = types.ModuleType("unittest.mock")
        replacement.__getattr__ = unexpected_lookup
        state = self.track()
        with mock.patch.dict(sys.modules, {"unittest.mock": replacement}):
            self.module.client = object()
            self.assertTrue(state.advance(test_ref(1), {}))
            self.assertEqual(state.changes["global", self.name + ".client"].kind, "global")

    def test_started_patch_outside_project_is_removed_on_stop(self):
        state = self.track()
        patcher = mock.patch.object(os, "getpid", return_value=100)
        patcher.start()
        try:
            state.advance(test_ref(1), {})
            self.assertIn(("mock", "os.getpid"), state.changes)
        finally:
            patcher.stop()
        state.advance(test_ref(2), {})
        self.assertEqual(state.changes, {})

    def test_traceback_hint_can_prioritize_a_replay_without_claiming_a_read(self):
        state = self.track()
        self.module.region = "first"
        state.advance(test_ref(1), {})
        self.module.unrelated = "other"
        state.advance(test_ref(2), {})
        candidates = state.candidates({}, test_ref(3), {"region"})
        self.assertEqual(candidates[0][0].public["order"], 1)
        self.assertIsNone(candidates[0][1][0]["read"])

    def test_observed_read_ranks_above_more_recent_unrelated_change(self):
        state = self.track()
        self.module.a = True
        state.advance(test_ref(1), {})
        self.module.b = True
        state.advance(test_ref(2), {})
        reads = {("global", self.name + ".a"): {"phase": "call"}}
        candidates = state.candidates(reads, test_ref(3))
        self.assertEqual([c[0].public["order"] for c in candidates], [1, 2])
        self.assertEqual(candidates[0][1][0]["read"], {"phase": "call"})
        self.assertIsNone(candidates[1][1][0]["read"])

    def test_no_user_repr_eq_or_iteration_and_no_retained_app_object(self):
        class Trap(list):
            def fail(self, *args):
                raise AssertionError("user method called")
            __repr__ = __eq__ = __iter__ = __len__ = __hash__ = fail
        self.module.obj = Trap()
        self.module.items = [self.module.obj]
        ref = weakref.ref(self.module.obj)
        state = self.track()
        self.module.obj = None
        self.module.items.clear()
        state.advance(test_ref(1), {})
        gc.collect()
        self.assertIsNone(ref())
        self.assertEqual(len(state.changes), 2)

    def test_command_omitted_for_unsafe_or_parametrized_node_ids(self):
        self.assertEqual(command(test_ref(1), test_ref(2)),
                         "python -m pytest tests/test_demo.py::test_1 tests/test_demo.py::test_2")
        for name in ("-k", "t.py::test[secret]", "t.py::test&who", "a b.py::test", "a\nb", "a$pwd"):
            self.assertIsNone(command(RecordedTest(name, {"file": "t.py"}), test_ref(2)))

    def test_out_of_project_sources_are_omitted(self):
        self.assertEqual(self.sources.relative(__file__), "test_why_state.py")
        self.assertIsNone(self.sources.relative(str(Path(__file__).parents[1] / "private.py")))
        self.assertIsNone(self.sources.relative(str(Path(__file__).parent / ".venv" / "lib.py")))
        self.assertIsNone(self.sources.relative("<string>"))
