"""Observe environment, module, class and tracemalloc changes with local events."""

import inspect
import os
import sys
import threading
import tracemalloc
from collections import defaultdict
from functools import wraps
from types import ModuleType

from .index import AccessIndex
from .instructions import LinePlan, operations

_SUSPENDABLE = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
_MEMORY = ("process", "tracemalloc")
_SYS_SETTINGS = {name: ("process", "sys." + name) for name in ("path", "platform")}
_MAX_EVENTS = 256
_MAX_CODES = 4096
_REPEATS_BEFORE_DISABLE = 2
_WRITER_REPEATS_BEFORE_DISABLE = 64
_ENV_REPEATS_BEFORE_DISABLE = 8


def _has_binding(space, name):
    """Check a delete target before execution without invoking user-defined key equality."""
    return any(type(key) is str and key == name for key in space)


def _event(callback):
    @wraps(callback)
    def capture(self, code, offset, *args):
        if not self.active:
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
        self.line_plans = {}
        self.line_tools = {}
        self.pending_paths = {}
        self.skipped_edge = None
        self.covered_calls = set()
        self.running_codes = None
        self.direct_lines = set()
        self.index = AccessIndex(self.codes)
        self.unread = {}
        self.planned_changes = None
        self.planned_readers = {}
        self.reader_names = {}
        self.rearm = set()
        self.repeat_counts = {}
        self.repeat_writer = None
        self.repeat_offsets = set()
        self.repeats_left = 0
        self.last_offsets = {}
        self.stores = set()
        self.paused_loads = defaultdict(set)
        self.pending_writers = set()
        self.watching = set()
        self.reads = {}
        self.writes = {}
        self.planned_env = set()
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
            self.read_events = events.INSTRUCTION | events.LINE | events.PY_RETURN | events.PY_START
            self.callbacks = {
                events.PY_START: self._start, events.PY_RETURN: self._return,
                events.C_RETURN: self._memory, events.INSTRUCTION: self._instruction,
                events.LINE: self._line,
            }
            if sys.version_info < (3, 15):
                self.confirm_events = events.INSTRUCTION | events.PY_RETURN | events.PY_YIELD
                self.branch_events = 0
                if hasattr(events, "BRANCH_LEFT"):
                    edges = events.BRANCH_LEFT, events.BRANCH_RIGHT
                else:
                    edges = (events.BRANCH,)
                for event in edges:
                    self.branch_events |= event
                    self.callbacks[event] = self._branch
                self.read_events |= self.branch_events | events.JUMP | events.PY_YIELD
                self.callbacks[events.JUMP] = self._branch
                self.callbacks[events.PY_YIELD] = self._return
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
        self.skipped_edge = None
        self.line_plans.clear()
        self.line_tools.clear()
        self.pending_paths.clear()
        self.covered_calls.clear()
        self.running_codes = None
        self.direct_lines.clear()
        self.index = AccessIndex(self.codes)
        self.stores.clear()
        self.paused_loads.clear()
        self.pending_writers.clear()
        self.watching.clear()
        self.unread.clear()
        self.planned_changes = None
        self.planned_env.clear()
        self.planned_readers.clear()
        self.reader_names.clear()
        self.rearm.clear()
        self.repeat_counts.clear()
        self.repeat_writer = None
        self.repeat_offsets.clear()
        self.last_offsets.clear()

    def _index(self):
        self._clear_targets()
        self.revision = self.state.revision
        env = type(os.environ)
        self.get = env.__getitem__.__code__
        self._target(env.__setitem__.__code__, self.api.events.PY_RETURN)
        self._target(env.__delitem__.__code__, self.api.events.PY_RETURN)
        peers = self._other_tools()
        for func, takes_class in self.index.functions(self.state):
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
            if self.index.add(func, takes_class, self.state.module_classes) and key not in self.stores:
                self.stores.add(key)
                if not self._instructions(key, peers):
                    self.pending_writers.add(key)

    def _other_tools(self):
        return [i for i in range(6) if i != self.tool and self.api.get_tool(i) is not None]

    def capture_limits(self):
        """Check for late listeners only when a failure needs a report."""
        limits = set(self.state.limits)
        peers = self._other_tools() if self.tool is not None else ()
        if not peers:
            return limits
        events = self.api.events
        watched = self.watching | self.rearm | self.stores
        for tool in peers:
            shared = self.api.get_events(tool)
            for key in watched:
                mask = shared | self.api.get_local_events(tool, self.codes[key])
                if mask & events.INSTRUCTION:
                    limits.add("instruction events busy")
                if mask & events.LINE and not self.line_tools.get(key, 0) & (1 << tool):
                    limits.add("late line coverage may hide source locations")
        return limits

    def _already_running(self, key):
        """A function on the stack won't send another PY_START for this call."""
        if self.running_codes is None:
            self.running_codes = set()
            try:
                frame = sys._getframe(1)
                while frame:
                    self.running_codes.add(id(frame.f_code))
                    frame = frame.f_back
            except Exception:  # noqa: BLE001
                self.running_codes = self.codes.keys()
        return key in self.running_codes

    def _can_defer(self, key):
        """PY_START can repeat a coverage event for a body on the def line."""
        code = self.codes[key]
        if code.co_flags & _SUSPENDABLE:
            return False
        lines = code.co_lines()
        first = next(lines, None)
        return (first and first[1] == 2 and next(lines, first)[2] != code.co_firstlineno
                and not self._already_running(key))

    def _covered_events(self, key, entering):
        code = self.codes[key]
        events = self.api.events
        if not entering and key not in self.line_plans and self._can_defer(key):
            return events.PY_START
        plan = self.line_plans.get(key)
        if plan is None:
            plan = LinePlan(events, self.branch_events)
            self.operations[key] = self._operations(code, key, plan)
            if plan.mask == events.LINE:
                self.direct_lines.add(key)
                return events.INSTRUCTION | events.LINE
            self.line_plans[key] = plan
        return events.INSTRUCTION | plan.mask

    def _shared_events(self, key, peers, entering):
        """Choose local events without reactivating lines another tool has disabled."""
        events = self.api.events
        other = 0
        lines = 0
        for tool in peers:
            active = self.api.get_events(tool) | self.api.get_local_events(tool, self.codes[key])
            other |= active
            if active & (events.LINE | events.PY_START):
                lines |= 1 << tool
        if lines:
            self.line_tools[key] = lines
        if other & events.INSTRUCTION:
            self.state.limits.add("instruction events busy")
            return 0
        mask = events.INSTRUCTION
        if sys.version_info < (3, 15):
            if key in self.direct_lines:
                mask |= events.LINE
            elif other & events.LINE:
                mask = self._covered_events(key, entering)
            elif other & events.PY_START:
                return mask | events.LINE | events.PY_START
        if len(peers) > 1 and other & events.PY_START and other & events.LINE:
            mask |= events.PY_START
        return mask

    def _instructions(self, key, peers, entering=False):
        """Request PY_START only during setup so a second line tool cannot mask instructions."""
        events = self.api.events
        if self.line_tools:
            self.line_tools.pop(key, None)
        mask = self._shared_events(key, peers, entering) if peers else events.INSTRUCTION
        if not mask:
            return False
        code = self.codes[key]
        current = self.targets.get(key, 0)
        if current & events.INSTRUCTION:
            self.api.set_local_events(self.tool, code, current & ~events.INSTRUCTION)
            if current & self.read_events == mask:
                self.api.set_local_events(self.tool, code, current)
                return True
        mask |= current & ~self.read_events
        self._target(code, mask)
        if key not in self.targets:
            return False
        if mask & events.PY_START and mask & events.INSTRUCTION:
            self._target(code, mask & ~events.PY_START)
            if mask & events.LINE:
                self.direct_lines.add(key)
                if key in self.line_plans:
                    del self.line_plans[key]
                    self.operations.pop(key, None)
        return True

    def _unwatch(self, key):
        self._target(self.codes[key], self.targets[key] & ~self.read_events)
        self.watching.remove(key)

    def begin(self):
        self.phase = "setup"
        self.fixture = None
        self.reads = {}
        self.writes = {}
        if self.tool is None:
            return
        self.running_codes = None
        if self.state.revision != self.revision:
            self._index()
        self.thread = threading.get_ident()
        if self.covered_calls:
            self._reset_coverage()
        changed = self.state.changes
        if (not changed and self.planned_changes is not None
                and not self.planned_changes and not self.pending_writers):
            self.active = True
            return
        self.skipped_edge = None
        self.repeat_writer = None
        self.last_offsets.clear()
        # A read cannot connect two tests until a change has survived teardown.
        self._watch_readers(changed)
        self.active = True

    def _reset_coverage(self):
        """Forget interrupted paths and check for newly attached listeners on the next call."""
        self.pending_paths.clear()
        for key in self.covered_calls:
            current = self.targets.get(key, 0)
            if not current & self.read_events:
                continue
            code = self.codes[key]
            if not self._can_defer(key):
                self._retry(key, self.read_events)
            else:
                self._target(code, (current & ~self.read_events) | self.api.events.PY_START)
        self.covered_calls.clear()

    def _watch_readers(self, changed):
        if self.planned_changes == changed.keys():
            to_enable = self.rearm
        else:
            to_enable = self._select_readers(changed)
            to_enable.update(self.rearm & self.watching)
        self.pending_env = self.planned_env.copy()
        self.env_repeats = _ENV_REPEATS_BEFORE_DISABLE
        if bool(self.pending_env) != (id(self.get) in self.targets):
            self._target(self.get, self.api.events.PY_START if self.pending_env else 0)
        self.unread = self.planned_readers.copy()
        if to_enable or self.pending_writers:
            peers = self._other_tools()
            for key in self.pending_writers.copy():
                if self._instructions(key, peers):
                    self.pending_writers.remove(key)
            for key in to_enable:
                if self._instructions(key, peers):
                    self.watching.add(key)
                else:
                    if key in self.watching:
                        self._unwatch(key)
                    self.planned_changes = None
        if self.rearm:
            self.repeat_counts = dict.fromkeys(self.rearm, _REPEATS_BEFORE_DISABLE)
            self.rearm.clear()
        else:
            self.repeat_counts.clear()

    def _select_readers(self, changed):
        self.planned_env.clear()
        self.planned_readers.clear()
        self.reader_names.clear()
        watch = set()
        shared = {}
        for resource in changed:
            if resource[0] == "env":
                self.planned_env.add(resource[1])
            elif resource[0] in ("global", "class") or resource in _SYS_SETTINGS.values():
                readers = self.index.readers(*resource)
                name = resource[1].rpartition(".")[2]
                self.planned_readers.setdefault(name, {})[resource] = readers
                direct, attributes = readers
                if direct:
                    watch.update(direct)
                if attributes:
                    shared[id(attributes)] = attributes
                for key in self.paused_loads.pop(name, ()):
                    if key in self.stores:
                        self.pending_writers.add(key)
                    else:
                        self.rearm.add(key)
        for readers in shared.values():
            watch.update(readers)
        watch.difference_update(self.stores)
        for key in self.watching - watch:
            self._unwatch(key)
        self.planned_changes = set(changed)
        return watch - self.watching

    def _record(self, frame, key, read, line=None, name=None, filename=None):
        bindings = self.unread.get(name, ())
        if name is None:
            pending = key in self.state.changes and key not in self.reads and key not in self.writes
        else:
            pending = key in bindings
        if read and not pending:
            return
        if len(self.reads) + len(self.writes) >= _MAX_EVENTS:
            self.state.limits.add("event limit")
            return
        while frame:
            if filename and line:
                site = {"file": filename, "line": line}
            else:
                site = self.state.sources.location(frame, line)
            if site:
                info = {"phase": self.phase, "site": site}
                if self.fixture:
                    info["fixture"] = self.fixture
                target = self.reads if read else self.writes
                target[key] = info
                if bindings and pending:
                    if len(bindings) == 1:
                        del self.unread[name]
                        self.skipped_edge = None
                    else:
                        if bindings is self.planned_readers[name]:
                            bindings = bindings.copy()
                            self.unread[name] = bindings
                        del bindings[key]
                return
            frame = frame.f_back
            line = None

    def _environment(self, frame, code):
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

    def _start(self, code, offset):
        if not self.active:
            return
        try:
            if threading.get_ident() != self.thread:
                return
            if code is not self.get:
                self._instructions(id(code), self._other_tools(), entering=True)
            elif self.pending_env:
                self._environment(sys._getframe(1), code)
            else:
                self.env_repeats -= 1
                if not self.env_repeats:
                    self._target(code, 0)
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    @_event
    def _return(self, frame, code, offset, args):
        key = id(code)
        if key in self.line_plans:
            self.covered_calls.add(key)
            if self.unread:
                self._instruction(code, offset, frame)
            return self.api.DISABLE
        return self._environment(frame, code)

    @_event
    def _memory(self, frame, code, offset, args):
        func, _ = args
        if func is tracemalloc.start or func is tracemalloc.stop:
            self._record(frame, _MEMORY, False)
        elif func is tracemalloc.is_tracing:
            self._record(frame, _MEMORY, True)

    def _attribute_resource(self, frame, receiver, name, read):
        source, variable = receiver
        owner = frame.f_locals.get(variable) if source == "local" else dict.get(frame.f_globals, variable)
        if type(owner) is type:
            return self._class_resource(owner, name, read)
        if type(owner) is not ModuleType or source != "global":
            return None
        if read is None and not _has_binding(vars(owner), name):
            return None
        if owner is sys:
            return _SYS_SETTINGS.get(name)
        module = vars(owner).get("__name__")
        if type(module) is str and sys.modules.get(module) is owner:
            registered = self.state.namespaces.get(module)
            if registered is not None and registered() is owner:
                return ("global", module + "." + name)
        return None

    def _class_resource(self, cls, name, read):
        if read:
            for base in cls.__mro__:
                if name in vars(base):
                    cls = base
                    break
            else:
                return None
        elif read is None and not _has_binding(vars(cls), name):
            return None
        prefix = self.index.class_names.get(id(cls))
        if prefix is not None and self.state.namespaces[prefix]() is cls:
            return ("class", prefix + "." + name)
        return None

    def _reader_needed(self, key, frame):
        if not self.unread:
            return False
        names = self.reader_names.get(key)
        if names is None:
            names = self.codes[key].co_names
            if len(names) > len(self.planned_readers):
                names = tuple(n for n in names if n in self.planned_readers)
            self.reader_names[key] = names
        for name in names:
            bindings = self.unread.get(name)
            if not bindings:
                continue
            for direct, attributes in bindings.values():
                if key in attributes or key in direct:
                    return True
            if frame is None:
                frame = sys._getframe(2)
            module = dict.get(frame.f_globals, "__name__")
            if type(module) is str and ("global", module + "." + name) in bindings:
                return True
        return False

    def _operations(self, code, key, plan=None):
        filename = self.state.sources.relative(code.co_filename)
        return operations(code, self.index.receivers.get(key), filename, plan)

    def _prior_pending(self, prior):
        return any(name in self.unread for name, _ in prior)

    def _instruction(self, code, offset, frame=None):
        if not self.active:
            return
        try:
            if threading.get_ident() != self.thread:
                return
            if code is self.repeat_writer and offset in self.repeat_offsets:
                if self.repeats_left:
                    self.repeats_left -= 1
                    return
                self.pending_writers.add(id(code))
                return self.api.DISABLE
            key = id(code)
            events = self.operations.get(key)
            if events is None:
                events = self._operations(code, key)
                self.operations[key] = events
            if self.line_plans:
                plan = self.line_plans.get(key)
                if plan:
                    if key in self.pending_paths:
                        self._confirm(frame or sys._getframe(1), key, offset)
                    path = plan.fallthrough.get(offset)
                    if path:
                        self._arm(code, frame or sys._getframe(1), path)
            event = events.get(offset)
            if not event:
                return self.api.DISABLE
            read, name, receiver, prior, filename, line_offset = event
            if read and key in self.watching:
                if self.unread and offset > self.last_offsets.get(key, -1):
                    self.last_offsets[key] = offset
                elif not self._reader_needed(key, frame):
                    self._unwatch(key)
                    self.rearm.add(key)
                    return
                elif name not in self.unread and (prior is None or not self._prior_pending(prior)):
                    repeats = self.repeat_counts.get(key, 0)
                    if repeats < _REPEATS_BEFORE_DISABLE:
                        self.repeat_counts[key] = repeats + 1
                        return
                    self.rearm.add(key)
                    return self.api.DISABLE
            if read and prior is None and name not in self.unread:
                # A writer can still change the next test, even after every read is known.
                if name in self.planned_readers:
                    if code is self.repeat_writer:
                        self.repeat_offsets.add(offset)
                    elif key in self.stores and key not in self.line_plans:
                        self.repeat_writer = code
                        self.repeat_offsets = {offset}
                        self.repeats_left = _WRITER_REPEATS_BEFORE_DISABLE
                    return
                self.paused_loads[name].add(key)
                return self.api.DISABLE
            line = None if line_offset is None else code.co_firstlineno + line_offset
            self._access(frame or sys._getframe(1), read, name, receiver, prior, filename, line)
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _access(self, frame, read, name, receiver, prior, filename=None, line=None):
        if receiver is None or prior is not None:
            module = frame.f_globals.get("__name__")
            owner = sys.modules.get(module) if type(module) is str else None
            if type(owner) is ModuleType and vars(owner) is frame.f_globals:
                if prior is not None:
                    for binding, previous in prior:
                        if binding in self.unread:
                            key = ("global", module + "." + binding)
                            self._record(frame, key, True, previous, binding, filename)
                if receiver is None and name is not None:
                    if read is None and not _has_binding(frame.f_globals, name):
                        return
                    self._record(frame, ("global", module + "." + name), read, line, name, filename)
        if receiver is not None and (not read or name in self.unread):
            resource = self._attribute_resource(frame, receiver, name, read)
            if resource is not None:
                self._record(frame, resource, read, line, name, filename)

    def _branch(self, code, offset, destination):
        if not self.active:
            return
        try:
            skip = self.skipped_edge
            if skip and skip[0] is code and skip[1] == offset and skip[2] == destination and not self.pending_paths:
                return
            if threading.get_ident() != self.thread:
                return
            key = id(code)
            plan = self.line_plans[key]
            path = plan.destinations.get(destination)
            if key in self.pending_paths:
                self._confirm(sys._getframe(1), key, offset)
            if path:
                self._arm(code, sys._getframe(1), path)
            elif offset in plan.paired_branches:
                if self._path_needed(plan.paired_branches[offset]):
                    self.skipped_edge = code, offset, destination
                    return
                self.covered_calls.add(key)
            return self.api.DISABLE
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _path_needed(self, path):
        if self.unread:
            start, _, reads = path
            for op in reads:
                if op.offset >= start and op.argval in self.unread:
                    return True
        return False

    def _arm(self, code, frame, path):
        """Restore the next instruction or exit as a witness without retaining the caller."""
        key = id(code)
        self.covered_calls.add(key)
        if not self._path_needed(path):
            return
        self.pending_paths[key] = id(frame), path
        self._retry(key, self.confirm_events)

    def _retry(self, key, mask):
        current = self.targets.get(key, 0)
        if current & mask:
            code = self.codes[key]
            self.api.set_local_events(self.tool, code, current & ~mask)
            self.api.set_local_events(self.tool, code, current)

    def _confirm(self, frame, key, offset):
        """Credit only loads the same frame has passed. A line callback can raise before a load."""
        owner, (start, end, reads) = self.pending_paths[key]
        if owner != id(frame) or not start <= offset <= end:
            del self.pending_paths[key]
            self._retry(key, self.read_events)
            return
        if offset >= reads[-1].offset:
            del self.pending_paths[key]
        for op in reads:
            if op.offset >= offset:
                break
            if op.offset >= start and op.argval in self.unread:
                self._access(frame, True, None, None, ((op.argval, op.positions.lineno),))

    @_event
    def _line(self, frame, code, line, unused):
        """Keep LINE active through the real instruction, even if another tool disables its callback."""
        key = id(code)
        if key not in self.operations:
            self.operations[key] = self._operations(code, key)
        event = self.operations[key].get(frame.f_lasti)
        if event:
            read, name = event[:2]
            if not read or name in self.unread:
                return
            self.covered_calls.add(key)
        return self.api.DISABLE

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
