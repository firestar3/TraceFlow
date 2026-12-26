"""Compare estimated self time without converting observations into call counts."""

from collections import Counter, defaultdict
from decimal import Decimal

from ._sampling import observation_stats


def _integer(value, low=0, high=2**53 - 1):
    return type(value) is int and low <= value <= high


def summarize(data):
    frames, stacks, samples = data["frames"], data["stacks"], data["samples"]
    duration, interval, threads = data["duration_us"], data["interval_ms"], data["threads"]
    if (not all(isinstance(seq, list) for seq in (frames, stacks, samples)) or
            not _integer(duration) or type(threads) is not bool or
            type(interval) not in (float, int) or not 0.1 <= interval <= 60000 or
            data["incomplete"] is not False or data["limits"] != [] or "calls" in data):
        raise ValueError("invalid recording metadata")

    symbols = []
    for frame in frames:
        if not _integer(frame["line"], 1):
            raise ValueError("invalid definition line")
        symbols.append((frame["file"], frame["name"]))
    for stack in stacks:
        if (not isinstance(stack, list) or not stack or
                not all(_integer(i, 0, len(frames) - 1) for i in stack)):
            raise ValueError("invalid stack")

    weights, observations = Counter(), Counter()
    callers = defaultdict(Counter)
    previous = {}
    last_end = last_weight = 0
    for sample in samples:
        index, thread = sample["stack"], sample["thread"]
        end, weight = sample["end_us"], sample["weight_us"]
        if (not _integer(index, 0, len(stacks) - 1) or not _integer(thread) or
                (not threads and thread != 0) or not _integer(sample["line"], 1) or
                not _integer(end, 1, duration) or not _integer(weight, 1, end) or
                end - weight < previous.get(thread, 0) or
                (end == last_end and weight != last_weight) or
                (end != last_end and end - weight < last_end)):
            raise ValueError("invalid sample")
        previous[thread] = end
        last_end, last_weight = end, weight
        stack = stacks[index]
        leaf = symbols[stack[-1]]
        weights[leaf] += weight
        observations[leaf] += 1
        if len(stack) > 1:
            callers[leaf][symbols[stack[-2]]] += weight
    totals = {"samples": len(samples), "sampled_ms": sum(weights.values()) / 1000,
              "elapsed_ms": duration / 1000, "interval_ms": interval, "threads": threads,
              **observation_stats(samples, threads=threads)}
    return totals, {key: (us, observations[key]) for key, us in weights.items()}, callers


def _stats(item, totals):
    us, count = item
    ms = us / 1000
    return {"self_ms": ms, "samples": count, "share_pct": 100 * ms / totals["sampled_ms"]}


def compare_profiles(before, after, old, new, old_callers, new_callers, limit):
    if not old or not new:
        raise ValueError("cannot compare an empty profile. Try a longer workload.")
    if before["threads"] != after["threads"]:
        raise ValueError("use the same --threads setting for both profiles")
    rows = []
    warnings = [side + " · " + warning for side, totals in (("Before", before), ("After", after))
                for warning in totals["warnings"]]
    if before["interval_ms"] != after["interval_ms"]:
        warnings.append("Different sampling intervals can affect precision.")
    for key in old.keys() | new.keys():
        first, last = old.get(key, (0, 0)), new.get(key, (0, 0))
        delta = last[0] - first[0]
        over = limit is not None and Decimal(delta) / 1000 > limit
        caller = None
        if delta > 0 and key in new_callers:
            increases = new_callers[key]
            if key in old_callers:
                increases = increases - old_callers[key]
            if increases:
                parent = min(increases, key=lambda k: (-increases[k], k))
                caller = {"filename": parent[0], "name": parent[1], "extra_self_ms": increases[parent] / 1000}
        rows.append({
            "filename": key[0], "name": key[1], "caller": caller, "delta_ms": delta / 1000,
            "before": _stats(first, before), "after": _stats(last, after),
            "regressions": ["self_ms"] if over else [],
        })
    rows.sort(key=lambda row: (not row["regressions"], -row["delta_ms"], row["filename"], row["name"]))
    return {"schema": "traceflow.profile-diff/1", "before": before, "after": after,
            "functions": rows, "warnings": warnings, "failed": any(row["regressions"] for row in rows)}
