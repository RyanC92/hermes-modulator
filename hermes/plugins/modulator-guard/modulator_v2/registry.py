"""Detectors, transforms, facts (port of upstream src/detectors/* +
src/transforms/* + src/contracts/registry.mjs, worker/IO parts dropped).

Registry is plain dicts: name -> {"run": fn(event, state, params_or_origin),
"expect"?: bool, "target"?: "input"|"output"}. Detector outcomes are the
helpers.py shape: {"matched": bool, "unknown"?: bool} plus optional
"facts"/"origin" so obligations can arm and templates can interpolate.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any, Callable, Optional

from .helpers import (
    EDIT_TOOLS, RE_DEFECT_LANGUAGE, RE_EDIT_MISMATCH, RE_EXECUTION_CMD,
    RE_PATH_NOT_FOUND, RE_SHELL_REWRITE, RE_SOURCE_FILE, RE_TEST_FILE,
    SHELL_TOOLS, TS_INPUT_GLOBS, ELIXIR_INPUT_GLOBS, basename_posix,
    case_names, collect_test_checks, collect_test_runs, count_lines,
    detector_result, dirname_posix, evaluate_inputs, extract_origin,
    extract_params, file_check_prefix, get_changed_files,
    get_events_including_current, get_history_events, get_latest_diff_sha256,
    get_single_call_streak, get_single_lookup_streak, get_total_tool_calls,
    git_path, has_missing_observation, is_cancelled_or_timed_out,
    is_execution_event, is_lookup_event, latest_run_status,
    latest_runs_for_revision, matches_any_glob, normalize_path,
    source_edited_since_check, test_case_name, test_check_key, unknown_result,
)
from .patterns import command_match

BUILTIN_FACTS = frozenset({
    "facts", "nearby", "current", "regressed", "regressed_check",
    "problems", "file", "parse_error", "share", "review_brief",
    "unchecked_files", "repair",
})

DetFn = Callable[[dict, dict, Any], dict]


def _ev(event: Any) -> dict:
    return event if isinstance(event, dict) else {}


def _params(params_or_origin: Any) -> dict:
    return extract_params(params_or_origin)


def _obs(event: dict) -> dict:
    o = event.get("observations") or {}
    return o if isinstance(o, dict) else {}


def _facts(event: dict) -> dict:
    f = _obs(event).get("facts") or {}
    return f if isinstance(f, dict) else {}


def _tool(event: dict) -> str:
    return str(event.get("tool") or "")


def _output_text(event: dict) -> str:
    c = event.get("content")
    if isinstance(c, str):
        return c
    return ""


def _changed_files_list(event: dict, state: dict) -> Optional[list]:
    files = get_changed_files(event, state)
    if files is None:
        return None
    return [normalize_path(f) for f in files if isinstance(f, str)]


def _pattern_list(v: Any) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, list):
        return [x for x in v if isinstance(x, str)]
    return []


def _matching_runs(event: dict, patterns: list[str]) -> list[dict]:
    obs = _obs(event)
    runs = [r for r in (obs.get("test_runs") or []) if isinstance(r, dict)]
    return [r for r in runs
            if any(command_match(p, str(r.get("command") or "")) for p in patterns)]


def _pass_state(run: dict) -> Optional[bool]:
    return run.get("passed") if isinstance(run.get("passed"), bool) else None


# ---------------------------------------------------------------------------
# universal-build detectors
# ---------------------------------------------------------------------------

def det_always(event, state, params_or_origin=None):
    return {"matched": True, "facts": _template_facts(event, state)}


def det_path_not_found(event, state, params_or_origin=None):
    event = _ev(event)
    if _tool(event) in SHELL_TOOLS and event.get("is_error") is False \
            and not RE_PATH_NOT_FOUND.search(_output_text(event)):
        return detector_result(False)
    if RE_PATH_NOT_FOUND.search(_output_text(event)):
        facts = _template_facts(event, state)
        out = detector_result(True, facts={k: facts[k] for k in ("nearby",) if facts.get(k)})
        return out
    return detector_result(False)


def det_path_found(event, state, params_or_origin=None):
    event = _ev(event)
    if _tool(event) in EDIT_TOOLS and event.get("is_error") is False:
        return detector_result(True)
    if _tool(event) in SHELL_TOOLS and event.get("is_error") is True \
            and (event.get("exit_code") in (0, None)) \
            and RE_PATH_NOT_FOUND.search(_output_text(event)):
        out = detector_result(True)
        out["facts"] = {
            "nearby": _template_facts(event, state).get("nearby", ""),
            "path": git_path(event),
        }
        return out
    return detector_result(False)


def det_edit_did_not_match(event, state, params_or_origin=None):
    event = _ev(event)
    if _tool(event) not in EDIT_TOOLS:
        return detector_result(False)
    if RE_EDIT_MISMATCH.search(_output_text(event)):
        if event.get("is_error") is False:
            return {"matched": True, "facts": _template_facts(event, state)}
        return {"matched": True, "facts": _template_facts(event, state)}
    return detector_result(False)


def det_edit_succeeded(event, state, params_or_origin=None):
    event = _ev(event)
    if _tool(event) not in EDIT_TOOLS:
        return detector_result(False)
    if event.get("is_error") is True:
        return detector_result(False)
    if RE_EDIT_MISMATCH.search(_output_text(event)):
        return detector_result(False)
    return detector_result(True)


def det_edit_applied(event, state, params_or_origin=None):
    return det_edit_succeeded(event, state, params_or_origin)


def det_native_edit(event, state, params_or_origin=None):
    event = _ev(event)
    return detector_result(_tool(event) in EDIT_TOOLS and event.get("is_error") is False)


def det_single_call_streak(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    minimum = _params(params_or_origin).get("min")
    minimum = int(minimum) if isinstance(minimum, (int, float)) else 4
    streak = get_single_call_streak(event, state)
    if streak is None:
        return unknown_result()
    return detector_result(streak >= minimum)


def det_single_lookup_streak(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    minimum = _params(params_or_origin).get("min")
    minimum = int(minimum) if isinstance(minimum, (int, float)) else 4
    streak = get_single_lookup_streak(event, state)
    if streak is None:
        return unknown_result()
    return detector_result(streak >= minimum)


def det_batched_turn(event, state, params_or_origin=None):
    event = _ev(event)
    if event.get("type") != "tool_result":
        return detector_result(False)
    tcc = event.get("turn_call_count")
    return detector_result(isinstance(tcc, (int, float)) and tcc >= 2)


def det_shell_rewrote_source(event, state, params_or_origin=None):
    event = _ev(event)
    return detector_result(
        _tool(event) in SHELL_TOOLS and event.get("is_error") is False
        and bool(RE_SHELL_REWRITE.search(event.get("command") or "")))


def _command_has_timeout(command: str) -> bool:
    return bool(re.search(r"(?:^|[\s;&|])(?:timeout|gtimeout)\s+", command or ""))


def det_root_search_unlimited(event, state, params_or_origin=None):
    event = _ev(event)
    cmd = event.get("command") or ""
    return detector_result(
        _tool(event) in SHELL_TOOLS
        and bool(re.search(r"(?:^|[\s;&|])((?:find|ls|grep|rg)\s+\.(?:\s|$)|(?:find|grep|rg)\s+(?:-[^\s]+\s+)*(?:\.|/)\s|$)", cmd))
        and not _command_has_timeout(cmd))


def det_test_run_unlimited(event, state, params_or_origin=None):
    event = _ev(event)
    cmd = event.get("command") or ""
    return detector_result(
        _tool(event) in SHELL_TOOLS and bool(RE_EXECUTION_CMD.search(cmd))
        and not _command_has_timeout(cmd))


def det_command_unlimited(event, state, params_or_origin=None):
    event = _ev(event)
    cmd = event.get("command") or ""
    return detector_result(_tool(event) in SHELL_TOOLS and not _command_has_timeout(cmd))


def det_long_shell_output(event, state, params_or_origin=None):
    event = _ev(event)
    p = _params(params_or_origin)
    min_lines = p.get("min_lines", 121)
    min_bytes = p.get("min_bytes", 8193)
    out = _output_text(event)
    return detector_result(
        _tool(event) in SHELL_TOOLS
        and (count_lines(out) >= (min_lines if isinstance(min_lines, (int, float)) else 121)
             or len(out.encode("utf-8")) >= (min_bytes if isinstance(min_bytes, (int, float)) else 8193)))


def det_output_over(event, state, params_or_origin=None):
    event = _ev(event)
    p = _params(params_or_origin)
    kb = p.get("kb", 16)
    lines = p.get("lines", 300)
    out = _output_text(event)
    return detector_result(
        len(out.encode("utf-8")) >= (kb * 1024 if isinstance(kb, (int, float)) else 16384)
        or count_lines(out) >= (lines if isinstance(lines, (int, float)) else 300))


def det_file_incomplete(event, state, params_or_origin=None):
    event = _ev(event)
    facts = _template_facts(event, state)
    text = _output_text(event) or facts.get("file", "")
    if _tool(event) in EDIT_TOOLS and event.get("is_error") is False \
            and not facts.get("parse_error"):
        return detector_result(False)
    if facts.get("parse_error"):
        out = detector_result(True)
        out["facts"] = {
            "file": facts.get("file", git_path(event)),
            "parse_error": facts["parse_error"],
            "repair": facts.get("repair", ""),
        }
        return out
    return detector_result(False)


def det_file_parses(event, state, params_or_origin=None):
    event = _ev(event)
    facts = _template_facts(event, state)
    if _tool(event) in EDIT_TOOLS and event.get("is_error") is False \
            and not facts.get("parse_error"):
        return detector_result(True)
    return detector_result(False)


def det_tests_regressed_twice(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    if is_cancelled_or_timed_out(event):
        return unknown_result()
    if event.get("type") == "finish":
        return _failed_checks_at_finish(event, state)
    if has_missing_observation(event, ["test_runs"]):
        return unknown_result()
    current_runs = _obs(event).get("test_runs")
    if not isinstance(current_runs, list) or not current_runs:
        return detector_result(False)
    params = _params(params_or_origin)
    min_regressions = params.get("min_regressions", 2)
    if not isinstance(min_regressions, (int, float)) or isinstance(min_regressions, bool):
        min_regressions = 2
    checks = collect_test_checks(event, state)
    regressions: dict[str, dict] = {}
    for run in current_runs:
        if not isinstance(run, dict) or run.get("passed") is None:
            continue
        check = test_check_key(str(run.get("command") or ""))
        entry = checks.get(check)
        if entry is None:
            continue
        cases = entry.get("cases") or {}
        failed_names = case_names(run.get("failed_cases")) if run.get("failed_cases") else {None}
        for name in failed_names:
            rec = cases.get(name) if name is not None else cases.get(None)
            count = (rec.get("count") if isinstance(rec, dict) else None) or 0
            if count < min_regressions:
                continue
            slot = regressions.setdefault(check, {"command": run.get("command") or "", "names": set()})
            slot["names"].add(name if name is not None else (run.get("command") or ""))
    if not regressions:
        return detector_result(False)
    open_origins = state.get("openOrigins") or []
    matches = []
    for check, slot in regressions.items():
        entry = checks[check]
        unresolved: dict[Any, Any] = {}
        previous = next((o for o in open_origins if isinstance(o, dict) and o.get("check") == check), None)
        if previous:
            for line in (previous.get("regressed_cases") or []):
                unresolved[test_case_name(line)] = line
        for name, rec in (entry.get("cases") or {}).items():
            if name is not None and isinstance(rec, dict) and (rec.get("count") or 0) >= min_regressions:
                unresolved[name] = rec.get("line")
        origin: dict[str, Any] = {"check": check, "command": slot["command"]}
        if unresolved:
            origin["regressed_cases"] = [v for v in unresolved.values() if isinstance(v, str)]
        matches.append({
            "facts": {
                "regressed": ", ".join(sorted(set(slot["names"]) | {k for k in unresolved if k is not None})),
                "regressed_check": slot["command"],
            },
            "origin": origin,
        })
    first, rest = matches[0], matches[1:]
    out = detector_result(True)
    out["facts"] = first["facts"]
    out["origin"] = first["origin"]
    if rest:
        out["additionalMatches"] = rest
    return out


def _failed_checks_at_finish(event: dict, state: dict) -> dict:
    """Checks that passed earlier and failed in their latest run, at finish."""
    if event.get("finish_status") != "attempt" or event.get("role") != "build":
        return detector_result(False)
    held = {o.get("check") for o in (state.get("openOrigins") or []) if isinstance(o, dict)}
    current_revs: set[str] = set()
    git = _obs(event).get("git")
    if isinstance(git, dict):
        if git.get("dirty") is False:
            head = git.get("head_sha")
            if isinstance(head, str) and head:
                current_revs.add("sha256:" + hashlib.sha256(head.encode("utf-8")).hexdigest())
        d = git.get("diff_sha256")
        if isinstance(d, str) and d:
            current_revs.add(d)
    facts = _facts(event)
    for k in ("ts_input_digest", "elixir_input_digest"):
        v = facts.get(k)
        if isinstance(v, str) and v:
            current_revs.add(v)
    matches = []
    for check, entry in collect_test_checks(event, state).items():
        if check in held:
            continue
        cases = entry.get("cases") or {}
        failing = any(isinstance(r, dict) and r.get("count", 0) > 0 for r in cases.values())
        if not failing:
            continue
        passed_rev = entry.get("passedRevision")
        if passed_rev and passed_rev in current_revs:
            continue
        regressed = sorted(n for n, r in cases.items()
                             if n is not None and isinstance(r, dict) and r.get("count", 0) > 0)
        origin: dict[str, Any] = {"check": check, "command": entry.get("command") or "", "finish_only": True}
        lines = [cases[n].get("line") for n in regressed if isinstance(cases[n].get("line"), str)]
        if lines:
            origin["regressed_cases"] = lines
        matches.append({
            "facts": {
                "regressed": ", ".join(regressed) or (entry.get("command") or ""),
                "regressed_check": entry.get("command") or "",
            },
            "origin": origin,
        })
    if not matches:
        return detector_result(False)
    first, rest = matches[0], matches[1:]
    out = detector_result(True)
    out["facts"] = first["facts"]
    out["origin"] = first["origin"]
    if rest:
        out["additionalMatches"] = rest
    return out


def det_tests_green(event, state, params_or_origin=None):
    event = _ev(event)
    checks = collect_test_checks(event, state if isinstance(state, dict) else {})
    entries = [(k, v) for k, v in checks.items() if isinstance(v, dict) and v.get("cases")]
    if not entries:
        return detector_result(False)
    for _key, entry in entries:
        if entry.get("failing"):
            return detector_result(False)
        for rec in (entry.get("cases") or {}).values():
            if isinstance(rec, dict) and (rec.get("count") or 0) > 0:
                return detector_result(False)
    return detector_result(True)


def det_diff_unclean(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    facts = _template_facts(event, state)
    problems = facts.get("problems")
    return detector_result(bool(problems))


def det_diff_clean(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    facts = _template_facts(event, state)
    if facts.get("problems"):
        return detector_result(False)
    if has_missing_observation(event, ["git"]):
        return unknown_result()
    if facts.get("git_unavailable"):
        return unknown_result()
    return detector_result(True)


def det_tests_passed_diff_unread(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    params = _params(params_or_origin)
    min_lines = params.get("min_lines", 40)
    if not det_tests_green(event, state, params_or_origin).get("matched"):
        return detector_result(False)
    diff = (event.get("diff_text") or _obs(event).get("diff_text") or "")
    if isinstance(diff, str) and diff:
        if count_lines(diff) < (min_lines if isinstance(min_lines, (int, float)) else 40):
            return detector_result(False)
    seen_diff = False
    for ev in get_events_including_current(event, state):
        if isinstance(ev, dict):
            if is_lookup_event(ev) and (ev.get("command") or "").startswith("git diff"):
                seen_diff = True
                break
            if ev.get("type") == "tool_result" and _tool(ev) in LOOKUP_TOOLS \
                    and isinstance(ev.get("path"), str) and ev["path"].startswith(".diff"):
                seen_diff = True
                break
    return detector_result(not seen_diff)


def det_diff_read(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    for ev in get_events_including_current(event, state):
        if isinstance(ev, dict):
            cmd = ev.get("command") or ""
            if cmd.startswith("git diff") or "git diff" in cmd:
                return detector_result(True)
    return detector_result(False)


def det_edits_unchecked(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    facts = _template_facts(event, state)
    unchecked = facts.get("unchecked_files")
    if isinstance(unchecked, list) and unchecked:
        out = detector_result(True)
        out["facts"] = {"unchecked_files": ", ".join(str(x) for x in unchecked)}
        return out
    if source_edited_since_check(event, state):
        changed = _changed_files_list(event, state) or []
        src = [f for f in changed if RE_SOURCE_FILE.search(f)]
        out = detector_result(True)
        out["facts"] = {"unchecked_files": ", ".join(src) if src else ""}
        return out
    return detector_result(False)


def det_diff_not_reviewed(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    files = _changed_files_list(event, state)
    if files is None:
        if has_missing_observation(event, ["git"]):
            return unknown_result()
        return detector_result(False)
    if not files:
        return detector_result(False)
    reviewed = state.get("lastReviewDiffSha256") or state.get("reviewedDiffSha256")
    current = get_latest_diff_sha256(event, state)
    if reviewed and current and reviewed == current:
        return detector_result(False)
    origin = extract_origin(state, params_or_origin)
    if origin and origin.get("diff_sha256") == reviewed and reviewed:
        return detector_result(False)
    return detector_result(True)


def det_findings_resolved(event, state, params_or_origin=None):
    event = _ev(event)
    review = event.get("review_result") if isinstance(event.get("review_result"), dict) else None
    if review and review.get("verdict") in ("pass", "needs-fix"):
        return detector_result(True)
    if event.get("verdict") in ("pass", "needs-fix"):
        return detector_result(True)
    return detector_result(False)


def det_budget_ahead_of_progress(event, state, params_or_origin=None):
    event = _ev(event)
    if event.get("type") != "finish":
        return detector_result(False)
    state = state if isinstance(state, dict) else {}
    total = get_total_tool_calls(event, state)
    if total is None:
        return unknown_result()
    p = _params(params_or_origin)
    max_calls = p.get("max_calls", 60)
    return detector_result(total > (max_calls if isinstance(max_calls, (int, float)) else 60))


def det_broad_traversal_blocked(event, state, params_or_origin=None):
    event = _ev(event)
    path = event.get("path") or ""
    if path in (".", "/", "") or path.startswith("../") or path == "..":
        return detector_result(True)
    return detector_result(False)


# ---------------------------------------------------------------------------
# universal-review detectors
# ---------------------------------------------------------------------------

def _findings(event: dict) -> list[dict]:
    per = []
    rr = event.get("review_result") if isinstance(event.get("review_result"), dict) else None
    if rr:
        per.extend(rr.get("findings") or [])
    obs = _obs(event)
    per.extend(obs.get("findings") or [])
    facts = _facts(event)
    per.extend(facts.get("findings") or [])
    return [f for f in per if isinstance(f, dict)]


def det_calls_made(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    minimum = _params(params_or_origin).get("min")
    minimum = int(minimum) if isinstance(minimum, (int, float)) else 2
    total = get_total_tool_calls(event, state)
    if total is None:
        return unknown_result()
    return detector_result(total >= minimum)


def det_read_outside_diff(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    files = _changed_files_list(event, state) or []
    for ev in get_history_events(state):
        if isinstance(ev, dict) and ev.get("type") == "tool_result" \
                and _tool(ev) in ("read", "read_file", "grep", "search_files") \
                and git_path(ev) and git_path(ev) not in files:
            return detector_result(True)
    return detector_result(False)


def det_nothing_executed(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    minimum = _params(params_or_origin).get("min")
    minimum = int(minimum) if isinstance(minimum, (int, float)) else 4
    executed = 0
    for ev in get_events_including_current(event, state):
        if isinstance(ev, dict) and ev.get("type") == "tool_result" and is_execution_event(ev):
            executed += 1
    total = get_total_tool_calls(event, state) or 0
    return detector_result(total >= minimum and executed == 0)


def det_executed(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    for ev in get_events_including_current(event, state):
        if isinstance(ev, dict) and ev.get("type") == "tool_result" and is_execution_event(ev):
            return detector_result(True)
    return detector_result(False)


def det_blocking_findings_over(event, state, params_or_origin=None):
    event = _ev(event)
    maximum = _params(params_or_origin).get("max")
    maximum = int(maximum) if isinstance(maximum, (int, float)) else 3
    findings = _findings(event)
    blocking = [f for f in findings
                if str(f.get("severity") or "blocking").lower() == "blocking"]
    return detector_result(len(blocking) > maximum)


def det_findings_reassessed(event, state, params_or_origin=None):
    return detector_result(False)


def det_only_test_findings(event, state, params_or_origin=None):
    event = _ev(event)
    findings = _findings(event)
    if not findings:
        return detector_result(False)
    return detector_result(all(RE_TEST_FILE.search(str(f.get("path") or "")) for f in findings))


def det_defect_marked_advisory(event, state, params_or_origin=None):
    event = _ev(event)
    for f in _findings(event):
        sev = str(f.get("severity") or "").lower()
        text = f"{f.get('title') or ''} {f.get('description') or ''} {f.get('path') or ''}"
        if sev in ("minor", "advisory") and RE_DEFECT_LANGUAGE.search(text):
            return detector_result(True)
    return detector_result(False)


def det_verdict_resubmitted(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    if event.get("type") == "finish" and event.get("finish_kind") == "review_verdict" \
            and event.get("finish_status") == "attempt":
        return detector_result(True)
    return detector_result(False)


# ---------------------------------------------------------------------------
# file-checks detectors
# ---------------------------------------------------------------------------

def det_files_edited(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    params = _params(params_or_origin)
    globs = params.get("globs") or []
    exclude = params.get("exclude_globs") or []
    if event.get("type") == "tool_result" and _tool(event) in EDIT_TOOLS \
            and event.get("is_error") is False:
        p = git_path(event) or normalize_path(event.get("path"))
        if p and matches_any_glob(p, globs) and not matches_any_glob(p, exclude):
            return detector_result(True, facts={"file": p})
    files = _changed_files_list(event, state) or []
    for f in files:
        if matches_any_glob(f, globs) and not matches_any_glob(f, exclude):
            return detector_result(True, facts={"file": f})
    return detector_result(False)


def det_command_passed_for_head(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    params = _params(params_or_origin)
    patterns = _pattern_list(params.get("command_patterns"))
    if not patterns:
        return unknown_result()
    if has_missing_observation(event, ["test_runs"]):
        return unknown_result()
    origin = extract_origin(state, params_or_origin)
    if origin and origin.get("revision_sha256"):
        revision = origin["revision_sha256"]
    else:
        revision = get_latest_diff_sha256(event, state) or _facts(event).get("head_revision")
    runs = _matching_runs(event, patterns)
    if revision is not None:
        matched = [r for r in runs if r.get("revision_sha256") == revision]
        if not matched:
            # No run recorded for the current revision: not passed.
            return detector_result(False)
        runs = matched
    if not runs:
        return detector_result(False)
    latest = runs[-1]
    passed = latest.get("passed")
    if not isinstance(passed, bool):
        if latest.get("exit_code") == 0 and not latest.get("failed_cases") \
                and event.get("is_error") is not True:
            passed = True
        else:
            return unknown_result()
    return detector_result(bool(passed) and not latest.get("failed_cases"))


# ---------------------------------------------------------------------------
# stack-typescript detectors
# ---------------------------------------------------------------------------

def det_ts_source_edited(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    params = _params(params_or_origin)
    if event.get("type") == "tool_result" and _tool(event) in EDIT_TOOLS \
            and event.get("is_error") is False:
        p = git_path(event) or normalize_path(event.get("path"))
        globs = params.get("globs") or list(TS_INPUT_GLOBS)
        if p and matches_any_glob(p, globs):
            return detector_result(True, facts={"file": p})
    files = _changed_files_list(event, state) or []
    if any(matches_any_glob(f, TS_INPUT_GLOBS) for f in files):
        return detector_result(True)
    return evaluate_inputs(event, "ts")


def det_ts_typecheck_passed(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    if has_missing_observation(event, ["test_runs", "ts_typecheck"]):
        return unknown_result()
    patterns = ["*tsc*--noEmit*", "*tsc -p *", "*typecheck*", "*tsgo*"]
    typecheck_runs = [r for r in _matching_runs(event, patterns)
                      if r.get("passed") is True and not r.get("failed_cases")]
    revision = get_latest_diff_sha256(event, state)
    if typecheck_runs:
        if revision is None or any(r.get("revision_sha256") == revision for r in typecheck_runs):
            return detector_result(True)
        return detector_result(False)
    return evaluate_inputs(event, "ts")


def det_node_esm_import_error(event, state, params_or_origin=None):
    event = _ev(event)
    out = _output_text(event)
    if re.search(r"ERR_MODULE_NOT_FOUND|Cannot find module", out) \
            and event.get("is_error") is True:
        return detector_result(True)
    return detector_result(False)


def det_esm_import_fixed_cleanly(event, state, params_or_origin=None):
    return detector_result(False)


# ---------------------------------------------------------------------------
# stack-signal + git-status detectors (upstream stack-signal.mjs /
# git-status.mjs — adapter supplies stack_signals facts; Hermes adapter
# does not yet, so these match nothing until it does, but packs validate)
# ---------------------------------------------------------------------------

_STACK_SIGNAL_VALUES = ("go-generate", "prisma-client")
_RE_GIT_STATUS_CMD = re.compile(r"^git[ \t]+status[ \t]+(?:--short|-s|-sb|-bs|--porcelain(?:=v1)?)$")
_RE_GIT_DIRTY = re.compile(r"^(?:\?\?|[MADRCUT][MADRCUT ]| [MADRCUT]) [^\r\n]+$", re.M)


def det_stack_signal(event, state, params_or_origin=None):
    event = _ev(event)
    params = _params(params_or_origin)
    signal = params.get("signal")
    if signal not in _STACK_SIGNAL_VALUES:
        return detector_result(False)
    signals = _facts(event).get("stack_signals")
    return detector_result(bool(
        event.get("path") and _tool(event) in ("read", "edit", "write")
        and event.get("is_error") is False
        and not is_cancelled_or_timed_out(event)
        and event.get("exit_code") in (None, 0)
        and isinstance(signals, list) and signal in signals))


def det_git_status_changes(event, state, params_or_origin=None):
    event = _ev(event)
    cmd = str(event.get("command") or "").strip()
    return detector_result(bool(
        _tool(event) == "bash" and event.get("is_error") is False
        and not is_cancelled_or_timed_out(event)
        and event.get("exit_code") == 0
        and _RE_GIT_STATUS_CMD.match(cmd)
        and _RE_GIT_DIRTY.search(_output_text(event))))


# ---------------------------------------------------------------------------
# stack-elixir detectors
# ---------------------------------------------------------------------------

def det_elixir_source_edited(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    params = _params(params_or_origin)
    if event.get("type") == "tool_result" and _tool(event) in EDIT_TOOLS \
            and event.get("is_error") is False:
        p = git_path(event) or normalize_path(event.get("path"))
        globs = params.get("globs") or list(ELIXIR_INPUT_GLOBS)
        if p and matches_any_glob(p, globs):
            return detector_result(True, facts={"file": p})
    files = _changed_files_list(event, state) or []
    if any(matches_any_glob(f, ELIXIR_INPUT_GLOBS) for f in files):
        return detector_result(True)
    return evaluate_inputs(event, "elixir")


def det_elixir_passed(event, state, params_or_origin=None):
    event = _ev(event)
    state = state if isinstance(state, dict) else {}
    if has_missing_observation(event, ["test_runs"]):
        return unknown_result()
    patterns = ["mix compile*", "mix test*", "mix.bat compile*", "mix.bat test*"]
    runs = [r for r in _matching_runs(event, patterns)
            if r.get("passed") is True and not r.get("failed_cases")]
    revision = get_latest_diff_sha256(event, state)
    if runs:
        if revision is None or any(r.get("revision_sha256") == revision for r in runs):
            return detector_result(True)
        return detector_result(False)
    return evaluate_inputs(event, "elixir")


# ---------------------------------------------------------------------------
# template facts (facts / nearby / current / problems / file / ...)
# Guard-computed facts ride in event.observations["facts"].
# ---------------------------------------------------------------------------

def _template_facts(event: dict, state: dict) -> dict:
    provided = _facts(event)
    facts: dict[str, Any] = {}
    for k in ("facts", "nearby", "current", "problems", "file", "parse_error",
              "share", "review_brief", "repair", "git_unavailable",
              "unchecked_files"):
        if k in provided:
            facts[k] = provided[k]
    # Nearby entries for path_not_found: siblings in the same directory.
    if "nearby" not in facts:
        target = git_path(event)
        directory = dirname_posix(target)
        changed = state.get("editedPaths") if isinstance(state, dict) else None
        siblings = []
        if isinstance(changed, (set, list, tuple)):
            for p in changed:
                if isinstance(p, str) and dirname_posix(p) == directory and p != target:
                    siblings.append(basename_posix(p))
        if siblings:
            facts["nearby"] = ", ".join(sorted(siblings)[:8])
    # Current excerpt for edit_did_not_match.
    if "current" not in facts:
        excerpts = _obs(event).get("file_excerpts") or []
        for ex in excerpts:
            if isinstance(ex, dict) and ex.get("path") == git_path(event) \
                    and isinstance(ex.get("text"), str):
                facts["current"] = ex["text"][:2000]
                break
        if "current" not in facts and isinstance(event.get("path"), str):
            for ex in excerpts:
                if isinstance(ex, dict) and ex.get("path") == event["path"] \
                        and isinstance(ex.get("text"), str):
                    facts["current"] = ex["text"][:2000]
                    break
    if "problems" not in facts:
        git = _obs(event).get("git") if isinstance(_obs(event).get("git"), dict) else {}
        problems = git.get("problems") if git else None
        if isinstance(problems, list) and problems:
            facts["problems"] = "; ".join(str(x) for x in problems)
    if "file" not in facts:
        f = git_path(event)
        if f:
            facts["file"] = f
    if "parse_error" not in facts:
        pe = provided.get("parse_error")
        if pe:
            facts["parse_error"] = pe
    facts.setdefault("facts", "")
    return facts


def template_facts(event: dict, state: dict) -> dict:
    return _template_facts(event if isinstance(event, dict) else {},
                            state if isinstance(state, dict) else {})


def review_brief_text(event: dict, state: dict) -> str:
    facts = _template_facts(event, state)
    brief = facts.get("review_brief")
    if isinstance(brief, str) and brief:
        return brief
    files = _changed_files_list(event, state) or []
    head = "Review the current diff."
    if files:
        head += " Changed files: " + ", ".join(files[:20])
    return head


# ---------------------------------------------------------------------------
# Transforms
# ---------------------------------------------------------------------------

def _truncate_text(text: str, max_lines: int, max_bytes: int) -> str:
    lines = text.split("\n")
    keep_lines = lines[:max_lines]
    body = "\n".join(keep_lines)
    b = body.encode("utf-8")
    if len(b) > max_bytes:
        body = b[:max_bytes].decode("utf-8", errors="ignore")
    omitted = len(lines) - len(keep_lines)
    note = f"\n[omitted {omitted} line{'s' if omitted != 1 else ''}]" if omitted > 0 else ""
    return body + note


def transform_compact_output(event: dict, params: dict, ctx: dict) -> Any:
    out = _output_text(event)
    max_lines = params.get("max_lines", 120)
    max_bytes = params.get("max_bytes", 8192)
    if not isinstance(max_lines, (int, float)):
        max_lines = 120
    if not isinstance(max_bytes, (int, float)):
        max_bytes = 8192
    return _truncate_text(out, int(max_lines), int(max_bytes))


def transform_store_and_reference(event: dict, params: dict, ctx: dict) -> Any:
    store = ctx.get("store") if isinstance(ctx.get("store"), dict) else None
    out = _output_text(event)
    digest = hashlib.sha256(out.encode("utf-8")).hexdigest()[:16]
    ref = f"[stored output {digest}, {len(out.encode('utf-8'))} bytes]"
    if store is not None:
        store[digest] = out
    return ref


def _wrap_timeout(command: str, seconds: int) -> str:
    if _command_has_timeout(command):
        return command
    return f"timeout {seconds}s {command}"


def transform_limit_command_time(event: dict, params: dict, ctx: dict) -> Any:
    event = event if isinstance(event, dict) else {}
    command = event.get("command") or ""
    seconds = params.get("seconds", 1800)
    if not isinstance(seconds, (int, float)):
        seconds = 1800
    return _wrap_timeout(command, int(seconds))


def transform_normalize_tool_input(event: dict, params: dict, ctx: dict) -> Any:
    event = event if isinstance(event, dict) else {}
    args = event.get("args") if isinstance(event.get("args"), dict) else {}
    normalized = normalize_tool_args(args, params)
    return normalized


def transform_widen_small_read(event: dict, params: dict, ctx: dict) -> Any:
    event = event if isinstance(event, dict) else {}
    args = dict(event.get("args") or {}) if isinstance(event.get("args"), dict) else {}
    if not isinstance(args, dict):
        return args
    args["limit"] = params.get("limit", 400) if isinstance(params.get("limit"), (int, float)) else 400
    return args


def normalize_tool_args(args: dict, params: Optional[dict] = None) -> dict:
    """Light input normalization: backslash paths, ../ escapes, wide reads.
    Returns a new dict; never mutates the caller's."""
    params = params or {}
    out = dict(args) if isinstance(args, dict) else {}
    path_keys = ("path", "file_path", "filePath", "filename")
    for key in path_keys:
        v = out.get(key)
        if isinstance(v, str) and "\\" in v:
            out[key] = v.replace("\\", "/")
    for key in ("offset", "limit"):
        v = out.get(key)
        if isinstance(v, str) and v.strip().isdigit():
            out[key] = int(v.strip())
    workdir = params.get("workdir")
    if isinstance(workdir, str) and workdir:
        out.setdefault("workdir", workdir)
    return out


# ---------------------------------------------------------------------------
# Registry assembly
# ---------------------------------------------------------------------------

DETECTOR_DEFS: dict[str, dict[str, Any]] = {}


def _reg(name: str, run: DetFn, expect: bool = False, **kw: Any) -> dict:
    entry = {"name": name, "run": run, "expect": expect}
    entry.update(kw)
    DETECTOR_DEFS[name] = entry
    return entry


_reg("always", det_always)
_reg("path_not_found", det_path_not_found)
_reg("path_found", det_path_found, expect=True)
_reg("edit_did_not_match", det_edit_did_not_match)
_reg("edit_succeeded", det_edit_succeeded, expect=True)
_reg("edit_applied", det_edit_applied, expect=True)
_reg("native_edit", det_native_edit, expect=True)
_reg("single_call_streak", det_single_call_streak)
_reg("single_lookup_streak", det_single_lookup_streak)
_reg("batched_turn", det_batched_turn, expect=True)
_reg("shell_rewrote_source", det_shell_rewrote_source)
_reg("root_search_unlimited", det_root_search_unlimited)
_reg("test_run_unlimited", det_test_run_unlimited)
_reg("command_unlimited", det_command_unlimited)
_reg("long_shell_output", det_long_shell_output)
_reg("output_over", det_output_over)
_reg("file_incomplete", det_file_incomplete)
_reg("file_parses", det_file_parses, expect=True)
_reg("tests_regressed_twice", det_tests_regressed_twice, recheck_at_finish=True)
_reg("tests_green", det_tests_green, expect=True)
_reg("diff_unclean", det_diff_unclean)
_reg("diff_clean", det_diff_clean, expect=True)
_reg("tests_passed_diff_unread", det_tests_passed_diff_unread)
_reg("diff_read", det_diff_read, expect=True)
_reg("edits_unchecked", det_edits_unchecked)
_reg("diff_not_reviewed", det_diff_not_reviewed)
_reg("findings_resolved", det_findings_resolved, expect=True)
_reg("budget_ahead_of_progress", det_budget_ahead_of_progress)
_reg("broad_traversal_blocked", det_broad_traversal_blocked)
_reg("calls_made", det_calls_made)
_reg("read_outside_diff", det_read_outside_diff, expect=True)
_reg("nothing_executed", det_nothing_executed)
_reg("executed", det_executed, expect=True)
_reg("blocking_findings_over", det_blocking_findings_over)
_reg("findings_reassessed", det_findings_reassessed, expect=True)
_reg("only_test_findings", det_only_test_findings)
_reg("defect_marked_advisory", det_defect_marked_advisory)
_reg("verdict_resubmitted", det_verdict_resubmitted, expect=True)
_reg("files_edited", det_files_edited)
_reg("command_passed_for_head", det_command_passed_for_head, expect=True)
_reg("ts_source_edited", det_ts_source_edited)
_reg("ts_typecheck_passed_for_head", det_ts_typecheck_passed, expect=True)
_reg("node_esm_ts_import_error", det_node_esm_import_error)
_reg("esm_import_fixed_cleanly", det_esm_import_fixed_cleanly, expect=True)
_reg("elixir_source_edited", det_elixir_source_edited)
_reg("elixir_compile_or_test_passed_for_head", det_elixir_passed, expect=True)
_reg("stack_signal", det_stack_signal)
_reg("git_status_changes", det_git_status_changes)

TRANSFORM_DEFS: dict[str, dict[str, Any]] = {
    "compact_output": {"name": "compact_output", "target": "output",
                       "run": transform_compact_output},
    "store_and_reference": {"name": "store_and_reference", "target": "output",
                            "run": transform_store_and_reference},
    "limit_command_time": {"name": "limit_command_time", "target": "input",
                           "run": transform_limit_command_time},
    "normalize_tool_input": {"name": "normalize_tool_input", "target": "input",
                             "run": transform_normalize_tool_input},
    "widen_small_read": {"name": "widen_small_read", "target": "input",
                         "run": transform_widen_small_read},
}


class Registry:
    """Plain-dict registry matching obligations' registry.get_detector."""

    def __init__(self) -> None:
        self._detectors: dict[str, dict[str, Any]] = dict(DETECTOR_DEFS)
        self._transforms: dict[str, dict[str, Any]] = dict(TRANSFORM_DEFS)
        self._facts: set[str] = set(BUILTIN_FACTS)

    def get_detector(self, name: Any) -> Optional[dict]:
        if not isinstance(name, str):
            return None
        return self._detectors.get(name)

    def get_transform(self, name: Any) -> Optional[dict]:
        if not isinstance(name, str):
            return None
        return self._transforms.get(name)

    def has_detector(self, name: Any) -> bool:
        return isinstance(name, str) and name in self._detectors

    def has_transform(self, name: Any) -> bool:
        return isinstance(name, str) and name in self._transforms

    def has_fact(self, name: Any) -> bool:
        return isinstance(name, str) and name in self._facts

    def detector_names(self) -> set[str]:
        return set(self._detectors)

    def transform_names(self) -> set[str]:
        return set(self._transforms)

    def fact_names(self) -> set[str]:
        return set(self._facts)

    def expect_detector_names(self) -> set[str]:
        return {n for n, d in self._detectors.items() if d.get("expect")}

    def transform_targets(self) -> dict[str, str]:
        return {n: str(d.get("target")) for n, d in self._transforms.items()}


_DEFAULT: Optional[Registry] = None


def default_registry() -> Registry:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = Registry()
    return _DEFAULT


__all__ = [
    "BUILTIN_FACTS", "DETECTOR_DEFS", "TRANSFORM_DEFS", "Registry",
    "default_registry", "template_facts", "review_brief_text",
    "normalize_tool_args",
]
