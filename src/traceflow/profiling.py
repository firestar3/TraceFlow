"""Opt-in wall-clock sampling for Python code."""

import sys
from pathlib import Path

from ._sampling import Sampler

__all__ = ["Profiler"]


class Profiler:
    """Sample the calling thread inside a with block, or all project threads.

    The default root is the current directory. A profiler can be reused in
    separate blocks. Each block starts a fresh recording.
    """

    def __init__(self, root=None, *, interval_ms=5, threads=False, max_samples=50000):
        if type(interval_ms) not in (float, int) or not 0.1 <= interval_ms <= 60000:
            raise ValueError("interval_ms must be between 0.1 and 60000")
        if type(max_samples) is not int or max_samples < 1:
            raise ValueError("max_samples must be a positive integer")
        if type(threads) is not bool:
            raise TypeError("threads must be a boolean")
        self.root = (Path.cwd() if root is None else Path(root)).resolve()
        if not self.root.is_dir():
            raise ValueError("root must be a directory")
        self.interval_ms = interval_ms
        self.threads = threads
        self.max_samples = max_samples
        self._script = None
        self._sampler = None
        self._active = False

    def __enter__(self):
        if self._active:
            raise RuntimeError("this profiler is already running")
        if not hasattr(sys, "_current_frames"):
            raise RuntimeError("profiling requires sys._current_frames()")
        sampler = Sampler(self._script, self.root, self.interval_ms, self.threads, self.max_samples)
        sampler.start()
        self._sampler = sampler
        self._active = True
        return self

    def __exit__(self, exc_type, exc, tb):
        self._sampler.stop()
        self._active = False
        self._incomplete = exc_type is not None and not (isinstance(exc, SystemExit) and exc.code in (0, None))

    def report(self, title="Python profile"):
        """Return a detached, JSON-compatible snapshot of the last completed block."""
        if self._active or self._sampler is None:
            raise RuntimeError("finish a profiling block before reading a report")
        return self._sampler.report(title, self._incomplete)

    def to_html(self, title="Python profile"):
        """Return a standalone interactive flame graph."""
        from ._profile_report import render_html
        return render_html(self.report(title))

    def to_speedscope(self, title="Python profile"):
        """Return Speedscope JSON with a separate sampled profile per thread."""
        from ._profile_report import render_speedscope
        return render_speedscope(self.report(title))
