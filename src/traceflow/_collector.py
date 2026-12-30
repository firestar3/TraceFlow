"""Bounded call recording for the command line. Never inspect frame locals."""

from __future__ import annotations

import dis
import inspect
import sys
from dataclasses import dataclass
from time import perf_counter
from types import MethodType
from zipimport import zipimporter

from ._output import class_name
from ._sources import source_lookup, zip_origin

_SUSPENDABLE = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
_YIELD_TOOL = "TraceFlow exact"
_YIELD_VALUE = dis.opmap.get("YIELD_VALUE")
_YIELD_FROM = dis.opmap.get("YIELD_FROM")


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


def _normal_exit(frame, injected):
    # A 'return' event with None can also mean an exception escaped. A
    # handled exception followed by a return or yield is a normal exit.
    op = _exit_opcode(frame)
    return op.startswith("RETURN_") or (op.startswith("YIELD_") and not injected)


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
        self.interrupted = False
        self.started = self._last_return = perf_counter()
        self._hook = self._enter_call
        self._local = self._in_call
        self._thrown = self._after_throw
        self._tool = None
        self._skip_yields = None
        self._yield_codes = {} if hasattr(sys, "monitoring") else None
        sys.settrace(self._hook)
        return self

    def __exit__(self, *exc):
        current = sys.gettrace()
        self.interrupted = self.interrupted or bool(self._stack) or current is not self._hook
        if current is self._hook and current is not None:
            sys.settrace(self._previous)
        elif type(current) is MethodType and type(current.__self__) is Recorder:
            nested = current.__self__
            if current is nested._hook and nested._previous is self._hook:
                nested._previous = self._previous
        self.ended = perf_counter()
        self._release_yields()
        if self._stack:
            last = max(self._last_return, self._stack[-1][1])
            while self._stack:
                self._finish(last)
        self._hook = self._previous = self._local = self._thrown = None
        self._skip_yields = None

    def _stop_if_idle(self):
        if not self._stack and self._previous is None and sys.gettrace() is self._hook:
            sys.settrace(None)
            self._hook = None
            self._release_yields()

    def _enter_call(self, frame, event, arg):
        if self._local is None:
            # A fixture finalizer may reinstall the hook saved during a finished test.
            current = sys.gettrace()
            if (type(current) is MethodType and current.__self__ is self
                    and current.__func__ is Recorder._enter_call):
                sys.settrace(None)
            return None
        if self.truncated or event != "call":
            return None
        code = frame.f_code
        flags = code.co_flags
        # Exclude module/class bodies and synthetic comprehension frames.
        if (not flags & inspect.CO_OPTIMIZED or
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
        resumable = frame if flags & _SUSPENDABLE else None
        suppress_lines = resumable is None or self._watch_yields(code)
        if suppress_lines:
            frame.f_trace_lines = False
        started = perf_counter()
        self._stack.append((call, started, lines, resumable, suppress_lines))
        if self.timeline is not None:
            self.timeline.append(("O", call, started))
        return self._local

    def _finish(self, ended, frame=None, arg=None):
        call, started, lines, resumable, _ = self._stack.pop()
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
            if call.exception and (arg is not None or _normal_exit(frame, frame.f_trace is self._thrown)):
                call.exception = None
            frame.f_trace_lines = lines
            # Yield/await ends one segment. A resume starts a new one and
            # may be filtered out by the depth or call limit.
            frame.f_trace = None
        elif resumable is not None:
            self._detach(resumable, lines)

    def _in_call(self, frame, event, arg):
        if event == "line":
            return self._local
        if not self._stack:
            return None
        if event == "exception":
            self._stack[-1][0].exception = class_name(arg[0])
            if arg[0] is not GeneratorExit and _exit_opcode(frame).startswith("YIELD_"):
                frame.f_trace_lines = True
                return self._thrown
        elif event == "return":
            self._last_return = perf_counter()
            self._finish(self._last_return, frame, arg)
            if self.truncated:
                self._stop_if_idle()
            return None
        return self._local

    def _after_throw(self, frame, event, arg):
        # An immediate return at YIELD means the injected exception escaped.
        if event == "line":
            if self._stack and self._stack[-1][4]:
                frame.f_trace_lines = False
            return self._local
        return self._in_call(frame, event, arg)

    def _detach(self, frame, lines):
        if frame.f_trace is self._local or frame.f_trace is self._thrown:
            frame.f_trace_lines = lines
            frame.f_trace = None

    def _watch_yields(self, code):
        """Leave line events enabled if we cannot detect a handoff at yield."""
        if code.co_flags & inspect.CO_COROUTINE and _YIELD_VALUE is not None:
            # An async function with no suspension point needs no yield hook.
            ops = code.co_code
            if _YIELD_VALUE not in ops and (_YIELD_FROM is None or _YIELD_FROM not in ops):
                return True
        if self._yield_codes is None or code is self._skip_yields:
            return False
        api = sys.monitoring
        try:
            key = id(code)
            if key in self._yield_codes:
                return True
            # Adding PY_YIELD alongside settrace can silence another tool's instructions.
            for peer in range(6):
                if peer != self._tool and api.get_tool(peer) is not None:
                    mask = api.get_events(peer) | api.get_local_events(peer, code)
                    if mask & api.events.INSTRUCTION:
                        self._skip_yields = code
                        return False
            if self._tool is None:
                slot = next((i for i in (3, 4) if api.get_tool(i) is None), None)
                if slot is None:
                    self._yield_codes = None
                    return False
                api.use_tool_id(slot, _YIELD_TOOL)
                self._tool = slot
                api.register_callback(slot, api.events.PY_YIELD, self._yielded)
            api.set_local_events(self._tool, code, api.events.PY_YIELD)
            self._yield_codes[key] = code
            return True
        except (AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError):
            self._release_yields()
            self._yield_codes = None
            return False

    def _yielded(self, code, offset, value):
        try:
            if not self._stack or sys.gettrace() is self._hook:
                return
            frame = sys._getframe(1)
            for _, _, lines, pending, _ in reversed(self._stack):
                if frame is pending:
                    self._detach(frame, lines)
                    break
        except Exception:  # noqa: BLE001
            self.interrupted = True

    def _release_yields(self):
        if self._tool is None:
            return
        api = sys.monitoring
        if api.get_tool(self._tool) is _YIELD_TOOL:
            for code in self._yield_codes.values():
                api.set_local_events(self._tool, code, 0)
            api.register_callback(self._tool, api.events.PY_YIELD, None)
            api.free_tool_id(self._tool)
        self._tool = None
        self._yield_codes.clear()
