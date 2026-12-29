"""Module selection and recording across namespaces with the same setting name."""

import sys
import unittest
from pathlib import Path
from types import FunctionType, ModuleType
from unittest.mock import patch

from traceflow._why.model import Sources
from traceflow._why.model import Test as RecordedTest
from traceflow._why.monitor import Monitor
from traceflow._why.state import State

rate = east = west = Retail = Trade = None


def direct():
    return rate


def imported(local):
    return east.rate if local else west.rate


def classified(local):
    return Retail.rate if local else Trade.rate


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        registry = patch.dict(sys.modules)
        registry.start()
        self.addCleanup(registry.stop)
        self.sources = Sources(Path(__file__).parent)
        self.test = RecordedTest("writer", {"order": 1})

    def module(self, name):
        module = sys.modules[name] = ModuleType(name)
        module.__file__ = __file__
        module.rate = 1
        return module

    def test_exact_packages_and_late_submodules_exclude_similarly_named_neighbors(self):
        self.module("shop")
        self.module("shopping")
        self.module("shop.east")
        self.module("api.pricing")
        self.module("api.pricing_old")
        state = State(self.sources, ["shop", "api.pricing", "shop"])
        self.assertEqual(set(state.module_classes), {"shop", "shop.east", "api.pricing"})
        late = self.module("api.pricing.retail")
        other = self.module("api.pricing_old.retail")
        self.assertFalse(state.advance(self.test, {}))
        late.rate = other.rate = 2
        self.assertTrue(state.advance(self.test, {}))
        self.assertEqual(set(state.changes), {("global", "api.pricing.retail.rate")})

    @unittest.skipUnless(hasattr(sys, "monitoring"), "requires local monitoring")
    def test_shared_reader_sets_preserve_each_modules_and_classes_first_read(self):
        east = self.module("shop.east")
        west = self.module("shop.west")
        client = self.module("shop.client")
        client.east, client.west = east, west
        for module in (east, west):
            module.direct = FunctionType(direct.__code__, vars(module))
        client.Retail = type("Retail", (), {"__module__": client.__name__, "rate": 1})
        client.Trade = type("Trade", (), {"__module__": client.__name__, "rate": 1})
        client.imported = FunctionType(imported.__code__, vars(client))
        client.classified = FunctionType(classified.__code__, vars(client))
        state = State(self.sources, ["shop"])
        monitor = Monitor(state)
        monitor.install()
        self.addCleanup(monitor.close)
        if monitor.tool is None:
            self.skipTest("monitoring slots busy")
        east.rate, west.rate = 2, 3
        client.Retail.rate, client.Trade.rate = 4, 5
        self.assertTrue(state.advance(self.test, {}))
        monitor.begin()
        for _ in range(8):
            self.assertEqual(client.imported(True), 2)
            self.assertEqual(client.classified(True), 4)
        self.assertEqual(set(monitor.reads), {
            ("global", "shop.east.rate"), ("class", "shop.client.Retail.rate"),
        })
        self.assertEqual(client.imported(False), 3)
        self.assertEqual(client.classified(False), 5)
        self.assertEqual(set(monitor.reads), set(state.changes))
        monitor.active = False
        west.rate = 1
        state.advance(self.test, {})
        monitor.begin()
        self.assertEqual(west.direct(), 1)
        self.assertEqual(east.direct(), 2)
        self.assertEqual(set(monitor.reads), {("global", "shop.east.rate")})
        self.assertFalse(state.limits)
