"""Run a script as __main__ and describe its Python calls on stderr."""

import argparse
import runpy
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import MAGIC_NUMBER
from pathlib import Path
from pkgutil import get_importer
from types import ModuleType

from . import __version__
from ._collector import Recorder
from ._exit import successful_exit
from ._output import print_text
from ._report import render_html, render_json


def _positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return n


def _parse(argv):
    parser = argparse.ArgumentParser(
        prog="traceflow", allow_abbrev=False,
        description="Trace a Python script or sample its stacks. Try traceflow --demo or traceflow --profile --demo.",
        epilog="Put TraceFlow options before the script. The script runs with your permissions. "
               "Compare runs with traceflow diff BEFORE AFTER. "
               "Group saved pytest failures with traceflow triage [DIRECTORY].",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--demo", action="store_true", help="trace the built-in checkout example")
    parser.add_argument("--root", type=Path, metavar="DIR",
                        help="include modules under DIR (default: script only, script directory with --profile)")
    parser.add_argument("--max-depth", type=_positive, metavar="N",
                        help="trace at most N levels (1 shows top-level calls)")
    parser.add_argument("--max-calls", type=_positive, metavar="N",
                        help="record at most N calls (default: 10000)")
    parser.add_argument("--summary", action="store_true",
                        help="show the top 20 functions by self time instead of the tree")
    group = parser.add_argument_group("sampling")
    group.add_argument("--profile", action="store_true", help="sample Python stacks by elapsed time")
    group.add_argument("--interval-ms", type=float, metavar="MS", help="sampling delay in milliseconds (default: 5)")
    group.add_argument("--threads", action="store_true", help="include other threads running project code")
    group.add_argument("--max-samples", type=_positive, metavar="N",
                       help="record at most N samples across all threads (default: 50000)")
    parser.add_argument("--speedscope", type=Path, metavar="FILE", help="write a Speedscope JSON timeline")
    parser.add_argument("--html", type=Path, metavar="FILE", help="write an offline HTML report")
    parser.add_argument("--json", type=Path, metavar="FILE", help="write machine-readable recording data")
    parser.add_argument("--force", action="store_true", help="replace existing reports")
    parser.add_argument("command", nargs=argparse.REMAINDER, metavar="script",
                        help="Python file to run and arguments passed to the script")
    opts = parser.parse_args(argv)
    command = opts.command
    if command[:1] == ["--"]:
        command = command[1:]
    opts.script = command[0] if command else None
    opts.args = command[1:]
    if opts.profile:
        if opts.max_depth or opts.max_calls:
            parser.error("--max-depth and --max-calls apply to exact traces. Use --max-samples with --profile.")
    elif opts.threads or opts.max_samples or opts.interval_ms is not None:
        parser.error("--threads, --max-samples and --interval-ms require --profile")
    if opts.demo:
        if opts.script or opts.root:
            parser.error("--demo cannot be combined with a script or --root")
        opts.script = str(Path(__file__).with_name("_profile_demo.py" if opts.profile else "_demo.py"))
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
    for kind in ("json", "html", "speedscope"):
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
    if opts.profile:
        from .profiling import Profiler
        if not callable(getattr(sys, "_current_frames", None)):
            parser.error("profiling requires sys._current_frames()")
        try:
            interval = opts.interval_ms if opts.interval_ms is not None else 5
            recording = Profiler(opts.root or script.parent, interval_ms=interval,
                                 threads=opts.threads, max_samples=opts.max_samples or 50000)
        except ValueError as error:
            parser.error(str(error))
        recording._script = script
    else:
        recording = Recorder(script, opts.root, opts.max_depth, opts.max_calls or 10000,
                             timeline=bool(opts.speedscope))
    return opts, script, recording


def _say(message):
    print_text(message, file=sys.stderr)


def _write(dest, text, force):
    with dest.open("w" if force else "x", encoding="utf-8") as f:
        f.write(text)
    _say(f"TraceFlow: wrote {dest}")


def _profile_output(opts, script, recording, incomplete):
    import json

    from . import _profile_report

    data = recording._report("Checkout demo" if opts.demo else script.name)
    for line in _profile_report.summary(data):
        _say(line)
    if opts.html:
        _write(opts.html, _profile_report.render_html(data), opts.force)
    if opts.json:
        _write(opts.json, json.dumps(data, allow_nan=False), opts.force)
    if opts.speedscope:
        _write(opts.speedscope, _profile_report.render_speedscope(data), opts.force)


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
    if recording.interrupted:
        incomplete = True
        _say("TraceFlow: tracing stopped early. The report is incomplete.")
    if not calls:
        _say("TraceFlow: no matching function calls. Try --root DIR to include other files.")
    elif opts.summary:
        _summary(calls)
    elif not (opts.html or opts.json or opts.speedscope):
        _tree(calls)
    if recording.truncated:
        _say(f"TraceFlow: showing the first {len(calls)} calls. Increase --max-calls for more.")

    title = "Checkout demo" if opts.demo else script.name
    if opts.speedscope:
        from ._profile_report import render_timeline
        _write(opts.speedscope, render_timeline(title, recording, incomplete), opts.force)
    for kind, dest in (("html", opts.html), ("json", opts.json)):
        if dest is None:
            continue
        if kind == "html":
            text = render_html(title, calls, recording.truncated, incomplete=incomplete)
        else:
            text = render_json(title, calls, recording.truncated, incomplete=incomplete)
        _write(dest, text, opts.force)


def _run_script(path):
    if get_importer(path) is not None:
        runpy.run_path(path, run_name="__main__")
        return
    loader = SourceFileLoader("__main__", path)
    source = loader.get_data(path)
    if source.startswith(MAGIC_NUMBER):
        runpy.run_path(path, run_name="__main__")
        return
    code = loader.source_to_code(source, path)
    del source
    module = ModuleType("__main__")
    module.__file__ = path
    module.__cached__ = None
    module.__package__ = ""
    previous = sys.modules.get("__main__")
    sys.modules["__main__"] = module
    try:
        exec(code, vars(module))  # noqa: S102
    finally:
        if previous is None:
            sys.modules.pop("__main__", None)
        else:
            sys.modules["__main__"] = previous


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["diff"]:
        from ._diff_cli import main as diff
        return diff(argv[1:])
    if argv[:1] == ["triage"]:
        from ._why.triage_cli import main as triage
        return triage(argv[1:])
    opts, script, recording = _parse(argv)
    output = _profile_output if opts.profile else _output
    old_argv, old_path = sys.argv, sys.path
    sys.argv = [opts.script] + opts.args
    sys.path = [str(script.parent)] + old_path[1:]
    status = 0
    incomplete = True
    started = False
    try:
        with recording:
            started = True
            _run_script(opts.script)
        incomplete = False
    except SystemExit as exc:
        incomplete = not successful_exit(exc)
        raise
    finally:
        sys.argv, sys.path = old_argv, old_path
        # Report errors must preserve the script's exception or exit status.
        try:
            if started:
                output(opts, script, recording, incomplete)
        except OSError as exc:
            _say(f"TraceFlow: could not write report: {exc}")
            status = 1
    return status
