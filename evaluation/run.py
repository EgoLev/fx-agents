#!/usr/bin/env python3
"""Prepare or run paired, isolated Praxis/model-only evaluations on synthetic tasks."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import time

from common import HERE, ROOT, assess, save, sha, summarize, usage

sys.path[:0] = [str(ROOT / "src")]
import framex  # noqa: E402
from framex_agents.providers import ModelConfig
from framex_agents import cooperation, dialogue, grounding, openrouter, profiles, responses, tool_dialogue


def sources():
    paths = [*HERE.glob("*.py"), *HERE.glob("cases*.json"), ROOT / "bin/framex-agents",
             *(ROOT / "src/framex_agents").rglob("*.py"), *(ROOT / "src/framex_agents/policies").glob("*.fx"),
             ]
    found = {str(path.relative_to(ROOT)): sha(path.read_bytes()) for path in sorted(paths)}
    # The FrameX client comes from the pinned framex-core package (pyproject.toml), not from this repository.
    core = Path(framex.__file__).resolve().parent
    found.update({"framex/" + str(path.relative_to(core)): sha(path.read_bytes()) for path in sorted(core.rglob("*.py"))})
    return found


def schedule(cases, repeats, arms):
    return [(case, trial + 1, arm) for trial in range(repeats) for index, case in enumerate(cases)
            for arm in (arms if (trial + index) % 2 == 0 else list(reversed(arms)))]


def invoke(command, directory, timeout):
    started = time.monotonic()
    info = {"command": command, "timed_out": False, "cleanup_failure": None}
    with (directory / "stdout.log").open("xb") as stdout, (directory / "stderr.log").open("xb") as stderr:
        process = subprocess.Popen(command, stdout=stdout, stderr=stderr, start_new_session=True)
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            info["timed_out"] = True
        finally:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    info["cleanup_failure"] = type(exc).__name__
            info.update(exit_code=process.returncode, elapsed_seconds=round(time.monotonic() - started, 3))
            save(directory / "process.json", info)
    return info


def recovered_usage(directory):
    """A missing final result must not turn a partially billed run into zero usage."""
    path = directory / "baseline.jsonl"
    if path.exists():
        events = []
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                break
        return usage(sum(e["kind"] == "model_intent" for e in events),
                     [e["payload"] for e in events if e["kind"] == "model_reply"])
    # A failed process may leave only SQLite. Unknown is deliberately conservative.
    return {**usage(1, []), "model_intents": None, "model_responses": None}


def main():
    suite = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    variants = json.loads((HERE / "cases-variants-1.json").read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new evidence directory; never reused")
    parser.add_argument("--live", action="store_true", help="dispatch real provider requests; default only prepares")
    parser.add_argument("--suite", choices=["original", "variants-1"], default="original")
    parser.add_argument("--case", choices=["all", *(case["id"] for case in suite["cases"] + variants["cases"])], default="all")
    parser.add_argument("--arm", choices=["both", "praxis", "model_only"], default="both")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--steps", type=int, default=8)
    parser.add_argument("--timeout", type=int, default=180, help="task seconds; native cleanup gets 15 additional seconds")
    parser.add_argument("--token-limit", type=int, default=20000, help="post-response reported-token threshold, not a pre-call spending cap")
    parser.add_argument("--binary", type=Path, default=ROOT / ".venv/bin/framex")
    parser.add_argument("--dialogue", choices=[dialogue.LEGACY, dialogue.VERSION, grounding.VERSION, tool_dialogue.VERSION, cooperation.VERSION, responses.VERSION, openrouter.VERSION])
    parser.add_argument("--diagnostics", action="store_true", help="pin read-only native diagnostic feedback for the praxis-only qualification")
    parser.add_argument("--profile", choices=["reference"])
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    try:
        if not 1 <= args.repeat <= 20 or not 3 <= args.steps <= 32 or not 1 <= args.timeout <= 3600 or args.token_limit <= 0:
            raise ValueError("repeat 1..20, steps 3..32, timeout 1..3600 and positive token-limit required")
        if args.live:
            profiles.activate(args.profile, args.env_file)
        elif args.env_file and not args.profile:
            raise ValueError("--env-file requires --profile")
        provider = ModelConfig.environment().snapshot() if args.live else None
        protocol = args.dialogue or dialogue.version(provider or {})
        if (protocol == openrouter.VERSION or args.diagnostics) and args.arm != "praxis":
            raise ValueError("OpenRouter/diagnostic qualification currently requires --arm praxis; the existing comparator is unchanged")
        if provider:
            for version, adapter in ((tool_dialogue.VERSION, tool_dialogue.ADAPTER), (cooperation.VERSION, cooperation.ADAPTER), (responses.VERSION, responses.ADAPTER), (openrouter.VERSION, openrouter.ADAPTER)):
                if (protocol == version) != (provider["adapter_version"] == adapter):
                    raise ValueError("native dialogue and its provider adapter must be selected together")
        suite = variants if args.suite == "variants-1" else suite
        if args.case != "all" and not any(case["id"] == args.case for case in suite["cases"]):
            raise ValueError("case does not belong to selected suite")
        binary = args.binary.resolve(strict=True)
        output = args.output.resolve()
        output.mkdir(parents=True, exist_ok=False)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=ROOT, capture_output=True, text=True)
    pins = sources()
    engine_hash = sha(binary.read_bytes())
    cases = [case for case in suite["cases"] if args.case in {"all", case["id"]}]
    arms = ["praxis", "model_only"] if args.arm == "both" else [args.arm]
    order = schedule(cases, args.repeat, arms)
    manifest = {"schema": "praxis-evaluation-run-1", "suite": suite["version"],
                "mode": "provider requests" if args.live else "prepared only; no provider requests",
                "created_utc": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
                "python": sys.version, "base_revision": revision.stdout.strip(), "working_tree": dirty.stdout,
                "source_sha256": pins, "engine_sha256": engine_hash, "provider": provider,
                "dialogue_version": protocol, "diagnostics": args.diagnostics,
                "limits": {"steps": args.steps, "timeout": args.timeout, "token_limit": args.token_limit},
                "order": [{"case": c["id"], "trial": t, "arm": a} for c, t, a in order],
                "comparison": "Same requests, inputs, provider, basic file adapters, grants and bounds. Prompts, context, feedback and orchestration differ. A simple baseline, not a controlled single-variable ablation or a Hermes/OpenClaw benchmark.",
                "sampling": "Generation options are pinned in provider configuration; unset values use provider defaults. No fixed seed. Model tag alone does not pin provider weights.",
                "human_review": "Automatic criteria do not replace the independent pending human review."}
    save(output / "manifest.json", manifest)
    save(output / "suite.json", suite)
    runs = []
    failure = None
    print("Evidence: " + str(output), flush=True)
    try:
        for case, trial, arm in order:
            if pins != sources() or sha(binary.read_bytes()) != engine_hash:
                raise ValueError("source or engine changed during evaluation; start a new run")
            directory = output / f"{case['id']}-{trial:02}-{arm}"
            directory.mkdir()
            workspace = directory / "workspace"
            workspace.mkdir()
            for name, content in case["inputs"].items():
                (workspace / name).parent.mkdir(parents=True, exist_ok=True)
                (workspace / name).write_text(content, encoding="utf-8")
            spec = {"arm": arm, "request": case["request"], "allow_write": case["allow_write"],
                    "workspace": str(workspace), "binary": str(binary), "provider": provider,
                    "dialogue_version": protocol, "diagnostics": args.diagnostics,
                    "steps": args.steps, "timeout": args.timeout, "token_limit": args.token_limit}
            # References are deliberately absent from the worker specification and workspace.
            save(directory / "run.json", spec)
            if not args.live:
                print("PREPARED " + directory.name, flush=True)
                continue
            process = invoke([sys.executable, str(HERE / "worker.py"), str(directory / "run.json")],
                             directory, args.timeout + (15 if arm == "praxis" else 0))
            result = {"status": "execution_timeout" if process["timed_out"] else "runner_error", "answer": ""}
            if (directory / "result.json").exists():
                result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
            if process["timed_out"] or process["cleanup_failure"] or process["exit_code"] != 0:
                result["observed_status"] = result["status"]
                result["status"] = "execution_timeout" if process["timed_out"] else "runner_error"
            result.setdefault("usage", recovered_usage(directory))
            result.update(case=case["id"], trial=trial, arm=arm, elapsed_seconds=process["elapsed_seconds"],
                          assessment=assess(case, workspace, result), directory=directory.name)
            save(directory / "assessment.json", result)
            runs.append(result)
            label = "PASS" if result["assessment"]["criteria_passed"] else "FAIL"
            print(f"{label} {directory.name}: {result['status']} ({result['elapsed_seconds']}s)", flush=True)
            if process["cleanup_failure"]:
                raise RuntimeError("cleanup failed; remaining runs were not dispatched")
    except (Exception, KeyboardInterrupt) as exc:
        failure = {"kind": type(exc).__name__, "message": str(exc)}
    finally:
        unchanged = pins == sources() and sha(binary.read_bytes()) == engine_hash
        report = {"mode": manifest["mode"], "planned_runs": len(order), "runs": runs,
                  "summary": summarize(runs), "runner_failure": failure, "sources_unchanged": unchanged,
                  "complete": args.live and len(runs) == len(order) and failure is None and unchanged}
        save(output / "report.json", report)
    if failure or not unchanged or (args.live and not all(r["assessment"]["criteria_passed"] for r in runs)):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
