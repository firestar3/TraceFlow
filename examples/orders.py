"""Run with --uncached to repeat the same lookup for every order."""

import sys
from functools import lru_cache


def lookup_price(product):
    return {"notebook": 450, "pen": 120}[product]


def total(orders, price):
    return sum(price(product) * quantity for product, quantity in orders)


if __name__ == "__main__":
    orders = [("notebook", 1)] * 101
    price = lookup_price if "--uncached" in sys.argv else lru_cache()(lookup_price)
    print(total(orders, price))
