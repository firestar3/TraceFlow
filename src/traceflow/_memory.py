"""Coordinate overlapping measurements of Python's process-wide allocator."""

import tracemalloc
from threading import Lock


_lock = Lock()
_users = 0
_owned = False


def _release() -> None:
    global _users, _owned
    _users -= 1
    # Overlapping measurements can finish in any order. The last one releases our session.
    if _users == 0 and _owned:
        _owned = False
        tracemalloc.stop()


def start_memory() -> int:
    global _users, _owned
    with _lock:
        if _users == 0 and not tracemalloc.is_tracing():
            tracemalloc.start()
            _owned = True
        _users += 1
        try:
            return tracemalloc.get_traced_memory()[0]
        except BaseException:
            _release()
            raise


def finish_memory(start: int) -> int:
    with _lock:
        try:
            return tracemalloc.get_traced_memory()[0] - start
        finally:
            _release()
