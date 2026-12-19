import io
import logging
import tempfile
import unittest
import warnings
from contextlib import redirect_stdout
from pathlib import Path

from traceflow import watch, watch_block


class ExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_warn_once_per_failure_and_resume_after_recovery(self):
        path = self.root / "missing" / "trace.log"

        @watch(export_path=path, track_time=False)
        def echo(value):
            return value

        with warnings.catch_warnings(record=True) as caught, redirect_stdout(io.StringIO()) as out:
            warnings.simplefilter("always")
            self.assertEqual(echo("private"), "private")
            echo("private")
            self.assertEqual(len(caught), 1)
            self.assertIsInstance(caught[0].message, RuntimeWarning)
            self.assertIn(path.name, str(caught[0].message))
            self.assertNotIn("private", str(caught[0].message))
            self.assertEqual(out.getvalue(), "")

            path.parent.mkdir()
            echo("é")
            echo(42)
            self.assertEqual(path.read_text(encoding="utf-8").splitlines(), [
                "echo(value='é')", "└── return 'é'", "echo(value=42)", "└── return 42",
            ])
            path.parent.rename(self.root / "saved")
            echo("private")
            self.assertEqual(len(caught), 2)

    def test_block_warns_for_directory_without_disclosing_trace_data(self):
        block = watch_block("private", export_path=self.root, export_json=True,
                            capture_prints=True, thread_safe=True)
        with warnings.catch_warnings(record=True) as caught, redirect_stdout(io.StringIO()) as out:
            warnings.simplefilter("always")
            for _ in range(2):
                with block:
                    print("private")
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(len(caught), 1)
        self.assertIsInstance(caught[0].message, RuntimeWarning)
        self.assertIn(self.root.name, str(caught[0].message))
        self.assertNotIn("private", str(caught[0].message))

    def test_warnings_as_errors_preserve_results_and_original_exceptions(self):
        @watch(export_path=self.root)
        def succeed():
            return 42

        @watch(export_path=self.root, export_json=True)
        def fail(exc):
            raise exc

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            self.assertEqual(succeed(), 42)
            error = LookupError("original")
            with self.assertRaises(LookupError) as caught:
                fail(error)
            self.assertIs(caught.exception, error)
            with self.assertRaises(LookupError) as caught:
                with watch_block("step", export_path=self.root, export_json=True):
                    raise error
            self.assertIs(caught.exception, error)

    def test_logger_takes_precedence_over_export(self):
        stream = io.StringIO()
        logger = logging.Logger("test")
        logger.addHandler(logging.StreamHandler(stream))
        options = dict(export_path=self.root, logger=logger, track_time=False)

        @watch(**options)
        def work():
            return 1

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with watch_block("step", **options):
                work()
        self.assertEqual(caught, [])
        self.assertEqual(stream.getvalue().splitlines(), [
            "step", "├── work()", "│   └── return 1", "└── done",
        ])
