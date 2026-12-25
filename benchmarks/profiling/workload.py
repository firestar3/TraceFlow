"""Deterministic loops and a slow lookup. No external services."""

import time


def price(item):
    return (item * 17 + 3) % 101


def subtotal(size):
    result = 0
    for i in range(size):
        result += price(i)
    return result


def lookup():
    time.sleep(0.015)
    return 7


def cpu():
    total = 0
    for i in range(250000):
        total += price(i)
    return total


def waiting():
    total = 0
    for _ in range(16):
        total += subtotal(1000) + lookup()
    return total


def calculate_tax(value):
    for factor in range(1, 90):
        value = (value * 11 + factor) % 103
    return value


def compute():
    total = 0
    for i in range(50000):
        total += calculate_tax(i)
    return total
