"""Context-local values whose lifetimes end even in copied task contexts."""

from contextvars import ContextVar

_CLOSED = object()


class _Entry:
    __slots__ = ("parent", "value")

    def __init__(self, value, parent):
        self.value = value
        self.parent = parent


class ScopedValue:
    def __init__(self, name, default=None):
        self._current = ContextVar(name, default=None)
        self._default = default

    def _active(self):
        entry = self._current.get()
        while entry is not None and entry.value is _CLOSED:
            entry = entry.parent
        return entry

    def get(self):
        entry = self._active()
        return entry.value if entry is not None else self._default

    def set(self, value):
        return self._current.set(_Entry(value, self._active()))

    def reset(self, token=None):
        entry = self._current.get()
        if token is None:
            self._current.set(entry.parent)
        else:
            self._current.reset(token)
        value = entry.value
        entry.value = _CLOSED
        return value
