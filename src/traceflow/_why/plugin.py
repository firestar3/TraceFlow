"""Single-worker pytest history, including setup and teardown."""

import os
from contextlib import contextmanager
from pathlib import Path
from types import FunctionType, MethodType

import pytest

from .model import Sources, Test, command, printable, references, signature
from .monitor import Monitor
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
        self.monitor = None
        self.current = None
        self.pending = []
        self.messages = []
        self.errors = set()
        self.count = 0

    @contextmanager
    def _diagnostic(self, stage, stop=False):
        # Never wrap pytest's own execution here. Only observer errors are recoverable.
        try:
            yield
        except Exception as error:  # noqa: BLE001
            self.errors.add(stage + " " + type(error).__name__)
            if stop:
                self._stop()

    def _stop(self):
        if self.monitor:
            with self._diagnostic("monitor cleanup"):
                self.monitor.close()
            self.monitor = None

    def pytest_unconfigure(self):
        self._stop()

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        self.count += 1
        with self._diagnostic("recording", stop=True):
            if self.count == 1:
                self.state = State(self.sources, self.config.getoption("traceflow_module"),
                                   self.config.getoption("traceflow_env"))
                self.monitor = Monitor(self.state)
                self.monitor.install()
            if self.monitor:
                self.current = Test(item.nodeid, {"order": self.count, "outcome": "passed"})
                self.monitor.begin()
        try:
            yield
        finally:
            if self.monitor:
                self.monitor.active = False
                with self._diagnostic("state capture", stop=True):
                    if self.state.advance(self.current, self.monitor.writes):
                        self.current.identify(item, self.sources)
            self.current = None

    @pytest.hookimpl(hookwrapper=True)
    def pytest_fixture_setup(self, fixturedef):
        monitor = self.monitor
        if not monitor or not monitor.active:
            yield
            return
        previous = monitor.fixture
        monitor.fixture = {"name": printable(fixturedef.argname), "scope": fixturedef.scope}
        func = fixturedef.func
        if type(func) is FunctionType or type(func) is MethodType:
            monitor.fixtures[func.__code__] = monitor.fixture
        try:
            yield
        finally:
            monitor.fixture = previous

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
            self.errors.add("100 failure report limit")
            return
        with self._diagnostic("failure capture"):
            self.current.identify(item, self.sources)
            self._failure(signature(call, self.sources), references(call, self.sources))

    def _failure(self, failure, names):
        groups = self.state.candidates(self.monitor.reads, self.current, names)
        observed = any(r["read"] for _, resources in groups for r in resources)
        limits = set(self.state.limits)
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
                "command": command(earlier, self.current),
            })
        report = {
            "schema": "traceflow.why/1", "test": self.current.public, "failure": failure,
            "verdict": "observed" if observed else "unconfirmed",
            "candidates": candidates, "checks": [], "limits": sorted(limits),
            "capture": "local events" if self.monitor.tool is not None else "boundaries",
        }
        self.pending.append((self.current, suspects, report))

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session, exitstatus):
        self._stop()
        for test, suspects, report in self.pending:
            if self.verifier and exitstatus == 1:
                with self._diagnostic("verification"):
                    self.verifier.verify(test, report["failure"], suspects, report)
            with self._diagnostic("report output"):
                page = save(self.directory, report)
                self.messages.extend(describe(report, page))
            if self.github:
                with self._diagnostic("GitHub output"):
                    self.messages.append(github(report, self.summary))

    def pytest_terminal_summary(self, terminalreporter):
        for message in self.messages:
            terminalreporter.write_line(message)
        if self.errors:
            terminalreporter.write_line("TraceFlow Why incomplete (" + ", ".join(sorted(self.errors)) + ")")
