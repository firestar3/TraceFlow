import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from traceflow._why.model import Sources
from traceflow._why.model import Test as RecordedTest
from traceflow._why.monitor import Monitor
from traceflow._why.report import github, save
from traceflow._why.state import State
from traceflow._why.verify import Verifier, _classify

FAILURE = {"site": {"file": "sample.py", "line": 14}, "phase": "call", "exception": "ValueError"}
RATE = 1
SURCHARGE = 2


def price(express):
    if express:
        return SURCHARGE + RATE
    return RATE


def choose_rate(regular):
    return (RATE if regular else SURCHARGE) + 1


def total_price():
    return (
        RATE
        + SURCHARGE
    )


def extra_charge(express):
    return (
        express
        and SURCHARGE
    )


def selected_charge(express, regular):
    return (
        express and (
            RATE if regular
            else SURCHARGE
        )
    )


def charge_items(items):
    for express in items:
        yield (
            express
            and SURCHARGE
        )


def surcharge():
    return (
        SURCHARGE
    )


def update_charge(express, value=None):
    global SURCHARGE
    if value is not None:
        SURCHARGE = value
    return (
        express
        and SURCHARGE
    )


def repeated_rate():
    return (
        RATE
        + RATE
    )


class Settings:
    flag = False
    regular = False
    backup = False

    @classmethod
    def set_flag(owner, value):
        owner.flag = value

    @classmethod
    def enabled(owner):
        return owner.flag

    def local_flag(self):
        self.flag = False
        return self.flag


class RegionalSettings(Settings):
    flag = False


def read_flag():
    return Settings.flag


def choose_flag(backup):
    return Settings.backup if backup else Settings.flag


def read_pair(backup):
    return Settings.flag, Settings.backup if backup else Settings.regular


def update_flag(reset):
    value = Settings.flag
    if reset:
        Settings.flag = False
    return value


def update_pair(reset):
    previous = Settings.flag, Settings.regular
    if reset:
        Settings.flag = False
    return previous


def adjusted_charge(express):
    return (
        (2 if not express
         else SURCHARGE)
        or 3
    )


class Config:
    rootpath = Path.cwd()
    invocation_params = type("Params", (), {"dir": Path.cwd()})
    inipath = None

    def getoption(self, name, default=None):
        return {"traceflow_max_replays": 3, "traceflow_timeout": 1}.get(name, default)


class VerificationTests(unittest.TestCase):
    def test_only_complete_matching_phases_can_confirm_a_failure(self):
        passed = {"setup": "passed", "call": "passed", "teardown": "passed"}
        for phase in passed:
            failure = dict(FAILURE, phase=phase)
            phases = dict(passed, **{phase: "failed"})
            if phase == "setup":
                del phases["call"]
            result = {"phases": phases, "failures": [failure]}
            self.assertEqual(_classify({"exit": 1, "results": [result]}, failure), "same failure")
            for missing in phases:
                incomplete = {k: v for k, v in phases.items() if k != missing}
                partial = dict(result, phases=incomplete)
                self.assertEqual(_classify({"exit": 1, "results": [partial]}, failure), "inconclusive")

    def test_invalid_replay_output_cannot_confirm_an_order(self):
        passed = {"setup": "passed", "call": "passed", "teardown": "passed"}
        failed = dict(passed, call="failed")
        for status, result in (
            (0, {"phases": passed, "failures": [FAILURE]}),
            (1, {"phases": dict(passed, teardown="failed"), "failures": [FAILURE]}),
            (2, {"phases": failed, "failures": [FAILURE]}),
            (True, {"phases": failed, "failures": [FAILURE]}),
            (1, {"phases": None, "failures": [FAILURE]}),
            (1, {"phases": failed, "failures": []}),
            (0, None),
        ):
            with self.subTest(status=status, result=result):
                data = {"exit": status, "results": [result]}
                self.assertEqual(_classify(data, FAILURE), "inconclusive")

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

    def test_environment_reads_retry_after_a_limit_and_restart_each_test(self):
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")
        first = ("env", "TF_FIRST_RATE")
        second = ("env", "TF_SECOND_RATE")
        with patch.dict(os.environ, {first[1]: "10", second[1]: "20"}):
            self.state.changes[first] = object()
            with patch("traceflow._why.monitor._MAX_CODES", len(self.monitor.targets)):
                self.monitor.begin()
                self.assertEqual(os.environ[first[1]], "10")
                self.assertFalse(self.monitor.reads)
                self.monitor.active = False
            self.assertIn("code limit", self.state.limits)
            for key in (first, first, second):
                self.state.changes = {key: object()}
                self.monitor.begin()
                self.assertEqual(os.environ[first[1]], "10")
                self.assertEqual(os.environ[second[1]], "20")
                self.assertEqual(set(self.monitor.reads), {key})
                self.monitor.active = False

    def test_environment_read_waits_for_a_recorded_site_and_ignores_replaced_values(self):
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")
        rate = "env", "TF_RETRY_RATE"
        fee = "env", "TF_REPLACED_FEE"
        self.state.changes = {rate: object(), fee: object()}
        with patch.dict(os.environ, {rate[1]: "10", fee[1]: "5"}):
            self.monitor.begin()
            with patch("traceflow._why.monitor._MAX_EVENTS", 0):
                self.assertEqual(os.getenv(rate[1]), "10")
            self.assertIn("event limit", self.state.limits)
            self.assertFalse(self.monitor.reads)
            os.environ[fee[1]] = "0"
            self.monitor.phase = "call"
            self.assertEqual(os.getenv(fee[1]), "0")
            name = rate[1].lower() if os.name == "nt" else rate[1]
            self.assertEqual(os.getenv(name), "10")
            self.assertEqual(set(self.monitor.reads), {rate})
            self.assertEqual(self.monitor.reads[rate]["phase"], "call")
            self.assertEqual(self.monitor.writes[fee]["phase"], "setup")
            self.monitor.active = False

    def test_environment_read_loop_stops_only_after_all_changes_are_accounted_for(self):
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")
        first = "env", "TF_FIRST_RATE"
        second = "env", "TF_LAST_RATE"
        self.state.changes = {first: object(), second: object()}
        with patch.dict(os.environ, {first[1]: "10", second[1]: "15"}):
            for phase in ("call", "setup"):
                self.monitor.begin()
                self.monitor.phase = phase
                for _ in range(128):
                    os.getenv(first[1])
                self.assertEqual(set(self.monitor.reads), {first})
                self.assertEqual(self.monitor.reads[first]["phase"], phase)
                self.assertEqual(os.getenv(second[1]), "15")
                for _ in range(128):
                    os.getenv(first[1])
                self.assertEqual(set(self.monitor.reads), {first, second})
                events = sys.monitoring.get_local_events(self.monitor.tool, self.monitor.get)
                self.assertEqual(events, 0)
                self.monitor.phase = "teardown"
                os.environ[first[1]] = "12"
                self.assertEqual(self.monitor.writes[first]["phase"], "teardown")
                self.monitor.active = False

    def test_code_limit_does_not_stop_recording_when_a_global_is_restored(self):
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")
        key = ("global", __name__ + ".FAILURE")
        code = self.test_code_limit_does_not_stop_recording_when_a_global_is_restored.__code__
        self.monitor.index.loads[key] = {id(code)}
        with patch("traceflow._why.monitor._MAX_CODES", len(self.monitor.targets)):
            self.state.changes[key] = object()
            self.monitor.begin()
            self.assertIn("code limit", self.state.limits)
            self.assertNotIn(id(code), self.monitor.watching)
            self.state.changes.clear()
            self.monitor.begin()
            with patch.dict(os.environ, {"TF_AFTER_LIMIT": "on"}):
                self.assertIn(("env", "TF_AFTER_LIMIT"), self.monitor.writes)

    def track_flag(self):
        self.addCleanup(setattr, Settings, "flag", Settings.flag)
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")
        self.monitor.begin()
        return "class", __name__ + ".Settings.flag"

    def test_class_read_respects_shadowing_and_does_not_invoke_descriptors(self):
        class Flag:
            calls = 0

            def __get__(self, instance, owner):
                self.calls += 1
                return True

        class Override(Settings):
            flag = None

        class Custom(type):
            pass

        class Special(Settings, metaclass=Custom):
            pass

        key = self.track_flag()
        flag = Flag()
        Settings.set_flag(flag)
        self.assertIn(key, self.monitor.writes)
        self.monitor.active = False
        self.state.advance(RecordedTest("writer", {}), self.monitor.writes)
        self.monitor.begin()
        self.assertIsNone(Override.enabled())
        self.assertFalse(Settings().local_flag())
        self.assertTrue(Special.enabled())
        self.assertNotIn(key, self.monitor.reads)
        self.assertTrue(Settings.enabled())
        self.assertIn(key, self.monitor.reads)
        self.assertEqual(flag.calls, 2)

    def test_replacing_a_class_discards_the_previous_assignment_site(self):
        key = self.track_flag()
        Settings.flag = True
        self.assertIn(key, self.monitor.writes)
        replacement = type("Settings", (), {"flag": None, "__module__": __name__})
        self.monitor.active = False
        with patch.object(sys.modules[__name__], "Settings", replacement):
            self.state.advance(RecordedTest("writer", {}), self.monitor.writes)
        self.assertFalse(self.state.changes[key].write)

    def test_reader_rearms_each_test_and_writer_stays_active_after_a_read(self):
        key = self.track_flag()
        Settings.flag = True
        self.monitor.active = False
        self.state.advance(RecordedTest("writer", {}), self.monitor.writes)
        for _ in range(2):
            self.monitor.begin()
            self.assertFalse(self.monitor.reads)
            for _ in range(10):
                self.assertTrue(read_flag())
            self.assertIn(key, self.monitor.reads)
            mask = sys.monitoring.get_local_events(self.monitor.tool, read_flag.__code__)
            self.assertFalse(mask & sys.monitoring.events.INSTRUCTION)
            self.assertTrue(update_flag(False))
            self.assertFalse(self.monitor.writes)
            self.monitor.active = False
        self.monitor.begin()
        self.assertTrue(update_flag(False))
        self.assertTrue(update_flag(False))
        self.assertTrue(update_flag(True))
        self.assertIn(key, self.monitor.reads)
        self.assertIn(key, self.monitor.writes)
        self.assertFalse(read_flag())

    def test_unused_setting_keeps_only_its_own_readers_active(self):
        flag = self.track_flag()
        backup = ("class", __name__ + ".Settings.backup")
        self.addCleanup(setattr, Settings, "backup", Settings.backup)
        Settings.flag = Settings.backup = True
        self.monitor.active = False
        self.state.advance(RecordedTest("writer", {}), self.monitor.writes)
        self.monitor.begin()

        for _ in range(3):
            self.assertTrue(read_flag())
        mask = sys.monitoring.get_local_events(self.monitor.tool, read_flag.__code__)
        self.assertFalse(mask & sys.monitoring.events.INSTRUCTION)
        self.assertTrue(choose_flag(False))
        self.assertEqual(set(self.monitor.reads), {flag})
        self.assertTrue(choose_flag(True))
        self.assertEqual(set(self.monitor.reads), {flag, backup})

    def change_flags(self, *extra):
        keys = [self.track_flag()]
        Settings.flag = True
        for name in extra:
            self.addCleanup(setattr, Settings, name, getattr(Settings, name))
            setattr(Settings, name, True)
            keys.append(("class", f"{__name__}.Settings.{name}"))
        self.monitor.active = False
        self.state.advance(RecordedTest("writer", {}), self.monitor.writes)
        return keys

    def test_same_changes_reuse_readers_but_not_read_locations(self):
        flag, backup = self.change_flags("backup")
        self.monitor.begin()
        self.monitor.phase = "call"
        self.assertTrue(read_flag())
        self.assertTrue(read_flag())
        self.assertTrue(choose_flag(False))
        self.assertEqual(self.monitor.reads[flag]["phase"], "call")

        self.monitor.active = False
        self.state.advance(RecordedTest("first reader", {}), self.monitor.writes)
        with patch.object(self.monitor.index, "readers", wraps=self.monitor.index.readers) as lookup:
            self.monitor.begin()
            lookup.assert_not_called()
        self.assertFalse(self.monitor.reads)
        self.assertTrue(read_flag())
        self.assertEqual(self.monitor.reads[flag]["phase"], "setup")
        self.assertTrue(choose_flag(True))
        self.assertEqual(set(self.monitor.reads), {flag, backup})

    def test_other_helpers_skip_a_recorded_setting_but_keep_writes(self):
        flag, backup = self.change_flags("backup")
        self.monitor.begin()
        self.assertTrue(read_flag())
        with patch.object(self.monitor, "_class_resource", wraps=self.monitor._class_resource) as resolve:
            self.assertTrue(choose_flag(False))
            self.assertTrue(update_flag(False))
            resolve.assert_not_called()
        self.assertEqual(set(self.monitor.reads), {flag})
        self.assertTrue(update_flag(True))
        self.assertEqual(set(self.monitor.writes), {flag})
        self.assertTrue(choose_flag(True))
        self.assertEqual(set(self.monitor.reads), {flag, backup})

    def test_busy_writer_keeps_late_writes_and_restarts_reads_each_test(self):
        flag, regular = self.change_flags("regular")
        writer = id(update_pair.__code__)
        for calls, phase in ((4, "setup"), (160, "call"), (160, "teardown")):
            self.monitor.begin()
            self.monitor.phase = phase
            for _ in range(calls):
                self.assertEqual(update_pair(False), (True, True))
            self.assertEqual(set(self.monitor.reads), {flag, regular})
            self.assertEqual({r["phase"] for r in self.monitor.reads.values()}, {phase})
            self.assertFalse(self.monitor.writes)
            if writer not in self.monitor.line_plans:
                self.assertEqual(writer in self.monitor.pending_writers, calls == 160)
            self.monitor.active = False
        self.monitor.begin()
        for _ in range(160):
            self.assertEqual(update_pair(False), (True, True))
        self.monitor.phase = "teardown"
        self.assertEqual(update_pair(True), (True, True))
        self.assertFalse(Settings.flag)
        self.assertEqual(set(self.monitor.writes), {flag})
        self.assertEqual(self.monitor.writes[flag]["phase"], "teardown")
        self.assertFalse(self.state.limits)

    def test_repeated_writes_do_not_hide_the_same_flag_on_another_class(self):
        flag = self.track_flag()
        self.addCleanup(setattr, RegionalSettings, "flag", RegionalSettings.flag)
        Settings.flag = RegionalSettings.flag = True
        regional = ("class", __name__ + ".RegionalSettings.flag")
        self.monitor.active = False
        self.state.advance(RecordedTest("writer", {}), self.monitor.writes)
        for first, second, written, read in (
            (Settings, RegionalSettings, flag, regional),
            (RegionalSettings, Settings, regional, flag),
        ):
            self.monitor.begin()
            first.set_flag(True)
            first.set_flag(True)
            self.assertTrue(first.enabled())
            self.assertTrue(second.enabled())
            self.assertEqual(set(self.monitor.writes), {written})
            self.assertEqual(set(self.monitor.reads), {read})
            self.monitor.active = False

    def test_new_change_restores_reads_in_both_readers_and_writers(self):
        flag = self.track_flag()
        self.addCleanup(setattr, Settings, "backup", Settings.backup)
        Settings.backup = True
        self.monitor.active = False
        self.state.advance(RecordedTest("backup", {}), self.monitor.writes)
        self.monitor.begin()
        for _ in range(10):
            self.assertFalse(choose_flag(False))
            self.assertFalse(update_flag(False))
        self.assertFalse(self.monitor.reads)
        Settings.flag = True
        self.monitor.active = False
        self.state.advance(RecordedTest("flag", {}), self.monitor.writes)

        for reader in (choose_flag, update_flag):
            self.monitor.begin()
            self.assertTrue(reader(False))
            self.assertEqual(set(self.monitor.reads), {flag})
            self.monitor.active = False

    def test_failed_read_callback_leaves_the_setting_pending(self):
        flag, = self.change_flags()
        self.monitor.begin()
        with patch.object(self.monitor, "_class_resource", side_effect=RuntimeError("observer failed")):
            self.assertTrue(read_flag())
        self.assertIn("monitoring event skipped", self.state.limits)
        self.assertFalse(self.monitor.reads)
        self.assertTrue(read_flag())
        self.assertIn(flag, self.monitor.reads)

    def test_short_branches_only_rearm_after_sustained_repeats(self):
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")
        rate = ("global", __name__ + ".RATE")
        surcharge = ("global", __name__ + ".SURCHARGE")
        reader = id(choose_rate.__code__)
        with patch.multiple(sys.modules[__name__], RATE=10, SURCHARGE=20):
            self.state.advance(RecordedTest("prices", {}), {})
            for calls, rearm in ((2, False), (3, False), (10, True), (2, True), (1, False), (2, False)):
                self.monitor.begin()
                for _ in range(calls):
                    self.assertEqual(choose_rate(False), 21)
                self.assertEqual(set(self.monitor.reads), {surcharge})
                self.assertEqual(reader in self.monitor.rearm, rearm)
                self.assertEqual(choose_rate(True), 11)
                self.assertEqual(set(self.monitor.reads), {rate, surcharge})
                self.monitor.active = False

    def test_a_hot_branch_keeps_the_other_branch_and_rearms_next_test(self):
        flag, regular, backup = self.change_flags("regular", "backup")
        for _ in range(2):
            self.monitor.begin()
            for _ in range(10):
                self.assertEqual(read_pair(False), (True, True))
            with patch.object(self.monitor, "_class_resource", wraps=self.monitor._class_resource) as resolve:
                self.assertEqual(read_pair(False), (True, True))
                resolve.assert_not_called()
            self.assertEqual(set(self.monitor.reads), {flag, regular})
            self.assertEqual(read_pair(True), (True, True))
            self.assertEqual(set(self.monitor.reads), {flag, regular, backup})
            self.monitor.active = False

    def test_partial_readers_do_not_rescan_all_changes_after_each_read(self):
        class Changes(dict):
            scans = 0

            def __iter__(self):
                self.scans += 1
                return super().__iter__()

        flag, regular, backup = self.change_flags("regular", "backup")
        changes = Changes(self.state.changes)
        self.state.changes = changes
        self.monitor.begin()
        for _ in range(10):
            self.assertTrue(choose_flag(False))
        self.assertEqual(set(self.monitor.reads), {flag})
        scans = changes.scans
        for _ in range(10):
            self.assertEqual(read_pair(False), (True, True))
        self.assertEqual(changes.scans, scans)
        self.assertEqual(set(self.monitor.reads), {flag, regular})
        self.assertTrue(choose_flag(True))
        self.assertEqual(set(self.monitor.reads), {flag, regular, backup})

    def test_new_change_rearms_the_same_partially_disabled_reader(self):
        flag, backup = self.change_flags("backup")
        self.addCleanup(setattr, Settings, "regular", Settings.regular)
        self.monitor.begin()
        for _ in range(10):
            self.assertTrue(choose_flag(False))
        self.assertEqual(set(self.monitor.reads), {flag})
        events = sys.monitoring.get_local_events(self.monitor.tool, choose_flag.__code__)
        self.assertFalse(events & sys.monitoring.events.PY_START)
        Settings.regular = True
        self.monitor.active = False
        self.state.advance(RecordedTest("new setting", {}), self.monitor.writes)
        self.monitor.begin()
        self.assertTrue(choose_flag(False))
        self.assertTrue(choose_flag(True))
        self.assertEqual(set(self.monitor.reads), {flag, backup})

    def test_shared_price_reader_keeps_each_modules_pending_rate(self):
        modules = [types.ModuleType(__name__ + suffix) for suffix in (".east", ".west")]
        with patch.dict(sys.modules, {m.__name__: m for m in modules}):
            for module in modules:
                module.RATE = module.SURCHARGE = 0
                module.price = types.FunctionType(price.__code__, vars(module))
            self.state.advance(RecordedTest("import", {}), {})
            self.monitor.install()
            if self.monitor.tool is None:
                self.skipTest("monitoring is unavailable")
            for module in modules:
                module.RATE = 10
                module.SURCHARGE = 20
            self.state.advance(RecordedTest("prices", {}), {})
            for first, second in (modules, modules[::-1]):
                self.monitor.begin()
                for _ in range(10):
                    self.assertEqual(first.price(False), 10)
                self.assertEqual(set(self.monitor.reads), {("global", first.__name__ + ".RATE")})
                self.assertEqual(second.price(False), 10)
                self.assertEqual(first.price(True), 30)
                self.assertEqual(second.price(True), 30)
                expected = {("global", m.__name__ + "." + name)
                            for m in modules for name in ("RATE", "SURCHARGE")}
                self.assertEqual(set(self.monitor.reads), expected)
                self.monitor.active = False

    def test_swapping_changed_settings_reselects_readers(self):
        flag, = self.change_flags()
        backup = ("class", __name__ + ".Settings.backup")
        self.addCleanup(setattr, Settings, "backup", Settings.backup)
        self.monitor.begin()
        self.assertTrue(read_flag())
        self.assertEqual(set(self.monitor.reads), {flag})
        Settings.flag = False
        Settings.backup = True
        self.monitor.active = False
        self.state.advance(RecordedTest("swap", {}), self.monitor.writes)
        self.monitor.begin()
        mask = sys.monitoring.get_local_events(self.monitor.tool, read_flag.__code__)
        self.assertFalse(mask & sys.monitoring.events.INSTRUCTION)
        self.assertTrue(choose_flag(True))
        self.assertEqual(set(self.monitor.reads), {backup})

    def test_retries_readers_after_the_code_limit(self):
        flag, = self.change_flags()
        for _ in range(2):
            with patch("traceflow._why.monitor._MAX_CODES", len(self.monitor.targets)):
                self.monitor.begin()
                self.assertTrue(read_flag())
                self.assertFalse(self.monitor.reads)
                self.assertNotIn(id(read_flag.__code__), self.monitor.watching)
            self.monitor.active = False
            self.monitor.begin()
            self.assertTrue(read_flag())
            self.assertTrue(read_flag())
            self.assertIn(flag, self.monitor.reads)
            self.monitor.active = False

    def test_shared_code_tracks_reads_in_each_functions_own_module(self):
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")

        def read():
            return FAILURE

        first, second = [types.ModuleType(__name__ + suffix) for suffix in (".first", ".second")]
        with patch.dict(sys.modules, {m.__name__: m for m in (first, second)}):
            for module in (first, second):
                module.FAILURE = False
                module.read = types.FunctionType(read.__code__, vars(module))
            self.state.advance(RecordedTest("import", {}), {})
            second.FAILURE = True
            self.state.advance(RecordedTest("writer", {}), {})
            self.monitor.begin()
            self.assertFalse(first.read())
            self.assertFalse(self.monitor.reads)
            self.assertTrue(second.read())
            self.assertEqual(set(self.monitor.reads), {("global", second.__name__ + ".FAILURE")})

            self.monitor.active = False
            first.FAILURE = True
            self.state.advance(RecordedTest("second writer", {}), {})
            for early, late in ((first, second), (second, first)):
                self.monitor.begin()
                for _ in range(10):
                    self.assertTrue(early.read())
                self.assertEqual(set(self.monitor.reads), {("global", early.__name__ + ".FAILURE")})
                self.assertTrue(late.read())
                self.assertEqual(len(self.monitor.reads), 2)
                self.monitor.active = False

    def test_replacing_a_reader_invalidates_the_selection_for_the_same_names(self):
        flag = self.track_flag()
        Settings.flag = True
        module = sys.modules[__name__]
        previous = read_flag
        for _ in range(2):
            replacement = types.FunctionType(previous.__code__.replace(), vars(module))
            with patch.object(module, "read_flag", replacement):
                self.monitor.active = False
                self.state.advance(RecordedTest("replace", {}), self.monitor.writes)
                self.monitor.begin()
                self.assertEqual(sys.monitoring.get_local_events(self.monitor.tool, previous.__code__), 0)
                self.assertTrue(read_flag())
                self.assertIn(flag, self.monitor.reads)
            previous = replacement

    def test_reader_bound_to_different_globals_during_a_test(self):
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")

        def read():
            return FAILURE

        first, second = [types.ModuleType(__name__ + suffix) for suffix in (".first", ".second")]
        with patch.dict(sys.modules, {m.__name__: m for m in (first, second)}):
            for module in (first, second):
                module.FAILURE = 0
                module.read = types.FunctionType(read.__code__.replace(), vars(module))
            self.state.advance(RecordedTest("import", {}), {})
            first.FAILURE, second.FAILURE = 1, 2
            self.state.advance(RecordedTest("writer", {}), {})
            self.monitor.begin()
            self.assertEqual(first.read(), 1)
            rebound = types.FunctionType(first.read.__code__, vars(second))
            self.assertEqual(rebound(), 2)
            expected = {("global", m.__name__ + ".FAILURE") for m in (first, second)}
            self.assertEqual(set(self.monitor.reads), expected)

    def track_prices_with_coverage(self, *functions, on_line=None, warm_up=None):
        api = sys.monitoring
        if any(api.get_tool(i) is not None for i in (3, 4)):
            self.skipTest("requires two free monitoring slots")
        lines = []

        def cover(code, line):
            lines.append(line)
            if on_line:
                return on_line(line)
            return api.DISABLE

        api.use_tool_id(3, "line coverage")
        self.addCleanup(api.free_tool_id, 3)
        api.register_callback(3, api.events.LINE, cover)
        self.addCleanup(api.register_callback, 3, api.events.LINE, None)
        for func in functions:
            api.set_local_events(3, func.__code__, api.events.LINE)
            self.addCleanup(api.set_local_events, 3, func.__code__, 0)
        if warm_up:
            warm_up()
        self.monitor.install()
        prices = patch.multiple(sys.modules[__name__], RATE=10, SURCHARGE=20)
        prices.start()
        self.addCleanup(prices.stop)
        self.state.advance(RecordedTest("prices", {}), {})
        self.monitor.begin()
        return lines

    def restart_coverage(self, func):
        api = sys.monitoring
        self.monitor.active = False
        api.set_local_events(3, func.__code__, 0)
        api.set_local_events(3, func.__code__, api.events.LINE)
        self.monitor.begin()

    def test_multiline_return_after_coverage_restarts(self):
        lines = self.track_prices_with_coverage(surcharge)
        key = ("global", __name__ + ".SURCHARGE")
        line = surcharge.__code__.co_firstlineno + 2
        for attempt in range(2):
            if attempt:
                self.restart_coverage(surcharge)
            self.assertEqual(surcharge(), 20)
            self.assertIn(key, self.monitor.reads)
            self.assertEqual(self.monitor.reads[key]["site"]["line"], line)
        self.assertEqual(lines.count(line), 2)

    def test_coverage_restarts_after_another_reader_ran_first(self):
        self.track_prices_with_coverage(extra_charge)
        key = ("global", __name__ + ".SURCHARGE")
        self.assertEqual(price(True), 30)
        self.assertEqual(extra_charge(True), 20)
        self.assertEqual(self.monitor.reads[key]["site"]["line"], price.__code__.co_firstlineno + 2)
        self.restart_coverage(extra_charge)
        self.assertEqual(extra_charge(True), 20)
        self.assertIn(key, self.monitor.reads)
        self.assertEqual(self.monitor.reads[key]["site"]["line"], extra_charge.__code__.co_firstlineno + 3)

    def test_coverage_restart_keeps_the_first_read_and_teardown_write(self):
        self.track_prices_with_coverage(update_charge, surcharge)
        key = ("global", __name__ + ".SURCHARGE")
        code = update_charge.__code__
        first = code.co_firstlineno
        self.assertEqual(surcharge(), 20)
        for _ in range(100):
            self.assertEqual(update_charge(True), 20)
        if id(code) not in self.monitor.line_plans:
            self.assertIn(id(code), self.monitor.pending_writers)
        self.restart_coverage(update_charge)
        self.assertEqual(update_charge(True), 20)
        self.assertIn(key, self.monitor.reads)
        self.assertEqual(self.monitor.reads[key]["site"]["line"], first + 6)
        self.monitor.phase = "teardown"
        self.assertFalse(update_charge(False, 5))
        self.assertEqual(self.monitor.writes[key]["site"]["line"], first + 3)
        self.assertEqual(self.monitor.writes[key]["phase"], "teardown")
        self.assertEqual(self.monitor.reads[key]["phase"], "setup")
        self.assertFalse(self.state.limits)

    def test_line_coverage_keeps_the_first_read_on_a_late_branch(self):
        lines = self.track_prices_with_coverage(price)
        rate = ("global", __name__ + ".RATE")
        surcharge = ("global", __name__ + ".SURCHARGE")
        first = price.__code__.co_firstlineno
        for _ in range(2):
            for _ in range(10):
                self.assertEqual(price(False), 10)
            self.assertEqual(set(self.monitor.reads), {rate})
            self.assertEqual(price(True), 30)
            self.assertEqual(self.monitor.reads[rate]["site"]["line"], first + 3)
            self.assertEqual(self.monitor.reads[surcharge]["site"]["line"], first + 2)
            self.monitor.active = False
            self.monitor.begin()
        self.assertEqual(lines, [first + 1, first + 3, first + 2])
        self.assertFalse(self.state.limits)

    def test_line_coverage_does_not_credit_a_skipped_branch_at_a_join(self):
        self.track_prices_with_coverage(choose_rate)
        self.assertEqual(choose_rate(True), 11)
        self.assertEqual(set(self.monitor.reads), {("global", __name__ + ".RATE")})
        self.assertEqual(choose_rate(False), 21)
        self.assertIn(("global", __name__ + ".SURCHARGE"), self.monitor.reads)

    def test_existing_line_coverage_keeps_the_first_short_circuit_read(self):
        lines = self.track_prices_with_coverage(extra_charge)
        surcharge = ("global", __name__ + ".SURCHARGE")
        line = extra_charge.__code__.co_firstlineno + 3
        for _ in range(2):
            for _ in range(12):
                self.assertFalse(extra_charge(False))
            self.assertFalse(self.monitor.reads)
            self.assertEqual(extra_charge(True), 20)
            self.assertEqual(self.monitor.reads[surcharge]["site"]["line"], line)
            self.monitor.active = False
            self.monitor.begin()
        self.assertEqual(lines.count(line), 1)
        self.assertFalse(self.state.limits)

    def test_worker_does_not_take_the_test_threads_first_read(self):
        self.track_prices_with_coverage(extra_charge, surcharge)
        key = ("global", __name__ + ".SURCHARGE")
        with ThreadPoolExecutor(1) as pool:
            self.assertEqual(pool.submit(extra_charge, True).result(timeout=10), 20)
        self.assertNotIn(key, self.monitor.reads)
        self.assertFalse(extra_charge(False))
        self.assertEqual(surcharge(), 20)
        self.assertEqual(self.monitor.reads[key]["site"]["line"], surcharge.__code__.co_firstlineno + 2)
        self.monitor.active = False
        self.monitor.begin()
        self.assertEqual(extra_charge(True), 20)
        self.assertEqual(self.monitor.reads[key]["site"]["line"], extra_charge.__code__.co_firstlineno + 3)

    def test_nested_branch_keeps_lines_already_disabled_by_coverage(self):
        lines = self.track_prices_with_coverage(selected_charge, warm_up=lambda: selected_charge(False, False))
        first = selected_charge.__code__.co_firstlineno
        for _ in range(10):
            self.assertFalse(selected_charge(False, False))
        self.assertFalse(self.monitor.reads)
        self.assertEqual(selected_charge(True, True), 10)
        self.assertEqual(set(self.monitor.reads), {("global", __name__ + ".RATE")})
        self.assertEqual(selected_charge(True, False), 20)
        self.assertEqual(self.monitor.reads["global", __name__ + ".SURCHARGE"]["site"]["line"], first + 4)
        self.assertEqual(lines.count(first + 2), 1)
        self.assertEqual(lines.count(first + 4), 1)

    def test_partially_covered_condition_can_take_the_other_path_later(self):
        lines = self.track_prices_with_coverage(adjusted_charge, warm_up=lambda: adjusted_charge(False))
        surcharge = ("global", __name__ + ".SURCHARGE")
        line = adjusted_charge.__code__.co_firstlineno + 3
        for _ in range(2):
            self.monitor.begin()
            for _ in range(128):
                self.assertEqual(adjusted_charge(False), 2)
            self.assertFalse(self.monitor.reads)
            self.assertEqual(adjusted_charge(True), 20)
            self.assertEqual(self.monitor.reads[surcharge]["site"]["line"], line)
            self.monitor.active = False
        self.assertEqual(lines.count(line), 1)
        self.assertFalse(self.state.limits)

    def test_coverage_interruption_does_not_count_an_unexecuted_read(self):
        line = extra_charge.__code__.co_firstlineno + 3

        def interrupt_once(number):
            if number == line and lines.count(line) == 1:
                raise ValueError("stopped before the read")
            return sys.monitoring.DISABLE

        lines = self.track_prices_with_coverage(extra_charge, on_line=interrupt_once)
        with self.assertRaisesRegex(ValueError, "stopped before the read"):
            extra_charge(True)
        self.assertFalse(self.monitor.reads)
        self.assertFalse(extra_charge(False))
        self.assertFalse(self.monitor.reads)
        self.assertEqual(extra_charge(True), 20)
        self.assertEqual(self.monitor.reads["global", __name__ + ".SURCHARGE"]["site"]["line"], line)
        self.assertFalse(self.state.limits)

    def test_skipped_branch_retires_when_another_helper_reads_the_setting(self):
        self.track_prices_with_coverage(adjusted_charge, warm_up=lambda: adjusted_charge(False))
        key = ("global", __name__ + ".SURCHARGE")
        self.assertEqual(adjusted_charge(False), 2)
        self.assertNotIn(key, self.monitor.reads)
        self.assertEqual(surcharge(), 20)
        for _ in range(128):
            self.assertEqual(adjusted_charge(False), 2)
        self.assertIsNone(self.monitor.skipped_edge)
        self.assertIn("RATE", self.monitor.unread)
        self.assertEqual(self.monitor.reads[key]["site"]["line"], surcharge.__code__.co_firstlineno + 2)
        self.restart_coverage(adjusted_charge)
        self.assertEqual(adjusted_charge(True), 20)
        self.assertEqual(self.monitor.reads[key]["site"]["line"], adjusted_charge.__code__.co_firstlineno + 3)

    def test_rearming_an_inline_body_preserves_one_shot_coverage(self):
        with patch.object(sys.modules[__name__], "adjusted_charge",
                          lambda express: ((2 if not express
                                            else SURCHARGE)
                                           or 3)):
            control = types.FunctionType(adjusted_charge.__code__.replace(), globals())
            lines = self.track_prices_with_coverage(adjusted_charge, control,
                                                    warm_up=lambda: adjusted_charge(False))
            warm = lines.copy()
            lines.clear()
            for express in (False, False, True, False, True):
                control(express)
            expected = lines.copy()
            lines[:] = warm
            for express in (False, True, False, True):
                self.monitor.active = False
                self.monitor.begin()
                if not express:
                    self.assertEqual(surcharge(), 20)
                self.assertEqual(adjusted_charge(express), 20 if express else 2)
                self.assertIn(("global", __name__ + ".SURCHARGE"), self.monitor.reads)
            self.assertEqual(lines, expected)

    def test_generator_only_records_the_branch_that_reaches_yield(self):
        lines = self.track_prices_with_coverage(charge_items)
        charges = charge_items([False, True, False, True])
        self.addCleanup(charges.close)
        line = charge_items.__code__.co_firstlineno + 4
        key = ("global", __name__ + ".SURCHARGE")
        for attempt in range(2):
            if attempt:
                self.restart_coverage(charge_items)
            self.assertIs(next(charges), False)
            self.assertFalse(self.monitor.reads)
            self.assertEqual(next(charges), 20)
            self.assertIn(key, self.monitor.reads)
            self.assertEqual(self.monitor.reads[key]["site"]["line"], line)
        self.assertEqual(lines.count(line), 2)
        self.assertFalse(self.state.limits)

    def test_first_of_two_reads_survives_selective_line_coverage(self):
        first = repeated_rate.__code__.co_firstlineno + 2

        def cover_once(line):
            if line == first:
                return sys.monitoring.DISABLE

        self.track_prices_with_coverage(repeated_rate, on_line=cover_once)
        self.assertEqual(repeated_rate(), 20)
        self.assertEqual(self.monitor.reads["global", __name__ + ".RATE"]["site"]["line"], first)

    def test_single_line_reader_preserves_the_coverage_stream(self):
        with patch.object(sys.modules[__name__], "price", lambda: RATE):
            control = types.FunctionType(price.__code__.replace(), globals())
            lines = self.track_prices_with_coverage(price)
            api = sys.monitoring
            api.set_local_events(3, control.__code__, api.events.LINE)
            self.addCleanup(api.set_local_events, 3, control.__code__, 0)
            self.assertEqual((control(), control()), (10, 10))
            self.assertNotIn(("global", __name__ + ".RATE"), self.monitor.reads)
            expected = lines.copy()
            lines.clear()
            self.assertEqual(price(), 10)
            self.assertEqual(price(), 10)
            first = price.__code__.co_firstlineno
            self.assertEqual(self.monitor.reads["global", __name__ + ".RATE"]["site"]["line"], first)
            self.assertEqual(lines, expected)

    def test_cached_source_location_keeps_each_tests_phase_and_fixture(self):
        self.track_prices_with_coverage(price)
        rate = ("global", __name__ + ".RATE")
        self.monitor.fixture = "catalog"
        self.assertEqual(price(False), 10)
        setup = self.monitor.reads[rate]
        self.monitor.active = False
        self.monitor.begin()
        self.monitor.phase = "call"
        self.assertEqual(price(False), 10)
        call = self.monitor.reads[rate]
        self.assertEqual(setup["phase"], "setup")
        self.assertEqual(setup["fixture"], "catalog")
        self.assertEqual(call["phase"], "call")
        self.assertNotIn("fixture", call)
        self.assertEqual(call["site"], setup["site"])
        self.assertIsNot(call["site"], setup["site"])

    def test_coverage_installed_inside_an_active_reader(self):
        self.track_prices_with_coverage(self.test_coverage_installed_inside_an_active_reader)
        self.assertEqual(RATE, 10)
        self.assertIn(("global", __name__ + ".RATE"), self.monitor.reads)

    def test_line_coverage_preserves_multiline_read_locations(self):
        self.track_prices_with_coverage(total_price)
        first = total_price.__code__.co_firstlineno
        for _ in range(2):
            self.assertEqual(total_price(), 30)
            sites = {key[1]: event["site"]["line"] for key, event in self.monitor.reads.items()}
            self.assertEqual(sites, {__name__ + ".RATE": first + 2, __name__ + ".SURCHARGE": first + 3})
            self.monitor.active = False
            self.monitor.begin()

    def track_lines_on_entry(self, func):
        api = sys.monitoring
        slot = next((i for i in (1, 5) if api.get_tool(i) is None), None)
        if slot is None:
            self.skipTest("requires a free slot for line coverage")
        lines = []

        def start(code, offset):
            api.set_local_events(slot, code, api.events.LINE)

        def cover(code, line):
            lines.append(line)
            return api.DISABLE

        api.use_tool_id(slot, "coverage on entry")
        self.addCleanup(api.free_tool_id, slot)
        for event, callback in ((api.events.PY_START, start), (api.events.LINE, cover)):
            api.register_callback(slot, event, callback)
            self.addCleanup(api.register_callback, slot, event, None)
        api.set_local_events(slot, func.__code__, api.events.PY_START)
        self.addCleanup(api.set_local_events, slot, func.__code__, 0)
        return lines

    def test_second_line_collector_keeps_the_first_collectors_events(self):
        second = self.track_lines_on_entry(price)
        first = self.track_prices_with_coverage(price)
        self.assertEqual(price(False), 10)
        self.assertEqual(set(self.monitor.reads), {("global", __name__ + ".RATE")})
        self.assertEqual(price(True), 30)
        self.assertIn(("global", __name__ + ".SURCHARGE"), self.monitor.reads)
        line = price.__code__.co_firstlineno
        self.assertEqual(first, [line + 1, line + 3, line + 2])
        self.assertEqual(second, first)
        self.assertFalse(self.monitor.capture_limits())

    def test_late_collector_preserves_the_taken_branch_and_both_line_streams(self):
        def quote(enabled, local):
            return (SURCHARGE * RATE if (enabled if local else RATE) else 0) + 1

        api = sys.monitoring
        slot = next((i for i in (1, 2, 5) if api.get_tool(i) is None), None)
        if slot is None:
            self.skipTest("requires a second coverage slot")
        control = types.FunctionType(quote.__code__.replace(), globals())
        with patch.object(sys.modules[__name__], "choose_rate", quote):
            first = self.track_prices_with_coverage(quote, control)
            second = []

            def cover(code, line):
                second.append(line)
                return api.DISABLE

            def exercise(reader):
                first.clear()
                second.clear()
                for _ in range(8):
                    self.assertEqual(reader(False, True), 1)
                self.assertFalse(self.monitor.reads)
                api.set_local_events(slot, reader.__code__, api.events.LINE)
                self.addCleanup(api.set_local_events, slot, reader.__code__, 0)
                self.assertEqual(reader(True, True), 201)
                return first.copy(), second.copy()

            api.use_tool_id(slot, "late coverage")
            self.addCleanup(api.free_tool_id, slot)
            api.register_callback(slot, api.events.LINE, cover)
            self.addCleanup(api.register_callback, slot, api.events.LINE, None)
            expected = exercise(control)
            self.assertTrue(expected[1])
            self.assertEqual(exercise(quote), expected)
            for name in ("SURCHARGE", "RATE"):
                event = self.monitor.reads["global", __name__ + "." + name]
                self.assertEqual(event["site"]["line"], quote.__code__.co_firstlineno + 1)

    def test_late_settrace_preserves_the_first_executed_read(self):
        if sys.gettrace() is not None:
            self.skipTest("requires an unused trace hook")
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")
        key = "global", __name__ + ".SURCHARGE"
        first = extra_charge.__code__.co_firstlineno + 3
        lines = []

        def trace(frame, event, arg):
            if frame.f_code is extra_charge.__code__:
                if event == "line":
                    lines.append(frame.f_lineno)
                return trace

        with patch.object(sys.modules[__name__], "SURCHARGE", 20):
            self.state.advance(RecordedTest("writer", {}), {})
            self.monitor.begin()
            sys.settrace(trace)
            try:
                self.assertFalse(extra_charge(False))
                self.assertNotIn(key, self.monitor.reads)
                self.assertEqual(extra_charge(True), 20)
                self.assertEqual(surcharge(), 20)
                self.assertIs(sys.gettrace(), trace)
            finally:
                sys.settrace(None)
            self.assertEqual(lines.count(first), 1)
            self.assertEqual(self.monitor.reads[key]["site"]["line"], first)

    def test_late_instruction_conflict_is_scoped_to_the_current_report(self):
        api = sys.monitoring
        self.track_prices_with_coverage(price)
        self.assertEqual(price(False), 10)
        api.set_local_events(3, price.__code__, api.events.INSTRUCTION)
        self.assertIn("instruction events busy", self.monitor.capture_limits())
        api.set_local_events(3, price.__code__, 0)
        self.assertFalse(self.monitor.capture_limits())

    def test_coverage_on_entry_preserves_a_short_circuit_read(self):
        lines = self.track_lines_on_entry(extra_charge)
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")
        with patch.object(sys.modules[__name__], "SURCHARGE", 20):
            self.state.advance(RecordedTest("prices", {}), {})
            self.monitor.begin()
            self.assertFalse(extra_charge(False))
            self.assertFalse(self.monitor.reads)
            self.assertEqual(extra_charge(True), 20)
            read = self.monitor.reads["global", __name__ + ".SURCHARGE"]
            self.assertEqual(read["site"]["line"], extra_charge.__code__.co_firstlineno + 3)
            self.assertEqual(lines.count(read["site"]["line"]), 1)

    def test_other_instruction_listener_keeps_its_events_and_why_can_retry(self):
        api = sys.monitoring
        if any(api.get_tool(i) is not None for i in (3, 4)):
            self.skipTest("requires two free monitoring slots")
        calls = []

        def listen(code, offset):
            calls.append(code)

        api.use_tool_id(3, "other tool")
        self.addCleanup(api.free_tool_id, 3)
        mask = api.events.INSTRUCTION
        api.register_callback(3, mask, listen)
        self.addCleanup(api.register_callback, 3, mask, None)
        for func in (read_flag, update_flag):
            api.set_local_events(3, func.__code__, mask)
            self.addCleanup(api.set_local_events, 3, func.__code__, 0)
        flag, = self.change_flags()
        self.monitor.begin()
        self.assertTrue(read_flag())
        self.assertTrue(update_flag(False))
        self.assertEqual(set(calls), {read_flag.__code__, update_flag.__code__})
        self.assertIn("instruction events busy", self.state.limits)
        self.assertFalse(self.monitor.reads)

        self.monitor.active = False
        for func in (read_flag, update_flag):
            api.set_local_events(3, func.__code__, 0)
        self.monitor.begin()
        self.assertTrue(read_flag())
        self.assertIn(flag, self.monitor.reads)
        self.assertTrue(update_flag(True))
        self.assertIn(flag, self.monitor.writes)

    def test_distinct_modules_with_equivalent_code_and_replaced_functions(self):
        self.monitor.install()
        if self.monitor.tool is None:
            self.skipTest("monitoring is unavailable")

        def enable():
            global active
            active = True

        names = [__name__ + ".first", __name__ + ".second"]
        modules = {name: types.ModuleType(name) for name in names}
        with patch.dict(sys.modules, modules):
            for module in modules.values():
                module.active = False
                module.enable = types.FunctionType(enable.__code__.replace(), vars(module))
            self.state.advance(RecordedTest("import", {}), {})
            self.monitor.begin()
            for module in modules.values():
                module.enable()
            self.assertEqual(set(self.monitor.writes), {("global", name + ".active") for name in names})
            self.monitor.active = False
            second = modules[names[1]]
            old = second.enable
            second.enable = types.FunctionType(enable.__code__.replace(), vars(second))
            self.state.advance(RecordedTest("swap", {}), self.monitor.writes)
            self.monitor.begin()
            self.assertEqual(sys.monitoring.get_local_events(self.monitor.tool, old.__code__), 0)
            old()
            self.assertFalse(self.monitor.writes)
            second.enable()
            self.assertIn(("global", names[1] + ".active"), self.monitor.writes)
