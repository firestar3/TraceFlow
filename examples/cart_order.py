"""An intentional order failure caused by state inside an object.

Run in a disposable checkout with
python -m pytest --traceflow=why --traceflow-verify --traceflow-bisect examples/cart_order.py
"""

from types import SimpleNamespace

cart = SimpleNamespace(member=False, free_delivery=False)


def test_join():
    cart.member = True


def test_standard_tax():
    assert round(40 * 0.05) == 2


def test_apply_benefits():
    cart.free_delivery = cart.member


def test_subtotal():
    assert sum([7, 3]) == 10


def test_standard_delivery():
    assert not cart.free_delivery
