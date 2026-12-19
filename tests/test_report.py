"""The offline report must round-trip trace metadata as data, never markup."""

import json
import unittest
from html.parser import HTMLParser

from traceflow._collector import Call
from traceflow._report import render_html


class ReportParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.assets = []
        self.data = ""
        self.in_data = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.assets.extend(value for key, value in attrs if key in ("src", "href"))
        if tag == "script" and dict(attrs).get("type") == "application/json":
            self.in_data = True

    def handle_data(self, data):
        if self.in_data:
            self.data += data

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_data = False


class ReportTests(unittest.TestCase):
    def test_empty_report_is_self_contained(self):
        report = ReportParser(render_html("main.py", []))
        self.assertEqual(report.assets, [])
        self.assertEqual(json.loads(report.data), {
            "title": "main.py", "calls": [], "truncated": False,
        })

    def test_metadata_cannot_close_the_data_element(self):
        text = '</ScRiPt><img src="unexpected">&\n{{trace}}\u2028λ'
        call = Call(text, text, 42, 0, 2.5, 2.5, text)
        report = ReportParser(render_html(text, [call], truncated=True))
        self.assertNotIn("img", report.tags)
        self.assertEqual(report.assets, [])
        data = json.loads(report.data)
        self.assertEqual(data["title"], text)
        self.assertTrue(data["truncated"])
        self.assertEqual(data["calls"], [{
            "name": text, "source": text + ":42", "depth": 0,
            "total": 2.5, "self": 2.5, "error": text,
        }])

    def test_deep_trace_stays_flat_and_only_exports_expected_fields(self):
        calls = [Call("fib", "main.py", 1, depth) for depth in range(2000)]
        calls[0].secret = "sensitive value"
        html = render_html("main.py", calls)
        self.assertNotIn("sensitive value", html)
        data = json.loads(ReportParser(html).data)
        self.assertEqual([c["depth"] for c in data["calls"]], list(range(2000)))
