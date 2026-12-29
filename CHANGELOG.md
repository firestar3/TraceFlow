# TraceFlow releases

## 2.1.0 · Unreleased

Find the slow line in a long-running script with
`traceflow --profile --demo --html profile.html`. For a test that fails
only in the full suite, use `--traceflow=why --traceflow-verify --traceflow-bisect`
to search earlier tests. Only enable verification where tests are safe to repeat.

- `traceflow --profile` samples Python stacks and reports hot lines, callers and
  worker threads. Use `traceflow.profiling.Profiler` to measure a block.
- `--speedscope FILE` exports exact call events or sampled stacks. The
  existing exact call JSON format is unchanged.
- `traceflow diff` compares sampled self time and time share, including
  per-function millisecond budgets. Count budgets still require exact traces.
- Why can try a repeatable test order with `--traceflow-shuffle=auto`.
  With `--traceflow-verify --traceflow-bisect` it searches for a reproducing
  sequence, including changes outside its state tracking. Verification
  preserves pytest-randomly's seed when the plugin is active.
- Scripts can consume their argument list and receive literal `--` arguments.
  TraceFlow preserves custom exit messages and flags interrupted recordings
  so they cannot pass a regression check.
- Exact tracing distinguishes handled generator exceptions from failures
  and releases its hook after the call limit and the last open call.
- Decorated calls respect existing debugger hooks. Background tasks can keep
  printing after the decorated parent returns.
- Decorators reuse signature information for calls with positional and
  keyword arguments. Captured output is assembled once per line.
- Profile collection handles concurrent starts and stops. Reports use less
  temporary memory, and timing budgets are independent of the application's
  decimal precision.
- Why distinguishes more changes to integers and containers, and keeps
  collecting from existing modules when it reaches the code limit.
- Why follows replaced classes and modules, reuses unchanged snapshots and
  records source lines for functions imported during earlier tests.
  Incomplete or conflicting replay results cannot confirm a test order.
- Argument masking follows wrapped parameters and hides custom mappings
  assigned to `**kwargs` during variable tracing. Exceptions retain their
  original type even when a custom formatter fails.
- Trace output falls back to ASCII on streams that cannot encode the call tree.
- Broken stdout and logger writes warn without skipping watched code or
  replacing its exception. Buffered traces keep nested calls together on
  stdout and in files. Consecutive lines from one file exporter share a handle.
- Why follows fixture setup and cleanup, including helpers shared by several
  fixtures. It can distinguish reads from functions that share compiled code
  but use different module globals.
- On CPython 3.12 and later, Why can show where a test changed a class setting
  and where a later test read it, including through a subclass. Why can stop
  monitoring a read-only function once it has observed all the changed
  settings that function can read, even if other settings remain unread.
- Why reuses the list of functions to watch across tests with the same
  changed settings. It can skip repeated reads on one branch while waiting
  for a setting on another. If another tool already watches instructions
  in a function, Why leaves those events to that tool and reports the limit.
- On CPython 3.12 through 3.14, Why can show where a conditional
  expression first read a changed global, even if coverage started in an
  earlier test. Why also tracks the first read after coverage restarts,
  including inside a generator or coroutine that resumes in a later test.
- Why can skip repeated reads in a busy helper while still recording a
  later write. It reuses the list of environment variables to watch when
  the same settings stay changed across tests.
- `watch` accepts partials and callable instances without a `__name__`, including
  async callables. Variable tracking ignores non-string keys in `locals()`.
- Source builds use Flit Core to declare the MIT license in package metadata
  while retaining Python 3.7 support. Runtime dependencies are unchanged.

## 2.0.0 · December 25, 2026

**Which earlier test changed the result?** Run the suite with TraceFlow Why
to follow state across pytest fixtures, test bodies and teardown.

```bash
python -m pip install --upgrade "traceflow-py[pytest]==2.0.0"
python -m pytest --traceflow=why
```

- Follow changes across tests, including earlier passing tests in other files.
- Inspect environment settings, process state, module and class attributes,
  shallow containers, cache sizes and active mocks. CPython 3.12+ can add
  selected read and write locations without replacing a debugger or profiler.
- Add `--traceflow-verify` to check the failing test alone, the candidate pair
  and the reverse order. **Use disposable test data.** This runs tests again
  and can repeat side effects. Recording alone does not replay anything.
- Open the offline HTML timeline or read the matching JSON. Test parameters,
  setting values and exception messages are excluded from these reports.
- Add `--traceflow-github` for GitHub Actions notices and a job summary.
- See cleanup advice for the resource you select, including fixture scope,
  restoring settings, clearing caches and stopping patches.

Why is off by default. Verification has a session-wide process budget and
per-process timeout. Existing decorator APIs, script tracing, Trace Diff,
`--traceflow=failed` and `--traceflow=all` remain available. The package
still supports Python 3.7+ and has no required runtime dependencies.

The [regression suite](https://github.com/firestar3/TraceFlow/tree/v2.0.0/benchmarks/why)
uses 20 affected tests from five pinned projects, five distinct earlier tests
and 20 separate synthetic controls. See the
[Why guide](https://github.com/firestar3/TraceFlow/blob/v2.0.0/docs/why.md)
for a runnable failure and fix. Download `why.html` from the release assets
to explore the example offline.

## 1.10.0 · December 19, 2026

Find repeated calls between two runs, catch regressions in CI and inspect a failing
pytest test without running it a second time.

- **Trace Diff** compares two saved JSON reports by file and function. See how call counts, cumulative self time and exceptions changed, and which caller contributed the largest increase.
- **CI checks** support per-function limits on extra calls and self time. Use `--markdown` for job summaries or `--json` for automation. Invalid, truncated and known incomplete reports return status 2.
- **pytest reports** save offline HTML and JSON with `pytest --traceflow=failed`. Use `--traceflow=all` to include passing tests. The plugin is inactive by default.

- **File exports** now issue a `RuntimeWarning` when a write fails. TraceFlow retries later writes, avoids repeated warnings during an outage, and preserves the wrapped function’s return value or exception.
- **Reusable blocks** keep separate state for each entry. Nesting the same `watch_block` or sharing it across tasks and threads no longer corrupts indentation or print capture.
- **Memory tracking** stops after the last overlapping measurement if TraceFlow started it. A `tracemalloc` session started by the application stays active.

The CLI reads completed 1.9.0 JSON reports. New script reports mark unsuccessful
runs with `"incomplete": true`. Existing decorator signatures are unchanged.
Decorators and named blocks now share formatting, export and cleanup code.

```bash
python -m pip install --upgrade "traceflow-py[pytest]==1.10.0"
python -m traceflow diff --help
python -m pytest --traceflow=failed
```

Install `traceflow-py` without the extra to keep the CLI and decorators dependency-free.

[CI guide](https://github.com/firestar3/TraceFlow/blob/v1.10.0/docs/ci.md) ·
[Orders example](https://github.com/firestar3/TraceFlow/blob/v1.10.0/examples/orders.py) ·
[Changes since 1.9.0](https://github.com/firestar3/TraceFlow/compare/v1.9.0...v1.10.0)

## 1.9.0 · December 19, 2026

Trace an existing Python script without adding decorators. Find slow functions in
the terminal or open a searchable call tree in your browser. The report is a
single offline file with no external scripts or services.

**Try the checkout demo** using the wheel attached to this release.

```bash
python -m pip install https://github.com/firestar3/TraceFlow/releases/download/v1.9.0/traceflow_py-1.9.0-py3-none-any.whl
python -m traceflow --demo --html checkout.html
```

Open `checkout.html` and search for `KeyError`. One item missed the cache.
Switch to **Hotspots** and clear the search to see how much time the fallback
lookup took. You can also download the sample report below and open it locally.

- Run `traceflow app.py` for the call tree or `traceflow --summary --root . app.py` for the top functions by self time across your project.
- Save a trace with `--html` or `--json`. The CLI records function names, relative source locations, timings and exception types without collecting argument or return values.
- Bound recording with `--max-depth` or `--max-calls`. The script keeps running when a limit is reached.
- Existing decorators continue to work. `mask_args` now covers named keys in `**kwargs` and hides values when arguments cannot be bound reliably.
- With `export_json=True`, captured print lines are now in a `prints` array on the JSON record. Consumers of mixed plain text and JSON should read that array.
- Fixed tracing cleanup after cancellation and invalid calls, broken object representations, and binding of class and static methods with `@watch_class`.

[Usage and limits](https://github.com/firestar3/TraceFlow/tree/v1.9.0#readme) ·
[Report an issue](https://github.com/firestar3/TraceFlow/issues)
