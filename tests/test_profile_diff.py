import json
import tempfile
import unittest
from decimal import Inexact, localcontext
from pathlib import Path

from traceflow._diff import compare
from traceflow._diff_cli import _lines


def profile(first=5000, second=15000):
    return {
        "schema": "traceflow.profile/1", "title": "private input", "interval_ms": 5,
        "duration_us": first + second, "threads": False, "incomplete": False,
        "truncated": False, "limits": [],
        "frames": [{"file": "cart.py", "name": "checkout", "line": 4},
                   {"file": "price.py", "name": "lookup", "line": 7}],
        "stacks": [[0, 1], [0]],
        "samples": [{"end_us": first, "weight_us": first, "line": 8, "thread": 0, "stack": 0},
                    {"end_us": first + second, "weight_us": second, "line": 5, "thread": 0, "stack": 1}],
    }


class ProfileDiffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.before = Path(tmp.name) / "before"
        self.after = Path(tmp.name) / "after"
        self.before.write_text(json.dumps(profile()), encoding="utf-8")

    def diff(self, after, **options):
        self.after.write_text(json.dumps(after), encoding="utf-8")
        return compare(self.before, self.after, **options)

    def test_sample_weights_shares_and_regression_thresholds(self):
        after = profile(10001, 9999)
        after["frames"][1]["line"] = 8
        result = self.diff(after, max_extra_ms=5.001)
        self.assertFalse(result["failed"])
        self.assertEqual(result["schema"], "traceflow.profile-diff/1")
        self.assertEqual(result["after"]["samples"], 2)
        self.assertIn("Few samples", result["warnings"][0])
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn('"calls"', json.dumps(result))
        first, last = result["functions"]
        self.assertEqual(first["name"], "lookup")
        self.assertEqual(first["before"], {"self_ms": 5.0, "samples": 1, "share_pct": 25.0})
        self.assertAlmostEqual(first["after"]["share_pct"], 50.005)
        self.assertEqual(first["caller"], {"filename": "cart.py", "name": "checkout", "extra_self_ms": 5.001})
        self.assertEqual(last["delta_ms"], -5.001)
        result = self.diff(after, max_extra_ms=5)
        self.assertTrue(result["failed"])
        text = "\n".join(_lines(result, 1))
        for snippet in ("Showing 1 of 2", "[over limit: self_ms]", "+5.001 ms from cart.py:checkout()"):
            self.assertIn(snippet, text)

    def test_budget_uses_full_sample_precision_under_application_decimal_context(self):
        with localcontext() as context:
            context.prec = 2
            context.traps[Inexact] = True
            result = self.diff(profile(10001, 9999), max_extra_ms=5)
            self.assertTrue(result["failed"])
            self.assertEqual(context.prec, 2)
            self.assertTrue(context.traps[Inexact])

    def test_sampled_ms_can_exceed_elapsed_time_only_across_threads(self):
        data = profile(10000, 10000)
        data["threads"] = True
        data["duration_us"] = 10000
        data["samples"][1].update(thread=1, end_us=10000)
        self.before.write_text(json.dumps(data), encoding="utf-8")
        data["interval_ms"] = 4
        result = self.diff(data)
        self.assertEqual(result["after"]["elapsed_ms"], 10)
        self.assertEqual(result["after"]["sampled_ms"], 20)
        self.assertEqual(result["after"]["observations"], 1)
        self.assertIn("Different sampling", result["warnings"][-1])
        self.assertEqual([r["delta_ms"] for r in result["functions"]], [0, 0])
        data["samples"][1]["weight_us"] -= 1
        with self.assertRaises(ValueError):
            self.diff(data)

    def test_refuses_mixed_or_partial_comparisons_and_fictitious_call_counts(self):
        exact = {"title": "exact", "calls": [], "truncated": False}
        for data in (exact, dict(profile(), truncated=True), dict(profile(), incomplete=True),
                     dict(profile(), samples=[]), dict(profile(), threads=True), dict(profile(), calls=[])):
            with self.assertRaises(ValueError):
                self.diff(data)
        with self.assertRaisesRegex(ValueError, "requires exact call traces"):
            self.diff(profile(), max_extra_calls=1)

    def test_rejects_overlapping_or_malformed_samples_and_unsafe_labels(self):
        for changes in ({"line": False}, {"thread": -1}, {"thread": 1}, {"end_us": 99999},
                        {"stack": -1}, {"stack": True}, {"stack": 2}, {"weight_us": 15001},
                        {"weight_us": -1}, {"weight_us": float("nan")}):
            data = profile()
            data["samples"][1].update(changes)
            with self.assertRaises(ValueError):
                self.diff(data)
        for field, value in (("name", "unsafe\n::error"), ("file", "../bad.py"),
                             ("line", 0), ("file", "C:/not-relative")):
            data = profile()
            data["frames"][0][field] = value
            with self.assertRaises(ValueError):
                self.diff(data)
        for data in (dict(profile(), stacks=[[0, -1], [0]]), dict(profile(), stacks=[[]]),
                     dict(profile(), frames=None), dict(profile(), interval_ms=float("inf")),
                     dict(profile(), duration_us=10**400)):
            with self.assertRaises(ValueError):
                self.diff(data)
