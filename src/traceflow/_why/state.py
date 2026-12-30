"""Compare state after teardown without retaining application objects or values."""

import functools
import os
import sys
import tracemalloc
import types
import weakref
from dataclasses import dataclass
from itertools import compress, islice, repeat
from operator import eq, is_, not_

from .model import printable

_MAX_NAMESPACES = 128
_MAX_BINDINGS = 4096
_MAX_CHANGES = 256
_MAX_MEMBERS = 64
_MIN_HELPERS = 64
_MISSING = object()
_PROCESS = object()
_ENVIRONMENT = object()
_FUNCTION_TYPE_ID = id(types.FunctionType)
_CLASS_DICT = type.__dict__["__dict__"].__get__
_CLASS_MODULE = type.__dict__["__module__"].__get__
_CACHE = type(functools.lru_cache()(lambda: None))
_IGNORED = frozenset((
    "__builtins__", "__cached__", "__doc__", "__loader__", "__spec__",
    "__annotations__", "__dict__", "__weakref__", "__pytest_asyncio_scoped_event_loop",
    "_pytestfixturefunction", "pytestmark", "__warningregistry__",
    "@py_builtins", "@pytest_ar",
))


class _Namespace:
    """Addresses can be reused. Comparing weakrefs directly can invoke a metaclass."""

    __slots__ = ("ref",)

    def __init__(self, value):
        self.ref = weakref.ref(value)

    def __eq__(self, other):
        if self is other:
            return True
        value = self.ref()
        return value is not None and type(other) is _Namespace and value is other.ref()


def _stamp(value, previous=None):
    # Use identities inside containers. Comparing or repr-ing user objects can run code.
    cls = type(value)
    if cls is dict:
        return ("dict", len(value), tuple(map(id, islice(value, _MAX_MEMBERS))),
                tuple(map(id, islice(value.values(), _MAX_MEMBERS))))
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
    if cls is types.ModuleType or issubclass(cls, type):
        if (previous and previous[0] == "namespace" and previous[1] == id(cls)
                and previous[2].ref() is value):
            return previous
        return ("namespace", id(cls), _Namespace(value))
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


def _mutable(cls):
    return cls is dict or cls is list or cls is set or cls is _CACHE


def _field(space, name):
    """A non-string key with a matching hash can run its own equality check."""
    for key, value in space.items():
        if type(key) is str and key == name:
            return value
    return None


def _named(space):
    return {k: v for k, v in islice(space.items(), _MAX_BINDINGS) if type(k) is str}


def _module_name(cls):
    return _field(_CLASS_DICT(cls), "__module__")


def _module_lookup(cls):
    for key in _CLASS_DICT(cls):
        if type(key) is not str:
            return _module_name
        if key == "__module__":
            break
    return _CLASS_MODULE


def _defined_here(cls, prefix):
    owner = _module_name(cls)
    return type(owner) is str and owner == prefix


class Bindings:
    """Reuse stamps for untouched bindings. Mutable members still need a sample."""

    def __init__(self):
        self.names = ()
        self.identities = None
        self.stamps = {}
        self.mutable = {}
        self.classes = ()
        self.index_signature = ()
        self.helper_mask = None
        self.owners = ()

    def _key_order(self, space):
        names = self.names
        if names is not None:
            if len(names) == len(space) and all(map(is_, names, space)):
                return names
            names = tuple(space)
            if all(type(key) is str and (key.isidentifier() or key in _IGNORED) for key in names):
                self.names = names
                return names
            self.names = None
        return list(map(id, space))

    def sample(self, kind, prefix, space, remaining, limits):
        keys, values = space, space.values()
        if len(space) > _MAX_BINDINGS:
            keys = tuple(islice(space, _MAX_BINDINGS))
            values = islice(values, _MAX_BINDINGS)
            limits.add("binding limit")
        order = self._key_order(keys)
        value_ids = list(map(id, values))
        identities = (order, value_ids, min(remaining, len(keys)))
        previous = self.identities
        unchanged = identities == previous
        if unchanged and self.owners:
            for ref, owned, get_module in self.owners:
                cls = ref()
                if cls is None:
                    unchanged = False
                    break
                if get_module is None:
                    continue
                owner = get_module(cls)
                if (type(owner) is str and owner == prefix) != owned:
                    unchanged = False
                    break
        if unchanged and not self.mutable:
            return self.stamps, None
        lookup = _named(space) if self.names is None else space
        if unchanged:
            for key in self.mutable:
                if not _mutable(type(lookup.get(key))):
                    unchanged = False
                    break
        if unchanged:
            rebuild = False
            changes = {}
        else:
            # Reuse the resource names only for a complete namespace in the same order.
            # Recheck every value. A replacement can reuse a departed object's address.
            rebuild = not (previous and order is self.names and order is previous[0]
                           and len(space) == previous[2] and remaining >= len(space))
            changes = self._scan(kind, prefix, space, value_ids, remaining, limits, rebuild)
            self.identities = identities
        for key, resource in self.mutable.items():
            stamp = _stamp(lookup[key])
            if stamp[0] in ("dict", "list", "set") and stamp[1] > _MAX_MEMBERS:
                limits.add("shallow container sample")
            if not rebuild and self.stamps[resource] == stamp:
                continue
            changes[resource] = stamp
        if rebuild:
            self.stamps = changes
            return changes, None
        if changes:
            self.stamps = self.stamps.copy()
            self.stamps.update(changes)
        return self.stamps, changes

    def _changed_settings(self, kind, prefix, space, value_ids):
        """Check the type and identity of each helper before reusing its stamp."""
        functions = map(type, compress(space.values(), self.helper_mask))
        if not all(map(is_, functions, repeat(types.FunctionType))):
            return None
        prior = compress(self.identities[1], self.helper_mask)
        if not all(map(eq, prior, compress(value_ids, self.helper_mask))):
            return None
        changed = {}
        classes = []
        for key in compress(self.names, map(not_, self.helper_mask)):
            if key in _IGNORED:
                continue
            value = space[key]
            if key in self.mutable:
                if not _mutable(type(value)):
                    return None
                continue
            resource = kind, prefix + "." + key
            old = self.stamps[resource]
            stamp = _stamp(value, old)
            if stamp == old:
                if (kind == "global" and stamp[0] == "namespace" and type(value) is not types.ModuleType
                        and _defined_here(value, prefix)):
                    classes.append((key, stamp))
                continue
            if old[0] not in ("number", "scalar") or stamp[0] not in ("number", "scalar"):
                return None
            changed[resource] = stamp
        return changed if tuple(classes) == self.classes else None

    def _scan(self, kind, prefix, space, value_ids, remaining, limits, rebuild):
        if not rebuild and self.helper_mask is not None:
            changes = self._changed_settings(kind, prefix, space, value_ids)
            if changes is not None:
                return changes
        stamps = {}
        prior = None if rebuild else iter(self.stamps.items())
        self.mutable.clear()
        owners = {}
        classes, indexed = [], []
        function = types.FunctionType
        for identity, (key, value) in zip(value_ids, space.items()):
            if prior is not None:
                if key in _IGNORED:
                    continue
                resource, old = next(prior)
            else:
                if type(key) is not str or key in _IGNORED:
                    continue
                if self.names is None and not key.isidentifier():
                    continue
                if len(stamps) >= remaining:
                    limits.add("binding limit")
                    break
                resource = kind, prefix + "." + key
                old = None
            cls = type(value)
            if cls is function:
                indexed.append(identity)
                stamp = ("object", _FUNCTION_TYPE_ID, identity)
                if stamp != old:
                    stamps[resource] = stamp
                continue
            if _mutable(cls):
                self.mutable[key] = resource
                if prior is None:
                    stamps[resource] = None
                continue
            stamp = _stamp(value, old)
            if stamp != old:
                stamps[resource] = stamp
            if cls is classmethod or cls is staticmethod:
                indexed.append(identity)
            elif stamp[0] == "namespace":
                ref = stamp[2].ref
                if kind == "global" and cls is not types.ModuleType:
                    owned = _defined_here(value, prefix)
                    owners[identity] = ref, owned, _module_lookup(value)
                    if owned:
                        classes.append((key, stamp))
                else:
                    owners[identity] = ref, None, None
                    if kind == "global":
                        indexed.append((key, stamp))
        self.owners = tuple(owners.values())
        self.classes = tuple(classes)
        self.index_signature = tuple(indexed)
        self.helper_mask = None
        if not rebuild and len(indexed) >= _MIN_HELPERS and len(indexed) * 2 >= len(space):
            mask = bytes(map(is_, map(type, space.values()), repeat(types.FunctionType)))
            if sum(mask) * 2 >= len(space):
                self.helper_mask = mask
        return stamps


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
        if self.prefixes:
            return True
        filename = _field(vars(module), "__file__")
        return bool(type(filename) is str and self.sources.relative(filename))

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
        if self.bindings[name].names is None:
            space = _named(space)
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

    def snapshot(self, updates=None):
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
            previous = bindings.stamps
            stamps, changes = bindings.sample(kind, prefix, space, remaining, self.limits)
            if changes and updates is not None and self.last.get(prefix) is previous:
                updates[prefix] = changes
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
                        value = _field(space, attr) if self.bindings[prefix].names is None else space.get(attr)
                        if issubclass(type(value), mock_type):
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

    def _differences(self, current, updates):
        for prefix in self.last.keys() | current.keys():
            old, new = self.last.get(prefix, {}), current.get(prefix, {})
            if old is new:
                continue
            keys = updates.get(prefix)
            # Near the cap, keep the same selection order as a full comparison.
            if keys is None or len(keys) + len(self.changes) > _MAX_CHANGES:
                if old == new:
                    continue
                keys = old.keys() | new.keys()
            for key in keys:
                before, after = old.get(key, _MISSING), new.get(key, _MISSING)
                if before != after:
                    yield prefix, key, before, after

    def advance(self, test, writes):
        revision = self.revision
        written_namespaces = {
            key: self.namespaces.get(key[1].rpartition(".")[0])
            for key in writes if key[0] in ("global", "class")
        } if writes else {}
        self._refresh_modules()
        new = ()
        if tuple(sys.modules) != self.module_names:
            previous_names = set(self.module_classes)
            self.discover()
            new = self.module_classes.keys() - previous_names
        updates = {}
        now = self.snapshot(updates)
        for name in new:
            # A first import is the baseline, not evidence of a leak.
            for prefix in (name, *self.module_classes[name]):
                if prefix in now:
                    self.initial[prefix] = self.last[prefix] = now[prefix]
        if now == self.last and self.revision == revision:
            return False
        recorded = False
        for prefix, key, before, after in self._differences(now, updates):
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
