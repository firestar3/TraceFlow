import asyncio
import contextvars
import io
import json
import sys
import unittest
from contextlib import redirect_stdout

from traceflow import watch, watch_block


class DecoratorAuditTests(unittest.TestCase):
    def test_mixed_calls_keep_signature_order_defaults_and_nested_masks(self):
        @watch(export_json=True, mask_args=["key", "token"], track_return=False)
        def fetch(user, page=1, *, key, debug=False, **options):
            return user, page, key, debug, options

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(fetch("ann", token="secret", key="private"),
                             ("ann", 1, "private", False, {"token": "secret"}))
            fetch(debug=True, page=3, key="private", user="bob")
        self.assertNotIn("secret", output.getvalue())
        self.assertNotIn("private", output.getvalue())
        first, second = (json.loads(line)["args"] for line in output.getvalue().splitlines())
        self.assertEqual(list(first), ["user", "page", "key", "debug", "options"])
        self.assertEqual(first, {"user": "'ann'", "page": "1", "key": "***",
                                 "debug": "False", "options": "{'token': '***'}"})
        self.assertEqual(second, {"user": "'bob'", "page": "3", "key": "***",
                                  "debug": "True", "options": "{}"})

    def test_invalid_mixed_calls_hide_all_arguments_and_keep_type_errors(self):
        @watch(export_json=True, mask_args=["key"])
        def fetch(user, *, key):
            return user

        with redirect_stdout(io.StringIO()) as output:
            for args, kwargs in [
                (("secret",), {"key": "secret", "user": "secret"}),
                (("secret", "secret"), {"key": "secret"}),
                (("secret",), {}),
                (("secret",), {"key": "secret", "other": "secret"}),
            ]:
                with self.assertRaises(TypeError):
                    fetch(*args, **kwargs)
        for line in output.getvalue().splitlines():
            record = json.loads(line)
            self.assertEqual(record["exception"], "TypeError")
            self.assertEqual(set(record["args"].values()), {"***"})

    def test_small_limits_bound_both_values_and_results(self):
        for limit in (1, 2, 3, 4):
            @watch(export_json=True, truncate_len=limit)
            def echo(value):
                return value

            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(echo("long string"), "long string")
            row = json.loads(output.getvalue())
            self.assertEqual(len(row["args"]["value"]), limit)
            self.assertEqual(row["args"]["value"], row["return"])

    def test_exact_positional_binding_preserves_masks_defaults_and_keywords(self):
        @watch(export_json=True, mask_args=["token"], track_return=False)
        def check(user, token="secret"):
            return user, token

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(check(1, "secret"), (1, "secret"))
            self.assertEqual(check(2), (2, "secret"))
            self.assertEqual(check(token="secret", user=3), (3, "secret"))
        self.assertNotIn("secret", output.getvalue())
        rows = [json.loads(line)["args"] for line in output.getvalue().splitlines()]
        self.assertEqual(rows, [{"user": str(i), "token": "***"} for i in range(1, 4)])

    def test_child_task_started_after_parent_exit_retains_its_own_output(self):
        @watch(export_json=True, max_depth=1, capture_prints=True)
        async def delayed():
            print("child")
            return 42

        @watch(export_json=True, track_return=False)
        async def start():
            return asyncio.create_task(delayed())

        async def run():
            task = await start()
            return await task

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(asyncio.run(run()), 42)
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([(r["name"], r["depth"]) for r in rows], [("start", 0), ("delayed", 0)])
        self.assertEqual(rows[1]["prints"], ["child"])

    def test_copied_context_skips_closed_blocks_and_finds_still_active_parent(self):
        @watch(export_json=True)
        def work():
            return 1

        block = watch_block("group", export_json=True, capture_prints=True, thread_safe=True)
        with redirect_stdout(io.StringIO()) as output:
            with block:
                with block:
                    ctx = contextvars.copy_context()
                ctx.run(print, "outer")
                ctx.run(work)
                self.assertEqual(output.getvalue(), "")
            ctx.run(work)
            with block:
                ctx.run(print, "outside")
                print("unrelated")
        inner, child, outer, independent, standalone, unrelated = output.getvalue().splitlines()
        self.assertEqual(json.loads(inner)["prints"], [])
        self.assertEqual(json.loads(child)["depth"], 1)
        self.assertEqual(json.loads(outer)["prints"], ["outer"])
        self.assertEqual(json.loads(independent)["depth"], 0)
        self.assertEqual(standalone, "outside")
        self.assertEqual(json.loads(unrelated)["prints"], ["unrelated"])

    def test_fragmented_prints_keep_empty_lines_and_partial_tails(self):
        block = watch_block("lines", capture_prints=True, export_json=True)
        with redirect_stdout(io.StringIO()) as output, block:
            for _ in range(1000):
                sys.stdout.write("piece")
            sys.stdout.write("\n\ntwo\nend")
            sys.stdout.write("")
        self.assertEqual(json.loads(output.getvalue())["prints"], ["piece" * 1000, "", "two", "end"])

    def test_variable_tracking_respects_existing_trace_callbacks(self):
        @watch(track_vars=True)
        def sync():
            return sys.gettrace()

        @watch(track_vars=True)
        async def asynchronous():
            await asyncio.sleep(0)
            return sys.gettrace()

        recorded = []

        def local(frame, event, arg):
            if event == "return":
                recorded.append(frame.f_code.co_name)
            return local

        def existing(frame, event, arg):
            if frame.f_code in (sync.__wrapped__.__code__, asynchronous.__wrapped__.__code__):
                return local
            return None

        previous = sys.gettrace()
        try:
            sys.settrace(existing)
            with redirect_stdout(io.StringIO()):
                self.assertIs(sync(), existing)
                self.assertIs(asyncio.run(asynchronous()), existing)
            self.assertIs(sys.gettrace(), existing)
        finally:
            sys.settrace(previous)
        self.assertIn("sync", recorded)
        self.assertIn("asynchronous", recorded)

    def test_variable_tracking_leaves_a_replacement_hook_installed(self):
        def replacement(frame, event, arg):
            return None

        @watch(track_vars=True)
        def install():
            sys.settrace(replacement)

        @watch(track_vars=True)
        async def install_async():
            sys.settrace(replacement)

        previous = sys.gettrace()
        try:
            with redirect_stdout(io.StringIO()):
                sys.settrace(None)
                install()
                self.assertIs(sys.gettrace(), replacement)
                sys.settrace(None)
                asyncio.run(install_async())
                self.assertIs(sys.gettrace(), replacement)
        finally:
            sys.settrace(previous)

    def test_nested_variable_tracking_still_reports_both_functions(self):
        @watch(track_vars=True)
        def child():
            inner = 11
            return inner

        @watch(track_vars=True)
        def parent():
            outer = child()
            return outer

        previous = sys.gettrace()
        try:
            sys.settrace(None)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(parent(), 11)
            self.assertIsNone(sys.gettrace())
        finally:
            sys.settrace(previous)
        self.assertIn("inner = 11", output.getvalue())
        self.assertIn("outer = 11", output.getvalue())
