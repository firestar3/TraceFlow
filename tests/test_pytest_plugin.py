"""Run pytest in isolated projects with only the TraceFlow plugin enabled."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

import traceflow

try:
    import pytest
except ImportError:
    pytest = None


@unittest.skipUnless(hasattr(pytest, "StashKey"), "requires pytest >= 7")
class PytestPluginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.reports = self.root / ".traceflow"

    def write(self, source, filename="test_example.py"):
        (self.root / filename).write_text(textwrap.dedent(source), encoding="utf-8")

    def run_pytest(self, *args, status=0):
        env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTEST_ADDOPTS="",
                   PYTEST_PLUGINS="", PYTHONIOENCODING="utf-8",
                   PYTHONPATH=str(Path(traceflow.__file__).resolve().parents[1]))
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "traceflow.pytest_plugin",
             "--rootdir=.", "-q", *args],
            cwd=str(self.root), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", timeout=30, check=False,
        )
        self.assertEqual(result.returncode, status, result.stdout)
        return result.stdout

    def test_inert_by_default(self):
        self.write("""
            import sys
            def test_pass():
                assert sys.gettrace() is None
        """)
        output = self.run_pytest()
        self.assertNotIn("TraceFlow", output)
        self.assertFalse(self.reports.exists())

    def test_failed_preserves_status_and_omits_values_and_parameter_ids(self):
        self.write("""
            def lookup(value):
                with open("runs", "a") as log:
                    log.write("*")
                if value:
                    raise ValueError("private-message")
        """, "helper.py")
        self.write("""
            import pytest
            from helper import lookup
            @pytest.mark.parametrize("value", [
                None, "private-argument", pytest.param("secret", id="private/id")
            ])
            def test_lookup(value):
                lookup(value)
        """)
        output = self.run_pytest("--traceflow=failed", status=1)
        self.assertIn("TraceFlow saved 2", output)
        self.assertEqual((self.root / "runs").read_text(), "***")
        reports = list(self.reports.glob("*.json"))
        self.assertEqual(len(reports), 2)
        for report in reports:
            raw = report.read_text(encoding="utf-8")
            html = report.with_suffix(".html").read_text(encoding="utf-8")
            for value in ("private", "secret", "test_example.py::"):
                self.assertNotIn(value, report.name + raw + html)
            calls = json.loads(raw)["calls"]
            self.assertEqual([c["name"] for c in calls], ["test_lookup", "lookup"])
            self.assertEqual(calls[1]["filename"], "helper.py")
            self.assertEqual(calls[1]["exception"], "ValueError")
            self.assertIn("lookup", html)

    def test_all_honors_limit_skips_xfail_and_preserves_earlier_runs(self):
        self.write("""
            import pytest
            import sys
            @pytest.fixture(autouse=True)
            def check_hook():
                assert sys.gettrace() is None
                yield
                assert sys.gettrace() is None
            def helper():
                return 1
            def test_pass():
                assert helper()
            def test_skip():
                pytest.skip()
            @pytest.mark.xfail
            def test_expected_failure():
                assert False
        """)
        args = ("--traceflow=all", "--traceflow-max-calls=1", "--traceflow-dir", "my reports")
        self.run_pytest(*args)
        directory = self.root / "my reports"
        report, = directory.glob("*.json")
        raw = report.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertTrue(data["truncated"])
        self.assertEqual([c["name"] for c in data["calls"]], ["test_pass"])
        self.run_pytest(*args)
        self.assertEqual(report.read_text(encoding="utf-8"), raw)
        self.assertTrue((directory / (report.stem + "-2.json")).is_file())
        self.assertTrue((directory / (report.stem + "-2.html")).is_file())

    def test_existing_trace_hook_is_preserved(self):
        self.write("""
            import sys
            import pytest
            @pytest.fixture
            def hook():
                def trace(*args):
                    pass
                sys.settrace(trace)
                try:
                    yield trace
                    assert sys.gettrace() is trace
                finally:
                    sys.settrace(None)
            def test_hook(hook):
                assert sys.gettrace() is hook
        """)
        self.assertIn("active trace hook", self.run_pytest("--traceflow=all"))
        self.assertFalse(self.reports.exists())

    def test_hook_installed_in_one_test_stays_active_in_the_next(self):
        self.write("""
            import sys
            import pytest

            @pytest.fixture(scope="module")
            def observer():
                def trace(frame, event, arg):
                    return None
                previous = sys.gettrace()
                try:
                    yield trace
                finally:
                    sys.settrace(previous)

            def test_start(observer):
                sys.settrace(observer)

            def test_still_active(observer):
                assert sys.gettrace() is observer
        """)
        self.assertIn("active trace hook", self.run_pytest("--traceflow=all"))
        report, = self.reports.glob("*.json")
        self.assertTrue(json.loads(report.read_text(encoding="utf-8"))["incomplete"])

    def test_finalizer_restoring_an_expired_hook_does_not_skip_the_next_test(self):
        self.write("""
            import sys

            def test_temporary_debugger(request):
                saved = sys.gettrace()
                request.addfinalizer(lambda: sys.settrace(saved))
                sys.settrace(lambda frame, event, arg: None)

            def values():
                yield 3

            def test_after():
                assert list(values()) == [3]
        """)
        output = self.run_pytest("--traceflow=all")
        self.assertNotIn("active trace hook", output)
        self.assertEqual(len(list(self.reports.glob("*.json"))), 2)
        report, = self.reports.glob("test_after-*.json")
        data = json.loads(report.read_text(encoding="utf-8"))
        self.assertFalse(data.get("incomplete"))
        self.assertIn("values", [call["name"] for call in data["calls"]])

    def test_unwritable_directory_does_not_change_test_outcome(self):
        self.write("def test_fail(): assert False")
        self.reports.write_text("untouched", encoding="utf-8")
        output = self.run_pytest("--traceflow", status=1)
        self.assertIn("TraceFlow could not write", output)
        self.assertEqual(self.reports.read_text(encoding="utf-8"), "untouched")

    def test_invalid_limit_is_a_usage_error(self):
        self.assertIn("--traceflow-max-calls", self.run_pytest(
            "--traceflow=all", "--traceflow-max-calls=0", status=4))
