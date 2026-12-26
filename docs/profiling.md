# Find where a Python script spends time

Use `traceflow --profile` for a long job or a loop that makes thousands of
short calls. It samples Python stacks on a timer. The existing `traceflow`
command records calls and exceptions individually and can answer questions
about exact counts.

These commands use the development build. Run `python -m pip install .`
in an isolated environment from the checkout to try them.

## Open a profile

```bash
traceflow --profile --demo --html checkout.html --json checkout.json
traceflow --profile --threads --root . --speedscope app.speedscope.json app.py --batch 100
```

Options go before the script. TraceFlow runs it as `__main__`, leaves its
arguments and standard output to the program, and prints a hotspot table to
standard error. Files are written after the run. Use `--force` to replace
an existing report. If the script exits with an error, the original error
and exit code are preserved and the recording is marked incomplete.

Open the HTML file directly. It contains its own data, styles and JavaScript.

1. Start at **Most self time**. The location is the line seen most often by
   elapsed weight while that function was the deepest matching frame. A line
   calling a database driver can include the wait for a reply.
2. In **Call tree**, read down from the entry point. The width of each block
   shows its share of sampled time for that path. Teal marks frames with
   self time. Select a wide block to zoom in, then press Escape or use
   **Up one level** to restore its parent.
3. Switch to **Callers** to put the deepest frames first and see what led to
   each one. Select a thread to separate time in a worker from time spent
   waiting for it.
4. **Find** highlights matching function names and files and filters the table.
   Sorting by **Total time** includes descendants. A recursive function gets
   its inclusive time once per stack. Select a file location to inspect the
   distribution of sampled self time by line.

Graph widths and table shares use the current selection. **Samples** in the
table counts observations with that function at the leaf. A blank part of a
row can represent time in its parent. Very narrow blocks can be too small
for a label. Use search or zoom into their parent.

## Choose what to measure

| Option | Behavior |
| --- | --- |
| `--root DIR` | Include project files within this directory. It must contain the script. The default is the script's directory. |
| `--interval-ms MS` | Request a delay between observations, default 5 ms, range 0.1 to 60,000. Smaller values can increase overhead. |
| `--threads` | Include other Python threads with matching project frames. By default only the thread running the script is sampled. |
| `--max-samples N` | Retain up to 50,000 stack observations by default, shared across threads. The script continues if recording stops. |
| `--html FILE` | Write an offline interactive flame graph and hotspots table. |
| `--json FILE` | Write a TraceFlow profile for analysis and `traceflow diff`. |
| `--speedscope FILE` | Write a [Speedscope](https://github.com/jlfwong/speedscope) file. Each sampled thread gets its own time axis. Unobserved gaps have empty stacks. |

For a short script, run `traceflow --speedscope events.json script.py` to
get an exact timeline of recorded calls. Select `--root` as needed. Exact
timelines are single-threaded and preserve recursive entries and exits.
`--max-depth` filters visible calls and `--max-calls` caps the recording.
Once a call exceeds the limit, TraceFlow finishes any open calls before
releasing its hook. If the program removes or replaces the hook and leaves
the recording interrupted, TraceFlow closes open frames at the last
observation. The command line and pytest plugin mark the report incomplete.
`traceflow diff` rejects incomplete and truncated recordings.

## Profile a block in a running program

```python
from pathlib import Path
from time import sleep

from traceflow.profiling import Profiler


def read_price():
    sleep(0.03)


with Profiler(root=Path.cwd(), interval_ms=5) as profile:
    for _ in range(12):
        read_price()

Path("prices.html").write_text(profile.to_html("Price lookup"), encoding="utf-8")
print(len(profile.report()["samples"]))
```

Save the example as a Python file inside the root. Interactive cells and
`<stdin>` do not have a project path. Read the report after leaving the
block. `report()` returns a detached dictionary, `to_html()` and
`to_speedscope()` return strings. `threads=True` and `max_samples=N`
work like the CLI options. Reusing a profiler starts a fresh recording.

## Compare two runs

```bash
traceflow --profile --json before.json process.py --batch 500
traceflow --profile --json after.json process.py --batch 500
traceflow diff before.json after.json --markdown
traceflow diff before.json after.json --fail-on-extra-ms 40 --json
```

Use equivalent inputs on a quiet machine, keep the same root and thread
setting, and repeat the measurement. Change the code between the first two
commands. A positive delta means more estimated self time in the second run.
A caller listed below a row had the largest increase in time attributed to
that function as its direct child. A threshold applies per function, and
equality passes. Sampling is noisy. Choose a margin larger than the normal
variation across repeated runs.

The comparison groups functions by project-relative path and name so moving
a definition down the file does not create a new row. Like-named functions
in a file are combined. The `--json` comparison has schema
`traceflow.profile-diff/1`. Each side records sample count, sampled and
elapsed milliseconds, interval and thread setting. A row includes `self_ms`,
`share_pct`, `samples`, `delta_ms` and an optional caller. An absent leaf
means zero observations. Use exact tracing to count calls.

Mixing a profile and an exact trace, changing the thread setting, passing an
empty or partial profile, or asking for a call-count limit on a profile
exits with status 2. Use the TraceFlow JSON files for comparison. Speedscope
files are a separate format for viewing.

## Interpret sampling limits

The profiler uses a helper thread and Python's
[stack snapshot API](https://docs.python.org/3/library/sys.html#sys._current_frames).
It does not replace `sys.settrace`, `sys.setprofile` or coverage hooks.
A runtime policy can deny frame access. The report flags interrupted sampling.

- An observation represents the elapsed time since the previous tick. The
  actual delay includes scheduling and interpreter lock contention. A long
  native call that holds the GIL can delay the sampler and bias the next
  observation. Use a longer representative workload, especially for CPU loops.
- Check the warnings before acting on a ranking. Fewer than 20 distinct
  observations trigger a low-sample warning. A long interval is flagged
  when it accounts for at least 10% of observed time and is at least four
  times the mean interval. These are heuristics. Several threads observed
  at the same instant count as one observation.
- Waiting for a file, lock or service counts as elapsed time. If a library
  lies outside the selected root, time there is attributed to the deepest
  visible project frame. Suspended async tasks, native stacks and child
  processes are outside the sampler's view.
- The last partial interval is unobserved. A short run can produce zero
  samples. Thread lifetimes are approximate and the runtime can reuse thread
  identifiers. Overlapping threads can sum to more than the elapsed duration.
- To avoid filesystem work during a snapshot, the sampler filters by the
  path recorded in each code object. A symbolic link inside the root may
  include code stored elsewhere. Use a consistent project path across runs.
- TraceFlow keeps the deepest 128 project frames, walks up to 512 frames per
  thread and bounds unique frame and stack tables at 16,384 entries each.
  Check the report for limits. The profiler never reads frame locals.

## Report format and privacy

`traceflow.profile/1` contains a `frames` array of function names, relative
files and definition lines. Each entry in `stacks` is a list of frame
indices from root to leaf. Each sample references a `stack` and a numeric
`thread`, plus the deepest visible `line`, `end_us` and `weight_us` in
microseconds. Thread 0 denotes the profiled thread. The top level also
records `duration_us`, `interval_ms`, `threads`, `incomplete`, `truncated`,
`limits`, `observations`, `longest_interval_us` and `warnings`.

Reports omit arguments, local values, return values, exception messages,
thread names and source text. They do include file and function names,
locations, timing and any title you supply. Review those before sharing.
Run scripts only in an environment where you trust them.
