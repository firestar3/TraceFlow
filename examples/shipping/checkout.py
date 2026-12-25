from pricing import delivery_fee


def test_standard_delivery():
    assert delivery_fee() == 5
