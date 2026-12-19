"""Run a script as __main__ and describe its Python calls on stderr."""

import argparse
import runpy
import sys
from pathlib import Path

from . import __version__
from ._collector import Recorder
from ._report import render_html, render_json


def _positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return n


def _parse(argv):
    parser = argparse.ArgumentParser(
        prog="traceflow", allow_abbrev=False,
        description="Trace a Python script without adding decorators. Try traceflow --demo.",
        epilog="Put TraceFlow options before the script. The script runs with your permissions. "
               "Compare two JSON reports with traceflow diff BEFORE AFTER. See traceflow diff --help.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--demo", action="store_true", help="trace the built-in checkout example")
    parser.add_argument("--root", type=Path, metavar="DIR",
                        help="include modules under DIR (default: script only)")
    parser.add_argument("--max-depth", type=_positive, metavar="N",
                        help="trace at most N levels (1 shows top-level calls)")
    parser.add_argument("--max-calls", type=_positive, default=10000, metavar="N",
                        help="record at most N calls (default: 10000)")
    parser.add_argument("--summary", action="store_true",
                        help="show the top 20 functions by self time instead of the tree")
    parser.add_argument("--html", type=Path, metavar="FILE", help="write an offline HTML report")
    parser.add_argument("--json", type=Path, metavar="FILE", help="write machine-readable call data")
    parser.add_argument("--force", action="store_true", help="replace existing reports")
    parser.add_argument("script", nargs="?", help="Python file to run")
    parser.add_argument("args", nargs=argparse.REMAINDER, help="arguments passed to the script")
    opts = parser.parse_args(argv)
    if opts.demo:
        if opts.script or opts.root:
            parser.error("--demo cannot be combined with a script or --root")
        opts.script = str(Path(__file__).with_name("_demo.py"))
    if not opts.script:
        parser.error("provide a Python script or use --demo")
    script = Path(opts.script).resolve()
    if not script.is_file():
        parser.error(f"script not found: {opts.script}")
    if opts.root:
        opts.root = opts.root.resolve()
        if not opts.root.is_dir() or opts.root not in script.parents:
            parser.error("--root must be a directory containing the script")

    # Check all paths before running potentially expensive or stateful code.
    # Resolve before the script gets a chance to change working directory.
    used = [script]
    for kind in ("json", "html"):
        dest = getattr(opts, kind)
        if dest is None:
            continue
        dest = (Path.cwd() / dest).resolve()
        if not dest.parent.is_dir() or (dest.exists() and not dest.is_file()):
            parser.error(f"invalid report destination: {dest}")
        if any(dest == p or (dest.exists() and p.exists() and dest.samefile(p)) for p in used):
            parser.error("script and report paths must all be different")
        if dest.exists() and not opts.force:
            parser.error(f"{dest} already exists (use --force to replace it)")
        used.append(dest)
        setattr(opts, kind, dest)
    return opts, script


def _say(message):
    print(message, file=sys.stderr)


def _tree(calls):
    # A later sibling changes the previous child's connector from └ to ├.
    branches = []
    last = [True] * len(calls)
    for i, call in enumerate(calls):
        if call.depth < len(branches):
            last[branches[call.depth]] = False
        branches[call.depth:] = [i]
    branches.clear()
    for call, end in zip(calls, last):
        depth = call.depth
        prefix = "".join(branches[:depth - 1]) if depth else ""
        if depth:
            prefix += "└── " if end else "├── "
            branches[depth - 1:] = ["    " if end else "│   "]
        error = f" ! {call.exception}" if call.exception else ""
        _say(f"{prefix}{call.name}()  {call.duration_ms:.3f} ms{error}")


def _summary(calls):
    totals = {}
    for call in calls:
        key = (call.name, call.filename, call.lineno)
        count, elapsed = totals.get(key, (0, 0.0))
        totals[key] = count + 1, elapsed + call.self_ms
    _say("   Self (ms)    Calls  Function")
    ranked = sorted(totals.items(), key=lambda item: item[1][1], reverse=True)
    for (name, filename, line), (count, elapsed) in ranked[:20]:
        _say(f"{elapsed:12.3f} {count:8}  {name}  ({filename}:{line})")


def _output(opts, script, recording, incomplete):
    calls = recording.calls
    if not calls:
        _say("TraceFlow: no matching function calls. Try --root DIR to include other files.")
    elif opts.summary:
        _summary(calls)
    elif not (opts.html or opts.json):
        _tree(calls)
    if recording.truncated:
        _say(f"TraceFlow: showing the first {len(calls)} calls. Increase --max-calls for more.")

    title = "Checkout demo" if opts.demo else script.name
    for kind, dest in (("html", opts.html), ("json", opts.json)):
        if dest is None:
            continue
        if kind == "html":
            text = render_html(title, calls, recording.truncated)
        else:
            text = render_json(title, calls, recording.truncated, incomplete=incomplete)
        with dest.open("w" if opts.force else "x", encoding="utf-8") as f:
            f.write(text)
        _say(f"TraceFlow: wrote {dest}")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["diff"]:
        from ._diff_cli import main as diff
        return diff(argv[1:])
    opts, script = _parse(argv)
    recording = Recorder(script, opts.root, opts.max_depth, opts.max_calls)
    old_argv, old_path = sys.argv, sys.path
    sys.argv = [opts.script] + opts.args
    sys.path = [str(script.parent)] + old_path[1:]
    status = 0
    incomplete = True
    try:
        with recording:
            runpy.run_path(opts.script, run_name="__main__")
        incomplete = False
    except SystemExit as exc:
        incomplete = exc.code is not None and exc.code != 0
        raise
    finally:
        sys.argv, sys.path = old_argv, old_path
        # Keep partial reports on failure, without replacing a script's
        # original exception or SystemExit with a file-writing error.
        try:
            _output(opts, script, recording, incomplete)
        except OSError as exc:
            _say(f"TraceFlow: could not write report: {exc}")
            status = 1
    return status
