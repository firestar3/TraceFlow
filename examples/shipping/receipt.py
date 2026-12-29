"""A second test that expects the standard fee."""

from pricing import delivery_fee


def test_receipt_total():
    subtotal = 25
    assert subtotal + delivery_fee() == 30
