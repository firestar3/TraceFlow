"""Protect local finally-block observations when a helper starts coverage."""

import inspect
import sys
from collections import namedtuple
from types import FunctionType, MethodType

from .instructions import numeric_expression

SUSPENDABLE = inspect.CO_GENERATOR | inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
_MAX_RETURNS = 16
_MAX_DEPTH = 2
_Call = namedtuple("_Call", "code caller events origin root depth")


class CleanupCalls:
    """Bound the extra checks to project helpers. Keep IDs for callers, never their frames."""

    def __init__(self, monitor):
        self.monitor = monitor
        self.pending = monitor.pending_calls
        self._numeric_code = None

    def after_c_call(self, key):
        plan = self.monitor.line_plans.get(key)
        if plan and plan.abrupt:
            self.refresh(key)
        elif key in self.pending:
            self.refresh(self.pending[key].origin)

    def refresh(self, key):
        self._refresh(key)
        if key in self.pending:
            # Nested finally blocks can unwind together before either function returns.
            seen = {key}
            while key in self.pending:
                key = self.pending[key].origin
                if key in seen:
                    break
                seen.add(key)
                self._refresh(key)

    def _refresh(self, key):
        plan = self.monitor.line_plans[key]
        if plan.shared:
            return
        attached = sys.gettrace() is not None
        monitor = self.monitor
        tools = monitor._other_tools()
        if not tools and not attached and plan.peers == (0, False):
            return
        events = monitor.api.events
        other, lines = monitor._peer_masks(key, tools) if tools else (0, 0)
        if other & events.INSTRUCTION:
            return
        current = monitor.targets.get(key, 0)
        # Once two tools share an event, later listeners no longer replace
        # the code object's per-instruction event table.
        if current & other or (attached and current & events.PY_START):
            plan.shared = True
        if plan.shared or (lines, attached) != plan.peers:
            plan.peers = lines, attached
            if plan.shared or lines or attached or key in self.monitor.line_tools:
                self.monitor._retry(key, events.INSTRUCTION)

    def release(self, parent=None):
        monitor = self.monitor
        if parent is None:
            self._numeric_code = None
        for key, call in tuple(self.pending.items()):
            if parent is None or parent == call.caller or parent == call.root:
                monitor.api.set_local_events(monitor.tool, call.code, monitor.targets.get(key, 0))
                del self.pending[key]

    def _numeric_only(self, code):
        if code is not self._numeric_code:
            if not self.monitor.state.sources.relative(code.co_filename) or not numeric_expression(code):
                return False
            self._numeric_code = code
        # A listener can start another collector even in a pure expression.
        api = self.monitor.api
        if sys.gettrace() is not None or sys.getprofile() is not None:
            return False
        for tool in self.monitor.peer_slots:
            if api.get_tool(tool) is not None and (api.get_events(tool) or api.get_local_events(tool, code)):
                return False
        return True

    def code_to_watch(self, caller, func, first):
        if type(func) is MethodType:
            func = func.__func__
        if type(func) is not FunctionType:
            return None
        code = func.__code__
        if (type(first) is int or type(first) is float) and self._numeric_only(code):
            return None
        if id(code) in self.pending or code is caller or code.co_flags & SUSPENDABLE:
            return None
        return code

    def watch(self, frame, code, pending=None):
        """A new tracer can mask a finally block that ends in a re-raise."""
        key = id(code)
        caller = id(frame.f_code)
        if pending:
            origin, root, depth = pending.origin, pending.root, pending.depth - 1
        else:
            origin, root = caller, id(frame)
            depth = _MAX_DEPTH
        if len(self.pending) >= _MAX_RETURNS or not self.monitor.state.sources.relative(code.co_filename):
            # A new trace hook shares start/return events. Avoid that overlap
            # while a call outside the project can change the listener set.
            if self.monitor.line_plans[origin].peers == (0, False) and origin not in self.pending:
                events = self.monitor.api.events
                self.monitor._target(self.monitor.codes[origin], events.INSTRUCTION | events.CALL)
            if pending and caller not in self.monitor.targets:
                self.resume_after_call(caller, pending)
            return
        current = self.monitor.targets.get(key, 0)
        events = self.monitor.api.events
        mask = events.PY_RETURN | events.CALL
        if current & events.PY_RETURN and self.monitor.linear.get(key):
            # Other exits may have gone quiet before this caller needed them.
            self.monitor._retry(key, events.PY_RETURN)
        if current & mask != mask:
            self.monitor.api.set_local_events(self.monitor.tool, code, current | mask)
        self.pending[key] = _Call(code, id(frame), mask, origin, root, depth)

    def resume_after_call(self, key, call):
        """Check the helper again after a call beyond the project or depth limit."""
        api = self.monitor.api
        for peer in self.monitor._other_tools():
            if (api.get_events(peer) | api.get_local_events(peer, call.code)) & api.events.INSTRUCTION:
                return
        mask = call.events | api.events.INSTRUCTION
        api.set_local_events(self.monitor.tool, call.code, mask)
        self.pending[key] = call._replace(events=mask)

    def returned(self, key, parent):
        monitor = self.monitor
        owned = monitor.targets.get(key, 0)
        if parent:
            call = self.pending[key]
            direct = call.caller == id(parent)
            if direct:
                if len(self.pending) > 1:
                    self.release(call.caller)
                else:
                    if call.events & ~owned:
                        monitor.api.set_local_events(monitor.tool, call.code, owned)
                    self.pending.clear()
            caller = id(parent.f_code)
            plan = monitor.line_plans.get(caller)
            if plan and plan.abrupt:
                self.refresh(caller)
            elif direct:
                self.refresh(call.origin)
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
