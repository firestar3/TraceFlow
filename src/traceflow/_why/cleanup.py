"""Keep pending reads and cleanup writes observable across calls that can start coverage."""

import dis
import inspect
import sys
from collections import namedtuple
from types import FunctionType, MethodType

from .instructions import may_call_implicitly, numeric_expression, plain_return

SUSPENDABLE = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
_MAX_RETURNS = 16
_MAX_DEPTH = 2
_Call = namedtuple("_Call", "code caller events origin root depth outer")


class CleanupCalls:
    """Bound the extra checks to project helpers. Keep IDs for callers, never their frames."""

    def __init__(self, monitor):
        self.monitor = monitor
        self.pending = monitor.pending_calls
        self.line = monitor.api.events.LINE
        self.waiting = {}
        self.suspended = 0
        self.watch_calls = sys.version_info < (3, 15)
        self._numeric_code = self._constant_code = None

    def refresh(self, key, builtin=False, retry_loads=False, waking=False):
        """Recheck callers after a tool can join, leave, or briefly replace a trace hook."""
        monitor = self.monitor
        plan = monitor.line_plans.get(key)
        call = self.pending.get(key)
        if builtin and call and call.outer:
            frame = sys._getframe(2)
            if id(frame.f_back) != call.caller:
                self.prune(frame)
                call = self.pending.get(key)
        if not plan or not plan.abrupt:
            if call is None:
                return
            key = call.origin
            plan = monitor.line_plans[key]
        helper = call.code if builtin and call and call.events & monitor.api.events.CALL else None
        followup = None
        seen = None
        while True:
            if not plan.shared:
                other, lines, later = monitor._peer_masks(key, None, helper)
                attached = sys.gettrace() is not None
                if ((waking or (retry_loads and plan.uncertain)) and not other
                        and not attached and plan.peers == (0, False)):
                    monitor._retry(key, monitor.api.events.INSTRUCTION)
                elif attached or (other and other != self.line) or plan.peers != (lines, False):
                    self._refresh(key, plan, other, lines, attached)
                if later and not plan.shared:
                    followup = call
                    helper = None
            if key not in self.pending:
                return followup
            # Nested finally blocks can unwind together before either function returns.
            if seen is None:
                seen = set()
            seen.add(key)
            key = self.pending[key].origin
            if key in seen:
                return followup
            plan = monitor.line_plans[key]

    def _refresh(self, key, plan, other, lines, attached):
        monitor = self.monitor
        events = monitor.api.events
        if other & events.INSTRUCTION:
            return
        current = monitor.targets.get(key, 0)
        # Once two tools share an event, later listeners no longer replace
        # the code object's per-instruction event table.
        if (current & other and key not in self.waiting) or (attached and current & events.PY_START):
            plan.shared = True
        if plan.shared or (lines, attached) != plan.peers:
            plan.peers = lines, attached
            if plan.shared or lines or attached or key in monitor.line_tools:
                monitor._retry(key, events.INSTRUCTION)

    def after_error(self, key, call, offset):
        """A later C_RAISE listener can start coverage before the caller's finally block."""
        if call.code.co_exceptiontable and any(row.start <= offset < row.end
                                               for row in dis.Bytecode(call.code).exception_entries):
            if key not in self.monitor.targets:
                self.resume_after_call(key, call)
            return
        monitor = self.monitor
        api = monitor.api
        events = api.events
        origin = call.origin
        seen = set()
        while origin not in seen:
            plan = monitor.line_plans[origin]
            current = monitor.targets.get(origin, 0)
            if not plan.shared and current & events.INSTRUCTION:
                other, lines, _ = monitor._peer_masks(origin)
                if not lines and not other & events.INSTRUCTION and sys.gettrace() is None:
                    self.wake_on_line(origin, call.root)
            if origin not in self.pending:
                return
            seen.add(origin)
            call = self.pending[origin]
            origin = call.origin

    def wake_on_line(self, key, parent=None):
        """Wake at the next source line when no Python return event can signal a new listener."""
        monitor = self.monitor
        plan = monitor.line_plans[key]
        if parent is None and plan.guarded and plan.frame is None:
            return
        code = monitor.codes[key]
        mask = monitor.targets[key]
        self.waiting[key] = parent
        if parent is not None:
            mask &= ~monitor.api.events.INSTRUCTION
        if parent is not None or mask & self.line:
            monitor._retarget(key, code, mask & ~self.line)
        monitor._retarget(key, code, mask | self.line)

    def restore(self, key):
        parent = self.waiting.pop(key, None)
        monitor = self.monitor
        mask = monitor.targets.get(key, 0)
        if mask & self.line:
            code = monitor.codes[key]
            if not monitor.line_plans[key].mask & self.line:
                mask &= ~self.line
                monitor._retarget(key, code, mask)
            if parent is not None:
                monitor._retarget(key, code, mask | monitor.api.events.INSTRUCTION)
        return parent

    def _pop(self, key, call, all_levels=False):
        current = self.monitor.targets.get(key, 0)
        if call.outer and not all_levels:
            self.suspended -= 1
            self.pending[key] = call.outer
            current |= call.outer.events
        else:
            del self.pending[key]
        self.monitor.api.set_local_events(self.monitor.tool, call.code, current)

    def prune(self, frame):
        """Before local unwind events, an exception can leave a return guard behind."""
        live = set()
        while frame:
            key = id(frame.f_code)
            frame = frame.f_back
            if key in self.pending:
                live.add((key, id(frame)))
        for key, call in tuple(self.pending.items()):
            while call and (key, call.caller) not in live:
                self._pop(key, call)
                call = call.outer

    def release(self, parent=None):
        if parent is None:
            for key in tuple(self.waiting):
                self.restore(key)
            self._numeric_code = self._constant_code = None
            self.suspended = 0
        for key, call in tuple(self.pending.items()):
            if parent is None or parent == call.caller or parent == call.root:
                self._pop(key, call, parent is None)

    def code_to_watch(self, caller, func, first):
        if type(func) is MethodType:
            func = func.__func__
        if type(func) is not FunctionType:
            return None
        code = func.__code__
        if type(first) is int or type(first) is float:
            if (code is not self._numeric_code and self.monitor.state.sources.relative(code.co_filename)
                    and numeric_expression(code)):
                self._numeric_code = code
            simple = code is self._numeric_code
        else:
            if code is not self._constant_code and plain_return(code):
                self._constant_code = code
            simple = code is self._constant_code
        # A listener can start another collector even in a pure expression.
        if simple and sys.gettrace() is None and sys.getprofile() is None:
            api = self.monitor.api
            for tool in self.monitor.peer_slots:
                if api.get_tool(tool) is not None and (api.get_events(tool) or api.get_local_events(tool, code)):
                    break
            else:
                return None
        if code is caller or code.co_flags & SUSPENDABLE:
            return None
        return code

    def watch(self, frame, code, pending=None):
        """A new tracer can mask a finally block that ends in a re-raise."""
        key = id(code)
        if self.pending and (key in self.pending or len(self.pending) + self.suspended >= _MAX_RETURNS):
            self.prune(frame)
        caller = id(frame.f_code)
        if pending:
            origin, root, depth = pending.origin, pending.root, pending.depth - 1
        else:
            origin, root = caller, id(frame)
            depth = _MAX_DEPTH
        if (len(self.pending) + self.suspended >= _MAX_RETURNS
                or not self.monitor.state.sources.relative(code.co_filename)):
            # A new trace hook shares start/return events. Avoid that overlap
            # while a call outside the project can change the listener set.
            plan = self.monitor.line_plans[origin]
            if plan.peers == (0, False) and origin not in self.pending:
                if plan.uncertain:
                    self.wake_on_line(origin)
                elif plan.cleanup:
                    events = self.monitor.api.events
                    watch = events.INSTRUCTION | events.CALL
                    if not self.watch_calls:
                        watch |= plan.mask & (events.EXCEPTION_HANDLED | events.PY_UNWIND)
                    self.monitor._target(self.monitor.codes[origin], watch)
            if pending and caller not in self.monitor.targets:
                self.resume_after_call(caller, pending)
            return
        current = self.monitor.targets.get(key, 0)
        events = self.monitor.api.events
        mask = events.PY_RETURN
        if not self.watch_calls:
            mask |= events.PY_UNWIND
        else:
            plan = self.monitor.line_plans[origin]
            if pending or origin in self.pending or plan.handlers or plan.loads:
                mask |= events.CALL
            if (plan.cleanup and not plan.shared and plan.peers == (0, False)
                    and origin not in self.waiting and (plan.uncertain or may_call_implicitly(code))):
                self.wake_on_line(origin)
        if current & events.PY_RETURN and self.monitor.linear.get(key):
            # Other exits may have gone quiet before this caller needed them.
            self.monitor._retry(key, events.PY_RETURN)
        outer = self.pending.get(key)
        if current & mask != mask:
            self.monitor.api.set_local_events(self.monitor.tool, code, current | mask)
        if outer:
            self.suspended += 1
        self.pending[key] = _Call(code, id(frame), mask, origin, root, depth, outer)

    def resume_after_call(self, key, call):
        """Check the helper again after a call beyond the project or depth limit."""
        api = self.monitor.api
        for peer in self.monitor._other_tools():
            if (api.get_events(peer) | api.get_local_events(peer, call.code)) & api.events.INSTRUCTION:
                return
        mask = call.events | api.events.INSTRUCTION
        api.set_local_events(self.monitor.tool, call.code, mask)
        self.pending[key] = call._replace(events=mask)

    def returned(self, key, frame):
        monitor = self.monitor
        owned = monitor.targets.get(key, 0)
        parent = frame.f_back
        if parent:
            call = self.pending[key]
            if call.outer and call.caller != id(parent):
                self.prune(frame)
                call = self.pending.get(key)
                if not call:
                    return owned & monitor.api.events.PY_RETURN
            direct = call.caller == id(parent)
            if direct:
                if len(self.pending) > 1 or call.outer:
                    self.release(call.caller)
                else:
                    if call.events & ~owned:
                        monitor.api.set_local_events(monitor.tool, call.code, owned)
                    self.pending.clear()
            caller = id(parent.f_code)
            plan = monitor.line_plans.get(caller)
            if plan and plan.abrupt:
                self.refresh(caller, retry_loads=True)
            elif direct:
                self.refresh(call.origin, retry_loads=True)
        return owned & monitor.api.events.PY_RETURN

    def resumed(self, key):
        """Drop the one-instruction check after returning from outside the project."""
        call = self.pending.get(key)
        monitor = self.monitor
        if call and call.events & monitor.api.events.INSTRUCTION:
            mask = call.events & ~monitor.api.events.INSTRUCTION
            monitor.api.set_local_events(monitor.tool, call.code, mask)
            self.pending[key] = call._replace(events=mask)
            self.refresh(call.origin)
            return True
        return False
