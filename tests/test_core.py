import asyncio
import inspect
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from dataclasses import dataclass
from functools import partial, wraps

from traceflow import watch, watch_block, watch_class


def records(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines()]


class WatchTests(unittest.TestCase):
    def test_partial_binds_the_remaining_arguments_and_tracks_the_original_frame(self):
        def lookup(region, token, count=1):
            total = count + 1
            return region, token, total

        query = watch(partial(lookup, "west"), mask_args=["token"], track_vars=True,
                      track_time=False, track_return=False)
        self.assertEqual(query.__name__, "lookup")
        self.assertEqual(list(inspect.signature(query).parameters), ["token", "count"])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(query("private", count=2), ("west", "private", 3))
        text = output.getvalue()
        self.assertTrue(text.startswith("lookup(token=***, count=2)"))
        self.assertIn("total = 3", text)
        self.assertNotIn("private", text)

    def test_partial_masks_a_prebound_argument_in_a_renamed_wrapper(self):
        def lookup(token, key):
            return key, token

        @wraps(lookup)
        def wrapped(credential, key):
            credential = credential.strip()
            return lookup(credential, key)

        query = watch(partial(wrapped, " private "), mask_args=["token"],
                      track_vars=True, track_return=False)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(query("a"), ("a", "private"))
        self.assertIn("key='a'", output.getvalue())
        self.assertNotIn("private", output.getvalue())

    def test_callable_instance_keeps_its_signature_and_original_exception(self):
        error = LookupError("missing")

        class Lookup:
            def __call__(self, key, *, token):
                if key is None:
                    raise error
                return key

        lookup = watch(Lookup(), export_json=True, mask_args=["token"])
        self.assertEqual(lookup.__name__, "Lookup")
        self.assertEqual(list(inspect.signature(lookup).parameters), ["key", "token"])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(lookup("a", token="private"), "a")
            with self.assertRaises(LookupError) as caught:
                lookup(None, token="private")
        self.assertIs(caught.exception, error)
        first, second = records(output)
        self.assertEqual(first["name"], "Lookup")
        self.assertEqual(first["args"], {"key": "'a'", "token": "***"})
        self.assertEqual(second["exception"], "LookupError")
        self.assertNotIn("private", output.getvalue())

    def test_async_callable_and_partial_finish_the_trace_after_await(self):
        class Lookup:
            async def __call__(self, key, *, token):
                await asyncio.sleep(0)
                result = key.upper()
                return result

        for target, kwargs in ((Lookup(), {"token": "private"}), (partial(Lookup(), token="private"), {})):
            lookup = watch(target, mask_args=["token"], track_vars=True)
            self.assertTrue(inspect.iscoroutinefunction(lookup))
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(asyncio.run(lookup("a", **kwargs)), "A")
            self.assertIn("result = 'A'", output.getvalue())
            self.assertIn("return 'A'", output.getvalue())
            self.assertNotIn("private", output.getvalue())

    def test_variable_tracking_ignores_non_string_local_keys(self):
        @watch(track_vars=True)
        def calculate(value):
            locals()[42] = "not a variable"
            result = value + 1
            return result

        previous = sys.gettrace()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(calculate(1), 2)
        self.assertIs(sys.gettrace(), previous)
        self.assertIn("result = 2", output.getvalue())
        self.assertNotIn("not a variable", output.getvalue())

    def test_decorator_and_block_keep_distinct_text_and_json_formats(self):
        for as_json in (False, True):
            options = {"track_time": False, "export_json": as_json}

            @watch(assert_return=lambda result: result > 0, track_return=False, **options)
            def count(n=0):
                return n

            with redirect_stdout(io.StringIO()) as output, watch_block(42, **options):
                self.assertEqual(count(), 0)

            if as_json:
                call, block = records(output)
                for row in (call, block):
                    self.assertIsInstance(row.pop("timestamp"), str)
                    self.assertIsInstance(row.pop("thread_id"), int)
                self.assertEqual(call, {
                    "name": "count", "args": {"n": "0"}, "depth": 1,
                    "return": "<hidden>", "assert_return_failed": True,
                })
                self.assertEqual(block, {"name": 42, "args": {}, "depth": 0})
            else:
                self.assertEqual(output.getvalue().splitlines(), [
                    "42", "├── count(n=0)", "│   │   · [WARNING] assert_return failed",
                    "│   └── return <hidden>", "└── done",
                ])

    def test_masking_does_not_touch_original_kwargs(self):
        @watch(export_json=True, mask_args=["password", "token"], track_return=False)
        def login(password, **options):
            return password, options

        with redirect_stdout(io.StringIO()) as output:
            result = login("secret1", token="secret2", user="ann")
        self.assertEqual(result, ("secret1", {"token": "secret2", "user": "ann"}))
        self.assertNotIn("secret", output.getvalue())
        record, = records(output)
        self.assertEqual(record["args"]["password"], "***")
        self.assertIn("***", record["args"]["options"])
        self.assertIn("ann", record["args"]["options"])
        self.assertEqual(record["return"], "<hidden>")

    def test_failed_binding_masks_positional_and_variadic_arguments(self):
        @watch(mask_args=["password", "extras"])
        def login(password, user, **extras):
            pass

        with redirect_stdout(io.StringIO()) as output, self.assertRaises(TypeError):
            login("secret1", token="secret2")
        self.assertNotIn("secret", output.getvalue())
        self.assertIn("TypeError", output.getvalue())

    def test_masked_locals_and_kwargs_stay_masked_after_changes(self):
        @watch(mask_args=["password", "token"], track_vars=True)
        def login(password, **options):
            password = "secret2"
            options["other"] = 2
            return password == "secret2"

        with redirect_stdout(io.StringIO()) as output:
            self.assertTrue(login("secret1", token="secret3"))
        self.assertNotIn("secret", output.getvalue())
        self.assertIn("other", output.getvalue())

    def test_wrapper_masks_variadic_locals_after_changes(self):
        def login(password, other=0):
            return password, other

        @watch(mask_args=["password"], track_vars=True, track_return=False)
        @wraps(login)
        def wrapper(*values, **options):
            if values:
                values += (42,)
            else:
                options["other"] = 42
            return login(*values, **options)

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(wrapper("secret-one"), ("secret-one", 42))
            self.assertEqual(wrapper(password="secret-two"), ("secret-two", 42))
        self.assertNotIn("secret", output.getvalue())
        self.assertIn("other", output.getvalue())

    def test_wrapper_masks_renamed_positional_parameters(self):
        def login(password):
            return password

        @watch(mask_args=["password"], track_vars=True, track_return=False)
        @wraps(login)
        def wrapper(value):
            value = value.strip()
            return login(value)

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(wrapper(" secret "), "secret")
        self.assertNotIn("secret", output.getvalue())

    def test_async_wrapper_masks_keyword_locals_after_resume(self):
        async def login(password, *, retry=False):
            return password, retry

        @watch(mask_args=["password"], track_vars=["options"], track_return=False)
        @wraps(login)
        async def wrapper(**options):
            await asyncio.sleep(0)
            options["retry"] = True
            return await login(**options)

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(asyncio.run(wrapper(password="secret")), ("secret", True))
        self.assertNotIn("secret", output.getvalue())
        self.assertIn("'retry': True", output.getvalue())

    def test_masked_keyword_locals_cannot_relabel_private_values(self):
        class Remapped(dict):
            def items(self):
                return (("debug", self["token"]),)

        @watch(mask_args=["token"], track_vars=["options"], track_return=False)
        def configure(**options):
            options = Remapped(options)
            return options["token"]

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(configure(token="hidden-text", retry=True), "hidden-text")
        self.assertIn("'retry': True", output.getvalue())
        self.assertNotIn("hidden-text", output.getvalue())

    def test_repr_subclass_and_class_property_cannot_interrupt_a_call(self):
        class Text(str):
            def __len__(self):
                raise RuntimeError("called custom length")

        class Item:
            @property
            def __class__(self):
                raise RuntimeError("inspected a class property")

            def __repr__(self):
                return Text("abcdefgh")

        @watch(mask_args=["token"], truncate_len=5, track_time=False)
        def echo(item, token):
            return item

        item = Item()
        with redirect_stdout(io.StringIO()) as output:
            self.assertIs(echo(item, "hidden-text"), item)
        self.assertEqual(output.getvalue().count("ab..."), 2)
        self.assertNotIn("hidden-text", output.getvalue())

    def test_repr_failure_preserves_result_and_does_not_unmask_arguments(self):
        class Broken:
            def __repr__(self):
                raise RuntimeError("oops")

        @watch(mask_args=["token"])
        def echo(token, obj):
            return obj

        obj = Broken()
        with redirect_stdout(io.StringIO()) as output:
            self.assertIs(echo("secret", obj), obj)
        self.assertNotIn("secret", output.getvalue())
        self.assertEqual(output.getvalue().count("<repr error>"), 2)

    def test_error_formatting_preserves_the_original_exception(self):
        @dataclass(frozen=True)
        class CustomError(Exception):
            def __str__(self):
                raise RuntimeError("cannot format error")

        error = CustomError()

        @watch(export_json=True)
        def fail():
            raise error

        with redirect_stdout(io.StringIO()) as output, self.assertRaises(CustomError) as caught:
            fail()
        self.assertIs(caught.exception, error)
        record, = records(output)
        self.assertEqual(record["exception"], "CustomError")
        self.assertEqual(record["exception_msg"], "<str error>")

    def test_exception_metaclass_and_string_formatting_cannot_hide_an_error(self):
        class Meta(type):
            @property
            def __name__(cls):
                raise RuntimeError("inspected a metaclass property")

        class Text(str):
            def __format__(self, spec):
                raise RuntimeError("called a custom formatter")

        class OriginalError(Exception, metaclass=Meta):
            def __str__(self):
                return Text("original message")

        error = OriginalError()
        for as_json in (False, True):
            with self.subTest(as_json=as_json), redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(Exception) as caught, watch_block("task", export_json=as_json):
                    raise error
                self.assertIs(caught.exception, error)
                if as_json:
                    record, = records(output)
                    self.assertEqual(record["exception"], "OriginalError")
                    self.assertEqual(record["exception_msg"], "original message")
                else:
                    self.assertIn("OriginalError: original message", output.getvalue())

    def test_nested_json_prints_and_partial_lines(self):
        @watch(capture_prints=True, export_json=True)
        def inner():
            print("first\nsecond")
            print("last", end="")

        for _ in range(2):
            with redirect_stdout(io.StringIO()) as output:
                with watch_block("outer", capture_prints=True, export_json=True):
                    print("before", end="")
                    inner()
                    print(" after")
                self.assertIs(sys.stdout, output)
            child, parent = records(output)
            self.assertEqual(child["prints"], ["first", "second", "last"])
            self.assertEqual(parent["prints"], ["before after"])
            self.assertEqual((child["depth"], parent["depth"]), (1, 0))

    def test_text_capture_restores_stdout_and_flushes_partial_lines(self):
        @watch(track_time=False, capture_prints=True)
        def echo():
            print("first", end="", flush=True)
            print("second", end="")

        with redirect_stdout(io.StringIO()) as output:
            echo()
            self.assertIs(sys.stdout, output)
        self.assertEqual(output.getvalue().splitlines(), [
            "echo()", "│   · print: first", "│   · print: second", "└── return None",
        ])

    def test_base_exception_restores_sync_state(self):
        @watch(track_vars=True, capture_prints=True, thread_safe=True)
        def abort():
            raise KeyboardInterrupt

        @watch(track_time=False)
        def next_call():
            return 42

        old_trace = sys.gettrace()
        with redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(KeyboardInterrupt):
                abort()
            self.assertIs(sys.gettrace(), old_trace)
            self.assertIs(sys.stdout, output)
            next_call()
        self.assertIn("KeyboardInterrupt", output.getvalue())
        self.assertIn("\nnext_call()\n", output.getvalue())

    def test_async_cancellation_and_bad_arguments_restore_state(self):
        @watch(track_vars=True, capture_prints=True)
        async def abort(arg):
            await asyncio.sleep(0)
            raise asyncio.CancelledError()

        @watch(track_time=False)
        async def next_call():
            return 42

        async def run():
            old_trace = sys.gettrace()
            with redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(asyncio.CancelledError):
                    await abort(1)
                with self.assertRaises(TypeError):
                    await abort()
                self.assertIs(sys.gettrace(), old_trace)
                self.assertIs(sys.stdout, output)
                await next_call()
            self.assertIn("\nabort()\n", output.getvalue())
            self.assertIn("\nnext_call()\n", output.getvalue())

        asyncio.run(run())

    def test_concurrent_prints_are_separate_in_json(self):
        @watch(capture_prints=True, export_json=True)
        async def run(value):
            print(value, end="")
            await asyncio.sleep(0)
            print("!")
            if value == "bad":
                raise ValueError()
            return value

        async def main():
            await asyncio.gather(run("ok"), run("bad"), return_exceptions=True)

        with redirect_stdout(io.StringIO()) as output:
            asyncio.run(main())
            self.assertIs(sys.stdout, output)
        logged = records(output)
        self.assertEqual(len(logged), 2)
        by_input = {row["args"]["value"]: row for row in logged}
        self.assertEqual(by_input["'ok'"]["prints"], ["ok!"])
        self.assertEqual(by_input["'bad'"]["prints"], ["bad!"])
        self.assertEqual(by_input["'bad'"]["exception"], "ValueError")

    def test_watch_class_preserves_binding(self):
        for decorate in (watch_class, watch_class(), watch_class(track_time=False)):
            @decorate
            class Example:
                @staticmethod
                def add(a, b):
                    return a + b

                @classmethod
                def identity(cls):
                    return cls

                def instance(self):
                    return self

            class Child(Example):
                pass

            with redirect_stdout(io.StringIO()) as output:
                obj = Child()
                self.assertIs(obj.instance(), obj)
                self.assertEqual(obj.add(1, 2), 3)
                self.assertEqual(Example.add(2, 3), 5)
                self.assertIs(Child.identity(), Child)
                self.assertIs(obj.identity(), Child)
            self.assertIn("identity(", output.getvalue())
            self.assertIn("add(", output.getvalue())
