"""Identifiers for local replays and the smaller set of fields safe to publish."""

import hashlib
import os
import re
from dataclasses import dataclass
from functools import lru_cache


class Sources:
    def __init__(self, root):
        self.root = os.path.join(os.path.normcase(os.path.abspath(str(root))), "")
        self.relative = lru_cache(maxsize=1024)(self._relative)

    def _relative(self, filename):
        if not filename or filename.startswith("<"):
            return None
        path = os.path.abspath(filename)
        if not os.path.normcase(path).startswith(self.root):
            return None
        relative = path[len(self.root):].replace(os.sep, "/")
        if any(part in ("site-packages", "dist-packages", ".venv", ".tox", ".nox")
               for part in relative.split("/")):
            return None
        return printable(relative)

    def location(self, frame, lineno=None):
        path = self.relative(frame.f_code.co_filename)
        if path:
            return {"file": path, "line": lineno or frame.f_lineno}
        return None


def printable(text):
    text = text[:300]
    if text.isprintable():
        return text
    return "".join(c if c.isprintable() else "?" for c in text)


@dataclass
class Test:
    nodeid: str
    public: dict

    def identify(self, item, sources):
        if "id" in self.public:
            return
        # IDs in brackets often contain request bodies, credentials or paths.
        label = self.nodeid.partition("[")[0]
        filename = sources.relative(str(item.path))
        if not filename:
            _, sep, name = label.partition("::")
            label = item.path.name.partition("[")[0] + sep + name
        digest = hashlib.sha256(self.nodeid.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        self.public.update({
            "name": printable(label), "id": digest, "parameterized": "[" in self.nodeid,
            "file": filename, "line": (item.location[1] or 0) + 1,
        })


def command(earlier, failed):
    # Only offer a pasteable command when neither ID needs shell quoting.
    nodes = [earlier.nodeid, failed.nodeid]
    if all(t.public.get("file") for t in (earlier, failed)) and all(
            re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./:-]*", n) for n in nodes):
        return "python -m pytest " + " ".join(nodes)
    return None


def signature(call, sources):
    result = {"phase": call.when, "exception": None, "site": None}
    if call.excinfo:
        result["exception"] = printable(call.excinfo.typename)
        tb = call.excinfo.tb
        while tb:
            location = sources.location(tb.tb_frame, tb.tb_lineno)
            if location:
                result["site"] = location
            tb = tb.tb_next
    return result


def references(call, sources):
    """Names on the failing path can help order replays. They are not read events."""
    names = set()
    tb = call.excinfo.tb if call.excinfo else None
    while tb:
        frame = tb.tb_frame
        if sources.relative(frame.f_code.co_filename):
            names.update(frame.f_code.co_names)
            names.update(c for c in frame.f_code.co_consts if type(c) is str)
            module = frame.f_globals.get("__name__")
            if type(module) is str:
                names.add(module)
        tb = tb.tb_next
    return names
