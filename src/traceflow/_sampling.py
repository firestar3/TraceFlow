"""Capture bounded, relative Python stacks without keeping frame objects."""

import sys
import threading
from operator import itemgetter
from time import perf_counter_ns
from zipimport import zipimporter

from ._sources import source_lookup, zip_origin

_MAX_DEPTH = 128
_MAX_WALK = 512
_MAX_FRAMES = 16384
_MAX_STACKS = 16384


def label(text):
    text = text[:300]
    return text if text.isprintable() else "".join(c if c.isprintable() else "?" for c in text)


def _shared_intervals(samples):
    previous = None
    count = elapsed = longest = 0
    for sample in samples:
        end = sample["end_us"]
        if end == previous:
            continue
        previous = end
        count += 1
        weight = sample["weight_us"]
        elapsed += weight
        if weight > longest:  # noqa: PLR1730
            longest = weight
    return count, elapsed, longest


def observation_stats(samples, *, threads=True):
    """Chronological samples from the same tick share a single interval."""
    if threads:
        count, elapsed, longest = _shared_intervals(samples)
    else:
        count = len(samples)
        weight = itemgetter("weight_us")
        elapsed = sum(map(weight, samples))
        longest = max(map(weight, samples), default=0)
    warnings = []
    if 0 < count < 20:
        warnings.append("Few samples. Use a longer workload or exact tracing for short calls.")
    if count > 1 and longest * 10 >= elapsed and longest * count >= elapsed * 4:
        warnings.append(f"One interval spans {longest / 1000:.1f} ms ({longest / elapsed:.0%} of observed time). "
                        "Scheduling delays or native calls can skew the ranking. Repeat the measurement.")
    return {"observations": count, "longest_interval_us": longest, "warnings": warnings}


class Sampler:
    def __init__(self, script, root, interval_ms, threads, max_samples):
        self.source = source_lookup(script, root, resolve=False)
        self.interval_ms = interval_ms
        self.threads = threads
        self.max_samples = max_samples
        self.frames = {}
        self.stacks = {}
        self.samples = []
        self.limits = set()
        self.stopped = threading.Event()
        self.owner = threading.get_ident()
        self.thread_ids = {self.owner: 0}
        self.worker = threading.Thread(target=self.run, name="TraceFlow sampler", daemon=True)

    def start(self):
        self.started = perf_counter_ns()
        self.worker.start()

    def stop(self):
        self.stopped.set()
        self.duration_us = (perf_counter_ns() - self.started) // 1000
        self.worker.join()

    def run(self):
        previous = 0
        delay = self.interval_ms / 1000
        try:
            while not self.stopped.wait(delay):
                now = (perf_counter_ns() - self.started) // 1000
                if now <= previous:
                    continue
                if self.stopped.is_set() or not self.tick(sys._current_frames(), now, now - previous):
                    break
                previous = now
        except Exception:  # noqa: BLE001
            # Audit policies may deny access to frames. Keep the application running.
            self.limits.add("sampling interrupted")

    def tick(self, frames, now, weight):
        if self.stopped.is_set():
            return False
        if not self.threads:
            frames = {self.owner: frames.get(self.owner)}
        for ident, frame in frames.items():
            if ident == self.worker.ident or frame is None:
                continue
            if len(self.samples) >= self.max_samples:
                self.limits.add("sample limit")
                return False
            stack, line = self.walk(frame)
            if not stack:
                continue
            if len(self.stacks) >= _MAX_STACKS and stack not in self.stacks:
                self.limits.add("stack limit")
                return False
            self.samples.append({
                "end_us": now, "weight_us": weight, "line": line,
                "thread": self.thread_ids.setdefault(ident, len(self.thread_ids)),
                "stack": self.stacks.setdefault(stack, len(self.stacks)),
            })
        return "frame limit" not in self.limits

    def walk(self, frame):
        stack = []
        line = None
        for _ in range(_MAX_WALK):
            if frame is None:
                break
            code = frame.f_code
            loader = frame.f_globals.get("__loader__")
            path = self.source(zip_origin(frame, loader) if isinstance(loader, zipimporter) else code.co_filename)
            if path:
                if len(stack) == _MAX_DEPTH:
                    self.limits.add("stack depth limit")
                    break
                key = code.co_name, path, code.co_firstlineno
                if len(self.frames) >= _MAX_FRAMES and key not in self.frames:
                    self.limits.add("frame limit")
                    return (), None
                if not stack:
                    line = frame.f_lineno or code.co_firstlineno
                stack.append(self.frames.setdefault(key, len(self.frames)))
            frame = frame.f_back
        else:
            if frame is not None:
                self.limits.add("stack depth limit")
        return tuple(reversed(stack)), line

    def report(self, title, incomplete, *, copy_samples=True):
        return {
            "schema": "traceflow.profile/1", "title": label(title),
            **observation_stats(self.samples, threads=self.threads),
            "interval_ms": self.interval_ms, "duration_us": self.duration_us,
            "threads": self.threads, "incomplete": incomplete,
            "truncated": bool(self.limits), "limits": sorted(self.limits),
            "frames": [{"name": label(name), "file": label(path), "line": line}
                       for name, path, line in self.frames],
            "stacks": [list(stack) for stack in self.stacks],
            "samples": [sample.copy() for sample in self.samples] if copy_samples else self.samples,
        }
