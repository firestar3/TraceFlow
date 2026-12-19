# TraceFlow

[![PyPI](https://img.shields.io/pypi/v/traceflow-py)](https://pypi.org/project/traceflow-py/)
[![Downloads](https://api.pepy.tech/badge/traceflow-py)](https://pepy.tech/projects/traceflow-py)
[![Tests](https://github.com/firestar3/TraceFlow/actions/workflows/test.yml/badge.svg)](https://github.com/firestar3/TraceFlow/actions/workflows/test.yml)

**Find out which Python call got slower or ran more often.** TraceFlow records a script
without code changes, compares two runs and saves interactive HTML reports that work offline.
You can also capture the call tree of a failing pytest test on its first run.
The CLI and decorators use only the Python standard library.

## Try the demo

```bash
python -m pip install --upgrade traceflow-py
python -m traceflow --demo --html checkout.html
```

Trace comparisons and pytest reports require **1.10.0 or later**.
Run `python -m traceflow --version` to check your install.

Open `checkout.html` in your browser. Search for `KeyError` to find a cache miss.
Clear the search and select **Hotspots** to see how much time the fallback lookup took.

To see the same run in your terminal, use `traceflow --demo`. Timings will vary.

```text
checkout()  32.240 ms
├── subtotal()  25.714 ms
│   ├── unit_price()  0.048 ms
│   │   └── read_cache()  0.020 ms
│   ├── unit_price()  25.553 ms
│   │   ├── read_cache()  0.008 ms ! KeyError
│   │   └── fetch_price()  25.474 ms
│   └── unit_price()  0.016 ms
│       └── read_cache()  0.003 ms
└── shipping()  6.465 ms
```

## Catch a regression before merging

Run the [orders example](https://github.com/firestar3/TraceFlow/blob/main/examples/orders.py)
from a checkout of this repository. Both runs calculate the same total.

```bash
traceflow --json before.json examples/orders.py
traceflow --json after.json examples/orders.py --uncached
traceflow diff before.json after.json
```

The second run calls `lookup_price()` 101 times instead of once. The comparison
shows where the extra work came from, even if the function moved to a different line.

```text
    +100 calls from orders.py:total()
```

To fail a CI job when any function gains calls, use
`traceflow diff before.json after.json --fail-on-extra-calls 0`. This example exits
with status 1. Use `--fail-on-extra-ms 25` for an extra 25 ms of cumulative self
time per function. Equality passes. Use `--markdown` for a job summary or `--json`
for all rows. The [CI guide](https://github.com/firestar3/TraceFlow/blob/main/docs/ci.md)
shows how to compare two commits and interpret exit codes.

## Trace a failing pytest test

```bash
python -m pip install --upgrade "traceflow-py[pytest]"
python -m pytest --traceflow=failed
```

Open the HTML file listed under the failure. TraceFlow records each test body once
and saves HTML and JSON in `.traceflow/` only for failures. Use `--traceflow=all`
to include passing tests, `--traceflow-dir reports` to change the directory, or
`--traceflow-max-calls 20000` for longer tests.

Tracing is off by default. Setup, teardown, skips and expected failures are excluded.
TraceFlow skips tests that already have a trace hook, for example from a debugger.
It preserves the test outcome if it cannot write a report.

## Trace your own project

```bash
traceflow app.py
traceflow --root . --summary app.py
traceflow --html run.html --json run.json app.py --input orders.csv
```

Put TraceFlow options **before** the script. Arguments after it go to the script.
The script runs normally with your permissions, including any writes or network requests.
Script tracing writes to stderr so you can still pipe the program's stdout.
The separate `diff` command writes its comparison to stdout.

| Option | What it does |
| --- | --- |
| `--root DIR` | Include Python files under a project directory containing the script. By default only functions defined in the script are traced. |
| `--summary` | Show the 20 functions with the most self time, grouped by name and source location. |
| `--html FILE` | Save a searchable call tree with collapsible branches, an exception filter and a Hotspots view. |
| `--json FILE` | Save a JSON object with a title, a truncation flag and calls in entry order. |
| `--max-depth N` | Limit the number of visible levels. Use 1 for top-level calls. |
| `--max-calls N` | Limit the recording to the first N calls. The default is 10,000. Execution continues after the limit. |
| `--force` | Allow replacement of existing report files. |

**Reading a trace.** Total time includes recorded children. Self time subtracts those children
and includes time in untraced code, I/O and the tracer itself. An exception marks a call that
raised, even when its caller handled it. The CLI records function names, relative file paths,
line numbers, timings and exception types. Argument values, return values, local variables
and exception messages stay out of the reports. Your script and its own logs can still print them.

**Scope.** The CLI uses `sys.settrace` on the main thread. It skips module and class bodies,
built-ins, and common virtual environment directories under `--root`. A generator or coroutine
can appear several times, once per stretch of execution between suspensions. Use `@watch`
for timing across awaits. Run separately from debuggers, coverage tools and local-variable
tracers that also install a trace hook. Treat timings as debugging clues, especially for short calls.

## Trace selected functions with decorators

For arguments, returns and local variables, decorate only the functions you want to inspect.
Install `traceflow-py` and import `traceflow`.

```python
from traceflow import watch

@watch(track_time=False)
def double(n):
    return n * 2

@watch(track_time=False)
def total(n):
    return double(n) + 1

total(3)
```

```text
total(n=3)
├── double(n=3)
│   └── return 6
└── return 7
```

`@watch` also works with `async def`. Use `@watch_class` for class methods, static methods
and instance methods, or `with watch_block("load"):` around a block of code.
See the [decorator guide](https://github.com/firestar3/TraceFlow/blob/main/docs/decorators.md)
for examples of recursion, async tasks, memory tracking, masking and JSON Lines output.

**Handling sensitive data.** Decorators show arguments and results by default.
Use `@watch(mask_args=["password", "token"], track_return=False)` to hide selected
arguments and the result. This does not scrub arbitrary nested data, printed text,
exception messages or copies of values in other local variables.

## Decorator reference

| Parameter | Type | Default | Description |
|---|---|---|---|
| `track_time` | `bool` | `True` | Append `[0.0042s]` execution time to each return line |
| `truncate_len` | `int` | `50` | Max characters for argument/return repr. `0` or `None` to disable |
| `max_depth` | `int` | `None` | Stop tracing beyond this call depth. `None` for unlimited |
| `export_path` | `str` or `Path` | `None` | Append UTF-8 text to a file. Write failures issue a `RuntimeWarning`. |
| `track_vars` | `bool` or `list` | `False` | Watch changes to locals or a list of names in text mode |
| `capture_prints` | `bool` | `False` | Add printed lines to the tree or the JSON `prints` array |
| `track_memory` | `bool` | `False` | Measure the process-wide change in traced memory. Preserve tracing started by the application. |
| `logger` | `logging.Logger` | `None` | A standard Python logger to emit trace lines to |
| `log_level` | `int` | `logging.DEBUG` | The logging level to use if `logger` is provided |
| `mask_args` | `list` | `None` | Hide named parameters and matching keys in `**kwargs` |
| `track_return` | `bool` | `True` | Set to `False` to log `<hidden>` instead of the actual return value |
| `assert_return` | `callable` | `None` | Function to validate the return value. Logs a `[WARNING]` if it fails |
| `export_json` | `bool` | `False` | Outputs structured JSON logs instead of visual text trees |
| `thread_safe` | `bool` | `False` | Buffer output until the outer call finishes |

### Global controls

| Function | Description |
|---|---|
| `traceflow.enable()` | Enable all tracing (default state) |
| `traceflow.disable()` | Disable all tracing — decorated functions still run normally |
| `traceflow.is_enabled()` | Returns `True` if tracing is currently active |

---

## Development

```bash
python -m pip install -e ".[pytest]"
python -m unittest discover -s tests -v
```

[Release notes](https://github.com/firestar3/TraceFlow/blob/main/CHANGELOG.md) ·
[Report a bug](https://github.com/firestar3/TraceFlow/issues) ·
[MIT license](https://github.com/firestar3/TraceFlow/blob/main/LICENSE) · Aarav Agarwal
