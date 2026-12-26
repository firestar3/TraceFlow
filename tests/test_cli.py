"""Exercise the public command in fresh interpreters, outside the repository."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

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
            encoding="utf-8", timeout=30, check=False,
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

    def test_preserves_script_option_terminators(self):
        self.write_script("import sys, json\nprint(json.dumps(sys.argv[1:]))")
        for flags in ((), ("--profile",), ("--",), ("--profile", "--")):
            with self.subTest(flags=flags):
                args = ["--", "--profile", "two words", "--"]
                result = self.cli(*flags, self.script, *args)
                self.assertEqual(json.loads(result.stdout), args)

    def test_script_can_consume_all_of_argv(self):
        for flags in ((), ("--profile",)):
            for status in (0, 7):
                with self.subTest(flags=flags, status=status):
                    self.write_script(f"""
                        import __main__, sys
                        assert vars(__main__) is globals()
                        assert __file__ == sys.argv[0]
                        sys.argv.clear()
                        if {status}:
                            raise SystemExit({status})
                    """)
                    self.cli(*flags, "--force", "--json", self.report, self.script, status=status)
                    data = json.loads(self.report.read_text(encoding="utf-8"))
                    self.assertEqual(bool(data.get("incomplete")), bool(status))

    def test_interrupted_call_trace_is_incomplete_and_timings_are_nonnegative(self):
        for stop in ("child(); sys.settrace(None)", "child()"):
            self.write_script(f"""
                import sys
                def child(): pass
                def parent(): {stop}
                parent()
                sys.settrace(None)
                child()
            """)
            result = self.cli("--force", "--json", self.report, "--html", "report.html",
                              "--speedscope", "timeline", self.script)
            self.assertIn("incomplete", result.stderr)
            data = json.loads(self.report.read_text(encoding="utf-8"))
            self.assertTrue(data["incomplete"])
            for call in data["calls"]:
                self.assertGreaterEqual(call["self_ms"], 0)
                self.assertLessEqual(call["self_ms"], call["duration_ms"])
            self.assertIn("(partial)", (self.root / "report.html").read_text(encoding="utf-8"))
            speed = json.loads((self.root / "timeline").read_text(encoding="utf-8"))
            self.assertIn("(partial)", speed["name"])
            events = speed["profiles"][0]["events"]
            self.assertEqual([e["type"] for e in events], list("OOCC"))
            self.assertIn("incomplete", self.cli("diff", self.report, self.report, status=2).stderr)

    def test_custom_system_exit_is_not_compared_or_masked(self):
        self.write_script("""
            class Abort:
                def __eq__(self, other):
                    raise RuntimeError("unwanted comparison")
                __ne__ = __eq__
                def __str__(self):
                    return "expected exit message"
            raise SystemExit(Abort())
        """)
        for flags in ((), ("--profile",)):
            result = self.cli(*flags, "--force", "--json", self.report, self.script, status=1)
            self.assertIn("expected exit message", result.stderr)
            self.assertNotIn("unwanted comparison", result.stderr)
            self.assertTrue(json.loads(self.report.read_text(encoding="utf-8"))["incomplete"])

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
        call = {
            "name": "lookup", "depth": 0, "filename": "app.py", "lineno": 3,
            "duration_ms": 2, "self_ms": 2, "exception": None,
        }
        for name, ms in (("a", 2), ("b", 7)):
            call.update(duration_ms=ms, self_ms=ms)
            data = {"title": "app.py", "calls": [call], "truncated": False}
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

    def test_exact_timeline_nests_recursive_calls_and_marks_partial_runs(self):
        self.write_script("""
            def recurse(n):
                if not n:
                    raise KeyError("private-error")
                recurse(n - 1)
            def recover():
                try:
                    recurse(2)
                except KeyError:
                    pass
            recover()
        """)
        for limit, count in [(10, 4), (2, 2)]:
            result = self.cli("--max-calls", limit, "--speedscope", self.report, "--force", self.script)
            self.assertNotIn("recurse()", result.stderr)
            text = self.report.read_text(encoding="utf-8")
            self.assertNotIn("private-", text)
            data = json.loads(text)
            self.assertEqual("(partial)" in data["name"], limit == 2)
            profile, = data["profiles"]
            self.assertEqual(profile["type"], "evented")
            self.assertEqual(len(profile["events"]), 2 * count)
            self.assertEqual([f["name"] for f in data["shared"]["frames"]], ["recover", "recurse"])
            stack = []
            last = profile["startValue"]
            for event in profile["events"]:
                self.assertGreaterEqual(event["at"], last)
                last = event["at"]
                if event["type"] == "O":
                    stack.append(event["frame"])
                else:
                    self.assertEqual(stack.pop(), event["frame"])
            self.assertFalse(stack)
            self.assertLessEqual(last, profile["endValue"])
        self.write_script("raise SystemExit(42)")
        self.cli("--speedscope", self.report, "--force", self.script, status=42)
        self.assertIn("(partial)", json.loads(self.report.read_text(encoding="utf-8"))["name"])

    def test_extensionless_profile_script_keeps_its_arguments(self):
        (self.root / "profile").write_text("import sys\nprint(*sys.argv[1:])", encoding="utf-8")
        result = self.cli("profile", "--profile", "--threads", "--interval-ms", 5)
        self.assertEqual(result.stdout, "--profile --threads --interval-ms 5\n")
        self.assertNotIn("TraceFlow profile", result.stderr)

    def test_sampled_cli_preserves_args_cwd_and_output_streams(self):
        (self.project / "helper.py").write_text(
            "import time\ndef lookup(key):\n    time.sleep(.20)\n    return key\n", encoding="utf-8")
        self.write_script("""
            import os, sys
            from helper import lookup
            os.chdir('my project')
            if __name__ == '__main__':
                print(lookup(sys.argv[1]), sys.argv[2])
        """)
        result = self.cli("--profile", "--json", self.report, "--html", "result.html",
                          "--speedscope", "result.speed", "--interval-ms", 2,
                          self.script.relative_to(self.root), "private-arg", "--threads")
        self.assertEqual(result.stdout, "private-arg --threads\n")
        self.assertIn("lookup (helper.py:3)", result.stderr)
        data = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "traceflow.profile/1")
        self.assertFalse(data["incomplete"] or data["threads"])
        self.assertTrue(data["samples"])
        speed = json.loads((self.root / "result.speed").read_text(encoding="utf-8"))
        self.assertEqual(data["frames"], speed["shared"]["frames"])
        for path in [self.report, self.root / "result.html", self.root / "result.speed"]:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("private-", text)
            self.assertNotIn(self.root.as_posix(), text)
        self.assertIn("Share before / after", self.cli("diff", self.report, self.report).stdout)
        self.cli("diff", self.report, self.report, "--fail-on-extra-calls", 0, status=2)

    def test_sampled_cli_preflights_all_outputs_and_limits(self):
        self.write_script("print('executed')")
        self.report.write_text("existing", encoding="utf-8")
        for flags in (("--interval-ms", "inf"), ("--interval-ms", "nan"), ("--interval-ms", -1),
                      ("--max-samples", 0), ("--speedscope", self.report),
                      ("--speedscope", self.script, "--force"), ("--html", "a", "--speedscope", "a"),
                      ("--root", self.root / "absent"), ("--json", "absent/result")):
            with self.subTest(flags=flags):
                result = self.cli("--profile", *flags, self.script, status=2)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.report.read_text(encoding="utf-8"), "existing")

    def test_sampled_cli_exports_short_and_incomplete_runs(self):
        self.write_script("raise SystemExit(19)")
        result = self.cli("--profile", "--interval-ms", 60000, "--json", self.report, self.script, status=19)
        self.assertIn("No project samples", result.stderr)
        data = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertTrue(data["incomplete"])
        self.assertFalse(data["samples"])
        self.write_script("raise SystemExit(0)")
        self.cli("--profile", "--force", "--json", self.report, self.script)
        self.assertFalse(json.loads(self.report.read_text(encoding="utf-8"))["incomplete"])
        self.cli("--demo", "--profile", "--json", self.report, "--max-samples", 2, "--force")
        data = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["samples"]), 2)

    def test_invalid_options_and_unsafe_outputs_fail_before_execution(self):
        source = "print('executed')"
        self.write_script(source)
        self.report.write_text("existing", encoding="utf-8")
        for args in (
            (),
            ("missing.py",),
            ("--threads", self.script),
            ("--profile", "--max-calls", 10, self.script),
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
