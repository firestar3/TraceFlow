"""Find project functions and the subset that can read a changed setting."""

import sys
from collections import defaultdict
from types import FunctionType, ModuleType

from .instructions import access_flags


def _functions(space, fixture_type):
    for value in space.values():
        takes_class = type(value) is classmethod
        if takes_class or type(value) is staticmethod:
            value = value.__func__
        if type(value) is fixture_type:
            value = vars(value).get("__wrapped__")
        elif fixture_type is None and type(value) is FunctionType and hasattr(value, "__pytest_wrapped__"):
            value = getattr(value, "__wrapped__", None)
        if type(value) is FunctionType:
            yield value, takes_class


class AccessIndex:
    def __init__(self, codes):
        self.codes = codes
        self.receivers = {}
        self.split = set()
        self.class_names = {}
        self.pending = defaultdict(set)
        self.loads = defaultdict(set)

    def functions(self, state):
        fixtures = sys.modules.get("_pytest.fixtures")
        fixture_type = vars(fixtures).get("FixtureFunctionDefinition") if type(fixtures) is ModuleType else None
        for kind, prefix, space in state.spaces():
            if kind == "class":
                owner = id(state.namespaces[prefix]())
                self.class_names[owner] = prefix if owner not in self.class_names else None
            for func, takes_class in _functions(space, fixture_type):
                yield func, takes_class or (kind == "class" and func.__code__.co_name == "__new__")

    def add(self, func, takes_class, modules, spaces):
        """Index possible readers and return whether this function can write."""
        original = func.__globals__
        identity = id(original)
        space = spaces.get(identity)
        if space is None:
            space = original
            if any(type(k) is not str for k in dict.keys(space)):
                space = {k: v for k, v in dict.items(space) if type(k) is str}
            spaces[identity] = space
        module = dict.get(space, "__name__")
        if type(module) is not str or module not in modules:
            return False
        code = func.__code__
        key = id(code)
        if takes_class and code.co_argcount:
            self.receivers[key] = code.co_varnames[0]
        globals_read, attributes_read, module_access, writes, split = access_flags(func, takes_class, modules, space)
        if split:
            self.split.add(key)
        if globals_read:
            self.pending["global", module].add(key)
        if attributes_read:
            self.pending["class", None].add(key)
            if module_access:
                self.pending["module", None].add(key)
        return writes

    def _lookup(self, kind, scope, name):
        # Build the reverse lookup only once a change survives teardown.
        pending = self.pending.pop((kind, scope), None)
        if pending:
            prefix = scope + "." if scope is not None else ""
            for key in pending:
                for attr in self.codes[key].co_names:
                    self.loads[kind, prefix + attr].add(key)
        return self.loads.get((kind, name), ())

    def readers(self, kind, name):
        """Separate direct global readers from readers shared by attribute name."""
        scope, _, attr = name.rpartition(".")
        if kind == "class":
            return (), self._lookup("class", None, attr)
        imported = self._lookup("module", None, attr)
        if kind == "process":
            return (), imported
        return self._lookup("global", scope, name), imported
