# Which earlier test changed the result?

Use **Why** when a test passes on its own and fails in a suite. Start by recording
the original order. Select the files you normally run together, including the
passing tests.

```bash
python -m pip install --upgrade "traceflow-py[pytest]"
python -m pytest --traceflow=why
```

Why follows setup, the test body and teardown. It keeps a short history of state
that changed across tests. For a failure it writes a matching pair of
`why-*.html` and `why-*.json` files to `.traceflow/`. Open the HTML directly.
Select an earlier test, then a resource, to see the available source locations
and a cleanup suggestion. Nothing is sent to a server by TraceFlow.

## Try a failing pair

In a TraceFlow checkout, run the two tests below with `TF_DEMO_PROMO` unset.
The first test enables a promotion in a fixture and forgets to undo it.
The second expects the standard fee. This example **intentionally exits with 1**.

```bash
python -m pytest --traceflow=why --traceflow-verify examples/shipping/promotion.py::test_launch_day examples/shipping/checkout.py
```

On CPython 3.12 or later with a free monitoring slot, look for this sequence.

| Stage | Where to look |
| --- | --- |
| Earlier change | [promotion.py](../examples/shipping/promotion.py#L11) sets `TF_DEMO_PROMO` in the `launch_promo` fixture. |
| Later access | [pricing.py](../examples/shipping/pricing.py#L7) checks the flag when calculating the fee. |
| Failure | [checkout.py](../examples/shipping/checkout.py#L5) expects 5 and receives 0. |

Now run the version that restores the setting using pytest's
[monkeypatch fixture](https://docs.pytest.org/en/stable/how-to/monkeypatch.html).

```bash
python -m pytest --traceflow=why examples/shipping/promotion.py::test_with_cleanup examples/shipping/checkout.py
```

Both tests should pass. Why leaves the first report in place.

## Group related failures

TraceFlow 2.1 can group a run as it finishes or read saved Why JSON
from TraceFlow 2.0 and later.

In a disposable checkout with `TF_DEMO_PROMO` unset, add the
[receipt test](../examples/shipping/receipt.py) to the shipping example.
The first command runs the selection once and intentionally fails twice.
The second restores the setting after the promotion test.

```bash
python -m pytest --traceflow=why --traceflow-triage examples/shipping/promotion.py::test_launch_day examples/shipping/checkout.py examples/shipping/receipt.py
python -m pytest --traceflow=why --traceflow-triage examples/shipping/promotion.py::test_with_cleanup examples/shipping/checkout.py examples/shipping/receipt.py
```

Open the first run's `.traceflow/triage.html`. With local events, both
failures read `TF_DEMO_PROMO` in `pricing.py`. Search for `launch_promo`
to see the fixture that set it. Expand a test to see its failure location,
first reads, earlier writes and any recording limits. The second run passes
all three tests and writes no reports.

To check the order, add `--traceflow-verify` to the first command
[only if the tests are safe to repeat](#decide-whether-to-rerun).
This also works with boundary comparisons on older Python versions.
Each run writes a new pair of files, such as `triage-2.html` and
`triage-2.json`. The grouped report never includes previous sessions.

### Work from saved reports

```bash
traceflow triage
traceflow triage run-a run-b --html groups.html
traceflow triage run-a --json > groups.json
traceflow triage run-b --markdown --limit 5
```

The CLI reads individual `why-*.json` files directly inside each directory
or accepts specific file paths. It defaults to `.traceflow`, including
older runs there. It never imports your project or executes a stored
command. Use reports from the same project and pytest root. The same
node ID in two projects produces the same short ID.

- Reproduced pairs group by the earlier test. Reproduced sequences must
  have the same tests in the same order. Observations group by the set of
  earlier tests whose changes were read. Failures in isolation and
  unconfirmed reports have separate lists.
- A failing test counts once per group, even across retries. A shared write
  appears only when the reports for that read agree on its location and
  fixture. A shared read helps narrow the search. It cannot establish
  which change caused a failure.
- `--limit N` limits text and Markdown to N groups and N reports per group.
  HTML and JSON include all groups. The `traceflow.triage/1` JSON has
  `reports`, distinct `tests`, report counts by `verdicts` and `groups`.
  Each group includes `earlier`, `reads` and individual `failures`.
- `--fail-on-reproduced` returns 1 for a saved reproduced pair or sequence.
  The CLI checks the saved control results for consistency. It cannot
  authenticate a report. It returns 2 for input or output
  errors and 0 otherwise. Choose a new HTML filename. Input is limited
  to 2,048 reports and 64 MiB in total.

### Parallel pytest workers

With pytest-xdist, each worker observes only its own tests. Add
`--traceflow-triage` to collect the completed workers' observations in
one report on the controller. Search for a worker ID such as `gw0`.
When the same test fails on two workers it counts as two reports for
one failing test. A crashed worker can leave gaps. To verify a pair
or shuffle the order, rerun with a single worker using `-n0`.

## Find a failing order

Shuffle and bisect require TraceFlow 2.1 or later.

Add `--traceflow-shuffle=auto` to try another order. To
repeat a run, pass the printed seed with the same test selection.

```bash
python -m pytest --traceflow=why --traceflow-shuffle=auto
python -m pytest --traceflow=why --traceflow-shuffle=42
```

Each seed ranks modules, parent groups and individual test IDs. Members of
a class stay together, and selecting a subset preserves the relative order
of the remaining IDs. TraceFlow leaves the application's random generator
alone. Other plugins, nondeterministic collection and fixture scopes can
still affect a run. Shuffling can change the order of side effects.

Use a single worker. If you already use
[pytest-randomly](https://github.com/pytest-dev/pytest-randomly), keep its
shuffle and omit `--traceflow-shuffle`, or use `--randomly-dont-reorganize`.
Why records the resolved pytest-randomly seed and uses it for verification
with automatic reordering disabled. Avoid combining other order-changing
plugins with replay. Why rejects a worker run whose selected tests or order
changed.

## Decide whether to rerun

Recording runs each test as pytest normally would. **Verification runs tests
again.** Only add `--traceflow-verify` where that is safe. Use a disposable
workspace and test data. A fresh interpreter still has access to your files,
database, credentials and network. An earlier run can affect these external
resources. A timeout cannot undo those effects.

For a failure with eligible earlier changes, Why starts a new Python process for
each attempted order. It uses the original working directory, launch environment
and pytest configuration file. It clears automatic pytest arguments and disables
the TraceFlow plugin and pytest cache in the workers. Custom command-line
options, plugin objects, test selection expressions and in-process setup outside
pytest are not reconstructed. Start from a normal `python -m pytest` environment
where the package and your project are importable.

| Report verdict | Evidence | Next step |
| --- | --- | --- |
| **Observed** | An earlier change survived cleanup and the failing test accessed that resource. | Inspect the write and use. Run verification when safe. |
| **Order reproduced** | The failing test passed alone. The earlier test passed and the later test failed in the same phase with the same exception type and project file and line. Both passed in reverse. | Repeat the pair, try isolating the setting, then run the full suite again. |
| **Sequence reproduced** | The target passed alone, failed at the same site after the reported tests and passed with them when run first. Every earlier test passed in both orders. | Review what the sequence leaves behind. It may include unnecessary steps. |
| **Fails alone** | The same failure occurred without the earlier test. Why suppresses candidates. | Debug the failure site first. |
| **Unconfirmed** | No matching read, no usable candidate, incomplete checks, a different failure or ambiguous order. | Inspect the recorded limits and actual check results. Keep the original order for multi-test interactions. |

A reproduced pair identifies an order that triggered the failure once. It
cannot prove which resource caused it or guarantee the next run will fail.
Suggested fixes are guidance. TraceFlow never edits tests.

## Narrow a failure with no obvious change

When you can safely run tests again, use `--traceflow-bisect` with verification.
The [cart example](../examples/cart_order.py) stores membership and delivery
benefits inside an object. These changes escape shallow state tracking.
The demonstration intentionally exits with status 1.

```bash
python -m pytest --traceflow=why --traceflow-verify --traceflow-bisect examples/cart_order.py
```

The reproducer needs `test_join`, `test_apply_benefits` and the failing
`test_standard_delivery`, in that order. The tax and subtotal checks can
be dropped. The report keeps the original positions of the remaining tests.

Why first tries state-based pairs. If none is verified, it checks the
passing tests from the last 64 executed tests followed by the target.
When that reproduces the failure, it tries removing contiguous groups.
If both sides are needed, it narrows one group at a time while keeping
the other tests in order. It keeps a shorter sequence only after the
same failure recurs. It reserves a process for a final check with the
target first.
Both approaches share the session's replay budget. With no eligible
predecessors, a check of the target alone may still be useful.

The search can miss a trigger outside the window or in a skipped or failing
predecessor. A passing subset can hide another order dependency. An exhausted
budget can leave extra steps in a valid reproducer. This is a bounded search
for one working order. It cannot prove minimality or causality. For a large
suite, narrow your selection before raising the process limit. Each process
can run multiple tests. If it is safe to run more, try
`--traceflow-max-replays=16`. See the [64-test simulation](../benchmarks/why/README.md#how-far-the-replay-budget-goes)
for examples of how a larger budget affects the result.

## Control recording and cost

| Option | Default and effect |
| --- | --- |
| `--traceflow=why` | Off by default. Use instead of `failed` or `all` for order diagnostics. |
| `--traceflow-dir DIR` | Write reports under `.traceflow` relative to the invocation directory. Existing files are preserved. |
| `--traceflow-triage` | Add a grouped HTML and JSON report for failures in this session. Does not request replays. |
| `--traceflow-env KEY` | Watch only this environment key. Repeat for several keys. By default all environment names except `PYTEST_CURRENT_TEST` are eligible. |
| `--traceflow-module NAME` | Watch globals in a loaded module or package prefix. Repeat to add more. The default is project modules under pytest's root, excluding common virtual environments and TraceFlow itself. |
| `--traceflow-verify` | Allow fresh pytest runs after the suite. Use one worker, with `-n0` if using xdist. |
| `--traceflow-shuffle SEED` | Opt into a repeatable order with `auto` or an integer from 0 to 4,294,967,295. |
| `--traceflow-bisect` | After unsuccessful pair checks, search for a reproducing sequence. Requires `--traceflow-verify`. |
| `--traceflow-max-replays N` | Allow at most N child processes across the entire session. The default is 9. An immediate match normally takes three. |
| `--traceflow-timeout SECONDS` | Stop waiting for one verification worker after 30 seconds. |
| `--traceflow-github` | Print [GitHub Actions annotations and a job summary](ci.md#investigate-a-test-order-failure). |

Use positive integers for both limits. To narrow a large suite, for example,
run `python -m pytest --traceflow=why --traceflow-env REGION --traceflow-module shop`.
Module filters do not turn off process state tracking.

## What the recorder can see

- **All supported Python versions** compare state at test boundaries, including
  environment changes, working directory, `sys.path`, `sys.platform`,
  `tracemalloc` activity, module globals, class attributes, replaced mocks,
  shallow built-in list, dict and set changes, and `lru_cache` size. Newly
  discovered modules start with their first snapshot. Why follows replacement
  modules and classes even when Python reuses the original object's address.
  A setting restored to its initial state drops out of the history.
- **CPython 3.12 and newer** can use local
  [monitoring events](https://docs.python.org/3/library/sys.monitoring.html)
  for environment access, direct global and class attribute reads and writes,
  and selected direct `tracemalloc` calls in loaded code. When a test imports
  a module, Why can record source locations for its functions starting with
  the next test.
  Why records the active fixture and its scope during setup and cleanup,
  including work done by helpers and finalizers registered during setup.
  It leaves existing debugger and profiler hooks alone.
  If both available tool slots are busy, it continues with boundary comparisons.
  If another tool already watches instructions in a function, Why reports
  `instruction events busy` and skips instruction tracking for that function.
  State comparisons still run. Why retries on later tests when the function
  needs tracking.
- **Coverage that starts during a test** can hide an instruction from Why.
  For example, a helper might evaluate `enabled and DISCOUNT` twice, with
  coverage starting between calls. If the first call skips the discount,
  Why still watches for the second. It uses the branches taken and later
  instructions, calls, returns or yields to confirm a hidden read at its
  original line. An interruption before the load leaves it unconfirmed.
  Each test gets a fresh first read, even if it resumes a generator from
  the preceding test.

  A `finally` block can write a setting and immediately re-raise. Why may
  briefly watch calls and returns in nearby project helpers to catch that
  write. A property or operator can also start coverage. In those cases
  Why can listen for the next line in the calling function. On CPython
  3.12–3.14, an exception that escapes the function can leave that check
  armed until the next call or test boundary. If coverage has stopped,
  Why checks the next call for the first successful read.

  These checks add work in loops that repeatedly call a helper. Why
  records accesses on the test thread and leaves other tools' callbacks
  in place.

  If a new line collector is still visible when a test fails, the report
  warns that late coverage may hide source locations. This warning can
  appear even when Why recovered a read. A collector that detached or
  reused a slot may go undetected. A listener change deep in an external
  call, followed immediately by an exception, can still leave a missing
  location. Try starting coverage before pytest or run the tools separately
  if a location is missing.

  If you compare raw coverage data, keep the set of listeners fixed.
  In tests on CPython 3.14 and 3.15, starting a second line listener
  changed some of the line-to-line transitions stored by coverage.py's
  `sysmon` backend. With Why active, the transitions matched coverage.py
  running alone. The covered lines and branch report agreed in all three
  runs. A collector that disables each visited line can also receive
  fewer repeat callbacks when a second collector starts. Compare the
  set of covered lines if you only need to know which lines ran.

  On CPython 3.12 and 3.13, Why may need to check the branch on every
  call while it waits for that first read. If another helper reads
  `DISCOUNT` first, Why can stop checking that branch even when other
  settings are still pending. A later test gets its own first read.
- **Imported settings** can have source locations across modules. If
  a fixture assigns `cfg.rate = 0` and another file reads `settings.rate`,
  Why checks that the two names refer to the same tracked module. Include
  the fixture, reader and settings modules when using module filters.
  Direct access to `sys.path` and `sys.platform` can also have locations.
  Why indexes global names at test boundaries. A local import, a chain
  such as `app.settings.rate`, a dynamic lookup, an in-place update or a
  name first bound to a module during the test can leave only a boundary
  change. Two line listeners can hide the lookup in a one-line helper
  such as `def price(): return cfg.RATE`. A lookup can change `cfg`
  before it returns, even when the caller gets the expected value. If
  Why cannot tell which object supplied the value, it omits that site,
  reports `attribute receiver not confirmed` and watches the next call.
  This can also happen on CPython 3.12–3.14 when a collector has already
  covered part of a function before Why starts. If the object and its
  attribute are on separate lines, the first lookup can be hidden. Why
  leaves previously covered lines disabled so the collector does not
  run its callbacks twice.
- **Unusual module globals** can make a write location ambiguous. If a
  non-string key in `globals()` collides with a setting name, Python can
  run custom equality code during assignment or deletion. If that code
  raises or writes the same setting, Why can point to an attempted or
  superseded write. The test-boundary snapshots still show the change
  that survived teardown.
- **Repeated reads** keep the first observed location for each changed
  setting in a test. For example, a pricing helper might read its regular
  rate thousands of times before it reads a changed discount. Why can skip
  repeated reads of the rate while still watching for the discount. For
  short runs, handling a few more reads can cost less than resetting the
  monitor. Why skips repeats sooner if it already had to resume tracking
  that function for this test. If the helper can also change the rate,
  Why keeps watching for writes, including during teardown. Each test
  starts with fresh read locations, even when the same settings remain
  changed. If two modules both define a setting called `rate`, reading one
  still leaves the other available as evidence. After all changed
  environment keys have been read or overwritten, Why can stop observing
  environment lookups for that test while still recording writes.
- **Class attributes** can have source locations for direct access through a
  global class name such as `Settings.flag`, or through the first argument of
  a class method or `__new__`. If a subclass inherits the setting, Why looks
  for the class that defines it. It skips ambiguous owners, custom
  metaclasses and access through instances. Dynamic calls such as
  `setattr` can leave a change visible only at the test boundary.
- **Limits** include 128 namespaces, 4,096 bindings, 64 members per sampled
  container, 256 outstanding changes and 256 recorded events per test. The
  report shows at most three earlier tests and 12 resources per test. Why
  prioritizes observed reads, then names on the failing path and recent changes.
  The name of a variable in a traceback is only a ranking hint. Reports list
  recording limits that were reached. Up to 100 failures are queued per
  session or per xdist worker. A grouped report shows a warning if the
  session reaches this limit or loses a worker.
- **Blind spots** include native code, changes before a module's first
  snapshot, dynamically generated functions outside the tracked namespaces,
  deep object graphs, mutations that leave the same cache size,
  reused identities for other objects, other threads, files, databases and
  external services.
  Worker histories are separate. A class- or session-scoped fixture may
  intentionally keep a setting active. A changed setting can be unrelated.

## What is shared

Reports include project paths, test and fixture names, setting and attribute
names, exception types, line numbers and short test identifiers. They omit
raw parameter IDs, environment values, local variables, arguments, return
values and exception messages. Identifiers distinguish parameterized tests
but are not a secrecy guarantee. A command is shown only for simple,
non-parameterized IDs. Other pytest output, plugins and the tests themselves
can still print private data. Review reports before sharing them.

The JSON document has a `schema` of `traceflow.why/1`. Use `verdict`,
`failure`, `candidates`, `checks`, `capture` and `limits` for automation.
The optional `shuffle_seed` and `randomly_seed` record the respective seeds.
The `sequence reproduced` verdict adds `sequence.tests`, `sequence.searched`
and `sequence.command`. The command is omitted as a null value if a test
ID needs quoting or the command is too long. In `checks`, `positions`
refer to original test numbers. Changes listed in `candidates` are observations
and can be empty even when a sequence was reproduced.
These documents are separate from the call recordings read by `traceflow diff`.
A diagnostic or report-writing error is reported separately and leaves the
original pytest status intact.
