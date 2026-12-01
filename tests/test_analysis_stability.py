"""Stability of the analysis path: ten runs on each of three example datasets (spec success criterion).

Each run is a fresh task in a fresh trusted workspace with authored proposals (no model): write the analysis
script, run it with run-analysis in explore mode, write the report source, render it with render-report, finish.
Every task must complete, leave no uncertain call, deny data/holdout to the explore run and reproduce the known
answers of the dataset (tests/fixtures/analysis/datasets/NAME/answers.json). Needs the real analysis environment
(FRAMEX_ANALYSIS_ENV or ~/framex-envs/analysis) with the repository's framex_results.py, render.py and
notebook.py installed, and a sandbox tool; otherwise it skips with the reason.
FRAMEX_STABILITY_RUNS changes the number of repetitions (default 10).
"""
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import commands  # noqa: E402
from framex_agents.analysis import framex_results  # noqa: E402
import test_assistant as old  # noqa: E402
from framex_agents.assistant import create_assistant  # noqa: E402
from test_analysis import ENV, SANDBOXED, SETUP, WITH_ENV  # noqa: E402
from test_commands_policy import BINARY, run_action  # noqa: E402

DATASETS = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "analysis" / "datasets"
SHIPPED = Path(__file__).resolve().parents[1] / "src" / "framex_agents" / "analysis"
LOCALES = {"coffee": "en", "tutoring": "de-DE", "clinic": "de-CH"}
RUNS = int(os.environ.get("FRAMEX_STABILITY_RUNS", "10"))


def installed_copies_current():
    """None when the environment carries the repository's helper, renderer and notebook runner; else the reason."""
    site = subprocess.run([str(ENV / "bin" / "python"), "-I", "-c",
                           "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                          capture_output=True, text=True, check=True, timeout=60).stdout.strip()
    pairs = [(Path(site) / "framex_results.py", SHIPPED / "framex_results.py"),
             (ENV / "share" / "framex" / "render.py", SHIPPED / "render.py"),
             (ENV / "share" / "framex" / "notebook.py", SHIPPED / "notebook.py")]
    stale = [str(installed) for installed, shipped in pairs
             if not installed.exists() or installed.read_bytes() != shipped.read_bytes()]
    if stale:
        return (f"the analysis environment differs from the repository ({', '.join(stale)}); run "
                f"sh scripts/setup-analysis-env.sh --helper-only {ENV} DESCRIPTOR_DIR BASE_PYTHON")
    return None


@SANDBOXED
@WITH_ENV
class Stability(unittest.TestCase):
    setUp = old.HybridTests.setUp
    calls = old.HybridTests.calls
    run_task = old.HybridTests.run_task

    @classmethod
    def setUpClass(cls):
        reason = installed_copies_current()
        if reason:
            raise unittest.SkipTest(reason)

    def register(self):
        out = self.root / "descriptors"
        subprocess.run(["sh", str(SETUP), "--dry-run", str(ENV), str(out), str(ENV / "bin" / "python")],
                       check=True, capture_output=True, timeout=60)
        for name in ("run-analysis", "render-report"):
            commands.register(self.db, out / f"{name}.json")

    def one_run(self, name, number):
        workspace = self.root / f"{name}-{number:02d}"
        shutil.copytree(DATASETS / name / "data", workspace / "data")
        (workspace / "scripts").mkdir()
        commands.trust(self.db, workspace)
        report = f"{name}.report.md"
        fixture = [old.first({"kind": "write", "path": "scripts/analyse.py",
                              "text": (DATASETS / name / "scripts" / "analyse.py").read_text()}, [report]),
                   run_action("run-analysis", script="scripts/analyse.py", mode="explore"),
                   {"kind": "write", "path": f"{name}.src.md", "text": (DATASETS / name / "report.src.md").read_text()},
                   run_action("render-report", source=f"{name}.src.md", output=report, locale=LOCALES[name]),
                   old.finish(f"{report} rendered.")]
        task = create_assistant(self.db, f"Analyse {name}.csv and write {report}", BINARY, workspace,
                                allow_write=True, allow_commands=["run-analysis", "render-report"],
                                allow_variants={"run-analysis": {"mode": ["explore"]}}, fixture=fixture)
        result = self.run_task(task)
        problems = []
        if result.get("status") != "completed":
            problems.append(f"status {result.get('status')}: {result.get('answer')}")
        uncertain = [c["name"] for c in self.calls(task) if c["reply"] is None]
        if uncertain:
            problems.append(f"uncertain calls {uncertain}")
        runs = [json.loads(c["reply"]) for c in self.calls(task, "_praxis_run")]
        if len(runs) != 2 or not all(r.get("ok") and r["output"]["exit_code"] == 0 for r in runs):
            problems.append(f"runs {[(r.get('ok'), r.get('output', {}).get('exit_code'), r.get('error')) for r in runs]}")
        elif runs[0]["evidence"].get("denied_paths") != ["data/holdout"]:
            problems.append(f"explore run denied {runs[0]['evidence'].get('denied_paths')}")
        results = workspace / "results" / "analyse.json"
        if results.exists():
            document = json.loads(results.read_text())
            framex_results.validate(document)
            values = {v["id"]: v["value"] for v in document["values"]}
            expected = json.loads((DATASETS / name / "answers.json").read_text())["sample"]
            for key, want in expected.items():
                if not math.isclose(values.get(key, math.nan), want, rel_tol=1e-9, abs_tol=1e-12):
                    problems.append(f"{key} = {values.get(key)}, known answer {want}")
        else:
            problems.append("no results/analyse.json")
        provenance = workspace / f"{report}.provenance.json"
        if provenance.exists():
            record = json.loads(provenance.read_text())
            if not record["references"] or record["literals"]:
                problems.append(f"provenance {len(record['references'])} references, literals {record['literals']}")
        else:
            problems.append("no provenance file")
        return problems

    def test_stability_ten_runs_three_datasets(self):
        self.register()
        started, failures, times = time.monotonic(), {}, {}
        for name in LOCALES:
            begin = time.monotonic()
            for number in range(RUNS):
                problems = self.one_run(name, number)
                if problems:
                    failures[f"{name}#{number}"] = problems
            times[name] = time.monotonic() - begin
        total = time.monotonic() - started
        print(f"\n[stability] {RUNS} runs x {len(LOCALES)} datasets in {total:.1f} s ("
              + ", ".join(f"{name} {seconds:.1f} s" for name, seconds in times.items()) + ")", file=sys.stderr)
        self.assertEqual(failures, {})


if __name__ == "__main__":
    unittest.main()
