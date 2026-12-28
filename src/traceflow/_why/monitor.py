"""Observe environment, module, class and tracemalloc changes with local events."""

import os
import sys
import threading
import tracemalloc
from collections import defaultdict
from functools import wraps
from types import FunctionType, ModuleType

from .instructions import access_flags, operations

_MEMORY = ("process", "tracemalloc")
_MAX_EVENTS = 256
_MAX_CODES = 4096
_REPEATS_BEFORE_DISABLE = 2


def _event(callback):
    @wraps(callback)
    def capture(self, code, offset, *args):
        if not self.active or (code is self.get and not self.pending_env):
            return
        # A callback exception would otherwise escape inside the user's code.
        try:
            if threading.get_ident() == self.thread:
                return callback(self, sys._getframe(1), code, offset, args)
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    return capture


class Monitor:
    def __init__(self, state):
        self.state = state
        self.api = getattr(sys, "monitoring", None)
        self.tool = None
        self.active = False
        self.phase = "setup"
        self.fixture = None
        self.codes = {}
        self.targets = {}
        self.callbacks = {}
        self.operations = {}
        self.line_readers = set()
        self.receivers = {}
        self.class_names = {}
        self.unread = {}
        self.planned_changes = None
        self.planned_readers = {}
        self.rearm = set()
        self.repeat_counts = {}
        self.waiting_for = {}
        self.last_offsets = {}
        self.pending_names = None
        self.loads = defaultdict(set)
        self.pending_readers = defaultdict(set)
        self.stores = set()
        self.blocked_writers = set()
        self.watching = set()
        self.reads = {}
        self.writes = {}
        self.pending_env = set()

    def install(self):
        if not self.api:
            return
        try:
            tool = next((i for i in (3, 4) if self.api.get_tool(i) is None), None)
            if tool is None:
                self.state.limits.add("monitoring slots busy")
                return
            self.api.use_tool_id(tool, "TraceFlow Why")
            self.tool = tool
            events = self.api.events
            self.callbacks = {
                events.PY_START: self._env, events.PY_RETURN: self._env,
                events.C_RETURN: self._memory, events.INSTRUCTION: self._instruction,
            }
            for event, callback in self.callbacks.items():
                self.api.register_callback(tool, event, callback)
            self._index()
        except (AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError):
            self.state.limits.add("local monitoring unavailable")
            self.close()

    def _target(self, code, mask):
        key = id(code)
        if key not in self.targets and len(self.targets) >= _MAX_CODES:
            self.state.limits.add("code limit")
            return
        self.api.set_local_events(self.tool, code, mask)
        self.codes[key] = code
        if mask:
            self.targets[key] = mask
        else:
            self.targets.pop(key, None)

    def _clear_targets(self):
        for key in self.targets:
            self.api.set_local_events(self.tool, self.codes[key], 0)
        self.targets.clear()
        self.codes.clear()
        self.operations.clear()
        self.line_readers.clear()
        self.receivers.clear()
        self.class_names.clear()
        self.pending_readers.clear()
        self.loads.clear()
        self.stores.clear()
        self.blocked_writers.clear()
        self.watching.clear()
        self.unread.clear()
        self.planned_changes = None
        self.planned_readers.clear()
        self.rearm.clear()
        self.repeat_counts.clear()
        self.waiting_for.clear()
        self.last_offsets.clear()
        self.pending_names = None

    def _index(self):
        self._clear_targets()
        self.revision = self.state.revision
        env = type(os.environ)
        self.get = env.__getitem__.__code__
        self._target(env.__setitem__.__code__, self.api.events.PY_RETURN)
        self._target(env.__delitem__.__code__, self.api.events.PY_RETURN)
        peers = self._other_tools()
        for kind, prefix, space in self.state.spaces():
            if kind == "class":
                cls_id = id(self.state.namespaces[prefix]())
                self.class_names[cls_id] = prefix if cls_id not in self.class_names else None
            for func in space.values():
                takes_class = type(func) is classmethod
                if takes_class or type(func) is staticmethod:
                    func = func.__func__
                if type(func) is not FunctionType:
                    continue
                code = func.__code__
                key = id(code)
                if key not in self.codes:
                    if not self.state.sources.relative(code.co_filename):
                        continue
                    if len(self.codes) >= _MAX_CODES:
                        self.state.limits.add("code limit")
                        return
                    self.codes[key] = code
                    if "tracemalloc" in code.co_names or "_tracemalloc" in code.co_names:
                        self._target(code, self.api.events.CALL)
                module = func.__globals__.get("__name__")
                if type(module) is not str or module not in self.state.namespaces:
                    continue
                takes_class = takes_class or (kind == "class" and code.co_name == "__new__")
                if takes_class and code.co_argcount:
                    self.receivers[key] = code.co_varnames[0]
                globals_read, attributes_read, writes = access_flags(func, takes_class)
                if globals_read:
                    self.pending_readers[module].add(key)
                if attributes_read:
                    self.pending_readers[None].add(key)
                if writes and key not in self.stores:
                    self.stores.add(key)
                    if not self._instructions(key, peers):
                        self.blocked_writers.add(key)

    def _readers(self, kind, name):
        if kind == "class":
            scope = None
            name = name.rpartition(".")[2]
        else:
            scope = name.rpartition(".")[0]
        # Build the reverse lookup only once a change survives teardown.
        if scope in self.pending_readers:
            prefix = scope + "." if scope is not None else ""
            for key in self.pending_readers.pop(scope):
                for attr in self.codes[key].co_names:
                    self.loads[kind, prefix + attr].add(key)
        return self.loads.get((kind, name), ())

    def _other_tools(self):
        return [i for i in range(6) if i != self.tool and self.api.get_tool(i) is not None]

    def _instructions(self, key, peers):
        code = self.codes[key]
        mask = self.api.events.INSTRUCTION
        for tool in peers:
            other = self.api.get_events(tool) | self.api.get_local_events(tool, code)
            if other & mask:
                self.state.limits.add("instruction events busy")
                return False
            if (sys.version_info < (3, 15) and key not in self.line_readers
                    and other & (self.api.events.LINE | self.api.events.PY_START)):
                self.line_readers.add(key)
                self.operations.pop(key, None)
        current = self.targets.get(key, 0)
        if current & mask:
            self.api.set_local_events(self.tool, code, current & ~mask)
            self.api.set_local_events(self.tool, code, current)
            return True
        self._target(code, current | mask)
        return key in self.targets

    def _unwatch(self, key):
        self._target(self.codes[key], self.targets[key] & ~self.api.events.INSTRUCTION)
        self.watching.remove(key)

    def begin(self):
        self.phase = "setup"
        self.fixture = None
        self.reads = {}
        self.writes = {}
        if self.tool is None:
            return
        if self.state.revision != self.revision:
            self._index()
        elif self.blocked_writers:
            peers = self._other_tools()
            for key in self.blocked_writers.copy():
                if self._instructions(key, peers):
                    self.blocked_writers.remove(key)
        self.thread = threading.get_ident()
        self.last_offsets.clear()
        self.pending_names = None
        changed = self.state.changes
        if not changed and not self.watching and id(self.get) not in self.targets:
            self.unread.clear()
            self.active = True
            return
        # A read cannot connect two tests until a change has survived teardown.
        self.pending_env = {k[1] for k in changed if k[0] == "env"}
        watch_env = bool(self.pending_env)
        if watch_env != bool(self.targets.get(id(self.get))):
            self._target(self.get, self.api.events.PY_START if watch_env else 0)
        self._watch_readers(changed)
        self.active = True

    def _watch_readers(self, changed):
        if self.planned_changes == changed.keys():
            to_enable = self.rearm
        else:
            to_enable = self._select_readers(changed)
            to_enable.update(self.rearm & self.watching)
        self.unread = self.planned_readers.copy()
        if to_enable:
            peers = self._other_tools()
            for key in to_enable:
                if self._instructions(key, peers):
                    self.watching.add(key)
                else:
                    if key in self.watching:
                        self._unwatch(key)
                    self.planned_changes = None
        self.repeat_counts = dict.fromkeys(self.rearm, _REPEATS_BEFORE_DISABLE)
        self.rearm.clear()

    def _select_readers(self, changed):
        self.planned_readers.clear()
        watch = set()
        for resource in changed:
            if resource[0] in ("global", "class"):
                readers = self._readers(*resource)
                if readers:
                    watch.update(readers)
                    self.planned_readers[resource] = readers
        watch.difference_update(self.stores)
        for key in self.watching - watch:
            self._unwatch(key)
        self.planned_changes = set(changed)
        return watch - self.watching

    def _record(self, frame, key, read):
        if read and (key not in self.state.changes or key in self.reads or key in self.writes):
            return
        if len(self.reads) + len(self.writes) >= _MAX_EVENTS:
            self.state.limits.add("event limit")
            return
        while frame:
            site = self.state.sources.location(frame)
            if site:
                info = {"phase": self.phase, "site": site}
                if self.fixture:
                    info["fixture"] = self.fixture
                target = self.reads if read else self.writes
                target[key] = info
                self.unread.pop(key, None)
                return
            frame = frame.f_back

    @_event
    def _env(self, frame, code, offset, unused):
        args = frame.f_locals
        name = args.get("key")
        if type(name) is bytes:
            name = os.fsdecode(name)
        if type(name) is not str or args.get("self") is not os.environ:
            return
        if os.name == "nt":
            name = name.upper()
        if name == "PYTEST_CURRENT_TEST" or (code is self.get and name not in self.pending_env):
            return
        if self.state.env_names and name not in self.state.env_names:
            return
        key = ("env", name)
        self._record(frame.f_back, key, code is self.get)
        if key in self.reads or key in self.writes:
            self.pending_env.discard(name)

    @_event
    def _memory(self, frame, code, offset, args):
        func, _ = args
        if func is tracemalloc.start or func is tracemalloc.stop:
            self._record(frame, _MEMORY, False)
        elif func is tracemalloc.is_tracing:
            self._record(frame, _MEMORY, True)

    def _class_resource(self, frame, receiver, name, read):
        source, variable = receiver
        cls = frame.f_locals.get(variable) if source == "local" else dict.get(frame.f_globals, variable)
        if type(cls) is not type:
            return None
        if read:
            for base in cls.__mro__:
                if name in vars(base):
                    cls = base
                    break
            else:
                return None
        prefix = self.class_names.get(id(cls))
        if prefix is not None and self.state.namespaces[prefix]() is cls:
            return ("class", prefix + "." + name)
        return None

    def _reader_needed(self, key, frame):
        if not self.unread:
            return False
        if self.waiting_for.get(key) in self.unread:
            return True
        for change, readers in self.unread.items():
            if key in readers:
                self.waiting_for[key] = change
                return True
        module = dict.get(frame.f_globals, "__name__")
        if type(module) is str:
            prefix = module + "."
            for name in self.codes[key].co_names:
                resource = ("global", prefix + name)
                if resource in self.unread:
                    self.waiting_for[key] = resource
                    return True
        return False

    def _name_pending(self, name):
        if self.pending_names is None:
            pending = defaultdict(list)
            for binding in self.state.changes:
                if binding[0] in ("global", "class"):
                    pending[binding[1].rpartition(".")[2]].append(binding)
            self.pending_names = pending
        bindings = self.pending_names.get(name)
        while bindings and (bindings[-1] in self.reads or bindings[-1] in self.writes):
            bindings.pop()
        return bool(bindings)

    @_event
    def _instruction(self, frame, code, offset, unused):
        key = id(code)
        events = self.operations.get(key)
        if events is None:
            events = operations(code, self.receivers.get(key), key in self.line_readers)
            self.operations[key] = events
        event = events.get(offset)
        if not event:
            return self.api.DISABLE
        read, name, receiver, prior = event
        if read and key in self.watching:
            if self.unread and offset > self.last_offsets.get(key, -1):
                self.last_offsets[key] = offset
            elif not self._reader_needed(key, frame):
                self._unwatch(key)
                self.rearm.add(key)
                return
            elif not self._name_pending(name) and (prior is None or not self._name_pending(prior)):
                repeats = self.repeat_counts.get(key, 0)
                if repeats < _REPEATS_BEFORE_DISABLE:
                    self.repeat_counts[key] = repeats + 1
                    return
                self.rearm.add(key)
                return self.api.DISABLE
        elif read and not self.unread:
            # A writer can still change the next test, even after every read is known.
            return
        if receiver is None or prior is not None:
            module = frame.f_globals.get("__name__")
            owner = sys.modules.get(module) if type(module) is str else None
            if type(owner) is ModuleType and vars(owner) is frame.f_globals:
                if prior is not None:
                    self._record(frame, ("global", module + "." + prior), True)
                if receiver is None:
                    self._record(frame, ("global", module + "." + name), read)
        if receiver is not None:
            resource = self._class_resource(frame, receiver, name, read)
            if resource is not None:
                self._record(frame, resource, read)

    def close(self):
        self.active = False
        if self.tool is not None:
            try:
                self._clear_targets()
                for event in self.callbacks:
                    self.api.register_callback(self.tool, event, None)
            finally:
                self.api.free_tool_id(self.tool)
                self.tool = None
