# Reproducing test order failures

These are 20 distinct affected pytest tests from the
[iPFlakies dataset](https://doi.org/10.5281/zenodo.6176417).
[The authors describe the labels here](https://sites.google.com/view/ipflakies/home).
The [manifest](cases.json) fixes the original commit, earlier test and four
affected tests for each repository. Each pair matches a row marked `victim`
in `Minimized.csv`. The upstream source and tests are unchanged.

## What is counted

| Project | Earlier test | State checked in Why | Affected tests |
| --- | --- | --- | ---: |
| [Accessify](https://github.com/dmytrostriletskyi/accessify/tree/6b7cf8657ffe18cd6a43c6cfb73b071084f0331e) | `test_disabling_accessify` | `DISABLE_ACCESSIFY` | 4 |
| [Config Better](https://github.com/kade-robertson/config-better/tree/c14638da3fe95a669a04db2602e1f6ea15591c36) | `test_xdg_cache` | XDG environment settings | 4 |
| [python-httpproblem](https://github.com/cbornet/python-httpproblem/tree/0b08139277e9cba02339eeb0996c0910d047274a) | `test_set_serialize_function` | `SERIALIZE_METHOD` | 4 |
| [base10](https://github.com/mattdavis90/base10/tree/93577e85215e4cd7f02a504ff6a23501d56a1748) | `test_metric_helper_kwargs` | `MetricHelper` class attributes | 4 |
| [Engfmt](https://github.com/kenkundert/engfmt/tree/b908ef69aa7941e561019e24f969703f3234753b) | `test_number_recognition` | `engfmt.Spacer` | 4 |

There are **five distinct earlier tests**. The cases were selected for
reproducibility on Python 3.10 with few dependencies. They share five types
of failure within these revisions. This is a regression suite, not a random
sample or evidence of a general detection rate.

## Release checks

For 2.0.0 the local run used Windows, CPython 3.10.5, pytest 9.2.0 and
six 1.17.0. Engfmt's original regular expression prevents collection on
newer Python versions. The remaining compatibility suite runs separately.

| Mode | Acceptance condition | Result |
| --- | --- | --- |
| `baseline` | Without TraceFlow, each affected test passes alone, fails second and passes in reverse order. | 60 of 60 expected exits |
| `why` | The original pair fails. The report identifies the earlier test and expected state, then verifies all three orders in fresh processes. | 20 of 20 |
| `mixed` | Two extra passing tests each leave an unrelated environment variable behind between the original tests. Verification must isolate the original pair. | 20 of 20 |
| `controls` | Four constructed tests per project fail independently after the same earlier test. The reporter must suppress candidates when the test fails alone. | 20 of 20 failed alone, zero reproduced verdicts |

The last two modes add separate test files to temporary copies. The 20 mixed
runs reuse the same affected tests. The 20 negative controls are synthetic.
Neither group adds more real failures to the total. A successful replay
checks test order, failure phase, exception type, project file and line.
It does not establish which specific value caused the failure. There was
no timed study with developers or comparison of human debugging speed.

## Run in a disposable environment

Use an isolated runner with no secrets and a fresh Python 3.10 environment.
This executes third-party code. Temporary directories and a restricted
environment are useful for cleanup but are not a security boundary.

From a TraceFlow checkout, install the package and test dependencies.

```bash
python -m pip install . pytest==9.2.0 six==1.17.0
```

Clone each upstream repository under `subjects/<name>` and check out the exact
commit listed in `cases.json`. This snippet does so from the repository root.

```python
import json
from pathlib import Path
import subprocess

cases = json.loads(Path("benchmarks/why/cases.json").read_text(encoding="utf-8"))
for name, case in cases.items():
    folder = Path("subjects") / name
    folder.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    subprocess.run(["git", "fetch", "--depth=1", "https://github.com/" + case["repo"] + ".git",
                    case["commit"]], cwd=folder, check=True)
    subprocess.run(["git", "checkout", "--detach", case["commit"]], cwd=folder, check=True)
```

```bash
python benchmarks/why/validate.py subjects --output results.json
```

Select a subset with `--project accessify --mode mixed`. Use
`--workers 2` to run independent cases concurrently. The validator returns
nonzero on any mismatch. In [CI](../../.github/workflows/test.yml), each
project runs on a separate read-only job before release.

## Measure recording overhead

```bash
python benchmarks/why/overhead.py --rounds 12 --output times.json
```

The timer wraps pytest's full test protocol, including setup, teardown
and recorder hooks. It excludes collection, interpreter startup and replay
processes. Modes rotate after each round. Each gets one warmup round.
The output includes each round and the median of the per-round medians.

Compare plain pytest, an installed but inactive plugin and `--traceflow=why`.
Each round includes 72 calculation tests, 36 tests with a short sleep and
two groups of 50 tests reading an environment variable 50 times. Between
groups a passing test changes the setting. This exercises both idle recording
and recording a previously changed setting. Measure your suite as well.
Small test timings vary with the host, plugin mix and project size.
