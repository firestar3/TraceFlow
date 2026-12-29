"""Identify simple binding operations in CPython code monitored by Why."""

import dis

_CACHE = bytes([dis.opmap.get("CACHE", 0)])
_GLOBAL_ATTR = bytes([dis.opmap["LOAD_GLOBAL"], dis.opmap["LOAD_ATTR"]])
_GLOBAL_SET = bytes([dis.opmap["LOAD_GLOBAL"], dis.opmap["STORE_ATTR"]])
_GLOBAL_DEL = bytes([dis.opmap["LOAD_GLOBAL"], dis.opmap["DELETE_ATTR"]])


def access_flags(func, class_method):
    """Screen for potential reads and writes without disassembling unused code."""
    code = func.__code__
    opcodes = code.co_code[::2]
    globals_read = dis.opmap["LOAD_GLOBAL"] in opcodes
    writes = dis.opmap["STORE_GLOBAL"] in opcodes or dis.opmap["DELETE_GLOBAL"] in opcodes
    attributes_read = False
    if class_method:
        attributes_read = dis.opmap["LOAD_ATTR"] in opcodes
        writes |= dis.opmap["STORE_ATTR"] in opcodes or dis.opmap["DELETE_ATTR"] in opcodes
    elif globals_read:
        # CPython inserts inline caches between a global load and its attribute access.
        direct = opcodes.replace(_CACHE, b"")
        attributes_read = _GLOBAL_ATTR in direct
        if _GLOBAL_SET in direct or _GLOBAL_DEL in direct:
            writes |= any(type(dict.get(func.__globals__, name)) is type for name in code.co_names)
    return globals_read, attributes_read, writes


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


def _line_witnesses(instructions):
    """Recover global reads hidden by line coverage only on an unbroken path."""
    jumps = {}
    for op in instructions:
        if op.opcode in dis.hasjrel:
            jumps.setdefault(op.argval, set()).add(op.positions.lineno)
    witnesses = {}
    pending = []
    after_resume = False
    for op in instructions:
        masked = after_resume or op.starts_line
        after_resume = op.opname == "RESUME"
        if op.is_jump_target or after_resume:
            pending.clear()
            masked = masked or jumps.get(op.offset) != {op.positions.lineno}
        if pending and (not masked or op.opname in ("RETURN_VALUE", "RETURN_CONST")):
            witnesses[op.offset] = pending
            pending = []
        if masked and op.opname == "LOAD_GLOBAL" and op.positions.lineno is not None:
            pending.append((op.argval, op.positions.lineno))
    return witnesses


def operations(code, argument, line_events=False):
    """Map instruction offsets to reads and writes with a known receiver."""
    instructions = dis.get_instructions(code)
    if line_events:
        instructions = list(instructions)
        witnesses = _line_witnesses(instructions)
    events = {}
    previous = None
    for op in instructions:
        prior = witnesses.get(op.offset) if line_events else None
        if op.opname in ("LOAD_GLOBAL", "STORE_GLOBAL", "DELETE_GLOBAL"):
            events[op.offset] = op.opname == "LOAD_GLOBAL", op.argval, None, prior
        elif op.opname in ("LOAD_ATTR", "STORE_ATTR", "DELETE_ATTR") and previous is not None:
            # At a jump target the receiver could have come from a different branch.
            receiver = None if op.is_jump_target else _receiver(previous, argument)
            if receiver:
                events[op.offset] = op.opname == "LOAD_ATTR", op.argval, receiver, prior
        if prior is not None and op.offset not in events:
            events[op.offset] = True, None, None, prior
        previous = op
    return events
