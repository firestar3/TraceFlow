"""Exercise the public command in fresh interpreters, outside the repository."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

import traceflow


class TraceCommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "my project"
        self.project.mkdir()
        self.script = self.project / "main.py"
        self.report = self.root / "trace.json"

    def write_script(self, source):
        self.script.write_text(textwrap.dedent(source), encoding="utf-8")

    def cli(self, *args, status=0):
        # Use the same package as the parent, including when testing a wheel.
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        env["PYTHONPATH"] = str(Path(traceflow.__file__).resolve().parents[1])
        result = subprocess.run(
            [sys.executable, "-m", "traceflow", *map(str, args)],
            cwd=str(self.root), env=env, capture_output=True,
            encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def test_version_and_demo(self):
        self.assertIn(traceflow.__version__, self.cli("--version").stdout)
        result = self.cli("--summary", "--json", "trace.json", "--demo")
        self.assertIn("self", result.stderr.lower())
        self.assertTrue(json.loads(self.report.read_text(encoding="utf-8"))["calls"])

    def test_script_arguments_imports_and_streams(self):
        (self.project / "helper.py").write_text("def sibling(): return 7\n", encoding="utf-8")
        self.write_script("""
            import sys
            from helper import sibling
            def calculate():
                return sibling()
            if __name__ == "__main__":
                print(calculate(), *sys.argv[1:])
        """)
        result = self.cli(self.script, "--html", "two words")
        self.assertEqual(result.stdout, "7 --html two words\n")
        self.assertIn("calculate", result.stderr)
        self.assertNotIn("sibling", result.stderr)
        self.assertIn("sibling", self.cli("--root", self.project, self.script).stderr)

    def test_combined_reports_show_calls_without_values(self):
        self.write_script("""
            import os
            os.chdir("my project")

            def lookup(key):
                return "private-result"
            def request():
                return lookup("private-key")
            request()
        """)
        result = self.cli("--json", "trace.json", "--html", "trace.html",
                          self.script.relative_to(self.root))
        raw = self.report.read_text(encoding="utf-8")
        html = (self.root / "trace.html").read_text(encoding="utf-8")
        self.assertIn("lookup", html)
        self.assertNotIn("private-", result.stderr + raw + html)
        data = json.loads(raw)
        self.assertFalse(data["truncated"])
        calls = data["calls"]
        self.assertEqual(
            [(c["name"], c["depth"]) for c in calls], [("request", 0), ("lookup", 1)]
        )
        for call in calls:
            self.assertEqual(call["filename"], "main.py")
            self.assertGreater(call["lineno"], 0)
            self.assertIsNone(call["exception"])
            self.assertGreaterEqual(call["duration_ms"], call["self_ms"])
            self.assertGreaterEqual(call["self_ms"], 0)

    def test_zip_bytecode_outside_root_is_not_a_local_module(self):
        import py_compile
        import zipfile

        module = self.root / "helper.py"
        module.write_text("def helper(): return 42", encoding="utf-8")
        compiled = py_compile.compile(str(module), dfile="my project/helper.py", doraise=True)
        with zipfile.ZipFile(self.root / "external.zip", "w") as archive:
            archive.write(compiled, "helper.pyc")
        self.write_script("""
            import sys
            sys.path.insert(0, "external.zip")
            from helper import helper
            def run():
                return helper()
            print(run())
        """)
        result = self.cli("--root", self.project, "--json", self.report, self.script)
        self.assertEqual(result.stdout, "42\n")
        data = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual([call["name"] for call in data["calls"]], ["run"])

    def test_limits_bound_the_trace_but_allow_script_to_finish(self):
        self.write_script("""
            def recurse(n):
                return 1 + recurse(n - 1) if n else 0
            print(recurse(10))
        """)
        for flag in ("--max-depth", "--max-calls"):
            with self.subTest(flag=flag):
                result = self.cli(flag, 1, "--force", "--json", "trace.json", self.script)
                self.assertEqual(result.stdout, "10\n")
                data = json.loads(self.report.read_text(encoding="utf-8"))
                self.assertEqual(len(data["calls"]), 1)
                if flag == "--max-calls":
                    self.assertTrue(data["truncated"])

    def test_call_limit_does_not_interrupt_a_suspended_generator(self):
        self.write_script("""
            def items():
                yield 1
                yield 2
            print(sum(items()))
        """)
        result = self.cli("--max-calls", 1, self.script)
        self.assertEqual(result.stdout, "3\n")

    def test_script_failure_still_writes_a_report_and_preserves_exit_code(self):
        self.write_script("def fail(): raise ValueError('private-message')\nfail()")
        result = self.cli("--json", "trace.json", self.script, status=1)
        self.assertIn("ValueError: private-message", result.stderr)
        raw = self.report.read_text(encoding="utf-8")
        self.assertEqual(json.loads(raw)["calls"][0]["exception"], "ValueError")
        self.assertTrue(json.loads(raw)["incomplete"])
        self.assertNotIn("private-message", raw)
        self.write_script("raise SystemExit(17)")
        self.cli(self.script, status=17)

    def test_diff_finds_repeated_calls_and_applies_inclusive_limit(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "orders.py"
        cached = self.cli("--json", "before.json", example)
        repeated = self.cli("--json", "after.json", example, "--uncached")
        self.assertEqual(cached.stdout, repeated.stdout)
        args = ("diff", "before.json", "after.json")
        text = self.cli(*args, "--fail-on-extra-calls", 100).stdout
        self.assertIn("orders.py:lookup_price()", text)
        self.assertIn("+100 calls from orders.py:total()", text)
        failed = self.cli(*args, "--fail-on-extra-calls", 99, "--limit", 1,
                          "--markdown", status=1)
        self.assertIn("## TraceFlow comparison", failed.stdout)
        self.assertIn("[over limit: calls]", failed.stdout)
        self.assertIn("Showing 1 of 2", failed.stdout)
        result = self.cli(*args, "--json", "--limit", 1, "--fail-on-extra-calls", 0, status=1)
        report = json.loads(result.stdout)
        self.assertTrue(report["failed"])
        self.assertEqual(len(report["functions"]), 2)
        self.assertEqual(report["functions"][0]["caller"]["name"], "total")
        self.assertEqual(result.stderr, "")

    def test_diff_accepts_legacy_reports_and_checks_self_time(self):
        call = dict(name="lookup", depth=0, filename="app.py", lineno=3,
                    duration_ms=2, self_ms=2, exception=None)
        for name, ms in (("a", 2), ("b", 7)):
            call.update(duration_ms=ms, self_ms=ms)
            data = dict(title="app.py", calls=[call], truncated=False)
            (self.root / name).write_text(json.dumps(data), encoding="utf-8")
        args = ("diff", "a", "b", "--fail-on-extra-ms")
        self.cli(*args, 5)
        self.assertIn("over limit: self_ms", self.cli(*args, 4.9, status=1).stdout)
        for invalid in ("nan", "inf", -1):
            self.assertNotIn("Traceback", self.cli(*args, invalid, status=2).stderr)

    def test_diff_rejects_partial_runs_and_preserves_normal_system_exit(self):
        self.write_script("def run(): pass\nrun()\nraise SystemExit(0)")
        self.cli("--json", "good", self.script)
        self.cli("diff", "good", "good", "--fail-on-extra-calls", 0)
        self.write_script("def run(): pass\nrun()\nrun()\nraise SystemExit(3)")
        self.cli("--json", "failed", self.script, status=3)
        self.cli("--json", "short", "--max-calls", 1, self.script, status=3)
        for name, message in (("failed", "incomplete"), ("short", "truncated"),
                              ("absent", "cannot read")):
            result = self.cli("diff", "good", name, status=2)
            self.assertIn(message, result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_invalid_options_and_unsafe_outputs_fail_before_execution(self):
        source = "print('executed')"
        self.write_script(source)
        self.report.write_text("existing", encoding="utf-8")
        for args in (
            (),
            ("missing.py",),
            ("--max-depth", -1, self.script),
            ("--max-calls", -1, self.script),
            ("--json", "trace.json", self.script),
            ("--json", "same", "--html", "same", self.script),
            ("--force", "--html", self.script, self.script),
        ):
            with self.subTest(args=args):
                result = self.cli(*args, status=2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.report.read_text(encoding="utf-8"), "existing")
        self.assertEqual(self.script.read_text(encoding="utf-8"), source)
