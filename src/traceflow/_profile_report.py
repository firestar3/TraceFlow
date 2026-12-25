"""Offline views of weighted Python stack samples."""

import json
import pkgutil
from collections import Counter, defaultdict


def summary(data):
    samples = data["samples"]
    threads = len({s["thread"] for s in samples})
    yield (f"TraceFlow profile: {len(samples)} samples, {data['duration_us'] / 1000:.1f} ms elapsed, "
           f"{threads} sampled thread{'s' if threads != 1 else ''}.")
    if data["limits"]:
        yield "Partial recording: " + ", ".join(data["limits"]) + "."
    if data["incomplete"]:
        yield "The program stopped with an error. Showing the partial profile."
    if not samples:
        yield "No project samples. Try a longer workload, --root DIR or a shorter --interval-ms."
        return
    yield from data["warnings"]
    totals = Counter()
    lines = defaultdict(Counter)
    for sample in samples:
        leaf = data["stacks"][sample["stack"]][-1]
        totals[leaf] += sample["weight_us"]
        lines[leaf][sample["line"]] += sample["weight_us"]
    total = sum(totals.values())
    yield "    Self (ms)    Share  Function (hottest sampled line)"
    for index, weight in totals.most_common(20):
        frame = data["frames"][index]
        line = lines[index].most_common(1)[0][0]
        yield (f"{weight / 1000:13.2f} {weight / total:8.1%}  "
               f"{frame['name']} ({frame['file']}:{line})")


def render_html(data):
    template = pkgutil.get_data("traceflow", "_profile.html").decode("utf-8")
    payload = json.dumps(data, separators=(",", ":"), allow_nan=False)
    return template.replace("{{data}}", payload.replace("<", r"\u003c"))


def _speedscope(title, frames, profiles):
    return json.dumps({
        "$schema": "https://www.speedscope.app/file-format-schema.json",
        "shared": {"frames": frames}, "profiles": profiles,
        "activeProfileIndex": 0, "exporter": "TraceFlow", "name": title,
    }, separators=(",", ":"), allow_nan=False)


def render_timeline(title, recording, incomplete=False):
    """Keep gaps between exact calls and preserve recursive entry and exit order."""
    frames, events, pending = {}, [], []
    for kind, call, timestamp in recording.timeline:
        key = call.name, call.filename, call.lineno
        index = frames.setdefault(key, len(frames))
        events.append({"type": kind, "frame": index,
                       "at": round((timestamp - recording.started) * 1e6)})
        if kind == "O":
            pending.append(index)
        else:
            pending.pop()
    end = round((recording.ended - recording.started) * 1e6)
    # A script can replace its trace hook mid-call. Close the visible stack
    # at the last observation, without attributing the unobserved tail.
    for index in reversed(pending):
        events.append({"type": "C", "frame": index, "at": events[-1]["at"]})
    if incomplete or pending or recording.truncated:
        title += " (partial)"
    profile = {"type": "evented", "name": title, "unit": "microseconds",
               "startValue": 0, "endValue": end, "events": events}
    shared = [{"name": name, "file": file, "line": line} for name, file, line in frames]
    return _speedscope(title, shared, [profile])


def render_speedscope(data):
    by_thread = defaultdict(list)
    for sample in data["samples"]:
        by_thread[sample["thread"]].append(sample)
    profiles = []
    title = data["title"]
    if data["incomplete"] or data["truncated"]:
        title += " (partial)"
    for thread in sorted(by_thread) or [0]:
        stacks, weights = [], []
        cursor = 0
        for sample in by_thread[thread]:
            gap = sample["end_us"] - sample["weight_us"] - cursor
            if gap > 0:
                stacks.append([])
                weights.append(gap)
            stacks.append(data["stacks"][sample["stack"]])
            weights.append(sample["weight_us"])
            cursor = sample["end_us"]
        if data["duration_us"] > cursor:
            stacks.append([])
            weights.append(data["duration_us"] - cursor)
        label = "Profiled thread" if thread == 0 else f"Worker {thread}"
        profiles.append({
            "type": "sampled", "name": title + " · " + label,
            "unit": "microseconds", "startValue": 0, "endValue": data["duration_us"],
            "samples": stacks, "weights": weights,
        })
    return _speedscope(title, data["frames"], profiles)
