"""Pytest workloads for overhead.py --readers."""

from types import CodeType, FunctionType

import pytest

SETTINGS = tuple(f"price_{i}" for i in range(64))


def build_readers():
    namespace = globals()
    namespace.update(dict.fromkeys(SETTINGS, 0))
    definitions = []
    for i in range(512):
        names = [SETTINGS[(i + j) % len(SETTINGS)] for j in range(3)]
        definitions.append(f"def read_{i}(): return {', '.join(names)}")
    module = compile("\n".join(definitions), __file__, "exec")
    for code in module.co_consts:
        if isinstance(code, CodeType):
            namespace[code.co_name] = FunctionType(code, namespace)
    return tuple(namespace[f"read_{i}"] for i in range(len(SETTINGS)))


READERS = build_readers()
regular_price = alternate_price = 0


class Pricing:
    regular = 0
    alternate = 0


def global_price(alternate):
    return alternate_price if alternate else regular_price


def class_price(alternate):
    return Pricing.alternate if alternate else Pricing.regular


@pytest.fixture(scope="module", autouse=True)
def changed_prices():
    globals().update(dict.fromkeys(SETTINGS, 1))
    yield
    globals().update(dict.fromkeys(SETTINGS, 0))


def test_change_prices():
    assert READERS[0]() == (1, 1, 1)


@pytest.mark.parametrize("repeat", range(44))
def test_overlap_once(repeat):
    for read in READERS:
        assert read() == (1, 1, 1)


@pytest.mark.parametrize("repeat", range(44))
def test_overlap_eight(repeat):
    for read in READERS:
        for _ in range(8):
            assert read() == (1, 1, 1)


@pytest.fixture(scope="module")
def conditional_prices():
    global regular_price, alternate_price
    regular_price, alternate_price = 1, 2
    Pricing.regular, Pricing.alternate = 2, 3
    yield
    regular_price = alternate_price = 0
    Pricing.regular = Pricing.alternate = 0


def test_change_conditional_prices(conditional_prices):
    assert global_price(True) == 2 and class_price(False) == 2


@pytest.mark.parametrize("repeat", range(12))
def test_global_branch(conditional_prices, repeat):
    assert sum(global_price(False) for _ in range(10_000)) == 10_000
    assert global_price(True) == 2


@pytest.mark.parametrize("repeat", range(12))
def test_class_branch(conditional_prices, repeat):
    assert sum(class_price(False) for _ in range(10_000)) == 20_000
    assert class_price(True) == 3
