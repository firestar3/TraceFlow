"""
Core implementation of the TraceFlow @watch decorator.

This module contains all tracing logic: call tree rendering, timing,
variable state tracking, truncation, exception handling, and async support.
"""

import functools
import contextvars
import inspect
import time as _time
import sys as _sys
import tracemalloc as _tracemalloc
import threading as _threading

# ── Global State ────────────────────────────────────────────────

_depth = contextvars.ContextVar('depth', default=0)
_enabled = True

_print_capturer_active = contextvars.ContextVar('print_capturer_active', default=None)
_log_buffer = contextvars.ContextVar('log_buffer', default=None)
_stdout_lock = _threading.Lock()

_async_trace_state = _threading.local()

def _enable_async_trace():
    if not hasattr(_async_trace_state, 'refcount'):
        _async_trace_state.refcount = 0
        _async_trace_state.old_trace = _sys.gettrace()
    
    if _async_trace_state.refcount == 0:
        _async_trace_state.old_trace = _sys.gettrace()
        if _async_trace_state.old_trace is None:
            _sys.settrace(lambda f, e, a: None)
            
    _async_trace_state.refcount += 1

def _disable_async_trace():
    if hasattr(_async_trace_state, 'refcount') and _async_trace_state.refcount > 0:
        _async_trace_state.refcount -= 1
        if _async_trace_state.refcount == 0:
            if _async_trace_state.old_trace is None:
                _sys.settrace(None)
            else:
                _sys.settrace(_async_trace_state.old_trace)


def _exception_message(exc):
    """Formatting an exception must not replace the original error."""
    try:
        return str(exc)
    except Exception:
        return "<str error>"


def _emit(log, msg):
    """Keep trace output separate from the application's own print calls."""
    buffer = _log_buffer.get()
    if buffer is not None:
        buffer.append((log, msg))
    elif _print_capturer_active.get() is None:
        log(msg)
    else:
        token = _print_capturer_active.set(None)
        try:
            log(msg)
        finally:
            _print_capturer_active.reset(token)


class _LogBuffer:
    def __init__(self):
        self.lines = []
        self.token = _log_buffer.set(self.lines)

    def close(self):
        _log_buffer.reset(self.token)
        parent = _log_buffer.get()
        if parent is not None:
            parent.extend(self.lines)
        else:
            for log, msg in self.lines:
                _emit(log, msg)


class _MultiplexingStdout:
    def __init__(self, original_stdout):
        self._original = original_stdout
        self.users = 0

    def write(self, text):
        active = _print_capturer_active.get()
        if active is None:
            return self._original.write(text)
        lines = (active.pending + text).split("\n")
        active.pending = lines.pop()
        for line in lines:
            active.emit(line)
        return len(text)

    def flush(self):
        active = _print_capturer_active.get()
        if active is None:
            return self._original.flush()
        active.flush()

    def __getattr__(self, name):
        return getattr(self._original, name)


class _PrintCapture:
    """Share a stdout hook while keeping partial lines local to each call."""

    def __init__(self, log, prefix, export_json):
        self.pending = ""
        self.lines = [] if export_json else None
        if export_json:
            self.emit = self.lines.append
        else:
            self.emit = lambda line: log(f"{prefix}· print: {line}")
        with _stdout_lock:
            if not isinstance(_sys.stdout, _MultiplexingStdout):
                _sys.stdout = _MultiplexingStdout(_sys.stdout)
            self.stream = _sys.stdout
            self.stream.users += 1
        self.token = _print_capturer_active.set(self)

    def flush(self):
        if self.pending:
            self.emit(self.pending)
            self.pending = ""

    def close(self):
        _print_capturer_active.reset(self.token)
        with _stdout_lock:
            self.stream.users -= 1
            if self.stream.users == 0 and _sys.stdout is self.stream:
                _sys.stdout = self.stream._original
        self.flush()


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

def watch(func=None, *, track_time=True, truncate_len=50, max_depth=None, export_path=None, track_vars=False, capture_prints=False, track_memory=False, logger=None, log_level=None, mask_args=None, track_return=True, assert_return=None, export_json=False, thread_safe=False):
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
        return functools.partial(watch, track_time=track_time, truncate_len=truncate_len,
                                 max_depth=max_depth, export_path=export_path, 
                                 track_vars=track_vars, capture_prints=capture_prints, 
                                 track_memory=track_memory, logger=logger, log_level=log_level,
                                 mask_args=mask_args, track_return=track_return, assert_return=assert_return,
                                 export_json=export_json, thread_safe=thread_safe)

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

    def _actual_log(msg):
        """Print to console, append to file, or send to Python logger."""
        if logger is not None:
            import logging
            level = log_level if log_level is not None else logging.DEBUG
            logger.log(level, msg)
        elif export_path:
            try:
                with open(export_path, "a", encoding="utf-8") as f:
                    f.write(msg + "\n")
            except Exception:
                pass
        else:
            print(msg)

    def _log(msg):
        _emit(_actual_log, msg)

    def _prefix(depth):
        """Build the tree prefix for a child node at the given depth."""
        if depth == 0:
            return ""
        return "│   " * (depth - 1) + "├── "

    def _continuation(depth):
        """Build the continuation (vertical lines) for content at the given depth."""
        return "│   " * depth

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

    def _trace_call(args, kwargs, depth):
        """Print the function call line and return (start_time, arg_dict)."""
        arg_dict = _get_masked_args(args, kwargs)
        
        if not export_json:
            formatted_args = [f"{k}={v}" for k, v in arg_dict.items()]
            all_args = ", ".join(formatted_args)
            call_str = f"{func.__name__}({all_args})"
            _log(f"{_prefix(depth)}{call_str}")
            
        return _time.perf_counter() if track_time else None, arg_dict

    def _trace_return(depth, start_time, arg_dict, result=None, exc=None, mem_diff=None,
                      prints=None):
        """Print the return/exception line as the last child of the call, or emit JSON."""
        if export_json:
            import json
            import threading
            import datetime
            log_obj = {
                "name": func.__name__,
                "depth": depth,
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "thread_id": threading.get_ident(),
                "args": arg_dict,
            }
            if prints is not None:
                log_obj["prints"] = prints
            if track_time and start_time:
                log_obj["duration_ms"] = (_time.perf_counter() - start_time) * 1000
            if track_memory and mem_diff is not None:
                log_obj["memory_diff_mb"] = mem_diff / 1024 / 1024
            
            if exc is not None:
                log_obj["exception"] = type(exc).__name__
                log_obj["exception_msg"] = _exception_message(exc)
            else:
                if assert_return is not None:
                    try:
                        if not assert_return(result):
                            log_obj["assert_return_failed"] = True
                    except Exception as e:
                        log_obj["assert_return_error"] = _exception_message(e)
                if not track_return:
                    log_obj["return"] = "<hidden>"
                else:
                    log_obj["return"] = _get_repr(result)
            
            _log(json.dumps(log_obj))
            return

        elapsed = f" [{_time.perf_counter() - start_time:.4f}s]" if (track_time and start_time) else ""
        mem_str = ""
        if mem_diff is not None:
            if mem_diff >= 0:
                mem_str = f" [+{mem_diff / 1024 / 1024:.4f} MB]"
            else:
                mem_str = f" [{mem_diff / 1024 / 1024:.4f} MB]"

        ret_prefix = _continuation(depth) + "└── "
        if exc is not None:
            _log(f"{ret_prefix}{type(exc).__name__}: {_exception_message(exc)}{elapsed}{mem_str}")
        else:
            if assert_return is not None:
                try:
                    if not assert_return(result):
                        _log(f"{_continuation(depth)}│   · [WARNING] assert_return failed")
                except Exception as e:
                    _log(f"{_continuation(depth)}│   · [WARNING] assert_return raised {type(e).__name__}: {_exception_message(e)}")
            
            if not track_return:
                _log(f"{ret_prefix}return <hidden>{elapsed}{mem_str}")
            else:
                _log(f"{ret_prefix}return {_get_repr(result)}{elapsed}{mem_str}")

    # ── Variable state tracking (sys.settrace) ──────────────────

    def _make_var_tracer(depth, is_async=False):
        """Create a sys.settrace local tracer for variable state tracking."""
        var_prefix = _continuation(depth) + "│   "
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
                            _log(f"{var_prefix}· {k} = {v}")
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

    is_async = inspect.iscoroutinefunction(func)

    class _TracedCall:
        """Share one cleanup path for sync calls, awaits, errors and cancellation."""

        def __init__(self, args, kwargs, depth):
            self.depth = depth
            self.result = None
            self.mem_start = None
            self.capture = None
            self.buffer = _LogBuffer() if is_async or thread_safe else None
            try:
                self.start, self.arg_dict = _trace_call(args, kwargs, depth)
                if track_memory:
                    if not _tracemalloc.is_tracing():
                        _tracemalloc.start()
                    self.mem_start = _tracemalloc.get_traced_memory()[0]
                if capture_prints:
                    prefix = _continuation(depth) + "│   "
                    self.capture = _PrintCapture(_log, prefix, export_json)
            except BaseException:
                if self.buffer:
                    self.buffer.close()
                raise

        def __enter__(self):
            self.token = _depth.set(self.depth + 1)
            return self

        def __exit__(self, exc_type, exc, tb):
            _depth.reset(self.token)
            try:
                if self.capture:
                    self.capture.close()
                mem_diff = None
                if self.mem_start is not None:
                    mem_diff = _tracemalloc.get_traced_memory()[0] - self.mem_start
                _trace_return(self.depth, self.start, self.arg_dict, result=self.result,
                              exc=exc, mem_diff=mem_diff,
                              prints=self.capture.lines if self.capture else None)
            finally:
                if self.buffer:
                    self.buffer.close()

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

            with _TracedCall(args, kwargs, depth) as call:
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

        with _TracedCall(args, kwargs, depth) as call:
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
        self._track_time = track_time
        self._truncate_len = truncate_len
        self._export_path = export_path
        self._capture_prints = capture_prints
        self._track_memory = track_memory
        self._logger = logger
        self._log_level = log_level
        self._export_json = export_json
        self._thread_safe = thread_safe

    # ── internal helpers ────────────────────────────────────────

    def _get_repr(self, val):
        s = repr(val)
        if self._truncate_len and len(s) > self._truncate_len:
            s = s[:self._truncate_len - 3] + "..."
        return s

    def _actual_log(self, msg):
        if self._logger is not None:
            import logging
            level = self._log_level if self._log_level is not None else logging.DEBUG
            self._logger.log(level, msg)
        elif self._export_path:
            try:
                with open(self._export_path, "a", encoding="utf-8") as f:
                    f.write(msg + "\n")
            except Exception:
                pass
        else:
            print(msg)

    def _log(self, msg):
        _emit(self._actual_log, msg)

    @staticmethod
    def _prefix(depth):
        if depth == 0:
            return ""
        return "│   " * (depth - 1) + "├── "

    @staticmethod
    def _continuation(depth):
        return "│   " * depth

    # ── context protocol ────────────────────────────────────────

    def __enter__(self):
        if not _enabled:
            self._active = False
            return self

        self._active = True
        self._depth = _depth.get()
        
        self._buffer = _LogBuffer() if self._thread_safe else None

        if not self._export_json:
            self._log(f"{self._prefix(self._depth)}{self._name}")
            
        self._depth_token = _depth.set(self._depth + 1)

        self._capture = None
        if self._capture_prints:
            prefix = self._continuation(self._depth) + "│   "
            self._capture = _PrintCapture(self._log, prefix, self._export_json)

        self._mem_start = None
        if self._track_memory:
            if not _tracemalloc.is_tracing():
                _tracemalloc.start()
            self._mem_start = _tracemalloc.get_traced_memory()[0]

        self._start_time = _time.perf_counter() if self._track_time else None
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if not self._active:
            return False

        _depth.reset(self._depth_token)
        try:
            if self._capture:
                self._capture.close()
            self._log_exit(exc_val)
        finally:
            if self._buffer:
                self._buffer.close()
        return False  # do not suppress exceptions

    def _log_exit(self, exc_val):
        elapsed = ""
        if self._track_time and self._start_time is not None:
            elapsed = f" [{_time.perf_counter() - self._start_time:.4f}s]"

        mem_str = ""
        if self._track_memory and self._mem_start is not None:
            mem_diff = _tracemalloc.get_traced_memory()[0] - self._mem_start
            if mem_diff >= 0:
                mem_str = f" [+{mem_diff / 1024 / 1024:.4f} MB]"
            else:
                mem_str = f" [{mem_diff / 1024 / 1024:.4f} MB]"

        if self._export_json:
            import json
            import threading
            import datetime
            log_obj = {
                "name": self._name,
                "depth": self._depth,
                "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "thread_id": threading.get_ident(),
                "args": {},
            }
            if self._capture:
                log_obj["prints"] = self._capture.lines
            if self._track_time and self._start_time:
                log_obj["duration_ms"] = (_time.perf_counter() - self._start_time) * 1000
            if self._track_memory and self._mem_start is not None:
                mem_diff = _tracemalloc.get_traced_memory()[0] - self._mem_start
                log_obj["memory_diff_mb"] = mem_diff / 1024 / 1024
            if exc_val is not None:
                log_obj["exception"] = type(exc_val).__name__
                log_obj["exception_msg"] = _exception_message(exc_val)
            
            self._log(json.dumps(log_obj))
        else:
            ret_prefix = self._continuation(self._depth) + "└── "
            if exc_val is not None:
                self._log(f"{ret_prefix}{type(exc_val).__name__}: {_exception_message(exc_val)}{elapsed}{mem_str}")
            else:
                self._log(f"{ret_prefix}done{elapsed}{mem_str}")
