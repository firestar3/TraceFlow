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
| **Fails alone** | The same failure occurred without the earlier test. Why suppresses candidates. | Debug the failure site first. |
| **Unconfirmed** | No matching read, no usable candidate, incomplete checks, a different failure or ambiguous order. | Inspect the recorded limits and actual check results. Keep the original order for multi-test interactions. |

A reproduced pair identifies an order that triggered the failure once. It
cannot prove which resource caused it or guarantee the next run will fail.
Suggested fixes are guidance. TraceFlow never edits tests.

## Control recording and cost

| Option | Default and effect |
| --- | --- |
| `--traceflow=why` | Off by default. Use instead of `failed` or `all` for order diagnostics. |
| `--traceflow-dir DIR` | Write reports under `.traceflow` relative to the invocation directory. Existing files are preserved. |
| `--traceflow-env KEY` | Watch only this environment key. Repeat for several keys. By default all environment names except `PYTEST_CURRENT_TEST` are eligible. |
| `--traceflow-module NAME` | Watch globals in a loaded module or package prefix. Repeat to add more. The default is project modules under pytest's root, excluding common virtual environments and TraceFlow itself. |
| `--traceflow-verify` | Allow fresh pytest runs after the suite. Use one worker, with `-n0` if using xdist. |
| `--traceflow-max-replays N` | At most 9 child processes across the entire session. An immediate match normally takes three. |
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
  discovered modules start with their first snapshot. A setting restored to
  its initial state drops out of the history.
- **CPython 3.12 and newer** can use local
  [monitoring events](https://docs.python.org/3/library/sys.monitoring.html)
  for environment access, direct global loads and stores, and selected direct
  `tracemalloc` calls in loaded code. A fixture attribution includes its scope
  when available. Why leaves existing debugger and profiler hooks alone.
  If both available tool slots are busy, it continues with boundary comparisons.
- **Limits** include 128 namespaces, 4,096 bindings, 64 members per sampled
  container, 256 outstanding changes and 256 recorded events per test. The
  report shows at most three earlier tests and 12 resources per test. Why
  prioritizes observed reads, then names on the failing path and recent changes.
  The name of a variable in a traceback is only a ranking hint. Reports list
  recording limits that were reached. Up to 100 failures are queued per session.
- **Blind spots** include native code, dynamically imported or generated
  functions, deep object graphs, mutations that leave the same cache size,
  identity reuse, other threads, files, databases and external services.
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
These documents are separate from the call recordings read by `traceflow diff`.
A diagnostic or report-writing error is reported separately and leaves the
original pytest status intact.
