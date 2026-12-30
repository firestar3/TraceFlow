"""Identify simple binding operations in CPython code monitored by Why."""

import dis
import sys
from bisect import bisect_left
from collections import namedtuple
from types import ModuleType

_PADDING = bytes([dis.opmap.get("CACHE", 0), dis.opmap["EXTENDED_ARG"]])
_GLOBAL_ATTR = bytes([dis.opmap["LOAD_GLOBAL"], dis.opmap["LOAD_ATTR"]])
_GLOBAL_SET = bytes([dis.opmap["LOAD_GLOBAL"], dis.opmap["STORE_ATTR"]])
_GLOBAL_DEL = bytes([dis.opmap["LOAD_GLOBAL"], dis.opmap["DELETE_ATTR"]])
_GLOBAL_ACCESS = {"LOAD_GLOBAL": True, "STORE_GLOBAL": False, "DELETE_GLOBAL": None}
_ATTR_ACCESS = {"LOAD_ATTR": True, "STORE_ATTR": False, "DELETE_ATTR": None}


def _known_module(owner, modules):
    if type(owner) is not ModuleType:
        return False
    name = vars(owner).get("__name__")
    return owner is sys or (type(name) is str and name in modules)


def access_flags(func, class_method, modules, space):
    """Screen for potential reads and writes without disassembling unused code."""
    code = func.__code__
    opcodes = code.co_code[::2]
    globals_read = dis.opmap["LOAD_GLOBAL"] in opcodes
    writes = dis.opmap["STORE_GLOBAL"] in opcodes or dis.opmap["DELETE_GLOBAL"] in opcodes
    attributes_read = False
    module_access = False
    if class_method:
        attributes_read = dis.opmap["LOAD_ATTR"] in opcodes
        writes |= dis.opmap["STORE_ATTR"] in opcodes or dis.opmap["DELETE_ATTR"] in opcodes
    if globals_read:
        # Caches and wide arguments can separate a global load from its attribute.
        direct = opcodes.translate(None, _PADDING)
        attributes_read |= _GLOBAL_ATTR in direct
        assigns = _GLOBAL_SET in direct or _GLOBAL_DEL in direct
        if attributes_read or assigns:
            for name in code.co_names:
                owner = dict.get(space, name)
                if _known_module(owner, modules):
                    module_access = True
                    writes |= assigns
                    break
                if assigns and type(owner) is type:
                    writes = True
    return globals_read, attributes_read, module_access, writes


def _receiver(previous, argument):
    if previous.opname == "LOAD_GLOBAL":
        return ("global", previous.argval)
    if argument is None:
        return None
    if previous.opname in ("LOAD_FAST", "LOAD_FAST_BORROW"):
        name = previous.argval
    elif previous.opname in ("LOAD_FAST_LOAD_FAST", "LOAD_FAST_BORROW_LOAD_FAST_BORROW"):
        name = previous.argval[1]
    else:
        return None
    if name == argument:
        return ("local", name)
    return None


_JUMPS = ("JUMP_FORWARD", "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT")


_CALLS = tuple(dis.opmap[name] for name in ("CALL", "CALL_KW", "CALL_FUNCTION_EX") if name in dis.opmap)


_LINEAR = bytes(dis.opmap[name] for name in (
    "CACHE", "RESUME", "NOP", "LOAD_GLOBAL", "LOAD_ATTR", "LOAD_FAST", "LOAD_FAST_BORROW",
    "LOAD_CONST", "LOAD_SMALL_INT", "BUILD_TUPLE", "BINARY_OP", "RETURN_VALUE", "EXTENDED_ARG"
) if name in dis.opmap)


def straight_events(code, events):
    """A return confirms uninterrupted global loads. Attribute reads need the receiver at the load."""
    ops = code.co_code[::2]
    if ops.translate(None, _LINEAR):
        return 0
    mask = events.INSTRUCTION | events.PY_RETURN
    if dis.opmap["LOAD_ATTR"] not in ops:
        return mask
    if dis.opmap["BINARY_OP"] in ops:
        return 0
    lines = code.co_lines()
    next(lines, None)
    body = {line for _, _, line in lines if line is not None}
    if len(body) > 1:
        return 0
    if sys.version_info < (3, 13) or (body and code.co_firstlineno not in body):
        mask |= events.PY_START
    return mask


_ARITHMETIC = bytes(dis.opmap[name] for name in (
    "CACHE", "RESUME", "NOP", "LOAD_FAST", "LOAD_FAST_BORROW", "LOAD_SMALL_INT",
    "LOAD_CONST", "RETURN_CONST", "RETURN_VALUE", "UNARY_NEGATIVE", "UNARY_INVERT",
    "UNARY_POSITIVE", "BINARY_OP", "EXTENDED_ARG",
) if name in dis.opmap)


def numeric_expression(code):
    """Restrict the shortcut to arithmetic on one exact number and constants."""
    return (code.co_argcount == code.co_nlocals == 1 and not code.co_names
            and not code.co_code[::2].translate(None, _ARITHMETIC)
            and all(c is None or type(c) is int or type(c) is float for c in code.co_consts))


_OPERATORS = (
    "BINARY_OP", "BINARY_SUBSCR", "UNARY_NEGATIVE", "UNARY_POSITIVE", "UNARY_INVERT", "COMPARE_OP", "CONTAINS_OP"
)
_Window = namedtuple("_Window", "cursor limit only_read")


def _sites(offsets):
    # Most helpers have one or two sites. Keep membership cheap on large functions too.
    return tuple(offsets) if len(offsets) <= 8 else frozenset(offsets)


class LinePlan:
    """Track direct accesses along the executed path without retaining user frames."""

    __slots__ = (
        "abrupt", "actions", "aliases", "calls", "cursor", "direct", "ends", "entry", "exits", "first",
        "frame", "guarded", "handlers", "implicit", "limit", "loads", "lower", "mask", "offsets",
        "owners", "paired", "parents", "peers", "return_sites", "shared", "silent", "single", "split",
        "start", "stops", "trailing", "windows", "witness",
    )

    def __init__(self, code, instructions, actions, events, branches):
        self.offsets = tuple(actions)
        self.actions = actions
        self.loads = None
        self.aliases = None
        self.handlers = ()
        if code.co_exceptiontable:
            self.handlers = tuple(sorted({e.target for e in dis.Bytecode(code).exception_entries}))
        self.entry = False
        self.exits = None
        self.abrupt = False
        self.shared = False
        self.trailing = 0
        self.implicit = False
        self._layout(code, instructions, events, branches)
        self.owners = {} if self.loads else None
        self.cursor = self.start = self.limit = 0
        self.reset()

    def _layout(self, code, instructions, events, branches):
        """Only subscribe to transfers that can confirm a missing instruction."""
        stops, ends, returns, paired, split, calls = [], [], [], [], [], []
        mask = events.INSTRUCTION
        exits = {}
        resume = previous = None
        pending = dirty = False
        for op in instructions:
            if op.opname == "EXTENDED_ARG":
                continue
            if previous and previous.opname == "RESUME" and not previous.arg:
                resume = op.offset
                self.entry = sys.version_info < (3, 13) or op.positions.lineno != code.co_firstlineno
            if op.opname == "NOT_TAKEN":
                if self.aliases is None:
                    self.aliases = {}
                self.aliases[op.offset] = previous.offset
            transfer = True
            if op.opcode in dis.hasjrel:
                if op.opname in _JUMPS:
                    edge = events.JUMP
                else:
                    edge = branches
                    if not hasattr(events, "BRANCH_LEFT"):
                        paired.append(op)
                mask |= edge
                if pending:
                    self.trailing |= edge
            elif op.opname in ("RETURN_CONST", "RETURN_VALUE"):
                if pending:
                    mask |= events.PY_RETURN
                    returns.append(op.offset)
                    if previous.opname == "LOAD_GLOBAL" and not op.is_jump_target:
                        exits[op.offset] = self.actions[previous.offset]
            elif op.opname == "YIELD_VALUE":
                mask |= events.PY_RESUME
                if pending:
                    mask |= events.PY_YIELD
            elif op.opname == "RERAISE":
                self.abrupt |= pending
            elif op.opname not in ("RAISE_VARARGS", "RESUME"):
                transfer = False
            if transfer:
                stops.append(op.offset)
                if pending:
                    ends.append(op.offset)
                pending = dirty = False
            elif op.opcode in _CALLS and pending:
                mask |= events.CALL
                calls.append(op.offset)
                dirty = False
            action = self.actions.get(op.offset)
            if action:
                pending = True
                dirty |= not action[0]
                if action[2]:
                    if self.loads is None:
                        self.loads = {}
                    self.loads[previous.offset] = action[2], action[1] if action[0] else None
                    if op.starts_line or op.positions.lineno != previous.positions.lineno:
                        split.append(op.offset)
            if pending and op.opname in _OPERATORS:
                self.implicit |= dirty
            previous = op
        if exits and len(exits) == len(self.offsets) and not self.handlers:
            self.exits = exits
        self.split = _sites(split)
        self.stops = tuple(stops)
        self.ends = _sites(ends)
        self.calls = _sites(calls)
        self._transfers(events, mask, resume, returns, paired)

    def _transfers(self, events, mask, resume, returns, paired):
        if len(self.offsets) == 1:
            site = self.offsets[0]
            previous = bisect_left(self.stops, site)
            self.lower = self.stops[previous - 1] if previous else -1
            self.single = self._lookup(site)
            self.windows = None
        else:
            self.windows = {}
        self.first = self.window(resume) if resume is not None else None
        if self.first and self.entry:
            mask |= events.PY_START
        # On 3.12 and 3.13, disabling a branch disables both destinations.
        lookup = self.window if self.windows is None else self._lookup
        self.paired = _sites([op.offset for op in paired if lookup(op.argval) or lookup(op.offset + 2)])
        self.guarded = not self.first and not self.handlers and not mask & events.PY_RESUME
        self.return_sites = _sites(returns) if self.guarded else ()
        self.witness = events.PY_RETURN
        self.direct = None
        if self.guarded:
            mask &= ~events.PY_RETURN
            if len(self.offsets) == 1:
                event = self.actions[self.offsets[0]]
                if event[0] and event[2] is None:
                    self.direct = event[1]
        if mask & events.PY_RESUME:
            self.exits = None
        self.abrupt = bool(self.abrupt and self.handlers and not mask & events.PY_RESUME)
        if self.abrupt:
            mask |= events.CALL
            if self.entry:
                mask |= events.PY_START
        self.mask = mask

    def guard_returns(self, events, entering):
        if self.return_sites:
            if entering:
                self.witness |= events.PY_START
            else:
                # Same-line entries must keep both sides of a branch observable.
                self.paired = _sites(self.stops)

    def reset(self):
        self.peers = None
        self.frame = self.parents = self.silent = None
        if self.owners:
            self.owners.clear()

    def _lookup(self, start):
        cursor = bisect_left(self.offsets, start)
        boundary = bisect_left(self.stops, start)
        if cursor == len(self.offsets) or boundary == len(self.stops):
            return None
        end = self.stops[boundary]
        if self.offsets[cursor] >= end:
            return None
        read, name, *_ = self.actions[self.offsets[cursor]]
        only = read and (cursor + 1 == len(self.offsets) or self.offsets[cursor + 1] >= end)
        return _Window(cursor, end, name if only else None)

    def needed(self, window, unread):
        if window.only_read is not None:
            return window.only_read in unread
        if self.loads and self.guarded:
            for index in range(window.cursor, len(self.offsets)):
                at = self.offsets[index]
                if at >= window.limit:
                    return False
                action = self.actions[at]
                if not action[0] or action[1] in unread:
                    return True
            return False
        return True

    def window(self, start):
        """Find the actions from an observed destination up to the next transfer."""
        if self.windows is None:
            return self.single if self.lower < start <= self.offsets[0] else None
        if start not in self.windows:
            self.windows[start] = self._lookup(start)
        return self.windows[start]


def operations(code, argument, filename, plan=None):
    """Map bytecode offsets to direct reads, writes and deletes."""
    instructions = dis.get_instructions(code)
    if plan:
        instructions = list(instructions)
    actions = {}
    previous = None
    target = False
    for op in instructions:
        if op.opname == "EXTENDED_ARG":
            target |= bool(op.is_jump_target)
            continue
        line = op.positions.lineno
        if op.opname in _GLOBAL_ACCESS:
            actions[op.offset] = _GLOBAL_ACCESS[op.opname], op.argval, None, filename, line
        elif op.opname in _ATTR_ACCESS and previous is not None and not target and not op.is_jump_target:
            receiver = _receiver(previous, argument)
            if receiver:
                actions[op.offset] = _ATTR_ACCESS[op.opname], op.argval, receiver, filename, line
        previous = op
        target = False
    if plan:
        return actions, LinePlan(code, instructions, actions, *plan)
    return actions
