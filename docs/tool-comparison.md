# Choosing a Python diagnostic tool

The TraceFlow development build focuses on local investigation. A developer
can start with a slow script or a failing suite, inspect an offline report,
then compare a fix or verify a test order. Its runtime stays standard-library
only. The pytest plugin requires pytest 7 or newer.

## Performance

| Tool and useful behavior | What TraceFlow adopted | When the other tool is useful |
| --- | --- | --- |
| [cProfile](https://docs.python.org/3.12/library/profile.html) records deterministic call counts and separates self and cumulative time. | Keep exact call tracing available alongside sampling. Use `traceflow --summary app.py` and `traceflow diff` to count repeated work. | Use cProfile for standard pstats workflows and C function call statistics. |
| [Pyinstrument](https://pyinstrument.readthedocs.io/en/latest/how-it-works.html) profiles elapsed time including waits. Its [CLI](https://pyinstrument.readthedocs.io/en/latest/guide.html) offers several output formats. | `traceflow --profile` weights stacks by observed time and shows the active project lines. The `Profiler` context manager measures a block. | Pyinstrument has async-aware attribution. TraceFlow sees only stacks active at a tick. |
| [py-spy](https://github.com/benfred/py-spy) can inspect running interpreters from outside the process and export flame graphs. | Switch between caller and callee directions, filter threads and export elapsed stacks. | Choose py-spy for attaching to a running process, sampling native code on supported systems or investigating subprocesses. |
| [Speedscope](https://github.com/jlfwong/speedscope) lets a user switch between chronological and grouped views. | `--speedscope` exports [sampled or evented profiles](https://www.speedscope.app/file-format-schema.json) from the same CLI. Each thread keeps its time gaps. | Use the Speedscope viewer to inspect chronology and compare with profiles from other tools. |
| [pytest-benchmark](https://pytest-benchmark.readthedocs.io/en/latest/usage.html) supports saved benchmarks and failure thresholds. | Compare the same function across two scripts by file and name. Apply per-function millisecond thresholds to either recording mode. | Use pytest-benchmark for repeated benchmark rounds, warmup, statistical summaries and historical baselines. TraceFlow compares two recordings. |

## Test order

| Tool and useful behavior | What TraceFlow adopted | What to keep in mind |
| --- | --- | --- |
| [pytest-randomly](https://github.com/pytest-dev/pytest-randomly) prints a repeatable seed, groups tests and can reset several random generators. | `--traceflow-shuffle` orders tests by seed. If pytest-randomly is already in use, Why can reuse its seed during verification. | Pick one ordering plugin. TraceFlow's own shuffle leaves random data generators alone. Seeds are specific to each algorithm. |
| [Django's test runner](https://docs.djangoproject.com/en/dev/internals/contributing/writing-code/unit-tests/) offers pair and bisection checks. [pytest-find-dependencies](https://pypi.org/project/pytest-find-dependencies/) diagnoses order problems. | Why first checks likely pairs. The optional `--traceflow-bisect` tries dropping groups of tests while preserving the failing sequence. | The search is limited to passing tests in a recent window. Verification uses fresh processes with a shared budget. External state can persist. |
| [pytest-rerunfailures](https://github.com/pytest-dev/pytest-rerunfailures) can rerun a failure. | Check a failing test alone and with earlier tests, including a target-first control. Compare phase, exception type, file and line. | Diagnostic replays leave the original suite status intact. A reproduction does not prove the cause. |
| [pytest-xdist](https://pytest-xdist.readthedocs.io/en/stable/known-limitations.html) distributes work across workers. [pytest-cov](https://pytest-cov.readthedocs.io/en/stable/contexts.html) can record coverage per test. | Keep the plugin inactive until requested. Respect an existing trace hook in test-body recording and leave it installed during Why. | Why histories are local to each worker. Use one worker for shuffling and verification. Coverage contexts answer which tests ran a line. Why asks which earlier tests change the result. |

## Evidence

- The [profiling comparison](../benchmarks/profiling/README.md) gives a
  reproducible recording-cost benchmark against the standard library,
  Pyinstrument and the previous TraceFlow release. Times depend on the
  interpreter, workload and machine.
- The [test-order suite](../benchmarks/why/README.md) pins 20 affected tests
  in five projects. A separate experiment filters out the known state
  changes and moves each trigger through three positions.
- The [profiling guide](profiling.md) and [Why guide](why.md) cover
  limitations and data recorded in files. No browser service is required
  for TraceFlow HTML reports.
