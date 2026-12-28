"""Measure per-test diagnostic cost, excluding collection and any replays."""

import argparse
import contextlib
import io
import json
import os
import statistics
import sys
import time
from pathlib import Path

import pytest

KEY = "TRACEFLOW_BENCHMARK_DEMO"
COUNTS = {
    "python_calls": 72, "waiting": 36, "watched": 50, "changed": 50,
    "repeated_global": 12, "repeated_class": 12,
}
READER_COUNTS = {
    "overlap_once": 44, "overlap_eight": 44,
    "global_branch": 12, "class_branch": 12,
}


def price(item):
    return 2 * item + 1


@pytest.mark.parametrize("repeat", range(72))
def test_python_calls(repeat):
    assert sum(price(item) for item in range(250)) == 62500


@pytest.mark.parametrize("repeat", range(36))
def test_waiting(repeat):
    time.sleep(0.003)
    assert price(4) == 9


@pytest.mark.parametrize("repeat", range(50))
def test_watched(repeat):
    for _ in range(50):
        assert os.getenv(KEY) is None


def test_change():
    os.environ[KEY] = "1"


@pytest.mark.parametrize("repeat", range(50))
def test_changed(repeat):
    for _ in range(50):
        assert os.getenv(KEY) == "1"


fee = 1


class Pricing:
    rate = 1


def read_fee():
    return fee


def read_rate():
    return Pricing.rate


@pytest.fixture(scope="module")
def changed_prices():
    global fee
    original = fee, Pricing.rate
    fee, Pricing.rate = 2, 3
    yield
    fee, Pricing.rate = original


def test_change_prices(changed_prices):
    assert read_fee() == 2 and read_rate() == 3


@pytest.mark.parametrize("repeat", range(12))
def test_repeated_global(changed_prices, repeat):
    assert sum(read_fee() for _ in range(10_000)) == 20_000


@pytest.mark.parametrize("repeat", range(12))
def test_repeated_class(changed_prices, repeat):
    assert sum(read_rate() for _ in range(10_000)) == 30_000


class Timer:
    def __init__(self, counts):
        self.times = {key: [] for key in counts}

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        start = time.perf_counter_ns()
        yield
        kind = item.originalname[5:]
        if kind in self.times:
            self.times[kind].append((time.perf_counter_ns() - start) / 1e6)


class Measure:
    def __init__(self, counts):
        self.timer = Timer(counts)

    def pytest_sessionstart(self, session):
        # Register last so the clock wraps every TraceFlow hook, including snapshots.
        session.config.pluginmanager.register(self.timer)
        hooks = session.config.hook.pytest_runtest_protocol.get_hookimpls()
        assert hooks[-1].plugin is self.timer


def measure(mode, readers=False):
    counts = READER_COUNTS if readers else COUNTS
    clock = Measure(counts)
    root = Path(__file__).resolve().parent
    path = str(root / "reader_cases.py") if readers else __file__
    args = ["-q", "-p", "no:cacheprovider", "--rootdir", str(root), "--confcutdir", str(root), path]
    if mode != "plain":
        args.extend(["-p", "traceflow.pytest_plugin"])
    if mode == "why":
        args.append("--traceflow=why")
    os.environ.pop(KEY, None)
    with contextlib.redirect_stdout(io.StringIO()) as out:
        rc = pytest.main(args, plugins=[clock])
    timer = clock.timer
    os.environ.pop(KEY, None)
    if rc or any(len(timer.times[kind]) != count for kind, count in counts.items()):
        raise RuntimeError(out.getvalue())
    return {key: statistics.median(times) for key, times in timer.times.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", default=8, type=int)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--readers", action="store_true", help="Measure overlapping and conditional reads")
    args = parser.parse_args()
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    os.environ.pop("PYTEST_ADDOPTS", None)
    os.environ.pop("PYTEST_PLUGINS", None)
    modes = ["plain", "installed", "why"]
    samples = {mode: [] for mode in modes}
    for mode in modes:
        measure(mode, args.readers)
    for _ in range(args.rounds):
        for mode in modes:
            samples[mode].append(measure(mode, args.readers))
        modes = modes[1:] + modes[:1]
    medians = {mode: {kind: round(statistics.median(x[kind] for x in rows), 4)
                      for kind in rows[0]} for mode, rows in samples.items()}
    output = {"python": sys.version.split()[0], "pytest": pytest.__version__,
              "median_test_ms": medians, "round_ms": samples}
    print(json.dumps(medians, indent=2))
    if args.output:
        args.output.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
