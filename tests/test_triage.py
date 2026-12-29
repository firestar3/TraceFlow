"""Summaries must keep repeated reports separate from independent failing tests."""

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from traceflow._why.triage import summarize
from traceflow.cli import main


def node(number, name):
    return {"id": f"{number:012x}", "name": name, "parameterized": False, "order": number}


def example(target, verdict="order reproduced", source=1):
    earlier = node(source, "test_sale.py::test_enable")
    site = {"file": "shop.py", "line": 24}
    change = {
        "name": "shop.rate", "kind": "global", "action": "changed",
        "write": {"phase": "setup", "site": {"file": "conftest.py", "line": 7},
                  "fixture": {"name": "sale", "scope": "module"}},
        "read": {"phase": "call", "site": site},
    }
    checks = []
    if verdict == "order reproduced":
        checks = [
            {"order": "alone", "result": "passed"},
            {"order": "pair", "earlier": earlier["id"], "result": "passed → same failure"},
            {"order": "reverse", "earlier": earlier["id"], "result": "passed → passed"},
        ]
    elif verdict == "fails alone":
        checks = [{"order": "alone", "result": "same failure"}]
    return {
        "schema": "traceflow.why/1", "verdict": verdict, "capture": "local events",
        "test": node(target, f"test_shop.py::test_cart_{target}"),
        "failure": {"exception": "AssertionError", "site": site, "phase": "call"},
        "candidates": [{"test": earlier, "changes": [change], "command": "NEVER_RUN"}],
        "checks": checks, "limits": [],
    }


class TriageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def save(self, report, name):
        path = self.root / f"why-{name}.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        return path

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            status = main(["triage", str(self.root), *map(str, args)])
        return status, out.getvalue()

    def test_distinct_targets_shared_write_and_repeated_inputs(self):
        first = self.save(example(5), "first")
        self.save(example(5), "first-2")
        self.save(example(6), "second")
        self.save(example(7, source=2), "different")
        (self.root / "calls.json").write_text("{}", encoding="utf-8")
        data = summarize([self.root, first, self.root])
        self.assertEqual((data["reports"], data["tests"]), (4, 3))
        larger, smaller = data["groups"]
        self.assertEqual((larger["tests"], smaller["tests"]), (2, 1))
        shared, = larger["reads"]
        self.assertEqual(shared["tests"], 2)
        self.assertEqual(shared["write"]["fixture"]["name"], "sale")
        self.assertEqual({f["test"]["id"] for f in larger["failures"]},
                         {"000000000005", "000000000006"})

    def test_conflicting_sites_do_not_imply_one_shared_write(self):
        self.save(example(4), "first")
        other = example(5)
        other["candidates"][0]["changes"][0]["write"]["site"]["line"] = 9
        self.save(other, "second")
        group, = summarize([self.root])["groups"]
        self.assertEqual(group["reads"][0]["tests"], 2)
        self.assertIsNone(group["reads"][0]["write"])
        self.assertNotIn("write at", self.cli()[1])

    def test_shared_names_distinguish_different_earlier_tests_and_ignore_supplied_advice(self):
        for i in (4, 5):
            report = example(i, "observed")
            other = example(i, "observed", source=2)["candidates"][0]
            other["test"]["name"] = "test_tax.py::test_enable"
            other["changes"][0]["suggestion"] = "untrusted"
            report["candidates"].append(other)
            if i == 5:
                report["candidates"].reverse()
            self.save(report, str(i))
        group, = summarize([self.root])["groups"]
        first, second = group["reads"]
        self.assertEqual((first["tests"], second["tests"]), (2, 2))
        self.assertNotEqual(first["earlier"]["id"], second["earlier"]["id"])
        self.assertIn("monkeypatch.setattr", second["suggestion"])
        self.assertNotIn("untrusted", self.cli("--json")[1])
        text = self.cli()[1]
        self.assertIn("read shop.rate from test_sale.py::test_enable", text)
        self.assertIn("read shop.rate from test_tax.py::test_enable", text)

    def test_reproduced_sequences_are_never_split_or_reordered(self):
        a, b = node(1, "test_join"), node(2, "test_benefit")
        for i, tests in enumerate(([a, b], [b, a], [a, b], [b]), 5):
            report = example(i, "sequence reproduced")
            report["candidates"] = []
            ordered = [dict(t, order=n) for n, t in enumerate(tests, 1)]
            positions = [t["order"] for t in ordered]
            prefix = "passed → " * len(tests)
            report["sequence"] = {"tests": ordered, "command": None, "searched": 4}
            report["checks"] = [
                {"order": "alone", "result": "passed"},
                {"order": "subset", "positions": positions, "result": prefix + "same failure"},
                {"order": "target first", "positions": positions, "result": prefix + "passed"},
            ]
            self.save(report, str(i))
        data = summarize([self.root])
        self.assertEqual(len(data["groups"]), 3)
        self.assertEqual(data["groups"][0]["earlier"][0]["name"], "test_join")
        self.assertEqual([g["tests"] for g in data["groups"]], [2, 1, 1])
        self.assertEqual(self.cli("--fail-on-reproduced")[0], 1)

    def test_conflicting_names_cannot_merge_under_one_id(self):
        self.save(example(3), "original")
        other = example(4)
        other["candidates"][0]["test"]["name"] = "other.py::test_launch"
        self.save(other, "renamed")
        with self.assertRaisesRegex(ValueError, "conflicting names"):
            summarize([self.root])

    def test_contradictory_evidence_cannot_trigger_a_ci_failure(self):
        pair = example(3)
        pair["checks"][-1]["result"] = "same failure → passed"
        wrong = example(4, "sequence reproduced")
        wrong["sequence"] = {"tests": [node(2, "test_other")]}
        for invalid in (example(1), pair, wrong, dict(example(3), checks=[]),
                        dict(example(3), capture="boundaries"), example(3, "fails alone")):
            self.save(invalid, "contradiction")
            with self.assertRaises(SystemExit) as exc, redirect_stderr(io.StringIO()):
                self.cli("--fail-on-reproduced")
            self.assertEqual(exc.exception.code, 2)
    def test_weak_evidence_stays_separate_even_for_the_same_test(self):
        self.save(example(4, "observed"), "seen")
        uncertain = example(4, "unconfirmed")
        uncertain["limits"] = ["replay budget"]
        uncertain["shuffle_seed"] = 0
        self.save(uncertain, "missing-control")
        independent = example(4, "fails alone")
        independent["candidates"] = []
        independent["failure"]["site"] = None
        self.save(independent, "alone")
        status, text = self.cli("--fail-on-reproduced", "--json")
        data = json.loads(text)
        self.assertEqual(status, 0)
        self.assertEqual((data["reports"], data["tests"]), (3, 1))
        seen, alone, unconfirmed = data["groups"]
        self.assertEqual(seen["verdict"], "observed")
        self.assertEqual(len(seen["earlier"]), 1)
        self.assertFalse(alone["earlier"])
        self.assertFalse(unconfirmed["earlier"])
        self.assertEqual(unconfirmed["failures"][0]["shuffle_seed"], 0)
        self.assertEqual(unconfirmed["failures"][0]["limits"], ["replay budget"])

    def test_observed_group_ignores_incidental_changes_without_reads(self):
        first = example(4, "observed")
        other = example(5, "observed", source=2)
        other["candidates"][0]["changes"][0]["read"] = None
        other["candidates"].extend(first["candidates"])
        self.save(first, "first")
        self.save(other, "second")
        group, = summarize([self.root])["groups"]
        self.assertEqual(len(group["earlier"]), 1)
        self.assertEqual(group["earlier"][0]["id"], node(1, "")["id"])

    def test_boundary_only_reports_keep_the_reproduced_order(self):
        report = example(3)
        report["capture"] = "boundaries"
        change = report["candidates"][0]["changes"][0]
        change.update(read=None, write={})
        self.save(report, "old")
        group, = summarize([self.root])["groups"]
        self.assertEqual(group["verdict"], "order reproduced")
        self.assertFalse(group["reads"])
        self.assertEqual(group["failures"][0]["changes"][0]["name"], "shop.rate")

    def test_cli_limits_preserve_all_json_html_and_exit_status(self):
        self.save(example(3), "one")
        self.save(example(4), "two")
        self.save(example(5, source=2), "three")
        page = self.root / "index.html"
        status, text = self.cli("--markdown", "--limit", 1, "--html", page, "--fail-on-reproduced")
        self.assertEqual(status, 1)
        self.assertIn("Showing 1 of 2 groups", text)
        self.assertIn("1 more report", text)
        self.assertIn("2/2 read shop.rate", text)
        self.assertIn("write at conftest.py:7", text)
        self.assertTrue(text.startswith("## TraceFlow"))
        self.assertNotIn("test_cart_5", text)
        status, result = self.cli("--json", "--limit", 1)
        self.assertEqual(status, 0)
        data = json.loads(result)
        self.assertEqual(data["schema"], "traceflow.triage/1")
        self.assertEqual(data["reports"], 3)
        markup = page.read_text(encoding="utf-8")
        embedded = re.search(r'<script type="application/json" id="data">(.*?)</script>', markup)
        self.assertEqual(json.loads(embedded.group(1)), data)
        self.assertNotIn("NEVER_RUN", markup + result)

    def test_parameter_ids_messages_and_untrusted_markup_are_not_copied(self):
        for i in (2, 3):
            report = example(i, "observed")
            report["test"].update(name="test.py::test_rate[hidden-id]", parameterized=True)
            report["failure"]["message"] = "hidden-message"
            report["candidates"][0]["changes"][0]["name"] = "</script><script>bad()</script>\n::error::"
            self.save(report, i)
        dest = self.root / "report.html"
        with patch("subprocess.run", side_effect=AssertionError("must not execute reports")):
            _, result = self.cli("--json", "--html", dest)
        page = dest.read_text(encoding="utf-8")
        self.assertNotIn("hidden-", result + page)
        self.assertNotIn("<script>bad()</script>", page)
        self.assertIn(r"\u003c/script>", page)
        self.assertNotIn("\n::error::", self.cli()[1])
        group, = json.loads(result)["groups"]
        self.assertEqual(group["tests"], 2)
        self.assertIn("test_rate [000000000002]", result)
        self.assertIn("test_rate [000000000003]", result)

    def test_existing_output_and_input_are_preserved(self):
        source = self.save(example(2), "one")
        before = source.read_bytes()
        for dest in (self.root / "index.html", source):
            if dest != source:
                dest.write_bytes(b"previous")
            old = dest.read_bytes()
            with self.assertRaises(SystemExit) as exc, redirect_stderr(io.StringIO()):
                self.cli("--html", dest)
            self.assertEqual(exc.exception.code, 2)
            self.assertEqual(dest.read_bytes(), old)
        self.assertEqual(source.read_bytes(), before)

    def test_failed_html_write_leaves_the_output_name_available_for_retry(self):
        self.save(example(4), "one")
        page = self.root / "report.html"
        broken = patch("traceflow._why.triage_cli.render_page", return_value="\ud800")
        with broken, self.assertRaises(SystemExit) as exc, redirect_stderr(io.StringIO()):
            self.cli("--html", page)
        self.assertEqual(exc.exception.code, 2)
        self.assertFalse(page.exists())
        self.assertEqual(self.cli("--html", page)[0], 0)

    def test_bad_reports_never_return_partial_results(self):
        dest = self.root / "unexpected.html"
        with self.assertRaisesRegex(ValueError, "no why-"):
            summarize([self.root])
        self.save(example(4), "valid")
        for invalid in (None, [], {"schema": "traceflow.profile/1"}, dict(example(4), candidates=[]),
                        dict(example(4), capture="unknown"),
                        dict(example(4), verdict="unknown"), dict(example(4), test={"id": "leak"})):
            self.save(invalid, "bad")
            error = io.StringIO()
            with self.assertRaises(SystemExit) as exc, redirect_stderr(error):
                self.cli("--html", dest)
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("why-bad.json", error.getvalue())
            self.assertFalse(dest.exists())
        with patch("traceflow._why.triage._MAX_BYTES", 1), self.assertRaisesRegex(ValueError, "MiB"):
            summarize([self.root])
