"""V2 core session state, cost/trace builders (port of upstream
src/core/state.mjs). Pure: no I/O, no clock reads."""

from __future__ import annotations

import copy
import hashlib
import re
from typing import Any, Optional

from .constants import INCOMPLETE_TRACE_REASON_SET
from .patterns import canonical_json
from .validators import normalize_model_id

_RE_VALID_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_INTERRUPTING = frozenset({"cancelled", "timeout", "missing_observations"})
MAX_RECENT_EVENTS = 200
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
EDIT_TOOLS_V2 = frozenset({"edit", "write", "patch", "write_file"})


def bounded_id(prefix: str, *parts: Any) -> str:
    raw = "-".join([str(prefix)] + [str(p) for p in parts])
    if len(raw) <= 128 and _RE_VALID_ID.match(raw):
        return raw
    digest = hashlib.sha256(canonical_json([prefix, *parts]).encode("utf-8")).hexdigest()
    cand = f"{prefix}-{digest}"
    return cand[:128]


def estimate_tokens(byte_count: Any) -> int:
    if not isinstance(byte_count, (int, float)) or isinstance(byte_count, bool):
        return 0
    if byte_count <= 0:
        return 0
    import math
    return math.ceil(byte_count / 4)


def create_session_state(session_id: str) -> dict[str, Any]:
    return {
        "sessionId": session_id,
        "model": "unknown-model",
        "normalizedModel": "unknown-model",
        "modeOverride": None,
        "taskId": None,
        "parentSessionId": None,
        "reviewDepth": 0,
        "lastTurn": None,
        "lastSeq": None,
        "phase": None,
        "totalCalls": 0,
        "lastToolResultTurn": None,
        "singleCallStreak": 0,
        "turnCallIds": {},
        "openToolCalls": set(),
        "editedPaths": set(),
        "hasUncommittedChanges": False,
        "lastDiffSha256": None,
        "lastHeadSha": None,
        "lastChangedFiles": None,
        "lastReviewDiffSha256": None,
        "pendingReview": None,
        "chargedReviews": set(),
        "latestActiveIds": [],
        "latestObserverIds": [],
        "recentEvents": [],
        "testHistory": {"checks": {}, "latestEvent": None},
        "startBudgetUsed": {"bytes": 0, "tokens": 0, "messages": 0, "consumers": []},
        "turnBudgets": {},
        "ruleState": {},
        "retryCounts": {
            "toolRefusals": 0, "finishRefusals": 0, "reviewPasses": 0,
            "unresolvedStateRefusals": {},
        },
        "cost": {
            "tokens": None, "hasElapsed": False, "hasSpend": False,
            "missingSpend": False, "elapsedMs": 0, "spendUsd": 0,
            "reviewSessions": 0, "retryCount": 0,
        },
        "deferredTriggers": set(),
        "deferredObserverTriggers": set(),
        "obligations": {},
        "supersededRevisions": {},
        "observerObligations": {},
        "observerSupersededRevisions": {},
        "observerRuleState": {},
    }


def get_or_create_turn_budget(session: dict, turn: Any) -> dict:
    tb = session["turnBudgets"].get(turn)
    if tb is None:
        tb = {"messages": 0, "bytes": 0, "consumers": []}
        session["turnBudgets"][turn] = tb
    return tb


def get_or_create_rule_state(rule_state: dict, rule_id: str) -> dict:
    rs = rule_state.get(rule_id)
    if rs is None:
        rs = {"sessionCount": 0, "lastSelectedTurn": None, "lastDeliveredTurn": None}
        rule_state[rule_id] = rs
    return rs


def _accumulate_usage(cost: dict, usage: Any, add_elapsed_directly: bool) -> None:
    if not isinstance(usage, dict):
        return
    if any(f in usage for f in TOKEN_FIELDS):
        if cost["tokens"] is None:
            cost["tokens"] = {}
        for f in TOKEN_FIELDS:
            prev = cost["tokens"].get(f)
            cur = usage.get(f)
            cost["tokens"][f] = None if (prev is None and f in cost["tokens"] and cost["tokens"][f] is None) or cur is None else (prev or 0) + cur if isinstance(cur, (int, float)) else None
            if f not in cost["tokens"]:
                cost["tokens"][f] = cur if isinstance(cur, (int, float)) else None
    spend = usage.get("spend_usd")
    if isinstance(spend, (int, float)) and not isinstance(spend, bool):
        cost["hasSpend"] = True
        cost["spendUsd"] += spend
    elif spend is None and "spend_usd" in usage:
        cost["missingSpend"] = True
    elapsed = usage.get("elapsed_ms")
    if isinstance(elapsed, (int, float)):
        cost["hasElapsed"] = True
        if add_elapsed_directly:
            cost["elapsedMs"] += elapsed
        else:
            cost["elapsedMs"] = max(cost["elapsedMs"], elapsed)


def _freeze_snapshot(value: Any) -> Any:
    return copy.deepcopy(value)


def _collect_test_runs(event: Optional[dict]) -> list[dict]:
    if not event or not isinstance(event, dict):
        return []
    obs = event.get("observations") or {}
    runs = obs.get("test_runs") or []
    return [{"run": r} for r in runs if isinstance(r, dict)]


def _record_test_run(checks: dict, run: dict) -> None:
    cmd = run.get("command") or ""
    key = _test_check_key(cmd)
    entry = checks.get(key)
    if entry is None:
        entry = {"command": cmd, "target": run.get("target"),
                 "cases": {}, "runs": []}
        checks[key] = entry
    # legacy entries created before 'cases' existed: backfill
    entry.setdefault("cases", {})
    entry["target"] = run.get("target") or entry.get("target")
    for line in (run.get("failed_cases") or []):
        if isinstance(line, str):
            name = _test_case_name(line)
            rec = entry["cases"].setdefault(name, {"count": 0, "line": line})
            rec["count"] += 1
            rec["line"] = line
    for line in (run.get("passed_cases") or []):
        if isinstance(line, str):
            entry["cases"].pop(_test_case_name(line), None)
    entry["runs"].append(run)


def _test_case_name(line: str) -> str:
    name = " ".join((line or "").split()).strip()
    if "::" in name:
        return name.split("::")[-1]
    if " - " in name:
        return name.split(" - ")[-1].strip()
    return name[:120]


def _test_check_key(command: str) -> str:
    c = " ".join((command or "").split())
    c = c.lower()
    for prefix in ("cd ",):
        pass
    return c[:120]


def update_session_from_event(session: dict, event: dict, *, charge_reviews_and_retries: bool = True) -> None:
    seq = event.get("seq")
    if session["lastSeq"] is not None and isinstance(seq, (int, float)) and seq <= session["lastSeq"]:
        raise ValueError(f"Non-monotonic event seq for session {session['sessionId']!r}: got {seq} after {session['lastSeq']}")

    history = session["testHistory"]
    for item in _collect_test_runs(history.get("latestEvent")):
        _record_test_run(history["checks"], item["run"])

    if isinstance(seq, (int, float)):
        session["lastSeq"] = seq
    turn = event.get("turn")
    if isinstance(turn, (int, float)):
        session["lastTurn"] = turn
    if session["phase"] != event.get("phase"):
        session["phase"] = event.get("phase")
        session["totalCalls"] = 0
        session["singleCallStreak"] = 0
        session["lastToolResultTurn"] = None
        session["turnCallIds"] = {}

    model = event.get("model")
    if model:
        session["model"] = model
        session["normalizedModel"] = normalize_model_id(model) or model

    if event.get("type") == "start":
        start = event.get("start") or {}
        session["taskId"] = start.get("task_id")
        session["parentSessionId"] = start.get("parent_session_id")
        session["reviewDepth"] = start.get("review_depth", 0) or 0
        if start.get("mode"):
            session["modeOverride"] = start["mode"]

    if event.get("type") == "tool_call":
        ids = session["turnCallIds"].setdefault(turn, set())
        if event.get("call_id"):
            ids.add(event["call_id"])
            session["openToolCalls"].add(event["call_id"])

    if event.get("type") == "tool_result":
        session["totalCalls"] += 1
        ids = session["turnCallIds"].setdefault(turn, set())
        if event.get("call_id"):
            ids.add(event["call_id"])
            session["openToolCalls"].discard(event["call_id"])
        tcc = event.get("turn_call_count")
        effective = max(tcc if isinstance(tcc, (int, float)) else 1, len(ids) or 1)
        if session["lastToolResultTurn"] != turn:
            session["singleCallStreak"] = session["singleCallStreak"] + 1 if effective == 1 else 0
            session["lastToolResultTurn"] = turn
        elif effective >= 2:
            session["singleCallStreak"] = 0
        if event.get("tool") in EDIT_TOOLS_V2 and event.get("is_error") is False \
                and not event.get("cancelled") and not event.get("timed_out"):
            if event.get("path"):
                session["editedPaths"].add(event["path"])
            session["hasUncommittedChanges"] = True
            session["lastDiffSha256"] = None
            session["lastChangedFiles"] = None

    obs = event.get("observations") or {}
    git = obs.get("git") if isinstance(obs, dict) else None
    if isinstance(git, dict):
        if isinstance(git.get("dirty"), bool):
            session["hasUncommittedChanges"] = git["dirty"]
        if git.get("head_sha") and git["head_sha"] != session["lastHeadSha"]:
            if session["lastHeadSha"]:
                session["lastDiffSha256"] = None
                session["lastChangedFiles"] = None
            session["lastHeadSha"] = git["head_sha"]
        if git.get("diff_sha256") and session["lastDiffSha256"] != git["diff_sha256"]:
            session["lastChangedFiles"] = None
            session["lastDiffSha256"] = git["diff_sha256"]
        if git.get("changed_files"):
            session["lastChangedFiles"] = list(git["changed_files"])

    review = event.get("review_result")
    if isinstance(review, dict):
        if review.get("verdict") in ("pass", "needs-fix"):
            session["lastReviewDiffSha256"] = (
                (session.get("pendingReview") or {}).get("diffSha256")
                or (git or {}).get("review_sha256")
                or (git or {}).get("diff_sha256")
                or session["lastReviewDiffSha256"]
            )
        session["pendingReview"] = None

    elapsed = obs.get("elapsed_ms") if isinstance(obs, dict) else None
    if isinstance(elapsed, (int, float)):
        session["cost"]["hasElapsed"] = True
        session["cost"]["elapsedMs"] = max(session["cost"]["elapsedMs"], elapsed)

    if event.get("usage"):
        _accumulate_usage(session["cost"], event["usage"], False)

    if isinstance(review, dict) and review.get("usage") and charge_reviews_and_retries \
            and review.get("reviewer_session_id") not in session["chargedReviews"]:
        session["chargedReviews"].add(review.get("reviewer_session_id"))
        _accumulate_usage(session["cost"], review["usage"],
                          not isinstance(elapsed, (int, float)))

    snap_obs: dict[str, Any] = {}
    if git:
        snap_obs["git"] = copy.deepcopy(git)
    missing = obs.get("missing_observations") if isinstance(obs, dict) else None
    if missing:
        snap_obs["missing_observations"] = list(missing)
    clean = (not event.get("cancelled") and not event.get("timed_out")
             and not event.get("incomplete_reason") and not missing)
    if clean and isinstance(obs, dict):
        if obs.get("test_runs"):
            snap_obs["test_runs"] = copy.deepcopy(obs["test_runs"])
            if obs.get("facts"):
                snap_obs["facts"] = copy.deepcopy(obs["facts"])
        if obs.get("file_excerpts"):
            snap_obs["file_excerpts"] = [{"path": ex.get("path")} for ex in obs["file_excerpts"]
                                         if isinstance(ex, dict)]

    facts = obs.get("facts") if isinstance(obs, dict) else None
    real_path = None
    if isinstance(facts, dict):
        real_path = facts.get("real_path")
    review_verdict_only = None
    if isinstance(review, dict):
        review_verdict_only = {"verdict": review.get("verdict")}

    session["recentEvents"].append(_freeze_snapshot({
        "type": event.get("type"), "phase": event.get("phase"),
        "role": event.get("role"), "turn": event.get("turn"), "seq": event.get("seq"),
        "call_id": event.get("call_id"), "tool": event.get("tool"),
        "path": event.get("path"), "real_path": real_path,
        "command": event.get("command"),
        "turn_call_count": event.get("turn_call_count"),
        "cancelled": event.get("cancelled"), "timed_out": event.get("timed_out"),
        "is_error": event.get("is_error"), "exit_code": event.get("exit_code"),
        "finish_status": event.get("finish_status"),
        "finish_kind": event.get("finish_kind"),
        "verdict": event.get("verdict"),
        "review_result": review_verdict_only,
        "diff_sha256": (git or {}).get("diff_sha256") if isinstance(git, dict) else None,
        "observations": snap_obs,
    }))
    history["latestEvent"] = session["recentEvents"][-1]
    if len(session["recentEvents"]) > MAX_RECENT_EVENTS:
        session["recentEvents"].pop(0)


def is_superseded(revision: Any, origin: Optional[dict], superseded: Optional[dict]) -> bool:
    if not superseded or not isinstance(superseded, dict):
        return False
    if revision not in superseded:
        return False
    if origin and revision in (origin.get("diff_sha256"), origin.get("revision_sha256")):
        return False
    return True


def filter_stale_test_runs(event: dict, origin: Optional[dict], superseded: Optional[Any]) -> dict:
    obs = event.get("observations") or {}
    runs = obs.get("test_runs") if isinstance(obs, dict) else None
    if not superseded or not runs:
        return event
    def _sup_set(x: Any) -> bool:
        if isinstance(x, dict):
            return len(x) > 0
        if isinstance(x, (set, list, tuple)):
            return len(x) > 0
        return bool(x)
    if not _sup_set(superseded):
        return event
    fresh = [r for r in runs if not is_superseded(r.get("revision_sha256"), origin, superseded)]
    if len(fresh) == len(runs):
        return event
    new_event = dict(event)
    new_obs = dict(obs)
    new_obs["test_runs"] = fresh
    new_event["observations"] = new_obs
    return new_event


def create_detector_state_view(session: dict, event: dict, *,
                               obligations_map: Optional[dict] = None,
                               origin: Optional[dict] = None,
                               rule: Optional[dict] = None,
                               superseded: Optional[Any] = None,
                               **extra: Any) -> dict:
    if obligations_map is None:
        obligations_map = session["obligations"]
    open_obls = [o for o in obligations_map.values() if not o.get("cleared")]
    recent = list(session["recentEvents"])
    if origin is not None and isinstance(origin.get("seq"), (int, float)):
        recent = [filter_stale_test_runs(ev, origin, superseded)
                  for ev in recent if isinstance(ev.get("seq"), (int, float)) and ev["seq"] > origin["seq"]]
    ev_seq = event.get("seq")
    if isinstance(ev_seq, (int, float)):
        history = [ev for ev in recent if not (isinstance(ev.get("seq"), (int, float)) and ev["seq"] >= ev_seq)]
    else:
        history = list(recent)
    turn = event.get("turn")
    turn_ids = session["turnCallIds"].get(turn) if isinstance(session["turnCallIds"], dict) else None
    tcc = event.get("turn_call_count")
    turn_call_count = max(tcc if isinstance(tcc, (int, float)) else 0, len(turn_ids or ()))
    open_verification = False
    for o in open_obls:
        rr = o.get("resolvedRule") or {}
        r = rr.get("rule") or {}
        if r.get("if_ignored") and (r["if_ignored"].get("blocks_review") is not False) \
                and "verification" in (r.get("tags") or []):
            open_verification = True
            break
    view = {
        "sessionId": session["sessionId"],
        "phase": event.get("phase"),
        "role": event.get("role"),
        "turn": turn,
        "seq": ev_seq,
        "model": session["model"],
        "normalizedModel": session["normalizedModel"],
        "singleCallStreak": session["singleCallStreak"],
        "totalCalls": session["totalCalls"],
        "turnCallCount": turn_call_count,
        "editedPaths": sorted(session["editedPaths"]),
        "currentDiffSha256": session["lastDiffSha256"],
        "reviewedDiffSha256": session["lastReviewDiffSha256"],
        "lastDiffSha256": session["lastDiffSha256"],
        "lastReviewDiffSha256": session["lastReviewDiffSha256"],
        "reviewPasses": session["retryCounts"]["reviewPasses"],
        "reviewDepth": session["reviewDepth"],
        "openObligations": [o.get("ruleId") for o in open_obls],
        "openVerification": open_verification,
        "history": history,
        "recentEvents": recent,
        "testChecks": session["testHistory"]["checks"],
    }
    if origin is not None:
        view["origin"] = origin
    if rule is not None:
        view["rule"] = rule
    view.update(extra)
    return view


def build_trace_for_event(event: dict, extra_reasons: Optional[list] = None) -> dict:
    reasons: list[str] = []

    def add(r: Optional[str]) -> None:
        if r and r not in reasons:
            reasons.append(r)

    if event.get("cancelled") is True or event.get("finish_status") == "cancelled":
        add("cancelled")
    if event.get("timed_out") is True or event.get("finish_status") == "timeout":
        add("timeout")
    if event.get("truncated") is True:
        add("truncated_output")
    if event.get("redacted") is True:
        add("redacted")
    obs = event.get("observations") or {}
    if isinstance(obs, dict) and obs.get("missing_observations"):
        add("missing_observations")
    for r in (extra_reasons or []):
        add(r)
    if event.get("incomplete_reason") and not reasons:
        add("replay_gap")
    trace: dict[str, Any] = {"incomplete": False, "redacted": False, "replayable": True}
    if event.get("timestamp"):
        trace["timestamp"] = event["timestamp"]
    return merge_trace_incomplete_reasons(trace, reasons)


def merge_trace_incomplete_reasons(trace: dict, reasons: list) -> dict:
    merged = list(trace.get("incomplete_reasons") or [])
    for r in reasons:
        if r and r not in merged:
            merged.append(r)
    if merged:
        trace["incomplete"] = True
        trace["incomplete_reasons"] = merged
        if "redacted" in merged:
            trace["redacted"] = True
        if "missing_observations" in merged or trace.get("redacted"):
            trace["replayable"] = False
    return trace


def has_interrupting_reason(trace: Optional[dict]) -> bool:
    if not trace or not isinstance(trace.get("incomplete_reasons"), list):
        return False
    return any(r in _INTERRUPTING for r in trace["incomplete_reasons"])


def build_direct_cost(event: dict, injected_bytes: int) -> dict:
    direct: dict[str, Any] = {"injected_bytes": injected_bytes}
    obs = event.get("observations") or {}
    usage = event.get("usage") or {}
    if isinstance(obs, dict) and isinstance(obs.get("elapsed_ms"), (int, float)):
        direct["elapsed_ms"] = obs["elapsed_ms"]
    elif isinstance(usage, dict) and isinstance(usage.get("elapsed_ms"), (int, float)):
        direct["elapsed_ms"] = usage["elapsed_ms"]
    return direct


def build_total_cost_snapshot(session: dict) -> Optional[dict]:
    c = session["cost"]
    if not c["tokens"] and not c["hasElapsed"] and not c["hasSpend"] \
            and c["reviewSessions"] == 0 and c["retryCount"] == 0:
        return None
    total: dict[str, Any] = dict(c["tokens"] or {})
    tokens = c["tokens"] or {}
    inp = tokens.get("input_tokens")
    read = tokens.get("cache_read_tokens")
    write = tokens.get("cache_write_tokens")
    if all(isinstance(x, (int, float)) for x in (inp, read, write)):
        denom = inp + read + write
        total["cache_hit_share"] = round((read / denom) * 1e6) / 1e6 if denom > 0 else None
    else:
        total["cache_hit_share"] = None
    if c["hasElapsed"]:
        total["elapsed_ms"] = c["elapsedMs"]
    if c["hasSpend"] and not c["missingSpend"]:
        total["spend_usd"] = round(float(c["spendUsd"]), 8)
    total["review_sessions"] = c["reviewSessions"]
    total["retry_count"] = c["retryCount"]
    return total


def check_parent_task_budget(session: dict, parent_task_limits: Optional[dict]) -> Optional[str]:
    if not parent_task_limits or not isinstance(parent_task_limits, dict):
        return None
    max_spend = parent_task_limits.get("max_spend_usd")
    if isinstance(max_spend, (int, float)) and session["cost"]["spendUsd"] >= max_spend:
        return "cost_budget_exhausted"
    max_elapsed = parent_task_limits.get("max_elapsed_ms")
    if isinstance(max_elapsed, (int, float)) and session["cost"]["elapsedMs"] >= max_elapsed:
        return "time_budget_exhausted"
    return None
