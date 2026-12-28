"""Public tracing decorators, named blocks and runtime controls."""

import functools
import inspect
import sys as _sys
import threading as _threading
from contextlib import suppress

from ._output import Output, class_name
from ._scope import ScopedValue
from ._trace import Trace, TraceOptions, continuation
from ._trace import depth as _depth

_enabled = True
# A shared block needs one entry per nested use, including disabled entries.
_block_entries = ScopedValue("traceflow_blocks")
_async_trace_state = _threading.local()


class _VariableTrace:
    def __init__(self, code=None, local=None):
        self.code = code
        self.local = local

    def __call__(self, frame, event, arg):
        if event == "call" and frame.f_code is self.code:
            return self.local
        return None


_async_trace = _VariableTrace()


def _can_track_variables():
    hook = _sys.gettrace()
    return hook is None or type(hook) is _VariableTrace


def _enable_async_trace():
    users = getattr(_async_trace_state, "refcount", 0)
    if users == 0 and _sys.gettrace() is None:
        _sys.settrace(_async_trace)
    _async_trace_state.refcount = users + 1


def _disable_async_trace():
    _async_trace_state.refcount -= 1
    if _async_trace_state.refcount == 0 and _sys.gettrace() is _async_trace:
        _sys.settrace(None)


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


def _signature(func):
    with suppress(Exception):
        return inspect.signature(func)
    return None


def _call_target(func):
    target = func
    while type(target) is functools.partial:
        target = target.func
    fallback = None
    if not hasattr(func, "__name__"):
        fallback = getattr(target, "__name__", class_name(type(target)))
    if not hasattr(target, "__code__"):
        method = inspect.getattr_static(type(target), "__call__", None)
        if type(method) is staticmethod or type(method) is classmethod:
            method = method.__func__
        if inspect.isfunction(method):
            target = method
    return target, fallback


def _keyword_binder(signature):
    names = []
    defaults = {}
    positional_count = 0
    extras = None
    for param in signature.parameters.values():
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.VAR_POSITIONAL):
            return None
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            extras = param.name
            continue
        if param.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD:
            positional_count += 1
        names.append(param.name)
        if param.default is not inspect.Parameter.empty:
            defaults[param.name] = param.default

    def bind(args, kwargs):
        if len(args) > positional_count:
            return None
        values = dict(zip(names, args))
        remaining = kwargs.copy()
        for name in names[len(args):]:
            if name in remaining:
                values[name] = remaining.pop(name)
            elif name in defaults:
                values[name] = defaults[name]
            else:
                return None
        if remaining and (extras is None or not remaining.keys().isdisjoint(values)):
            return None
        if extras is not None:
            values[extras] = remaining
        return values

    return bind


def _frame_masks(code, signature, masked, bound_method):
    """Map the exposed signature to the arguments of the executing wrapper."""
    names = code.co_varnames
    end = code.co_argcount + code.co_kwonlyargcount
    varargs = bool(code.co_flags & inspect.CO_VARARGS)
    keywords = names[end + varargs] if code.co_flags & inspect.CO_VARKEYWORDS else None
    if signature is None:
        return set(names[:end + varargs + (keywords is not None)]) | masked, keywords

    hidden = masked.copy()
    index = int(bound_method)
    for param in signature.parameters.values():
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            if param.name in masked:
                if index < code.co_argcount:
                    hidden.add(names[index])
                elif varargs:
                    hidden.add(names[end])
            index += 1
        elif param.name in masked:
            if param.kind is inspect.Parameter.VAR_POSITIONAL and varargs:
                hidden.add(names[end])
            elif param.kind is inspect.Parameter.VAR_KEYWORD and keywords:
                hidden.add(keywords)
    return hidden, keywords


def watch(
    func=None, *, track_time=True, truncate_len=50, max_depth=None,
    export_path=None, track_vars=False, capture_prints=False, track_memory=False,
    logger=None, log_level=None, mask_args=None, track_return=True,
    assert_return=None, export_json=False, thread_safe=False,
):
    """
    Decorator that traces function calls, producing an indented call tree.

    A functools.partial uses the original function's name and shows the
    remaining arguments. Callable instances without a name use their class name.

    Args:
        track_time (bool): Append execution time to each return line. Default True.
        truncate_len (int): Max characters for argument/return repr. 0 or None to disable.
        max_depth (int): Stop tracing beyond this call depth. None for unlimited.
        export_path (str or Path): Append trace lines to a UTF-8 file. Failed writes
            issue a RuntimeWarning and are retried on subsequent lines.
        track_vars (bool or list): Log local variable assignments. True for all variables,
            or a list of variable name strings to track selectively. Existing
            debugger and coverage trace hooks take precedence.
        capture_prints (bool): Intercept print() calls and log them inline in the tree.
            JSON records store these lines in the "prints" array.
        track_memory (bool): Include the process-wide change in traced memory.
            TraceFlow stops only sessions it started, after the last measurement.
        logger (logging.Logger): A standard Python logger to emit trace lines to.
        log_level (int): The logging level to use (e.g., logging.DEBUG). Defaults to DEBUG if logger is provided.
        mask_args (list): Argument names to mask, including individual **kwargs keys.
        track_return (bool): Whether to log the actual return value. Default True.
        assert_return (callable): A function that takes the return value and returns a bool.
            If False, logs an assertion warning in the trace.
        export_json (bool): Emit one JSON record per completed call.
        thread_safe (bool): Buffer each call tree and serialize its stdout or
            file writes with other buffered calls in this process.

    Returns:
        The decorated function (sync or async wrapper).

    Example::

        >>> @watch(track_time=False)
        ... def fibonacci(n):
        ...     if n <= 1:
        ...         return n
        ...     return fibonacci(n - 1) + fibonacci(n - 2)
        >>> fibonacci(3)
        fibonacci(n=3)
        ├── fibonacci(n=2)
        │   ├── fibonacci(n=1)
        │   │   └── return 1
        │   ├── fibonacci(n=0)
        │   │   └── return 0
        │   └── return 1
        ├── fibonacci(n=1)
        │   └── return 1
        └── return 2
        2
    """
    if func is None:
        return functools.partial(
            watch, track_time=track_time, truncate_len=truncate_len, max_depth=max_depth,
            export_path=export_path, track_vars=track_vars, capture_prints=capture_prints,
            track_memory=track_memory, logger=logger, log_level=log_level,
            mask_args=mask_args, track_return=track_return, assert_return=assert_return,
            export_json=export_json, thread_safe=thread_safe,
        )

    mask_set = set(mask_args or ())
    target, fallback = _call_target(func)
    signature = _signature(func)
    frame_signature = signature
    if track_vars and mask_set and target is not func:
        frame_signature = _signature(target)
    bind_keywords = _keyword_binder(signature) if type(signature) is inspect.Signature else None
    keyword_name = None
    if mask_set and signature is not None:
        keyword_name = next((p.name for p in signature.parameters.values()
                             if p.kind is inspect.Parameter.VAR_KEYWORD), None)
    positional = None
    if signature is not None and all(
        p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        for p in signature.parameters.values()
    ):
        positional = tuple(signature.parameters)

    def _get_repr(val):
        """Return a repr string for *val*, truncated to *truncate_len* characters."""
        try:
            s = repr(val)
        except Exception:  # noqa: BLE001
            return "<repr error>"
        if type(s) is not str:
            s = str.__str__(s)
        if truncate_len and len(s) > truncate_len:
            if truncate_len <= 3:
                return "..."[:truncate_len]
            s = s[:truncate_len - 3] + "..."
        return s

    def _format_arg(name, value, *, keyword_locals=None):
        if mask_set:
            if name in mask_set:
                return "***"
            if name == keyword_locals or name == keyword_name:
                if type(value) is not dict:
                    return "***"
                public = {}
                for key, item in value.items():
                    if type(key) is not str:
                        return "***"
                    public[key] = "***" if key in mask_set else item
                value = public
        return _get_repr(value)

    def _get_masked_args(args, kwargs):
        if not kwargs and positional is not None and len(args) == len(positional):
            return {k: _format_arg(k, v) for k, v in zip(positional, args)}
        arguments = None
        if bind_keywords is not None:
            arguments = bind_keywords(args, kwargs)
        elif signature is not None:
            with suppress(TypeError):
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = bound.arguments
        if arguments is None:
            # Without a reliable binding, any value could be a masked argument.
            raw = {f"pos_{i}": a for i, a in enumerate(args)}
            raw.update(kwargs)
            return {k: "***" if mask_set else _get_repr(v) for k, v in raw.items()}
        return {k: _format_arg(k, v) for k, v in arguments.items()}

    is_async = inspect.iscoroutinefunction(func) or (target is not func and inspect.iscoroutinefunction(target))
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

    def _make_var_tracer(depth):
        """Create a sys.settrace local tracer for variable state tracking."""
        var_prefix = continuation(depth + 1)
        prev_locals = [None]
        hidden, keywords = mask_set, None
        if mask_set and hasattr(target, "__code__"):
            hidden, keywords = _frame_masks(target.__code__, frame_signature, mask_set, inspect.ismethod(target))

        var_filter = None
        if isinstance(track_vars, list):
            var_filter = set(track_vars)

        def local_tracer(frame, event, arg):
            if event == 'line':
                current = {}
                for k, v in frame.f_locals.items():
                    if type(k) is not str or k.startswith('_'):
                        continue
                    if var_filter is not None and k not in var_filter:
                        continue
                    current[k] = "***" if k in hidden else _format_arg(k, v, keyword_locals=keywords)

                if prev_locals[0] is None:
                    # First line event — capture parameters as baseline, don't log them
                    prev_locals[0] = current
                else:
                    for k, v in current.items():
                        if k not in prev_locals[0] or prev_locals[0][k] != v:
                            options.output(f"{var_prefix}· {k} = {v}")
                    prev_locals[0] = current
            return local_tracer

        return local_tracer

    def _wrap(wrapper):
        functools.update_wrapper(wrapper, func)
        if fallback is not None:
            wrapper.__name__ = wrapper.__qualname__ = fallback
        return wrapper

    if is_async:
        @_wrap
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

            with Trace(options, fallback or func.__name__, _get_masked_args(args, kwargs)) as call:
                coro = func(*args, **kwargs)
                if track_vars and not export_json and _can_track_variables():
                    _enable_async_trace()
                    try:
                        if getattr(coro, 'cr_frame', None) is not None:
                            coro.cr_frame.f_trace = _make_var_tracer(depth)
                        call.result = await coro
                    finally:
                        _disable_async_trace()
                else:
                    call.result = await coro
                return call.result
        return async_wrapper

    @_wrap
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

        with Trace(options, fallback or func.__name__, _get_masked_args(args, kwargs)) as call:
            if track_vars and not export_json and _can_track_variables() and hasattr(target, "__code__"):
                old_trace = _sys.gettrace()
                hook = _VariableTrace(target.__code__, _make_var_tracer(depth))
                _sys.settrace(hook)
                try:
                    call.result = func(*args, **kwargs)
                finally:
                    if _sys.gettrace() is hook:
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


class watch_block:
    """
    Trace a named block of code. The same block can be entered repeatedly
    or shared across nested scopes, concurrent tasks and threads.

    Usage::

        with traceflow.watch_block("Loading Data", track_time=True):
            data = load()
            process(data)

    Args:
        name (str): The label for this block in the trace tree.
        track_time (bool): Append execution time. Default True.
        truncate_len (int): Accepted for compatibility with watch. Blocks do
            not format argument or return values.
        export_path (str or Path): Append to a file and warn on write failure.
        capture_prints (bool): Capture print() calls inside the block.
        track_memory (bool): Measure the change in traced memory while keeping
            an existing tracemalloc session running.
        logger (logging.Logger): Emit trace lines via a Python logger.
        log_level (int): Logging level (default DEBUG).
        export_json (bool): Emit one JSON record per completed block.
        thread_safe (bool): Buffer the block and serialize its stdout or file
            writes with other buffered calls in this process.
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

    def _start(self):
        if _enabled:
            return Trace(self._options, self._name).__enter__()
        return None

    def __enter__(self):
        entry = self._start()
        _block_entries.set(entry)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        entry = _block_entries.reset()
        if entry is not None:
            entry.__exit__(exc_type, exc_val, exc_tb)
        return False
