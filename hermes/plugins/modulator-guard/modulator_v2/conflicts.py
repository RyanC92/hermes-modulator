"""Conflict resolution + budget enforcement (port of upstream
src/core/conflicts.mjs). Pure, deterministic."""

from __future__ import annotations

from typing import Any

from .constants import DEFAULT_CONFLICT_RESOLUTION, PACK_PRECEDENCE
from .obligations import compute_unresolved_state_hash
from .state import check_parent_task_budget, estimate_tokens, get_or_create_rule_state, get_or_create_turn_budget


def compare_candidates(a: dict, b: dict, conflict_resolution: dict) -> int:
    action_order = conflict_resolution.get("action_precedence") or DEFAULT_CONFLICT_RESOLUTION["action_precedence"]
    pack_order = conflict_resolution.get("pack_precedence") or list(PACK_PRECEDENCE)

    def _idx(order: list, v: Any) -> int:
        return order.index(v) if v in order else len(order)

    a_action = _idx(action_order, a.get("action_type"))
    b_action = _idx(action_order, b.get("action_type"))
    if a_action != b_action:
        return a_action - b_action
    a_layer = (a.get("resolvedRule") or {}).get("pack_layer")
    b_layer = (b.get("resolvedRule") or {}).get("pack_layer")
    a_pack = _idx(pack_order, a_layer)
    b_pack = _idx(pack_order, b_layer)
    if a_pack != b_pack:
        return a_pack - b_pack
    a_id = ((a.get("resolvedRule") or {}).get("rule") or {}).get("id", "")
    b_id = ((b.get("resolvedRule") or {}).get("rule") or {}).get("id", "")
    if a_id < b_id:
        return -1
    if a_id > b_id:
        return 1
    return 0


def _sorted(candidates: list, conflict_resolution: dict) -> list:
    from functools import cmp_to_key
    return sorted(candidates, key=cmp_to_key(
        lambda x, y: compare_candidates(x, y, conflict_resolution)))


def build_combined_refusal_message(candidates: list) -> str:
    if len(candidates) == 1:
        return candidates[0].get("message") or ""
    lines = [f"Cannot finish yet \u2014 resolve all {len(candidates)} outstanding items:"]
    for idx, c in enumerate(candidates, 1):
        rid = ((c.get("resolvedRule") or {}).get("rule") or {}).get("id", "?")
        lines.append(f"{idx}. [{rid}] {c.get('message') or ''}")
    return "\n".join(lines)


def _check_rule_limits(candidate: dict, session: dict, turn: Any,
                       default_cooldown: int, use_default: bool) -> Any:
    if candidate.get("facts_unavailable"):
        return "facts_unavailable"
    rule = (candidate.get("resolvedRule") or {}).get("rule") or {}
    rs = get_or_create_rule_state(session["ruleState"], rule.get("id", ""))
    lim = rule.get("limit") or {}
    per_session = lim.get("per_session")
    if isinstance(per_session, (int, float)) and rs["sessionCount"] >= per_session:
        return "session_limit"
    cooldown = lim.get("cooldown_turns")
    if not isinstance(cooldown, (int, float)):
        cooldown = default_cooldown if use_default else 0
    if cooldown and cooldown > 0 and rs.get("lastSelectedTurn") is not None \
            and isinstance(turn, (int, float)) and turn - rs["lastSelectedTurn"] < cooldown:
        return "cooldown"
    return None


def _mark_selected(session: dict, rule_id: str, turn: Any) -> None:
    rs = get_or_create_rule_state(session["ruleState"], rule_id)
    rs["sessionCount"] += 1
    rs["lastSelectedTurn"] = turn


def _turn_budget_check(cand: dict, session: dict, turn: Any, mid: dict) -> Any:
    """Returns suppression reason or None; mutates turn budget when selected
    is handled by caller (needs mark)."""
    tb = get_or_create_turn_budget(session, turn)
    if tb["messages"] + 1 > mid.get("max_messages_per_turn", 2):
        return ("turn_budget_exhausted", tb["consumers"][0] if tb["consumers"] else None)
    if tb["bytes"] + (cand.get("proposed_bytes") or 0) > mid.get("max_bytes_per_turn", 4096):
        return ("turn_budget_exhausted", tb["consumers"][0] if tb["consumers"] else None)
    return None


def resolve_start_candidates(*, candidates: list, session: dict, event: dict,
                             budgets: dict, conflict_resolution: dict) -> list:
    ordered = _sorted(candidates, conflict_resolution)
    start_budget = budgets["start"]
    used = session["startBudgetUsed"]
    results: list[dict] = []
    for cand in ordered:
        reason = _check_rule_limits(cand, session, event.get("turn"), 0, False)
        if reason:
            results.append({"candidate": cand, "status": "suppressed", "suppression_reason": reason})
            continue
        nbytes = cand.get("proposed_bytes") or 0
        tokens = estimate_tokens(nbytes)
        exceeds = (used["bytes"] + nbytes > start_budget.get("max_bytes", 8192)
                   or (isinstance(start_budget.get("max_tokens"), (int, float))
                       and used["tokens"] + tokens > start_budget["max_tokens"])
                   or (isinstance(start_budget.get("max_messages"), (int, float))
                       and used["messages"] + 1 > start_budget["max_messages"]))
        if exceeds:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "start_budget_exhausted",
                            "budget_slot_consumer_rule_id": used["consumers"][0] if used["consumers"] else None})
            continue
        used["bytes"] += nbytes
        used["tokens"] += tokens
        used["messages"] += 1
        used["consumers"].append(cand["resolvedRule"]["rule"]["id"])
        _mark_selected(session, cand["resolvedRule"]["rule"]["id"], event.get("turn"))
        results.append({"candidate": cand, "status": "selected", "suppression_reason": None})
    return results


def resolve_tool_call_candidates(*, candidates: list, session: dict, event: dict,
                                 budgets: dict, conflict_resolution: dict) -> list:
    ordered = _sorted(candidates, conflict_resolution)
    results: list[dict] = []
    refuses = [c for c in ordered if c.get("action_type") == "refuse"]
    changes = [c for c in ordered if c.get("action_type") == "change"]
    tells = [c for c in ordered if c.get("action_type") == "tell"]
    retries = budgets["retries"]

    winning = None
    for cand in refuses:
        if winning is not None:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "conflict_refusal_precedence",
                            "superseded_by_rule_id": winning["resolvedRule"]["rule"]["id"]})
            continue
        reason = _check_rule_limits(cand, session, event.get("turn"), 0, False)
        if reason:
            results.append({"candidate": cand, "status": "suppressed", "suppression_reason": reason})
            continue
        if session["retryCounts"]["toolRefusals"] >= retries.get("max_tool_refusals_per_session", 5):
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "retry_limit_exhausted"})
            continue
        winning = cand
        session["retryCounts"]["toolRefusals"] += 1
        session["cost"]["retryCount"] += 1
        _mark_selected(session, cand["resolvedRule"]["rule"]["id"], event.get("turn"))
        results.append({"candidate": cand, "status": "selected", "suppression_reason": None})

    if winning is not None:
        winner_id = winning["resolvedRule"]["rule"]["id"]
        for cand in changes + tells:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "conflict_refusal_precedence",
                            "superseded_by_rule_id": winner_id})
        return results

    winning_change = None
    for cand in changes:
        if winning_change is not None:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "conflict_single_change_per_target",
                            "superseded_by_rule_id": winning_change["resolvedRule"]["rule"]["id"]})
            continue
        reason = _check_rule_limits(cand, session, event.get("turn"), 0, False)
        if reason:
            results.append({"candidate": cand, "status": "suppressed", "suppression_reason": reason})
            continue
        winning_change = cand
        _mark_selected(session, cand["resolvedRule"]["rule"]["id"], event.get("turn"))
        results.append({"candidate": cand, "status": "selected", "suppression_reason": None})

    mid = budgets["mid_session"]
    for cand in tells:
        reason = _check_rule_limits(cand, session, event.get("turn"),
                                     mid.get("default_cooldown_turns", 5), True)
        if reason:
            results.append({"candidate": cand, "status": "suppressed", "suppression_reason": reason})
            continue
        over = _turn_budget_check(cand, session, event.get("turn"), mid)
        if over:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": over[0],
                            "budget_slot_consumer_rule_id": over[1]})
            continue
        tb = get_or_create_turn_budget(session, event.get("turn"))
        tb["messages"] += 1
        tb["bytes"] += cand.get("proposed_bytes") or 0
        tb["consumers"].append(cand["resolvedRule"]["rule"]["id"])
        _mark_selected(session, cand["resolvedRule"]["rule"]["id"], event.get("turn"))
        results.append({"candidate": cand, "status": "selected", "suppression_reason": None})
    return results


def resolve_tool_result_candidates(*, candidates: list, session: dict, event: dict,
                                   budgets: dict, conflict_resolution: dict) -> list:
    ordered = _sorted(candidates, conflict_resolution)
    results: list[dict] = []
    changes = [c for c in ordered if c.get("action_type") == "change"]
    tells = [c for c in ordered if c.get("action_type") == "tell"]

    winning_change = None
    for cand in changes:
        if winning_change is not None:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "conflict_single_change_per_target",
                            "superseded_by_rule_id": winning_change["resolvedRule"]["rule"]["id"]})
            continue
        reason = _check_rule_limits(cand, session, event.get("turn"), 0, False)
        if reason:
            results.append({"candidate": cand, "status": "suppressed", "suppression_reason": reason})
            continue
        winning_change = cand
        _mark_selected(session, cand["resolvedRule"]["rule"]["id"], event.get("turn"))
        results.append({"candidate": cand, "status": "selected", "suppression_reason": None})

    mid = budgets["mid_session"]
    for cand in tells:
        reason = _check_rule_limits(cand, session, event.get("turn"),
                                     mid.get("default_cooldown_turns", 5), True)
        if reason:
            results.append({"candidate": cand, "status": "suppressed", "suppression_reason": reason})
            continue
        over = _turn_budget_check(cand, session, event.get("turn"), mid)
        if over:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": over[0],
                            "budget_slot_consumer_rule_id": over[1]})
            continue
        tb = get_or_create_turn_budget(session, event.get("turn"))
        tb["messages"] += 1
        tb["bytes"] += cand.get("proposed_bytes") or 0
        tb["consumers"].append(cand["resolvedRule"]["rule"]["id"])
        _mark_selected(session, cand["resolvedRule"]["rule"]["id"], event.get("turn"))
        results.append({"candidate": cand, "status": "selected", "suppression_reason": None})
    return results


def resolve_finish_candidates(*, refuse_candidates: list, review_candidates: list,
                              unresolved_obligations: list, session: dict, event: dict,
                              budgets: dict, conflict_resolution: dict) -> dict:
    ordered_refuses = _sorted(refuse_candidates, conflict_resolution)
    ordered_reviews = _sorted(review_candidates, conflict_resolution)
    results: list[dict] = []
    remaining_gaps: list[dict] = []

    parent_exhausted = check_parent_task_budget(session, budgets.get("parent_task_limits"))
    retries = budgets["retries"]

    eligible: list[dict] = []
    for cand in ordered_refuses:
        if not cand.get("obligation"):
            reason = _check_rule_limits(cand, session, event.get("turn"), 0, False)
            if reason:
                results.append({"candidate": cand, "status": "suppressed", "suppression_reason": reason})
                continue
        eligible.append(cand)

    finish_selected = False
    primary_id = None

    if eligible:
        state_hash = compute_unresolved_state_hash(
            unresolved_obligations=unresolved_obligations,
            finish_refusal_candidates=eligible, event=event, session=session)
        prior = int((session["retryCounts"]["unresolvedStateRefusals"] or {}).get(state_hash, 0))

        block_reason = parent_exhausted
        if not block_reason:
            if session["retryCounts"]["finishRefusals"] >= retries.get("max_finish_refusals_per_session", 3):
                block_reason = "retry_limit_exhausted"
            elif prior >= retries.get("max_refusals_per_unresolved_state", 1):
                block_reason = "retry_limit_exhausted"

        if block_reason:
            for cand in eligible:
                results.append({"candidate": cand, "status": "suppressed",
                                "suppression_reason": block_reason})
                remaining_gaps.append({
                    "rule_id": cand["resolvedRule"]["rule"]["id"],
                    "obligation_id": (cand.get("obligation") or {}).get("obligationId"),
                    "reason": block_reason,
                    "message": cand.get("message"),
                    "blocks_review": (((cand.get("resolvedRule") or {}).get("rule") or {}).get("if_ignored") or {}).get("blocks_review") is not False,
                })
        elif conflict_resolution.get("combine_finish_refusals") is not False:
            primary = eligible[0]
            secondary = eligible[1:]
            combined = build_combined_refusal_message(eligible)
            combined_bytes = len(combined.encode("utf-8"))
            all_ids = list(dict.fromkeys(c["resolvedRule"]["rule"]["id"] for c in eligible))
            finish_selected = True
            primary_id = primary["resolvedRule"]["rule"]["id"]
            session["retryCounts"]["finishRefusals"] += 1
            session["retryCounts"]["unresolvedStateRefusals"][state_hash] = prior + 1
            session["cost"]["retryCount"] += 1
            for c in eligible:
                if not c.get("obligation"):
                    _mark_selected(session, c["resolvedRule"]["rule"]["id"], event.get("turn"))
            merged = dict(primary)
            merged["message"] = combined
            merged["proposed_bytes"] = combined_bytes
            entry: dict[str, Any] = {"candidate": merged, "status": "selected", "suppression_reason": None}
            if len(all_ids) > 1:
                entry["combined_with_rule_ids"] = all_ids[1:]
                entry["combined_rule_ids"] = all_ids
            results.append(entry)
            for sec in secondary:
                results.append({"candidate": sec, "status": "suppressed",
                                "suppression_reason": "conflict_combined_finish_refusal",
                                "superseded_by_rule_id": primary_id})
        else:
            primary = eligible[0]
            finish_selected = True
            primary_id = primary["resolvedRule"]["rule"]["id"]
            session["retryCounts"]["finishRefusals"] += 1
            session["retryCounts"]["unresolvedStateRefusals"][state_hash] = prior + 1
            session["cost"]["retryCount"] += 1
            if not primary.get("obligation"):
                _mark_selected(session, primary_id, event.get("turn"))
            results.append({"candidate": primary, "status": "selected", "suppression_reason": None})
            for sec in eligible[1:]:
                results.append({"candidate": sec, "status": "suppressed",
                                "suppression_reason": "conflict_refusal_precedence",
                                "superseded_by_rule_id": primary_id})

    review_selected = False
    for cand in ordered_reviews:
        if finish_selected and conflict_resolution.get("finish_refusals_before_review") is not False:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "conflict_refusal_precedence",
                            "superseded_by_rule_id": primary_id})
            continue
        if any(g.get("blocks_review") for g in remaining_gaps) \
                and conflict_resolution.get("finish_refusals_before_review") is not False:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": parent_exhausted or "retry_limit_exhausted"})
            continue
        if parent_exhausted:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": parent_exhausted})
            continue
        if event.get("role") == "review" \
                or session.get("reviewDepth", 0) >= retries.get("max_review_depth", 1):
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "conflict_recursive_review"})
            continue
        if review_selected:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "conflict_recursive_review"})
            continue
        if session["retryCounts"]["reviewPasses"] >= retries.get("max_review_passes_per_session", 1):
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "retry_limit_exhausted"})
            continue
        reason = _check_rule_limits(cand, session, event.get("turn"), 0, False)
        if reason:
            results.append({"candidate": cand, "status": "suppressed", "suppression_reason": reason})
            continue
        facts = (event.get("observations") or {}).get("facts") or {}
        if isinstance(facts, dict) and facts.get("reviews_disabled") is True:
            results.append({"candidate": cand, "status": "suppressed",
                            "suppression_reason": "rule_disabled"})
            continue
        review_selected = True
        session["retryCounts"]["reviewPasses"] += 1
        session["cost"]["reviewSessions"] += 1
        _mark_selected(session, cand["resolvedRule"]["rule"]["id"], event.get("turn"))
        results.append({"candidate": cand, "status": "selected", "suppression_reason": None})

    return {"results": results, "remaining_gaps": remaining_gaps}
