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


def operations(code, argument):
    """Map instruction offsets to reads and writes with a known receiver."""
    events = {}
    previous = None
    for op in dis.get_instructions(code):
        if op.opname in ("LOAD_GLOBAL", "STORE_GLOBAL", "DELETE_GLOBAL"):
            events[op.offset] = op.opname == "LOAD_GLOBAL", op.argval, None
        elif op.opname in ("LOAD_ATTR", "STORE_ATTR", "DELETE_ATTR") and previous is not None:
            # At a jump target the receiver could have come from a different branch.
            receiver = None if op.is_jump_target else _receiver(previous, argument)
            if receiver:
                events[op.offset] = op.opname == "LOAD_ATTR", op.argval, receiver
        previous = op
    return events
