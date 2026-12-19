# TraceFlow releases

## 1.9.1 · December 19, 2026

This patch fixes three tracing problems in decorators and named blocks.

- **File exports** now issue a `RuntimeWarning` when a write fails. TraceFlow retries later writes, avoids repeated warnings during an outage, and preserves the wrapped function’s return value or exception.
- **Reusable blocks** keep separate state for each entry. Nesting the same `watch_block` or sharing it across tasks and threads no longer corrupts indentation or print capture.
- **Memory tracking** stops after the last overlapping measurement if TraceFlow started it. A `tracemalloc` session started by the application stays active.

The decorator and block implementations now share output, formatting and cleanup.
Existing public signatures, CLI options and trace formats are unchanged.

```bash
python -m pip install --upgrade traceflow-py==1.9.1
python -m traceflow --version
```

[Decorator guide](https://github.com/firestar3/TraceFlow/blob/v1.9.1/docs/decorators.md) ·
[Changes since 1.9.0](https://github.com/firestar3/TraceFlow/compare/v1.9.0...v1.9.1)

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
