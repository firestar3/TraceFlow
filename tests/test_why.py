"""End-to-end pytest projects. Replays use the same Python as the original test."""

import importlib.util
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
class WhyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / ".traceflow"
        self.summary = self.root / "summary.md"

    def write(self, source, filename="test_why_example.py"):
        (self.root / filename).write_text(textwrap.dedent(source), encoding="utf-8")

    def run_tests(self, *args, status=1, mode=True):
        paths = [str(Path(traceflow.__file__).resolve().parents[1]),
                 str(Path(pytest.__file__).resolve().parents[1])]
        env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTEST_ADDOPTS="",
                   PYTEST_PLUGINS="", PYTHONIOENCODING="utf-8", PYTHONUTF8="1",
                   PYTHONPATH=os.pathsep.join(paths), GITHUB_STEP_SUMMARY=str(self.summary))
        env.pop("TRACEFLOW_TEST_FLAG", None)
        cmd = [sys.executable, "-B", "-m", "pytest", "-p", "traceflow.pytest_plugin",
               "-p", "no:cacheprovider", "--rootdir=.", "--confcutdir=.", "--tb=short", "-q"]
        if mode:
            cmd.append("--traceflow=why")
        result = subprocess.run(cmd + list(args), check=False, cwd=str(self.root), env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=90)
        self.assertEqual(result.returncode, status, result.stdout)
        self.assertNotIn("INTERNALERROR", result.stdout)
        return result.stdout

    def reports(self):
        return [json.loads(p.read_text(encoding="utf-8")) for p in self.directory.glob("*.json")]

    def test_triage_uses_only_this_run_and_keeps_the_individual_reports(self):
        self.write("""\
            import os
            def test_seed():
                os.environ["TRACEFLOW_TEST_FLAG"] = "private-value"
            def test_first():
                assert not os.getenv("TRACEFLOW_TEST_FLAG")
            def test_second():
                assert not os.getenv("TRACEFLOW_TEST_FLAG")
        """)
        self.directory.mkdir()
        old = self.directory / "why-old.json"
        old.write_text("unrelated", encoding="utf-8")
        for name in ("triage", "triage-2"):
            output = self.run_tests("--traceflow-triage")
            self.assertIn("failure groups for this run", output)
            page = self.directory / (name + ".html")
            payload = page.with_suffix(".json").read_text(encoding="utf-8")
            self.assertIn(payload.strip(), page.read_text(encoding="utf-8"))
            self.assertNotIn("private-value", payload)
            data = json.loads(payload)
            self.assertEqual((data["tests"], data["reports"]), (2, 2))
            group, = data["groups"]
            if hasattr(sys, "monitoring"):
                self.assertEqual(group["verdict"], "observed")
                self.assertEqual(group["reads"][0]["tests"], 2)
            else:
                self.assertEqual(group["verdict"], "unconfirmed")
        self.assertEqual(old.read_text(encoding="utf-8"), "unrelated")
        self.assertEqual(len(list(self.directory.glob("why-*.html"))), 4)

    def test_triage_requires_why_and_stays_quiet_on_success(self):
        self.write("def test_clean(): pass\n")
        self.assertIn("require --traceflow=why", self.run_tests("--traceflow-triage", mode=False, status=4))
        self.run_tests("--traceflow-triage", status=0)
        self.assertFalse(self.directory.exists())

    def test_triage_discloses_a_session_limit_in_the_saved_report(self):
        self.write("""\
            def test_one():
                assert False
            def test_two():
                assert False
        """)
        self.write("""\
            def pytest_sessionstart():
                from traceflow._why import plugin
                plugin._MAX_FAILURES = 1
        """, "conftest.py")
        output = self.run_tests("--traceflow-triage")
        self.assertIn("2 failed", output)
        data = json.loads((self.directory / "triage.json").read_text(encoding="utf-8"))
        self.assertEqual(data["reports"], 1)
        self.assertIn("1 failure report limit", data["warnings"])

    @unittest.skipUnless(importlib.util.find_spec("xdist"), "requires pytest-xdist")
    def test_triage_collects_both_workers_without_double_counting_a_test(self):
        self.write("""\
            import os
            def test_seed():
                os.environ["TRACEFLOW_TEST_FLAG"] = "private-value"
            def test_price():
                assert not os.getenv("TRACEFLOW_TEST_FLAG")
        """)
        output = self.run_tests("--traceflow-triage", "-p", "xdist.plugin", "-n2", "--dist=each")
        self.assertEqual(output.count("failure groups for this run"), 1, output)
        page, = self.directory.glob("triage*.html")
        data = json.loads(page.with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual((data["tests"], data["reports"]), (1, 2))
        group, = data["groups"]
        self.assertEqual([f["worker"] for f in group["failures"]], ["gw0", "gw1"])
        self.assertEqual(len(list(self.directory.glob("why-*.json"))), 2)
        self.assertNotIn("private-value", page.read_text(encoding="utf-8"))

    def test_fixture_cross_file_verified_and_github_summary(self):
        self.write("""
            import os
            import pytest
            @pytest.fixture(scope="module")
            def enable():
                os.environ["TRACEFLOW_TEST_FLAG"] = "private-value"
            def test_enable(enable):
                pass
        """, "test_first.py")
        self.write("""
            import os
            def test_between():
                os.environ["GITHUB_STEP_SUMMARY"] = "unintended.md"
            def test_later():
                assert not os.getenv("TRACEFLOW_TEST_FLAG"), "private-message"
        """, "test_second.py")
        output = self.run_tests("--traceflow-verify", "--traceflow-github", "test_first.py", "test_second.py")
        self.assertIn("order reproduced", output)
        self.assertIn("::notice file=test_second.py,line=6::", output)
        self.assertIn("python -m pytest test_first.py::test_enable test_second.py::test_later", output)
        report, = self.reports()
        self.assertEqual(report["verdict"], "order reproduced")
        self.assertEqual(report["checks"][0], {"order": "alone", "result": "passed"})
        self.assertEqual(report["checks"][-1]["result"], "passed → passed")
        self.assertEqual(report["failure"]["site"], {"file": "test_second.py", "line": 6})
        candidate, = report["candidates"]
        self.assertEqual(candidate["test"]["order"], 1)
        flag = candidate["changes"][0]
        self.assertEqual(flag["name"], "TRACEFLOW_TEST_FLAG")
        self.assertIn("monkeypatch.setenv", flag["suggestion"])
        if hasattr(sys, "monitoring"):
            self.assertEqual(report["capture"], "local events")
            self.assertEqual(flag["write"]["phase"], "setup")
            self.assertEqual(flag["write"]["fixture"], {"scope": "module", "name": "enable"})
            self.assertEqual(flag["write"]["site"], {"file": "test_first.py", "line": 6})
            self.assertEqual(flag["read"]["site"], {"file": "test_second.py", "line": 6})
        else:
            self.assertEqual(report["capture"], "boundaries")
            self.assertIsNone(flag["read"])
        summary = self.summary.read_text(encoding="utf-8")
        self.assertFalse((self.root / "unintended.md").exists())
        self.assertIn("test_first.py::test_enable", summary)
        self.assertNotIn("private", summary + json.dumps(report))

    @unittest.skipUnless(hasattr(sys, "monitoring"), "requires local monitoring")
    def test_fixture_labels_follow_setup_and_cleanup_not_shared_function_code(self):
        self.write("""
            import os
            import pytest
            def seed(value=False):
                if value:
                    os.environ["TRACEFLOW_TEST_FLAG"] = "direct"
            as_fixture = pytest.fixture(name="seed_data")(seed)

            def cleanup(key):
                os.environ[key] = "cleanup"

            def make(key):
                @pytest.fixture
                def resource(request):
                    request.addfinalizer(lambda: cleanup(key + "_HELPER"))
                    yield
                    os.environ[key] = "yes"
                return resource

            first = make("TF_FIRST")
            second = make("TF_SECOND")

            def test_start(seed_data, first, second):
                seed(True)

            def test_end():
                keys = ["TF_FIRST", "TF_SECOND", "TF_FIRST_HELPER", "TF_SECOND_HELPER"]
                values = [os.getenv(key) for key in keys]
                assert not os.getenv("TRACEFLOW_TEST_FLAG") and not any(values)
        """)
        self.run_tests()
        report, = self.reports()
        candidate, = report["candidates"]
        writes = {c["name"]: c["write"] for c in candidate["changes"]}
        self.assertEqual(writes["TRACEFLOW_TEST_FLAG"]["phase"], "call")
        self.assertNotIn("fixture", writes["TRACEFLOW_TEST_FLAG"])
        for fixture in ("first", "second"):
            for suffix in ("", "_HELPER"):
                write = writes["TF_" + fixture.upper() + suffix]
                self.assertEqual(write["phase"], "teardown")
                self.assertEqual(write["fixture"], {"scope": "function", "name": fixture})

    def test_no_reruns_by_default_parameters_and_values_stay_local(self):
        self.write("""
            import os
            import pytest
            def test_first():
                with open("count", "a") as log:
                    log.write("a")
                os.environ["TRACEFLOW_TEST_FLAG"] = "private-value"
            @pytest.mark.parametrize("value", [pytest.param("private-arg", id="private/id")])
            def test_later(value):
                with open("count", "a") as log:
                    log.write("b")
                assert not os.getenv("TRACEFLOW_TEST_FLAG"), "private-message"
        """)
        self.run_tests()
        self.assertFalse(self.summary.exists())
        self.assertEqual((self.root / "count").read_text(), "ab")
        report, = self.reports()
        self.assertEqual(report["checks"], [])
        self.assertEqual(report["verdict"], "observed" if hasattr(sys, "monitoring") else "unconfirmed")
        self.assertIsNone(report["candidates"][0]["command"])
        self.assertTrue(report["test"]["parameterized"])
        for p in self.directory.iterdir():
            data = p.read_text(encoding="utf-8")
            self.assertNotIn("private", p.name + data)
            self.assertNotIn(str(self.root), data)
        self.run_tests("--traceflow-verify")
        self.assertEqual(len(self.reports()), 2)
        self.assertEqual(len(list(self.directory.glob("*.html"))), 2)
        self.assertIn("order reproduced", {r["verdict"] for r in self.reports()})

    def test_independent_failure_suppresses_incidental_read(self):
        self.write("""
            import os
            def test_writer():
                os.environ["TRACEFLOW_TEST_FLAG"] = "yes"
            def test_unrelated():
                os.getenv("TRACEFLOW_TEST_FLAG")
                assert 2 + 2 == 5
        """)
        self.run_tests("--traceflow-verify")
        report, = self.reports()
        self.assertEqual(report["verdict"], "fails alone")
        self.assertEqual(report["candidates"], [])
        self.assertEqual(report["checks"], [{"order": "alone", "result": "same failure"}])

    def test_restoration_skip_xfail_and_pass_are_quiet(self):
        self.write("""
            import os
            import pytest
            def test_set(monkeypatch):
                monkeypatch.setenv("TRACEFLOW_TEST_FLAG", "yes")
            @pytest.mark.skip
            def test_skip():
                pass
            @pytest.mark.xfail
            def test_xfail():
                assert False
            def test_final():
                assert "TRACEFLOW_TEST_FLAG" not in os.environ
        """)
        self.run_tests(status=0)
        self.assertFalse(self.directory.exists())
        self.write("def test_unrelated():\n    assert False\n", "test_other.py")
        self.run_tests("test_why_example.py", "test_other.py")
        report, = self.reports()
        self.assertEqual(report["candidates"], [])
        self.assertEqual(report["verdict"], "unconfirmed")

    def test_late_import_tracks_only_changes_after_the_first_snapshot(self):
        self.write("""
            active = False
            def enable():
                global active
                active = True
            def enabled():
                return active
        """, "feature.py")
        self.write("""
            def test_import():
                import feature
                assert not feature.enabled()
            def test_enable():
                import feature
                feature.enable()
            def test_default():
                import feature
                assert not feature.enabled()
        """)
        self.run_tests("--traceflow-module=feature")
        report, = self.reports()
        candidate, = report["candidates"]
        self.assertEqual(candidate["test"]["order"], 2)
        change, = candidate["changes"]
        self.assertEqual(change["name"], "feature.active")
        if hasattr(sys, "monitoring"):
            self.assertEqual(report["verdict"], "observed")
            self.assertEqual(change["write"]["site"], {"file": "feature.py", "line": 5})
            self.assertEqual(change["read"]["site"], {"file": "feature.py", "line": 7})
        else:
            self.assertEqual(report["verdict"], "unconfirmed")
            self.assertIsNone(change["read"])

    @unittest.skipUnless(hasattr(sys, "monitoring"), "local events need CPython 3.12+")
    def test_coverage_that_stops_before_failure_preserves_the_first_read(self):
        self.write("""\
            DISCOUNT = 0
            def discount(enabled):
                return (
                    enabled
                    and DISCOUNT
                )
            def fallback():
                return DISCOUNT
        """, "pricing.py")
        self.write("""\
            from sys import monitoring
            import pricing

            def test_seed():
                pricing.DISCOUNT = 10

            def test_price():
                code = pricing.discount.__code__
                for _ in range(20):
                    assert not pricing.discount(False)
                monitoring.use_tool_id(2, "line coverage")
                event = monitoring.events.LINE
                try:
                    monitoring.register_callback(2, event, lambda *_: monitoring.DISABLE)
                    monitoring.set_local_events(2, code, event)
                    value = pricing.discount(True)
                finally:
                    monitoring.set_local_events(2, code, 0)
                    monitoring.register_callback(2, event, None)
                    monitoring.free_tool_id(2)
                assert value == pricing.fallback()
                assert value == 0
        """)
        self.run_tests()
        report, = self.reports()
        self.assertEqual(report["verdict"], "observed")
        change, = report["candidates"][0]["changes"]
        self.assertEqual(change["read"]["site"], {"file": "pricing.py", "line": 5})
        self.assertEqual(change["write"]["site"]["line"], 5)
        self.assertFalse(report["limits"])

    @unittest.skipUnless(hasattr(sys, "monitoring"), "local events need CPython 3.12+")
    def test_late_coverage_warning_ends_when_the_collector_detaches(self):
        self.write("""\
            from sys import monitoring
            RATE = 5

            def fee(express):
                return RATE if express else 0

            def test_seed():
                global RATE
                RATE = 10

            def test_covered(request):
                assert fee(False) == 0
                def stop():
                    monitoring.set_local_events(2, fee.__code__, 0)
                    monitoring.register_callback(2, monitoring.events.LINE, None)
                    monitoring.free_tool_id(2)
                monitoring.use_tool_id(2, "late collector")
                request.addfinalizer(stop)
                monitoring.register_callback(2, monitoring.events.LINE, lambda *_: monitoring.DISABLE)
                monitoring.set_local_events(2, fee.__code__, monitoring.events.LINE)
                assert fee(True) == 5

            def test_next():
                assert fee(True) == 5
        """)
        self.run_tests()
        covered, following = sorted(self.reports(), key=lambda report: report["test"]["order"])
        warning = "late line coverage may hide source locations"
        self.assertIn(warning, covered["limits"])
        self.assertNotIn(warning, following["limits"])
        for report in (covered, following):
            self.assertEqual(report["verdict"], "observed")
            change, = report["candidates"][0]["changes"]
            self.assertEqual(change["read"]["site"]["line"], 5)

    def test_import_alias_links_fixture_and_client_across_files(self):
        self.write("RATE = 5\nCOUPON = 0\n", "delivery_config.py")
        self.write("""\
            import delivery_config as options
            def fee():
                return options.RATE
        """, "checkout.py")
        self.write("""\
            import pytest
            import checkout
            import delivery_config as cfg
            @pytest.fixture
            def sale():
                cfg.RATE = 0
                yield
                cfg.COUPON = 3
            @pytest.fixture
            def fresh_cart():
                assert cfg.COUPON == 0
            def test_sale(sale):
                assert checkout.fee() == 0
            def test_standard_fee():
                assert checkout.fee() == 5
            def test_cart(fresh_cart):
                pass
        """)
        self.run_tests()
        fee, cart = sorted(self.reports(), key=lambda r: r["test"]["order"])
        fees = {c["name"]: c for c in fee["candidates"][0]["changes"]}
        carts = {c["name"]: c for c in cart["candidates"][0]["changes"]}
        rate, coupon = fees["delivery_config.RATE"], carts["delivery_config.COUPON"]
        if hasattr(sys, "monitoring"):
            self.assertEqual([fee["verdict"], cart["verdict"]], ["observed", "observed"])
            self.assertEqual(fee["candidates"][0]["changes"][0], rate)
            self.assertEqual(cart["candidates"][0]["changes"][0], coupon)
            self.assertEqual(rate["write"]["site"], {"file": "test_why_example.py", "line": 6})
            self.assertEqual(rate["write"]["fixture"]["name"], "sale")
            self.assertEqual(rate["read"]["site"], {"file": "checkout.py", "line": 3})
            self.assertEqual(coupon["write"]["phase"], "teardown")
            self.assertEqual(coupon["write"]["site"]["line"], 8)
            self.assertEqual(coupon["read"]["fixture"]["name"], "fresh_cart")
            self.assertEqual(coupon["read"]["site"]["line"], 11)
        else:
            self.assertEqual([fee["verdict"], cart["verdict"]], ["unconfirmed", "unconfirmed"])
            for change in (rate, coupon):
                self.assertFalse(change["write"])
                self.assertIsNone(change["read"])

    def test_constructor_reads_the_inherited_setting_changed_by_an_earlier_test(self):
        self.write("""
            class Settings:
                initialized = False
                def __new__(cls):
                    obj = object.__new__(cls)
                    obj.first = not cls.initialized
                    cls.initialized = True
                    return obj
            class Child(Settings):
                pass
            def test_initialize():
                Settings()
            def test_first_use():
                assert Child().first
        """)
        self.run_tests("--traceflow-verify")
        report, = self.reports()
        self.assertEqual(report["verdict"], "order reproduced")
        candidate, = report["candidates"]
        change, = [c for c in candidate["changes"] if c["name"].endswith(".Settings.initialized")]
        self.assertEqual(change["kind"], "class")
        if hasattr(sys, "monitoring"):
            self.assertEqual(change["write"]["site"], {"file": "test_why_example.py", "line": 7})
            self.assertEqual(change["read"]["site"], {"file": "test_why_example.py", "line": 6})
        else:
            self.assertFalse(change["write"])
            self.assertIsNone(change["read"])

    def test_global_use_and_budget_do_not_change_pytest_status(self):
        self.write("""
            FLAG = False
            def test_writer():
                global FLAG
                FLAG = True
            def test_reader():
                assert not FLAG
            def test_again():
                assert not FLAG
        """)
        self.run_tests("--traceflow-verify", "--traceflow-max-replays=1")
        first, second = sorted(self.reports(), key=lambda r: r["test"]["order"])
        self.assertEqual(first["verdict"], "unconfirmed")
        self.assertEqual(first["checks"][-1]["result"], "budget exhausted")
        self.assertEqual(second["checks"][0]["result"], "budget exhausted")
        change = first["candidates"][0]["changes"][0]
        self.assertEqual(change["kind"], "global")
        if hasattr(sys, "monitoring"):
            self.assertEqual(change["write"]["site"]["line"], 5)
            self.assertEqual(change["read"]["site"]["line"], 7)

    def test_teardown_leak_causes_failure_at_setup(self):
        self.write("""
            import os
            import pytest
            @pytest.fixture
            def leaky():
                yield
                os.environ["TRACEFLOW_TEST_FLAG"] = "yes"
            @pytest.fixture
            def check():
                assert "TRACEFLOW_TEST_FLAG" not in os.environ
            def test_start(leaky):
                pass
            def test_end(check):
                pass
        """)
        self.run_tests("--traceflow-verify")
        report, = self.reports()
        self.assertEqual(report["failure"]["phase"], "setup")
        self.assertEqual(report["verdict"], "order reproduced")
        change = report["candidates"][0]["changes"][0]
        if hasattr(sys, "monitoring"):
            self.assertEqual(change["write"]["phase"], "teardown")
            self.assertEqual(change["read"]["phase"], "setup")
            self.assertEqual(change["write"]["fixture"]["name"], "leaky")
            self.assertEqual(change["read"]["fixture"]["name"], "check")

    def test_replay_disabled_on_an_incomplete_selection(self):
        self.write("""
            import os
            def test_first():
                os.environ["TRACEFLOW_TEST_FLAG"] = "yes"
            def test_second():
                assert not os.getenv("TRACEFLOW_TEST_FLAG")
        """)
        self.write("""
            def pytest_collection_modifyitems(items):
                if len(items) == 1:
                    items.clear()
        """, "conftest.py")
        self.run_tests("--traceflow-verify")
        report, = self.reports()
        self.assertEqual(report["checks"][0]["result"], "inconclusive")
        self.assertEqual(report["verdict"], "unconfirmed")

    def test_output_error_does_not_mask_original_failure(self):
        self.write("def test_example():\n    assert False\n")
        self.directory.write_text("keep", encoding="utf-8")
        output = self.run_tests()
        self.assertIn("TraceFlow Why incomplete", output)
        self.assertEqual(self.directory.read_text(), "keep")

    def test_cache_and_mock_changes_are_explained(self):
        self.write("""
            from functools import lru_cache
            @lru_cache()
            def quote(name):
                return 42
            def available():
                return True
        """, "shop.py")
        self.write("""
            from unittest.mock import patch
            import shop
            def test_seed():
                shop.quote("private-product")
                patch.object(shop, "available", return_value=False).start()
            def test_use():
                assert shop.available()
        """)
        self.run_tests("--traceflow-module=shop")
        report, = self.reports()
        changes = {c["kind"]: c for c in report["candidates"][0]["changes"]}
        self.assertIn("cache_clear", changes["cache"]["suggestion"])
        self.assertIn("patcher.stop", changes["mock"]["suggestion"])
        self.assertNotIn("private-product", json.dumps(report))

    def test_filters_exclude_other_keys_and_modules(self):
        self.write("""
            import os
            FLAG = 0
            def test_set():
                global FLAG
                FLAG = 1
                os.environ["TRACEFLOW_TEST_FLAG"] = "one"
                os.environ["TF_IGNORE_ME"] = "two"
            def test_fail():
                assert not os.environ.get("TRACEFLOW_TEST_FLAG")
        """)
        self.run_tests("--traceflow-env=TRACEFLOW_TEST_FLAG", "--traceflow-module=absent_module")
        report, = self.reports()
        changes = report["candidates"][0]["changes"]
        self.assertEqual([r["name"] for r in changes], ["TRACEFLOW_TEST_FLAG"])
        self.assertNotIn("TF_IGNORE_ME", json.dumps(report))

    def test_memory_session_and_existing_profiler(self):
        self.write("""
            import sys
            import tracemalloc
            def profile(frame, event, arg):
                pass
            def test_start():
                sys.setprofile(profile)
                tracemalloc.start()
            def test_ready():
                try:
                    assert sys.getprofile() is profile
                    assert not tracemalloc.is_tracing()
                finally:
                    sys.setprofile(None)
                    tracemalloc.stop()
        """)
        output = self.run_tests()
        reports = self.reports()
        self.assertEqual(len(reports), 1, output)
        report = reports[0]
        self.assertEqual(report["failure"]["site"]["line"], 12)
        change = report["candidates"][0]["changes"][0]
        self.assertEqual(change["name"], "tracemalloc")
        self.assertIn("is_tracing", change["suggestion"])
        if hasattr(sys, "monitoring"):
            self.assertEqual(change["write"]["site"]["line"], 8)
            self.assertEqual(change["read"]["site"]["line"], 12)

    def test_local_pytest_config_cannot_start_recursive_replays(self):
        self.write("[pytest]\naddopts = --traceflow=why --traceflow-verify\n", "pytest.ini")
        self.write("""
            import os
            def test_seed():
                os.environ["TRACEFLOW_TEST_FLAG"] = "yes"
            def test_use():
                assert not os.getenv("TRACEFLOW_TEST_FLAG")
        """)
        self.run_tests(mode=False)
        report, = self.reports()
        self.assertEqual(report["verdict"], "order reproduced")
        self.assertEqual(len(report["checks"]), 3)

    def test_failure_in_teardown_is_classified_by_phase(self):
        self.write("""
            import os
            import pytest
            @pytest.fixture
            def check():
                yield
                assert not os.getenv("TRACEFLOW_TEST_FLAG")
            def test_start():
                os.environ["TRACEFLOW_TEST_FLAG"] = "yes"
            def test_end(check):
                pass
        """)
        self.run_tests("--traceflow-verify")
        report, = self.reports()
        self.assertEqual(report["failure"]["phase"], "teardown")
        self.assertEqual(report["verdict"], "order reproduced")

    def test_bisect_reduces_hidden_state_to_two_tests_and_checks_control(self):
        self.write("""
            from types import SimpleNamespace
            import pytest
            cart = SimpleNamespace(active=False, free=False)
            @pytest.mark.parametrize("key", [pytest.param("private", id="private/id")])
            def test_start(key):
                cart.active = True
            def test_unrelated():
                pass
            def test_apply():
                cart.free = cart.active
            def test_home():
                pass
            def test_checkout():
                assert not cart.free, 'private-message'
        """)
        output = self.run_tests("--traceflow-bisect", "--traceflow-verify", "--traceflow-github",
                                "--traceflow-max-replays=14")
        report, = self.reports()
        self.assertIn("sequence reproduced", output)
        self.assertEqual(report["verdict"], "sequence reproduced")
        self.assertEqual(report["candidates"], [])
        sequence = report["sequence"]
        self.assertEqual(sequence["searched"], 4)
        self.assertEqual([t["order"] for t in sequence["tests"]], [1, 3])
        self.assertIsNone(sequence["command"])
        self.assertEqual(report["checks"][-1], {"order": "target first", "positions": [1, 3],
                                                 "result": "passed → passed → passed"})
        self.assertTrue(any(c.get("positions") == [1, 3] and c["result"] == "passed → passed → same failure"
                            for c in report["checks"]))
        self.assertIn("test_apply", self.summary.read_text(encoding="utf-8"))
        for path in [self.summary, *self.directory.iterdir()]:
            self.assertNotIn("private", path.read_text(encoding="utf-8"))

    def test_bisect_requires_explicit_replays_and_reserves_target_first(self):
        self.write("""
            from types import SimpleNamespace
            settings = SimpleNamespace(tax=0)
            def test_one():
                settings.tax = 5
            def test_unrelated():
                pass
            def test_target():
                assert not settings.tax
        """)
        self.assertIn("requires --traceflow-verify", self.run_tests("--traceflow-bisect", status=4))
        self.run_tests("--traceflow-bisect", "--traceflow-verify", "--traceflow-max-replays=3")
        report, = self.reports()
        self.assertEqual(report["verdict"], "sequence reproduced")
        self.assertEqual(len(report["checks"]), 3)
        self.assertEqual(report["checks"][-1]["order"], "target first")
        self.assertIn("replay budget", report["limits"])
        self.assertIn("::test_one test_why_example.py::test_unrelated", report["sequence"]["command"])

    def test_shuffle_seed_replays_collection_and_reports_zero(self):
        self.write("""
            import pytest
            @pytest.mark.parametrize("value", range(11))
            def test_order(value):
                with open("order", "a") as out:
                    out.write(str(value) + ",")
            def test_target():
                assert False
        """)
        self.run_tests("--traceflow-shuffle=0")
        path = self.root / "order"
        first = path.read_text()
        report, = self.reports()
        self.assertEqual(report["shuffle_seed"], 0)
        self.assertNotEqual(first, "".join(str(i) + "," for i in range(11)))
        path.write_text("")
        output = self.run_tests("--traceflow-shuffle=auto")
        seed = int(output.split("repeat the order with --traceflow-shuffle=")[1].split()[0])
        second = path.read_text()
        path.write_text("")
        self.run_tests("--traceflow-shuffle=" + str(seed))
        self.assertEqual(path.read_text(), second)
        for arg in ("-1", "4294967296", "maybe"):
            self.run_tests("--traceflow-shuffle=" + arg, status=4)
        self.run_tests("--traceflow-shuffle=0", mode=False, status=4)

    def test_why_is_optional_even_when_plugin_is_installed(self):
        self.write("""
            import sys
            def test_no_import():
                assert "traceflow._why" not in sys.modules
        """)
        self.run_tests(mode=False, status=0)
        self.run_tests("--traceflow=all", mode=False, status=0)
        output = self.run_tests("--traceflow-verify", mode=False, status=4)
        self.assertIn("require --traceflow=why", output)
