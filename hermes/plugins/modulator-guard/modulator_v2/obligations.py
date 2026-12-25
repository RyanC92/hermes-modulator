"""Obligation lifecycle (port of upstream src/core/obligations.mjs).

Pure, deterministic. Obligations arm when a rule with `expect` matches,
evaluate against later events (within-window / late_pass / miss / unknown /
unmeasured), and escalate to finish refusals via `if_ignored`.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import re
from typing import Any, Callable, Optional

from .constants import SCHEMA_VERSIONS
from .patterns import canonical_json, command_match
from .state import (
    bounded_id, create_detector_state_view, filter_stale_test_runs,
    has_interrupting_reason, is_superseded, merge_trace_incomplete_reasons,
)
from .validators import validate_record

logger = logging.getLogger(__name__)


def _split_shell(command: str) -> list[tuple[str, Optional[str], int, int]]:
    """Split into (text, operator-after, start, end) segments; end excludes
    the operator (upstream splitShellCommand shape)."""
    segs: list[tuple[str, Optional[str], int, int]] = []
    buf: list[str] = []
    seg_start = 0
    i, n = 0, len(command)
    quote: Optional[str] = None
    depth = 0

    def flush(op: Optional[str], end: int) -> None:
        raw = "".join(buf)
        text = raw.strip()
        if text:
            lead = len(raw) - len(raw.lstrip())
            trail = len(raw.rstrip())
            segs.append((text, op, seg_start + lead, seg_start + trail))
        buf.clear()

    while i < n:
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch == "$" and i + 1 < n and command[i + 1] == "(":
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "(" and depth > 0:
            depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")" and depth > 0:
            depth -= 1
            buf.append(ch)
            i += 1
            continue
        if depth == 0:
            two = command[i:i + 2]
            if two in ("&&", "||"):
                flush(two, i)
                i += 2
                seg_start = i
                continue
            if ch in "|&;\n":
                flush(ch if ch != "\n" else ";", i)
                i += 1
                seg_start = i
                continue
        buf.append(ch)
        i += 1
    if "".join(buf).strip() or not segs:
        flush(None, n)
    # Upstream: a trailing ';'/newline terminator becomes end-of-list.
    if segs and not "".join(buf).strip() and segs[-1][1] in (";",):
        t, _op, s, e = segs[-1]
        segs[-1] = (t, None, s, e)
    return segs


_RE_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_RE_EXIT_CODE = re.compile(r"^\d+$")


def _exit_code_proves(pattern: str, command: Optional[str]) -> bool:
    """True when exit 0 proves the command named by `pattern` succeeded.

    Port of upstream exitCodeProves (shell-command.mjs), POSIX subset:
    the pattern must match the shortest slice naming it; that slice's last
    segment must end the list in a failure-propagating way (end, &&, or a
    pipe under an unconditional `set -o pipefail`); no `||` short-circuit
    may shield it; a success `exit`/`exec` before it voids the proof.
    """
    if not command or not isinstance(pattern, str) or not pattern:
        return False
    if not command_match(pattern, command):
        return False
    segs = _split_shell(command)
    if not segs:
        return True
    if len(segs) > 100:
        return False
    # Failure propagation per segment (upstream failureEndsList).
    ends: list[bool] = []
    pipefail = False
    for idx, (text, op, _s, _e) in enumerate(segs):
        before = segs[idx - 1][1] if idx > 0 else None
        if re.match(r"^set\s", text):
            pipefail = (before in (None, ";", "&") and op != "|"
                        and bool(re.match(r"^set\s+-[eu]*o\s+pipefail$", text)))
        if op == "&":
            pipefail = False
        ends.append(op is None or op == "&&" or (op == "|" and pipefail))
    # Shortest matching slice per start index. Upstream slices the ORIGINAL
    # text (leading whitespace/terminator included) — patterns like
    # ' npm test* && echo ok' and 'npm test*;' rely on that verbatim.
    lasts: list[int] = []
    for first in range(len(segs)):
        found = -1
        for last in range(first, len(segs)):
            lo = 0 if first == 0 else segs[first][2]
            hi = len(command) if last == len(segs) - 1 else segs[last][3]
            # Upstream slices the original text verbatim; splitter end
            # positions exclude the operator (leading whitespace preserved).
            if command_match(pattern, command[lo:hi]):
                found = last
                break
        lasts.append(found)
    # Early successful exit/exec before the named check voids the proof.
    stop = -1
    for idx, (text, op, _s, _e) in enumerate(segs):
        if op == "|" or (idx > 0 and segs[idx - 1][1] == "|"):
            continue
        words = text.split()
        head = next((j for j, w in enumerate(words)
                     if not _RE_ENV_ASSIGN.match(w)
                     and w not in ("!", "builtin", "command", "time")), -1)
        if head < 0:
            continue
        if words[head] == "exec":
            stop = idx
            break
        if words[head] in ("exit", "return"):
            code = words[head + 1] if head + 1 < len(words) else ""
            if not (_RE_EXIT_CODE.match(code) and 0 < int(code) < 256):
                stop = idx
                break
    expected_ops = [op for _t, op, _s, _e in _split_shell(pattern)]
    # Upstream `named`: a start whose shortest match is subsumed by a later
    # start's shorter-or-equal match does not name the command (the wildcard
    # case `*npm test*` over `npm test && npm test | tail` still proves via
    # the later start only when that start itself is unmasked).
    named = [f for f in range(len(segs)) if lasts[f] >= 0
             and not any(0 <= lasts[o] <= lasts[f] for o in range(f + 1, len(segs)))]
    for first in named:
        last = lasts[first]
        start = first
        while start > 0 and segs[start - 1][1] == "|":
            start -= 1
        if start > 0 and segs[start - 1][1] == "||":
            continue
        if 0 <= stop < last:
            continue
        # Negation applies to the whole pipeline unless the pattern's own
        # segment at that offset is also negated (upstream's `!` check).
        expected_texts = [t for t, _o, _s, _e in _split_shell(pattern)]
        neg_bad = False
        for i in range(start, last + 1):
            if segs[i - 1][1] == "|" if i > 0 else False:
                continue
            if segs[i][0].startswith("! ") and not (expected_texts[i - first].startswith("! ")
                                                    if 0 <= i - first < len(expected_texts) else False):
                neg_bad = True
                break
        if neg_bad:
            continue
        if not all(ends[last:]):
            continue
        if all(ends[first:last + 1]):
            return True
        # Explicit pipeline/fallback requested by the pattern itself.
        if len(expected_ops) == last - first + 1 and all(
                expected_ops[off] == segs[first + off][1] for off in range(last - first)):
            return True
    return False


def parse_detector_outcome(raw: Any) -> dict:
    if raw is True:
        return {"matched": True, "unknown": False, "unmeasured": False, "detail": None}
    if raw is False or raw is None:
        return {"matched": False, "unknown": False, "unmeasured": False, "detail": None}
    if raw == "unknown":
        return {"matched": False, "unknown": True, "unmeasured": False, "detail": None}
    if raw == "unmeasured":
        return {"matched": False, "unknown": False, "unmeasured": True, "detail": None}
    if isinstance(raw, dict):
        unknown = raw.get("unknown") is True or raw.get("status") == "unknown" or raw.get("matched") == "unknown"
        unmeasured = raw.get("unmeasured") is True or raw.get("status") == "unmeasured" or raw.get("matched") == "unmeasured"
        matched = (not unknown and not unmeasured and raw.get("matched") is True)
        detail = raw.get("detail") if isinstance(raw.get("detail"), str) else (
            raw.get("reason") if isinstance(raw.get("reason"), str) else None)
        return {"matched": matched, "unknown": unknown, "unmeasured": unmeasured,
                "unverifiable": raw.get("unverifiable") is True, "detail": detail}
    return {"matched": False, "unknown": False, "unmeasured": False, "detail": None}


def _update_linked_records(obligation: dict, record_store: dict, save_record: Callable, mutator: Callable) -> None:
    for record_id in obligation.get("linkedRecordIds", []):
        rec = record_store.get(record_id)
        if rec is None:
            continue
        nxt = copy.deepcopy(rec)
        mutator(nxt)
        detail = (nxt.get("response") or {}).get("detail")
        if isinstance(detail, str) and len(detail) > 1000:
            nxt["response"]["detail"] = detail[:999].rstrip("\ud800-\udbff") + "\u2026"
        check = validate_record(nxt)
        if not check["ok"]:
            raise ValueError(f"Obligation update produced invalid record {record_id!r}: {'; '.join(check['errors'])}")
        save_record(nxt)


def arm_or_reset_obligation(*, session: dict, obligations_map: dict,
                            superseded_map: dict, resolved_rule: dict, event: dict,
                            detector_origin: Optional[dict] = None,
                            detector_facts: Optional[dict] = None,
                            record_id: Optional[str] = None,
                            record_store: dict, save_record: Callable,
                            is_observer: bool = False) -> Optional[dict]:
    rule = resolved_rule["rule"]
    if not rule.get("expect"):
        return None
    obs = event.get("observations") or {}
    excerpt_sha = None
    for f in (obs.get("file_excerpts") or []):
        if isinstance(f, dict) and f.get("path") == event.get("path"):
            excerpt_sha = f.get("content_sha256")
            break
    check_key = (detector_origin or {}).get("check")
    key = f"{rule['id']} {check_key}" if check_key else rule["id"]
    prev = obligations_map.get(key)
    git_obs = obs.get("git") if isinstance(obs.get("git"), dict) else {}
    event_diff = git_obs.get("diff_sha256")
    if prev:
        for old_rev in ((prev.get("origin") or {}).get("diff_sha256"),
                        (prev.get("origin") or {}).get("revision_sha256")):
            if not old_rev or old_rev == event_diff or old_rev == excerpt_sha:
                continue
            sup = superseded_map.setdefault(key, set())
            sup.add(old_rev)
        if not prev.get("cleared"):
            def _supersede(rec: dict, _prev=prev, _ev=event):
                interrupted = has_interrupting_reason(rec.get("trace") or {})
                if not interrupted and _prev.get("deadlineTurn") is not None \
                        and isinstance(_ev.get("turn"), (int, float)) and _ev["turn"] > _prev["deadlineTurn"]:
                    rec.setdefault("response", {})["status"] = "miss"
                elif rec.get("response", {}).get("status") != "unknown":
                    rec.setdefault("response", {})["status"] = "incomplete"
                rec.setdefault("response", {})["cleared_finish_gate"] = False
                rec["response"]["detail"] = (
                    f"Superseded by newer matching trigger at turn {_ev.get('turn')} (seq {_ev.get('seq')}).")
            _update_linked_records(prev, record_store, save_record, _supersede)

    expect = rule.get("expect") or {}
    within = expect.get("within_turns")
    anchor_turn = event.get("turn")
    deadline = anchor_turn + within if (within is not None and isinstance(anchor_turn, (int, float))) else None
    prefix = "obs-obl" if is_observer else "obl"
    obligation_id = bounded_id(prefix, session["sessionId"], key, event.get("seq"))

    sup_set = superseded_map.get(key) or set()
    fallback_diff = session.get("lastDiffSha256") if session.get("lastDiffSha256") not in sup_set else None
    facts = obs.get("facts") if isinstance(obs.get("facts"), dict) else {}
    origin = {
        **(detector_origin or {}),
        "turn": event.get("turn"),
        "seq": event.get("seq"),
        "call_id": event.get("call_id"),
        "tool": event.get("tool"),
        "path": event.get("path"),
        "real_path": facts.get("real_path"),
        "command": (detector_origin or {}).get("command") or event.get("command"),
        "diff_sha256": event_diff if event_diff is not None else fallback_diff,
        "revision_sha256": excerpt_sha if excerpt_sha is not None else (event_diff if event_diff is not None else fallback_diff),
    }
    obligation = {
        "obligationId": obligation_id,
        "key": key,
        "ruleId": rule["id"],
        "resolvedRule": resolved_rule,
        "facts": detector_facts if rule.get("if_ignored") else None,
        "anchorTurn": anchor_turn,
        "withinTurns": within,
        "deadlineTurn": deadline,
        "origin": origin,
        "linkedRecordIds": [record_id] if record_id else [],
        "cleared": False,
        "clearedAtTurn": None,
        "clearedStatus": None,
        "sawUnknown": False,
        "sawUnmeasured": False,
    }
    obligations_map[key] = obligation
    return obligation


def link_record_to_obligation(obligation: Optional[dict], record_id: Optional[str]) -> None:
    if obligation and record_id and record_id not in obligation.get("linkedRecordIds", []):
        obligation["linkedRecordIds"].append(record_id)


def mark_obligation_delivery_failed(*, obligations_map: dict, obligation_id: str,
                                    reason: str, record_store: dict,
                                    save_record: Callable, close_obligation: bool = False) -> None:
    for obl in obligations_map.values():
        if obl.get("obligationId") != obligation_id:
            continue
        obl["sawUnknown"] = True
        if close_obligation:
            obl["cleared"] = True
            obl["clearedStatus"] = "unknown"

        def _fail(rec: dict, _reason=reason):
            merge_trace_incomplete_reasons(rec.setdefault("trace", {}), ["adapter_crash"])
            rec.setdefault("response", {})["status"] = "unknown"
            rec["response"]["cleared_finish_gate"] = False
            rec["response"]["detail"] = _reason
        _update_linked_records(obl, record_store, save_record, _fail)
        return


def open_origins_of(rule: dict, obligations_map: dict) -> list:
    return [copy.deepcopy(o["origin"]) for o in obligations_map.values()
            if o.get("ruleId") == rule.get("id") and not o.get("cleared")]


def _check_expect_command(pattern: Any, event: dict, obligation: dict,
                          session: dict, superseded: Any) -> bool:
    if event.get("is_error") or (event.get("exit_code") is not None and event.get("exit_code") != 0):
        return False
    obs = event.get("observations") or {}
    runs = [r for r in (obs.get("test_runs") or [])
            if isinstance(r, dict) and command_match(str(pattern), str(r.get("command") or ""))]
    if not runs:
        if event.get("type") != "tool_result" or event.get("exit_code") != 0:
            return False
        facts = obs.get("facts") if isinstance(obs.get("facts"), dict) else {}
        if facts.get("command_unreadable"):
            return False
        return _exit_code_proves(str(pattern), event.get("command"))
    run = None
    for r in reversed(runs):
        if r.get("passed") is not None:
            run = r
            break
    if run is None:
        return False
    revision = run.get("revision_sha256")
    if revision:
        current = session.get("lastDiffSha256") or (obligation.get("origin") or {}).get("revision_sha256")
        if current and revision != current:
            return False
        if is_superseded(revision, obligation.get("origin"), superseded):
            return False
    return bool(run.get("passed")) and (run.get("exit_code") is None or run.get("exit_code") == 0) \
        and not run.get("failed_cases") \
        and _exit_code_proves(str(pattern), run.get("command")) \
        and _exit_code_proves(str(pattern), event.get("command"))


def evaluate_obligations_for_event(*, session: dict, obligations_map: dict,
                                   superseded_map: dict, event: dict, registry: Any,
                                   record_store: dict, save_record: Callable,
                                   mode: str) -> None:
    is_cancelled = event.get("cancelled") is True or event.get("finish_status") == "cancelled"
    is_timed_out = event.get("timed_out") is True or event.get("finish_status") == "timeout"
    obs = event.get("observations") or {}
    missing_obs = list(obs.get("missing_observations") or []) if isinstance(obs, dict) else []
    has_missing = len(missing_obs) > 0
    is_observer = obligations_map is session.get("observerObligations")
    deferred = session.get("deferredObserverTriggers") if is_observer else session.get("deferredTriggers")

    if event.get("type") == "finish" and event.get("finish_status") == "attempt" \
            and not (mode == "replay" and event.get("incomplete_reason")) and deferred is not None:
        for resolved_rule in list(deferred.values()):
            rule = resolved_rule["rule"]
            when = rule.get("when") or {}
            detector = registry.get_detector(when.get("detector")) if hasattr(registry, "get_detector") else None
            if detector is None:
                continue
            state = create_detector_state_view(
                session, event, obligations_map=obligations_map, rule=rule,
                origin=None, open_origins=open_origins_of(rule, obligations_map))
            try:
                outcome_raw = detector["run"](event, state, when.get("params"))
            except Exception as exc:  # noqa: BLE001
                # Keep the trigger deferred (detector fault must not silently
                # drop the finish recheck); the obligation stays open, and
                # the fault is observable in the module log.
                logger.warning(
                    "deferred detector %r raised on finish recheck: %s",
                    when.get("detector"), exc)
                continue
            result = parse_detector_outcome(outcome_raw)
            if result["unknown"]:
                continue
            deferred.pop(id(resolved_rule), None)
            if not result["matched"]:
                continue
            matches = [outcome_raw] + list(outcome_raw.get("additionalMatches") or []) \
                if isinstance(outcome_raw, dict) else [outcome_raw]
            for m in matches:
                facts = m.get("facts") if isinstance(m, dict) else None
                origin = m.get("origin") if isinstance(m, dict) else None
                cmds = when.get("command")
                pats = cmds if isinstance(cmds, list) else ([cmds] if cmds else [])
                if pats and origin and isinstance(origin, dict) \
                        and not any(command_match(p, str(origin.get("command") or "")) for p in pats):
                    continue
                arm_or_reset_obligation(
                    session=session, obligations_map=obligations_map,
                    superseded_map=superseded_map, resolved_rule=resolved_rule,
                    event=event, detector_origin=origin, detector_facts=facts,
                    record_store=record_store, save_record=save_record,
                    is_observer=is_observer)

    for obl in list(obligations_map.values()):
        if obl.get("cleared"):
            continue
        ev_seq = event.get("seq")
        org_seq = (obl.get("origin") or {}).get("seq")
        if isinstance(ev_seq, (int, float)) and isinstance(org_seq, (int, float)) and ev_seq <= org_seq:
            continue
        rule = obl["resolvedRule"]["rule"]
        expect = rule.get("expect")
        if not expect:
            continue

        # A failed review cannot satisfy an expectation.
        rr = event.get("review_result")
        if event.get("type") == "finish" and isinstance(rr, dict) \
                and rr.get("verdict") in ("failed", "cancelled", "timeout") \
                and "review" in (rule.get("do") or {}):
            verdict_reason = "cancelled" if rr["verdict"] == "cancelled" else (
                "timeout" if rr["verdict"] == "timeout" else "adapter_crash")
            obl["sawUnknown"] = True
            obl["cleared"] = True
            obl["clearedStatus"] = "incomplete" if verdict_reason == "timeout" else "unknown"

            def _rev_fail(rec: dict, _obl=obl, _vr=verdict_reason, _ev=event):
                merge_trace_incomplete_reasons(rec.setdefault("trace", {}), [_vr])
                rec.setdefault("response", {})["status"] = _obl["clearedStatus"]
                rec["response"]["cleared_finish_gate"] = False
                rec["response"]["detail"] = (
                    f'Review ended with verdict "{_ev["review_result"]["verdict"]}"; never counted as pass.')
            _update_linked_records(obl, record_store, save_record, _rev_fail)
            continue

        if event.get("type") == "finish" and (is_cancelled or is_timed_out):
            continue

        applicable = False
        detector = None
        if expect.get("detector"):
            detector = registry.get_detector(expect["detector"]) if hasattr(registry, "get_detector") else None
            if detector is None or not callable(detector.get("run")):
                applicable = True
            elif not detector.get("events") or event.get("type") in detector["events"]:
                applicable = True
        elif expect.get("command"):
            applicable = event.get("type") in ("tool_result", "finish")

        outcome = {"matched": False, "unknown": False, "unmeasured": False, "detail": None}
        replay_gap = mode == "replay" and bool(event.get("incomplete_reason")) and applicable
        if applicable and not replay_gap:
            superseded = superseded_map.get(obl["key"])
            if expect.get("detector"):
                if detector is None or not callable(detector.get("run")):
                    outcome = {"matched": False, "unknown": True, "unmeasured": False,
                               "detail": f'Expectation detector "{expect["detector"]}" is unavailable.'}
                else:
                    eval_event = filter_stale_test_runs(event, obl["origin"], superseded)
                    state_view = create_detector_state_view(
                        session, eval_event, obligations_map=obligations_map,
                        superseded=superseded, rule=rule,
                        origin=copy.deepcopy(obl["origin"]),
                        obligationId=obl["obligationId"],
                        open_origins=open_origins_of(rule, obligations_map))
                    params = expect.get("params") or {}
                    params_or_origin = {
                        **params,
                        "path": params.get("path", obl["origin"].get("path")),
                        "tool": params.get("tool", obl["origin"].get("tool")),
                        "command": params.get("command", obl["origin"].get("command")),
                        "turn": obl["origin"].get("turn"),
                        "seq": obl["origin"].get("seq"),
                        "call_id": obl["origin"].get("call_id"),
                        "diff_sha256": obl["origin"].get("diff_sha256"),
                        "revision_sha256": obl["origin"].get("revision_sha256"),
                        "origin": state_view.get("origin"),
                        "params": params,
                    }
                    outcome = parse_detector_outcome(detector["run"](eval_event, state_view, params_or_origin))
            elif expect.get("command"):
                passed = _check_expect_command(expect["command"], event, obl, session, superseded)
                outcome = {"matched": passed, "unknown": False, "unmeasured": False, "detail": None}

        if outcome.get("unverifiable"):
            obl["sawUnknown"] = True
            obl["cleared"] = True
            obl["clearedStatus"] = "unknown"

            def _unv(rec: dict, _o=outcome):
                rec.setdefault("response", {})["status"] = "unknown"
                rec["response"]["cleared_finish_gate"] = False
                rec["response"]["detail"] = _o.get("detail")
            _update_linked_records(obl, record_store, save_record, _unv)
            continue

        if is_cancelled or is_timed_out or (has_missing and (applicable or event.get("type") == "finish")):
            exp_cmd = expect.get("command")
            cmd_interrupted = (not exp_cmd) or command_match(str(exp_cmd), str(event.get("command") or "")) \
                or any(command_match(str(exp_cmd), str(r.get("command") or ""))
                       for r in (obs.get("test_runs") or []) if isinstance(r, dict))
            if not has_missing and (not applicable or not cmd_interrupted):
                continue
            reasons = []
            if is_cancelled:
                reasons.append("cancelled")
            if is_timed_out:
                reasons.append("timeout")
            if has_missing:
                reasons.append("missing_observations")
            obl["sawUnknown"] = obl.get("sawUnknown") or has_missing

            def _intr(rec: dict, _obl=obl, _reasons=reasons, _ev=event, _miss=missing_obs, _hm=has_missing):
                merge_trace_incomplete_reasons(rec.setdefault("trace", {}), _reasons)
                rec.setdefault("response", {})["status"] = "unknown" if _obl.get("sawUnknown") else "incomplete"
                rec["response"]["cleared_finish_gate"] = False
                rec["response"]["detail"] = (
                    f"Missing observations ({', '.join(_miss)})." if _hm else
                    f"Check interrupted at turn {_ev.get('turn')} ({', '.join(_reasons)}).")
            _update_linked_records(obl, record_store, save_record, _intr)
            continue

        if outcome["matched"]:
            turns_after = max(0, (event.get("turn") or 0) - (obl.get("anchorTurn") or 0)) \
                if isinstance(event.get("turn"), (int, float)) and isinstance(obl.get("anchorTurn"), (int, float)) else 0
            within = obl.get("deadlineTurn") is None or (
                isinstance(event.get("turn"), (int, float)) and event["turn"] <= obl["deadlineTurn"])
            status = "within_window" if within else "late_pass"
            obl["cleared"] = True
            obl["clearedAtTurn"] = event.get("turn")
            obl["clearedStatus"] = status

            def _match(rec: dict, _obl=obl, _ev=event, _o=outcome, _status=status, _after=turns_after):
                if has_interrupting_reason(rec.get("trace") or {}):
                    return
                resp = rec.setdefault("response", {})
                resp["status"] = _status
                resp["observed_at_turn"] = _ev.get("turn")
                resp["turns_after_delivery"] = _after
                resp["deadline_turn"] = _obl.get("deadlineTurn")
                resp["cleared_finish_gate"] = True
                if _status == "late_pass":
                    resp["detail"] = _o.get("detail") or (
                        f"Missed {_obl.get('withinTurns')}-turn deadline (turn {_obl.get('deadlineTurn')}), "
                        f"passed at turn {_ev.get('turn')}.")
                elif _o.get("detail"):
                    resp["detail"] = _o["detail"]
            _update_linked_records(obl, record_store, save_record, _match)
            continue

        if outcome["unknown"]:
            obl["sawUnknown"] = True

            def _unk(rec: dict, _o=outcome):
                rec.setdefault("response", {})["status"] = "unknown"
                rec["response"]["cleared_finish_gate"] = False
                if _o.get("detail"):
                    rec["response"]["detail"] = _o["detail"]
            _update_linked_records(obl, record_store, save_record, _unk)
            continue

        if outcome["unmeasured"] or replay_gap:
            obl["sawUnmeasured"] = True

            def _unm(rec: dict, _o=outcome, _rg=replay_gap):
                if has_interrupting_reason(rec.get("trace") or {}):
                    return
                if _rg:
                    merge_trace_incomplete_reasons(rec.setdefault("trace", {}), ["replay_gap"])
                rec.setdefault("response", {})["status"] = "unmeasured"
                rec["response"]["cleared_finish_gate"] = False
                if _o.get("detail"):
                    rec["response"]["detail"] = _o["detail"]
            _update_linked_records(obl, record_store, save_record, _unm)
            continue

        if obl.get("deadlineTurn") is not None and isinstance(event.get("turn"), (int, float)) \
                and event["turn"] > obl["deadlineTurn"]:
            def _miss(rec: dict, _obl=obl):
                if has_interrupting_reason(rec.get("trace") or {}):
                    return
                resp = rec.setdefault("response", {})
                if resp.get("status") not in ("miss", "unknown"):
                    resp["status"] = "miss"
                    resp["observed_at_turn"] = None
                    resp["turns_after_delivery"] = None
                    resp["deadline_turn"] = _obl.get("deadlineTurn")
                    resp["cleared_finish_gate"] = False
            _update_linked_records(obl, record_store, save_record, _miss)


def finalize_obligations_on_finish(*, session: dict, obligations_map: dict,
                                   event: dict, record_store: dict,
                                   save_record: Callable) -> None:
    status = event.get("finish_status")
    is_cancelled = status == "cancelled" or event.get("cancelled") is True
    is_timeout = status == "timeout" or event.get("timed_out") is True
    obs = event.get("observations") or {}
    missing_obs = list(obs.get("missing_observations") or []) if isinstance(obs, dict) else []
    has_missing = len(missing_obs) > 0
    has_unclosed = len(session.get("openToolCalls") or ()) > 0

    trace_reasons = []
    if is_cancelled:
        trace_reasons.append("cancelled")
    if is_timeout:
        trace_reasons.append("timeout")
    if has_missing:
        trace_reasons.append("missing_observations")
    if (is_cancelled or is_timeout) and has_unclosed:
        trace_reasons.append("unclosed_tool_call")

    for obl in list(obligations_map.values()):
        if obl.get("cleared"):
            continue

        def _fin(rec: dict, _obl=obl, _ev=event, _tr=trace_reasons, _hm=has_missing,
                 _miss=missing_obs, _canc=is_cancelled, _tout=is_timeout):
            if _tr:
                merge_trace_incomplete_reasons(rec.setdefault("trace", {}), _tr)
                rec.setdefault("response", {})["status"] = (
                    "unknown" if (_hm or _obl.get("sawUnknown")) else "incomplete")
                rec["response"]["cleared_finish_gate"] = False
                rec["response"]["detail"] = (
                    f"Session cancelled at turn {_ev.get('turn')}"
                    + (f" with missing observations ({', '.join(_miss)})" if _hm else "")
                    + "; never counted as pass." if _canc else
                    f"Session timed out at turn {_ev.get('turn')}"
                    + (f" before deadline turn {_obl.get('deadlineTurn')}" if _obl.get("deadlineTurn") is not None else "")
                    + "; never counted as pass." if _tout else
                    f"Missing observations ({', '.join(_miss)}) at session finish; never counted as pass.")
            elif has_interrupting_reason(rec.get("trace") or {}):
                return
            elif _obl.get("sawUnmeasured"):
                rec.setdefault("response", {})["status"] = "unmeasured"
                rec["response"]["cleared_finish_gate"] = False
            elif _obl.get("sawUnknown"):
                rec.setdefault("response", {})["status"] = "unknown"
                rec["response"]["cleared_finish_gate"] = False
            else:
                resp = rec.setdefault("response", {})
                resp["status"] = "miss"
                resp["observed_at_turn"] = None
                resp["turns_after_delivery"] = None
                resp["deadline_turn"] = _obl.get("deadlineTurn")
                resp["cleared_finish_gate"] = False
        _update_linked_records(obl, record_store, save_record, _fin)
    obligations_map.clear()


def get_unresolved_finish_obligations(obligations_map: dict) -> list:
    return [o for o in obligations_map.values()
            if not o.get("cleared") and ((o.get("resolvedRule") or {}).get("rule") or {}).get("if_ignored", {}).get("refuse")]


def adopt_obligations(*, from_session: dict, session: dict, event: dict,
                      record_store: dict, save_record: Callable) -> None:
    for trig in list((from_session.get("deferredTriggers") or {}).values()):
        session.setdefault("deferredTriggers", {})[id(trig)] = trig
    for entry in get_unresolved_finish_obligations(from_session.get("obligations") or {}):
        key = entry["key"]
        own = (session.get("obligations") or {}).get(key)
        if own and not own.get("cleared"):
            continue
        origin = entry.get("origin") or {}
        ev = dict(event)
        ev["path"] = origin.get("path")
        ev["command"] = origin.get("command")
        ev["tool"] = origin.get("tool")
        ev["call_id"] = origin.get("call_id")
        ev["observations"] = {"git": {"diff_sha256": origin.get("diff_sha256")}}
        arm_or_reset_obligation(
            session=session, obligations_map=session["obligations"],
            superseded_map=session["supersededRevisions"],
            resolved_rule=entry["resolvedRule"], event=ev,
            detector_origin=origin, detector_facts=entry.get("facts"),
            record_store=record_store, save_record=save_record)


def has_open_obligations(obligations_map: dict) -> bool:
    return any(not o.get("cleared") for o in obligations_map.values())


def compute_unresolved_state_hash(*, unresolved_obligations: list,
                                  finish_refusal_candidates: list,
                                  event: dict, session: dict) -> str:
    obl_keys = sorted(
        ({"rule_id": o.get("ruleId"), "obligation_id": o.get("obligationId"),
          "origin_seq": (o.get("origin") or {}).get("seq"),
          "origin_path": (o.get("origin") or {}).get("path"),
          "origin_diff": (o.get("origin") or {}).get("diff_sha256")}
         for o in unresolved_obligations),
        key=lambda d: (d["rule_id"] or ""))
    direct = sorted({c["resolvedRule"]["rule"]["id"] for c in finish_refusal_candidates
                     if not c.get("obligation")})
    obs = event.get("observations") or {}
    git = obs.get("git") if isinstance(obs.get("git"), dict) else {}
    git_state = {
        "head_sha": git.get("head_sha") or session.get("lastHeadSha"),
        "diff_sha256": git.get("diff_sha256") or session.get("lastDiffSha256"),
        "changed_files": sorted(git.get("changed_files") or session.get("lastChangedFiles")
                                 or sorted(session.get("editedPaths") or ())),
    }
    payload = canonical_json({"obligations": obl_keys, "direct_refusals": direct, "git": git_state})
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()
