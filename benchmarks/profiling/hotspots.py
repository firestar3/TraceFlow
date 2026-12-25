"""Cross-check sampled project hotspots against cProfile on pinned upstream libraries."""

import argparse
import cProfile
import json
import sys
from collections import Counter
from pathlib import Path

from traceflow.profiling import Profiler


def format_quantities():
    from engfmt import Quantity

    size = 0
    for index in range(40000):
        value = Quantity(str(5 + index % 37) + ".125 MHz")
        size += len(format(value, ".7q"))
    return size


def responses():
    from httpproblem import problem_http_response

    size = 0
    for index in range(150000):
        result = problem_http_response(404, "Missing item", instance="/items/" + str(index))
        size += len(result["body"])
    return size


def measure(root, work, rounds):
    work()  # Exclude first-import and initialization costs from both profilers.
    reference = cProfile.Profile()
    expected = reference.runcall(work)
    times = Counter()
    for stat in reference.getstats():
        code = stat.code
        if isinstance(code, str):
            continue
        path = Path(code.co_filename).resolve()
        if root in path.parents:
            name = path.relative_to(root).as_posix() + ":" + code.co_name
            times[name] += stat.inlinetime
    if not times:
        raise RuntimeError("no project functions in cProfile")
    ranks = [name for name, _ in times.most_common()]
    results = []
    for _ in range(rounds):
        with Profiler(root) as profile:
            actual = work()
        if actual != expected:
            raise RuntimeError("workload output changed")
        data = profile.report()
        if data["truncated"] or data["incomplete"]:
            raise RuntimeError("incomplete profile")
        weights = Counter()
        for sample in data["samples"]:
            frame = data["frames"][data["stacks"][sample["stack"]][-1]]
            weights[frame["file"] + ":" + frame["name"]] += sample["weight_us"]
        if not weights:
            raise RuntimeError("no project samples")
        peak = weights.most_common(1)[0][0]
        rank = ranks.index(peak) + 1 if peak in ranks else None
        row = {"samples": len(data["samples"]), "peak": peak, "rank": rank,
               "leaders": weights.most_common(3)}
        print(root.name, row, flush=True)
        results.append(row)
    return {"reference": ranks, "inline_seconds": dict(times), "result": expected, "observations": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("projects", type=Path)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--output", type=Path)
    opts = parser.parse_args()
    if opts.rounds < 1:
        parser.error("use a positive round count")
    results = {}
    for name, work in (("engfmt", format_quantities), ("python-httpproblem", responses)):
        root = (opts.projects / name).resolve()
        sys.path.insert(0, str(root))
        try:
            results[name] = measure(root, work, opts.rounds)
        finally:
            sys.path.pop(0)
    if opts.output:
        opts.output.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
