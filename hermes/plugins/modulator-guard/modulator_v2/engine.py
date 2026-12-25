"""Core decision engine (port of upstream src/core/engine.mjs).

create_engine() builds an Engine with pure evaluate(event) semantics:
obligations first, then record emission, action proposal, delivery
reporting. No I/O, no clock reads (timestamps come from events). The
record sink is an optional callable record -> None; use
modulator_v2.packs.RecordStore for durable JSONL storage.

Hermes adaptation: the guard calls evaluate() synchronously per hook and
applies proposed actions itself (block / nudge / transform). The engine
itself stays host-agnostic and testable.
"""

from __future__ import annotations

import copy
from typing import Any, Callable, Optional

from .conflicts import (
    resolve_finish_candidates, resolve_start_candidates,
    resolve_tool_call_candidates, resolve_tool_result_candidates,
)
from .constants import (
    DEFAULT_BUDGETS, DEFAULT_CONFLICT_RESOLUTION, ENGINE_CONTRACT_VERSION,
    SCHEMA_VERSIONS,
)
from .obligations import (
    adopt_obligations, arm_or_reset_obligation, evaluate_obligations_for_event,
    finalize_obligations_on_finish, get_unresolved_finish_obligations,
    link_record_to_obligation, mark_obligation_delivery_failed,
    open_origins_of,
)
from .patterns import glob_match, interpolate_facts, command_match
from .registry import Registry, default_registry, review_brief_text
from .state import (
    bounded_id, build_direct_cost, build_total_cost_snapshot,
    build_trace_for_event, create_detector_state_view, create_session_state,
    get_or_create_rule_state, has_interrupting_reason,
    update_session_from_event,
)
from .timing import resolve_yoked_messages, timing_rules
from .validators import (
    matches_model_condition, validate_adapter_capabilities, validate_event,
    validate_record, validate_rule_pack,
)

ENGINE_VERSION = ENGINE_CONTRACT_VERSION
_VALID_MODES = frozenset({"active", "silent", "off", "replay"})
_ARMABLE = frozenset({"cooldown", "session_limit", "turn_budget_exhausted", "start_budget_exhausted"})


def _merge_budgets(cap_budgets: Optional[dict]) -> dict:
    cap = cap_budgets if isinstance(cap_budgets, dict) else {}
    return {
        "start": {**DEFAULT_BUDGETS["start"], **(cap.get("start") or {})},
        "mid_session": {**DEFAULT_BUDGETS["mid_session"], **(cap.get("mid_session") or {})},
        "retries": {**DEFAULT_BUDGETS["retries"], **(cap.get("retries") or {})},
        "parent_task_limits": {**DEFAULT_BUDGETS["parent_task_limits"], **(cap.get("parent_task_limits") or {})},
    }


def _merge_conflict(cap_conflict: Optional[dict]) -> dict:
    out = dict(DEFAULT_CONFLICT_RESOLUTION)
    if isinstance(cap_conflict, dict):
        out.update(cap_conflict)
    return out


def describe_action_for_rule(rule: dict, budgets: dict) -> dict:
    do = rule.get("do") or {}
    when_event = (rule.get("when") or {}).get("event")
    if "refuse" in do:
        return {"action_type": "refuse", "target": "call" if when_event == "tool_call" else "finish",
                "prompt_position": "refusal", "template": do["refuse"]}
    if "change" in do:
        ch = do["change"]
        transform = ch if isinstance(ch, str) else ch.get("transform")
        transform_params = None if isinstance(ch, str) else ch.get("params")
        return {"action_type": "change", "target": "input" if when_event == "tool_call" else "output",
                "prompt_position": "tool_result", "transform": transform,
                "transform_params": transform_params}
    if "review" in do:
        return {"action_type": "review", "target": "review",
                "prompt_position": "subsession", "template": do["review"]}
    if when_event == "start":
        position = "start_prefix"
    elif when_event == "tool_call":
        position = "tool_result"
    elif budgets["mid_session"].get("append_at_turn_tail"):
        position = "turn_tail"
    else:
        position = "tool_result"
    return {"action_type": "tell", "target": "start" if when_event == "start" else "output",
            "prompt_position": position, "template": do.get("tell")}


def evaluate_rule_trigger(resolved_rule: dict, event: dict, session: dict,
                          registry: Registry, obligations_map: Optional[dict] = None) -> dict:
    if obligations_map is None:
        obligations_map = session["obligations"]
    rule = resolved_rule["rule"]
    w = rule.get("when") or {}
    if w.get("event") != event.get("type"):
        return {"matched": False}
    if event.get("type") == "finish" and event.get("finish_status") != "attempt":
        return {"matched": False}
    if w.get("role"):
        roles = w["role"] if isinstance(w["role"], list) else [w["role"]]
        if event.get("role") not in roles:
            return {"matched": False}
    if w.get("model") and not matches_model_condition(w["model"], session.get("model")):
        return {"matched": False}
    if w.get("tool"):
        tools = w["tool"] if isinstance(w["tool"], list) else [w["tool"]]
        if event.get("tool") not in tools:
            return {"matched": False}
    if w.get("path"):
        pats = w["path"] if isinstance(w["path"], list) else [w["path"]]
        paths = [event.get("path")]
        obs = event.get("observations") or {}
        facts = obs.get("facts") if isinstance(obs, dict) else None
        if isinstance(facts, dict) and facts.get("real_path"):
            paths.append(facts["real_path"])
        paths = [p for p in paths if p]
        if not any(glob_match(pat, path) for pat in pats for path in paths):
            return {"matched": False}
    if w.get("command"):
        pats = w["command"] if isinstance(w["command"], list) else [w["command"]]
        cmd = event.get("command") or ""
        if not cmd or not any(command_match(p, cmd) for p in pats):
            return {"matched": False}
    if w.get("verdict") and event.get("verdict") != w["verdict"]:
        return {"matched": False}
    if w.get("finish_kind") and event.get("finish_kind") != w["finish_kind"]:
        return {"matched": False}
    if w.get("detector"):
        det = registry.get_detector(w["detector"])
        if det is None or not callable(det.get("run")):
            return {"matched": False}
        state_view = create_detector_state_view(
            session, event, obligations_map=obligations_map, rule=rule,
            open_origins=open_origins_of(rule, obligations_map))
        out = det["run"](event, state_view, w.get("params"))
        if event.get("type") == "tool_result" and rule.get("expect") \
                and (det.get("recheck_at_finish") or "finish" in (det.get("events") or ())):
            deferred = (session["deferredObserverTriggers"] if obligations_map is session["observerObligations"]
                        else session["deferredTriggers"])
            # Identity-keyed: resolved rules are dicts (unhashable); JS Sets
            # compare by reference, so key by id() and keep the object alive.
            if isinstance(out, dict) and out.get("unverifiable"):
                deferred[id(resolved_rule)] = resolved_rule
            elif det.get("recheck_at_finish") and rule.get("if_ignored"):
                deferred[id(resolved_rule)] = resolved_rule
            else:
                deferred.pop(id(resolved_rule), None)
        if isinstance(out, bool):
            return {"matched": out, "detector_facts": None}
        if isinstance(out, dict):
            return {
                "matched": out.get("matched") is True,
                "unknown": out.get("unknown") is True,
                "detector_facts": out.get("facts") if isinstance(out.get("facts"), dict) else None,
                "detector_origin": out.get("origin"),
                "additional_matches": out.get("additionalMatches") or out.get("additional_matches"),
            }
        return {"matched": False}
    return {"matched": True, "detector_facts": None}


def _triggers(rules: list, event: dict, session: dict, registry: Registry,
              obligations_map: dict):
    for resolved_rule in rules:
        trig = evaluate_rule_trigger(resolved_rule, event, session, registry, obligations_map)
        yield resolved_rule, trig
        if trig.get("matched") and trig.get("additional_matches"):
            for extra in trig["additional_matches"]:
                if isinstance(extra, dict):
                    yield resolved_rule, {
                        "matched": True,
                        "detector_origin": extra.get("origin"),
                        "detector_facts": extra.get("facts"),
                    }


def render_template_for_event(template: Any, event: dict, detector_facts: Optional[dict],
                              session: Optional[dict] = None) -> dict:
    if template is None:
        return {"text": None, "bytes": 0, "empty": False}
    merged: dict[str, Any] = {}
    obs = event.get("observations") or {}
    if isinstance(obs, dict) and isinstance(obs.get("facts"), dict):
        merged.update(obs["facts"])
    if detector_facts:
        merged.update(detector_facts)
    # Hermes-computed template facts (nearby/current/problems/file/...) live
    # on the event facts produced by the adapter; supplement from guard facts.
    from .registry import template_facts
    state_like = {"editedPaths": session.get("editedPaths") if session else set()}
    merged.update({k: v for k, v in template_facts(event, state_like).items() if v not in (None, "")})
    if "{review_brief}" in str(template):
        merged.setdefault("review_brief", review_brief_text(event, state_like))
    rendered = interpolate_facts(str(template), merged)
    empty = bool(rendered["missing_facts"]) and not rendered["text"].strip()
    return {"text": rendered["text"], "bytes": rendered["bytes"], "empty": empty,
            "merged_facts": merged}


def _normalize_silent_observers(*, silent_observer_rules, silent_observer_packs,
                                silent_rule_ids, active_rules, registry,
                                approved_team_digests, skip_unapproved):
    observer_rules: list[dict] = []
    silent_ids = set()
    for sid in (silent_rule_ids or []):
        if isinstance(sid, str) and sid.strip():
            silent_ids.add(sid.strip())
    remaining = []
    for resolved in active_rules:
        if resolved["rule"]["id"] in silent_ids:
            continue
        remaining.append(resolved)

    for idx, entry in enumerate(silent_observer_rules or []):
        is_wrapped = isinstance(entry, dict) and "rule" in entry
        rule = entry["rule"] if is_wrapped else entry
        metadata = entry if is_wrapped else {}
        pack = {
            "schema_version": SCHEMA_VERSIONS["RULE_PACK"],
            "pack_id": f"observer-{metadata.get('pack_id') or 'rules'}-{idx}",
            "layer": "team",
            "version": metadata.get("pack_version") or "2.0.0",
            "owner": "silent-observer",
            "rules": [rule],
        }
        from .patterns import compute_pack_digest
        kw: dict[str, Any] = {}
        if registry is not None:
            kw = {
                "known_detectors": registry.detector_names(),
                "known_transforms": registry.transform_names(),
                "known_facts": registry.fact_names(),
                "expect_detectors": registry.expect_detector_names(),
                "transform_targets": registry.transform_targets(),
            }
        res = validate_rule_pack(pack, **kw)
        if not res["ok"]:
            raise ValueError(f"Invalid silent observer rule: {'; '.join(res['errors'])}")
        if rule.get("enabled") is False:
            continue
        observer_rules.append({
            "rule": rule,
            "pack_id": pack["pack_id"],
            "pack_layer": "team",
            "pack_version": pack["version"],
            "pack_digest": compute_pack_digest(pack),
            "source_path": metadata.get("source_path"),
        })

    if silent_observer_packs:
        from .packs import resolve_packs
        res = resolve_packs(list(silent_observer_packs), registry=registry,
                            approved_team_digests=approved_team_digests,
                            strict_unapproved_error=not skip_unapproved)
        if not res["ok"]:
            raise ValueError(f"Invalid silent observer packs: {'; '.join(res['errors'])}")
        observer_rules.extend(res["active_rules"])

    seen: set[str] = set()
    for entry in observer_rules:
        rid = entry["rule"]["id"]
        if rid in seen:
            raise ValueError(f'Duplicate silent observer rule "{rid}"')
        seen.add(rid)
    return remaining, observer_rules


class Engine:
    def __init__(self, *, packs=None, disabled_rules=None, approved_team_digests=None,
                 skip_unapproved_team_packs=False, registry=None, capabilities=None,
                 mode=None, silent_observer_rules=None, silent_observer_packs=None,
                 silent_rule_ids=None, timing_study=None, record_sink=None,
                 extra_capabilities=None):
        if mode is not None and mode not in _VALID_MODES:
            raise ValueError(f'Invalid engine mode "{mode}": expected active, silent, off, or replay')
        self._registry = registry or default_registry()
        caps = dict(capabilities or {})
        if extra_capabilities:
            caps.update(extra_capabilities)
        # Hermes adapter capabilities: full v2 surface except isolated review
        # launches a real subagent only when explicitly enabled by the guard.
        from .constants import DEFAULT_CAPABILITIES
        merged_caps = {**DEFAULT_CAPABILITIES, **{k: v for k, v in caps.items()
                                                  if isinstance(v, bool)}}
        cap_check = validate_adapter_capabilities({"schema_version": SCHEMA_VERSIONS["ADAPTER_CAPABILITIES"],
                                                   **merged_caps})
        if not cap_check["ok"]:
            raise ValueError(f"Invalid adapter capabilities:\n- {'; '.join(cap_check['errors'])}")
        self._capabilities = merged_caps
        self._budgets = _merge_budgets(capabilities.get("budgets") if isinstance(capabilities, dict) else None)
        self._conflict = _merge_conflict(capabilities.get("conflict_resolution") if isinstance(capabilities, dict) else None)
        self._record_sink = record_sink
        self._sink_error: Optional[Exception] = None

        from .packs import resolve_packs
        activation = resolve_packs(list(packs or []), registry=self._registry,
                                   capabilities=self._capabilities,
                                   approved_team_digests=approved_team_digests or [],
                                   strict_unapproved_error=not skip_unapproved_team_packs,
                                   disabled_rules=disabled_rules or [])
        if not activation["ok"]:
            raise ValueError(f"Engine activation failed:\n- {'; '.join(activation['errors'])}")
        self._activation = activation

        rules = activation["active_rules"]
        if timing_study:
            rules = timing_rules(rules, (timing_study.get("arm") == "t2-live-facts"))
        self._timing_study = timing_study
        observe_only = (timing_study or {}).get("arm") in ("t0-none", "t1-upfront", "t4-yoked-reminder")
        self._yoked_rules = ({r["rule"]["id"]: r for r in rules}
                             if (timing_study or {}).get("arm") == "t4-yoked-reminder" else None)
        active_rules, observer_rules = _normalize_silent_observers(
            silent_observer_rules=silent_observer_rules,
            silent_observer_packs=silent_observer_packs,
            silent_rule_ids=( [r["rule"]["id"] for r in rules] if observe_only else silent_rule_ids),
            active_rules=rules, registry=self._registry,
            approved_team_digests=approved_team_digests or [],
            skip_unapproved=skip_unapproved_team_packs)
        self._active_rules = active_rules
        self._observer_rules = observer_rules

        self._mode = mode
        self._sessions: dict[str, dict] = {}
        self._records: dict[str, dict] = {}
        self._observer_records: dict[str, dict] = {}
        self._obligation_by_record: dict[str, dict] = {}
        self._record_counter = 0
        self._observer_counter = 0
        self.version = ENGINE_VERSION

    # -- sessions -----------------------------------------------------------
    def _session(self, session_id: str) -> dict:
        s = self._sessions.get(session_id)
        if s is None:
            s = create_session_state(session_id)
            self._sessions[session_id] = s
        return s

    def _effective_mode(self, session: dict) -> str:
        if self._mode is not None:
            return self._mode
        return session.get("modeOverride") or session.get("mode") or "active"

    def _should_arm(self, action_type: str, status: str, reason: Optional[str]) -> bool:
        if status == "selected":
            return True
        if action_type == "review":
            return False
        if reason == "facts_unavailable":
            return True
        return (self._conflict.get("message_cap_exempts_obligation_arming") is not False
                and reason in _ARMABLE)

    # -- records ------------------------------------------------------------
    def _save(self, target: dict, record: dict) -> None:
        if self._sink_error:
            raise self._sink_error
        try:
            if self._record_sink is not None:
                self._record_sink(copy.deepcopy(record))
        except Exception as exc:  # noqa: BLE001
            self._sink_error = exc
            raise
        target[record["record_id"]] = record
        if target is not self._records:
            self._records[record["record_id"]] = record

    def _build_record(self, *, record_id, session, event, record_mode, resolved_rule,
                      action_type, target, prompt_position, proposed_bytes,
                      decision_status, suppression_reason=None,
                      superseded_by_rule_id=None, budget_slot_consumer_rule_id=None,
                      combined_with_rule_ids=None, obligation_armed=False,
                      obligation_id=None, expected_within_turns=None,
                      deadline_turn=None, trace=None) -> dict:
        trace = trace if trace is not None else build_trace_for_event(event)
        interrupted = has_interrupting_reason(trace)
        initial = "none"
        if obligation_armed:
            reasons = trace.get("incomplete_reasons") or []
            initial = "unknown" if (interrupted and "missing_observations" in reasons) else "incomplete"
        response: dict[str, Any] = {"status": initial}
        if obligation_armed:
            response["expected_within_turns"] = expected_within_turns
            if deadline_turn is not None:
                response["deadline_turn"] = deadline_turn
            response["cleared_finish_gate"] = False
        decision = {"status": decision_status,
                    "suppression_reason": suppression_reason if decision_status == "suppressed" else None}
        if superseded_by_rule_id:
            decision["superseded_by_rule_id"] = superseded_by_rule_id
        if budget_slot_consumer_rule_id is not None and decision_status == "suppressed":
            decision["budget_slot_consumer_rule_id"] = budget_slot_consumer_rule_id
        if combined_with_rule_ids:
            decision["combined_with_rule_ids"] = list(combined_with_rule_ids)
        rec = {
            "schema_version": SCHEMA_VERSIONS["RECORD"],
            "record_id": record_id,
            "session_id": event.get("session_id"),
            "phase": event.get("phase"),
            "role": event.get("role"),
            "mode": record_mode,
            "opportunity": {
                "event_type": event.get("type"),
                "turn": event.get("turn"),
                "seq": event.get("seq"),
                "call_id": event.get("call_id"),
                "rule_id": resolved_rule["rule"]["id"],
                "pack_id": resolved_rule.get("pack_id"),
                "pack_layer": resolved_rule.get("pack_layer"),
                "pack_version": resolved_rule.get("pack_version"),
                "pack_digest": resolved_rule.get("pack_digest"),
                "engine_version": ENGINE_VERSION,
                "model": session.get("model") or event.get("model") or "unknown-model",
                **({"normalized_model": session.get("normalizedModel")} if session.get("normalizedModel") else {}),
                "action_type": action_type,
                "target": target,
                "obligation_armed": bool(obligation_armed),
                "obligation_id": obligation_id if obligation_armed else None,
            },
            "decision": decision,
            "delivery": {
                "status": "not_attempted" if decision_status == "suppressed" else "proposed",
                "injected_bytes": 0,
                "proposed_bytes": proposed_bytes or 0,
                "prompt_position": prompt_position,
            },
            "response": response,
            "cost": {
                "direct": build_direct_cost(event, 0),
                "total": build_total_cost_snapshot(session),
            },
            "trace": copy.deepcopy(trace),
        }
        check = validate_record(rec)
        if not check["ok"]:
            raise ValueError(f'Engine produced invalid record "{record_id}": {"; ".join(check["errors"])}')
        return rec

    def _is_child_interruption(self, session: dict, event: dict) -> bool:
        return (event.get("role") == "review"
                and event.get("finish_kind") == "review_verdict"
                and session["retryCounts"].get("reviewPasses", 0) > 0
                and event.get("finish_status") in ("timeout", "cancelled")
                and (event.get("review_result") or {}).get("verdict") == event.get("finish_status"))

    def _evaluate_observers(self, session: dict, event: dict) -> list[dict]:
        if not self._observer_rules:
            return []
        emitted: list[dict] = []
        save_obs = lambda rec: self._save(self._observer_records, rec)  # noqa: E731
        evaluate_obligations_for_event(
            session=session, obligations_map=session["observerObligations"],
            superseded_map=session["observerSupersededRevisions"], event=event,
            registry=self._registry, record_store=self._records,
            save_record=save_obs, mode="silent")
        if event.get("type") == "finish" and event.get("finish_status") != "attempt":
            if self._is_child_interruption(session, event):
                return emitted
            finalize_obligations_on_finish(
                session=session, obligations_map=session["observerObligations"],
                event=event, record_store=self._records, save_record=save_obs)
            return emitted

        pending = get_unresolved_finish_obligations(session["observerObligations"]) \
            if event.get("type") == "finish" else []
        ordinary_reply = (event.get("type") == "finish" and event.get("role") == "chat"
                          and event.get("finish_kind") in ("reply", None))
        eligible = [] if ordinary_reply else [
            r for r in self._observer_rules if not any(o.get("ruleId") == r["rule"]["id"] for o in pending)]
        for resolved_rule, trig in _triggers(eligible, event, session, self._registry,
                                             session["observerObligations"]):
            if not trig.get("matched"):
                continue
            rule = resolved_rule["rule"]
            info = describe_action_for_rule(rule, self._budgets)
            rendered = render_template_for_event(info.get("template"), event, trig.get("detector_facts"), session)
            rs = get_or_create_rule_state(session["observerRuleState"], rule["id"])
            suppression = None
            if info["action_type"] == "tell" and rendered["empty"]:
                suppression = "facts_unavailable"
            elif isinstance((rule.get("limit") or {}).get("per_session"), (int, float)) \
                    and rs["sessionCount"] >= rule["limit"]["per_session"]:
                suppression = "session_limit"
            else:
                default_cd = self._budgets["mid_session"].get("default_cooldown_turns", 5) \
                    if info["action_type"] == "tell" else 0
                cd = (rule.get("limit") or {}).get("cooldown_turns", default_cd)
                if cd and rs.get("lastSelectedTurn") is not None \
                        and isinstance(event.get("turn"), (int, float)) \
                        and event["turn"] - rs["lastSelectedTurn"] < cd:
                    suppression = "cooldown"
            decision_status = "suppressed" if suppression else "selected"
            if decision_status == "selected":
                rs["sessionCount"] += 1
                rs["lastSelectedTurn"] = event.get("turn")
            self._observer_counter += 1
            record_id = bounded_id("obs", event.get("session_id"), self._observer_counter)
            armed = None
            if rule.get("expect") and self._should_arm(info["action_type"], decision_status, suppression):
                armed = arm_or_reset_obligation(
                    session=session, obligations_map=session["observerObligations"],
                    superseded_map=session["observerSupersededRevisions"],
                    resolved_rule=resolved_rule, event=event,
                    detector_origin=trig.get("detector_origin"),
                    detector_facts=trig.get("detector_facts"), record_id=record_id,
                    record_store=self._records, save_record=save_obs, is_observer=True)
            rec = self._build_record(
                record_id=record_id, session=session, event=event, record_mode="silent",
                resolved_rule=resolved_rule, action_type=info["action_type"], target=info["target"],
                prompt_position=info["prompt_position"], proposed_bytes=rendered["bytes"],
                decision_status=decision_status, suppression_reason=suppression,
                obligation_armed=bool(armed), obligation_id=(armed or {}).get("obligationId"),
                expected_within_turns=(rule.get("expect") or {}).get("within_turns"),
                deadline_turn=(armed or {}).get("deadlineTurn"),
                trace=build_trace_for_event(event))
            save_obs(rec)
            emitted.append(copy.deepcopy(rec))

        for obl in pending:
            resolved_rule = obl["resolvedRule"]
            rendered = render_template_for_event(
                (resolved_rule["rule"].get("if_ignored") or {}).get("refuse"), event, obl.get("facts"), session)
            self._observer_counter += 1
            record_id = bounded_id("obs", event.get("session_id"), self._observer_counter)
            link_record_to_obligation(obl, record_id)
            rec = self._build_record(
                record_id=record_id, session=session, event=event, record_mode="silent",
                resolved_rule=resolved_rule, action_type="refuse", target="finish",
                prompt_position="refusal", proposed_bytes=rendered["bytes"],
                decision_status="selected", suppression_reason=None,
                obligation_armed=True, obligation_id=obl.get("obligationId"),
                expected_within_turns=obl.get("withinTurns"), deadline_turn=obl.get("deadlineTurn"),
                trace=build_trace_for_event(event))
            save_obs(rec)
            emitted.append(copy.deepcopy(rec))
        if emitted:
            session["latestObserverIds"] = [r["record_id"] for r in emitted]
        return emitted

    def _finalize_costs(self, session: dict) -> None:
        total = build_total_cost_snapshot(session)
        for rid in list(session.get("latestActiveIds") or []) + list(session.get("latestObserverIds") or []):
            record = self._records.get(rid)
            if record is None:
                continue
            nxt = copy.deepcopy(record)
            nxt.setdefault("cost", {})["total"] = total
            check = validate_record(nxt)
            if not check["ok"]:
                raise ValueError(f'Invalid final cost for "{rid}": {"; ".join(check["errors"])}')
            self._save(self._observer_records if rid in self._observer_records else self._records, nxt)
        session["latestActiveIds"] = []
        session["latestObserverIds"] = []

    # -- main entry ---------------------------------------------------------
    def evaluate(self, event: dict) -> dict:
        if not isinstance(event, dict):
            raise TypeError("evaluate expects an event object")
        ev_check = validate_event(event)
        if not ev_check["ok"]:
            raise ValueError(f"Invalid event:\n- {'; '.join(ev_check['errors'])}")
        session = self._session(event.get("session_id"))
        update_session_from_event(
            session, event,
            charge_reviews_and_retries=self._budgets["parent_task_limits"].get("charge_reviews_and_retries") is not False)
        current_mode = self._effective_mode(session)
        if current_mode == "off":
            return {"session_id": event.get("session_id"), "turn": event.get("turn"),
                    "seq": event.get("seq"), "mode": "off", "actions": [], "records": []}

        save_active = lambda rec: self._save(self._records, rec)  # noqa: E731
        evaluate_obligations_for_event(
            session=session, obligations_map=session["obligations"],
            superseded_map=session["supersededRevisions"], event=event,
            registry=self._registry, record_store=self._records,
            save_record=save_active, mode=current_mode)

        if event.get("type") == "finish" and event.get("finish_status") != "attempt":
            child = self._is_child_interruption(session, event)
            if not child:
                finalize_obligations_on_finish(
                    session=session, obligations_map=session["obligations"], event=event,
                    record_store=self._records, save_record=save_active)
            observer_emitted = self._evaluate_observers(session, event)
            if not child:
                self._finalize_costs(session)
            return {"session_id": event.get("session_id"), "turn": event.get("turn"),
                    "seq": event.get("seq"), "mode": current_mode,
                    "actions": [], "records": observer_emitted}

        is_ordinary_chat = (event.get("type") == "finish" and event.get("role") == "chat"
                            and event.get("finish_kind") in ("reply", None))
        if is_ordinary_chat and not get_unresolved_finish_obligations(session["obligations"]):
            observer_emitted = self._evaluate_observers(session, event)
            return {"session_id": event.get("session_id"), "turn": event.get("turn"),
                    "seq": event.get("seq"), "mode": current_mode,
                    "actions": [], "records": observer_emitted}

        matched: list[dict] = []
        review_undetermined = False
        if not is_ordinary_chat:
            for resolved_rule, trig in _triggers(self._active_rules, event, session,
                                                 self._registry, session["obligations"]):
                if not trig.get("matched"):
                    if trig.get("unknown") and "review" in (resolved_rule["rule"].get("do") or {}):
                        git_obs = (event.get("observations") or {}).get("git") or {}
                        review_undetermined = review_undetermined or bool(session.get("hasUncommittedChanges")) \
                            or git_obs.get("unreviewable_commits") is True
                    continue
                info = describe_action_for_rule(resolved_rule["rule"], self._budgets)
                rendered = render_template_for_event(info.get("template"), event,
                                                     trig.get("detector_facts"), session)
                matched.append({
                    "resolvedRule": resolved_rule,
                    "facts_unavailable": info["action_type"] == "tell" and rendered["empty"],
                    "action_type": info["action_type"],
                    "target": info["target"],
                    "prompt_position": info["prompt_position"],
                    "message": rendered["text"],
                    "proposed_bytes": rendered["bytes"],
                    "transform": info.get("transform"),
                    "transform_params": info.get("transform_params"),
                    "obligation": None,
                    "detectorOrigin": trig.get("detector_origin"),
                    "detectorFacts": trig.get("detector_facts"),
                })

        resolved_outcomes: list[dict] = []
        remaining_gaps: list[dict] = []
        observer_emitted: Optional[list[dict]] = None
        etype = event.get("type")
        if etype == "start":
            resolved_outcomes = resolve_start_candidates(
                candidates=matched, session=session, event=event,
                budgets=self._budgets, conflict_resolution=self._conflict)
        elif etype == "tool_call":
            resolved_outcomes = resolve_tool_call_candidates(
                candidates=matched, session=session, event=event,
                budgets=self._budgets, conflict_resolution=self._conflict)
        elif etype == "tool_result" and self._yoked_rules is not None:
            observer_emitted = self._evaluate_observers(session, event)
            resolved_outcomes = resolve_yoked_messages(
                session=session, event=event, observations=observer_emitted,
                queue=(self._timing_study or {}).get("queue") or [],
                rules=self._yoked_rules, budgets=self._budgets,
                conflict_resolution=self._conflict)
        elif etype == "tool_result":
            resolved_outcomes = resolve_tool_result_candidates(
                candidates=matched, session=session, event=event,
                budgets=self._budgets, conflict_resolution=self._conflict)
        elif etype == "finish":
            unresolved = get_unresolved_finish_obligations(session["obligations"])
            unresolved_ids = {o.get("ruleId") for o in unresolved}
            obl_candidates = []
            for obl in unresolved:
                rendered = render_template_for_event(
                    (obl["resolvedRule"]["rule"].get("if_ignored") or {}).get("refuse"),
                    event, obl.get("facts"), session)
                obl_candidates.append({
                    "resolvedRule": obl["resolvedRule"], "action_type": "refuse",
                    "target": "finish", "prompt_position": "refusal",
                    "message": rendered["text"], "proposed_bytes": rendered["bytes"],
                    "obligation": obl,
                })
            direct_refuses = [c for c in matched if c["action_type"] == "refuse"
                              and c["resolvedRule"]["rule"]["id"] not in unresolved_ids]
            review_candidates = [c for c in matched if c["action_type"] == "review"]
            finish_res = resolve_finish_candidates(
                refuse_candidates=obl_candidates + direct_refuses,
                review_candidates=review_candidates,
                unresolved_obligations=unresolved, session=session, event=event,
                budgets=self._budgets, conflict_resolution=self._conflict)
            resolved_outcomes = finish_res["results"]
            remaining_gaps = finish_res.get("remaining_gaps") or []

        proposed_actions: list[dict] = []
        emitted_records: list[dict] = []
        trace_base = build_trace_for_event(event)
        for item in resolved_outcomes:
            cand = item["candidate"]
            rule = cand["resolvedRule"]["rule"]
            self._record_counter += 1
            record_id = bounded_id("rec", event.get("session_id"), self._record_counter)
            if cand["action_type"] == "review" and item["status"] == "selected":
                git_obs = (event.get("observations") or {}).get("git") or {}
                session["pendingReview"] = {
                    "recordId": record_id,
                    "diffSha256": git_obs.get("review_sha256") or session.get("lastDiffSha256"),
                }
            if (current_mode == "active" and event.get("type") == "tool_call"
                    and cand["action_type"] == "refuse" and item["status"] == "selected"
                    and event.get("call_id")):
                (session.get("openToolCalls") or set()).discard(event["call_id"])

            obligation = cand.get("obligation")
            if obligation:
                link_record_to_obligation(obligation, record_id)
            elif rule.get("expect") and self._should_arm(cand["action_type"], item["status"],
                                                        item.get("suppression_reason")):
                obligation = arm_or_reset_obligation(
                    session=session, obligations_map=session["obligations"],
                    superseded_map=session["supersededRevisions"],
                    resolved_rule=cand["resolvedRule"], event=event,
                    detector_origin=cand.get("detectorOrigin"),
                    detector_facts=cand.get("detectorFacts"), record_id=record_id,
                    record_store=self._records, save_record=save_active, is_observer=False)
            if obligation:
                self._obligation_by_record[record_id] = {
                    "sessionId": event.get("session_id"),
                    "obligationId": obligation.get("obligationId"),
                    "actionType": cand["action_type"],
                }
            rec = self._build_record(
                record_id=record_id, session=session, event=event, record_mode=current_mode,
                resolved_rule=cand["resolvedRule"], action_type=cand["action_type"],
                target=cand["target"], prompt_position=cand["prompt_position"],
                proposed_bytes=cand.get("proposed_bytes"),
                decision_status=item["status"],
                suppression_reason=item.get("suppression_reason"),
                superseded_by_rule_id=item.get("superseded_by_rule_id"),
                budget_slot_consumer_rule_id=item.get("budget_slot_consumer_rule_id"),
                combined_with_rule_ids=item.get("combined_with_rule_ids"),
                obligation_armed=bool(obligation),
                obligation_id=(obligation or {}).get("obligationId"),
                expected_within_turns=(obligation or {}).get("withinTurns") or (rule.get("expect") or {}).get("within_turns"),
                deadline_turn=(obligation or {}).get("deadlineTurn"),
                trace=copy.deepcopy(trace_base))
            save_active(rec)
            emitted_records.append(copy.deepcopy(rec))
            if item["status"] == "selected":
                action = {
                    "record_id": record_id,
                    "rule_id": rule["id"],
                    "pack_id": cand["resolvedRule"].get("pack_id"),
                    "pack_layer": cand["resolvedRule"].get("pack_layer"),
                    "pack_version": cand["resolvedRule"].get("pack_version"),
                    "action_type": cand["action_type"],
                    "target": cand["target"],
                    "prompt_position": cand["prompt_position"],
                    "proposed_bytes": cand.get("proposed_bytes"),
                }
                if cand.get("message") is not None:
                    action["message"] = cand["message"]
                if cand.get("transform"):
                    action["transform"] = cand["transform"]
                if cand.get("transform_params") is not None:
                    action["transform_params"] = copy.deepcopy(cand["transform_params"])
                if item.get("combined_rule_ids"):
                    action["combined_rule_ids"] = list(item["combined_rule_ids"])
                proposed_actions.append(action)

        if emitted_records:
            session["latestActiveIds"] = [r["record_id"] for r in emitted_records]
        if observer_emitted is None:
            observer_emitted = self._evaluate_observers(session, event)
        if observer_emitted:
            emitted_records.extend(observer_emitted)

        is_executable = current_mode == "active"
        result: dict[str, Any] = {
            "session_id": event.get("session_id"),
            "turn": event.get("turn"),
            "seq": event.get("seq"),
            "mode": current_mode,
            "actions": proposed_actions if is_executable else [],
            "records": emitted_records,
        }
        if not is_executable and proposed_actions:
            result["proposed_actions"] = proposed_actions
        if remaining_gaps:
            result["remaining_gaps"] = remaining_gaps
        if review_undetermined:
            result["review_undetermined"] = True
        return result

    def report_delivery(self, outcomes: list) -> None:
        if not isinstance(outcomes, list):
            raise TypeError("reportDelivery expects an array of delivery outcomes")
        updates: dict[str, dict] = {}
        for out in outcomes:
            if not isinstance(out, dict):
                raise TypeError("Each delivery outcome must be an object")
            record_id = out.get("record_id")
            if record_id is None:
                pending = [r for r in self._records.values()
                           if r["record_id"] not in self._observer_records
                           and r["opportunity"]["rule_id"] == out.get("rule_id")
                           and r["delivery"]["status"] == "proposed"]
                if len(pending) != 1:
                    raise ValueError(
                        f'Expected a unique pending record for rule "{out.get("rule_id")}", found {len(pending)}; supply record_id')
                record_id = pending[0]["record_id"]
            rec = self._records.get(record_id)
            if rec is None or rec["opportunity"]["rule_id"] != out.get("rule_id") \
                    or rec["delivery"]["status"] != "proposed" or record_id in updates:
                raise ValueError(f'No matching pending delivery for record "{record_id}" (rule "{out.get("rule_id")}")')
            if rec.get("mode") in ("silent", "replay"):
                if out.get("status") != "proposed" or out.get("injected_bytes") != 0:
                    raise ValueError(f'Invalid delivery outcome for {rec["mode"]} record "{record_id}": mode "{rec["mode"]}" forbids delivery')
            nxt = copy.deepcopy(rec)
            nxt["delivery"]["status"] = out.get("status")
            nxt["delivery"]["injected_bytes"] = out.get("injected_bytes")
            nxt.setdefault("cost", {}).setdefault("direct", {})["injected_bytes"] = out.get("injected_bytes")
            for field in ("failure_reason", "stored_artifact_path", "input_rewrite", "prompt_position"):
                if field in out:
                    nxt["delivery"][field] = copy.deepcopy(out[field])
            check = validate_record(nxt)
            if not check["ok"]:
                raise ValueError(f'Invalid delivery outcome for "{record_id}": {"; ".join(check["errors"])}')
            updates[record_id] = nxt
        for record_id, nxt in updates.items():
            target = self._observer_records if record_id in self._observer_records else self._records
            self._save(target, nxt)
            session = self._sessions.get(nxt.get("session_id"))
            if session is None:
                continue
            if nxt["delivery"]["status"] == "delivered":
                rs = get_or_create_rule_state(session["ruleState"], nxt["opportunity"]["rule_id"])
                rs["lastDeliveredTurn"] = nxt["opportunity"]["turn"]
            elif nxt["delivery"]["status"] == "failed":
                if (session.get("pendingReview") or {}).get("recordId") == record_id:
                    session["pendingReview"] = None
                meta = self._obligation_by_record.get(record_id)
                if meta and meta.get("actionType") == "review":
                    mark_obligation_delivery_failed(
                        obligations_map=session["obligations"],
                        obligation_id=meta["obligationId"],
                        reason=f"Review delivery failed: {nxt['delivery'].get('failure_reason')}",
                        record_store=self._records,
                        save_record=lambda rec: self._save(self._records, rec),
                        close_obligation=True)

    def get_records(self) -> list[dict]:
        if self._mode == "replay":
            out = copy.deepcopy(list(self._records.values()))
            for rec in out:
                session = self._sessions.get(rec.get("session_id"))
                if session and (rec["record_id"] in (session.get("latestActiveIds") or [])
                                or rec["record_id"] in (session.get("latestObserverIds") or [])):
                    rec.setdefault("cost", {})["total"] = build_total_cost_snapshot(session)
            return out
        return copy.deepcopy(list(self._records.values()))

    def get_observer_records(self) -> list[dict]:
        return copy.deepcopy(list(self._observer_records.values()))

    def get_open_obligations(self, session_id: str) -> list[dict]:
        session = self._sessions.get(session_id)
        if session is None:
            return []
        return [{
            "obligation_id": o.get("obligationId"),
            "rule_id": o.get("ruleId"),
            "anchor_turn": o.get("anchorTurn"),
            "within_turns": o.get("withinTurns"),
            "deadline_turn": o.get("deadlineTurn"),
            "origin": copy.deepcopy(o.get("origin") or {}),
        } for o in session["obligations"].values() if not o.get("cleared")]

    def share_test_history(self, session_id: str, other_session_id: str) -> None:
        self._session(session_id)["testHistory"] = self._session(other_session_id)["testHistory"]

    def adopt_open_checks(self, from_session_id: str, event: dict) -> None:
        src = self._sessions.get(from_session_id)
        dst = self._sessions.get(event.get("session_id"))
        if src is None or dst is None:
            return
        adopt_obligations(from_session=src, session=dst, event=event,
                          record_store=self._records,
                          save_record=lambda rec: self._save(self._records, rec))

    def apply_shared_check(self, event: dict) -> None:
        session = self._sessions.get(event.get("session_id"))
        if session is None:
            return
        subset = {o["key"]: o for o in get_unresolved_finish_obligations(session["obligations"])}
        evaluate_obligations_for_event(
            session=session, obligations_map=subset,
            superseded_map=session["supersededRevisions"], event=event,
            registry=self._registry, record_store=self._records,
            save_record=lambda rec: self._save(self._records, rec),
            mode=self._effective_mode(session))

    def get_activation_warnings(self) -> list[str]:
        return list(self._activation.get("warnings") or [])

    def uses_detector(self, name: str) -> bool:
        return (any(r["rule"].get("when", {}).get("detector") == name for r in self._active_rules)
                or any(r["rule"].get("when", {}).get("detector") == name for r in self._observer_rules))

    def explain(self) -> list[dict]:
        return copy.deepcopy(self._activation.get("explain") or [])


def create_engine(**kwargs: Any) -> Engine:
    return Engine(**kwargs)


__all__ = ["Engine", "create_engine", "ENGINE_VERSION",
           "describe_action_for_rule", "evaluate_rule_trigger",
           "render_template_for_event"]
