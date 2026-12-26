import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from traceflow._why.model import Sources
from traceflow._why.model import Test as RecordedTest
from traceflow._why.monitor import Monitor
from traceflow._why.report import github, save
from traceflow._why.state import State
from traceflow._why.verify import Verifier, _classify

FAILURE = {"site": {"file": "sample.py", "line": 14}, "phase": "call", "exception": "ValueError"}


class Config:
    rootpath = Path.cwd()
    invocation_params = type("Params", (), {"dir": Path.cwd()})
    inipath = None

    def getoption(self, name, default=None):
        return {"traceflow_max_replays": 3, "traceflow_timeout": 1}.get(name, default)


class VerificationTests(unittest.TestCase):
    def test_mismatched_failure_sites_types_and_phases(self):
        for key, value in (("site", {"file": "sample.py", "line": 16}),
                           ("exception", "TypeError"), ("phase", "teardown")):
            actual = dict(FAILURE, **{key: value})
            result = {"phases": {"call": "failed"}, "failures": [actual]}
            self.assertEqual(_classify({"exit": 1, "results": [result]}, FAILURE), "different failure")

    def test_skips_retries_and_conflicting_exit_status_are_inconclusive(self):
        phases = {"setup": "passed", "call": "passed", "teardown": "passed"}
        for status, result in ((0, {"phases": {"call": "skipped"}}),
                               (0, {"phases": phases, "ambiguous": True}),
                               (1, {"phases": phases})):
            self.assertEqual(_classify({"exit": status, "results": [result]}, FAILURE), "inconclusive")

    def test_timeout_is_bounded_and_never_confirmed(self):
        verifier = Verifier(Config())
        report = {"checks": [], "candidates": [{}]}
        node = RecordedTest("test_one.py::test_main[param-secret]", {})
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("pytest", 1)) as run:
            verifier.verify(node, FAILURE, [node], report)
        self.assertEqual(run.call_count, 1)
        positional, kwargs = run.call_args
        self.assertNotIn("param-secret", str(positional))
        self.assertNotIn("shell", kwargs)
        self.assertEqual(kwargs["timeout"], 1)
        self.assertEqual(report["verdict"], "unconfirmed")
        self.assertEqual(report["checks"][0]["result"], "timed out")

    def test_wrong_reverse_or_different_failure_never_verifies(self):
        for pair in ("passed → different failure", "passed → same failure"):
            verifier = Verifier(Config())
            report = {"checks": [], "candidates": [{}]}
            earlier = RecordedTest("earlier", {"id": "abc", "name": "earlier"})
            results = ["passed", pair, "passed → same failure"]
            with patch.object(verifier, "_run", side_effect=results):
                verifier.verify(None, FAILURE, [earlier], report)
            self.assertEqual(report["verdict"], "unconfirmed")

    def test_cleanup_output_and_parent_state_are_not_inherited(self):
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": "private", "PYTEST_ADDOPTS": "--traceflow=why",
                                     "TF_INHERIT_TEST": "initial"}):
            verifier = Verifier(Config())
            os.environ["TF_INHERIT_TEST"] = "leak"
            self.assertNotIn("GITHUB_STEP_SUMMARY", verifier.env)
            self.assertNotIn("PYTEST_ADDOPTS", verifier.env)
            self.assertEqual(verifier.env["TF_INHERIT_TEST"], "initial")


class OutputTests(unittest.TestCase):
    def test_json_cannot_close_script_and_html_is_offline(self):
        payload = {"test": {"id": "0123", "name": "</script><script>alert('x')</script>"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = save(Path(tmp), payload)
            page = path.read_text(encoding="utf-8")
            self.assertNotIn(payload["test"]["name"], page)
            self.assertNotIn("innerHTML", page)
            self.assertNotIn("https://", page)
            self.assertIn("default-src 'none'", page)
            embedded = page.split('<script type="application/json" id="data">')[1].split("</script>")[0]
            self.assertEqual(json.loads(embedded), payload)
            self.assertEqual(json.loads(path.with_suffix(".json").read_text(encoding="utf-8")), payload)

    def test_summary_and_annotation_escaping(self):
        payload = {"test": {"name": "</pre>\n::error::x%0A"}, "verdict": "unconfirmed",
                   "failure": {"site": {"file": "a,b:c%.py", "line": 2}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "summary.md")
            notice = github(payload, path)
            self.assertNotIn("\n", notice)
            self.assertIn("file=a%2Cb%3Ac%25.py,line=2", notice)
            self.assertIn("%0A::error::x%250A", notice)
            self.assertIn("&lt;/pre&gt;", path.read_text(encoding="utf-8"))


@unittest.skipUnless(hasattr(sys, "monitoring"), "local events need CPython 3.12+")
class MonitoringTests(unittest.TestCase):
    def setUp(self):
        self.state = State(Sources(Path(__file__).parent), [__name__])
        self.monitor = Monitor(self.state)
        self.addCleanup(self.monitor.close)

    def test_uses_only_free_slots_and_releases_all_local_events(self):
        slots = [i for i in (3, 4) if sys.monitoring.get_tool(i) is None]
        if not slots:
            self.skipTest("both monitoring slots in use")
        hooks = sys.getprofile(), sys.gettrace()
        self.monitor.install()
        self.monitor.begin()
        self.assertIn(self.monitor.tool, slots)
        with patch.dict(os.environ, {"TF_MONITORING_TEST": "on"}):
            self.assertIn(("env", "TF_MONITORING_TEST"), self.monitor.writes)
        self.monitor.close()
        self.assertEqual(hooks, (sys.getprofile(), sys.gettrace()))
        self.assertTrue(all(sys.monitoring.get_tool(i) is None for i in slots))

    def test_busy_slots_leave_other_tools_alone(self):
        for i in (3, 4):
            if sys.monitoring.get_tool(i) is None:
                sys.monitoring.use_tool_id(i, "other tool")
                self.addCleanup(sys.monitoring.free_tool_id, i)
        before = [sys.monitoring.get_tool(i) for i in (3, 4)]
        self.monitor.install()
        self.monitor.begin()
        self.assertIsNone(self.monitor.tool)
        self.assertIn("monitoring slots busy", self.state.limits)
        self.assertEqual(before, [sys.monitoring.get_tool(i) for i in (3, 4)])

    def test_recorder_error_does_not_interrupt_environment_write(self):
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")
        self.monitor.begin()
        key = "TF_CALLBACK_ERROR"
        with patch.dict(os.environ, {}):
            with patch.object(self.monitor, "_record", side_effect=RuntimeError("observer failed")):
                os.environ[key] = "kept"
                self.assertEqual(os.environ[key], "kept")
            self.assertIn("monitoring event skipped", self.state.limits)

    def test_code_limit_does_not_stop_recording_when_a_global_is_restored(self):
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")
        key = ("global", __name__ + ".FAILURE")
        code = self.test_code_limit_does_not_stop_recording_when_a_global_is_restored.__code__
        self.monitor.loads[key] = {code}
        with patch("traceflow._why.monitor._MAX_CODES", len(self.monitor.targets)):
            self.state.changes[key] = object()
            self.monitor.begin()
            self.assertIn("code limit", self.state.limits)
            self.assertNotIn(code, self.monitor.watching)
            self.state.changes.clear()
            self.monitor.begin()
            with patch.dict(os.environ, {"TF_AFTER_LIMIT": "on"}):
                self.assertIn(("env", "TF_AFTER_LIMIT"), self.monitor.writes)
