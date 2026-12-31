"""Observe environment, module, class and tracemalloc changes with local events."""

import os
import sys
import threading
import tracemalloc
from collections import defaultdict, namedtuple
from types import FunctionType, MethodType, ModuleType

from .cleanup import SUSPENDABLE, CleanupCalls
from .index import AccessIndex
from .instructions import operations, straight_events

_START_END = 4 if sys.version_info >= (3, 15) else 2
_MEMORY = ("process", "tracemalloc")
_SYS_SETTINGS = {name: ("process", "sys." + name) for name in ("path", "platform")}
_LAST_RECEIVER_LOAD = object()
_MAX_EVENTS = 256
_MAX_CODES = 4096
_REPEATS_BEFORE_DISABLE = 2
_ENV_REPEATS_BEFORE_DISABLE = 8
_Linear = namedtuple("_Linear", "mask exits")


def _has_binding(space, name):
    """Check a delete target before execution without invoking user-defined key equality."""
    return any(type(key) is str and key == name for key in space)


def _owner(frame, receiver):
    source, variable = receiver
    return frame.f_locals.get(variable) if source == "local" else dict.get(frame.f_globals, variable)


class Monitor:
    def __init__(self, state):
        self.state = state
        self.api = getattr(sys, "monitoring", None)
        self.tool = None
        self.active = False
        self.hidden_receiver = False
        self.phase = "setup"
        self.fixture = None
        self.codes = {}
        self.targets = {}
        self.callbacks = {}
        self.operations = {}
        self.memory = set()
        self.line_plans = {}
        self.line_tools = {}
        self.covered_calls = set()
        self.implicit = set()
        self.pending_calls = {}
        self.cleanup = None
        self.skipped_edge = None
        self.skipped_source = self.skipped_target = None
        self.skipped_others = {}
        self.running_codes = None
        self.index = AccessIndex(self.codes)
        self.unread = {}
        self.planned_changes = None
        self.planned_readers = {}
        self.direct_globals = {}
        self.reader_names = {}
        self.single_reads = set()
        self.rearm = set()
        self.linear = {}
        self.repeat_counts = {}
        self.last_offsets = {}
        self.stores = set()
        self.paused_loads = defaultdict(set)
        self.pending_writers = set()
        self.watching = set()
        self.reads = {}
        self.writes = {}
        self.planned_env = {}
        self.pending_env = {}
        self.last_env = None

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
            self.cleanup = CleanupCalls(self)
            self.peer_slots = tuple(i for i in range(6) if i != tool)
            events = self.api.events
            self.linear_events = events.INSTRUCTION | events.PY_RETURN
            self.line_events = events.LINE | events.PY_START
            self.callbacks = {
                events.PY_START: self._start,
                events.PY_RESUME: self._start,
                events.PY_RETURN: self._return,
                events.PY_YIELD: self._return,
                events.CALL: self._segment_call,
                events.C_RETURN: self._c_return,
                events.C_RAISE: self._c_raise,
                events.LINE: self._wake,
                events.INSTRUCTION: self._instruction,
                events.JUMP: self._branch,
            }
            if sys.version_info >= (3, 15):
                self.callbacks[events.EXCEPTION_HANDLED] = self._handled
                self.callbacks[events.PY_UNWIND] = self._unwind
            self.branch_events = 0
            if hasattr(events, "BRANCH_LEFT"):
                edges = events.BRANCH_LEFT, events.BRANCH_RIGHT
            else:
                edges = (events.BRANCH,)
            for event in edges:
                self.branch_events |= event
                self.callbacks[event] = self._branch
            for event, callback in self.callbacks.items():
                self.api.register_callback(tool, event, callback)
            self._index()
        except (AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError):
            self.state.limits.add("local monitoring unavailable")
            self.close()

    def _target(self, code, mask):
        key = id(code)
        if key in self.memory:
            mask |= self.api.events.CALL
        if mask and len(self.targets) >= _MAX_CODES and key not in self.targets:
            self.state.limits.add("code limit")
            return
        extra = self.pending_calls[key].events if key in self.pending_calls else 0
        self.api.set_local_events(self.tool, code, mask | extra)
        if mask:
            self.targets[key] = mask
            self.codes[key] = code
        else:
            self.targets.pop(key, None)

    def _retarget(self, key, code, mask):
        if self.pending_calls and key in self.pending_calls:
            self.api.set_local_events(self.tool, code, mask | self.pending_calls[key].events)
        else:
            self.api.set_local_events(self.tool, code, mask)
        self.targets[key] = mask

    def _clear_targets(self):
        self.cleanup.release()
        for key in self.targets:
            self.api.set_local_events(self.tool, self.codes[key], 0)
        self.targets.clear()
        self.codes = {}
        self.operations = {}
        self.memory.clear()
        self.line_plans = {}
        self.line_tools.clear()
        self.covered_calls.clear()
        self.implicit.clear()
        self.skipped_edge = None
        self.skipped_others.clear()
        self.running_codes = None
        self.index = AccessIndex(self.codes)
        self.stores.clear()
        self.paused_loads.clear()
        self.pending_writers.clear()
        self.watching.clear()
        self.unread.clear()
        self.planned_changes = None
        self.planned_env.clear()
        self.pending_env.clear()
        self.last_env = None
        self.planned_readers.clear()
        self.reader_names.clear()
        self.direct_globals.clear()
        self.linear = {}
        self.single_reads.clear()
        self.rearm.clear()
        self.repeat_counts.clear()
        self.last_offsets.clear()

    def _index(self):
        previous = self.codes
        operations = self.operations
        plans = self.line_plans
        linear = self.linear
        receivers = self.index.receivers
        self._clear_targets()
        self.revision = self.state.revision
        env = type(os.environ)
        self.get = env.__getitem__.__code__
        self.get_id = id(self.get)
        self._target(env.__setitem__.__code__, self.api.events.PY_RETURN)
        self._target(env.__delitem__.__code__, self.api.events.PY_RETURN)
        peers = self._other_tools()
        spaces = {}
        for func, takes_class in self.index.functions(self.state):
            code = func.__code__
            key = id(code)
            if key not in self.codes:
                if not self.state.sources.relative(code.co_filename):
                    continue
                if len(self.codes) >= _MAX_CODES:
                    self.state.limits.add("code limit")
                    break
                self.codes[key] = code
                if "tracemalloc" in code.co_names or "_tracemalloc" in code.co_names:
                    self.memory.add(key)
                    self._target(code, self.api.events.CALL)
            if self.index.add(func, takes_class, self.state.module_classes, spaces):
                self.stores.add(key)

        # A classmethod and a staticmethod can share code but load different receivers.
        for key, spec in linear.items():
            if (key not in self.stores and self.codes.get(key) is previous[key]
                    and self.index.receivers.get(key) is receivers.get(key)):
                self.linear[key] = spec
        for key, actions in operations.items():
            if self.codes.get(key) is previous[key] and self.index.receivers.get(key) is receivers.get(key):
                self.operations[key] = actions
                if key in plans and key not in self.index.split:
                    plan = plans[key]
                    plan.reset()
                    self.line_plans[key] = plan
        if self.index.split:
            self._reserve_lines(peers)
        for key in self.stores:
            if not self._instructions(key, peers):
                self.pending_writers.add(key)

    def _reserve_lines(self, peers):
        for key in self.index.split:
            self._reserve_line(key, peers)

    def _reserve_line(self, key, peers):
        """Joining a lone LINE tool can restart its disabled callbacks on CPython 3.12–3.14."""
        line = self.api.events.LINE
        mask = self.targets.get(key, 0)
        if mask & line:
            return
        plan = self.line_plans.get(key)
        if plan is not None and not plan.needs_line_guard():
            return
        code = self.codes[key]
        listeners = sum(
            1 for tool in peers
            if (self.api.get_events(tool) | self.api.get_local_events(tool, code)) & line
        )
        if listeners == 1:
            if plan is not None:
                plan.mask &= ~line
            return
        if plan is not None:
            plan.mask |= line
        self._target(code, mask | line)

    def _other_tools(self):
        api = self.api
        return [i for i in self.peer_slots if api.get_tool(i) is not None]

    def capture_limits(self):
        """Check for late listeners only when a failure needs a report."""
        limits = set(self.state.limits)
        if self.hidden_receiver:
            limits.add("attribute receiver not confirmed")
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
        if code.co_flags & SUSPENDABLE:
            return False
        lines = code.co_lines()
        first = next(lines, None)
        return (first and first[1] == _START_END and next(lines, first)[2] != code.co_firstlineno
                and not self._already_running(key))

    def _direct_returns(self, exits, lines, other):
        if not exits:
            return not lines
        # Sharing a return event early can suppress a peer's later line callbacks.
        events = self.api.events
        return len(exits) == 1 or not other & (events.PY_RETURN | events.PY_START)

    def _tracking_events(self, key, peers, entering):
        events = self.api.events
        other, lines, _ = self._peer_masks(key, peers) if peers else (0, 0, False)
        if other & events.INSTRUCTION:
            self.state.limits.add("instruction events busy")
            return 0
        if lines:
            self.line_tools[key] = lines
        else:
            self.line_tools.pop(key, None)
        plan = self.line_plans.get(key)
        if plan is None:
            code = self.codes[key]
            if key in self.linear:
                mask, exits = self.linear[key]
                if self._direct_returns(exits, lines, other):
                    return mask
            if not lines and key not in self.stores:
                mask = straight_events(code, events)
                if mask:
                    self.linear[key] = _Linear(mask, None)
                    return mask
            if not entering and self._can_defer(key):
                self.linear.pop(key, None)
                return events.PY_START | (self.targets.get(key, 0) & events.LINE)
            self.operations[key], plan = self._operations(code, key, (events, self.branch_events))
            if (plan.exits and key not in self.stores
                    and self._direct_returns(plan.exits, lines, other)):
                self.linear[key] = _Linear(self.linear_events, plan.exits)
                return self.linear_events
            plan.plain_writer = key in self.stores and not plan.loads and not plan.handlers
            if plan.split and self.targets.get(key, 0) & events.LINE and plan.needs_line_guard():
                plan.mask |= events.LINE
            plan.guard_returns(events, entering)
            self.line_plans[key] = plan
            self.linear.pop(key, None)
        if plan.abrupt and other & plan.mask:
            plan.shared = True
        return plan.mask

    def _peer_masks(self, key, peers=None, helper=None):
        other = lines = 0
        later = False
        api = self.api
        for tool in self.peer_slots if peers is None else peers:
            if peers is None and api.get_tool(tool) is None:
                continue
            active = api.get_events(tool) | api.get_local_events(tool, self.codes[key])
            other |= active
            if active & self.line_events:
                lines |= 1 << tool
            if helper is not None and tool < self.tool and api.get_local_events(tool, helper) & api.events.CALL:
                later = True
        return other, lines, later

    def _instructions(self, key, peers, entering=False):
        """Re-enable only our own local callbacks. Other tools may have disabled individual sites."""
        events = self.api.events
        mask = self._tracking_events(key, peers, entering)
        if not mask:
            return False
        code = self.codes[key]
        current = self.targets.get(key, 0)
        if current == mask and key in self.single_reads and key not in self.rearm:
            return True
        if (mask & current & events.LINE and mask & events.INSTRUCTION
                and not current & events.INSTRUCTION):
            self._retry(key, events.LINE)
        if current & events.INSTRUCTION:
            extra = self.pending_calls[key].events if key in self.pending_calls else 0
            reset = events.INSTRUCTION
            # A hot reader can silence its own return or branch as well as the load.
            if key in self.rearm:
                reset |= events.PY_RETURN if key in self.linear else self.branch_events | events.JUMP
            self.api.set_local_events(self.tool, code, (current & ~reset) | extra)
            if current == mask:
                self.api.set_local_events(self.tool, code, current | extra)
                return True
        self._target(code, mask)
        return key in self.targets

    def _unwatch(self, key, rearm=False):
        code = self.codes[key]
        # Rejoining a lone line collector can hide the next multiline receiver load.
        if key in self.index.split and self.targets.get(key, 0) & self.api.events.LINE:
            self._target(code, self.api.events.LINE)
        elif key in self.memory or key in self.pending_calls:
            self._target(code, 0)
        else:
            self.api.set_local_events(self.tool, code, 0)
            del self.targets[key]
        self.implicit.discard(key)
        if self.cleanup.waiting:
            self.cleanup.waiting.pop(key, None)
        self.watching.remove(key)
        if rearm:
            self.rearm.add(key)

    def begin(self):
        self.phase = "setup"
        self.fixture = None
        self.reads = {}
        self.writes = {}
        self.hidden_receiver = False
        if self.tool is None:
            return
        self.running_codes = None
        if self.pending_calls or self.cleanup.waiting:
            self.cleanup.release()
        if self.state.revision != self.revision:
            self._index()
        elif self.index.split:
            self._reserve_lines(self._other_tools())
        self.thread = threading.get_ident()
        if self.covered_calls:
            self._reset_coverage()
        changed = self.state.changes
        if (not changed and self.planned_changes is not None
                and not self.planned_changes and not self.pending_writers):
            self.active = True
            return
        self.skipped_edge = None
        self.last_offsets.clear()
        # A read cannot connect two tests until a change has survived teardown.
        self._watch_readers(changed)
        self.active = True

    def _reset_coverage(self):
        for key in self.covered_calls:
            plan = self.line_plans[key]
            plan.frame = plan.parents = None
            if plan.protected_frame is not None:
                plan.protected_frame = None
                if key in self.targets:
                    self._retarget(key, self.codes[key], plan.mask)
        self.covered_calls.clear()
        self.implicit.clear()

    def _watch_readers(self, changed):
        if self.planned_changes == changed.keys():
            to_enable = self.rearm
        else:
            to_enable = self._select_readers(changed)
            to_enable.update(self.rearm & self.watching)
        self.last_env = None
        self.pending_env = self.planned_env.copy()
        if self.pending_env:
            self.env_repeats = _ENV_REPEATS_BEFORE_DISABLE
            if self.get_id not in self.targets:
                self._target(self.get, self.api.events.PY_START)
        elif self.get_id in self.targets:
            self._target(self.get, 0)
        self.unread = self.planned_readers.copy()
        if to_enable or self.pending_writers or self.single_reads:
            peers = self._other_tools()
            if self.single_reads and (peers or self.line_tools):
                to_enable = to_enable | (self.single_reads & self.watching)
            for key in self.pending_writers.copy():
                if self._instructions(key, peers):
                    self.pending_writers.remove(key)
            for key in to_enable:
                if (not peers and key not in self.targets and key in self.linear
                        and key not in self.line_tools and len(self.targets) < _MAX_CODES):
                    mask = self.linear[key].mask
                    self.api.set_local_events(self.tool, self.codes[key], mask)
                    self.targets[key] = mask
                elif not self._instructions(key, peers):
                    if key in self.watching:
                        self._unwatch(key)
                    self.planned_changes = None
                    continue
                self.watching.add(key)
        self.single_reads.clear()
        if self.rearm:
            self.repeat_counts = dict.fromkeys(self.rearm, _REPEATS_BEFORE_DISABLE)
            self.rearm.clear()
        else:
            self.repeat_counts.clear()

    def _select_readers(self, changed):
        self.planned_env.clear()
        self.planned_readers.clear()
        self.reader_names.clear()
        self.direct_globals.clear()
        watch = set()
        shared = {}
        for resource in changed:
            if resource[0] == "env":
                self.planned_env[resource[1]] = resource
            elif resource[0] in ("global", "class") or resource in _SYS_SETTINGS.values():
                readers = self.index.readers(*resource)
                module, _, name = resource[1].rpartition(".")
                self.planned_readers.setdefault(name, {})[resource] = readers
                direct, attributes = readers
                if direct:
                    watch.update(direct)
                if direct and len(self.planned_readers[name]) == 1:
                    self.direct_globals[name] = module, resource
                else:
                    self.direct_globals.pop(name, None)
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

    def _record(self, frame, key, read, line=None, filename=None):
        if len(self.reads) + len(self.writes) >= _MAX_EVENTS:
            self.state.limits.add("event limit")
            return False
        if filename and line:
            site = {"file": filename, "line": line}
        else:
            while frame:
                site = self.state.sources.location(frame, line)
                if site:
                    break
                frame = frame.f_back
                line = None
            else:
                return False
        info = {"phase": self.phase, "site": site}
        if self.fixture:
            info["fixture"] = self.fixture
        target = self.reads if read else self.writes
        target[key] = info
        return True

    def _environment(self, frame, code):
        args = frame.f_locals
        try:
            name = args["key"]
            if code is self.get and name is self.last_env:
                return
            if args["self"] is not os.environ:
                return
        except KeyError:
            return
        if type(name) is bytes:
            name = os.fsdecode(name)
        if type(name) is not str:
            return
        if os.name == "nt" and name not in self.planned_env:
            name = name.upper()
        read = code is self.get
        if read:
            key = self.pending_env.get(name)
            if key is None:
                return
        else:
            if name == "PYTEST_CURRENT_TEST" or (self.state.env_names and name not in self.state.env_names):
                return
            key = ("env", name)
        if self._record(frame.f_back, key, read) and self.pending_env.pop(name, None) is not None:
            self.last_env = name

    def _start(self, code, offset):
        if not self.active:
            return
        try:
            if threading.get_ident() != self.thread:
                return
            if code is self.get:
                if self.pending_env:
                    self._environment(sys._getframe(1), code)
                else:
                    self.env_repeats -= 1
                    if not self.env_repeats:
                        self._target(code, 0)
                return
            key = id(code)
            if key in self.linear:
                if self.unread:
                    self._restore_loads(key, entering=True)
                return
            if (not self.targets[key] & self.api.events.INSTRUCTION
                    and not self._instructions(key, self._other_tools(), entering=True)):
                return
            plan = self.line_plans.get(key)
            if plan:
                if plan.frame is not None or plan.parents:
                    self._switch(plan, sys._getframe(1))
                window = plan.first if not offset else plan.window(offset + 2)
                interrupted = plan.abrupt and key in self.cleanup.waiting
                if interrupted:
                    self.cleanup.restore(key)
                if plan.abrupt and not plan.shared:
                    self.cleanup.refresh(key, retry_loads=interrupted)
                elif plan.uncertain and plan.mask & self.api.events.PY_RESUME:
                    if window or plan.indirect_resume:
                        self._restore_loads(key)
                elif sys.version_info < (3, 15) and plan.handlers and not plan.shared:
                    self._restore_loads(key, entering=True)
                if window and (window.only_read is None or window.only_read in self.unread):
                    self._begin_segment(plan, sys._getframe(1), offset, window)
                    self.covered_calls.add(key)
                else:
                    plan.frame = None
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _restore_loads(self, key, entering=False):
        """A new line listener can disable our instructions before the first attribute load."""
        peers = self._other_tools()
        if entering and not peers:
            return
        events = self.api.events
        other, _, _ = self._peer_masks(key, peers)
        if not other & events.INSTRUCTION and (not entering or other & events.LINE):
            self._retry(key, events.INSTRUCTION)

    def _return(self, code, offset, value):
        if not self.active:
            return
        try:
            if threading.get_ident() != self.thread:
                return
            key = id(code)
            if (self.pending_calls and key in self.pending_calls
                    and not self.cleanup.returned(key, sys._getframe(1))):
                return
            if key in self.linear:
                exits = self.linear[key].exits
                if exits:
                    event = exits.get(offset)
                    if event:
                        if event[1] in self.unread:
                            self._access(sys._getframe(1), *event)
                            if len(exits) == 1:
                                self.single_reads.add(key)
                            return
                        if not self.unread or self.unread.keys().isdisjoint(code.co_names):
                            if len(exits) == 1 and key not in self.rearm and key not in self.single_reads:
                                self.single_reads.add(key)
                            else:
                                self._unwatch(key, rearm=True)
                            return
                        self.rearm.add(key)
                    return None if key in self.pending_calls else self.api.DISABLE
                names = code.co_names
                if self.unread and (names[0] in self.unread if len(names) == 1
                                    else not self.unread.keys().isdisjoint(names)):
                    self._linear_return(sys._getframe(1), code, key)
                elif key in self.repeat_counts:
                    self._unwatch(key, rearm=True)
                else:
                    self.repeat_counts[key] = 1
                return
            plan = self.line_plans.get(key)
            if plan and plan.abrupt and key in self.cleanup.waiting:
                self.cleanup.restore(key)
            if plan and plan.frame is None and not plan.parents and (plan.entry or not plan.first):
                if plan.return_sites:
                    self._retarget(key, code, self.targets[key] & ~plan.witness)
                elif plan.late_exceptions and plan.protected_frame == id(sys._getframe(1)):
                    self._leave_handler(plan, key, code, sys._getframe(1))
                return
            if plan:
                if plan.parents or not plan.frame or plan.cursor < len(plan.offsets):
                    self._through(plan, sys._getframe(1), offset)
                if plan.implicit and not plan.parents:
                    self.implicit.discard(key)
                plan.frame = None
                if plan.late_exceptions and plan.protected_frame == id(sys._getframe(1)):
                    self._leave_handler(plan, key, code, sys._getframe(1))
            else:
                self._environment(sys._getframe(1), code)
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _linear_return(self, frame, code, key):
        events = self.operations.get(key)
        if events is None:
            events = self._operations(code, key)
            self.operations[key] = events
        observed = self.last_offsets.pop(key, None) == id(frame)
        for event in events.values():
            name, receiver = event[1], event[2]
            if name not in self.unread:
                continue
            if receiver is None:
                self._access(frame, *event)
            elif not observed:
                self.hidden_receiver = True
        if not observed:
            self._restore_loads(key)

    def _through_parent(self, plan, frame):
        """A global store may release the previous value and run a finalizer before the next instruction."""
        offset = frame.f_lasti
        action = plan.actions.get(offset)
        if (action and not action[0] and action[2] is None
                and all(type(name) is str for name in dict.keys(frame.f_globals))):
            offset += 1
        self._through(plan, frame, offset)

    def _switch(self, plan, frame):
        """Save only cursor information for active calls of this same function."""
        current = id(frame)
        if plan.frame == current:
            return
        prior = plan.parents or {}
        parents = {}
        caller = frame.f_back
        while caller:
            if caller.f_code is frame.f_code:
                identity = id(caller)
                if identity == plan.frame:
                    self._through_parent(plan, caller)
                    parents[identity] = plan.cursor, plan.start, plan.limit, plan.owners
                elif identity in prior:
                    parents[identity] = prior[identity]
            caller = caller.f_back
        plan.parents = parents or None
        if current in prior:
            self.skipped_edge = None
            plan.cursor, plan.start, plan.limit, plan.owners = prior[current]
            plan.frame = current
        else:
            plan.frame = None

    def _begin_segment(self, plan, frame, start, window):
        self.skipped_edge = None
        plan.frame = id(frame)
        plan.start = start
        plan.cursor, plan.limit, _ = window
        if plan.implicit:
            self.implicit.add(id(frame.f_code))
        if plan.loads:
            plan.owners = {r: id(_owner(frame, r)) for r, _ in plan.loads.values()}

    def _through(self, plan, frame, offset):
        """Confirm skipped instructions up to this transfer, never past the current path."""
        if plan.frame != id(frame):
            if plan.frame is not None or plan.parents:
                self._switch(plan, frame)
                if plan.frame is not None:
                    return self._through(plan, frame, offset)
            if plan.entry or not plan.first or offset > plan.first.limit:
                return
            self._begin_segment(plan, frame, 0, plan.first)
            if plan.owners and next(iter(plan.loads)) < offset:
                plan.owners.clear()
                self._restore_loads(id(frame.f_code))
            self.covered_calls.add(id(frame.f_code))
        if plan.handlers:
            for target in reversed(plan.handlers):
                if plan.start < target <= offset:
                    window = plan.window(target)
                    if not window:
                        return
                    plan.start = target
                    plan.cursor, plan.limit, _ = window
                    break
        if offset > plan.limit:
            return
        while plan.cursor < len(plan.offsets) and plan.offsets[plan.cursor] < offset:
            at = plan.offsets[plan.cursor]
            plan.cursor += 1
            read, name, receiver, filename, line = plan.actions[at]
            if read and name not in self.unread:
                continue
            if receiver is None and not read and plan.owners:
                plan.owners.pop(("global", name), None)
            if plan.uncertain and at in plan.uncertain and plan.owners.get(_LAST_RECEIVER_LOAD) != plan.uncertain[at]:
                self.hidden_receiver = True
                self._restore_loads(id(frame.f_code))
                continue
            if receiver is None or plan.owners.get(receiver) == id(_owner(frame, receiver)):
                self._access(frame, bool(read), name, receiver, filename, line)
            elif receiver not in plan.owners:
                self.hidden_receiver = True

    def _handled(self, code, offset, error):
        if not self.active or threading.get_ident() != self.thread:
            return
        try:
            key = id(code)
            plan = self.line_plans[key]
            frame = sys._getframe(1)
            self._through(plan, frame, frame.f_lasti)
            if not plan.abrupt:
                plan.frame = None
                window = plan.window(offset)
                if window:
                    self._begin_segment(plan, frame, offset, window)
                    self.covered_calls.add(key)
            self._restore_loads(key)
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _wake(self, code, line):
        if not self.active or threading.get_ident() != self.thread:
            return
        try:
            key = id(code)
            if key not in self.cleanup.waiting:
                plan = self.line_plans.get(key)
                if plan is None or not plan.loads or not self.targets[key] & self.api.events.INSTRUCTION:
                    return self.api.DISABLE
                offset = sys._getframe(1).f_lasti
                if offset not in plan.loads:
                    return self.api.DISABLE
                return
            parent = self.cleanup.restore(key)
            if parent is not None:
                self.cleanup.release(parent)
            else:
                self.cleanup.refresh(key, waking=True)
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _unwind(self, code, offset, error):
        if not self.active or threading.get_ident() != self.thread:
            return
        try:
            key = id(code)
            frame = sys._getframe(1)
            if key in self.pending_calls:
                self.cleanup.returned(key, frame)
            if self.targets.get(key, 0) & self.api.events.PY_UNWIND:
                plan = self.line_plans[key]
                if plan.abrupt and key in self.cleanup.waiting:
                    self.cleanup.restore(key)
                self._through(plan, frame, frame.f_lasti)
                if plan.uncertain:
                    self._restore_loads(key)
                if plan.implicit and not plan.parents:
                    self.implicit.discard(key)
                plan.frame = None
                if plan.late_exceptions and plan.protected_frame == id(frame):
                    self._leave_handler(plan, key, code, frame)
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _leave_handler(self, plan, key, code, frame):
        plan.protected_frame = None
        if not plan.parents and key in self.watching and not self._reader_needed(key, frame):
            self._unwatch(key, rearm=True)
        else:
            events = self.api.events
            mask = self.targets[key] & ~(events.EXCEPTION_HANDLED | events.PY_UNWIND | events.PY_RETURN)
            self._retarget(key, code, mask | (plan.mask & events.PY_RETURN))

    def _segment_call(self, code, offset, func, first):
        if not self.active:
            return
        try:
            if threading.get_ident() != self.thread:
                return
            key = id(code)
            plan = self.line_plans.get(key)
            if not plan and type(func) is not FunctionType and type(func) is not MethodType:
                return
            if (plan and plan.split and plan.shared and not plan.mask & self.api.events.LINE
                    and key in self.index.split):
                self._reserve_line(key, self._other_tools())
            guard = plan and plan.abrupt and not plan.shared
            call = self.pending_calls.get(key)
            if call and not guard:
                if call.depth:
                    helper = self.cleanup.code_to_watch(code, func, first)
                    if helper is not None:
                        self.cleanup.watch(sys._getframe(1), helper, call)
                elif key not in self.targets and (type(func) is FunctionType or type(func) is MethodType):
                    self.cleanup.resume_after_call(key, call)
                if not self.targets.get(key, 0) & self.api.events.CALL:
                    return
            if plan is None:
                return
            if not guard and not call and offset not in plan.calls and key not in self.memory:
                return self.api.DISABLE
            missed = False
            if plan.frame is not None or plan.parents or (not plan.entry and plan.first):
                frame = sys._getframe(1)
                missed = (plan.handlers and plan.frame == id(frame) and
                          plan.cursor < len(plan.offsets) and plan.offsets[plan.cursor] < offset <= plan.limit)
                self._through(plan, frame, offset)
            if guard:
                helper = self.cleanup.code_to_watch(code, func, first)
                if helper is not None:
                    self.cleanup.watch(sys._getframe(1), helper)
            if missed:
                other, _, _ = self._peer_masks(key)
                if not other & self.api.events.INSTRUCTION:
                    self._retry(key, self.api.events.INSTRUCTION)
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _c_raise(self, code, offset, func, first):
        if self.active and threading.get_ident() == self.thread:
            try:
                key = id(code)
                call = self.cleanup.refresh(key, True)
                if call:
                    self.cleanup.after_error(key, call, offset)
            except Exception:  # noqa: BLE001
                self.state.limits.add("monitoring event skipped")

    def _c_return(self, code, offset, func, first):
        if not self.active:
            return
        try:
            if threading.get_ident() != self.thread:
                return
            key = id(code)
            call = self.cleanup.refresh(key, True)
            if call and key not in self.targets:
                self.cleanup.resume_after_call(key, call)
            if key not in self.memory:
                return
            if func is tracemalloc.start or func is tracemalloc.stop:
                self._record(sys._getframe(1), _MEMORY, False)
            elif (func is tracemalloc.is_tracing and _MEMORY in self.state.changes
                  and _MEMORY not in self.reads and _MEMORY not in self.writes):
                self._record(sys._getframe(1), _MEMORY, True)
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _attribute_resource(self, frame, receiver, name, read):
        owner = _owner(frame, receiver)
        if type(owner) is type:
            return self._class_resource(owner, name, read)
        if type(owner) is not ModuleType or receiver[0] != "global":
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

    def _instruction(self, code, offset):
        if not self.active:
            return
        try:
            if threading.get_ident() != self.thread:
                return
            key = id(code)
            if self.pending_calls and self.cleanup.resumed(key):
                return
            if self.line_plans:
                plan = self.line_plans.get(key)
                if plan:
                    event = plan.actions.get(offset)
                    frame = sys._getframe(1)
                    if plan.direct and event and plan.frame == id(frame) and plan.direct in self.unread:
                        plan.cursor = 1
                        self._access(frame, *event)
                        if plan.return_sites and not plan.parents:
                            self._retarget(key, code, self.targets[key] & ~plan.witness)
                            plan.frame = None
                        return
                    if (event and plan.plain_writer and plan.frame == id(frame)
                            and plan.cursor < len(plan.offsets) and plan.offsets[plan.cursor] == offset):
                        plan.cursor += 1
                        read, name, receiver, filename, line = event
                        if read and name not in self.unread:
                            return self._skip_read(key, name)
                        self._access(frame, read, name, receiver, filename, line)
                        return
                    return self._follow(plan, frame, key, offset, event)
            events = self.operations.get(key)
            if events is None:
                events = self._operations(code, key)
                self.operations[key] = events
            event = events.get(offset)
            if not event:
                return self.api.DISABLE
            read, name, receiver, filename, line = event
            if name not in self.unread:
                if name in self.planned_readers and key in self.linear and self.linear[key].exits:
                    self.rearm.add(key)
                    return self.api.DISABLE
                return self._skip_read(key, name)
            frame = sys._getframe(1)
            self._access(frame, read, name, receiver, filename, line)
            if receiver and name in self.unread:
                self.last_offsets[key] = id(frame)
            if key in self.repeat_counts and (not self.unread or self.unread.keys().isdisjoint(code.co_names)):
                self._unwatch(key, rearm=True)
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _follow(self, plan, frame, key, offset, event):
        if plan.abrupt:
            if key in self.cleanup.waiting:
                self.cleanup.restore(key)
                self.cleanup.refresh(key, retry_loads=True)
            elif self.targets[key] & plan.mask != plan.mask:
                self._target(frame.f_code, plan.mask)
                self.cleanup.refresh(key)
            if plan.risks and offset in plan.risks and not plan.shared and plan.peers == (0, False):
                self.cleanup.wake_on_line(key)
            if offset in plan.handlers:
                if self.pending_calls:
                    self.cleanup.release(id(frame))
                    if self.pending_calls:
                        self.cleanup.prune(frame)
                window = plan.window(offset)
                if window:
                    self._begin_segment(plan, frame, offset, window)
                    self.covered_calls.add(key)
        if plan.frame is not None or plan.parents or (not plan.entry and plan.first) or plan.loads or plan.abrupt:
            self._through(plan, frame, offset)
            owner = plan.loads and plan.loads.get(offset)
            if owner:
                receiver, attribute = owner
                plan.owners[receiver] = id(_owner(frame, receiver))
                if plan.uncertain:
                    plan.owners[_LAST_RECEIVER_LOAD] = offset
            if not event:
                if owner or (plan.abrupt and (offset in plan.handlers or offset in plan.risks)):
                    return
                return self.api.DISABLE
            if plan.cursor < len(plan.offsets) and plan.offsets[plan.cursor] == offset:
                plan.cursor += 1
            if offset in plan.split and plan.owners.get(event[2]) != id(_owner(frame, event[2])):
                return
            if plan.owners and event[2] is None and not event[0]:
                plan.owners.pop(("global", event[1]), None)
            if owner and event[1] not in self.unread:
                if plan.guarded and key in self.watching and attribute is not None and attribute not in self.unread:
                    self.rearm.add(key)
                    return self.api.DISABLE
                return
        if not event:
            return self.api.DISABLE
        read, name, receiver, filename, line = event
        if read and key in self.watching:
            if self.unread and offset > self.last_offsets.get(key, -1):
                self.last_offsets[key] = offset
            elif not self._reader_needed(key, frame):
                self._unwatch(key, rearm=True)
                return
            elif name not in self.unread:
                repeats = self.repeat_counts.get(key, 0)
                if repeats < _REPEATS_BEFORE_DISABLE:
                    self.repeat_counts[key] = repeats + 1
                    return
                self.rearm.add(key)
                return self.api.DISABLE
        if read and name not in self.unread:
            return self._skip_read(key, name)
        self._access(frame, read, name, receiver, filename, line)

    def _skip_read(self, key, name):
        # A writer can still change the next test, even after every read is known.
        if name not in self.planned_readers:
            self.paused_loads[name].add(key)
            return self.api.DISABLE

    def _flush_parents(self, frame):
        pending = self.implicit.copy()
        pending.discard(id(frame.f_code))
        while pending:
            frame = frame.f_back
            if frame is None:
                return
            key = id(frame.f_code)
            if key in pending:
                pending.remove(key)
                plan = self.line_plans[key]
                if plan.frame == id(frame) or (plan.frame is None and plan.parents and id(frame) in plan.parents):
                    self._through_parent(plan, frame)

    def _access(self, frame, read, name, receiver, filename, line):
        if self.implicit and (len(self.implicit) > 1 or id(frame.f_code) not in self.implicit):
            self._flush_parents(frame)
        if receiver is None:
            space = frame.f_globals
            module = dict.get(space, "__name__")
            owner = sys.modules.get(module) if type(module) is str else None
            if type(owner) is not ModuleType or owner.__dict__ is not space:
                return
            if read is None and not _has_binding(space, name):
                return
            single = self.direct_globals.get(name)
            if read and single and single[0] == module:
                if name in self.unread and self._record(frame, single[1], read, line, filename):
                    del self.unread[name]
                    self.skipped_edge = None
                return
            resource = "global", module + "." + name
        else:
            if read and name not in self.unread:
                return
            resource = self._attribute_resource(frame, receiver, name, read)
            if resource is None:
                return
        bindings = self.unread.get(name, ())
        pending = resource in bindings
        if read and not pending:
            return
        if not self._record(frame, resource, read, line, filename) or not pending:
            return
        if len(bindings) == 1:
            del self.unread[name]
            self.skipped_edge = None
        else:
            if bindings is self.planned_readers[name]:
                bindings = bindings.copy()
                self.unread[name] = bindings
            del bindings[resource]

    def _delayed(self, key, code, mask):
        """Avoid changing another listener's one-shot events before a protected path runs."""
        events = self.api.events
        if sys.version_info >= (3, 15) and mask & events.PY_UNWIND:
            other, lines, _ = self._peer_masks(key)
            exceptions = events.PY_UNWIND | events.EXCEPTION_HANDLED
            if other & mask & exceptions and lines.bit_count() <= 1:
                mask &= ~exceptions
                if not other & events.INSTRUCTION:
                    self._retry(key, events.INSTRUCTION)
            elif mask & events.EXCEPTION_HANDLED and not other & events.PY_RETURN:
                mask |= events.PY_RETURN
        if mask:
            self._retarget(key, code, self.targets[key] | mask)

    def _enter_handler(self, plan, key, code, frame, destination, enabled):
        """A branch can enter a try block whose only tracked action is in an except clause."""
        if sys.version_info >= (3, 15):
            events = self.api.events
            if self.targets[key] & events.EXCEPTION_HANDLED:
                return
            self._delayed(key, code, events.EXCEPTION_HANDLED | events.PY_UNWIND)
            if self.targets[key] & events.EXCEPTION_HANDLED:
                plan.protected_frame = id(frame)
                self.covered_calls.add(key)
                return
        if not enabled and not plan.loads:
            # Only a transfer into a handler can give this empty segment a valid limit.
            self._begin_segment(plan, frame, destination, (0, -1, None))
            self.covered_calls.add(key)

    def _branch(self, code, offset, destination):
        try:
            if self.skipped_edge is code:
                if self.skipped_source == offset:
                    if self.skipped_target == destination:
                        return
                elif self.skipped_others.get(offset) == destination:
                    return
            if not self.active:
                return
            if threading.get_ident() != self.thread:
                return
            key = id(code)
            plan = self.line_plans[key]
            if plan.direct and plan.frame is None and not plan.parents and key in self.watching:
                if plan.direct not in self.unread:
                    self._unwatch(key, rearm=True)
                    return
                window = plan.single if plan.lower < destination <= plan.offsets[0] else None
                enabled = window is not None
            else:
                if plan.frame is not None or plan.parents or (not plan.entry and plan.first):
                    if not plan.direct or not plan.cursor or plan.parents:
                        source = plan.aliases.get(offset, offset) if plan.aliases else offset
                        self._through(plan, sys._getframe(1), source)
                    if plan.implicit and not plan.parents:
                        self.implicit.discard(key)
                    plan.frame = None
                elif key in self.watching and not self._reader_needed(key, None):
                    self._unwatch(key, rearm=True)
                    return
                window = plan.window(destination)
                enabled = window and plan.needed(window, self.unread)
            if plan.late_exceptions:
                protected = enabled or any(lo < destination < hi for lo, hi in plan.late_exceptions)
                if protected:
                    self._enter_handler(plan, key, code, sys._getframe(1), destination, enabled)
                    if not enabled:
                        return
            if enabled:
                self._begin_segment(plan, sys._getframe(1), destination, window)
                self.covered_calls.add(key)
                if plan.limit in plan.return_sites and not self.targets[key] & self.api.events.PY_RETURN:
                    self._delayed(key, code, plan.witness)
                if plan.abrupt and not plan.shared:
                    self.cleanup.refresh(key, retry_loads=True)
                elif ((sys.version_info < (3, 15) and (plan.guarded or plan.handlers))
                      or (plan.loads and (plan.guarded or plan.late_exceptions or plan.uncertain))):
                    self._restore_loads(key, entering=not plan.uncertain)
                if plan.silent and plan.limit in plan.silent:
                    self._retry(key, plan.trailing)
                    plan.silent = None
                return
            source = plan.aliases.get(offset, offset) if plan.aliases else offset
            if (window and plan.guarded and key in self.watching and not plan.exits
                    and (plan.loads or key in self.rearm)
                    and source not in plan.paired and source not in plan.ends):
                self.rearm.add(key)
                return self.api.DISABLE
            if not window and source not in plan.paired and (plan.guarded or source not in plan.ends):
                if source in plan.ends:
                    if len(plan.ends) == 1:
                        plan.silent = plan.ends
                    elif plan.silent is None:
                        plan.silent = {source}
                    else:
                        plan.silent.add(source)
                return self.api.DISABLE
            if (plan.entry or not plan.first) and not plan.parents:
                if self.skipped_edge is not code:
                    self.skipped_others.clear()
                    self.skipped_source = offset
                    self.skipped_target = destination
                    self.skipped_edge = code
                elif self.skipped_source == offset:
                    self.skipped_target = destination
                else:
                    self.skipped_others[offset] = destination
        except Exception:  # noqa: BLE001
            self.state.limits.add("monitoring event skipped")

    def _retry(self, key, mask):
        current = self.targets.get(key, 0)
        if current & mask:
            code = self.codes[key]
            if key in self.pending_calls:
                current |= self.pending_calls[key].events
            self.api.set_local_events(self.tool, code, current & ~mask)
            self.api.set_local_events(self.tool, code, current)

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
                self.callbacks.clear()
                self.cleanup = None
