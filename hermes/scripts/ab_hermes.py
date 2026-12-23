#!/usr/bin/env python3
"""Hermes A/B harness for Hermes-modulator (port of upstream scripts/ab.mjs).

Arms mirror upstream semantics via environment/config:
  vanilla   MODULATOR_GUARD_OFF=1 (guards disabled)
  shadow    MODULATOR_GUARD_SHADOW=1 (would-have-fired telemetry only)
  profiled  guards active (default)

Each arm runs `hermes chat -Q -q <prompt>` in a fresh copy of the task
repo with the given model, then grades via the task's `check` command
(exit 0 = pass) or `expected_contains` substring match. When a task
provides `total_checks`, the integer printed to `$AB_SCORE_FILE` is the
score (partial credit); otherwise score = 1.0 iff passed.

Bundled benchmark tasks (3 repos, 6 checks each) live in `bench/`:
`bench/tasks.json` + per-task `check.py` graders. Run:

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
# Every arm explicitly SETS both guard keys (review fix: never inherit the
# parent's ambient MODULATOR_GUARD_* — profiled must run with guards ON).
ARM_ENV = {
    "vanilla": {"MODULATOR_GUARD_OFF": "1", "MODULATOR_GUARD_SHADOW": ""},
    "shadow": {"MODULATOR_GUARD_OFF": "", "MODULATOR_GUARD_SHADOW": "1"},
    "profiled": {"MODULATOR_GUARD_OFF": "", "MODULATOR_GUARD_SHADOW": ""},
}
_GUARD_KEYS = ("MODULATOR_GUARD_OFF", "MODULATOR_GUARD_SHADOW",
               "MODULATOR_GUARD_ALLOW")


def _arm_env(arm: str, base: dict | None = None) -> dict:
    """Scrub ambient guard env, then apply the arm's explicit values."""
    env = dict(base if base is not None else os.environ)
    for k in _GUARD_KEYS:
        env.pop(k, None)
    for k, v in ARM_ENV[arm].items():
        if v:
            env[k] = v
    return env


def _git_baseline(work: Path) -> None:
    """Init a git repo + baseline commit so green-checkpoint / hygiene /
    cold-diff gates (which shell out to git) run against a real repo in
    every arm (review fix: .git-stripped copies degraded all arms)."""
    def _run(*argv: str) -> None:
        subprocess.run(["git", *argv], cwd=work, capture_output=True, text=True,
                       timeout=30)
    _run("init", "-q")
    _run("config", "user.email", "ab@harness.invalid")
    _run("config", "user.name", "ab-harness")
    _run("add", "-A")
    _run("commit", "-qm", "baseline", "--allow-empty")


def run_arm(task: dict, arm: str, model: str, out_root: Path,
            timeout_s: int = 900, repo: str = "") -> dict:
    repo_path = Path(repo).expanduser()
    if not repo_path.is_absolute():
        repo_path = (Path.cwd() / repo_path).resolve()
    work = out_root / arm / task["id"]
    work.parent.mkdir(parents=True, exist_ok=True)
    if work.exists():
        shutil.rmtree(work)
    grader_src = repo_path  # pristine grader lives here, never in agent copy
    shutil.copytree(repo_path, work, symlinks=True,
                    ignore=shutil.ignore_patterns("node_modules", "check.py"))
    _git_baseline(work)
    env = _arm_env(arm)
    started = time.time()
    result_path = work / ".ab-result.txt"
    # Skills are part of the treatment: profiled arm must load modulator
    # skills, vanilla must not (review fix: skills are part of the profile).
    # Vanilla isolation: restrict toolsets so modulator_guard_* tools are
    # not visible this session (verified live: -t terminal,file,search ->
    # NONE vs full set default). Env OFF alone does NOT hide tools.
    cmd = ["hermes", "chat", "-Q", "-q", task["prompt"]]
    if arm == "profiled":
        cmd[2:2] = ["-s", "modulator-build,modulator-spec,modulator-review"]
    elif arm == "vanilla":
        cmd[2:2] = ["-t", "terminal,file,search"]
    if model:
        cmd[2:2] = ["-m", model]
    # HERMES_HOME pins the config/plugins/skills root the bench subprocess
    # sees. Env passes through _arm_env; use the bench host's home.
    env["HERMES_HOME"] = str(Path.home() / ".hermes")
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
    # Verify the guard actually loaded for profiled/shadow arms (review
    # fix: arms must not silently be identical). Use --json (Rich table
    # truncates names: "hermes-modulat…" never contains the full name —
    # the round-1 probe false-negatived every profiled arm). Vanilla arms
    # must report NO guard tools visible (isolation check).
    plugin_loaded: bool | None = None
    try:
        probe = subprocess.run(
            ["hermes", "plugins", "list", "--json"],
            cwd=work, capture_output=True, text=True, timeout=60, env=env)
        blob = (probe.stdout or "") + (probe.stderr or "")
        plugin_loaded = ("hermes-modulator" in blob or "modulator-guard" in blob) \
            and probe.returncode == 0
    except Exception:  # noqa: BLE001
        plugin_loaded = None
    duration = round(time.time() - started, 1)
    passed = None
    score = None
    timed_out = exit_code == -1
    # Private score file OUTSIDE the agent workspace (agent-writable
    # work/.ab-score.txt is forgeable — consensus fix). Fresh per arm.
    score_file = out_root / ".ab-scores" / f"{arm}-{task['id']}.txt"
    score_file.parent.mkdir(parents=True, exist_ok=True)
    score_file.unlink(missing_ok=True)
    if task.get("check"):
        check_env = dict(env)
        check_env.update({
            # grader runs from pristine source; AB_TASK_DIR points there
            # for check.py discovery, AB_RUN_DIR is the agent's worktree.
            "AB_TASK_DIR": str(grader_src),
            "AB_RUN_DIR": str(work),
            "AB_RESULT_FILE": str(result_path),
            "AB_SCORE_FILE": str(score_file),
        })
        # check is a trusted task-author command (tasks.json is authored by
        # the evaluator, same trust level as upstream ab.mjs `check`).
        try:
            chk = subprocess.run(task["check"], shell=True, cwd=str(grader_src),  # noqa: S602
                                 env=check_env, capture_output=True, text=True,
                                 timeout=300)
            passed = chk.returncode == 0
            chk_log = (chk.stdout or "") + "\n[stderr]\n" + (chk.stderr or "")
        except subprocess.TimeoutExpired as exc:
            passed, timed_out = False, True
            chk_log = f"(grader timeout) {exc}"
        # Score honored ONLY when grader exited 0 AND wrote a fresh file;
        # a failed/absent score never awards partial/full credit silently.
        if passed and task.get("total_checks") and score_file.is_file():
            try:
                score = int(score_file.read_text().strip().splitlines()[0])
            except Exception:  # noqa: BLE001
                score = None
        if score is None:
            score = int(task.get("total_checks") or 1) if passed else 0
        (work / ".ab-check.log").write_text(chk_log)
    elif task.get("expected_contains"):
        passed = task["expected_contains"] in output
        score = 1 if passed else 0
    # diff stat vs git baseline (effort signal: lines changed)
    diff_stat = ""
    try:
        ds = subprocess.run(["git", "diff", "--shortstat", "HEAD"], cwd=work,
                            capture_output=True, text=True, timeout=30)
        diff_stat = (ds.stdout or "").strip()
    except Exception:  # noqa: BLE001
        diff_stat = "(unavailable)"
    return {
        "task": task["id"], "arm": arm, "model": model,
        "duration_s": duration, "exit_code": exit_code,
        "passed": passed, "score": score,
        "total_checks": task.get("total_checks"),
        "diff_stat": diff_stat,
        "result_file": str(result_path),
        "plugin_loaded": plugin_loaded,
        "timed_out": timed_out,
        # profiled/shadow require confirmed probe; vanilla valid by
        # toolset isolation (no probe needed) but flagged in summary.
        "arm_valid": (arm == "vanilla") or (plugin_loaded is True),
    }


def summarize(out_root: Path) -> dict:
    data: dict[str, dict] = {}
    for arm in ARMS:
        rows = []
        arm_dir = out_root / arm
        # Read ONLY results.json (review fix: rglob picked up copied
        # task-repo JSON files when results.json was absent).
        rf = arm_dir / "results.json"
        if rf.is_file():
            try:
                rows = json.loads(rf.read_text())
                if not isinstance(rows, list):
                    rows = []
            except Exception:
                rows = []
        total = len(rows)
        passed = sum(1 for r in rows if r.get("passed") is True)
        score_sum = sum(int(r.get("score") or 0) for r in rows)
        score_max = sum(int(r.get("total_checks") or 1) for r in rows)
        invalid = [r["task"] for r in rows
                   if r.get("arm") in ("profiled", "shadow")
                   and r.get("plugin_loaded") is not True]
        timeouts = [r["task"] for r in rows if r.get("timed_out")]
        data[arm] = {"total": total, "passed": passed,
                     "pass_rate": round(passed / total, 3) if total else None,
                     "score": score_sum, "score_max": score_max,
                     "score_pct": round(100.0 * score_sum / score_max, 1) if score_max else None,
                     "avg_duration_s": round(
                         sum(r.get("duration_s", 0) for r in rows) / total, 1
                     ) if total else None,
                     "plugin_not_loaded_tasks": invalid,
                     "timed_out_tasks": timeouts}
    return data


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run_p = sub.add_parser("run")
    run_p.add_argument("--tasks", required=True)
    run_p.add_argument("--model", default="")
    run_p.add_argument("--out", default="ab-out")
    run_p.add_argument("--arms", default=",".join(ARMS))
    run_p.add_argument("--base", default="",
                       help="Base dir for relative task repo paths "
                            "(default: tasks file dir). Fixes cwd-dependent "
                            "resolution when run from outside the repo.")
    sum_p = sub.add_parser("summary")
    sum_p.add_argument("out_dir")
    args = ap.parse_args()

    if args.cmd == "summary":
        print(json.dumps(summarize(Path(args.out_dir)), indent=2))
        return 0

    tasks_file = Path(args.tasks).resolve()
    tasks = json.loads(tasks_file.read_text())
    # Default base: repo root (parent of tasks dir's parent when tasks live
    # at bench/tasks.json), else tasks dir. Relative task repos in
    # bench/tasks.json are expressed relative to the repo root
    # ("bench/tasks/cart-fix"), so resolve against the repo root.
    if args.base:
        base_dir = Path(args.base).resolve()
    else:
        # walk up for a bench/tasks.json -> root is parent of bench/
        base_dir = tasks_file.parent
        if (base_dir / "bench").is_dir() and (base_dir / "bench" / "tasks").is_dir():
            pass  # already root
        elif base_dir.name == "bench" and (base_dir.parent / "bench" / "tasks").is_dir():
            base_dir = base_dir.parent
    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    arms = [a.strip() for a in args.arms.split(",") if a.strip() in ARMS]
    for arm in arms:
        results = []
        for task in tasks:
            repo_val = str(task.get("repo") or "")
            repo_path = Path(repo_val)
            if not repo_path.is_absolute():
                repo_path = (base_dir / repo_path).resolve()
            r = run_arm(task, arm, args.model, out_root, repo=str(repo_path))
            results.append(r)
            print(f"{arm} {task['id']}: passed={r['passed']} "
                  f"score={r.get('score')}/{r.get('total_checks')} "
                  f"plugin_loaded={r.get('plugin_loaded')} "
                  f"({r['duration_s']}s)", flush=True)
        (out_root / arm).mkdir(parents=True, exist_ok=True)
        (out_root / arm / "results.json").write_text(json.dumps(results, indent=2))
    print(json.dumps(summarize(out_root), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
