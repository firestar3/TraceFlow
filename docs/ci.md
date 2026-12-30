# TraceFlow in CI

## Investigate a test order failure

This example runs the suite once. A failure still fails the job.
`--traceflow-github` writes a
[workflow annotation and job summary](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-commands).
The separate [artifact step](https://github.com/actions/upload-artifact)
makes the offline reports downloadable. Remove that step if test names,
resource names or project paths should stay on the runner.

```yaml
name: Investigate pytest failures
on: pull_request
permissions:
  contents: read
jobs:
  tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          persist-credentials: false
      - uses: actions/setup-python@v7
        with:
          python-version: "3.12"
      - run: python -m pip install . "traceflow-py[pytest]==2.1.0"
      - run: python -m pytest --traceflow=why --traceflow-github --traceflow-triage --traceflow-dir why-reports
      - uses: actions/upload-artifact@v7
        if: failure()
        with:
          name: pytest-why
          path: |
            why-reports/why-*.html
            why-reports/why-*.json
            why-reports/triage*.html
            why-reports/triage*.json
          if-no-files-found: ignore
          retention-days: 5
```

The example targets 2.1.0. Until release, install the local wheel with
the pytest extra or run `python -m pip install -e ".[pytest]"` from a
TraceFlow checkout. Install your project's test dependencies as usual.

The grouped report covers just the failing session. For a short Markdown
summary of several saved reports, use a fresh directory for each job.
Run the following step before uploading artifacts. It reads only the
individual Why JSON files, without running pytest again.

```yaml
      - name: Group test order evidence
        if: failure() && hashFiles('why-reports/why-*.json') != ''
        run: traceflow triage why-reports --markdown --limit 5 >> "$GITHUB_STEP_SUMMARY"
```

Only enable `--traceflow-verify` when the runner and test data are disposable and tests
are safe to repeat. Start with `--traceflow-max-replays 3 --traceflow-timeout 30`
to cap the extra work. Use a single worker. See the
[Why guide](why.md) for evidence levels and limitations.

## Compare two revisions in CI

Pick a short, deterministic workload that runs on both revisions. Use the same input,
Python version, tracing options and dependency versions. A call count is usually a
more stable check on a shared runner than a timing limit.

This GitHub Actions example runs the same script in the base and proposed trees of
a pull request. Replace `examples/orders.py` with your workload. The example needs
only the standard library. Install any project dependencies before recording.

```yaml
name: Compare traces
on: pull_request
permissions:
  contents: read
jobs:
  compare:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          ref: ${{ github.event.pull_request.base.sha }}
          path: base
          persist-credentials: false
      - uses: actions/checkout@v7
        with:
          ref: ${{ github.event.pull_request.head.sha }}
          path: proposed
          persist-credentials: false
      - uses: actions/setup-python@v7
        with:
          python-version: "3.12"
      - run: python -m pip install traceflow-py==2.1.0
      - run: traceflow --root . --json ../before.json examples/orders.py
        working-directory: base
      - run: traceflow --root . --json ../after.json examples/orders.py
        working-directory: proposed
      - run: |
          traceflow diff before.json after.json --fail-on-extra-calls 0 \
            --markdown >> "$GITHUB_STEP_SUMMARY"
```

Recording executes the script with the runner's permissions. Run untrusted pull
requests on isolated runners without secrets. Comparing JSON executes neither script.

## Read the comparison

TraceFlow matches calls by relative filename and function name. Line numbers can
change. Methods with the same name in one file share a row. Renaming a file or
function produces a removal and an addition. For a function that gained calls,
the comparison shows the recorded caller with the largest increase, when available.

Traced time adds the durations of top-level calls. Self time sums each function's
time after subtracting its recorded children. Errors count calls that raised, even
if a parent handled the exception. The last three numeric columns show changes.
Text and Markdown show up to 20 rows by default, with failures first. Use
`--limit 50` to see more or `--json` to get every row on stdout.

| Status | Meaning |
| --- | --- |
| 0 | Comparison succeeded. Every function stayed within the specified limits, or no limits were specified. |
| 1 | At least one function exceeded `--fail-on-extra-calls N` or `--fail-on-extra-ms MS`. |
| 2 | Invalid arguments or reports, including truncated or known incomplete traces. A limit check also requires calls in both reports. |

Limits apply independently to each function, including new functions. An increase
exactly equal to the limit passes. For example, `--fail-on-extra-calls 3` allows
three extra calls to each function. `--fail-on-extra-ms 10` allows an additional
10 ms of cumulative self time per function. Leave room for run-to-run variation.
All rows count toward the result, even when the display is limited.

Use JSON from `traceflow --json` or the pytest plugin. Decorator exports are
JSON Lines and have a different format. If a report is truncated, record again
with a higher call limit. Check that both scripts finished successfully when
using 1.9.0 reports, which lack the incomplete-run flag.

## Keep traces from failing tests

After installing your project's test dependencies, add these steps to the test job.
Use a fresh directory for each run. Review filenames, function names and exception
types before sharing reports. Argument values and exception messages are omitted.

```yaml
      - run: python -m pip install "traceflow-py[pytest]==1.10.0"
      - run: python -m pytest --traceflow=failed --traceflow-dir traceflow-reports
      - uses: actions/upload-artifact@v7
        if: failure()
        with:
          name: failing-test-traces
          path: traceflow-reports/
          if-no-files-found: ignore
          retention-days: 7
```

The plugin requires pytest 7 or later and traces calls under pytest's project
root on the test thread. It skips tests with an active trace hook. Each saved
test has an HTML page and a JSON file with the same stem. Existing reports are
preserved on reruns.

If coverage still owns the trace hook when the test body ends, TraceFlow
leaves the new hook in place. It also respects an explicit `sys.settrace(None)`.
If a fixture restores an expired TraceFlow hook during teardown, it retires
on the next call so recording can start normally for the next test.

Check `incomplete` in the saved JSON before comparing call counts. A tool that
temporarily replaces the hook and restores it during the same call can leave
a gap that TraceFlow cannot detect. Run the tools separately if you need a
complete call recording. To investigate test order while coverage is running,
see [Why and coverage](why.md#what-the-recorder-can-see).
