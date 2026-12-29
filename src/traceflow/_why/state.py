"""Compare state after teardown without retaining application objects or values."""

import functools
import os
import sys
import tracemalloc
import types
import weakref
from dataclasses import dataclass
from itertools import islice
from operator import is_

from .model import printable

_MAX_NAMESPACES = 128
_MAX_BINDINGS = 4096
_MAX_CHANGES = 256
_MAX_MEMBERS = 64
_MISSING = object()
_PROCESS = object()
_ENVIRONMENT = object()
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
        signature = (tuple(raw), hash(tuple(raw.values())))
        if signature != self.previous:
            keys = map(os.fsdecode, signature[0])
            self.stamps = {("env", k): hash(v) for k, v in zip(keys, raw.values())
                           if not self.names or k in self.names}
            self.previous = signature
        return self.stamps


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
            owner = _CLASS_DICT(target).get("__module__")
            if type(owner) is not str:
                continue
            prefix = owner + "." + target.__name__
        else:
            continue
        if type(prefix) is str and type(attr) is str:
            name = prefix + "." + attr
            tracked = state.get(prefix, ())
            if ("global", name) not in tracked and ("class", name) not in tracked:
                state[_PROCESS]["mock", name] = id(entry)


class Bindings:
    """Reuse stamps for untouched bindings. Mutable members still need a sample."""

    def __init__(self):
        self.names = ()
        self.identities = None
        self.stamps = {}
        self.mutable = {}
        self.classes = ()
        self.index_signature = ()

    def _key_order(self, space):
        names = self.names
        if names is not None:
            if len(names) == len(space) and all(map(is_, names, space)):
                return names
            names = tuple(space)
            if all(type(key) is str and key.isidentifier() for key in names):
                self.names = names
                return names
            self.names = None
        return list(map(id, space))

    def sample(self, kind, prefix, space, remaining, limits):
        if len(space) > _MAX_BINDINGS:
            space = dict(islice(space.items(), _MAX_BINDINGS))
            limits.add("binding limit")
        identities = (self._key_order(space), list(map(id, space.values())), min(remaining, len(space)))
        stamps = self.stamps
        if identities != self.identities:
            self.identities = identities
            stamps = {}
            self.mutable.clear()
            classes, indexed = [], []
            for key, value in space.items():
                if type(key) is not str or key in _IGNORED or not key.isidentifier():
                    continue
                if len(stamps) >= remaining:
                    limits.add("binding limit")
                    break
                resource = (kind, prefix + "." + key)
                cls = type(value)
                if cls is dict or cls is list or cls is set or cls is _CACHE:
                    self.mutable[key] = resource
                    stamps[resource] = None
                else:
                    stamps[resource] = _stamp(value)
                if cls is types.FunctionType or cls is classmethod or cls is staticmethod:
                    indexed.append(id(value))
                elif kind == "global" and cls is types.ModuleType:
                    indexed.append((key, id(value)))
                elif kind == "global" and issubclass(cls, type):
                    owner = _CLASS_DICT(value).get("__module__")
                    if type(owner) is str and owner == prefix:
                        classes.append((key, id(value)))
            self.classes = tuple(classes)
            self.index_signature = tuple(indexed)
        for key, resource in self.mutable.items():
            value = space[key]
            if type(value) is not _CACHE and len(value) > _MAX_MEMBERS:
                limits.add("shallow container sample")
            stamp = _stamp(value)
            if stamps is self.stamps:
                if stamps[resource] == stamp:
                    continue
                stamps = stamps.copy()
            stamps[resource] = stamp
        self.stamps = stamps
        return stamps


def _differences(previous, current):
    for prefix in previous.keys() | current.keys():
        old, new = previous.get(prefix, {}), current.get(prefix, {})
        if old is new or old == new:
            continue
        for key in old.keys() | new.keys():
            before, after = old.get(key, _MISSING), new.get(key, _MISSING)
            if before != after:
                yield prefix, key, before, after


@dataclass
class Change:
    test: object
    resource: tuple
    kind: str
    action: str
    write: dict
    owner: object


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
        self.revision = 0
        self.discover()
        self.initial = self.last = self.snapshot()

    def discover(self):
        self.module_names = tuple(name for name in sys.modules.copy() if type(name) is str)
        exact = set(self.prefixes)
        submodules = tuple(prefix + "." for prefix in exact)
        for name in self.module_names:
            if name in self.module_classes:
                continue
            if exact:
                if name not in exact and not name.startswith(submodules):
                    continue
            elif name == "traceflow" or name.startswith("traceflow."):
                continue
            module = sys.modules.get(name)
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
        self.module_classes[name] = []
        return True

    def _clear_classes(self, name):
        classes = self.module_classes[name]
        for prefix in classes:
            if prefix not in self.module_classes:
                del self.namespaces[prefix], self.bindings[prefix]
        classes.clear()
        self.revision += 1

    def _update_classes(self, name, space, classes):
        self._clear_classes(name)
        for key, _ in classes:
            prefix = name + "." + key
            if prefix in self.module_classes:
                continue
            if not self._add(prefix, space[key]):
                break
            self.module_classes[name].append(prefix)

    def _refresh_modules(self):
        for name in self.module_classes:
            module = sys.modules.get(name)
            ref = self.namespaces[name]
            if ref is not None and module is not None and ref() is module:
                continue
            if ref is not None:
                self._clear_classes(name)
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
        self.revision += 1
        return True

    def spaces(self):
        for name, classes in self.module_classes.items():
            ref = self.namespaces[name]
            module = ref() if ref is not None else None
            if module is None:
                continue
            yield "global", name, vars(module)
            for prefix in classes:
                if prefix not in self.module_classes:
                    cls = self.namespaces[prefix]()
                    if cls is not None:
                        yield "class", prefix, _CLASS_DICT(cls)

    def snapshot(self):
        process = {
            ("process", "tracemalloc"): tracemalloc.is_tracing(),
            ("process", "sys.path"): _stamp(sys.path),
            ("process", "sys.platform"): _stamp(sys.platform),
        }
        try:
            process["process", "cwd"] = hash(os.getcwd())
        except OSError:
            process["process", "cwd"] = None
        state = {_PROCESS: process, _ENVIRONMENT: self.environment.snapshot()}
        remaining = _MAX_BINDINGS
        for kind, prefix, space in self.spaces():
            if remaining == 0:
                self.limits.add("binding limit")
                break
            bindings = self.bindings[prefix]
            classes, signature = bindings.classes, bindings.index_signature
            stamps = bindings.sample(kind, prefix, space, remaining, self.limits)
            if classes != bindings.classes:
                self._update_classes(prefix, space, bindings.classes)
            if signature != bindings.index_signature:
                self.revision += 1
            state[prefix] = stamps
            remaining -= len(stamps)
        _active_patches(state)
        return state

    def _kind(self, key, stamp):
        if key[0] in ("global", "class") and stamp is not _MISSING:
            if stamp[0] == "cache":
                return "cache"
            if stamp[0] == "object":
                module = sys.modules.get("unittest.mock")
                mock_type = vars(module).get("NonCallableMock") if type(module) is types.ModuleType else None
                if type(mock_type) is type:
                    prefix, attr = key[1].rsplit(".", 1)
                    owner = self.namespaces[prefix]()
                    if owner is not None:
                        space = vars(owner) if type(owner) is types.ModuleType else _CLASS_DICT(owner)
                        if issubclass(type(space.get(attr)), mock_type):
                            return "mock"
        return key[0]

    def _reassign_changes(self, test):
        """A new owner can have exactly the same value as the one it replaced."""
        recorded = False
        for key, change in self.changes.items():
            if key[0] not in ("global", "class"):
                continue
            owner = self.namespaces.get(key[1].rpartition(".")[0])
            if owner is not change.owner:
                change.owner = owner
                change.test = test
                change.write = {}
                recorded = True
        return recorded

    def advance(self, test, writes):
        revision = self.revision
        written_namespaces = {
            key: self.namespaces.get(key[1].rpartition(".")[0])
            for key in writes if key[0] in ("global", "class")
        }
        self._refresh_modules()
        new = ()
        if tuple(sys.modules) != self.module_names:
            previous_names = set(self.module_classes)
            self.discover()
            new = self.module_classes.keys() - previous_names
        now = self.snapshot()
        for name in new:
            # A first import is the baseline, not evidence of a leak.
            for prefix in (name, *self.module_classes[name]):
                if prefix in now:
                    self.initial[prefix] = self.last[prefix] = now[prefix]
        if now == self.last and self.revision == revision:
            return False
        recorded = False
        for prefix, key, before, after in _differences(self.last, now):
            if self.initial.get(prefix, {}).get(key, _MISSING) == after:
                self.changes.pop(key, None)
                continue
            if len(self.changes) >= _MAX_CHANGES and key not in self.changes:
                self.limits.add("change history limit")
                continue
            action = "added" if before is _MISSING else "removed" if after is _MISSING else "changed"
            site = writes.get(key, {})
            owner = self.namespaces.get(prefix)
            if key in written_namespaces and written_namespaces[key] is not owner:
                site = {}
            self.changes[key] = Change(test, key, self._kind(key, after), action, site, owner)
            recorded = True
        self.last = now
        if self.revision != revision:
            recorded = self._reassign_changes(test) or recorded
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
