"""Local code events for environment access, direct global loads and tracemalloc."""

import dis
import os
import sys
import threading
import tracemalloc
from functools import wraps
from types import FunctionType, ModuleType

_MEMORY = ("process", "tracemalloc")
_MAX_EVENTS = 256
_MAX_CODES = 4096


def _event(callback):
    @wraps(callback)
    def capture(self, code, offset, *args):
        if not self.active or (code is self.get and not self.pending_env):
            return
        # A callback exception would otherwise escape inside the user's code.
        try:
            return callback(self, sys._getframe(1), code, offset, *args)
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
        self.globals = {}
        self.loads = {}
        self.stores = set()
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
                events.C_RETURN: self._memory, events.INSTRUCTION: self._global,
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
        self.globals.clear()
        self.loads.clear()
        self.stores.clear()
        self.watching.clear()

    def _index(self):
        self._clear_targets()
        self.revision = self.state.revision
        env = type(os.environ)
        self.get = env.__getitem__.__code__
        self._target(env.__setitem__.__code__, self.api.events.PY_RETURN)
        self._target(env.__delitem__.__code__, self.api.events.PY_RETURN)
        indexed = set()
        for _, _, space in self.state.spaces():
            for func in space.values():
                if type(func) is classmethod or type(func) is staticmethod:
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
                if (key, module) in indexed:
                    continue
                indexed.add((key, module))
                for name in code.co_names:
                    self.loads.setdefault(("global", module + "." + name), set()).add(key)
                instructions = code.co_code[::2]
                if dis.opmap["STORE_GLOBAL"] in instructions or dis.opmap["DELETE_GLOBAL"] in instructions:
                    self.stores.add(key)
                    self._instructions(key)

    def _instructions(self, key):
        code = self.codes[key]
        if key not in self.globals:
            self.globals[key] = {
                op.offset: (op.opname == "LOAD_GLOBAL", op.argval)
                for op in dis.get_instructions(code)
                if op.opname in ("LOAD_GLOBAL", "STORE_GLOBAL", "DELETE_GLOBAL")
            }
        self._target(code, self.targets.get(key, 0) | self.api.events.INSTRUCTION)

    def begin(self):
        self.phase = "setup"
        self.fixture = None
        self.reads = {}
        self.writes = {}
        if self.tool is None:
            return
        if self.state.revision != self.revision:
            self._index()
        self.thread = threading.get_ident()
        changed = self.state.changes
        if not changed and not self.watching and id(self.get) not in self.targets:
            self.active = True
            return
        # A read cannot connect two tests until a change has survived teardown.
        self.pending_env = {k[1] for k in changed if k[0] == "env"}
        watch_env = bool(self.pending_env)
        if watch_env != bool(self.targets.get(id(self.get))):
            self._target(self.get, self.api.events.PY_START if watch_env else 0)
        watch = {key for k in changed for key in self.loads.get(k, ())} - self.stores
        for key in self.watching - watch:
            self._target(self.codes[key], self.targets[key] & ~self.api.events.INSTRUCTION)
        for key in watch - self.watching:
            self._instructions(key)
        self.watching = watch.intersection(self.targets)
        self.active = True

    def _record(self, frame, key, read):
        if read and (key not in self.state.changes or key in self.reads or key in self.writes):
            return
        if threading.get_ident() != self.thread:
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
                return
            frame = frame.f_back

    @_event
    def _env(self, frame, code, offset, *unused):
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
    def _memory(self, frame, code, offset, func, arg):
        if func is tracemalloc.start or func is tracemalloc.stop:
            self._record(frame, _MEMORY, False)
        elif func is tracemalloc.is_tracing:
            self._record(frame, _MEMORY, True)

    @_event
    def _global(self, frame, code, offset):
        event = self.globals[id(code)].get(offset)
        if not event:
            return self.api.DISABLE
        read, name = event
        module = frame.f_globals.get("__name__")
        owner = sys.modules.get(module) if type(module) is str else None
        if type(owner) is ModuleType and vars(owner) is frame.f_globals:
            self._record(frame, ("global", module + "." + name), read)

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
