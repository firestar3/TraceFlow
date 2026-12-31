# TraceFlow

[![PyPI](https://img.shields.io/pypi/v/traceflow-py)](https://pypi.org/project/traceflow-py/)
[![Downloads](https://api.pepy.tech/badge/traceflow-py)](https://pepy.tech/projects/traceflow-py)
[![Tests](https://github.com/firestar3/TraceFlow/actions/workflows/test.yml/badge.svg)](https://github.com/firestar3/TraceFlow/actions/workflows/test.yml)

**Which passing test broke your failing test?** TraceFlow follows shared state
across pytest tests and checks whether a short sequence reproduces the failure.
The report opens offline and shows where to start debugging.

You can still [compare performance between two runs](#catch-a-regression-before-merging),
[capture a failing test's call tree](#trace-a-failing-pytest-test) and
[trace a script without editing it](#trace-your-own-project).
The CLI and decorators use only the Python standard library.

**New in 2.1** · [Group failures by the earlier test they share](#group-failures),
[narrow a failing test order](https://github.com/firestar3/TraceFlow/blob/v2.1.0/docs/why.md#narrow-a-failure-with-no-obvious-change)
and [profile a slow line](#find-a-hot-line).

## Find a test order dependency

Run your usual test selection, including earlier passing tests.

```bash
python -m pip install --upgrade "traceflow-py[pytest]"
python -m pytest --traceflow=why
```

Why records changes that survive teardown. For each failure, open the HTML
report in `.traceflow/` to inspect earlier state changes, available source
locations and cleanup suggestions. The matching JSON file is ready for CI.
Recording is opt-in and keeps pytest's original exit status.

**Only where tests are safe to repeat**, add `--traceflow-verify`. This runs
selected tests again in fresh processes. Files, databases and services can
still be affected. In the [shipping example](https://github.com/firestar3/TraceFlow/tree/main/examples/shipping),
a promotion fixture leaves free delivery enabled.

```text
TraceFlow Why · order reproduced · examples/shipping/checkout.py::test_standard_delivery
  Earlier  examples/shipping/promotion.py::test_launch_day
  Change   TF_DEMO_PROMO (added)
  Write    examples/shipping/promotion.py:11 · setup · launch_promo (function fixture)
  Read     examples/shipping/pricing.py:7 · call
```

The checkout test passed alone, failed at the same site after the promotion test,
and passed in reverse order. Switching to `monkeypatch.setenv` restores the setting
and both tests pass. Source-level events depend on CPython 3.12+ and available
monitoring slots. Earlier versions can compare state and verify the pair.

[Try the example and its fix](https://github.com/firestar3/TraceFlow/blob/main/docs/why.md)
· [Download the sample report](https://github.com/firestar3/TraceFlow/releases/latest/download/why.html)
· [See the 20-case benchmark](https://github.com/firestar3/TraceFlow/tree/main/benchmarks/why)

If no state change explains the failure, TraceFlow can try
a short sequence of earlier tests and remove unrelated steps. In a disposable
checkout, the [cart example](https://github.com/firestar3/TraceFlow/blob/main/examples/cart_order.py) needs two earlier tests
to trigger the failure. This command deliberately exits with status 1.

```bash
python -m pytest --traceflow=why --traceflow-verify --traceflow-bisect examples/cart_order.py
```

To look for order problems, use `--traceflow=why --traceflow-shuffle=auto`
and repeat the printed seed. Shuffling changes execution order. Only
`--traceflow-verify` permits extra runs. Read the [replay limits](https://github.com/firestar3/TraceFlow/blob/main/docs/why.md)
before using it with a real suite.

## Group failures

If one fixture breaks ten tests, start with the fixture. Run your usual
selection with one extra flag.

```bash
python -m pytest --traceflow=why --traceflow-triage
```

Open `.traceflow/triage.html` to find shared settings, see where tests
read them and inspect the earlier writes. The report separates reproduced
orders from observed reads. It covers just this run and adds no replays.
The individual Why reports are still there.

Already have Why JSON files? Group a directory of reports from the same
project without running pytest.

```bash
traceflow triage .traceflow --html groups.html
```

[Try two failures caused by one promotion fixture](https://github.com/firestar3/TraceFlow/blob/v2.1.0/docs/why.md#group-related-failures)
or [add a group summary to CI](https://github.com/firestar3/TraceFlow/blob/v2.1.0/docs/ci.md#investigate-a-test-order-failure).

## Find a hot line

For a long-running script, sample stacks with `--profile`.
Try the bundled checkout first.

```bash
python -m pip install --upgrade traceflow-py
traceflow --profile --demo --html profile.html --json profile.json
```

Open `profile.html` locally. Select a path in the flame graph to zoom in.
Switch to **Callers** to start from the most expensive functions. In
**Hotspots**, select a file location to see sampled time by line.
Wall-clock samples include waits and can miss short calls. Use the exact
tracer below when counts matter.

To include worker threads in your own program, replace `app.py` with
your script's path.

```bash
traceflow --profile --threads --root . --html workers.html app.py
```

Both modes can write `--speedscope run.speedscope.json`. Compare two
sampled JSON files with `traceflow diff before.json after.json` to see
estimated self time and each function's share of the recording.
The [profiling guide](https://github.com/firestar3/TraceFlow/blob/v2.1.0/docs/profiling.md) covers the Python context manager,
thread selection, report privacy and measurement limits.

## Try the demo

```bash
python -m pip install --upgrade traceflow-py
python -m traceflow --demo --html checkout.html
```

Trace comparisons and pytest call reports require **1.10.0 or later**.
Order diagnostics require **2.0.0 or later**.
Failure grouping, order reduction and sampling require **2.1.0 or later**.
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

Call tracing is off by default. These two modes exclude setup, teardown, skips and expected failures.
TraceFlow skips tests that already have a trace hook, for example from a debugger.
If coverage still owns the trace hook when the test ends, TraceFlow leaves it in
place and marks the recording incomplete. A report-writing failure preserves the test outcome.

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
arguments and the result. If a function replaces its `**kwargs` dictionary with
a custom mapping, variable tracing hides that mapping when masking is enabled.
Check printed text, exception messages, nested data and other local variables
for copies of sensitive values before sharing a trace.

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
| `thread_safe` | `bool` | `False` | Keep buffered call trees together on stdout or in a file within one process |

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
