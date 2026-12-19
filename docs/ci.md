# Compare two revisions in CI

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
      - run: python -m pip install traceflow-py==1.10.0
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
root on the test thread. It skips tests with an active trace hook. Run separately
from debuggers or coverage tools that use one. Each saved test has an HTML page
and a JSON file with the same stem. Existing reports are preserved on reruns.
