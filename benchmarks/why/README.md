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

## Search with no matching state

TraceFlow 2.1 adds two opt-in modes. In `bisect` the runner filters
environment and module tracking to names absent from the projects.
In config-better, the earlier test also sets `sys.platform` to `win32`.
On Linux this leaves a second clue visible to process tracking. For the
hidden-state cases only, a fixture in the disposable copy restores the
original platform after each test. The XDG variables still leak and cause
the upstream failure. Baseline and ordinary pair checks run unchanged.

Each original earlier test runs once in each of three
positions alongside the two unrelated passing tests, followed by the same
affected test. For every order, run verification once with and once without
`--traceflow-bisect`. A pass requires the exact earlier test, the same failure
site, a successful target-first control and at most nine verification processes.

Local results on Windows, CPython 3.10.5, pytest 9.2.0 and six 1.17.0 follow.

| Case | Result |
| --- | --- |
| Filtered state with pair checks only | 60 of 60 orders unconfirmed, with no candidates |
| Same orders with search enabled | 60 of 60 correctly reduced to the original earlier test |
| Replays needed | 5 each for positions 1 and 3, 6 each for position 2 |
| `bisect-controls` with independent failures | 20 of 20 failed alone, zero reproduced verdicts |

The 60 placements reuse the original 20 affected tests. The independent
failures reuse the four constructed controls in each project. These checks
measure the benefit of searching when evidence is missing. They do not
estimate performance on arbitrary flaky suites.

## How far the replay budget goes

The [order tests](../../tests/test_why_order.py) also simulate a full
64-test window with a deterministic failure. Every required predecessor
must be present. Other tests have no effect. Three replays cover the
target alone, the full order and the target-first check. There are no
state-based candidate pairs or other failures sharing the budget.

| Required predecessors | Positions checked | Replay budget | Longest verified sequence before the target |
| --- | ---: | ---: | ---: |
| One | 64 | 9 | 6 |
| One | 64 | 13 | 1 |
| Two | 2,016 | 16 | 6 |
| Two | 2,016 | 24 | 2 |

These are simulated checks of the search algorithm. A real suite can have
multiple causes, unstable outcomes or interactions that mask a failure.
Narrow the selection first. If the report shows `replay budget` and more
reruns are safe, try `--traceflow-max-replays=16` with verification and
bisection. The limit covers all failures in the session.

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
python benchmarks/why/validate.py subjects --mode bisect --mode bisect-controls --output search.json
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
and recording a previously changed setting.

Two more groups of 12 tests measure repeated reads. An earlier test changes a
module global and a class attribute. Each test reads just one of the two
settings 10,000 times. On CPython 3.12 or later, compare `repeated_global` and
`repeated_class` across modes to see how much time Why adds when a second
change remains unread. The fixture restores both prices after the module.

To measure overlapping reads and conditional branches, run

```bash
python benchmarks/why/overhead.py --readers --rounds 12 --output readers.json
```

This mode defines 512 functions that read three adjacent prices each. A test
changes 64 prices. The next tests call 64 of the functions once
(`overlap_once`) or eight times each (`overlap_eight`). Two adjacent
functions share two prices. The one-pass case measures how much work Why
does when there are few opportunities to skip repeated calls.

The `global_branch` and `class_branch` tests call the same helper 10,000
times for a regular price, then request the alternate price once. Both
prices changed earlier. Why needs to capture the late read even after it
stops recording the regular price. Each round includes 44 tests per overlap
case and 12 per branch case.

Measure your suite as well. Small test timings vary with the host, plugin
mix and project size.
