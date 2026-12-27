"""Route trace lines and captured stdout without mixing the two."""

import sys as _sys
import threading as _threading
import warnings
from contextlib import suppress

from ._scope import ScopedValue

_print_capturer_active = ScopedValue('print_capturer_active')
_log_buffer = ScopedValue('log_buffer')
_stdout_lock = _threading.Lock()
class_name = type.__dict__["__name__"].__get__
_ASCII_TREE = str.maketrans({"│": "|", "├": "+", "└": "`", "─": "-", "·": "*"})


def print_text(message, file=None):
    try:
        print(message, file=file)
    except UnicodeEncodeError:
        text = message.translate(_ASCII_TREE).encode("ascii", "backslashreplace").decode("ascii")
        print(text, file=file)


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


class LogBuffer:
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
        if "\n" not in text:
            if text:
                active.pending.append(text)
        else:
            first, *lines = text.split("\n")
            active.pending.append(first)
            active.flush()
            last = lines.pop()
            for line in lines:
                active.emit(line)
            if last:
                active.pending.append(last)
        return len(text)

    def flush(self):
        active = _print_capturer_active.get()
        if active is None:
            return self._original.flush()
        active.flush()

    def __getattr__(self, name):
        return getattr(self._original, name)


class PrintCapture:
    """Share a stdout hook while keeping partial lines local to each call."""

    def __init__(self, log, prefix, export_json):
        self.pending = []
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
            line = "".join(self.pending)
            self.pending.clear()
            self.emit(line)

    def close(self):
        _print_capturer_active.reset(self.token)
        with _stdout_lock:
            self.stream.users -= 1
            if self.stream.users == 0 and _sys.stdout is self.stream:
                _sys.stdout = self.stream._original
        self.flush()


class Output:
    """A destination shared by every invocation of one decorator or block."""

    def __init__(self, export_path, logger, log_level):
        self.path = export_path
        self.logger = logger
        self.level = log_level
        self._warned = False

    def __call__(self, message):
        if self.logger is not None:
            _emit(self._log, message)
        elif self.path:
            _emit(self._append, message)
        else:
            _emit(print_text, message)

    def _log(self, message):
        import logging
        level = self.level if self.level is not None else logging.DEBUG
        self.logger.log(level, message)

    def _append(self, message):
        try:
            with open(self.path, "a", encoding="utf-8") as stream:
                stream.write(message + "\n")
        except (OSError, ValueError, TypeError, OverflowError) as error:
            if self._warned:
                return
            self._warned = True
            destination = "<export path>"
            with suppress(Exception):
                destination = str.__str__(str(self.path))
            try:
                warnings.warn(
                    f"TraceFlow could not write to {destination} ({class_name(type(error))}). "
                    "Trace output may be incomplete.",
                    RuntimeWarning,
                    stacklevel=2,
                )
            except RuntimeWarning:
                # A warnings-as-errors filter must not replace the application's result or exception.
                pass
        else:
            self._warned = False
