"""Single-worker pytest history, including setup and teardown."""

import os
from collections import deque
from contextlib import contextmanager
from pathlib import Path

import pytest

from .._output import class_name
from .model import Sources, Test, command, printable, references, signature
from .monitor import Monitor
from .order import shuffle
from .report import describe, github, save, suggestion
from .state import State
from .verify import Verifier

_MAX_FAILURES = 100
_MAX_CANDIDATES = 3
_MAX_RESOURCES = 12


class Why:
    def __init__(self, config):
        self.config = config
        self.directory = config.invocation_params.dir / Path(config.getoption("traceflow_dir"))
        self.github = config.getoption("traceflow_github")
        # A test can change the environment or cwd before the session ends.
        summary = os.getenv("GITHUB_STEP_SUMMARY") if self.github else None
        self.summary = config.invocation_params.dir / summary if summary else None
        self.sources = Sources(config.rootpath)
        self.verifier = Verifier(config) if config.getoption("traceflow_verify") else None
        self.history = deque(maxlen=64) if config.getoption("traceflow_bisect") else None
        self.seed = config.getoption("traceflow_shuffle")
        self.replay_options = []
        self.monitor = None
        self.current = None
        self.pending = []
        self.triage = [] if config.getoption("traceflow_triage") else None
        self.messages = []
        self.errors = set()
        self.count = 0

    @contextmanager
    def _diagnostic(self, stage):
        # Never wrap pytest's own execution here. Only observer errors are recoverable.
        try:
            yield
        except Exception as error:  # noqa: BLE001
            self._record_error(stage, error)

    def _record_error(self, stage, error, stop=False):
        self.errors.add(stage + " " + class_name(type(error)))
        if stop:
            self._stop()

    def _stop(self):
        if self.monitor:
            with self._diagnostic("monitor cleanup"):
                self.monitor.close()
            self.monitor = None

    def pytest_unconfigure(self):
        self._stop()

    def pytest_sessionstart(self, session):
        if self.seed is not None:
            self.messages.append(f"TraceFlow Why · repeat the order with --traceflow-shuffle={self.seed}")
        # pytest-randomly resolves 'last' and automatic seeds in pytest_configure.
        seed = self.config.getoption("randomly_seed", default=None)
        if type(seed) is int:
            self.replay_options = [f"--randomly-seed={seed}", "--randomly-dont-reorganize"]
            if not self.config.getoption("randomly_reset_seed", default=True):
                self.replay_options.append("--randomly-dont-reset-seed")
            if self.verifier:
                self.verifier.randomly = self.replay_options

    def pytest_report_header(self):
        if self.seed is not None:
            return f"TraceFlow shuffle seed {self.seed}"

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items):
        if self.seed is not None:
            shuffle(items, self.seed)

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        self.count += 1
        try:
            if self.count == 1:
                self.state = State(self.sources, self.config.getoption("traceflow_module"),
                                   self.config.getoption("traceflow_env"))
                self.monitor = Monitor(self.state)
                self.monitor.install()
            if self.monitor:
                self.current = Test(item.nodeid, {"order": self.count, "outcome": "passed"})
                self.monitor.begin()
        except Exception as error:  # noqa: BLE001
            self._record_error("recording", error, stop=True)
        try:
            yield
        finally:
            if self.monitor:
                self.monitor.active = False
                try:
                    changed = self.state.advance(self.current, self.monitor.writes)
                    if changed or self.history is not None:
                        self.current.identify(item, self.sources)
                    if self.history is not None:
                        self.history.append(self.current)
                except Exception as error:  # noqa: BLE001
                    self._record_error("state capture", error, stop=True)
            self.current = None

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        """Pytest runs finalizers in reverse order, so enter and leave surround cleanup too."""
        monitor = self.monitor
        if not monitor or not monitor.active or monitor.tool is None:
            yield
            return
        fixture = {"name": printable(fixturedef.argname), "scope": request.scope}
        previous = None

        def enter():
            nonlocal previous
            previous = monitor.fixture
            monitor.fixture = fixture

        def leave():
            monitor.fixture = previous

        request.addfinalizer(leave)
        enter()
        try:
            yield
        finally:
            leave()
            request.addfinalizer(enter)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self):
        if self.monitor:
            self.monitor.phase = "call"

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self):
        if self.monitor:
            self.monitor.phase = "teardown"

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        result = yield
        if not self.monitor or not self.current:
            return
        outcome = result.get_result()
        if not outcome.failed:
            if outcome.skipped and self.current.public["outcome"] == "passed":
                self.current.public["outcome"] = "skipped"
            return
        self.current.public["outcome"] = "failed"
        if len(self.pending) >= _MAX_FAILURES:
            self.errors.add(f"{_MAX_FAILURES} failure report limit")
            return
        with self._diagnostic("failure capture"):
            self.current.identify(item, self.sources)
            self._failure(signature(call, self.sources), references(call, self.sources))

    def _failure(self, failure, names):
        groups = self.state.candidates(self.monitor.reads, self.current, names)
        observed = any(r["read"] for _, resources in groups for r in resources)
        limits = self.monitor.capture_limits()
        if len(groups) > _MAX_CANDIDATES:
            limits.add("candidate limit")
        candidates, suspects = [], []
        for earlier, changes in groups[:_MAX_CANDIDATES]:
            suspects.append(earlier)
            if len(changes) > _MAX_RESOURCES:
                limits.add("resource limit")
            resources = changes[:_MAX_RESOURCES]
            for change in resources:
                change["suggestion"] = suggestion(change)
            candidates.append({
                "test": earlier.public, "changes": resources,
                "command": command(earlier, self.current, options=self.replay_options),
            })
        report = {
            "schema": "traceflow.why/1", "test": self.current.public, "failure": failure,
            "verdict": "observed" if observed else "unconfirmed",
            "candidates": candidates, "checks": [], "limits": sorted(limits),
            "capture": "local events" if self.monitor.tool is not None else "boundaries",
        }
        if self.seed is not None:
            report["shuffle_seed"] = self.seed
        if self.triage is not None and hasattr(self.config, "workerinput"):
            report["worker"] = printable(self.config.workerinput["workerid"])
        if self.replay_options:
            report["randomly_seed"] = self.config.getoption("randomly_seed")
        prefix = None
        if self.history is not None:
            prefix = tuple(t for t in self.history if t.public["outcome"] == "passed"
                           and t.nodeid != self.current.nodeid)
            if len(self.history) < self.count - 1:
                report["limits"].append("64-test search window")
            if len(prefix) != len(self.history):
                report["limits"].append("non-passing or repeated target tests excluded")
        self.pending.append((self.current, suspects, report, prefix))

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        if self.triage is None:
            return
        if error:
            self.errors.add("missing worker reports")
            return
        with self._diagnostic("worker reports"):
            batch = node.workeroutput["traceflow_triage"]
            self.triage.extend(batch["reports"])
            self.errors.update(batch["warnings"])

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session, exitstatus):
        self._stop()
        for test, suspects, report, prefix in self.pending:
            if self.verifier and exitstatus == 1:
                with self._diagnostic("verification"):
                    self.verifier.verify(test, report["failure"], suspects, report, prefix)
            with self._diagnostic("report output"):
                page = save(self.directory, report)
                self.messages.extend(describe(report, page))
            if self.github:
                with self._diagnostic("GitHub output"):
                    self.messages.append(github(report, self.summary))
        if self.triage is not None:
            with self._diagnostic("grouped report"):
                self._finish_triage()

    def _finish_triage(self):
        if self.pending:
            from .triage import parse_report

            self.triage.extend(parse_report(report) for _, _, report, _ in self.pending)
        if hasattr(self.config, "workeroutput"):
            self.config.workeroutput["traceflow_triage"] = {"reports": self.triage, "warnings": sorted(self.errors)}
        elif self.triage:
            from .triage import save_triage

            page = save_triage(self.directory, self.triage, self.errors)
            self.messages.append(f"TraceFlow · failure groups for this run · {page}")

    def pytest_terminal_summary(self, terminalreporter):
        for message in self.messages:
            terminalreporter.write_line(message)
        if self.errors:
            terminalreporter.write_line("TraceFlow Why incomplete (" + ", ".join(sorted(self.errors)) + ")")
