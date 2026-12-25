"""Select one of these tests before checkout.py to see the effect of cleanup."""

import os

import pytest
from pricing import delivery_fee


@pytest.fixture
def launch_promo():
    os.environ["TF_DEMO_PROMO"] = "active"


def test_launch_day(launch_promo):
    assert delivery_fee() == 0


def test_with_cleanup(monkeypatch):
    monkeypatch.setenv("TF_DEMO_PROMO", "active")
    assert delivery_fee() == 0
