"""
Core implementation of the TraceFlow @watch decorator.

This module contains all tracing logic: call tree rendering, timing,
variable state tracking, truncation, exception handling, and async support.
"""

import contextvars
import functools
import inspect
import sys as _sys
import threading as _threading

from ._output import Output
from ._trace import Trace, TraceOptions, continuation, depth as _depth

# ── Global State ────────────────────────────────────────────────

_enabled = True
_block_entries = contextvars.ContextVar("traceflow_blocks", default=None)
_async_trace_state = _threading.local()


def _enable_async_trace():
    users = getattr(_async_trace_state, "refcount", 0)
    if users == 0:
        _async_trace_state.old_trace = _sys.gettrace()
        if _async_trace_state.old_trace is None:
            _sys.settrace(lambda f, e, a: None)
    _async_trace_state.refcount = users + 1


def _disable_async_trace():
    _async_trace_state.refcount -= 1
    if _async_trace_state.refcount == 0:
        _sys.settrace(_async_trace_state.old_trace)
        _async_trace_state.old_trace = None


def enable():
    """Enable all tracing globally."""
    global _enabled
    _enabled = True


def disable():
    """Disable all tracing globally. Decorated functions still execute normally."""
    global _enabled
    _enabled = False


def is_enabled():
    """Return whether tracing is currently enabled."""
    return _enabled


# ── Decorator ───────────────────────────────────────────────────

def watch(
    func=None, *, track_time=True, truncate_len=50, max_depth=None,
    export_path=None, track_vars=False, capture_prints=False, track_memory=False,
    logger=None, log_level=None, mask_args=None, track_return=True,
    assert_return=None, export_json=False, thread_safe=False,
):
    """
    Decorator that traces function calls, producing an indented call tree.

    Args:
        track_time (bool): Append execution time to each return line. Default True.
        truncate_len (int): Max characters for argument/return repr. 0 or None to disable.
        max_depth (int): Stop tracing beyond this call depth. None for unlimited.
        export_path (str): Write trace output to this file instead of stdout.
        track_vars (bool or list): Log local variable assignments. True for all variables,
            or a list of variable name strings to track selectively.
        capture_prints (bool): Intercept print() calls and log them inline in the tree.
            JSON records store these lines in the "prints" array.
        track_memory (bool): Track memory allocation delta and append to return line.
        logger (logging.Logger): A standard Python logger to emit trace lines to.
        log_level (int): The logging level to use (e.g., logging.DEBUG). Defaults to DEBUG if logger is provided.
        mask_args (list): Argument names to mask, including individual **kwargs keys.
        track_return (bool): Whether to log the actual return value. Default True.
        assert_return (callable): A function that takes the return value and returns a bool.
            If False, logs an assertion warning in the trace.

    Returns:
        The decorated function (sync or async wrapper).

    Example::

        @watch(track_time=True)
        def fibonacci(n):
            if n <= 1:
                return n
            return fibonacci(n - 1) + fibonacci(n - 2)

        fibonacci(3)
        # fibonacci(3)
        # ├── fibonacci(2)
        # │   ├── fibonacci(1)
        # │   │   └── return 1 [0.0003s]
        # │   ├── fibonacci(0)
        # │   │   └── return 0 [0.0000s]
        # │   └── return 1 [0.0006s]
        # ├── fibonacci(1)
        # │   └── return 1 [0.0000s]
        # └── return 2 [0.0008s]
    """
    if func is None:
        return functools.partial(
            watch, track_time=track_time, truncate_len=truncate_len, max_depth=max_depth,
            export_path=export_path, track_vars=track_vars, capture_prints=capture_prints,
            track_memory=track_memory, logger=logger, log_level=log_level,
            mask_args=mask_args, track_return=track_return, assert_return=assert_return,
            export_json=export_json, thread_safe=thread_safe,
        )

    # ── Helpers ─────────────────────────────────────────────────

    mask_set = set(mask_args or ())
    try:
        signature = inspect.signature(func)
    except Exception:
        signature = None

    def _get_repr(val):
        """Return a repr string for *val*, truncated to *truncate_len* characters."""
        try:
            s = repr(val)
        except Exception:
            return "<repr error>"
        if truncate_len and len(s) > truncate_len:
            s = s[:truncate_len - 3] + "..."
        return s

    # ── Trace entry / exit ──────────────────────────────────────

    def _format_arg(name, value):
        if name in mask_set:
            return "***"
        if mask_set and signature is not None and isinstance(value, dict):
            param = signature.parameters.get(name)
            if param is not None and param.kind is inspect.Parameter.VAR_KEYWORD:
                value = {k: "***" if k in mask_set else v for k, v in value.items()}
        return _get_repr(value)

    def _get_masked_args(args, kwargs):
        try:
            bound = signature.bind(*args, **kwargs) if signature is not None else None
        except TypeError:
            bound = None
        if bound is None:
            # Without a reliable binding, any value could be a masked argument.
            raw = {f"pos_{i}": a for i, a in enumerate(args)}
            raw.update(kwargs)
            return {k: "***" if mask_set else _get_repr(v) for k, v in raw.items()}
        bound.apply_defaults()
        return {k: _format_arg(k, v) for k, v in bound.arguments.items()}

    is_async = inspect.iscoroutinefunction(func)
    options = TraceOptions(
        output=Output(export_path, logger, log_level),
        track_time=track_time,
        track_memory=track_memory,
        capture_prints=capture_prints,
        export_json=export_json,
        buffered=is_async or thread_safe,
        format_result=_get_repr if track_return else None,
        assert_return=assert_return,
    )

    # ── Variable state tracking (sys.settrace) ──────────────────

    def _make_var_tracer(depth, is_async=False):
        """Create a sys.settrace local tracer for variable state tracking."""
        var_prefix = continuation(depth + 1)
        prev_locals = [None]  # None = first snapshot not yet captured
        target_code = func.__code__

        # If track_vars is a list, only track those specific variable names
        var_filter = None
        if isinstance(track_vars, list):
            var_filter = set(track_vars)

        def local_tracer(frame, event, arg):
            if event == 'line':
                current = {}
                for k, v in frame.f_locals.items():
                    if k.startswith('_'):
                        continue
                    if var_filter is not None and k not in var_filter:
                        continue
                    current[k] = _format_arg(k, v)

                if prev_locals[0] is None:
                    # First line event — capture parameters as baseline, don't log them
                    prev_locals[0] = current
                else:
                    for k, v in current.items():
                        if k not in prev_locals[0] or prev_locals[0][k] != v:
                            options.output(f"{var_prefix}· {k} = {v}")
                    prev_locals[0] = current
            return local_tracer

        if is_async:
            return local_tracer

        def global_tracer(frame, event, arg):
            if event == 'call' and frame.f_code is target_code:
                return local_tracer
            return None

        return global_tracer

    # ── Wrapper selection ───────────────────────────────────────

    if is_async:
        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            if not _enabled:
                return await func(*args, **kwargs)

            depth = _depth.get()
            if max_depth is not None and depth >= max_depth:
                token = _depth.set(depth + 1)
                try:
                    return await func(*args, **kwargs)
                finally:
                    _depth.reset(token)

            with Trace(options, func.__name__, _get_masked_args(args, kwargs)) as call:
                coro = func(*args, **kwargs)
                if track_vars and not export_json:
                    _enable_async_trace()
                    try:
                        if getattr(coro, 'cr_frame', None) is not None:
                            coro.cr_frame.f_trace = _make_var_tracer(depth, is_async=True)
                        call.result = await coro
                    finally:
                        _disable_async_trace()
                else:
                    call.result = await coro
                return call.result
        return async_wrapper

    @functools.wraps(func)
    def sync_wrapper(*args, **kwargs):
        if not _enabled:
            return func(*args, **kwargs)

        depth = _depth.get()
        if max_depth is not None and depth >= max_depth:
            token = _depth.set(depth + 1)
            try:
                return func(*args, **kwargs)
            finally:
                _depth.reset(token)

        with Trace(options, func.__name__, _get_masked_args(args, kwargs)) as call:
            if track_vars and not export_json:
                old_trace = _sys.gettrace()
                _sys.settrace(_make_var_tracer(depth))
                try:
                    call.result = func(*args, **kwargs)
                finally:
                    _sys.settrace(old_trace)
            else:
                call.result = func(*args, **kwargs)
            return call.result
    return sync_wrapper


def watch_class(cls=None, **kwargs):
    """Apply @watch to Python methods, including __init__ and class/static methods."""
    if cls is None:
        return functools.partial(watch_class, **kwargs)

    for name in dir(cls):
        if name.startswith('__') and name != '__init__':
            continue
        # Look up the raw descriptor so class access does not bind it too early.
        method = inspect.getattr_static(cls, name, None)
        if isinstance(method, (classmethod, staticmethod)) and inspect.isfunction(method.__func__):
            setattr(cls, name, type(method)(watch(method.__func__, **kwargs)))
        elif inspect.isfunction(method):
            setattr(cls, name, watch(method, **kwargs))
    return cls


# ── Context Manager ─────────────────────────────────────────────

class watch_block:
    """
    Context manager that traces an arbitrary block of code as a named node
    in the call tree.

    Usage::

        with traceflow.watch_block("Loading Data", track_time=True):
            data = load()
            process(data)

    Args:
        name (str): The label for this block in the trace tree.
        track_time (bool): Append execution time. Default True.
        truncate_len (int): Max repr length. Default 50.
        export_path (str): Write trace to file instead of stdout.
        capture_prints (bool): Capture print() calls inside the block.
        track_memory (bool): Track memory allocation delta.
        logger (logging.Logger): Emit trace lines via a Python logger.
        log_level (int): Logging level (default DEBUG).
    """

    def __init__(self, name, *, track_time=True, truncate_len=50,
                 export_path=None, capture_prints=False, track_memory=False,
                 logger=None, log_level=None, export_json=False, thread_safe=False):
        self._name = name
        self._options = TraceOptions(
            output=Output(export_path, logger, log_level),
            track_time=track_time,
            track_memory=track_memory,
            capture_prints=capture_prints,
            export_json=export_json,
            buffered=thread_safe,
        )

    # ── internal helpers ────────────────────────────────────────

    def _start(self):
        if _enabled:
            return Trace(self._options, self._name).__enter__()
        return None

    # ── context protocol ────────────────────────────────────────

    def __enter__(self):
        entry = self._start()
        _block_entries.set((entry, _block_entries.get()))
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        entry, previous = _block_entries.get()
        _block_entries.set(previous)
        if entry is not None:
            entry.__exit__(exc_type, exc_val, exc_tb)
        return False  # do not suppress exceptions
