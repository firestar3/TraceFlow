"""Route trace lines and captured stdout without mixing the two."""

import os
import sys as _sys
import threading as _threading
import warnings
from contextlib import nullcontext, suppress
from itertools import groupby
from operator import itemgetter

from ._scope import ScopedValue

_print_capturer_active = ScopedValue('print_capturer_active')
_log_buffer = ScopedValue('log_buffer')
_no_lock = nullcontext()
class_name = type.__dict__["__name__"].__get__
_ASCII_TREE = str.maketrans({"│": "|", "├": "+", "└": "`", "─": "-", "·": "*"})


def _reset_locks():
    """A forked child cannot wait for a writer thread left in the parent."""
    global _stdout_lock, _stream_lock, _file_lock
    _stdout_lock = _threading.Lock()
    _stream_lock = _threading.RLock()
    _file_lock = _threading.RLock()


_reset_locks()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_locks)


def print_text(message, file=None):
    stream = _sys.stdout if file is None else file
    if stream is None:
        return
    try:
        stream.write(message + "\n")
    except UnicodeEncodeError:
        text = message.translate(_ASCII_TREE).encode("ascii", "backslashreplace").decode("ascii")
        stream.write(text + "\n")


def _write_lock(entry):
    output = entry[0]
    if output.logger is not None:
        return _no_lock
    return _stream_lock if output.path is None else _file_lock


def _flush_files(entries):
    """Reuse the handle for adjacent lines and resume after a failed write."""
    for output, batch in groupby(entries, itemgetter(0)):
        messages = map(itemgetter(1), batch)
        for message in messages:
            output._write(message, messages)


def _outside_capture(write, value):
    token = _print_capturer_active.set(None)
    try:
        write(value)
    finally:
        _print_capturer_active.reset(token)


def _flush(lines):
    if len(lines) == 1:
        output, message = lines[0]
        with _write_lock(lines[0]):
            output._write(message)
        return
    for lock, entries in groupby(lines, _write_lock):
        with lock:
            if lock is _file_lock:
                _flush_files(entries)
            else:
                for output, message in entries:
                    output._write(message)


class LogBuffer:
    def __init__(self):
        self.lines = []
        self.token = _log_buffer.set(self.lines)

    def close(self):
        _log_buffer.reset(self.token)
        parent = _log_buffer.get()
        if parent is not None:
            parent.extend(self.lines)
        elif _print_capturer_active.get() is None:
            _flush(self.lines)
        else:
            _outside_capture(_flush, self.lines)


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
        buffer = _log_buffer.get()
        if buffer is not None:
            buffer.append((self, message))
        elif _print_capturer_active.get() is None:
            self._write(message)
        else:
            _outside_capture(self._write, message)

    def _write(self, message, following=()):
        destination = None
        try:
            if self.logger is not None:
                import logging
                destination = "logger"
                level = self.level if self.level is not None else logging.DEBUG
                self.logger.log(level, message)
            elif self.path:
                with open(os.fspath(self.path), "a", encoding="utf-8") as stream:
                    stream.write(message + "\n")
                    if following:
                        stream.writelines(line + "\n" for line in following)
            else:
                destination = "stdout"
                print_text(message)
        except Exception as error:  # noqa: BLE001
            if not self._warned:
                self._warned = True
                self._warn(destination, error)
        else:
            self._warned = False

    def _warn(self, destination, error):
        if destination is None:
            destination = "<export path>"
            with suppress(Exception):
                destination = str.__str__(str(self.path))
        # A warnings-as-errors filter must not replace the application's result or exception.
        with suppress(Exception):
            warnings.warn(
                f"TraceFlow could not write to {destination} ({class_name(type(error))}). "
                "Trace output may be incomplete.",
                RuntimeWarning,
                stacklevel=3,
            )
