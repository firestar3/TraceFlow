"""Bounded call recording for the command line. Never inspect frame locals."""

from __future__ import annotations

import dis
import inspect
import sys
from dataclasses import dataclass
from time import perf_counter
from zipimport import zipimporter

from ._sources import source_lookup, zip_origin

_TYPE_NAME = type.__dict__["__name__"].__get__


@dataclass
class Call:
    name: str
    filename: str
    lineno: int
    depth: int
    duration_ms: float = 0.0
    self_ms: float = 0.0
    exception: str | None = None


def _exit_opcode(frame):
    code = frame.f_code.co_code
    offset = frame.f_lasti
    if not 0 <= offset < len(code):
        return ""
    opcode = dis.opname[code[offset]]
    if opcode == "RESUME" and offset >= 2 and dis.opname[code[offset - 2]].startswith("YIELD_"):
        return dis.opname[code[offset - 2]]
    return opcode


def _normal_exit(frame):
    # A 'return' event with None can also mean an exception escaped. A
    # handled exception followed by a return or yield is a normal exit.
    op = _exit_opcode(frame)
    return op.startswith("RETURN_") or (op.startswith("YIELD_") and not frame.f_trace_lines)


class Recorder:
    """Record only the selected Python functions in the current thread."""

    def __init__(self, script, root=None, max_depth=None, max_calls=10000, *, timeline=False):
        self.calls = []
        self.timeline = [] if timeline else None
        self.truncated = False
        self.interrupted = False
        self._stack = []
        self._max_depth = max_depth
        self._max_calls = max_calls
        self._source = source_lookup(script, root)

    def __enter__(self):
        self._previous = sys.gettrace()
        self.started = self._last_return = perf_counter()
        self._hook = self._enter_call
        self._local = self._in_call
        sys.settrace(self._hook)
        return self

    def __exit__(self, *exc):
        self.interrupted = bool(self._stack) or sys.gettrace() is not self._hook
        sys.settrace(self._previous)
        self._hook = self._previous = self._local = None
        self.ended = perf_counter()
        if self._stack:
            last = max(self._last_return, self._stack[-1][1])
            while self._stack:
                self._finish(last)

    def _stop_if_idle(self):
        if not self._stack and self._previous is None and sys.gettrace() is self._hook:
            sys.settrace(None)
            self._hook = None

    def _enter_call(self, frame, event, arg):
        if self.truncated or event != "call":
            return None
        code = frame.f_code
        # Exclude module/class bodies and synthetic comprehension frames.
        if (not code.co_flags & inspect.CO_OPTIMIZED or
                code.co_name in {"<listcomp>", "<dictcomp>", "<setcomp>", "<genexpr>"}):
            return None
        depth = len(self._stack)
        if self._max_depth is not None and depth >= self._max_depth:
            return None
        loader = frame.f_globals.get("__loader__")
        path = zip_origin(frame, loader) if isinstance(loader, zipimporter) else code.co_filename
        filename = self._source(path)
        if filename is None:
            return None
        if len(self.calls) >= self._max_calls:
            self.truncated = True
            self._stop_if_idle()
            return None

        call = Call(code.co_name, filename, code.co_firstlineno, depth)
        self.calls.append(call)
        lines = frame.f_trace_lines
        frame.f_trace_lines = False
        started = perf_counter()
        self._stack.append((call, started, lines))
        if self.timeline is not None:
            self.timeline.append(("O", call, started))
        return self._local

    def _finish(self, ended, frame=None, arg=None):
        call, started, lines = self._stack.pop()
        if self.timeline is not None:
            self.timeline.append(("C", call, ended))
        call.duration_ms = (ended - started) * 1000
        # Each recorded child subtracts its inclusive time once.
        call.self_ms += call.duration_ms
        if call.self_ms < 0:
            call.self_ms = 0.0
        if self._stack:
            self._stack[-1][0].self_ms -= call.duration_ms
        if frame is not None:
            if call.exception and (arg is not None or _normal_exit(frame)):
                call.exception = None
            frame.f_trace_lines = lines
            # Yield/await ends one segment. A resume starts a new one and
            # may be filtered out by the depth or call limit.
            frame.f_trace = None

    def _in_call(self, frame, event, arg):
        if event == "exception":
            self._stack[-1][0].exception = _TYPE_NAME(arg[0])
            if arg[0] is not GeneratorExit and _exit_opcode(frame).startswith("YIELD_"):
                frame.f_trace_lines = True
        elif event == "line":
            frame.f_trace_lines = False
        elif event == "return":
            self._last_return = perf_counter()
            self._finish(self._last_return, frame, arg)
            if self.truncated:
                self._stop_if_idle()
            return None
        return self._local
