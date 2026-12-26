"""Opt-in wall-clock sampling for Python code."""

import sys
from pathlib import Path
from threading import Lock

from ._exit import successful_exit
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
        self._state = Lock()

    def __enter__(self):
        supported = callable(getattr(sys, "_current_frames", None))
        if not supported:
            raise RuntimeError("profiling requires sys._current_frames()")
        with self._state:
            if self._active:
                raise RuntimeError("this profiler is already running")
            self._active = True
        sampler = None
        try:
            sampler = Sampler(self._script, self.root, self.interval_ms, self.threads, self.max_samples)
            sampler.start()
            self._sampler = sampler
        except BaseException:
            if sampler is not None:
                sampler.stopped.set()
            with self._state:
                self._active = False
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self._sampler.stop()
            self._incomplete = exc_type is not None and not (
                issubclass(exc_type, SystemExit) and successful_exit(exc)
            )
        except BaseException:
            self._sampler = None
            raise
        finally:
            with self._state:
                self._active = False

    def report(self, title="Python profile"):
        """Return a detached, JSON-compatible snapshot of the last completed block."""
        return self._report(title, copy_samples=True)

    def _report(self, title, *, copy_samples=False):
        with self._state:
            if self._active or self._sampler is None:
                raise RuntimeError("finish a profiling block before reading a report")
            sampler, incomplete = self._sampler, self._incomplete
        return sampler.report(title, incomplete, copy_samples=copy_samples)

    def to_html(self, title="Python profile"):
        """Return a standalone interactive flame graph."""
        from ._profile_report import render_html
        return render_html(self._report(title))

    def to_speedscope(self, title="Python profile"):
        """Return Speedscope JSON with a separate sampled profile per thread."""
        from ._profile_report import render_speedscope
        return render_speedscope(self._report(title))
