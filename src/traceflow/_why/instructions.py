"""Identify simple binding operations in CPython code monitored by Why."""

import dis
import sys
from types import ModuleType

_CACHE = bytes([dis.opmap.get("CACHE", 0)])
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


def access_flags(func, class_method, modules):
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
        # CPython inserts inline caches between a global load and its attribute access.
        direct = opcodes.replace(_CACHE, b"")
        attributes_read |= _GLOBAL_ATTR in direct
        assigns = _GLOBAL_SET in direct or _GLOBAL_DEL in direct
        if attributes_read or assigns:
            for name in code.co_names:
                owner = dict.get(func.__globals__, name)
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


_EXITS = ("RETURN_VALUE", "RETURN_CONST", "YIELD_VALUE", "RAISE_VARARGS", "RERAISE")
_JUMPS = ("JUMP_FORWARD", "JUMP_BACKWARD", "JUMP_BACKWARD_NO_INTERRUPT")


def _can_share_lines(code, instructions):
    """Subscribing to LINE can wake up sites a coverage tool has already disabled."""
    if code.co_exceptiontable:
        return False
    required = set()
    resumed = False
    for op in instructions:
        if op.opname in ("EXTENDED_ARG", "RETURN_GENERATOR"):
            return False
        if op.opname != "RESUME" and (resumed or op.starts_line or op.is_jump_target):
            required.add(op.offset)
        resumed = op.opname == "RESUME"
    try:
        for op in dis.get_instructions(code, adaptive=True):
            if op.offset in required:
                if op.opname != "INSTRUMENTED_LINE":
                    return False
                required.remove(op.offset)
    except (IndexError, KeyError, ValueError):
        return False
    return not required


class LinePlan:
    """Find proof of a global load when a one-shot LINE callback hides its instruction."""

    def __init__(self, events, branches):
        self.events = events
        self.branches = branches
        self.mask = 0
        self.destinations = {}
        self.fallthrough = {}
        self.paired_branches = {}

    def _segment(self, anchor, entries, pending, end):
        """Reads before a join need evidence of which path reached it."""
        reads = tuple(op for op in pending if op.offset < entries[-1])
        if not reads:
            return
        if anchor is not None:
            self.fallthrough[anchor] = (anchor, end, reads)
        for start in entries:
            if start > reads[-1].offset:
                break
            self.destinations[start] = (start, end, reads)

    def _branches(self, instructions):
        for op, following in zip(instructions, instructions[1:]):
            if op.opcode not in dis.hasjrel and op.opname != "NOT_TAKEN":
                continue
            if op.opname in _JUMPS:
                if op.argval in self.destinations:
                    self.mask |= self.events.JUMP
            elif op.argval in self.destinations or following.offset in self.destinations:
                self.mask |= self.branches
                if not hasattr(self.events, "BRANCH_LEFT"):
                    self.paired_branches[op.offset] = (
                        self.destinations.get(op.argval) or self.destinations[following.offset]
                    )

    def witnesses(self, code, instructions):
        """Recover global reads hidden by line coverage only on an unbroken path."""
        jumps = {}
        for op in instructions:
            if op.opcode in dis.hasjrel:
                jumps.setdefault(op.argval, set()).add(op.positions.lineno)
        witnesses = {}
        pending = []
        entries = []
        anchor = None
        first_lines = {}
        resumed = False
        for index, op in enumerate(instructions):
            masked = resumed or op.starts_line
            resumed = op.opname == "RESUME"
            if resumed or op.is_jump_target:
                first_lines.clear()
            if resumed:
                pending.clear()
                entries.clear()
                anchor = None
                continue
            if op.is_jump_target:
                if not entries or entries[-1] != op.offset:
                    entries.append(op.offset)
                masked = masked or jumps.get(op.offset) != {op.positions.lineno}
            if masked and op.opname == "LOAD_GLOBAL" and op.positions.lineno is not None:
                if op.argval in first_lines:
                    witnesses[op.offset] = ((op.argval, first_lines[op.argval]),)
                else:
                    first_lines[op.argval] = op.positions.lineno
                pending.append(op)
            jump = op.opcode in dis.hasjrel or op.opname == "NOT_TAKEN"
            transfer = jump or op.opname in _EXITS
            if not masked or transfer:
                if pending:
                    if entries:
                        self._segment(anchor, entries, pending, op.offset)
                    if first_lines:
                        witnesses[op.offset] = tuple(first_lines.items())
                    if op.opname == "YIELD_VALUE":
                        self.mask |= self.events.PY_YIELD
                    elif op.opname in ("RETURN_VALUE", "RETURN_CONST"):
                        self.mask |= self.events.PY_RETURN
                entries.clear()
                first_lines.clear()
                pending.clear()
                anchor = None if transfer else op.offset
            if jump and index + 1 < len(instructions):
                entries.append(instructions[index + 1].offset)
        if self.destinations or self.fallthrough or any(
                op.starts_line and op.opname in ("LOAD_ATTR", "STORE_ATTR", "DELETE_ATTR")
                for op in instructions):
            if _can_share_lines(code, instructions):
                self.mask = self.events.LINE
                return {}
            if self.destinations:
                self._branches(instructions)
        return witnesses


def operations(code, argument, filename, plan=None):
    """Map instruction offsets to reads and writes with a known receiver."""
    instructions = dis.get_instructions(code)
    if plan is not None:
        instructions = list(instructions)
        witnesses = plan.witnesses(code, instructions)
    events = {}
    first_line = code.co_firstlineno
    previous = None
    for op in instructions:
        prior = witnesses.get(op.offset) if plan is not None else None
        line_offset = op.positions.lineno
        if line_offset is not None:
            line_offset -= first_line
        if op.opname in _GLOBAL_ACCESS:
            events[op.offset] = _GLOBAL_ACCESS[op.opname], op.argval, None, prior, filename, line_offset
        elif op.opname in _ATTR_ACCESS and previous is not None:
            # At a jump target the receiver could have come from a different branch.
            receiver = None if op.is_jump_target else _receiver(previous, argument)
            if receiver:
                events[op.offset] = _ATTR_ACCESS[op.opname], op.argval, receiver, prior, filename, line_offset
        if prior is not None and op.offset not in events:
            events[op.offset] = True, None, None, prior, filename, line_offset
        previous = op
    return events
