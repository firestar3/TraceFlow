"""Per-invocation state for traced calls and named blocks."""

from __future__ import annotations

import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Callable

from ._memory import finish_memory, start_memory
from ._output import LogBuffer, Output, PrintCapture, class_name
from ._scope import ScopedValue

depth = ScopedValue("depth", default=0)


def prefix(level):
    return "│   " * (level - 1) + "├── " if level else ""


def continuation(level):
    return "│   " * level


def _exception_message(exc):
    """Formatting an exception must not replace the original error."""
    with suppress(Exception):
        return str.__str__(str(exc))
    return "<str error>"


@dataclass(frozen=True)
class TraceOptions:
    output: Output
    track_time: bool
    track_memory: bool
    capture_prints: bool
    export_json: bool
    buffered: bool
    format_result: Callable | None = None
    assert_return: Callable | None = None


class Trace:
    """Own the resources of one entry, including nested and concurrent uses."""

    def __init__(self, options: TraceOptions, name, args=None):
        self.options = options
        self.name = name
        self.args = args
        self.result = None
        self.level = depth.get()
        self.capture = None
        self.memory_start = None
        self.buffer = None

    def __enter__(self):
        opts = self.options
        if opts.buffered:
            self.buffer = LogBuffer()
        try:
            if not opts.export_json:
                label = self.name
                if self.args is not None:
                    values = ", ".join(f"{k}={v}" for k, v in self.args.items())
                    label += f"({values})"
                opts.output(f"{prefix(self.level)}{label}")
            self.start = time.perf_counter() if opts.track_time else None
            if opts.track_memory:
                self.memory_start = start_memory()
            if opts.capture_prints:
                self.capture = PrintCapture(opts.output, continuation(self.level + 1),
                                            opts.export_json)
            self.token = depth.set(self.level + 1)
        except BaseException:
            try:
                self._finish_capture()
            finally:
                if self.buffer:
                    self.buffer.close()
            raise
        return self

    def _finish_capture(self):
        memory = None
        try:
            if self.capture:
                self.capture.close()
        finally:
            if self.memory_start is not None:
                memory = finish_memory(self.memory_start)
        return memory

    def __exit__(self, exc_type, exc, tb):
        depth.reset(self.token)
        try:
            memory = self._finish_capture()
            elapsed = time.perf_counter() - self.start if self.start is not None else None
            if self.options.export_json:
                self._write_json(exc, elapsed, memory)
            else:
                self._write_text(exc, elapsed, memory)
        finally:
            if self.buffer:
                self.buffer.close()

    def _return_value(self, record=None):
        check = self.options.assert_return
        if check is not None:
            try:
                failed = not check(self.result)
            except Exception as error:  # noqa: BLE001
                message = _exception_message(error)
                if record is not None:
                    record["assert_return_error"] = message
                else:
                    self._warn(f"raised {class_name(type(error))}: {message}")
            else:
                if failed:
                    if record is not None:
                        record["assert_return_failed"] = True
                    else:
                        self._warn("failed")
        formatter = self.options.format_result
        return formatter(self.result) if formatter is not None else "<hidden>"

    def _warn(self, reason):
        self.options.output(f"{continuation(self.level + 1)}· [WARNING] assert_return {reason}")

    def _write_json(self, exc, elapsed, memory):
        import datetime
        import json
        import threading

        record = {
            "name": self.name,
            "depth": self.level,
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "thread_id": threading.get_ident(),
            "args": self.args if self.args is not None else {},
        }
        if self.capture:
            record["prints"] = self.capture.lines
        if elapsed is not None:
            record["duration_ms"] = elapsed * 1000
        if memory is not None:
            record["memory_diff_mb"] = memory / (1024 * 1024)
        if exc is not None:
            record["exception"] = class_name(type(exc))
            record["exception_msg"] = _exception_message(exc)
        elif self.args is not None:
            record["return"] = self._return_value(record)
        self.options.output(json.dumps(record))

    def _write_text(self, exc, elapsed, memory):
        if exc is not None:
            message = f"{class_name(type(exc))}: {_exception_message(exc)}"
        elif self.args is None:
            message = "done"
        else:
            message = f"return {self._return_value()}"
        if elapsed is not None:
            message += f" [{elapsed:.4f}s]"
        if memory is not None:
            message += f" [{memory / (1024 * 1024):+.4f} MB]"
        self.options.output(f"{continuation(self.level)}└── {message}")
