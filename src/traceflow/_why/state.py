"""Compare state after teardown without retaining application objects or values."""

import functools
import os
import sys
import tracemalloc
import types
import weakref
from dataclasses import dataclass
from itertools import islice

from .model import printable

_MAX_NAMESPACES = 128
_MAX_BINDINGS = 4096
_MAX_CHANGES = 256
_MAX_MEMBERS = 64
_MISSING = object()
_CLASS_DICT = type.__dict__["__dict__"].__get__
_CACHE = type(functools.lru_cache()(lambda: None))
_IGNORED = frozenset((
    "__builtins__", "__cached__", "__doc__", "__loader__", "__spec__",
    "__annotations__", "__dict__", "__weakref__", "__pytest_asyncio_scoped_event_loop",
    "_pytestfixturefunction", "pytestmark", "__warningregistry__",
))


def _stamp(value):
    # Use identities inside containers. Comparing or repr-ing user objects can run code.
    cls = type(value)
    if cls is dict:
        return ("dict", len(value), tuple((id(k), id(v)) for k, v in
                                          islice(value.items(), _MAX_MEMBERS)))
    if cls is list:
        return ("list", len(value), tuple(map(id, islice(value, _MAX_MEMBERS))))
    if cls is set:
        return ("set", len(value), frozenset(map(id, islice(value, _MAX_MEMBERS))))
    if cls is _CACHE:
        return ("cache", id(value), _CACHE.cache_info(value).currsize)
    if cls is int:
        return ("number", hash(abs(value)), value < 0, value.bit_length())
    if cls is str or cls is bytes or cls is bool or value is None:
        return ("scalar", id(cls), hash(value))
    return ("object", id(cls), id(value))


class Environment:
    def __init__(self, names):
        self.names = names
        self.previous = None

    def snapshot(self):
        env = os.environ
        raw = getattr(env, "_data", None)
        if type(raw) is dict and type(env) is getattr(os, "_Environ", None):
            # Reading CPython's encoded mapping avoids a __getitem__ event for
            # each setting. Decode names only when the snapshot changes.
            if self.names:
                keys = self.names if os.name == "nt" else map(os.fsencode, self.names)
                raw = {k: raw[k] for k in keys if k in raw}
            else:
                raw = raw.copy()
        else:
            raw = env.copy()
        raw.pop("PYTEST_CURRENT_TEST", None)
        raw.pop(b"PYTEST_CURRENT_TEST", None)
        signature = (tuple(raw), tuple(map(hash, raw.values())))
        if signature != self.previous:
            keys = map(os.fsdecode, signature[0])
            self.stamps = {("env", k): v for k, v in zip(keys, signature[1])
                           if not self.names or k in self.names}
            self.previous = signature
        return self.stamps.copy()


def _active_patches(state):
    # patch.start() can target a module outside the project. Read only the
    # standard library registry when present, without importing unittest.mock.
    mod = sys.modules.get("unittest.mock")
    if type(mod) is not types.ModuleType:
        return
    patch = vars(mod).get("_patch")
    if type(patch) is not type:
        return
    active = vars(patch).get("_active_patches")
    if type(active) is not list:
        return
    for entry in active:
        if type(entry) is not patch:
            continue
        target, attr = vars(entry).get("target"), vars(entry).get("attribute")
        if type(target) is types.ModuleType:
            prefix = vars(target).get("__name__")
        elif type(target) is type:
            prefix = target.__module__ + "." + target.__name__
        else:
            continue
        if type(prefix) is str and type(attr) is str:
            name = prefix + "." + attr
            if ("global", name) not in state and ("class", name) not in state:
                state["mock", name] = id(entry)


class Bindings:
    """Reuse stamps for untouched bindings. Mutable members still need a sample."""

    def __init__(self):
        self.identities = None
        self.stamps = {}
        self.mutable = {}

    def sample(self, kind, prefix, space, remaining, limits):
        if len(space) > _MAX_BINDINGS:
            space = dict(islice(space.items(), _MAX_BINDINGS))
            limits.add("binding limit")
        identities = (list(map(id, space)), list(map(id, space.values())), remaining)
        if identities != self.identities:
            self.identities = identities
            self.stamps.clear()
            self.mutable.clear()
            for key, value in space.items():
                if type(key) is not str or key in _IGNORED or not key.isidentifier():
                    continue
                if len(self.stamps) >= remaining:
                    limits.add("binding limit")
                    break
                resource = (kind, prefix + "." + key)
                cls = type(value)
                if cls is dict or cls is list or cls is set or cls is _CACHE:
                    self.mutable[key] = resource
                    self.stamps[resource] = None
                else:
                    self.stamps[resource] = _stamp(value)
        for key, resource in self.mutable.items():
            value = space[key]
            if type(value) is not _CACHE and len(value) > _MAX_MEMBERS:
                limits.add("shallow container sample")
            self.stamps[resource] = _stamp(value)
        return self.stamps


@dataclass
class Change:
    test: object
    resource: tuple
    kind: str
    action: str
    write: dict


class State:
    def __init__(self, sources, prefixes=(), env_names=()):
        self.sources = sources
        self.prefixes = tuple(prefixes)
        self.env_names = {k.upper() if os.name == "nt" else k for k in env_names}
        self.environment = Environment(self.env_names)
        self.limits = set()
        self.changes = {}
        self.namespaces = {}
        self.bindings = {}
        self.module_classes = {}
        self.module_count = -1
        self.discover()
        self.initial = self.last = self.snapshot()

    def discover(self):
        if len(sys.modules) == self.module_count:
            return
        self.module_count = len(sys.modules)
        for name, module in sys.modules.copy().items():
            if type(module) is not types.ModuleType or type(name) is not str or name in self.module_classes:
                continue
            if self.prefixes:
                if not any(name == p or name.startswith(p + ".") for p in self.prefixes):
                    continue
            elif name == "traceflow" or name.startswith("traceflow."):
                continue
            if self._eligible(module) and not self._register(name, module):
                break

    def _eligible(self, module):
        if type(module) is not types.ModuleType:
            return False
        filename = vars(module).get("__file__")
        return bool(self.prefixes or (type(filename) is str and self.sources.relative(filename)))

    def _register(self, name, module):
        if not self._add(name, module):
            return False
        classes = self.module_classes[name] = []
        for key, value in list(islice(vars(module).items(), _MAX_BINDINGS)):
            if type(key) is not str or not key.isidentifier() or not issubclass(type(value), type):
                continue
            owner = _CLASS_DICT(value).get("__module__")
            if type(owner) is str and owner == name:
                prefix = name + "." + key
                if prefix in self.module_classes:
                    continue
                if not self._add(prefix, value):
                    return False
                classes.append(prefix)
        return True

    def _refresh_modules(self):
        for name, classes in self.module_classes.items():
            module = sys.modules.get(name)
            ref = self.namespaces[name]
            if ref is not None and module is not None and ref() is module:
                continue
            if ref is not None:
                for prefix in classes:
                    if prefix not in self.module_classes:
                        del self.namespaces[prefix], self.bindings[prefix]
                classes.clear()
                self.namespaces[name] = None
                del self.bindings[name]
            if self._eligible(module):
                self._register(name, module)

    def _add(self, name, obj):
        if name not in self.namespaces and len(self.namespaces) >= _MAX_NAMESPACES:
            self.limits.add("namespace limit")
            return False
        self.namespaces[name] = weakref.ref(obj)
        self.bindings[name] = Bindings()
        return True

    def spaces(self):
        for name, ref in self.namespaces.items():
            obj = ref() if ref is not None else None
            if obj is not None:
                if type(obj) is types.ModuleType:
                    yield "global", name, vars(obj)
                else:
                    yield "class", name, _CLASS_DICT(obj)

    def snapshot(self):
        state = self.environment.snapshot()
        state["process", "tracemalloc"] = tracemalloc.is_tracing()
        state["process", "sys.path"] = _stamp(sys.path)
        state["process", "sys.platform"] = _stamp(sys.platform)
        try:
            state["process", "cwd"] = hash(os.getcwd())
        except OSError:
            state["process", "cwd"] = None
        remaining = _MAX_BINDINGS
        for kind, prefix, space in self.spaces():
            if remaining == 0:
                self.limits.add("binding limit")
                break
            stamps = self.bindings[prefix].sample(kind, prefix, space, remaining, self.limits)
            state.update(stamps)
            remaining -= len(stamps)
        _active_patches(state)
        return state

    def _kind(self, key, stamp):
        if key[0] in ("global", "class") and stamp is not _MISSING:
            if stamp[0] == "cache":
                return "cache"
            if stamp[0] == "object":
                module = sys.modules.get("unittest.mock")
                if module:
                    prefix, attr = key[1].rsplit(".", 1)
                    owner = self.namespaces[prefix]()
                    if owner is not None:
                        space = vars(owner) if type(owner) is types.ModuleType else _CLASS_DICT(owner)
                        if issubclass(type(space.get(attr)), module.NonCallableMock):
                            return "mock"
        return key[0]

    def advance(self, test, writes):
        self._refresh_modules()
        new = ()
        if len(sys.modules) != self.module_count:
            previous_names = set(self.namespaces)
            self.discover()
            new = self.namespaces.keys() - previous_names
        now = self.snapshot()
        if now == self.last:
            return False
        recorded = False
        for key in self.last.keys() | now.keys():
            before, after = self.last.get(key, _MISSING), now.get(key, _MISSING)
            if before == after:
                continue
            if key[0] in ("global", "class") and key[1].rsplit(".", 1)[0] in new:
                # A first import is the baseline, not evidence of a leak.
                self.initial[key] = after
                continue
            if self.initial.get(key, _MISSING) == after:
                self.changes.pop(key, None)
                continue
            if len(self.changes) >= _MAX_CHANGES and key not in self.changes:
                self.limits.add("change history limit")
                continue
            action = "added" if before is _MISSING else "removed" if after is _MISSING else "changed"
            self.changes[key] = Change(test, key, self._kind(key, after), action, writes.get(key, {}))
            recorded = True
        self.last = now
        return recorded

    def candidates(self, reads, failed, names=()):
        def rank(change):
            kind, name = change.resource
            group, _, attr = name.rpartition(".")
            mentioned = name in names
            if kind in ("global", "class", "mock"):
                mentioned |= group in names or group.rpartition(".")[2] in names or attr in names
            return (change.resource not in reads, not mentioned, -change.test.public["order"],
                    not change.write, kind == "class", change.resource)

        grouped = {}
        for change in sorted(self.changes.values(), key=rank):
            if change.test.nodeid == failed.nodeid:
                continue
            key = change.resource
            group = grouped.setdefault(change.test.public["order"], (change.test, []))
            group[1].append({
                "kind": change.kind, "name": printable(key[1]), "action": change.action,
                "write": change.write, "read": reads.get(key),
            })
        return list(grouped.values())
