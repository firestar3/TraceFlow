"""Save paired HTML and JSON reports without replacing earlier runs."""

import itertools
import os
from contextlib import ExitStack, suppress


def _discard(path, identity):
    # A different writer may have replaced the file before cleanup.
    with suppress(OSError):
        if os.path.samestat(path.lstat(), identity):
            path.unlink()


def _create(path, streams, rollback):
    stream = streams.enter_context(path.open("x", encoding="utf-8"))
    rollback.callback(_discard, path, os.fstat(stream.fileno()))
    return stream


def write_new(path, content):
    with ExitStack() as rollback:
        with ExitStack() as streams:
            _create(path, streams, rollback).write(content)
        rollback.pop_all()


def write_pair(directory, name, html, payload):
    directory.mkdir(parents=True, exist_ok=True)
    for number in itertools.count(1):
        stem = name if number == 1 else f"{name}-{number}"
        page = directory / (stem + ".html")
        trace = directory / (stem + ".json")
        if os.path.lexists(page) or os.path.lexists(trace):
            continue
        # Close both streams before cleanup, including on a failed flush.
        with ExitStack() as rollback:
            with ExitStack() as streams:
                try:
                    first = _create(page, streams, rollback)
                    second = _create(trace, streams, rollback)
                except FileExistsError:
                    continue
                first.write(html)
                second.write(payload)
            rollback.pop_all()
            return page
