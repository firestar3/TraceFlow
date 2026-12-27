"""Opt-in pytest reports and test-order diagnostics."""

import hashlib
import itertools
import re
import sys
from pathlib import Path

import pytest

from ._output import class_name


def _positive(value):
    limit = int(value)
    if limit < 1:
        raise ValueError("expected a positive integer")
    return limit


def _seed(value):
    if value == "auto":
        import secrets
        return secrets.randbits(32)
    seed = int(value)
    if not 0 <= seed < 2**32:
        raise ValueError("expected auto or an integer from 0 to 4294967295")
    return seed


def pytest_addoption(parser):
    group = parser.getgroup("traceflow")
    group.addoption(
        "--traceflow", choices=("failed", "all", "why"), nargs="?", const="failed",
        help="Trace test bodies (failed, all) or investigate order dependencies (why)",
    )
    group.addoption(
        "--traceflow-dir", default=".traceflow", metavar="DIR",
        help="Directory for HTML and JSON reports (default: .traceflow)",
    )
    group.addoption(
        "--traceflow-max-calls", type=_positive, default=10000, metavar="N",
        help="Record up to N calls per test (default: 10000)",
    )
    group.addoption(
        "--traceflow-verify", action="store_true",
        help="With why, rerun selected tests in fresh interpreters. Tests can have side effects.",
    )
    group.addoption(
        "--traceflow-shuffle", type=_seed, default=None, metavar="SEED",
        help="With why, shuffle test groups using a 32-bit integer seed or auto",
    )
    group.addoption(
        "--traceflow-bisect", action="store_true",
        help="With why and --traceflow-verify, search the last 64 tests for a reproducing order",
    )
    group.addoption(
        "--traceflow-max-replays", type=_positive, default=None, metavar="N",
        help="Maximum fresh pytest processes per session (default: 9)",
    )
    group.addoption(
        "--traceflow-timeout", type=_positive, default=None, metavar="SECONDS",
        help="Timeout per verification process (default: 30 seconds)",
    )
    group.addoption(
        "--traceflow-github", action="store_true",
        help="With why, add GitHub Actions annotations and a job summary",
    )
    group.addoption(
        "--traceflow-module", action="append", metavar="NAME", default=[],
        help="With why, limit global state tracking to this module or package (repeatable)",
    )
    group.addoption(
        "--traceflow-env", action="append", metavar="KEY", default=[],
        help="With why, limit environment tracking to this name (repeatable)",
    )


def pytest_configure(config):
    mode = config.getoption("traceflow")
    shuffle = config.getoption("traceflow_shuffle") is not None
    why_options = ("verify", "bisect", "github", "module", "env", "max_replays", "timeout")
    if mode != "why" and (shuffle or any(config.getoption("traceflow_" + key) for key in why_options)):
        raise pytest.UsageError("TraceFlow order diagnostics require --traceflow=why")
    if mode:
        if not hasattr(pytest, "StashKey"):
            raise pytest.UsageError("TraceFlow reports require pytest 7 or later")
        if mode == "why":
            from ._why.plugin import Why
            verify = config.getoption("traceflow_verify")
            if config.getoption("traceflow_bisect") and not verify:
                raise pytest.UsageError("--traceflow-bisect requires --traceflow-verify. Tests will run again.")
            distributed = getattr(config.option, "numprocesses", None) or hasattr(config, "workerinput")
            if verify and distributed:
                raise pytest.UsageError("TraceFlow verification needs a single worker. Use -n0.")
            if shuffle and distributed:
                raise pytest.UsageError("TraceFlow shuffling needs a single worker. Use -n0.")
            if shuffle and config.getoption("randomly_reorganize", default=False):
                raise pytest.UsageError("Choose one shuffler. Omit --traceflow-shuffle or use --randomly-dont-reorganize.")
            config.pluginmanager.register(Why(config), "traceflow-why")
        else:
            config.pluginmanager.register(_Reports(config), "traceflow-reports")


def _save(directory, item, recording):
    from ._report import render_html, render_json

    # Parametrized node IDs can include private data. Never use them as labels.
    name = getattr(item, "originalname", None) or "test"
    label = re.sub(r"[^A-Za-z0-9_-]", "_", name)[:64]
    suffix = hashlib.sha256(item.nodeid.encode("utf-8")).hexdigest()[:12]
    title = f"{label}-{suffix}"
    data = (title, recording.calls, recording.truncated)
    html = render_html(*data, incomplete=recording.interrupted)
    payload = render_json(*data, incomplete=recording.interrupted)
    directory.mkdir(parents=True, exist_ok=True)
    for number in itertools.count(1):
        stem = title if number == 1 else f"{title}-{number}"
        page = directory / (stem + ".html")
        trace = directory / (stem + ".json")
        if trace.exists():
            continue
        try:
            stream = page.open("x", encoding="utf-8")
        except FileExistsError:
            continue
        with stream, trace.open("x", encoding="utf-8") as output:
            stream.write(html)
            output.write(payload)
        return page


class _Reports:
    def __init__(self, config):
        self.directory = config.invocation_params.dir / Path(config.getoption("traceflow_dir"))
        self.root = config.rootpath.resolve()
        self.failed_only = config.getoption("traceflow") == "failed"
        self.limit = config.getoption("traceflow_max_calls")
        self.key = pytest.StashKey()
        self.saved = 0
        self.skipped = 0
        self.errors = set()

    @pytest.hookimpl(hookwrapper=True, trylast=True)
    def pytest_runtest_call(self, item):
        from ._collector import Recorder

        if sys.gettrace() is not None:
            self.skipped += 1
            yield
            return

        recording = Recorder(item.path, root=self.root, max_calls=self.limit)
        with recording:
            yield
        item.stash[self.key] = recording

    # Read the final outcome after pytest has applied skip and xfail rules.
    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        outcome = yield
        if call.when != "call" or self.key not in item.stash:
            return
        recording = item.stash[self.key]
        del item.stash[self.key]
        report = outcome.get_result()
        if report.skipped or (self.failed_only and not report.failed):
            return
        try:
            page = _save(self.directory, item, recording)
        except (OSError, ValueError) as error:
            self.errors.add(class_name(type(error)))
            return
        self.saved += 1
        report.sections.append(("TraceFlow", str(page)))

    def pytest_terminal_summary(self, terminalreporter):
        line = terminalreporter.write_line
        if self.saved:
            noun = "report" if self.saved == 1 else "reports"
            line(f"TraceFlow saved {self.saved} {noun} (HTML and JSON) in {self.directory}")
        if self.skipped:
            noun = "test" if self.skipped == 1 else "tests"
            line(f"TraceFlow left the active trace hook in place for {self.skipped} {noun}")
        if self.errors:
            reasons = ", ".join(sorted(self.errors))
            line(f"TraceFlow could not write reports in {self.directory} ({reasons})")
