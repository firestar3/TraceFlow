"""Compare in-process recording cost. Each measurement uses a fresh interpreter."""

import argparse
import contextlib
import json
import platform
import statistics
import subprocess
import sys
from collections import Counter
from pathlib import Path
from time import perf_counter_ns

import workload

CASES = ("cpu", "compute", "waiting")


@contextlib.contextmanager
def c_profile(profiler):
    profiler.enable()
    try:
        yield
    finally:
        profiler.disable()


def measure(method, case, reference):
    script = Path(workload.__file__).resolve()
    version = platform.python_version()
    if method == "plain":
        recording = contextlib.nullcontext()
    elif method == "cProfile":
        import cProfile
        recording = c_profile(cProfile.Profile())
    elif method == "pyinstrument":
        import pyinstrument
        version = pyinstrument.__version__
        recording = pyinstrument.Profiler(interval=0.005)
    else:
        if method == "reference":
            sys.path.insert(0, str(reference))
        import traceflow
        version = traceflow.__version__
        if method == "sample":
            from traceflow.profiling import Profiler
            recording = Profiler(script.parent, interval_ms=5)
        else:
            from traceflow._collector import Recorder
            recording = Recorder(script, max_calls=300000)
    run = getattr(workload, case)
    workload.subtotal(2000)
    start = perf_counter_ns()
    with recording:
        value = run()
    elapsed = perf_counter_ns() - start
    result = {"version": version, "ms": elapsed / 1e6, "result": value}
    if method in ("reference", "exact"):
        if recording.truncated:
            raise RuntimeError("incomplete trace")
        result["calls"] = len(recording.calls)
    elif method == "sample":
        data = recording.report()
        if data["truncated"] or data["incomplete"]:
            raise RuntimeError("incomplete profile")
        result["samples"] = len(data["samples"])
        leaves = Counter()
        for sample in data["samples"]:
            frame = data["stacks"][sample["stack"]][-1]
            leaves[data["frames"][frame]["name"]] += sample["weight_us"]
        result["leaf_us"] = dict(leaves)
    elif method == "pyinstrument":
        result["samples"] = recording.last_session.sample_count
    return result


def compare(args):
    methods = ["plain", "sample", "exact", "cProfile"]
    if args.pyinstrument:
        methods.append("pyinstrument")
    command = [sys.executable, "-B", str(Path(__file__).resolve())]
    if args.reference:
        methods.append("reference")
        command.extend(["--reference", str(args.reference.resolve())])
    records = {case: {name: [] for name in methods} for case in CASES}
    for case in CASES:
        for i in range(args.rounds):
            # Rotate the first method to spread out load and warm-up effects.
            index = i % len(methods)
            for method in methods[index:] + methods[:index]:
                text = subprocess.check_output(command + ["--one", method, case], timeout=120)
                records[case][method].append(json.loads(text))
        if len({r["result"] for group in records[case].values() for r in group}) != 1:
            raise RuntimeError("workload result changed")
        for method, results in records[case].items():
            elapsed = statistics.median(row["ms"] for row in results)
            print(f"{case:10} {method:14} {results[0]['version']:14} {elapsed:10.2f} ms", flush=True)
    if args.output:
        args.output.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=7)
    parser.add_argument("--reference", type=Path, help="import root of an older TraceFlow installation")
    parser.add_argument("--pyinstrument", action="store_true", help="include pyinstrument when installed")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--one", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("use a positive round count")
    if args.one:
        print(json.dumps(measure(*args.one, args.reference)))
    else:
        compare(args)


if __name__ == "__main__":
    main()
