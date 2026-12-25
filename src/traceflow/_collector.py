"""Bounded call recording for the command line. Never inspect frame locals."""

import dis
import inspect
import sys
from dataclasses import dataclass
from time import perf_counter
from typing import Optional
from zipimport import zipimporter

from ._sources import source_lookup, zip_origin


@dataclass
class Call:
    name: str
    filename: str
    lineno: int
    depth: int
    duration_ms: float = 0.0
    self_ms: float = 0.0
    exception: Optional[str] = None


def _normal_exit(frame):
    # A 'return' event with None can also mean an exception escaped. A
    # handled exception followed by a return or yield is a normal exit.
    code = frame.f_code.co_code
    offset = frame.f_lasti
    return (0 <= offset < len(code) and
            dis.opname[code[offset]].startswith(("RETURN_", "YIELD_")))


class Recorder:
    """Record only the selected Python functions in the current thread."""

    def __init__(self, script, root=None, max_depth=None, max_calls=10000, *, timeline=False):
        self.calls = []
        self.timeline = [] if timeline else None
        self.truncated = False
        self._stack = []
        self._max_depth = max_depth
        self._max_calls = max_calls
        self._source = source_lookup(script, root)

    def __enter__(self):
        self._previous = sys.gettrace()
        self.started = perf_counter()
        sys.settrace(self._enter_call)
        return self

    def __exit__(self, *exc):
        sys.settrace(self._previous)
        self.ended = perf_counter()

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
            return None

        call = Call(code.co_name, filename, code.co_firstlineno, depth)
        self.calls.append(call)
        frame.f_trace_lines = False
        started = perf_counter()
        self._stack.append((call, started))
        if self.timeline is not None:
            self.timeline.append(("O", call, started))
        return self._in_call

    def _in_call(self, frame, event, arg):
        if event == "exception":
            self._stack[-1][0].exception = arg[0].__name__
        elif event == "return":
            ended = perf_counter()
            call, started = self._stack.pop()
            if self.timeline is not None:
                self.timeline.append(("C", call, ended))
            call.duration_ms = (ended - started) * 1000
            # Each recorded child subtracts its inclusive time once.
            call.self_ms += call.duration_ms
            if call.self_ms < 0:
                call.self_ms = 0.0
            if self._stack:
                self._stack[-1][0].self_ms -= call.duration_ms
            if call.exception and (arg is not None or _normal_exit(frame)):
                call.exception = None
            # Yield/await ends one segment. A resume starts a new one and
            # may be filtered out by the depth or call limit.
            frame.f_trace = None
            return None
        return self._in_call
