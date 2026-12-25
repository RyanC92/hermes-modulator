"""Timing-study rules (port of upstream src/core/timing.mjs).
Only used when a timing study arm is configured; otherwise inert."""

from __future__ import annotations

import re
from typing import Any, Optional

from .conflicts import resolve_tool_result_candidates

STATIC_TEXT = {
    "edit-mismatch": "The edit target text did not match the file.",
    "missing-path": "That path does not exist.",
    "recover-truncated-write": "The file appears truncated or syntactically incomplete. Rewrite the complete file cleanly.",
    "green-checkpoint": "Checks that passed earlier in this session are now failing. Investigate the regression before continuing.",
    "diff-hygiene": "Clean up working-tree hygiene issues before finishing.",
}

_RE_PLACEHOLDER = re.compile(r"\{[^}]+\}")


def _fixed_text(rule: dict) -> Optional[str]:
    tell = (rule.get("do") or {}).get("tell")
    if not isinstance(tell, str):
        return None
    if _RE_PLACEHOLDER.search(tell):
        return STATIC_TEXT.get(rule.get("id"))
    return tell


def timing_exclusion(rule: dict) -> Optional[str]:
    when = rule.get("when") or {}
    if when.get("event") != "tool_result":
        return f"it runs on {when.get('event')}; the timing arms use only tool_result rules"
    if not (rule.get("do") or {}).get("tell"):
        return "it sends no message; the timing arms compare only do.tell messages"
    if _fixed_text(rule) is None:
        return "its message contains live values; the timing arms need a fixed text"
    return None


def timing_rules(resolved_rules: list, live: bool = False) -> list:
    selected = []
    for resolved in resolved_rules:
        rule = resolved.get("rule") or {}
        if timing_exclusion(rule):
            continue
        import copy
        variant = copy.deepcopy(rule)
        variant["do"] = {"tell": rule["do"]["tell"] if live else _fixed_text(rule)}
        variant.pop("if_ignored", None)
        entry = dict(resolved)
        entry["rule"] = variant
        selected.append(entry)
    return selected


def resolve_yoked_messages(*, session: dict, event: dict, observations: list,
                           queue: list, rules: dict, budgets: dict,
                           conflict_resolution: dict) -> list:
    state = session.setdefault("yoked", {"lastMatch": {}, "pending": list(queue),
                                         "turn": 0, "results": 0})
    for obs in observations:
        opp = obs.get("opportunity") or {}
        rid = opp.get("rule_id")
        if rid:
            state["lastMatch"][rid] = event.get("turn")
    if state.get("turn") != event.get("turn"):
        state["turn"] = event.get("turn")
        state["results"] = 0
    state["results"] = int(state.get("results") or 0) + 1
    tcc = event.get("turn_call_count")
    need = tcc if isinstance(tcc, (int, float)) else 1
    if state["results"] < need:
        return []

    outcomes: list = []
    remaining = []
    for item in state["pending"]:
        due = item.get("due_turn")
        last = state["lastMatch"].get(item.get("rule_id"))
        turn = event.get("turn")
        if (isinstance(due, (int, float)) and due > turn) or (
                isinstance(last, (int, float)) and isinstance(turn, (int, float))
                and last >= turn - 1):
            remaining.append(item)
            continue
        resolved_rule = rules.get(item.get("rule_id"))
        if resolved_rule is None or (resolved_rule.get("rule") or {}).get("do", {}).get("tell") != item.get("text"):
            raise ValueError("Yoked message does not match a fixed study rule")
        candidate = {
            "resolvedRule": resolved_rule, "action_type": "tell", "target": "output",
            "prompt_position": "turn_tail" if budgets["mid_session"].get("append_at_turn_tail") else "tool_result",
            "message": item.get("text"),
            "proposed_bytes": len((item.get("text") or "").encode("utf-8")),
        }
        res = resolve_tool_result_candidates(
            candidates=[candidate], session=session, event=event,
            budgets=budgets, conflict_resolution=conflict_resolution)
        outcomes.append(res[0])
        if res[0].get("status") != "selected":
            remaining.append(item)
    state["pending"] = remaining
    return outcomes
