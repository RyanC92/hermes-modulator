"""Pure detector helpers (port of upstream src/detectors/helpers.mjs).

Detectors are pure functions (event, state, params_or_origin) -> outcome
dict {"matched": bool, "unknown"?: bool, "facts"?: {...}, "origin"?: {...},
"additionalMatches"?: [...]}. `unknown` means "cannot tell" — never a pass.
"""

from __future__ import annotations

import copy
import hashlib
import posixpath
import re
from typing import Any, Optional

from .patterns import canonical_json, command_match, glob_match

LOOKUP_TOOLS = frozenset({"read", "grep", "find", "ls", "read_file", "search_files"})
EDIT_TOOLS = frozenset({"edit", "write", "patch", "write_file"})
SHELL_TOOLS = frozenset({"bash", "shell", "terminal", "execute_code"})

RE_SHELL_LOOKUP = re.compile(
    r"^\s*(?:cd\s+[^;&|]+(?:&&|;)\s*)?(?:cat|sed\s+-n|head|tail|grep|rg|ls|find|nl|awk|wc|pwd|stat|file|tree|git\s+(?:status|diff|log|show|rev-parse|branch|ls-files))\b")
RE_SHELL_REWRITE = re.compile(
    r"(?:^|[;&|]\s*)(?:sed\s+-[a-zA-Z]*i|perl\s+-[a-zA-Z]*i|apply_patch\b|git\s+apply\b)"
    r"|(?:^|[\s;|&])(?:cat|printf|echo)\b[^;&|\n]*>{1,2}\s*(?!/dev/null\b)\S+\.(?:c|cc|cpp|h|hpp|mjs|cjs|js|jsx|ts|mts|cts|tsx|ex|exs|py|rb|rs|go|java|kt|sql|y|l|pl|json|ya?ml|toml|md|sh|css|html)\b"
    r"|\btee\s+(?:-a\s+)?(?!/dev/null\b)\S+\.(?:c|cc|cpp|h|hpp|mjs|cjs|js|jsx|ts|mts|cts|tsx|ex|exs|py|rb|rs|go|java|kt|sql|json|ya?ml|toml|md|sh)\b"
    r"|\b(?:write_text|writeFileSync|writeFile)\s*\(|open\s*\([^)]*['\"][wa]['\"]")
RE_PATH_NOT_FOUND = re.compile(
    r"\bENOENT\b|No such file or directory|cannot access\b.*No such file|cannot stat\b.*No such file|file not found|path does not exist|does not exist:", re.I)
RE_EDIT_MISMATCH = re.compile(
    r"old\s?_?text|exact text|did not match|does not match|could not find oldstring\b|could not find\b[\s\S]{0,80}\b(?:replace|match|text)|not found in file|no match found", re.I)
RE_TEST_FILE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec|specs)/|(?:^|/)[^/]+(?:\.test|\.spec|_test|_spec)\.[^./]+$", re.I)
RE_EXECUTION_CMD = re.compile(
    r"(?:^|[;&|]\s*)(?:[A-Z_][A-Z0-9_]*=\S+\s+)*(?:(?:\S*/)?(?:node|npm|pnpm|yarn|bun|npx|tsx|tsc|vitest|jest|mocha|ava|tap|mix|elixir|iex|pytest|python3?|ruby|bundle|rspec|cargo|go|make|ctest|psql|initdb|pg_ctl|sqlite3|curl|sh|bash|zsh)\b|\./[^\s;&|]+)")
RE_DEFECT_LANGUAGE = re.compile(
    r"\b(?:crash(?:es|ed|ing)?|uncaught|unhandled|exception|panic|segfault|data\s+loss|corrupt(?:s|ed|ion)?|race\s+condition|deadlock|infinite\s+loop|memory\s+leak|sql\s+injection|xss|csrf|bypass(?:es|ed)?|vulnerab(?:le|ility)|violat(?:es|ed|ing)\s+(?:the\s+)?spec|breaks?\s+(?:the\s+)?(?:spec|contract|api|behavior|invariant)|wrong\s+(?:result|value|output|status|exit\s+code)|incorrect(?:ly)?|null\s+deref|undefined\s+behavior|fails?\s+(?:when|if|on|to)\b|broken\b|regression\b|defect\b|bug\b)", re.I)
RE_SHELL_HOUSEKEEPING = re.compile(
    r"^\s*(?:git|cd|mkdir|rm|mv|cp|touch|chmod|echo|printf|export|set|which|sleep|kill)\b")
RE_SOURCE_FILE = re.compile(
    r"\.(?:[cm]?[jt]sx?|vue|svelte|py|rb|rs|go|java|kt|scala|swift|cs|php|c|cc|cpp|h|hpp|exs?|pl|sql|sh)$", re.I)

TS_INPUT_GLOBS = ("**/*.ts", "**/*.mts", "**/*.cts", "**/*.tsx", "**/tsconfig*.json", "**/package.json")
ELIXIR_INPUT_GLOBS = ("**/*.ex", "**/*.exs", "**/mix.exs", "**/config/*.exs")


def normalize_path(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    path = value.strip().replace("\\", "/")
    if not path:
        return ""
    normalized = posixpath.normpath(path)
    if len(normalized) > 1 and normalized.endswith("/"):
        normalized = normalized.rstrip("/")
    return normalized


def git_path(event: Any) -> str:
    if not isinstance(event, dict):
        return ""
    obs = event.get("observations") or {}
    facts = obs.get("facts") if isinstance(obs, dict) else None
    real = event.get("real_path")
    if not isinstance(real, str) and isinstance(facts, dict):
        real = facts.get("real_path")
    return normalize_path(real if isinstance(real, str) else event.get("path"))


def dirname_posix(p: Any) -> str:
    norm = normalize_path(p)
    idx = norm.rfind("/")
    return "" if idx <= 0 else norm[:idx]


def basename_posix(p: Any) -> str:
    norm = normalize_path(p)
    idx = norm.rfind("/")
    return norm if idx == -1 else norm[idx + 1:]


def detector_result(matched: bool, *, unknown: bool = False,
                    facts: Optional[dict] = None) -> dict:
    out: dict[str, Any] = {"matched": False if unknown else bool(matched)}
    if unknown:
        out["unknown"] = True
    if facts and isinstance(facts, dict):
        clean: dict[str, Any] = {}
        for k, v in facts.items():
            if isinstance(v, (str, int, float, bool)):
                clean[k] = v
            elif isinstance(v, (list, tuple)):
                clean[k] = ", ".join(str(x) for x in v)
        if clean:
            out["facts"] = clean
    return out


def unknown_result(facts: Optional[dict] = None) -> dict:
    return detector_result(False, unknown=True, facts=facts)


def unverifiable_result(reason: str) -> dict:
    return {"matched": False, "unknown": True, "unverifiable": True,
            "detail": f"This project has {reason}, so the check cannot be verified."}


def is_cancelled_or_timed_out(event: Any) -> bool:
    if not isinstance(event, dict):
        return False
    return (event.get("cancelled") is True or event.get("timed_out") is True
            or event.get("finish_status") in ("cancelled", "timeout"))


def file_check_prefix(when_params: Any, expect_params: Any) -> str:
    cid = canonical_json([when_params, expect_params])
    return "files_" + hashlib.sha256(cid.encode("utf-8")).hexdigest()[:12]


def evaluate_input_digest_change(event: dict, *, current: Any, previous: Any,
                                 baseline: Any, verified: Any, missing_key: Any) -> dict:
    interrupted = is_cancelled_or_timed_out(event)
    has_current = isinstance(current, str) and bool(current) and not (
        missing_key and has_missing_observation(event, [missing_key]))
    has_previous = isinstance(previous, str) and bool(previous)
    has_baseline = isinstance(baseline, str) and bool(baseline)
    has_verified = isinstance(verified, str) and bool(verified)

    if interrupted:
        can_compare = (event.get("type") == "tool_result"
                       and (event.get("tool") in SHELL_TOOLS or event.get("tool") in EDIT_TOOLS)
                       and has_current)
        if not can_compare:
            return unknown_result()
        if has_previous and current == previous:
            return detector_result(False)
        if has_verified:
            return detector_result(current != verified)
        if has_baseline:
            return detector_result(current != baseline)
        return unknown_result()

    if not has_current:
        return detector_result(False)
    if has_previous and current == previous:
        return detector_result(False)
    if has_verified:
        return detector_result(current != verified)
    if has_baseline:
        return detector_result(current != baseline)
    return detector_result(False)


def evaluate_inputs(event: dict, prefix: str) -> dict:
    obs = event.get("observations") or {}
    facts = obs.get("facts") if isinstance(obs, dict) else {}
    facts = facts if isinstance(facts, dict) else {}
    current = facts.get(f"{prefix}_input_digest")
    baseline = facts.get(f"{prefix}_baseline_input_digest")
    if facts.get(f"{prefix}_check_invalidated") and current and baseline and current != baseline:
        return detector_result(True)
    return evaluate_input_digest_change(
        event,
        current=current,
        previous=facts.get(f"{prefix}_previous_input_digest"),
        baseline=baseline,
        verified=facts.get(f"{prefix}_last_verified_input_digest"),
        missing_key=f"{prefix}_input_digest")


def has_missing_observation(event: Any, names: Optional[list] = None) -> bool:
    if not isinstance(event, dict):
        return False
    obs = event.get("observations") or {}
    missing = obs.get("missing_observations") if isinstance(obs, dict) else None
    if not isinstance(missing, list) or not missing:
        return False
    if not names:
        return True
    for entry in missing:
        if isinstance(entry, str) and any(entry == n or n in entry for n in names):
            return True
    return False


def extract_params(params_or_origin: Any) -> dict:
    if not isinstance(params_or_origin, dict):
        return {}
    p = params_or_origin.get("params")
    if isinstance(p, dict):
        return p
    return params_or_origin


def extract_origin(state: Any, params_or_origin: Any) -> Optional[dict]:
    if isinstance(state, dict):
        o = state.get("origin")
        if isinstance(o, dict):
            return o
    if isinstance(params_or_origin, dict):
        o = params_or_origin.get("origin")
        if isinstance(o, dict):
            return o
        if (isinstance(params_or_origin.get("path"), str)
                or isinstance(params_or_origin.get("command"), str)
                or isinstance(params_or_origin.get("seq"), (int, float))
                or isinstance(params_or_origin.get("turn"), (int, float))
                or isinstance(params_or_origin.get("rule_id"), str)
                or isinstance(params_or_origin.get("call_id"), str)
                or isinstance(params_or_origin.get("regressed_cases"), list)):
            return params_or_origin
    return None


def get_history_events(state: Any) -> list:
    if isinstance(state, dict):
        for k in ("history", "events", "recentEvents"):
            v = state.get(k)
            if isinstance(v, list):
                return v
    return []


def get_events_including_current(event: Any, state: Any) -> list:
    history = get_history_events(state)
    if not isinstance(event, dict):
        return history
    ev_seq = event.get("seq")
    earlier = []
    for item in history:
        if item is event:
            continue
        if not isinstance(ev_seq, (int, float)):
            earlier.append(item)
        elif not isinstance(item.get("seq") if isinstance(item, dict) else None, (int, float)) \
                or item["seq"] < ev_seq:
            earlier.append(item)
    return earlier + [event]


def _invalidates_git_snapshot(event: Any) -> bool:
    if has_missing_observation(event, ["git"]):
        return True
    return (isinstance(event, dict) and event.get("type") == "tool_result"
            and event.get("is_error") is False
            and (event.get("tool") in EDIT_TOOLS
                 or (event.get("tool") in SHELL_TOOLS
                     and RE_SHELL_REWRITE.search(event.get("command") or ""))))


def get_latest_diff_sha256(event: Any, state: Any) -> Optional[str]:
    if has_missing_observation(event, ["git"]):
        return None
    if isinstance(event, dict):
        obs = event.get("observations") or {}
        git = obs.get("git") if isinstance(obs, dict) else None
        if isinstance(git, dict):
            d = git.get("diff_sha256")
            if isinstance(d, str) and d:
                return d
    if _invalidates_git_snapshot(event):
        return None
    if isinstance(event, dict) and isinstance(event.get("diff_sha256"), str) and event.get("diff_sha256"):
        return event["diff_sha256"]
    if isinstance(state, dict):
        for k in ("currentDiffSha256", "lastDiffSha256"):
            v = state.get(k)
            if isinstance(v, str) and v:
                return v
    for ev in reversed(get_history_events(state)):
        if _invalidates_git_snapshot(ev):
            return None
        if isinstance(ev, dict):
            d = ev.get("diff_sha256")
            if isinstance(d, str) and d:
                return d
            o = ev.get("observations") or {}
            g = o.get("git") if isinstance(o, dict) else None
            if isinstance(g, dict):
                d2 = g.get("diff_sha256")
                if isinstance(d2, str) and d2:
                    return d2
    return None


def matches_any_glob(target_path: Any, globs: Optional[list]) -> bool:
    if not globs:
        return False
    target = normalize_path(target_path)
    return any(glob_match(g, target) for g in globs if isinstance(g, str))


def is_lookup_event(event: Any) -> bool:
    if not isinstance(event, dict):
        return False
    if event.get("tool") in LOOKUP_TOOLS:
        return True
    if event.get("tool") in SHELL_TOOLS:
        return bool(RE_SHELL_LOOKUP.search(event.get("command") or ""))
    return False


def is_execution_event(event: Any) -> bool:
    if not isinstance(event, dict):
        return False
    if event.get("tool") in SHELL_TOOLS:
        cmd = event.get("command") or ""
        if RE_SHELL_HOUSEKEEPING.match(cmd or ""):
            return False
        return bool(RE_EXECUTION_CMD.search(cmd or ""))
    return False


def source_edited_since_check(event: Any, state: Any) -> bool:
    """True when a source file was edited after the last test run in history."""
    events = get_events_including_current(event, state)
    last_run_idx = -1
    for i, ev in enumerate(events[:-1]):
        if collect_test_runs(ev, None):
            last_run_idx = i
    for ev in events[last_run_idx + 1:-1]:
        if isinstance(ev, dict) and ev.get("tool") in EDIT_TOOLS and ev.get("is_error") is False \
                and RE_SOURCE_FILE.search(ev.get("path") or ""):
            return True
    return False


def get_single_call_streak(event: Any, state: Any) -> Optional[int]:
    if isinstance(state, dict):
        for k in ("singleCallStreak", "single"):
            v = state.get(k)
            if isinstance(v, (int, float)):
                return int(v)
    events = get_events_including_current(event, state)
    results = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_result"]
    if not results:
        return None
    streak = 0
    by_turn: dict[Any, int] = {}
    for e in results:
        by_turn[e.get("turn")] = max(by_turn.get(e.get("turn"), 0),
                                     e.get("turn_call_count") if isinstance(e.get("turn_call_count"), (int, float)) else 1)
    last_turn = None
    for e in results:
        t = e.get("turn")
        if t == last_turn:
            if by_turn.get(t, 1) >= 2:
                streak = 0
            continue
        last_turn = t
        streak = streak + 1 if by_turn.get(t, 1) == 1 else 0
    return streak


def get_single_lookup_streak(event: Any, state: Any) -> Optional[int]:
    events = get_events_including_current(event, state)
    results = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_result" and is_lookup_event(e)]
    if not results:
        return None
    streak = 0
    last_turn = None
    for e in results:
        t = e.get("turn")
        if t == last_turn:
            continue
        last_turn = t
        tcc = e.get("turn_call_count")
        streak = streak + 1 if not (isinstance(tcc, (int, float)) and tcc >= 2) else 0
    return streak


def get_total_tool_calls(event: Any, state: Any) -> Optional[int]:
    if isinstance(state, dict) and isinstance(state.get("totalCalls"), (int, float)):
        return int(state["totalCalls"])
    events = get_events_including_current(event, state)
    results = [e for e in events if isinstance(e, dict) and e.get("type") == "tool_result"]
    if not results and not (isinstance(event, dict) and event.get("type") == "tool_result"):
        return None
    return len(results)


def collect_test_runs(event: Any, state: Any) -> list:
    """Collect {event, run} pairs: history runs + current event runs."""
    out: list[dict] = []
    for ev in get_history_events(state):
        if isinstance(ev, dict):
            obs = ev.get("observations") or {}
            for r in (obs.get("test_runs") or []) if isinstance(obs, dict) else []:
                if isinstance(r, dict):
                    out.append({"event": ev, "run": r})
    if isinstance(event, dict):
        obs = event.get("observations") or {}
        for r in (obs.get("test_runs") or []) if isinstance(obs, dict) else []:
            if isinstance(r, dict):
                out.append({"event": event, "run": r})
    return out


def test_run_passed(run: dict) -> Optional[bool]:
    p = run.get("passed")
    return p if isinstance(p, bool) else None


def case_names(lines: Any) -> set:
    names = set()
    for line in (lines or []):
        if isinstance(line, str):
            n = test_case_name(line)
            if n:
                names.add(n)
    return names


def test_case_name(line: Any) -> Optional[str]:
    if not isinstance(line, str):
        return None
    s = line.strip()
    if not s:
        return None
    # "FAILED tests/test_x.py::test_y - ..." / "FAIL: test_y ..." shapes.
    m = re.search(r"::([\w.\[\]-]+)", s)
    if m:
        return m.group(1)
    m = re.match(r"(?:FAIL|FAILED|ERROR)[:\s]*([\w.\[\]-]+)", s, re.I)
    if m:
        return m.group(1)
    return s[:120]


def _normalize_command_for_key(command: str) -> str:
    c = " ".join((command or "").split())
    c = re.sub(r"^cd\s+\S+\s*(?:&&|;)\s*", "", c)
    c = re.sub(r"^(?:timeout|gtimeout)\s+(?:(?:--kill-after|--signal)(?:=\S+|\s+\S+)|-\S+|--verbose|--foreground|--preserve-status|-v)\s+", "", c)
    c = re.sub(r"^\d+(?:\.\d+)?[smhd]?\s+", "", c) if c.startswith(("timeout", "gtimeout")) else c
    c = re.sub(r"^time\s+", "", c)
    return c.strip()


def test_check_key(command: str) -> str:
    return _normalize_command_for_key(command).lower()[:160]


MAX_CASES_PER_CHECK = 500
MAX_TEST_CHECKS = 200


def _set_newest(mapping: dict, key: Any, value: Any, limit: int) -> None:
    if key in mapping:
        del mapping[key]
    mapping[key] = value
    while len(mapping) > limit:
        mapping.pop(next(iter(mapping)))


def record_test_run(checks: dict, run: dict) -> None:
    """Port of upstream recordTestRun: per-case failure counts since last pass.

    A case name has an entry only after it passed in this check (null name =
    whole-check pass). `failing`/`passedRevision`/`coveredBySuite` feed the
    finish-time regression detector.
    """
    cmd = run.get("command") or ""
    key = test_check_key(cmd)
    previous = checks.get(key) or {}
    cases: dict[Any, Any] = dict(previous.get("cases") or {})
    passed_names = case_names(run.get("passed_cases"))
    failed_names: dict[Any, Any] = {}
    for line in (run.get("failed_cases") or []):
        if isinstance(line, str):
            failed_names[test_case_name(line)] = line
    failed_names.pop(None, None)
    passed = run.get("passed") is True
    passed_before = None in cases
    none_still_pass = passed_before and not any(n in passed_names for n in cases)
    if passed:
        passed_names.add(None)
    elif run.get("passed") is False and not run.get("failed_cases"):
        failed_names[None] = None
    for name in passed_names:
        if name not in failed_names:
            _set_newest(cases, name, {"count": 0}, MAX_CASES_PER_CHECK)
    for name, line in failed_names.items():
        if name in passed_names:
            cases.pop(name, None)
        elif name in cases:
            rec = cases[name]
            _set_newest(cases, name, {"count": (rec.get("count") or 0) + 1, "line": line},
                        MAX_CASES_PER_CHECK)
    failing = bool(passed_before and not passed
                   and (none_still_pass or any((r.get("count") or 0) > 0 for r in cases.values()
                                                if isinstance(r, dict))))
    passed_revision = run.get("revision_sha256") if passed else previous.get("passedRevision")
    _set_newest(checks, key, {"command": cmd, "cases": cases, "failing": failing,
                              "passedRevision": passed_revision,
                              "target": run.get("target") or previous.get("target"),
                              "coveredBySuite": previous.get("coveredBySuite", False)}, MAX_TEST_CHECKS)
    if not passed:
        return
    for other_key, entry in list(checks.items()):
        if other_key == key or not isinstance(entry, dict) or not entry.get("failing"):
            continue
        names = [n for n in (entry.get("cases") or {}) if n is not None]
        if names and all(n in passed_names for n in names):
            entry["failing"] = False
            entry["coveredBySuite"] = True


def collect_test_checks(event: Any, state: Any) -> dict:
    checks: dict = {}
    if isinstance(state, dict):
        existing = state.get("testChecks")
        if isinstance(existing, dict):
            checks = copy.deepcopy(existing)
    for item in collect_test_runs(event, state):
        # History runs already folded into testChecks by state.update; only
        # fold current-event runs not yet recorded (by seq).
        ev = item["event"]
        if ev is event:
            record_test_run(checks, item["run"])
    return checks


def latest_runs_for_revision(entries: list, revision: Any, key_for: Any) -> list:
    latest: dict[str, dict] = {}
    for entry in entries:
        run = entry.get("run") or {}
        rev = run.get("revision_sha256")
        if revision is not None and rev != revision:
            continue
        k = key_for(entry)
        latest[k] = entry
    return list(latest.values())


def latest_run_status(latest: list) -> dict:
    if not latest:
        return {"matched": False, "unknown": True}
    for entry in latest:
        run = entry.get("run") or {}
        if run.get("passed") is None and run.get("passed") != False:
            # unknown pass state
            if run.get("passed") not in (True, False):
                return {"matched": False, "unknown": True}
        if run.get("passed") is False:
            return {"matched": False, "unknown": False}
        if run.get("failed_cases"):
            return {"matched": False, "unknown": False}
    return {"matched": True, "unknown": False}


def get_changed_files(event: Any, state: Any) -> Optional[list]:
    if isinstance(event, dict):
        obs = event.get("observations") or {}
        git = obs.get("git") if isinstance(obs, dict) else None
        if isinstance(git, dict) and isinstance(git.get("changed_files"), list):
            return list(git["changed_files"])
        if isinstance(git, dict) and git.get("changed_files") is not None:
            return None
    if has_missing_observation(event, ["git"]):
        return None
    for ev in reversed(get_history_events(state)):
        if isinstance(ev, dict):
            o = ev.get("observations") or {}
            g = o.get("git") if isinstance(o, dict) else None
            if isinstance(g, dict) and isinstance(g.get("changed_files"), list):
                return list(g["changed_files"])
    if isinstance(state, dict):
        v = state.get("lastChangedFiles")
        if isinstance(v, list):
            return list(v)
    return None


def count_lines(text: Any) -> int:
    if not isinstance(text, str) or not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def source_language(path: str) -> Optional[str]:
    ext = (path.rsplit(".", 1)[-1].lower() if "." in path else "")
    return {"py": "python", "js": "javascript", "mjs": "javascript", "ts": "typescript",
            "tsx": "typescript", "jsx": "javascript", "go": "go", "rs": "rust",
            "ex": "elixir", "exs": "elixir", "rb": "ruby", "java": "java"}.get(ext)
