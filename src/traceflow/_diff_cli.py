"""Display trace comparisons in a terminal or a CI job summary."""

import argparse
import json
from pathlib import Path

from ._diff import compare
from ._output import print_text
from .cli import _positive


def _summary(result):
    old, new = result["before"], result["after"]
    return (
        f"Calls {old['calls']} -> {new['calls']} ({new['calls'] - old['calls']:+d})"
        f"  |  Traced time {old['duration_ms']:.3f} -> {new['duration_ms']:.3f} ms"
        f"  |  Calls raising exceptions {old['exceptions']} -> {new['exceptions']}"
    )


def _function(row):
    return f"{row['filename']}:{row['name']}()"


def _profile_lines(result, limit):
    before, after = result["before"], result["after"]
    yield (f"Samples {before['samples']} -> {after['samples']}"
           f"  |  Sampled time {before['sampled_ms']:.3f} -> {after['sampled_ms']:.3f} ms")
    yield from result["warnings"]
    yield " Before ms   After ms   Delta ms   Share before / after  Function"
    for row in result["functions"][:limit]:
        old, new = row["before"], row["after"]
        label = _function(row)
        if row["regressions"]:
            label += " [over limit: self_ms]"
        yield (f"{old['self_ms']:10.3f} {new['self_ms']:10.3f} {row['delta_ms']:+10.3f}"
               f"   {old['share_pct']:9.1f}% / {new['share_pct']:5.1f}%  {label}")
        caller = row["caller"]
        if caller:
            yield f"    +{caller['extra_self_ms']:.3f} ms from {_function(caller)}"


def _exact_lines(result, limit):
    yield _summary(result)
    rows = result["functions"]
    if not rows:
        yield "No calls in either report."
        return
    yield ""
    yield "   Before    After    Calls   Self (ms)   Errors  Function"
    for row in rows[:limit]:
        old, new = row["before"], row["after"]
        changes = new["calls"] - old["calls"]
        elapsed = new["self_ms"] - old["self_ms"]
        errors = new["exceptions"] - old["exceptions"]
        label = _function(row)
        if not old["calls"]:
            label += " [added]"
        elif not new["calls"]:
            label += " [removed]"
        if row["regressions"]:
            label += " [over limit: " + ", ".join(row["regressions"]) + "]"
        yield (f"{old['calls']:9d} {new['calls']:8d} {changes:+8d} {elapsed:+11.3f}"
               f" {errors:+8d}  {label}")
        caller = row["caller"]
        if caller:
            yield f"    +{caller['extra_calls']} calls from {_function(caller)}"


def _lines(result, limit):
    rows = result["functions"]
    if result.get("schema") == "traceflow.profile-diff/1":
        yield from _profile_lines(result, limit)
    else:
        yield from _exact_lines(result, limit)
    if len(rows) > limit:
        yield f"Showing {limit} of {len(rows)} functions. Use --json for all rows."
    if result["failed"]:
        count = sum(bool(row["regressions"]) for row in rows)
        yield f"Functions over limit: {count}"


def main(argv):
    parser = argparse.ArgumentParser(
        prog="traceflow diff", allow_abbrev=False,
        description="Compare two exact traces or two sampled profiles from TraceFlow JSON.",
        epilog="Exit 0 for success, 1 if any function exceeds a limit, 2 for invalid input.",
    )
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--fail-on-extra-calls", type=int, metavar="N",
                        help="allow up to N additional calls per function (exact traces only)")
    parser.add_argument("--fail-on-extra-ms", type=float, metavar="MS",
                        help="allow up to MS additional milliseconds of self time per function")
    parser.add_argument("--limit", type=_positive, metavar="N", default=20,
                        help="show the first N functions in text or Markdown (default: 20)")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print all results as JSON")
    output.add_argument("--markdown", action="store_true", help="print a Markdown job summary")
    opts = parser.parse_args(argv)
    try:
        result = compare(opts.before, opts.after, max_extra_calls=opts.fail_on_extra_calls,
                         max_extra_ms=opts.fail_on_extra_ms)
    except ValueError as exc:
        parser.error(str(exc))
    if opts.json:
        print(json.dumps(result, indent=2, allow_nan=False))
    else:
        # Indent code blocks so even filenames containing backticks stay literal.
        if opts.markdown:
            print("## TraceFlow comparison\n")
        for line in _lines(result, opts.limit):
            print_text("    " + line if opts.markdown else line)
    return int(result["failed"])
