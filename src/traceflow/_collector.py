"""Bounded call recording for the command line. Never inspect frame locals."""

import dis
import inspect
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from time import perf_counter
from typing import Optional
from zipimport import zipimporter

_STDLIB_ARCHIVE = getattr(dis.__spec__.loader, "archive", None)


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

    def __init__(self, script, root=None, max_depth=None, max_calls=10000):
        self.calls = []
        self.truncated = False
        self._stack = []
        self._max_depth = max_depth
        self._max_calls = max_calls
        initial_dir = Path.cwd()
        package = Path(__file__).resolve().parent

        @lru_cache(maxsize=512)
        def source(filename):
            if filename.startswith("<"):
                return None
            try:
                path = (initial_dir / filename).resolve()
                if root is None:
                    return script.name if path == script else None
                relative = path.relative_to(root)
                if package in path.parents and path != script:
                    return None
                if any(part in {".venv", "venv", "site-packages", "dist-packages"}
                       for part in relative.parts[:-1]) and path != script:
                    return None
                return relative.as_posix()
            except (OSError, ValueError, RuntimeError):
                return None

        self._source = source

    def __enter__(self):
        self._previous = sys.gettrace()
        sys.settrace(self._enter_call)
        return self

    def __exit__(self, *exc):
        sys.settrace(self._previous)

    def _enter_call(self, frame, event, arg):
        code = frame.f_code
        # Exclude module/class bodies and synthetic comprehension frames.
        if (event != "call" or self.truncated or
                not code.co_flags & inspect.CO_OPTIMIZED or
                code.co_name in ("<listcomp>", "<dictcomp>", "<setcomp>", "<genexpr>")):
            return None
        depth = len(self._stack)
        if self._max_depth is not None and depth >= self._max_depth:
            return None
        origin = code.co_filename
        # Embedded Python can give zipped stdlib functions bare names like "os.py".
        loader = frame.f_globals.get("__loader__")
        if isinstance(loader, zipimporter):
            if loader.archive == _STDLIB_ARCHIVE:
                return None
            origin = frame.f_globals.get("__file__")
            if not isinstance(origin, str):
                return None
        filename = self._source(origin)
        if filename is None:
            return None
        if len(self.calls) >= self._max_calls:
            self.truncated = True
            return None

        call = Call(code.co_name, filename, code.co_firstlineno, depth)
        self.calls.append(call)
        frame.f_trace_lines = False
        self._stack.append((call, perf_counter()))
        return self._in_call

    def _in_call(self, frame, event, arg):
        if event == "exception":
            self._stack[-1][0].exception = arg[0].__name__
        elif event == "return":
            ended = perf_counter()
            call, started = self._stack.pop()
            call.duration_ms = (ended - started) * 1000
            # Each recorded child subtracts its inclusive time once.
            call.self_ms = max(0.0, call.self_ms + call.duration_ms)
            if self._stack:
                self._stack[-1][0].self_ms -= call.duration_ms
            if call.exception and (arg is not None or _normal_exit(frame)):
                call.exception = None
            # Yield/await ends one segment. A resume starts a new one and
            # may be filtered out by the depth or call limit.
            frame.f_trace = None
            return None
        return self._in_call
