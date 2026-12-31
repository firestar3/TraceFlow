# TraceFlow releases

## 2.1.0 · December 31, 2026

If several failures point to the same fixture, open `.traceflow/triage.html`
to see which setting changed and where the failing tests first read it.
The following command records one run and preserves pytest's exit status.

```bash
python -m pip install --upgrade "traceflow-py[pytest]==2.1.0"
python -m pytest --traceflow=why --traceflow-triage
```

[Try a failing pair](https://github.com/firestar3/TraceFlow/blob/v2.1.0/docs/why.md#try-a-failing-pair)
· [Profile a script](https://github.com/firestar3/TraceFlow/blob/v2.1.0/docs/profiling.md)
· [Add a CI summary](https://github.com/firestar3/TraceFlow/blob/v2.1.0/docs/ci.md)

### Investigate pytest failures

- Add `--traceflow-triage` to `--traceflow=why` for one searchable HTML
  and JSON summary. It groups related failures, shows shared reads and
  writes, and collects observations from completed pytest-xdist workers.
  `traceflow triage` also groups saved Why reports offline.
- Try a repeatable order with `--traceflow-shuffle=auto`. When tests are
  safe to repeat, `--traceflow-verify --traceflow-bisect` searches for a
  sequence that reproduces the failure. Verification preserves the
  pytest-randomly seed and rejects incomplete or conflicting results.
- On CPython 3.12 and later, Why can trace a setting through an imported
  module alias, a class or a subclass. It follows fixture setup, helper
  calls and finalizers. Reports can show direct access to `sys.path` and
  `sys.platform`.
- Why distinguishes more integer and container changes. It follows
  replaced modules and classes, discards stale write locations, and
  preserves the source of a successful deletion when cleanup retries it.
- Why skips work on repeated branches and environment lookups while
  watching for later writes. A pricing helper can read a regular rate
  thousands of times and still report its first use of a discount.
- Why can recover first reads and cleanup writes when coverage starts
  mid-test on CPython 3.12 and later. It follows the executed path across
  branches, nested exception handlers, properties and generator resumes.
  If a property starts coverage and raises, Why checks the next call
  after coverage stops. Reports flag conflicting instruction listeners
  and late coverage that may hide locations.
- Why reuses snapshots and reader analysis for unchanged helpers. It
  rechecks mutable settings in large modules and refreshes class ownership
  when `__module__` changes in place. Replacing a class at a recycled
  memory address no longer makes its settings appear deleted.

### Profile and compare runs

- `traceflow --profile` samples Python stacks. The offline flame graph
  shows hot lines, callers and worker threads. Use
  `traceflow.profiling.Profiler` to measure a block.
- `--speedscope FILE` exports exact calls or sampled stacks. The existing
  exact call JSON format is unchanged.
- `traceflow diff` compares sampled self time and time share, including
  per-function millisecond budgets. Count budgets still require exact
  traces. Interrupted recordings cannot pass a regression check.
- Profile collection handles concurrent starts and stops. Reports use less
  temporary memory. Timing budgets work independently of decimal precision.

### Trace scripts and decorated calls

- Exact call recording leaves a replacement trace hook in place, including
  when coverage starts inside a generator. Interrupted recordings are
  marked incomplete. Restoring a finished recorder in fixture teardown
  no longer stops the next test from being recorded. Tests with an active
  trace hook are still skipped by `--traceflow=failed` and `--traceflow=all`.
- Scripts can consume their argument list and receive literal `--` arguments.
  TraceFlow preserves custom exit messages, distinguishes handled generator
  exceptions from failures and releases its hook after the last open call
  once it reaches the call limit.
- `watch` accepts partials and callable instances without `__name__`, including
  async callables. Decorators reuse signature information and respect debugger
  hooks. Background tasks can print after the decorated parent returns.
- Masking follows wrapped parameters and covers custom mappings assigned to
  `**kwargs`. Variable tracking ignores non-string keys in `locals()`.
  Exceptions retain their type even when a custom formatter fails.
- Output falls back to ASCII where necessary. Broken streams and loggers
  warn without skipping calls or replacing exceptions. Buffered traces
  keep nested calls together and reuse a file handle for consecutive lines.
  Report creation preserves existing files and cleans up incomplete pairs
  when the filesystem allows it.
- Source builds declare the MIT license with Flit Core. Python 3.7 support
  and runtime dependencies are unchanged.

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
