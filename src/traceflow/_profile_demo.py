"""A repeatable checkout workload for traceflow --profile --demo."""

from time import sleep


def fetch_price():
    sleep(0.018)


def reserve_stock():
    sleep(0.008)


def price_items():
    for _ in range(3):
        fetch_price()
        reserve_stock()


def shipping_quote():
    sleep(0.025)


def authorize():
    sleep(0.014)


def send_receipt():
    sleep(0.006)


def charge():
    authorize()
    send_receipt()


def checkout():
    price_items()
    shipping_quote()
    charge()


if __name__ == "__main__":
    for _ in range(6):
        checkout()
