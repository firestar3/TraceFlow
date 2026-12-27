import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Inexact, localcontext
from pathlib import Path

from traceflow._diff import compare
from traceflow._diff_cli import main as diff_main


def call(name="lookup", depth=0, duration=1, own=None, **fields):
    return dict({
        "name": name, "depth": depth, "filename": "app.py", "lineno": 12,
        "duration_ms": duration, "self_ms": duration if own is None else own,
        "exception": None,
    }, **fields)


def save(path, calls, **fields):
    data = {"title": "example", "truncated": False, "calls": calls}
    data.update(fields)
    path.write_text(json.dumps(data), encoding="utf-8")


class DiffTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.before = Path(directory.name) / "before.json"
        self.after = Path(directory.name) / "after.json"
        save(self.before, [call()])
        save(self.after, [call()])

    def diff(self, **limits):
        return compare(self.before, self.after, **limits)

    def test_ascii_output_preserves_the_budget_exit_status(self):
        save(self.after, [call("café")])
        raw = io.BytesIO()
        args = [str(self.before), str(self.after), "--fail-on-extra-calls", "0"]
        with io.TextIOWrapper(raw, encoding="ascii", write_through=True) as stream, redirect_stdout(stream):
            self.assertEqual(diff_main(args), 1)
            self.assertIn(r"caf\xe9()", raw.getvalue().decode("ascii"))

    def test_shifted_lines_recursion_and_multiple_roots(self):
        save(self.after, [
            call(duration=6, own=4, lineno=20),
            call(depth=1, duration=2, lineno=20, exception="LookupError"),
            call(duration=3, lineno=20, locals={"user": "private"}),
        ], title="private")
        diff = self.diff()
        self.assertEqual(diff, {
            "before": {"calls": 1, "duration_ms": 1, "exceptions": 0},
            "after": {"calls": 3, "duration_ms": 9, "exceptions": 1},
            "functions": [{
                "filename": "app.py", "name": "lookup",
                "before": {"calls": 1, "self_ms": 1, "exceptions": 0},
                "after": {"calls": 3, "self_ms": 9, "exceptions": 1},
                "caller": {"filename": "app.py", "name": "lookup", "extra_calls": 1},
                "regressions": [],
            }],
            "failed": False,
        })
        self.assertNotIn("private", json.dumps(diff, allow_nan=False))

    def test_added_and_removed_functions_in_distinct_files(self):
        save(self.before, [call(filename="old/app.py")])
        save(self.after, [call(filename="new/app.py")])
        added, removed = self.diff(max_extra_calls=0)["functions"]
        zero = {"calls": 0, "self_ms": 0, "exceptions": 0}
        self.assertEqual(added["filename"], "new/app.py")
        self.assertEqual(added["before"], zero)
        self.assertEqual(added["regressions"], ["calls"])
        self.assertIsNone(added["caller"])
        self.assertEqual(removed["filename"], "old/app.py")
        self.assertEqual(removed["after"], zero)
        self.assertEqual(removed["regressions"], [])

    def test_caller_uses_largest_direct_increase_across_siblings(self):
        def workload(count):
            return ([call("main", 0, count + 5, 0), call("read", 1, 4, 0)]
                    + [call("lookup", 2)] * 4
                    + [call("write", 1, count + 1, 1)]
                    + [call("lookup", 2)] * count)

        save(self.before, workload(1))
        save(self.after, workload(3))
        first = self.diff()["functions"][0]
        self.assertEqual(first["name"], "lookup")
        self.assertEqual(first["caller"], {
            "filename": "app.py", "name": "write", "extra_calls": 2,
        })

    def test_limits_are_inclusive_per_function_and_violation_sorts_first(self):
        save(self.after, [call(duration=2), call(duration=2)] + [call("fast", duration=0)] * 5)
        self.assertFalse(self.diff(max_extra_calls=5, max_extra_ms=3)["failed"])
        diff = self.diff(max_extra_ms=2)
        self.assertTrue(diff["failed"])
        self.assertEqual(diff["functions"][0]["regressions"], ["self_ms"])
        self.assertEqual(diff["functions"][1]["regressions"], [])
        diff = self.diff(max_extra_calls=0, max_extra_ms=0)
        self.assertEqual(diff["functions"][1]["regressions"], ["calls", "self_ms"])

    def test_decimal_limit_equality_is_not_a_regression(self):
        save(self.before, [call(duration=0)])
        save(self.after, [call(duration=0.1), call(duration=0.2)])
        diff = self.diff(max_extra_ms=0.3)
        self.assertFalse(diff["failed"])
        self.assertEqual(diff["after"]["duration_ms"], 0.3)
        self.assertEqual(diff["functions"][0]["after"]["self_ms"], 0.3)
        self.assertTrue(self.diff(max_extra_ms=0.299999)["failed"])
        save(self.before, [call(duration=0.3)])
        self.assertFalse(self.diff(max_extra_ms=0)["failed"])

    def test_application_decimal_precision_cannot_change_a_budget_verdict(self):
        save(self.before, [call(duration=15)])
        save(self.after, [call(duration=15.123)])
        with localcontext() as context:
            context.prec = 3
            context.traps[Inexact] = True
            self.assertTrue(self.diff(max_extra_ms=0.1)["failed"])
            self.assertFalse(self.diff(max_extra_ms=0.123)["failed"])
            self.assertEqual(context.prec, 3)
            self.assertFalse(context.flags[Inexact])

    def test_empty_recordings_only_allowed_without_limits(self):
        for path in (self.after, self.before):
            save(path, [])
            with self.assertRaisesRegex(ValueError, "empty"):
                self.diff(max_extra_calls=0)
            with self.assertRaisesRegex(ValueError, "empty"):
                self.diff(max_extra_ms=1)
            self.assertFalse(self.diff()["failed"])
        self.assertEqual(self.diff()["functions"], [])

    def test_rejects_incomplete_or_truncated_inputs(self):
        for path in (self.before, self.after):
            for flag in ("truncated", "incomplete"):
                save(path, [call()], **{flag: True})
                with self.assertRaisesRegex(ValueError, flag):
                    self.diff(max_extra_calls=10)
            save(path, [call()])

    def test_bad_reports_dont_echo_input(self):
        for payload in (b"\xff", b"{private", b"null", b"[]", b'{"calls":[]}',
                        b'{"calls":"private","truncated":false}',
                        b'{"calls":[],"truncated":true,"truncated":false}',
                        b'{"calls":[],"truncated":0}'):
            self.after.write_bytes(payload)
            with self.assertRaisesRegex(ValueError, "after") as error:
                self.diff()
            self.assertNotIn("private", str(error.exception))
        with self.assertRaisesRegex(ValueError, "before"):
            compare(self.before.with_name("missing.json"), self.after)

    def test_rejects_missing_fields_bad_depths_and_invalid_values(self):
        bad_calls = [[], None, call(depth=1), call(depth=-1), call(depth=False),
                     call(lineno=0), call(lineno=True), call(exception=[]), call(own=2),
                     call(name="private\nPASS"), call(name="\x1b[0m"), call(name={}),
                     call(filename="\u202eapp.py"), call(filename="/private/app.py"),
                     call(filename="../app.py"), call(filename="C:/private/app.py")]
        for field in call():
            missing = call()
            del missing[field]
            bad_calls.append(missing)
        for field in ("duration_ms", "self_ms"):
            for value in (-1, float("nan"), float("inf"), 10**500, "1", True):
                bad_calls.append(call(**{field: value}))
        for item in bad_calls:
            with self.subTest(call=item):
                save(self.after, [item])
                with self.assertRaisesRegex(ValueError, "call 1") as error:
                    self.diff()
                self.assertNotIn("private", str(error.exception))
        save(self.after, [call(), call(depth=2)])
        with self.assertRaisesRegex(ValueError, "call 2"):
            self.diff()

    def test_total_duration_must_be_finite(self):
        save(self.after, [call(duration=1e308), call(duration=1e308)])
        with self.assertRaisesRegex(ValueError, "overflow"):
            self.diff()

    def test_rejects_invalid_limits(self):
        for limit in (-1, True, "1", float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                self.diff(max_extra_calls=limit)
            with self.assertRaises(ValueError):
                self.diff(max_extra_ms=limit)
