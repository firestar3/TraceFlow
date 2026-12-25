"""Resolve project paths against the directory where recording started."""

import dis
import os
from functools import lru_cache
from pathlib import Path

_STDLIB_ARCHIVE = getattr(dis.__spec__.loader, "archive", None)


def source_lookup(script, root, *, resolve=True):
    initial_dir = Path.cwd()
    package = Path(__file__).resolve().parent

    @lru_cache(maxsize=512)
    def source(filename):
        if not filename or filename.startswith("<"):
            return None
        try:
            path = initial_dir / filename
            # Following links releases the GIL for filesystem I/O. Sampling
            # uses the paths in code objects so a snapshot stays synchronous.
            path = path.resolve() if resolve else Path(os.path.normpath(path))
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

    return source


def zip_origin(frame, loader):
    # Embedded Python can give zipped stdlib functions bare names like "os.py".
    if loader.archive == _STDLIB_ARCHIVE:
        return None
    filename = frame.f_globals.get("__file__")
    return filename if isinstance(filename, str) else None
