"""Group saved Why reports by the evidence they share, without importing pytest."""

import json
import re
from collections import defaultdict
from pathlib import Path

from .._reports import write_pair
from .model import printable
from .report import render_page, suggestion

VERDICTS = ("order reproduced", "sequence reproduced", "observed", "fails alone", "unconfirmed")
REPRODUCED = VERDICTS[:2]
_MAX_REPORTS = 2048
_MAX_BYTES = 64 * 1024 * 1024


def _text(value):
    if not isinstance(value, str) or not value:
        raise ValueError("expected text")
    return printable(value)


def _test(test):
    identity = _text(test["id"])
    if not re.fullmatch("[0-9a-f]{12}", identity):
        raise ValueError("invalid test ID")
    name = _text(test["name"]).partition("[")[0]
    if not name:
        raise ValueError("missing test name")
    if test.get("parameterized"):
        name += f" [{identity}]"
    return {"id": identity, "name": name}


def _site(value):
    if value is None:
        return None
    line = value["line"]
    if type(line) is not int or line < 1:
        raise ValueError("invalid line number")
    return {"file": _text(value["file"]), "line": line}


def _event(event):
    if event is None or event == {}:
        return None
    site = _site(event["site"])
    if site is None:
        raise ValueError("missing source location")
    result = {"phase": _text(event["phase"]), "site": site}
    if event.get("fixture"):
        fixture = event["fixture"]
        result["fixture"] = {"name": _text(fixture["name"]), "scope": _text(fixture["scope"])}
    return result


def _evidence(candidates):
    for candidate in candidates:
        source = _test(candidate["test"])
        if not isinstance(candidate["changes"], list):
            raise TypeError("invalid changes")
        for change in candidate["changes"]:
            yield {
                "earlier": source, "name": _text(change["name"]), "kind": _text(change["kind"]),
                "action": _text(change["action"]), "read": _event(change["read"]), "write": _event(change["write"]),
            }


def _earlier(report, evidence):
    verdict = report["verdict"]
    if verdict == "order reproduced":
        candidate, = report["candidates"]
        return [_test(candidate["test"])]
    if verdict == "sequence reproduced":
        tests = report["sequence"]["tests"]
        if not isinstance(tests, list) or not tests:
            raise ValueError("empty sequence")
        earlier = [_test(test) for test in tests]
        if any(item["earlier"] not in earlier for item in evidence):
            raise ValueError("candidate outside reproduced sequence")
        return earlier
    if verdict == "observed":
        readers = {item["earlier"]["id"]: item["earlier"] for item in evidence if item["read"]}
        if not readers:
            raise ValueError("missing read")
        return [readers[k] for k in sorted(readers)]
    return []


def _check_verdict(report, earlier):
    verdict = report["verdict"]
    checks = report["checks"]
    if not isinstance(checks, list):
        raise TypeError("invalid replay checks")
    if verdict == "fails alone" and (report["candidates"] or checks != [{"order": "alone", "result": "same failure"}]):
        raise ValueError("inconsistent isolation check")
    if verdict not in REPRODUCED:
        return
    if len(checks) < 3 or checks[0] != {"order": "alone", "result": "passed"}:
        raise ValueError("missing isolation check")
    if verdict == "order reproduced":
        for check, order, result in ((checks[-2], "pair", "passed → same failure"),
                                     (checks[-1], "reverse", "passed → passed")):
            if check["earlier"] != earlier[0]["id"] or check["order"] != order or check["result"] != result:
                raise ValueError("inconsistent pair checks")
        return
    positions = [test["order"] for test in report["sequence"]["tests"]]
    if any(type(n) is not int or n < 1 for n in positions) or positions != sorted(set(positions)):
        raise ValueError("invalid sequence positions")
    expected = "passed → " * len(positions)
    control = checks[-1]
    if (control["order"] != "target first" or control["positions"] != positions
            or control["result"] != expected + "passed"):
        raise ValueError("missing target-first control")
    if not any(check["order"] in ("prefix", "subset") and check["positions"] == positions
               and check["result"] == expected + "same failure" for check in checks[1:-1]):
        raise ValueError("missing sequence replay")


def parse_report(report):
    if report["schema"] != "traceflow.why/1" or report["verdict"] not in VERDICTS:
        raise ValueError("unrecognized Why report")
    if not isinstance(report["candidates"], list) or not isinstance(report["limits"], list):
        raise TypeError("invalid observations")
    if report["capture"] not in ("local events", "boundaries"):
        raise ValueError("unrecognized capture mode")
    failure = report["failure"]
    evidence = list(_evidence(report["candidates"]))
    if report["capture"] == "boundaries" and any(c["read"] or c["write"] for c in evidence):
        raise ValueError("unexpected events in boundary report")
    earlier = _earlier(report, evidence)
    _check_verdict(report, earlier)
    result = {
        "test": _test(report["test"]), "site": _site(failure["site"]),
        "phase": _text(failure["phase"]), "exception": _text(failure["exception"] or "Failure"),
        "limits": [_text(limit) for limit in report["limits"]], "capture": report["capture"],
        "changes": evidence,
    }
    if "worker" in report:
        result["worker"] = _text(report["worker"])
    for key in ("shuffle_seed", "randomly_seed"):
        if key in report:
            if type(report[key]) is not int:
                raise ValueError("invalid seed")
            result[key] = report[key]
    target = result["test"]["id"]
    if any(t["id"] == target for t in earlier) or any(c["earlier"]["id"] == target for c in evidence):
        raise ValueError("an earlier test cannot be the target")
    return report["verdict"], earlier, result


def _inputs(paths):
    seen = set()
    for path in paths or [Path(".traceflow")]:
        if path.is_dir():
            files = sorted(p for p in path.iterdir() if p.match("why-*.json") and not p.is_symlink())
            if not files:
                raise ValueError(f"no why-*.json reports in {path}")
        else:
            files = [path]
        for file in files:
            if not file.is_file():
                raise ValueError(f"expected a report file: {file}")
            resolved = file.resolve()
            if resolved not in seen:
                seen.add(resolved)
                if len(seen) > _MAX_REPORTS:
                    raise ValueError(f"select at most {_MAX_REPORTS} Why reports")
                yield file


def _reports(paths):
    remaining = _MAX_BYTES
    for file in _inputs(paths):
        size = file.stat().st_size
        if size > remaining:
            raise ValueError("select at most 64 MiB of Why reports")
        with file.open("rb") as stream:
            raw = stream.read(size + 1)
        if len(raw) != size:
            raise ValueError(f"report changed while reading: {file}")
        remaining -= size
        try:
            yield parse_report(json.loads(raw.decode("utf-8")))
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise ValueError(f"invalid traceflow.why/1 report: {file}") from None


def _read_counts(failures):
    targets = defaultdict(set)
    writes = {}
    sources = {}
    for failure in failures:
        for change in failure["changes"]:
            if change["read"]:
                source = change["earlier"]
                sources[source["id"]] = source
                key = source["id"], change["kind"], change["name"]
                targets[key].add(failure["test"]["id"])
                if writes.setdefault(key, change["write"]) != change["write"]:
                    writes[key] = None
    reads = []
    for key in sorted(targets, key=lambda k: (-len(targets[k]), k)):
        source, kind, name = key
        read = {"earlier": sources[source], "kind": kind, "name": name,
                "tests": len(targets[key]), "write": writes[key]}
        read["suggestion"] = suggestion(read)
        reads.append(read)
    return reads


def summarize(paths):
    return _group(_reports(paths))


def save_triage(directory, reports, warnings):
    data = _group(reports)
    if warnings:
        data["warnings"] = sorted(warnings)
    payload = json.dumps(data, indent=2, allow_nan=False)
    return write_pair(directory, "triage", render_page("triage.html", payload), payload + "\n")


def _group(reports):
    groups = {}
    names = {}
    targets = set()
    counts = dict.fromkeys(VERDICTS, 0)
    for verdict, earlier, failure in reports:
        for test in [failure["test"], *earlier, *(c["earlier"] for c in failure["changes"])]:
            if names.setdefault(test["id"], test["name"]) != test["name"]:
                raise ValueError("conflicting names for a test ID. Use reports from the same project root.")
        counts[verdict] += 1
        targets.add(failure["test"]["id"])
        key = verdict, tuple(t["id"] for t in earlier)
        group = groups.setdefault(key, {"verdict": verdict, "earlier": earlier, "failures": []})
        group["failures"].append(failure)

    for group in groups.values():
        failures = group["failures"]
        failures.sort(key=lambda r: (r["test"]["name"], r["test"]["id"], r["phase"], r.get("worker", "")))
        group["tests"] = len({r["test"]["id"] for r in failures})
        group["reads"] = _read_counts(failures)

    def rank(group):
        verdict = group["verdict"]
        labels = tuple((t["name"], t["id"]) for t in group["earlier"])
        tier = 0 if verdict in REPRODUCED else VERDICTS.index(verdict)
        return tier, -group["tests"], VERDICTS.index(verdict), labels

    return {
        "schema": "traceflow.triage/1", "reports": sum(counts.values()), "tests": len(targets),
        "verdicts": counts, "groups": sorted(groups.values(), key=rank),
    }
