import asyncio
import io
import logging
import sys
import tempfile
import unittest
import warnings
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from traceflow import watch, watch_block


class ExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_broken_stdout_cannot_skip_the_call_or_replace_its_exception(self):
        class BrokenPipe:
            def write(self, data):
                raise BrokenPipeError("private")

        calls = []
        error = LookupError("original")

        def work(fail):
            calls.append(fail)
            print("private", end="")
            if fail:
                raise error
            return 42

        stream = BrokenPipe()
        for buffered in (False, True):
            for as_json in (False, True):
                calls.clear()
                run = watch(work, thread_safe=buffered, export_json=as_json, capture_prints=True)
                case = self.subTest(buffered=buffered, as_json=as_json)
                with case, redirect_stdout(stream), warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter("always")
                    self.assertEqual(run(False), 42)
                    with self.assertRaises(LookupError) as raised:
                        run(True)
                    self.assertIs(raised.exception, error)
                    self.assertIs(sys.stdout, stream)
                    self.assertEqual(calls, [False, True])
                    self.assertEqual(len(caught), 1)
                    self.assertIn("stdout (BrokenPipeError)", str(caught[0].message))
                    self.assertNotIn("private", str(caught[0].message))
                    with redirect_stdout(io.StringIO()) as recovered:
                        run(False)
                    self.assertIn("42", recovered.getvalue())
                    run(False)
                    self.assertEqual(len(caught), 2)

    def test_failing_logger_keeps_async_results_and_block_errors(self):
        class Logger:
            def log(self, level, message):
                raise RuntimeError("private")

        logger = Logger()

        @watch(logger=logger)
        async def work():
            return 42

        with warnings.catch_warnings(record=True) as caught, redirect_stdout(io.StringIO()) as out:
            warnings.simplefilter("always")
            self.assertEqual(asyncio.run(work()), 42)
            error = ValueError("private")
            with self.assertRaises(ValueError) as raised, watch_block("private", logger=logger):
                raise error
            self.assertIs(raised.exception, error)
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(len(caught), 2)
            for warning in caught:
                self.assertIn("logger (RuntimeError)", str(warning.message))
                self.assertNotIn("private", str(warning.message))

    def test_closed_stream_and_broken_warning_hook_do_not_hide_the_result(self):
        @watch(track_time=False)
        def work():
            return 42

        stream = io.StringIO()
        stream.close()
        with redirect_stdout(stream), warnings.catch_warnings():
            warnings.simplefilter("always")
            with patch.object(warnings, "showwarning", side_effect=OSError("closed")):
                self.assertEqual(work(), 42)

    def test_logger_interrupts_still_propagate(self):
        class Logger:
            def log(self, level, message):
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt), watch_block("step", logger=Logger(), thread_safe=True):
            pass

    def test_ascii_stream_preserves_application_result_and_exception(self):
        error = ValueError("café")

        @watch(track_time=False)
        def echo(value):
            if value is None:
                raise error
            return value

        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding="ascii", write_through=True) as stream, redirect_stdout(stream):
            self.assertEqual(echo("café"), "café")
            with self.assertRaises(ValueError) as caught:
                echo(None)
            self.assertIs(caught.exception, error)
            self.assertEqual(raw.getvalue().decode("ascii").splitlines(), [
                r"echo(value='caf\xe9')", r"`-- return 'caf\xe9'",
                "echo(value=None)", r"`-- ValueError: caf\xe9",
            ])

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

    def test_buffered_file_reuses_handle_and_retries_after_a_failed_line(self):
        path = self.root / "buffered.log"

        @watch(thread_safe=True, export_path=path, capture_prints=True, track_time=False)
        def fetch():
            print("first")
            print("second")
            return 42

        with patch("traceflow._output.open", wraps=open) as opened:
            self.assertEqual(fetch(), 42)
        self.assertEqual(opened.call_count, 1)
        expected = ["fetch()", "│   · print: first", "│   · print: second", "└── return 42"]
        self.assertEqual(path.read_text(encoding="utf-8").splitlines(), expected)

        def retry(*args, **kwargs):
            if opened.call_count == 1:
                raise PermissionError("private")
            return open(*args, **kwargs)

        with patch("traceflow._output.open", side_effect=retry) as opened, self.assertWarns(RuntimeWarning):
            self.assertEqual(fetch(), 42)
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(path.read_text(encoding="utf-8").splitlines(), expected + expected[1:])

    def test_buffered_destinations_preserve_nested_order_and_logger_records(self):
        path = self.root / "mixed.log"
        logger = logging.getLogger(self.id())

        @watch(export_path=path, track_time=False)
        def work():
            return 42

        outer = watch_block("all", thread_safe=True, export_path=path, track_time=False)
        with self.assertLogs(logger, "DEBUG") as logs, redirect_stdout(io.StringIO()) as stdout, outer:
            with watch_block("details", logger=logger, track_time=False):
                work()
            with watch_block("screen", track_time=False):
                pass
            self.assertFalse(path.exists())
            self.assertEqual(stdout.getvalue(), "")
            self.assertFalse(logs.records)
        self.assertEqual(path.read_text(encoding="utf-8").splitlines(), [
            "all", "│   ├── work()", "│   │   └── return 42", "└── done",
        ])
        self.assertEqual([r.getMessage() for r in logs.records], ["├── details", "│   └── done"])
        self.assertEqual(stdout.getvalue().splitlines(), ["├── screen", "│   └── done"])

    def test_bad_line_does_not_drop_the_rest_of_a_buffered_file(self):
        path = self.root / "output.log"
        block = watch_block("step", export_path=path, capture_prints=True,
                            thread_safe=True, track_time=False)
        with self.assertWarnsRegex(RuntimeWarning, "UnicodeEncodeError"), block:
            print("before")
            print("bad surrogate \ud800")
            print("after")
        self.assertEqual(path.read_text(encoding="utf-8").splitlines(), [
            "step", "│   · print: before", "│   · print: after", "└── done",
        ])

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

    def test_unprintable_export_path_warns_once_and_keeps_the_result(self):
        class Destination:
            def __fspath__(self):
                raise PermissionError("denied")

            def __str__(self):
                raise RuntimeError("unprintable")

        @watch(export_path=Destination())
        def fetch():
            return 42

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.assertEqual(fetch(), 42)
        self.assertEqual(len(caught), 1)
        self.assertIn("<export path> (PermissionError)", str(caught[0].message))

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
            block = watch_block("step", export_path=self.root, export_json=True)
            with self.assertRaises(LookupError) as caught, block:
                raise error
            self.assertIs(caught.exception, error)

    def test_logger_takes_precedence_over_export(self):
        logger = logging.getLogger(self.id())
        options = {"export_path": self.root, "logger": logger, "track_time": False}

        @watch(**options)
        def work():
            return 1

        with warnings.catch_warnings(record=True) as caught, self.assertLogs(logger, "DEBUG") as logs:
            warnings.simplefilter("always")
            with watch_block("step", **options):
                work()
        self.assertEqual(caught, [])
        self.assertEqual([record.getMessage() for record in logs.records], [
            "step", "├── work()", "│   └── return 1", "└── done",
        ])
