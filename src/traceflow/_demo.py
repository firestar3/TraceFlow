"""A checkout with a cache miss. Run with python -m traceflow --demo."""

import time


def read_cache(sku):
    return {"pen": 250, "card": 350}[sku]


def fetch_price(sku):
    time.sleep(0.025)  # Simulate one trip to a remote catalog.
    return {"notebook": 1250}[sku]


def unit_price(sku):
    try:
        return read_cache(sku)
    except KeyError:
        return fetch_price(sku)


def subtotal(items):
    total = 0
    for sku, count in items:
        total += unit_price(sku) * count
    return total


def shipping(amount):
    time.sleep(0.006)
    return 0 if amount >= 2500 else 495


def checkout(items):
    amount = subtotal(items)
    return amount + shipping(amount)


if __name__ == "__main__":
    checkout([("pen", 2), ("notebook", 1), ("card", 1)])
