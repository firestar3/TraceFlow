"""An intentionally tiny delivery policy shared by the two tests."""

import os


def delivery_fee():
    return 0 if os.getenv("TF_DEMO_PROMO") else 5
