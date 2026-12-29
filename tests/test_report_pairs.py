"""Exercise collision handling and cleanup for both pytest report formats."""

import hashlib
import json
import os
import pkgutil
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from traceflow._report import render_html, render_json
from traceflow._reports import write_pair
from traceflow._why.report import save


class ReportPairTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def assert_pair(self, page, html, payload):
        for path, text in ((page, html), (page.with_suffix(".json"), payload)):
            self.assertEqual(path.read_bytes(), text.replace("\n", os.linesep).encode("utf-8"))

    def test_why_preserves_html_escaping_and_json_newline(self):
        report = {"test": {"id": "abc", "name": "λ</script>"}}
        page = save(self.root / "nested", report)
        self.assertEqual(page, self.root / "nested" / "why-abc.html")
        template = pkgutil.get_data("traceflow._why", "report.html").decode("utf-8")
        payload = json.dumps(report, indent=2)
        self.assert_pair(page, template.replace("{{data}}", payload.replace("<", r"\u003c")), payload + "\n")

    def test_call_report_preserves_title_and_json_without_newline(self):
        try:
            from traceflow.pytest_plugin import _save
        except ModuleNotFoundError as error:
            if error.name != "pytest":
                raise
            self.skipTest("requires pytest")
        item = SimpleNamespace(originalname="test price", nodeid="test.py::test price[private]")
        recording = SimpleNamespace(calls=[], truncated=True, interrupted=True)
        title = "test_price-" + hashlib.sha256(item.nodeid.encode("utf-8")).hexdigest()[:12]
        page = _save(self.root, item, recording)
        self.assertEqual(page.name, title + ".html")
        self.assert_pair(page, render_html(title, [], True, incomplete=True),
                         render_json(title, [], True, incomplete=True))

    def test_existing_files_in_either_format_reserve_the_stem(self):
        earlier = write_pair(self.root, "case", "earlier", "{}")
        for name in ("case-2.html", "case-3.json"):
            (self.root / name).write_bytes(b"keep")
        page = write_pair(self.root, "case", "café\n", '"λ"')
        self.assertEqual(page.name, "case-4.html")
        self.assert_pair(page, "café\n", '"λ"')
        self.assert_pair(earlier, "earlier", "{}")
        for name in ("case-2.html", "case-3.json"):
            self.assertEqual((self.root / name).read_bytes(), b"keep")
        self.assertEqual(len(list(self.root.iterdir())), 6)

    def test_dangling_links_reserve_a_stem_in_either_format(self):
        missing = self.root / "missing"
        links = [self.root / "case.html", self.root / "case-2.json"]
        try:
            for link in links:
                link.symlink_to(missing)
        except (OSError, NotImplementedError):
            if os.name != "nt":
                raise
            # Windows can deny symlink creation. Model occupied names with absent targets.
            with patch.object(os.path, "lexists", side_effect=links.__contains__):
                page = write_pair(self.root, "case", "page", "{}")
        else:
            page = write_pair(self.root, "case", "page", "{}")
            self.assertTrue(all(link.is_symlink() for link in links))
            self.assertEqual(len(list(self.root.iterdir())), 4)
        self.assertEqual(page.name, "case-3.html")
        self.assertFalse(missing.exists())
        self.assert_pair(page, "page", "{}")

    def test_json_collision_after_html_creation_retries_the_pair(self):
        original = Path.open
        other = self.root / "case.json"

        def race(path, *args, **kwargs):
            if path == other:
                with original(other, "xb") as stream:
                    stream.write(b"keep")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", race):
            page = write_pair(self.root, "case", "page", "{}")
        self.assertEqual(other.read_bytes(), b"keep")
        self.assertFalse((self.root / "case.html").exists())
        self.assertEqual(page.name, "case-2.html")
        self.assert_pair(page, "page", "{}")

    def test_failed_second_open_releases_first_name(self):
        original = Path.open

        def deny_json(path, *args, **kwargs):
            if path.suffix == ".json":
                raise PermissionError("denied")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", deny_json), self.assertRaisesRegex(PermissionError, "denied"):
            write_pair(self.root, "case", "page", "{}")
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(write_pair(self.root, "case", "page", "{}").name, "case.html")

    def test_either_write_can_fail_without_leaving_a_partial_pair(self):
        for html, payload in (("\ud800", "{}"), ("page", "\ud800")):
            with self.assertRaises(UnicodeEncodeError):
                write_pair(self.root, "case", html, payload)
            self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_close_preserves_a_replacement_file(self):
        original = Path.open
        replacement = self.root / "replacement"
        replacement.write_bytes(b"keep")

        @contextmanager
        def fail_on_close(path, *args, **kwargs):
            with original(path, *args, **kwargs) as stream:
                yield stream
            if path.suffix == ".html":
                replacement.replace(path)
                raise OSError("flush failed")

        with patch.object(Path, "open", fail_on_close), self.assertRaisesRegex(OSError, "flush failed"):
            write_pair(self.root, "case", "page", "{}")
        self.assertEqual((self.root / "case.html").read_bytes(), b"keep")
        self.assertFalse((self.root / "case.json").exists())
