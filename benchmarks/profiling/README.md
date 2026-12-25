# Recording cost and sampling quality

These measurements compare recording during the same Python workload.
They include starting and stopping each collector. Imports, interpreter
startup, object construction, report rendering and disk writes are outside
the timer. Each observation runs in a fresh interpreter, with method order
rotated across rounds. The driver checks that every method computes the
same result and that complete traces fit the configured limit.

## Reproduce

From a checkout, in an isolated virtual environment with CPython 3.12,
install the development version, an optional comparison tool and a separate
copy of the published TraceFlow release.

```bash
python -m pip install . pyinstrument==5.1.4
python -m pip install --no-deps --target build/reference "traceflow-py==2.0.0"
python benchmarks/profiling/overhead.py --rounds 9 --pyinstrument --reference build/reference --output times.json
```

Omit `--reference` and `--pyinstrument` to run with only this checkout
installed. The [workloads](workload.py) are synthetic. A tiny-call loop
runs 250,000 price lookups. A compute loop runs a larger calculation 50,000
times. The waiting workload mixes 16,000 short calls with 16 sleeps of
15 ms each. Exact recording uses a 300,000-call limit for this experiment.
Both sampling profilers request a 5 ms interval. Pyinstrument and TraceFlow
use different observation mechanisms, so counts need not match.

## Local observations

Median elapsed milliseconds over nine rounds on Windows, CPython 3.12.10.
The development build is `2.1.0.dev0`. The columns are independent
workloads. Lower elapsed time means less time spent in that run.

| Mode | Tiny calls | Compute | Waiting |
| --- | ---: | ---: | ---: |
| Plain Python | 32.27 | 331.91 | 250.65 |
| TraceFlow sampling | 57.50 | 347.06 | 251.56 |
| TraceFlow exact | 1165.16 | 703.34 | 359.92 |
| TraceFlow 2.0.0 exact | 1173.58 | 756.73 | 339.58 |
| cProfile | 91.88 | 302.41 | 255.09 |
| Pyinstrument 5.1.4 | 99.74 | 302.16 | 261.25 |

**Read the observation count with the timing.** TraceFlow saw only two to
seven samples during the tiny-call loop. The highest self time switched
between `cpu` and `price`. Pyinstrument recorded a median of 19 samples
on that workload. Use exact tracing for a reliable call count.
TraceFlow ranked `calculate_tax` first in all nine compute runs and `lookup`
first in all nine waiting runs. The median counts were 31 and 45 observations.

The machine's CPU timings varied substantially. Plain compute ranged from
246.29 to 612.57 ms and sampled compute ranged from 299.94 to 546.62 ms.
Even the waiting loop had one sampled run at 872.89 ms. The low compute
medians for cProfile and Pyinstrument illustrate why a single comparison
cannot establish a speedup over plain Python. Repeat with your own workload.

## Compare hotspots on real libraries

Use CPython 3.10 with the two pinned checkouts for Engfmt and
python-httpproblem described in the [test-order benchmark](../why/README.md).
Install `six==1.17.0` alongside TraceFlow. As with the test-order experiment,
use a disposable environment without credentials. The workload imports and
runs third-party code from the local checkouts.

```bash
python benchmarks/profiling/hotspots.py subjects --rounds 9 --output hotspots.json
```

After warmup, [the script](hotspots.py) ranks project functions by cProfile
inline time and then repeats the workload with TraceFlow. It checks identical
results, records the top three sampled functions, and looks up the rank of
TraceFlow's leader in the cProfile recording.

On CPython 3.10.5 on Windows, `problem_http_response` led both recordings in
all nine HTTP response runs. Engfmt's `to_eng` led cProfile and seven of
nine TraceFlow runs. The two other sampled leaders were `__new__` and
`__format__`, second and third in the cProfile run. Each sampled run
contained 54 to 122 observations. This checks two code paths. The profilers
attribute library calls differently, and a short sample can change the order.
