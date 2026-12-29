"""CLI for viewing test order evidence from one or more saved runs."""

import argparse
import json
from pathlib import Path

from .._output import print_text
from .._reports import write_new
from ..cli import _positive
from .report import _location, render_page
from .triage import REPRODUCED, summarize


def _count(n, noun):
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _group_lines(group, limit):
    earlier = group["earlier"]
    verdict = group["verdict"]
    yield ""
    yield f"{verdict.capitalize()} · {_count(group['tests'], 'test')}"
    for i, test in enumerate(earlier, 1):
        prefix = "After" if verdict in REPRODUCED else "Read from"
        if verdict == "sequence reproduced":
            prefix = f"{i}."
        yield f"  {prefix}  {test['name']}"
    for read in group["reads"][:3]:
        write = read["write"]
        source = "" if len(earlier) == 1 else f" from {read['earlier']['name']}"
        site = f" · write at {_location(write['site'])}" if write else ""
        yield f"  {read['tests']}/{group['tests']} read {read['name']}{source}{site}"
    for failure in group["failures"][:limit]:
        worker = f" · {failure['worker']}" if "worker" in failure else ""
        yield f"    {failure['test']['name']} · {failure['phase']} · {_location(failure['site'])}{worker}"
    remaining = len(group["failures"]) - limit
    if remaining > 0:
        yield "    " + _count(remaining, "more report")


def _lines(data, limit):
    counts = data["verdicts"]
    reproduced = sum(counts[v] for v in REPRODUCED)
    yield f"TraceFlow · {_count(data['reports'], 'report')} across {_count(data['tests'], 'distinct failing test')}"
    yield (f"{reproduced} reproduced · {counts['observed']} observed · "
           f"{counts['fails alone']} failed alone · {counts['unconfirmed']} unconfirmed")
    for group in data["groups"][:limit]:
        yield from _group_lines(group, limit)
    if len(data["groups"]) > limit:
        yield ""
        yield f"Showing {limit} of {len(data['groups'])} groups. Use --json or --html for all results."
    yield ""
    yield "A read is a clue. Reproduction confirms an order, but cannot identify the cause."


def main(argv):
    parser = argparse.ArgumentParser(
        prog="traceflow triage", allow_abbrev=False,
        description="Group saved Why reports by earlier tests. No pytest run or project import is needed.",
        epilog="Exit 0 on success, 1 for a requested check that failed, 2 for invalid input or output.",
    )
    parser.add_argument("paths", type=Path, nargs="*", metavar="PATH",
                        help="Why JSON file or directory containing why-*.json (default: .traceflow)")
    parser.add_argument("--html", type=Path, metavar="FILE", help="save a new searchable offline report")
    parser.add_argument("--limit", type=_positive, default=10, metavar="N",
                        help="show up to N groups and N reports per group in text or Markdown (default: 10)")
    parser.add_argument("--fail-on-reproduced", action="store_true",
                        help="exit 1 if any report reproduced an order or sequence")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="print all groups as JSON")
    output.add_argument("--markdown", action="store_true", help="print a Markdown job summary")
    opts = parser.parse_args(argv)
    try:
        data = summarize(opts.paths)
        if opts.html:
            page = render_page("triage.html", json.dumps(data, separators=(",", ":"), allow_nan=False))
            write_new(opts.html, page)
    except FileExistsError:
        parser.error(f"{opts.html} already exists. Choose a new file.")
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    if opts.json:
        print(json.dumps(data, indent=2, allow_nan=False))
    else:
        if opts.markdown:
            print("## TraceFlow test order\n")
        for line in _lines(data, opts.limit):
            print_text("    " + line if opts.markdown else line)
    return int(opts.fail_on_reproduced and any(data["verdicts"][v] for v in REPRODUCED))
