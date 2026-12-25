"""Private pytest worker. No report is ever read as a request to execute tests."""

import json
import os
import sys
from pathlib import Path

import pytest

from .model import Sources, signature


class Results:
    def __init__(self, root, expected):
        self.sources = Sources(root)
        self.expected = expected
        self.started = []
        self.results = []

    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(self, session):
        if [item.nodeid for item in session.items] != self.expected:
            pytest.exit("TraceFlow selection changed", returncode=4)

    def pytest_runtest_logstart(self, nodeid):
        self.started.append(nodeid)
        self.results.append({"phases": {}, "failures": []})

    @pytest.hookimpl(tryfirst=True, hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        result = yield
        report = result.get_result()
        current = self.results[-1]
        if report.when in current["phases"] or item.nodeid != self.started[-1]:
            current["ambiguous"] = True
        current["phases"][report.when] = report.outcome
        if report.failed:
            current["failures"].append(signature(call, self.sources))


def main():
    request = json.load(sys.stdin)
    root, nodes = request["root"], request["nodes"]
    args = ["-q", "-p", "no:traceflow", "-p", "no:cacheprovider", "-o", "addopts=",
            "--rootdir", root, "--tb=no"]
    if request.get("randomly"):
        args.extend(["-p", "randomly", *request["randomly"]])
    else:
        args.extend(["-p", "no:randomly"])
    if request["ini"]:
        args.extend(["-c", request["ini"]])
    if request["cut"]:
        args.extend(["--confcutdir", request["cut"]])
    args.extend(os.path.join(root, node) for node in nodes)
    results = Results(root, nodes)
    status = pytest.main(args, plugins=[results])
    if status in (0, 1) and results.started == nodes:
        output = {"exit": int(status), "results": results.results}
        Path(request["output"]).write_text(json.dumps(output), encoding="utf-8")


if __name__ == "__main__":
    main()
