"""Bounded replays in fresh Python processes. The original pytest result is final."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .model import command
from .order import reduce_order

_PASSED = {"setup": "passed", "call": "passed", "teardown": "passed"}
_FAILED = {
    "setup": {"setup": "failed", "teardown": "passed"},
    "call": dict(_PASSED, call="failed"),
    "teardown": dict(_PASSED, teardown="failed"),
}


def _classify(data, failure):
    status = data.get("exit")
    results = data.get("results")
    if type(status) is not int or status not in (0, 1) or not isinstance(results, list) or not results:
        return "inconclusive"
    outcomes = []
    for result in results:
        if not isinstance(result, dict) or result.get("ambiguous"):
            return "inconclusive"
        phases = result.get("phases")
        failures = result.get("failures")
        if not isinstance(phases, dict) or not isinstance(failures, list) or "skipped" in phases.values():
            return "inconclusive"
        if phases == _PASSED and not failures:
            outcomes.append("passed")
        elif failures == [failure] and failure["site"] and failure["exception"]:
            if phases != _FAILED.get(failure["phase"]):
                return "inconclusive"
            outcomes.append("same failure")
        elif failures and "failed" in phases.values():
            outcomes.append("different failure")
        else:
            return "inconclusive"
    if (status == 0) != all(o == "passed" for o in outcomes):
        return "inconclusive"
    return " → ".join(outcomes)


class Verifier:
    def __init__(self, config):
        self.remaining = config.getoption("traceflow_max_replays") or 9
        self.timeout = config.getoption("traceflow_timeout") or 30
        self.cwd = str(config.invocation_params.dir)
        self.root = str(config.rootpath)
        self.ini = str(config.inipath) if config.inipath else None
        self.cut = config.getoption("confcutdir", default=None)
        self.randomly = []
        # Keep the launch environment in memory only. Leaks in the parent must
        # not follow the failing test into the clean control process.
        self.env = os.environ.copy()
        for key in ("PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST", "GITHUB_STEP_SUMMARY",
                    "GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_STATE"):
            self.env.pop(key, None)

    def _run(self, failure, *tests):
        if not self.remaining:
            return "budget exhausted"
        self.remaining -= 1
        try:
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp, "result.json")
                request = {
                    "root": self.root, "ini": self.ini, "cut": str(self.cut) if self.cut else None,
                    "nodes": [test.nodeid for test in tests], "output": str(output),
                    "randomly": self.randomly,
                }
                process = subprocess.run(
                    [sys.executable, "-B", "-m", "traceflow._why.runner"],
                    check=False, input=json.dumps(request).encode("ascii"), stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, cwd=self.cwd, env=self.env, timeout=self.timeout,
                )
                if process.returncode or not output.exists() or output.stat().st_size > 65536:
                    return "inconclusive"
                data = json.loads(output.read_text(encoding="utf-8"))
                if isinstance(data, dict) and len(data["results"]) == len(tests):
                    return _classify(data, failure)
        except subprocess.TimeoutExpired:
            return "timed out"
        except (OSError, KeyError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
            pass
        return "inconclusive"

    def verify(self, failed, failure, suspects, report, prefix=None):
        checks = report["checks"]
        if not suspects and prefix is None:
            return
        alone = self._run(failure, failed)
        checks.append({"order": "alone", "result": alone})
        if alone == "same failure":
            report["verdict"] = "fails alone"
            report["candidates"] = []
            return
        if alone != "passed":
            report["verdict"] = "unconfirmed"
            return
        tried = {}
        for earlier, candidate in zip(suspects, report["candidates"]):
            label = {"earlier": earlier.public["id"], "name": earlier.public["name"]}
            pair = self._run(failure, earlier, failed)
            tried[(earlier.nodeid,)] = pair
            checks.append(dict(label, order="pair", result=pair))
            if pair == "budget exhausted":
                break
            if pair != "passed → same failure":
                continue
            reverse = self._run(failure, failed, earlier)
            checks.append(dict(label, order="reverse", result=reverse))
            if reverse == "passed → passed":
                report["verdict"] = "order reproduced"
                report["candidates"] = [candidate]
                return
            # A failed control disqualifies this pair, including during reduction.
            tried[(earlier.nodeid,)] = "inconclusive"
        report["verdict"] = "unconfirmed"
        if prefix:
            self._search(failed, failure, prefix, tried, report)

    def _search(self, failed, failure, prefix, tried, report):
        checks = report["checks"]

        def check(tests, order):
            nodes = tests + (failed,) if order != "target first" else (failed,) + tests
            result = self._run(failure, *nodes)
            checks.append({"order": order, "positions": [t.public["order"] for t in tests],
                           "result": result})
            return result

        def reproduces(tests):
            key = tuple(t.nodeid for t in tests)
            if key not in tried:
                # Always leave room for the target-first control.
                if self.remaining < 2:
                    report["limits"].append("replay budget")
                    return None
                tried[key] = check(tests, "prefix" if tests == prefix else "subset")
            result = tried[key]
            if result in ("timed out", "budget exhausted"):
                report["limits"].append("search " + result)
                return None
            return result == "passed → " * len(tests) + "same failure"

        if not reproduces(prefix):
            return
        best = reduce_order(prefix, reproduces)
        if check(best, "target first") != "passed → " * len(best) + "passed":
            return
        report["verdict"] = "sequence reproduced"
        report["sequence"] = {
            "tests": [test.public for test in best],
            "searched": len(prefix),
            "command": command(*best, failed, options=self.randomly),
        }
        ids = {test.public["id"] for test in best}
        report["candidates"] = [c for c in report["candidates"] if c["test"]["id"] in ids]
