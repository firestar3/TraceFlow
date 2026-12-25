"""Order discovery must never infer a reproducer from a partial check."""

import random
import unittest
from itertools import combinations
from types import SimpleNamespace
from unittest.mock import patch

from traceflow._why.model import Test as RecordedTest
from traceflow._why.order import reduce_order, shuffle
from traceflow._why.verify import Verifier


def node(number):
    name = "test_cart.py::test_" + str(number)
    return RecordedTest(name, {"order": number, "id": str(number), "name": name, "file": "test_cart.py"})


class OrderTests(unittest.TestCase):
    def test_shuffle_keeps_groups_and_does_not_reseed_user_code(self):
        items = []
        for module in ("a", "b", "c"):
            for cls in ("TestA", "TestB"):
                parent = SimpleNamespace(nodeid=module + ".py::" + cls)
                for n in range(5):
                    items.append(SimpleNamespace(parent=parent, nodeid=parent.nodeid + "::test_" + str(n)))
        before = random.getstate()
        shuffle(items, 42)
        order = [item.nodeid for item in items]
        for step in (5, 10):
            for i in range(0, len(items), step):
                groups = {s.rsplit("::", step // 5)[0] for s in order[i:i + step]}
                self.assertEqual(len(groups), 1)
        subset = items[::2][::-1]
        shuffle(subset, 42)
        self.assertEqual([item.nodeid for item in subset], order[::2])
        self.assertEqual(random.getstate(), before)

    def test_removes_noise_without_reordering_and_stops_on_request(self):
        original = tuple(range(64))
        needed = (3, 18, 44)
        self.assertEqual(reduce_order(original, lambda tests: all(n in tests for n in needed)), needed)
        self.assertEqual(reduce_order(original, lambda tests: None), original)
        self.assertEqual(reduce_order(original, lambda tests: False), original)
        self.assertEqual(reduce_order(original, lambda tests: 15 in tests and 23 not in tests
                                      or 15 in tests and 26 in tests), (15,))

    def test_full_window_with_one_or_two_required_predecessors(self):
        original = tuple(range(64))

        def search(needed, budget):
            # Reserve the target alone, full prefix and target-first check.
            tried = {}

            def replay(order):
                if order not in tried:
                    if len(tried) >= budget - 3:
                        return None
                    tried[order] = all(n in order for n in needed)
                return tried[order]

            best = reduce_order(original, replay)
            self.assertTrue(tried[best])
            self.assertEqual(best, tuple(sorted(set(best))))
            return best

        for n in original:
            self.assertLessEqual(len(search((n,), 9)), 6)
            self.assertEqual(search((n,), 13), (n,))
        for pair in combinations(original, 2):
            self.assertLessEqual(len(search(pair, 16)), 6)
            self.assertEqual(search(pair, 24), pair)

    def test_retries_a_removal_when_other_steps_no_longer_mask_the_failure(self):
        def reproduces(order):
            return 1 in order and 3 in order and (2 not in order or 0 in order)

        self.assertEqual(reduce_order((0, 1, 2, 3), reproduces), (1, 3))

    def verify(self, results, budget=9):
        config = SimpleNamespace(rootpath=".", inipath=None, invocation_params=SimpleNamespace(dir="."),
                                 getoption=lambda name, default=None: default)
        verifier = Verifier(config)
        verifier.remaining = budget
        report = {"checks": [], "candidates": [], "limits": []}
        answers = iter(results)

        def run(failure, *tests):
            self.assertGreater(verifier.remaining, 0)
            verifier.remaining -= 1
            return next(answers)

        with patch.object(verifier, "_run", side_effect=run):
            verifier.verify(node(3), {}, [], report, (node(1), node(2)))
        return report

    def test_never_confirms_an_inconclusive_or_wrong_control(self):
        pair = "passed → passed → same failure"
        for control in ("timed out", "inconclusive", "passed → passed → different failure",
                        "same failure → passed → passed"):
            report = self.verify(["passed", pair, control], 3)
            self.assertEqual(report["verdict"], "unconfirmed")
            self.assertNotIn("sequence", report)
        for result in ("passed → passed → different failure", "passed → same failure → passed",
                       "timed out", "inconclusive"):
            report = self.verify(["passed", result])
            self.assertEqual(report["verdict"], "unconfirmed")
            self.assertNotIn("sequence", report)

    def test_insufficient_budget_does_not_claim_success(self):
        report = self.verify(["passed"], 2)
        self.assertEqual(report["verdict"], "unconfirmed")
        self.assertEqual(report["limits"], ["replay budget"])
        self.assertEqual(len(report["checks"]), 1)
        self.assertEqual(self.verify(["same failure"])["verdict"], "fails alone")
