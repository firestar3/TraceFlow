"""Redacted local reports and opt-in GitHub Actions output."""

import html
import itertools
import json
import pkgutil


def suggestion(change):
    kind, name = change["kind"], change["name"]
    if kind == "env":
        return "Use monkeypatch.setenv or monkeypatch.delenv in a function-scoped fixture so pytest restores the prior value."
    if kind == "cache":
        return "Clear this cache with cache_clear() before and after the test if the test owns it."
    if kind == "mock":
        return "Use a with patch(...) block or register patcher.stop with addCleanup immediately after start()."
    if kind == "process":
        if name == "cwd":
            return "Use monkeypatch.chdir(tmp_path) so pytest restores the working directory."
        if name == "tracemalloc":
            return "Check is_tracing() before start(). In finally, stop only the session this test started."
        if name == "sys.path":
            return "Use monkeypatch.syspath_prepend to restore the import path during teardown."
        return "Set sys.platform with monkeypatch.setattr so pytest restores it at teardown."
    if kind == "class":
        return "Use monkeypatch.setattr on the class or create a fresh subclass per test."
    return "Use monkeypatch.setattr for a binding. For a mutable registry, restore its contents in fixture teardown."


def save(directory, report):
    template = pkgutil.get_data("traceflow._why", "report.html").decode("utf-8")
    payload = json.dumps(report, indent=2, allow_nan=False)
    page = template.replace("{{data}}", payload.replace("<", r"\u003c"))
    directory.mkdir(parents=True, exist_ok=True)
    name = "why-" + report["test"]["id"]
    for number in itertools.count(1):
        stem = name if number == 1 else f"{name}-{number}"
        path = directory / (stem + ".html")
        trace = directory / (stem + ".json")
        if trace.exists():
            continue
        try:
            stream = path.open("x", encoding="utf-8")
        except FileExistsError:
            continue
        with stream, trace.open("x", encoding="utf-8") as output:
            stream.write(page)
            output.write(payload + "\n")
        return path


def _location(site):
    return f"{site['file']}:{site['line']}" if site else "site unknown"


def describe(report, page):
    failure, verdict = report["failure"], report["verdict"]
    yield f"TraceFlow Why · {verdict} · {report['test']['name']}"
    if verdict == "sequence reproduced":
        sequence = report["sequence"]
        tests = sequence["tests"]
        yield f"  Reproduced after {len(tests)} of {sequence['searched']} earlier passing tests"
        for test in tests:
            yield f"  #{test['order']}  {test['name']}"
        if sequence["command"]:
            yield "  From the project root, in a disposable environment"
            yield "  " + sequence["command"]
    elif verdict in ("order reproduced", "observed"):
        candidate = report["candidates"][0]
        change = candidate["changes"][0]
        write, read = change["write"], change["read"]
        yield f"  Earlier  {candidate['test']['name']}"
        yield f"  Change   {change['name']} ({change['action']})"
        if write:
            fixture = write.get("fixture")
            label = f" · {fixture['name']} ({fixture['scope']} fixture)" if fixture else ""
            yield f"  Write    {_location(write['site'])} · {write['phase']}{label}"
        if read:
            yield f"  Read     {_location(read['site'])} · {read['phase']}"
        else:
            yield "  Use of this particular resource was not observed."
        if candidate["command"]:
            yield "  From the project root, in a disposable environment"
            yield "  " + candidate["command"]
        yield "  Try      " + change["suggestion"]
    elif verdict == "unconfirmed":
        yield "  No order verified. See the report for observations and checks."
    yield f"  Failure  {_location(failure['site'])} · {failure['phase']}"
    yield f"  Report   {page}"


def _escape(value):
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def github(report, summary):
    site = report["failure"]["site"] or report["test"]
    details = f"TraceFlow Why · {report['verdict']} · {report['test']['name']}"
    if report["verdict"] == "order reproduced":
        details += " after " + report["candidates"][0]["test"]["name"]
    elif report["verdict"] == "sequence reproduced":
        details += " after " + " → ".join(t["name"] for t in report["sequence"]["tests"])
    if "shuffle_seed" in report:
        details += f" · --traceflow-shuffle={report['shuffle_seed']}"
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write("\n<pre>" + html.escape(details + "\n" + _location(site)) + "</pre>\n")
    prefix = "::notice"
    if site["file"]:
        filename = _escape(site["file"]).replace(":", "%3A").replace(",", "%2C")
        prefix += f" file={filename},line={site['line']}"
    return prefix + "::" + _escape(details)
