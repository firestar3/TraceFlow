"""Exercise pinned pytest failures in disposable copies of five upstream checkouts."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CASES = json.loads(Path(__file__).with_name("cases.json").read_text(encoding="utf-8"))
EXPECTED = {
    "accessify": "DISABLE_ACCESSIFY",
    "config-better": "XDG_",
    "python-httpproblem": "httpproblem.problem.SERIALIZE_METHOD",
    "base10": "MetricHelper.",
    "engfmt": "engfmt.Spacer",
}
NOISE = """
import os

def test_set_flag():
    os.environ["TF_UNRELATED_NOISE"] = "1"

def test_set_other_flag():
    os.environ["TF_MORE_NOISE"] = "2"
"""
CONTROLS = """
import os

def test_arithmetic():
    assert 2 + 2 == 5

def test_unrelated_read():
    os.getenv("DISABLE_ACCESSIFY")
    os.getenv("XDG_CONFIG_HOME")
    raise ValueError("independent failure")

def test_key():
    {}["absent"]

def test_divide():
    1 / 0
"""


def invoke(project, nodes, expected, verify=False, controls=False, mixed=False):
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "project"
        shutil.copytree(project, dest, ignore=shutil.ignore_patterns(
            ".git", ".venv", ".pytest_cache", "__pycache__", ".tox", ".traceflow"
        ))
        if controls:
            with (dest / "test_tf_controls.py").open("x", encoding="utf-8") as stream:
                stream.write(CONTROLS)
        if mixed:
            with (dest / "test_tf_noise.py").open("x", encoding="utf-8") as stream:
                stream.write(NOISE)
        keep = ("SYSTEMROOT", "WINDIR", "PATH", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
                "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "PYTHONPATH")
        env = {k: os.environ[k] for k in keep if k in os.environ}
        env.update(HOME=tmp, USERPROFILE=tmp, TEMP=tmp, TMP=tmp, APPDATA=tmp, LOCALAPPDATA=tmp,
                   PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        args = [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                "--rootdir=.", "--confcutdir=.", "--tb=short", "--disable-warnings"]
        if verify:
            args.extend(["-p", "traceflow.pytest_plugin", "--traceflow=why", "--traceflow-verify"])
        started = time.monotonic()
        run = subprocess.run(args + nodes, check=False, cwd=dest, env=env, capture_output=True, timeout=180,
                             encoding="utf-8", errors="replace")
        elapsed = round(time.monotonic() - started, 3)
        pattern = "...F" if mixed else ".F"
        if run.returncode != expected or (expected == 1 and not run.stdout.startswith(pattern)):
            raise RuntimeError(f"{project.name} {nodes} unexpected pytest result {run.returncode}\n"
                               + (run.stdout + run.stderr)[-2000:])
        reports = [json.loads(p.read_text(encoding="utf-8"))
                   for p in (dest / ".traceflow").glob("why-*.json") if p.with_suffix(".html").is_file()]
        if verify and len(reports) != (4 if controls else 1):
            raise RuntimeError("Missing TraceFlow reports\n" + run.stdout[-2000:])
        return reports, elapsed


def exercise(job):
    project, mode, victim = job
    name = project.name
    earlier = CASES[name]["earlier"]
    row = {"project": name, "mode": mode}
    if victim:
        row["affected"] = victim
    if mode == "controls":
        reports, row["seconds"] = invoke(project, [earlier, "test_tf_controls.py"], 1, True, True)
        row["verdicts"] = [r["verdict"] for r in reports]
        row["ok"] = all(r["verdict"] == "fails alone" and not r["candidates"] for r in reports)
    elif mode == "baseline":
        row["seconds"] = [invoke(project, nodes, code)[1] for nodes, code in
                          (([victim], 0), ([earlier, victim], 1), ([victim, earlier], 0))]
        row["ok"] = True
    else:
        mixed = mode == "mixed"
        nodes = [earlier, "test_tf_noise.py", victim] if mixed else [earlier, victim]
        reports, row["seconds"] = invoke(project, nodes, 1, True, mixed=mixed)
        report = reports[0]
        candidates = report["candidates"]
        row.update(verdict=report["verdict"], checks=[c["result"] for c in report["checks"]],
                   resources=[r["name"] for c in candidates for r in c["changes"]])
        row["ok"] = (report["verdict"] == "order reproduced" and len(candidates) == 1
                     and candidates[0]["test"]["name"] == earlier
                     and report["test"]["name"] == victim.partition("[")[0]
                     and row["checks"][0] == "passed"
                     and row["checks"][-2:] == ["passed → same failure", "passed → passed"]
                     and all(s == "passed → passed" for s in row["checks"][1:-2])
                     and any(EXPECTED[name] in key for key in row["resources"]))
    print(name, mode, victim or "", "ok" if row["ok"] else json.dumps(row), flush=True)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("projects", type=Path, help="Directory of checkouts named as in cases.json")
    parser.add_argument("--project", action="append", choices=CASES)
    parser.add_argument("--mode", action="append", choices=("baseline", "why", "mixed", "controls"))
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    jobs = []
    for name in args.project or CASES:
        for mode in args.mode or ("baseline", "why", "mixed", "controls"):
            for victim in [None] if mode == "controls" else CASES[name]["affected"]:
                jobs.append((args.projects.resolve() / name, mode, victim))
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(exercise, jobs))
    if args.output:
        args.output.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    return int(not all(row["ok"] for row in rows))


if __name__ == "__main__":
    sys.exit(main())
