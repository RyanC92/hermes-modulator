#!/usr/bin/env python3
"""Hermes A/B harness for Hermes-modulator (port of upstream scripts/ab.mjs).

Arms mirror upstream semantics via environment/config:
  vanilla   MODULATOR_GUARD_OFF=1 (guards disabled)
  shadow    MODULATOR_GUARD_SHADOW=1 (would-have-fired telemetry only)
  profiled  guards active (default)

Each arm runs `hermes chat -Q -q <prompt>` in a fresh copy of the task
repo with the given model, then grades via the task's `check` command
(exit 0 = pass) or `expected_contains` substring match.

Usage:
    python3 hermes/scripts/ab_hermes.py run --tasks tasks.json --model deepseek/deepseek-flash
    python3 hermes/scripts/ab_hermes.py summary <out-dir>

tasks.json: [{"id": "t1", "repo": "/path/to/repo", "prompt": "...",
              "check": "npm test", "expected_contains": "ok"}]
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ARMS = ("vanilla", "shadow", "profiled")
ARM_ENV = {
    "vanilla": {"MODULATOR_GUARD_OFF": "1"},
    "shadow": {"MODULATOR_GUARD_SHADOW": "1"},
    "profiled": {},
}


def run_arm(task: dict, arm: str, model: str, out_root: Path,
            timeout_s: int = 900) -> dict:
    work = out_root / arm / task["id"]
    work.parent.mkdir(parents=True, exist_ok=True)
    if work.exists():
        shutil.rmtree(work)
    shutil.copytree(task["repo"], work, symlinks=True,
                    ignore=shutil.ignore_patterns(".git", "node_modules"))
    env = dict(os.environ)
    env.update(ARM_ENV[arm])
    started = time.time()
    result_path = work / ".ab-result.txt"
    cmd = ["hermes", "chat", "-Q", "-q", task["prompt"]]
    if model:
        cmd[2:2] = ["-m", model]
    try:
        proc = subprocess.run(cmd, cwd=work, env=env, capture_output=True,
                              text=True, timeout=timeout_s)
        output = (proc.stdout or "") + (proc.stderr or "")
        result_path.write_text(output)
        exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        output = "(timeout)"
        result_path.write_text(output)
        exit_code = -1
    duration = round(time.time() - started, 1)
    passed = None
    if task.get("check"):
        check_env = dict(env)
        check_env.update({
            "AB_TASK_DIR": str(work),
            "AB_RUN_DIR": str(work),
            "AB_RESULT_FILE": str(result_path),
        })
        # check is a trusted task-author command (tasks.json is authored by
        # the evaluator, same trust level as upstream ab.mjs `check`).
        chk = subprocess.run(task["check"], shell=True, cwd=work, env=check_env,  # noqa: S602
                             capture_output=True, text=True, timeout=300)
        passed = chk.returncode == 0
    elif task.get("expected_contains"):
        passed = task["expected_contains"] in output
    return {
        "task": task["id"], "arm": arm, "model": model,
        "duration_s": duration, "exit_code": exit_code,
        "passed": passed, "result_file": str(result_path),
    }


def summarize(out_root: Path) -> dict:
    data: dict[str, dict] = {}
    for arm in ARMS:
        rows = []
        arm_dir = out_root / arm
        if arm_dir.is_dir():
            for f in sorted(arm_dir.rglob("*.json")):
                try:
                    rows.append(json.loads(f.read_text()))
                except Exception:
                    pass
        # results are written by run command into results.json per arm
        rf = arm_dir / "results.json"
        if rf.is_file():
            try:
                rows = json.loads(rf.read_text())
            except Exception:
                pass
        total = len(rows)
        passed = sum(1 for r in rows if r.get("passed") is True)
        data[arm] = {"total": total, "passed": passed,
                     "pass_rate": round(passed / total, 3) if total else None,
                     "avg_duration_s": round(
                         sum(r.get("duration_s", 0) for r in rows) / total, 1
                     ) if total else None}
    return data


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run_p = sub.add_parser("run")
    run_p.add_argument("--tasks", required=True)
    run_p.add_argument("--model", default="")
    run_p.add_argument("--out", default="ab-out")
    run_p.add_argument("--arms", default=",".join(ARMS))
    sum_p = sub.add_parser("summary")
    sum_p.add_argument("out_dir")
    args = ap.parse_args()

    if args.cmd == "summary":
        print(json.dumps(summarize(Path(args.out_dir)), indent=2))
        return 0

    tasks = json.loads(Path(args.tasks).read_text())
    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    arms = [a.strip() for a in args.arms.split(",") if a.strip() in ARMS]
    for arm in arms:
        results = []
        for task in tasks:
            r = run_arm(task, arm, args.model, out_root)
            results.append(r)
            print(f"{arm} {task['id']}: passed={r['passed']} "
                  f"({r['duration_s']}s)", flush=True)
        (out_root / arm).mkdir(parents=True, exist_ok=True)
        (out_root / arm / "results.json").write_text(json.dumps(results, indent=2))
    print(json.dumps(summarize(out_root), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
