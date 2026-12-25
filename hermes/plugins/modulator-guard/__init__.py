"""Hermes port of pi-modulator enforcement (Hermes-modulator).

Maps pi-modulator primitives to Hermes legacy hooks:
- stop_shell_patching (native_tool_contract) -> pre_tool_call block of
  terminal/execute_code writes to source files; upstream also refuses
  broad recursive traversal (rm -rf /, find / ...) in pre_tool_call.
- structured_junior_protocol (completion_gate) -> pre_tool_call block of the
  first production edit on a medium/hard spec session until a matrix tool
  call (modulator_guard_matrix) has been made this session; certify
  (modulator_guard_certify) validates full REQ coverage + self_review and
  cross-checks last_run_passed claims against observed test runs in this
  session (exact normalized-command match, run after the last edit).
- edit_ergonomics / missing_path_inventory / partial_write_recovery /
  green_checkpoint_guard / parallelize_serial_tools / serial_lookup_stop /
  pre_commit_hygiene / stuck_repair / cold_diff_audit (tool_result_nudge)
  -> transform_tool_result appends a short [modulator-guard] note.
- review_verdict_gates (completion_gate) -> modulator_guard_complete_review
  tool re-checks verdict discipline (demoted findings, triage cap,
  evidence-only trace, unwitnessed edge cases, live-probe requirement).
- modulator_complete_build equivalent -> modulator_guard_complete_build
  evaluates hygiene + green regression + junior done-done + cold-diff +
  verification gates (at most one refusal per session).

Honest scope notes (v0.3.1 review fixes):
- The plugin does NOT load profile JSON at runtime. `_RULE_DOSES` hardcodes
  the upstream deepseek-official-v2 / deepseek-isoquant-v2 dose table
  (both profiles share the same doses; only pathways differ). The JSON
  profiles in ../profiles ship for reference + validation by
  hermes/profiles/validate_profiles.py.
- `modulator_guard_bypass` is a deliberate, per-session, reason-recorded
  escape hatch for NUDGE/BLOCK gates. It never disables: the broad-
  traversal safety block (except via global env MODULATOR_GUARD_OFF,
  host-controlled), and certify/complete gates still run (they read state
  that bypass does not fake). The certify rejection does not advertise
  bypass. A bypass is recorded in metrics (`bypass_reason`).
- Session keying uses ONLY stable ids (conversation_id, then session_id).
  turn_id/task_id alone yield no state (stateless pass) rather than a
  shared "__global__" bucket or per-turn fragmentation.
- `fresh_context_subsession` and `beforeSettle` (engine.mjs) are NOT
  ported: Hermes subagents have no engine-identical context contract.
  See README "Not ported".

Implemented upstream parity (v0.3.1):
- per-rule dose caps + per-LLM-turn nudge budget (reset in pre_llm_call)
- shadow mode (MODULATOR_GUARD_SHADOW=1 / config shadow_mode): gates log
  would-have-fired instead of blocking/nudging
- broad traversal refusal (habit-guards broadTraversalRefusal, shell
  tokenization: shlex.split per segment, ~/$HOME-expanded targets,
  absolute-path resolution against the session repo, system-dir bonus)
- pre-commit hygiene scan after git commit + at complete_build
  (`git diff --check` exit-code-2 aware, untracked coverage)
- stuck-repair pivot detection (identical failure signature x3)
- cold-diff audit gate at complete_build (40+ changed lines, no git diff
  inspection observed)
- review inspection nudges (seam audit + live probe) after review reads;
  role inferred from task context (complete_review args, env_sheet
  review:true, or any complete_review call) — counters are unconditional
- review verdict gates at complete_review (escalate/triage/trace)
- env fact sheet tool (host/toolchain/git + allowlisted build vars,
  value-redacted, capped)
- run metrics tool (turns, acted/would-have-fired, test runs)
- turn-0 contract text via pre_llm_call hint

Skipped-item fixes (2026-12-23):
- certify_verified: cross-checks claimed passes against observed runs.
- green_checkpoint: records git HEAD after a passing test run; nudges when
  a later run regresses (diff since last green).
- per-session bypass: `modulator_guard_bypass` tool + env override.
- spec auto-detection at session start via spec.md scan of cwd.
- stronger partial-write detection (brace/paren balance + compile check).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import threading
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("modulator_guard")

# ---------------------------------------------------------------------------
# Session state (one RLock serializes all state mutation; subprocess calls
# happen while holding it — they are short (git, timeout <=6s) and the
# alternative (check-then-act races) is worse. Documented deviation.)
# ---------------------------------------------------------------------------

_lock = threading.RLock()
_sessions: dict[str, dict[str, Any]] = {}
_MAX_SESSIONS = 64
# Repair scaffolding: set to True only for a short, targeted probe if a bug
# is confirmed (docstring says blocks were created for a reason).
_V2_REPAIR_ALLOWED = False

# --- v2 engine wiring (upstream pathguided-modulator v2 port) --------------
# The Hermes hooks stay the host adapter; the engine in modulator_v2/ owns
# pack resolution, obligations, conflicts and records. FAIL-CLOSED: any
# engine error disables v2 for the session (legacy gates still run) and is
# surfaced in metrics — never silently swallowed into a green check.

_V2_LOCKS: dict[str, Any] = {}
_V2_ENGINES: dict[str, Any] = {}


def _v2_imports(registry_only: bool = False):
    """Lazy imports (plugin may load as a bare __init__ module).

    __package__ is set when Hermes loads the plugin as a package; when
    absent (or the relative import fails), add the plugin dir to sys.path
    and import the package by its directory name. Verified in the smoke
    test below (Repro: import from a bare file location)."""
    import importlib
    import sys
    from pathlib import Path as _P

    def _load():
        if registry_only:
            return (None, None,
                    importlib.import_module(".modulator_v2.registry", __package__))
        return (importlib.import_module(".modulator_v2.engine", __package__),
                importlib.import_module(".modulator_v2.packs", __package__),
                importlib.import_module(".modulator_v2.registry", __package__))

    if __package__:
        try:
            return _load()
        except Exception:  # noqa: BLE001 — fall through to sys.path import
            pass
    plugin_dir = str(_P(__file__).resolve().parent)
    if plugin_dir not in sys.path:
        sys.path.insert(0, plugin_dir)
    if registry_only:
        return (None, None, importlib.import_module("modulator_v2.registry"))
    return (importlib.import_module("modulator_v2.engine"),
            importlib.import_module("modulator_v2.packs"),
            importlib.import_module("modulator_v2.registry"))


def _v2_caps() -> dict[str, Any]:
    """Truthful Hermes capabilities. Hermes pre_tool_call can BLOCK a call
    but cannot rewrite its args (change_input=False); there is no isolated
    review subagent with an identical context (isolated_review=False).
    change_output is real: transform_tool_result rewrites the result text."""
    return {
        "tell": True,
        "change_input": False,
        "change_output": True,
        "refuse_call": True,
        "refuse_finish": True,
        "isolated_review": False,
        "cancel_observation": False,
    }


def _v2_engine(st: dict[str, Any], sid: str):
    """One engine per (session, repo_root). Returns None on any failure."""
    if st.get("v2_disabled"):
        return None
    key = f"{sid}\x00{st.get('repo_root') or ''}"
    eng = _V2_ENGINES.get(key)
    if eng is not None:
        return eng
    eng_lock = _V2_LOCKS.setdefault(key, threading.RLock())
    with eng_lock:
        try:
            engine_mod, packs_mod, registry_mod = _v2_imports()
            reg = registry_mod.default_registry()
            discovered = packs_mod.discover_packs(
                repo_path=st.get("repo_root"), registry=reg)
            resolved = packs_mod.resolve_packs(
                discovered.get("packs") or [], registry=reg,
                capabilities=_v2_caps(), trust_store=None,
                repo_path=st.get("repo_root"),
                disabled_rules=(discovered.get("config") or {}).get("disabled_rules"),
                disabled_rules_source="config")
            if not resolved.get("ok"):
                st["v2_disabled"] = True
                st["v2_error"] = "; ".join(resolved.get("errors") or ["pack resolution failed"])[:400]
                logger.warning("modulator-guard v2 disabled: %s", st["v2_error"])
                return None
            opts = packs_mod.engine_pack_options(discovered, resolved)
            extra_disabled = list(opts.get("disabled_rules") or [])
            # Truthful Hermes caps: change_input=False makes the three
            # limit-*-time rules unsupported; isolated_review=False makes
            # fresh-self-review unsupported. Explicitly disabled (visible
            # in explain/metrics), never silently dropped (fail-closed).
            # Review obligations stay with the legacy complete_review gate.
            for rid in ("limit-root-search-time", "limit-test-time",
                        "limit-command-time", "fresh-self-review"):
                if rid not in extra_disabled:
                    extra_disabled.append(rid)
            eng = engine_mod.create_engine(
                packs=opts["packs"],
                approved_team_digests=opts["approved_team_digests"],
                registry=reg,
                capabilities=_v2_caps(),
                disabled_rules=extra_disabled,
                skip_unapproved_team_packs=False,
            )
            _V2_ENGINES[key] = eng
            st["v2_unsupported_rules"] = list(resolved.get("unsupported_rules") or [])
            st["v2_records"] = []
            st["v2_seq"] = 0
            st["v2_started"] = False
            logger.info("modulator-guard v2 engine ready (%d rules)",
                        len(resolved.get("active_rules") or []))
            return eng
        except Exception as exc:  # noqa: BLE001 — fail closed, legacy gates run
            st["v2_disabled"] = True
            st["v2_error"] = f"{type(exc).__name__}: {exc}"[:400]
            logger.warning("modulator-guard v2 engine init failed: %s", st["v2_error"])
            return None


_V2_EVENT_VERSION = "pathguided-modulator-event/v2"

# Hermes tool names -> upstream v2 tool names (detectors key on these).
_V2_TOOL_MAP: dict[str, str] = {
    "read_file": "read", "write_file": "write", "patch": "edit",
    "terminal": "bash", "execute_code": "bash",
    "search_files": "grep",
}
_V2_SHELL_TOOLS = frozenset({"terminal", "execute_code", "bash", "shell"})


def _v2_next(st: dict[str, Any]) -> dict[str, int]:
    st["v2_seq"] = int(st.get("v2_seq") or 0) + 1
    return {"turn": int(st.get("turn") or 0), "seq": st["v2_seq"]}


def _v2_role(st: dict[str, Any]) -> str:
    r = st.get("role")
    if r in ("build", "review"):
        return r
    # Ambient sessions: Hermes sets role lazily. Default build so the
    # build-role detectors (verify-after-edit, green-checkpoint,
    # diff-hygiene, ...) can fire; review-role rules stay gated to
    # explicit review (complete_review sets role=review).
    return "build"


def _v2_phase(st: dict[str, Any], role: str) -> str:
    return "review" if role == "review" else "build"


def _v2_git_obs(st: dict[str, Any]) -> dict[str, Any]:
    """Git snapshot for v2 detectors. Cheap: changed_files + HEAD + hygiene.
    diff_sha256 is the working-tree diff hash (revision for test runs)."""
    cwd = st.get("repo_root")
    files = _changed_files(cwd)
    issues = _inspect_hygiene(cwd)
    ok, diff, _rc = _git(cwd, "diff", "HEAD")
    blob = diff if ok else ""
    digest = __import__("hashlib").sha256(
        ("\n".join(files) + "\x00" + blob).encode("utf-8", "ignore")).hexdigest()
    head = _git_head(cwd)
    return {
        "changed_files": files,
        "diff_sha256": f"sha256:{digest}" if digest and (files or blob) else None,
        "head_sha": head,
        "problems": issues,
        "review_sha256": st.get("green_sha"),
    }


def _v2_test_run_obs(st: dict[str, Any], matched: Optional[str],
                     passed: bool, *, head_rev: Optional[str] = None) -> list[dict]:
    """Guard test_runs -> v2 observation runs (append current run only;
    history accumulates inside the engine session)."""
    if not matched:
        return []
    run: dict[str, Any] = {
        "command": matched,
        "passed": bool(passed),
        "exit_code": 0 if passed else 1,
        # Whole-check failure (empty failed_cases) so record_test_run accrues
        # the None bucket — per-case names are unknown at this adapter seam,
        # and a synthetic "<cmd> (failed)" name would never enter the
        # passed-only case set (upstream recordTestRun semantics).
        "failed_cases": [],
    }
    if head_rev:
        run["revision_sha256"] = head_rev
    return [run]


def _v2_base_event(st: dict[str, Any], sid: str, role: str) -> dict[str, Any]:
    role = role if role in ("build", "review") else "chat"
    seq = _v2_next(st)
    return {
        "schema_version": _V2_EVENT_VERSION,
        "session_id": sid,
        "phase": _v2_phase(st, role),
        "role": role,
        "turn": seq["turn"],
        "seq": seq["seq"],
        "model": st.get("model"),
        "observations": {},
    }


def _v2_start_event(st: dict[str, Any], sid: str) -> dict[str, Any]:
    ev = _v2_base_event(st, sid, _v2_role(st))
    ev["type"] = "start"
    try:
        facts = _env_fact_sheet(st.get("repo_root"), review=False)
    except Exception:  # noqa: BLE001
        facts = ""
    ev["observations"] = {
        "facts": {"facts": facts},
        "git": _v2_git_obs(st),
        "test_runs": [],
    }
    return ev


def _v2_call_event(st: dict[str, Any], sid: str, tool_name: str,
                   args: Any, *, call_id: Any = None) -> dict[str, Any]:
    ev = _v2_base_event(st, sid, _v2_role(st))
    ev["type"] = "tool_call"
    ev["tool"] = _V2_TOOL_MAP.get(tool_name, tool_name)
    ev["args"] = args if isinstance(args, dict) else {}
    if call_id:
        ev["call_id"] = call_id
    path = (args or {}).get("path") if isinstance(args, dict) else None
    if isinstance(path, str) and path:
        ev["path"] = path
    cmd = _command_blob(tool_name, args) if tool_name in _V2_SHELL_TOOLS else ""
    if cmd:
        ev["command"] = cmd
    ev["observations"] = {"git": _v2_git_obs(st), "test_runs": []}
    return ev


def _v2_result_event(st: dict[str, Any], sid: str, tool_name: str, args: Any,
                     result: Any, *, is_error: bool = False,
                     exit_code: Optional[int] = None,
                     matched_test: Optional[str] = None,
                     test_passed: bool = False) -> dict[str, Any]:
    ev = _v2_base_event(st, sid, _v2_role(st))
    ev["type"] = "tool_result"
    ev["tool"] = _V2_TOOL_MAP.get(tool_name, tool_name)
    ev["args"] = args if isinstance(args, dict) else {}
    ev["is_error"] = bool(is_error)
    if exit_code is not None:
        ev["exit_code"] = exit_code
    text = _result_text(result)
    ev["content"] = text
    path = (args or {}).get("path") if isinstance(args, dict) else None
    if isinstance(path, str) and path:
        ev["path"] = path
    cmd = _command_blob(tool_name, args) if tool_name in _V2_SHELL_TOOLS else ""
    if cmd:
        ev["command"] = cmd
    git_obs = _v2_git_obs(st)
    runs = _v2_test_run_obs(st, matched_test, test_passed,
                            head_rev=git_obs.get("diff_sha256"))
    file_text = ""
    if tool_name == "write_file" and isinstance(args, dict):
        file_text = str(args.get("content") or "")
    elif tool_name == "patch" and isinstance(args, dict):
        file_text = str(args.get("new_string") or args.get("content") or "")
    parse_error = None
    if tool_name == "write_file" and isinstance(args, dict):
        pth = str(args.get("path") or "")
        if pth.endswith(".json") and _json_truncation_problem(file_text):
            parse_error = _json_truncation_problem(file_text)
        elif pth.endswith(".py"):
            try:
                compile(file_text, pth or "<write>", "exec")
            except SyntaxError as exc:  # noqa: BLE001
                parse_error = f"python syntax error: {exc.msg}"
    nearby = ""
    if isinstance(path, str) and path:
        try:
            parent = Path(path).parent
            if parent.is_dir():
                nearby = ", ".join(sorted(p.name for p in parent.iterdir())[:8])
        except Exception:  # noqa: BLE001
            nearby = ""
    ev["observations"] = {
        "facts": {
            "file": path if isinstance(path, str) else "",
            "nearby": nearby,
            "parse_error": parse_error,
            "repair": "rewrite-complete-file" if parse_error else "",
        },
        "git": git_obs,
        "test_runs": runs,
        "file_excerpts": ([{"path": path, "text": file_text[:2000]}]
                          if path and file_text else []),
    }
    return ev


def _v2_finish_event(st: dict[str, Any], sid: str, *, role: str,
                     verdict: Optional[str] = None,
                     findings: Optional[list] = None) -> dict[str, Any]:
    ev = _v2_base_event(st, sid, role)
    ev["type"] = "finish"
    ev["finish_status"] = "attempt"
    if role == "review":
        ev["finish_kind"] = "review_verdict"
        if verdict in ("pass", "needs-fix"):
            ev["verdict"] = verdict
        ev["review_result"] = {
            "verdict": verdict or "pass",
            "findings": findings or [],
        }
    else:
        ev["finish_kind"] = "completion_tool"
    ev["observations"] = {
        "facts": {},
        "git": _v2_git_obs(st),
        "test_runs": [],
    }
    return ev


def _v2_evaluate(st: dict[str, Any], sid: str, event: dict[str, Any]) -> Optional[dict]:
    """Run one engine evaluation. Fail-closed: on error, v2 disables for
    the session and legacy hooks continue (error surfaced in metrics)."""
    if st.get("v2_disabled"):
        return None
    eng = _v2_engine(st, sid)
    if eng is None:
        return None
    lock = _V2_LOCKS.setdefault(f"{sid}\x00{st.get('repo_root') or ''}",
                                 threading.RLock())
    with lock:
        try:
            if event.get("type") == "start" and not st.get("v2_started"):
                st["v2_started"] = True
            res = eng.evaluate(event)
            st.setdefault("v2_records", []).extend(
                (res or {}).get("records") or [])
            st["v2_records"] = st["v2_records"][-500:]
            return res
        except Exception as exc:  # noqa: BLE001 — fail closed, never crash hook
            st["v2_disabled"] = True
            st["v2_error"] = f"{type(exc).__name__}: {exc}"[:400]
            logger.warning("modulator-guard v2 evaluate failed: %s", st["v2_error"])
            return None


def _v2_report(eng: Any, *, record_id: Optional[str], rule_id: str,
               status: str, injected_bytes: int,
               failure_reason: Optional[str] = None) -> None:
    try:
        out: dict[str, Any] = {
            "rule_id": rule_id, "status": status,
            "injected_bytes": int(injected_bytes),
        }
        if record_id:
            out["record_id"] = record_id
        if failure_reason:
            out["failure_reason"] = failure_reason
        eng.report_delivery([out])
    except Exception as exc:  # noqa: BLE001 — delivery accounting must not crash hooks
        logger.debug("modulator-guard v2 report_delivery failed: %s", exc)


def _v2_start_if_needed(st: dict[str, Any], sid: str) -> Optional[dict]:
    if st.get("v2_disabled") or st.get("v2_started"):
        return None
    eng = _v2_engine(st, sid)
    if eng is None:
        return None
    st["v2_started"] = True
    return _v2_evaluate(st, sid, _v2_start_event(st, sid))


def _new_state() -> dict[str, Any]:
    return {
        "matrix": False,
        "matrix_ids": [],
        "certified": False,
        "spec_seen": False,
        "spec_path": None,
        "spec_reqs": 0,
        "spec_chars": 0,
        "repo_root": None,       # per-session workdir (git/hygiene scope)
        "edit_count": 0,
        "patch_failures": {},    # path -> count
        "pass_turns": 0,
        "last_tool": None,
        "serial_reads": 0,       # consecutive single read_file turns
        "turn": 0,
        "bypass": False,         # per-session escape hatch (tool, reasoned)
        "bypass_reason": None,
        "test_runs": [],         # [{command, passed, turn}] observed
        "green_sha": None,       # git HEAD at last passing test run
        "green_turn": None,
        "regress_streak": 0,
        "spec_auto_checked": False,
        "_last_abs_path": None,
        # v0.3 parity
        "rule_counts": {},       # rule_id -> fired count (dose caps)
        "nudges_this_turn": 0,
        "shadow_mode": False,
        "completion_refusals": 0,
        "completed_build": False,
        "completed_review": False,
        "touched_prod": [],
        "touched_tests": [],
        "last_edit_turn": 0,
        "saw_diff_after_edit": False,
        "saw_blackbox_after_edit": False,
        "saw_mutant_after_edit": False,
        "fail_signatures": [],   # normalized failure strings
        "review_tool_calls": 0,
        "review_exec_calls": 0,
        "role": None,            # 'build' | 'review' | None (ambient)
        "env_sheet_sent": False,
        "acted": {},
        "would_have_fired": {},
    }


def _session_id(kwargs: dict[str, Any]) -> Optional[str]:
    """Stable Hermes session key ONLY (conversation_id, then session_id).

    turn_id is per-turn (state would reset every turn); task_id is per
    execute_code script. Returning None makes hooks stateless for that
    call instead of sharing a global bucket.
    """
    for key in ("conversation_id", "session_id"):
        v = kwargs.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _state(sid: Optional[str]) -> Optional[dict[str, Any]]:
    """Return session state, or None if the caller has no stable id."""
    if not sid:
        return None
    with _lock:
        st = _sessions.get(sid)
        if st is None:
            if len(_sessions) >= _MAX_SESSIONS:
                # evict least-recently-touched (dict order ~ insertion;
                # entries are touched on every hook via _touch)
                _sessions.pop(next(iter(_sessions)))
            st = _new_state()
            _sessions[sid] = st
        else:
            # touch: move to end so eviction drops the stalest session
            _sessions[sid] = _sessions.pop(sid)
        return st


_SETTINGS: dict[str, Any] = {}


def _cfg(key: str, default: Any) -> Any:
    v = _SETTINGS.get(key, None)
    return default if v is None else v


def _env_truthy(name: str) -> bool:
    v = os.environ.get(name)
    if v is None:
        return False
    return v.strip().lower() not in ("", "0", "false", "no", "off")


def _disabled(sid: Optional[str] = None) -> bool:
    """Host-level kill switch only (config / env). Per-session bypass is
    checked separately so safety gates can exempt it."""
    if not _cfg("enabled", True):
        return True
    env_name = str(_cfg("bypass_env", "") or "MODULATOR_GUARD_OFF")
    return _env_truthy(env_name)


def _session_bypassed(st: Optional[dict[str, Any]]) -> bool:
    return bool(st and st.get("bypass"))


# ---------------------------------------------------------------------------
# Dose caps, shadow mode, metrics (upstream engine parity)
# ---------------------------------------------------------------------------

# upstream deepseek-official-v2 / isoquant-v2 max_doses per rule id
# (identical doses in both profiles; pathways differ — see README).
_RULE_DOSES: dict[str, int] = {
    "core_build_contract": 1,
    "recover_partial_write": 2,
    "env_fact_sheet": 1,
    "pre_commit_hygiene_check": 2,
    "keep_best_green_checkpoint": 2,
    "structured_junior_protocol": 1,
    "fix_edit_anchor": 3,
    "fix_missing_path": 3,
    "stop_shell_patching": 2,
    "broad_traversal_guard": 2,      # safety block; dose tracked, still blocks
    "stuck_repair_pivot": 2,
    "cold_diff_audit": 1,
    "verification_gate": 1,
    "parallelize_midrun_tools": 2,
    "stop_serial_lookups": 2,
    "review_env_fact_sheet": 1,
    "escalate_demoted_finding": 1,
    "triage_blocking_findings": 1,
    "trace_prod_from_test_flaw": 1,
    "audit_caller_and_producer_seams": 1,
    "verify_review_with_live_probe": 1,
    "parallelize_review_tools": 2,
}


def _shadow(sid: Optional[str] = None, st: Optional[dict[str, Any]] = None) -> bool:
    if _cfg("shadow_mode", False):
        return True
    if _env_truthy("MODULATOR_GUARD_SHADOW"):
        return True
    if st is None and sid:
        with _lock:
            st = _sessions.get(sid)
    return bool(st and st.get("shadow_mode"))


def _can_fire(st: dict[str, Any], rule_id: str) -> bool:
    """Dose cap + per-LLM-turn nudge budget (upstream canFireRule).

    The nudge budget resets in pre_llm_call (once per LLM turn), NOT per
    tool call — batched parallel tool calls share one budget. Block gates
    call _can_fire with nudge=False accounting via _mark_fired(..., nudge=
    False); they still honor the dose cap for telemetry but a capped block
    still blocks (safety > budget) — see _block_or_shadow.
    """
    if not _cfg("dose_caps", True):
        return True
    cap = _RULE_DOSES.get(rule_id, 99)
    if int(st.get("rule_counts", {}).get(rule_id, 0)) >= cap:
        return False
    max_per_turn = _cfg("max_nudges_per_turn", 2)
    max_per_turn = int(max_per_turn) if isinstance(max_per_turn, (int, float)) else 2
    if int(st.get("nudges_this_turn") or 0) >= max_per_turn:
        return False
    return True


def _mark_fired(st: dict[str, Any], rule_id: str, *, nudge: bool = True) -> None:
    counts = st.setdefault("rule_counts", {})
    counts[rule_id] = int(counts.get(rule_id, 0)) + 1
    if nudge:
        st["nudges_this_turn"] = int(st.get("nudges_this_turn") or 0) + 1
    acted = st.setdefault("acted", {})
    acted[rule_id] = int(acted.get(rule_id, 0)) + 1


def _mark_shadow(st: dict[str, Any], rule_id: str) -> None:
    w = st.setdefault("would_have_fired", {})
    w[rule_id] = int(w.get(rule_id, 0)) + 1
    logger.info("modulator-guard shadow: %s would have fired", rule_id)


def _block_or_shadow(st: dict[str, Any], rule_id: str, *, shadow: bool,
                     message: str) -> Optional[dict[str, str]]:
    """Shared block-gate tail: shadow records, else block. Dose caps are
    tracked for telemetry; a capped safety/matrix block still blocks
    (documented: upstream caps nudges, blocks are correctness gates)."""
    if shadow:
        _mark_shadow(st, rule_id)
        return None
    _mark_fired(st, rule_id, nudge=False)
    return {"action": "block", "message": message}


# ---------------------------------------------------------------------------
# Broad traversal refusal (upstream habit-guards broadTraversalRefusal port)
# ---------------------------------------------------------------------------
# Python port of splitCommands/tokenizeShell/commandAndArgs +
# recursiveTargets + isBroadTarget with shlex. Targets are resolved to
# absolute paths against the session repo (or cwd) with ~/$HOME expanded;
# a target is broad if it is /, contains-or-is $HOME, or is a strict
# ancestor of the cwd (upstream containsOrIs + abs !== cwd check).

_RECURSIVE_CMDS = {"find", "fd", "tree", "du", "rg", "ag", "ack", "grep",
                   "egrep", "fgrep", "ls", "rm", "chmod", "chown"}
_SYSTEM_PREFIXES = ("/etc", "/usr", "/var", "/sys", "/proc", "/boot", "/sbin")


def _shell_segments(blob: str) -> list[list[str]]:
    """Split a shell blob on ; && || | (outside quotes approximate via
    shlex per segment) and tokenize each segment. Falls back to [blob]."""
    if not blob:
        return []
    # split on command separators not inside single/double quotes (approx:
    # good enough for guard heuristics; shlex will fail closed to [])
    parts: list[str] = []
    buf = ""
    in_s = in_d = False
    i = 0
    text = blob
    while i < len(text):
        ch = text[i]
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif not in_s and not in_d:
            if text.startswith("&&", i) or text.startswith("||", i):
                parts.append(buf); buf = ""; i += 2; continue
            if ch in ";\n|":
                parts.append(buf); buf = ""; i += 1; continue
        buf += ch
        i += 1
    if buf.strip():
        parts.append(buf)
    segs: list[list[str]] = []
    for p in parts:
        try:
            toks = shlex.split(p, posix=True)
        except ValueError:
            continue
        if toks:
            segs.append(toks)
    return segs


def _recursive_targets(cmd: str, args: list[str]) -> list[str]:
    """Upstream recursiveTargets: positional traversal targets per command."""
    positional = [a for a in args if not a.startswith("-")]
    if cmd in ("find", "fd", "tree", "du"):
        if cmd == "fd":
            sliced = positional[1:2]
            return sliced if sliced else ["."]
        first_opt = next((i for i, a in enumerate(args)
                          if a.startswith("-") and a not in ("-H", "-L", "-P")), -1)
        before = (args if first_opt < 0 else args[:first_opt])
        before = [a for a in before if not a.startswith("-")]
        return before if before else ["."]
    if cmd in ("rg", "ag", "ack"):
        has_pattern = any(a in ("-e", "--regexp", "-f", "--file")
                          or a.startswith("--regexp=") for a in args)
        targets = positional if has_pattern else positional[1:]
        return targets if targets else ["."]
    if cmd in ("grep", "egrep", "fgrep"):
        recursive = any(a == "--recursive" or a == "--dereference-recursive"
                        or re.fullmatch(r"-[a-zA-Z]*[rR]", a or "") for a in args)
        if not recursive:
            return []
        targets = positional[1:]
        return targets if targets else ["."]
    if cmd == "ls":
        recursive = any(a == "--recursive" or re.fullmatch(r"-[a-zA-Z]*R", a or "")
                        for a in args)
        return (positional if positional else ["."]) if recursive else []
    if cmd in ("rm", "chmod", "chown"):
        recursive = any(re.fullmatch(r"-[a-zA-Z]*[rRfR]", a or "") for a in args) or (
            cmd == "rm" and any(a in ("-rf", "-fr", "-r", "-f") for a in args))
        if cmd == "rm" and not any("r" in a[1:] for a in args if a.startswith("-")):
            return []
        if cmd in ("chmod", "chown") and not any("R" in a for a in args if a.startswith("-")):
            return []
        return positional
    return []


def _resolve_target(t: str, cwd: Path, home: Path) -> Optional[Path]:
    """Expand ~, $HOME/${HOME}, $PWD, $HOME-ish vars, then resolve.
    Unresolvable $-bearing targets (unknown vars) return None (fail open
    for exotic vars; $HOME/$PWD are always resolvable)."""
    if not t:
        return None
    t2 = t.strip().strip("'\"")
    # trailing glob on a directory target: strip /* suffix for resolution
    # (/*, /home/* -> /, /home) so root/home globs resolve broadly.
    if t2.endswith("/*"):
        t2 = t2[:-2] or "/"
    # expand known vars
    t2 = t2.replace("${HOME}", str(home)).replace("$HOME", str(home))
    t2 = t2.replace("${PWD}", str(cwd)).replace("$PWD", str(cwd))
    if "$" in t2:
        # unknown variable: expand what we can via os.path, else give up
        expanded = os.path.expandvars(t2)
        if "$" in expanded:
            return None
        t2 = expanded
    if t2 == "~":
        t2 = str(home)
    elif t2.startswith("~/"):
        t2 = str(home / t2[2:])
    p = Path(t2)
    if not p.is_absolute():
        p = cwd / p
    try:
        return p.resolve()
    except Exception:  # noqa: BLE001
        return p


_WRAPPER_CMDS = {"sudo", "env", "timeout", "nice", "nohup", "xargs", "stdbuf"}


def _unwrap_command(toks: list[str]) -> tuple[str, list[str]]:
    """Strip leading env assignments + wrappers (sudo/env/timeout/nice/
    nohup/xargs, with their args) to find the real command. Returns
    (cmd, args) or ('', []). Review fix: `sudo rm -rf /`,
    `FOO=1 timeout 5 rm -rf /` must not evade the traversal gate."""
    idx = 0
    n = len(toks)
    while idx < n:
        tok = toks[idx]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", tok):
            idx += 1
            continue
        name = Path(tok).name
        if name in _WRAPPER_CMDS:
            idx += 1
            # skip wrapper flags/args
            if name == "env":
                while idx < n and (toks[idx].startswith("-")
                                   or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", toks[idx])):
                    idx += 1
            elif name == "timeout":
                # timeout [flags] DURATION cmd...
                while idx < n and toks[idx].startswith("-"):
                    idx += 1
                if idx < n:
                    idx += 1  # the duration token
            elif name == "sudo":
                while idx < n and toks[idx].startswith("-"):
                    idx += 1
                    # -u user / -g group take a value
                    if idx >= 2 and toks[idx - 1] in ("-u", "-g", "-h", "-p") and idx < n:
                        idx += 1
            elif name == "xargs":
                while idx < n and toks[idx].startswith("-"):
                    idx += 1
            continue
        break
    if idx >= n:
        return "", []
    return Path(toks[idx]).name, toks[idx + 1:]


def _is_broad_target(abs_t: Path, cwd: Path, home: Path) -> bool:
    """Upstream isBroadTarget (habit-guards.mjs:427-430):
    abs === '/' || containsOrIs(abs, home) || (abs !== cwd && containsOrIs(abs, cwd)).

    containsOrIs(abs, home) means the TARGET contains-or-is home — i.e.
    target is home itself or an ANCESTOR of home. It does NOT mean target
    is inside home (that would flag every in-home repo path — the
    reviewers' `rm -rf build/cache` false positive). Same for cwd: only
    strict ancestors of cwd count, never cwd itself or anything inside it.
    """
    if str(abs_t) == "/":
        return True
    try:
        home_r = home.resolve()
        cwd_r = cwd.resolve()
    except Exception:  # noqa: BLE001
        home_r, cwd_r = home, cwd
    def _contains_or_is(ancestor: Path, target: Path) -> bool:
        # True iff `target` is inside-or-equal `ancestor`.
        try:
            target.relative_to(ancestor)
            return True
        except ValueError:
            return False
    # target contains-or-is home  ->  home is inside-or-equal target
    if _contains_or_is(abs_t, home_r):
        return True
    # target is a strict ancestor of cwd (not cwd itself)
    if abs_t != cwd_r and _contains_or_is(abs_t, cwd_r):
        return True
    return False


def _broad_traversal_reason(blob: str, repo_root: Optional[str] = None) -> Optional[str]:
    """Tokenized port of broadTraversalRefusal. Scans parsed shell segments
    only (not Python literals in execute_code comments), resolves targets
    against the session repo/cwd with ~ expanded."""
    if not blob:
        return None
    cwd = Path(repo_root) if repo_root else Path.cwd()
    try:
        cwd = cwd.resolve()
    except Exception:  # noqa: BLE001
        pass
    home = Path.home()
    # redirect-to-system-dir check (writes, not traversal): exempt /dev/null etc.
    _SAFE_REDIR = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/fd/")
    for hit in re.finditer(r">>?\s*([^\s;|&]+)", blob):
        target = hit.group(1).strip("'\"")
        if target.startswith(_SAFE_REDIR) or target.startswith("/tmp") or \
                target.startswith("/var/tmp"):
            continue
        if target.startswith(_SYSTEM_PREFIXES):
            return f"write redirect to system path {target!r}"
    for toks in _shell_segments(blob):
        if not toks:
            continue
        cmd, args = _unwrap_command(toks)
        if cmd not in _RECURSIVE_CMDS:
            continue
        for t in _recursive_targets(cmd, args):
            abs_t = _resolve_target(t, cwd, home)
            if abs_t is None:
                # unresolved $VAR target: fail closed for destructive cmds
                if cmd in ("rm", "chmod", "chown") and "$" in t:
                    return f"broad recursive traversal of {t!r} (unresolved variable target)"
                continue
            if _is_broad_target(abs_t, cwd, home):
                return f"broad recursive traversal of {t!r} (resolves to {abs_t})"
            if cmd in ("rm", "chmod", "chown") and str(abs_t).startswith(_SYSTEM_PREFIXES):
                return f"recursive {cmd} on system path {abs_t}"
    return None


# ---------------------------------------------------------------------------
# Test-run observation, green checkpoint, spec scan (skipped-item fixes)
# ---------------------------------------------------------------------------

# Upstream habit-guards TEST_CMD_RE / UNIT_TEST_CMD_RE, adapted: allow
# `cd x && npm test`, env prefixes, npx, python -m unittest, bash test.sh,
# and timeout/time wrappers (upstream shell-command.mjs, 2ee0ff4).
_TEST_CMD_RE = re.compile(
    r"(?:^|[;&|\n]\s*)(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"
    r"(?:g?timeout\s+(?:\S+\s+)*\d+(?:\.\d+)?[smhd]?\s+|time\s+)?"
    r"(?:node\s+(?:[^;\n|&]*--test\b|[^;\n|&]*\.(?:test|spec)\.[A-Za-z0-9]+)"
    r"|npm\s+(?:run\s+)?test\b|pnpm\s+(?:run\s+)?test\b|yarn\s+(?:run\s+)?test\b"
    r"|bun\s+test\b|vitest\b|jest\b|pytest\b"
    r"|python3?\s+-m\s+(?:pytest|unittest)\b"
    r"|python3?\s+\S*test\S*\.py\b"
    r"|cargo\s+test\b|mix\s+test\b|go\s+test\b|rspec\b|make\s+test\b"
    r"|npx\s+(?:vitest|jest)\b)"
)


def _looks_like_test_run(blob: str) -> Optional[str]:
    m = _TEST_CMD_RE.search(blob or "")
    if not m:
        return None
    matched = m.group(0).strip()
    # Fail-closed wrapper gate (review consensus): a timeout/time wrapper
    # that does not fully unwrap (unknown options, --help/-h, missing
    # duration) never counts as a test run — `timeout --help npm test`
    # exits 0 without running tests (upstream 2ee0ff4).
    low = matched.lower()
    if "timeout" in low or low.startswith("time "):
        unwrapped = _strip_time_wrappers(" ".join(matched.split()))
        if "timeout" in unwrapped.lower() and "npm" not in unwrapped.split(" ", 1)[0]:
            # wrapper survived but the underlying command is a test runner:
            # only accept when unwrapping actually consumed the wrapper.
            if unwrapped == " ".join(matched.split()):
                return None
    return matched


# Shell operators that mask a failing test's exit code (`pytest || true`,
# `pytest; echo done`, `pytest | tee log`): a run containing them can never
# be recorded as passing for certify/verification purposes.
_MASKING_OP_RE = re.compile(r"(?:\|\||[;|](?!\|))\s*\S")


def _command_masks_failure(blob: str) -> bool:
    """True if blob chains the test command to a follow-up that can hide
    its failure (`|| true`, `; ...`, `| ...`, `&& ...` variants). `&&` is
    safe (failure short-circuits the chain); `||`, `;`, `|` are not."""
    return bool(_MASKING_OP_RE.search(blob or ""))


def _strip_time_wrappers(c: str) -> str:
    """Strip leading `time`/`timeout [-k/-s/--flags] <duration>` wrappers,
    keeping env assignments. Upstream `shell-command.mjs` unwrapCommand
    (2ee0ff4): `timeout 60 npm test` and `npm test` are the same check.
    Unknown timeout options are left in place (fail closed: no match)."""
    duration = r"(?:\d+\.?\d*|\.\d+)[smhd]?"
    # env assignments prefix: preserve them while unwrapping
    env = ""
    m = re.match(r"^((?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*)", c)
    if m:
        env, c = m.group(1), c[m.end():]
    for _ in range(4):
        if re.match(r"^time\s+", c):
            c = re.sub(r"^time\s+", "", c); continue
        m2 = re.match(r"^(?:timeout|gtimeout)\b(.*)$", c)
        if not m2:
            break
        rest = m2.group(1)
        # consume known-benign flags; stop at `--`
        while True:
            rest = rest.lstrip()
            fm = re.match(r"^(--kill-after=\S+|--signal=\S+|-k\S+|-s\S+|--kill-after|--signal|--verbose|--foreground|--preserve-status|-v)\s+", rest)
            if fm:
                flag = fm.group(1)
                if flag in ("--kill-after", "--signal"):
                    new_rest = re.sub(r"^\S+\s+\S+\s+", "", rest, count=1)
                    if new_rest == rest:  # flag+value are the whole command: stop
                        break
                    rest = new_rest
                else:
                    rest = rest[fm.end():]
                continue
            if rest.startswith("-- "):
                rest = rest[3:]; break
            break
        dm = re.match(r"^" + duration + r"\s+(.+)$", rest)
        if not dm:
            break  # unknown option or no duration: leave wrapper (no match)
        c = dm.group(1)
    return (env + c).strip()


def _norm_command(cmd: str) -> str:
    """Normalize a command for exact matching: collapse whitespace, strip
    leading env assignments and `cd ... &&` prefixes, drop trailing args
    beyond the test token? No — exact full command after normalization of
    whitespace + env/cd stripping. Cross-check requires equality.
    Leading `time`/`timeout <dur>` wrappers are also stripped (upstream
    shell-command.mjs, 2ee0ff4) so wrapped and bare runs match."""
    c = " ".join((cmd or "").split())
    c = re.sub(r"^cd\s+\S+\s*(?:&&|;)\s*", "", c)
    while True:
        m = re.match(r"^[A-Za-z_][A-Za-z0-9_]*=\S+\s+", c)
        if not m:
            break
        c = c[m.end():]
    return _strip_time_wrappers(c).strip()


def _command_matches(claimed: str, observed: str) -> bool:
    """Exact normalized-command equality (review fix: no substring, no
    test-token-only fallback — `npm` must not match observed `npm test`)."""
    n_c, n_o = _norm_command(claimed), _norm_command(observed)
    if not n_c or not n_o:
        return False
    return n_c == n_o


def _result_passed(kwargs: dict[str, Any]) -> bool:
    """FAIL-CLOSED pass detection: error/failure evidence wins over any
    success signal. Order: (1) explicit error/exception in dict or failing
    text markers -> False; (2) any present exit_code/returncode decides
    (nonzero -> False even if status ok); (3) status ok/success only when
    no contradicting payload evidence exists."""
    result = kwargs.get("result")
    # (1) hard error evidence anywhere wins
    if isinstance(result, dict):
        if result.get("error") or result.get("exception") or result.get("traceback"):
            return False
    if isinstance(result, str):
        low0 = result.lower()
        if "traceback" in low0 or "assertionerror" in low0 or "command failed" in low0:
            return False
    # (2) present exit code decides, over status
    code: Any = None
    if isinstance(result, dict):
        for key in ("exit_code", "returncode", "exitCode", "code"):
            v = result.get(key)
            if isinstance(v, int) and not isinstance(v, bool):
                code = v
                break
            if isinstance(v, str) and v.strip().lstrip("-").isdigit():
                code = int(v.strip())
                break
    elif isinstance(result, str):
        m = re.search(r'"(?:exit_code|returncode)"\s*:\s*(-?\d+)', result)
        if m:
            code = int(m.group(1))
    if code is not None:
        return code == 0
    # (3) status success only with no contradicting payload
    status = str(kwargs.get("status") or "").strip().lower()
    if status in ("ok", "success", "succeeded", "pass", "passed"):
        return True
    if status:
        return False
    if isinstance(result, dict):
        if result.get("ok") is True or result.get("success") is True:
            return True
        return False
    return False


def _git(cwd: Optional[str], *argv: str, timeout: float = 6) -> tuple[bool, str, int]:
    """Run git, return (ok, combined_output, returncode). Callers that need
    diff --check semantics use the returncode (0 clean, 2 findings)."""
    try:
        out = subprocess.run(["git", *argv], cwd=cwd or None,
                             capture_output=True, text=True, timeout=timeout)
        return out.returncode == 0, (out.stdout or "") + (out.stderr or ""), out.returncode
    except Exception:  # noqa: BLE001
        return False, "", -1


def _git_head(cwd: Optional[str] = None) -> Optional[str]:
    ok, out, _ = _git(cwd, "rev-parse", "HEAD")
    if ok:
        return out.strip()[:12] or None
    return None


def _diff_stat_since(sha: str, cwd: Optional[str] = None) -> str:
    ok, out, _ = _git(cwd, "diff", "--stat", sha)
    if ok:
        lines = [l for l in out.splitlines() if l.strip()]
        return lines[-1].strip()[:160] if lines else "(no diff)"
    return "(diff unavailable)"


def _auto_detect_spec(st: dict[str, Any], kwargs: Optional[dict[str, Any]] = None) -> None:
    """Scan cwd (+ parent dirs, + the edit's path ancestors when given) for
    spec.md files; arm the matrix gate if a medium/hard spec is present
    (>=4000 chars AND >=5 REQs — upstream shouldActivateJuniorProtocol).
    Runs once per session, on first hook entry. Also seeds repo_root."""
    if st.get("spec_auto_checked"):
        return
    st["spec_auto_checked"] = True
    roots: list[Path] = []
    try:
        cwd = Path.cwd().resolve()
        roots.append(cwd)
        for parent in list(cwd.parents)[:6]:
            roots.append(parent)
    except Exception:  # noqa: BLE001
        pass
    edit_path = ""
    if kwargs:
        args = kwargs.get("args") if isinstance(kwargs.get("args"), dict) else {}
        edit_path = str(args.get("path") or "")
    extra_roots: list[Path] = []
    for cand_s in (edit_path, str(st.get("_last_abs_path") or "")):
        if not cand_s:
            continue
        try:
            pp = Path(cand_s)
            candidates: list[Path] = []
            if pp.is_absolute():
                candidates.append(pp)
            else:
                for root in list(roots):
                    candidates.append(root / pp)
                for base in (Path.home() / ".hermes/cache/scratch",
                             Path.home() / "projects", Path.home()):
                    try:
                        for hit in base.glob("*/" + cand_s):
                            candidates.append(hit)
                        for hit in base.glob("*/*/" + cand_s):
                            candidates.append(hit)
                    except Exception:  # noqa: BLE001
                        pass
            for cand in candidates:
                try:
                    cres = cand.resolve()
                except Exception:  # noqa: BLE001
                    cres = cand
                if st.get("repo_root") is None and cres.is_file():
                    st["repo_root"] = str(cres.parent)
                for parent in list(cres.parents)[:8]:
                    if parent not in roots and parent not in extra_roots:
                        extra_roots.append(parent)
        except Exception:  # noqa: BLE001
            pass
    roots.extend(extra_roots)
    seen: set[str] = set()
    for root in roots:
        hits: list[Path] = []
        try:
            if (root / "spec.md").is_file():
                hits.append(root / "spec.md")
            for pat in (".modulator/specs/*/spec.md", "specs/*/spec.md"):
                hits.extend(sorted(root.glob(pat))[:5])
        except Exception:  # noqa: BLE001
            continue
        for p in hits:
            key = str(p)
            if key in seen:
                continue
            seen.add(key)
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                continue
            if _is_medium_hard_spec(text):
                st["spec_seen"] = True
                st["spec_path"] = str(p)
                st["spec_reqs"] = len(_RE_REQ.findall(text))
                st["spec_chars"] = len(text)
                if st.get("repo_root") is None:
                    st["repo_root"] = str(p.parent)
                return


def _observe_repo_root(st: dict[str, Any], kwargs: dict[str, Any]) -> None:
    """Resolve + store the per-session repo/workdir from tool args.

    Sources, in order: args.workdir (terminal), args.path ancestors via
    _last_abs_path harvest, test-run cwd hints, resolved edit paths.
    Stored root scopes ALL git/hygiene/cold-diff calls.
    """
    if st.get("repo_root"):
        return
    args = kwargs.get("args") if isinstance(kwargs.get("args"), dict) else {}
    wd = args.get("workdir") or args.get("cwd")
    if isinstance(wd, str) and wd.strip():
        try:
            st["repo_root"] = str(Path(wd).resolve())
            return
        except Exception:  # noqa: BLE001
            pass
    p = str(args.get("path") or "")
    if p:
        pp = Path(p)
        cand = pp if pp.is_absolute() else (Path.cwd() / pp)
        try:
            cres = cand.resolve()
            # walk up to a git root if present, else the file's dir
            cur: Optional[Path] = cres.parent if cres.suffix else cres
            for _ in range(8):
                if cur is None:
                    break
                if (cur / ".git").exists():
                    st["repo_root"] = str(cur)
                    return
                cur = cur.parent
            st["repo_root"] = str((cres.parent if cres.suffix else cres).resolve())
        except Exception:  # noqa: BLE001
            pass


def _certify_cross_check(st: dict[str, Any], verified: list) -> list[str]:
    """Return req_ids whose 'verified + last_run_passed' claim is NOT backed.

    Backing requires: an observed passing run with an EXACT normalized-
    command match AND run.turn > last_edit_turn (no pre-edit runs certify
    post-edit code). Also requires `self_review` flags (upstream
    validateDoneCertification) — checked by the caller merge below.
    """
    runs = st.get("test_runs") or []
    last_edit = int(st.get("last_edit_turn") or 0)
    unverified: list[str] = []
    for v in verified:
        if not isinstance(v, dict):
            continue
        if v.get("status") != "verified" or not v.get("last_run_passed"):
            continue
        cmd = str(v.get("last_run_command") or "").strip()
        rid = str(v.get("req_id") or "?")
        if not cmd:
            unverified.append(rid)
            continue
        if _command_masks_failure(cmd):
            unverified.append(rid)
            continue
        matched = False
        for run in runs:
            if not run.get("passed"):
                continue
            if int(run.get("turn") or 0) <= last_edit:
                continue
            if _command_matches(cmd, str(run.get("command") or "")):
                matched = True
                break
        if not matched:
            unverified.append(rid)
    return unverified


# ---------------------------------------------------------------------------
# Shell-patch detection (stop_shell_patching)
# upstream INLINE_SHELL_PATCH_RE (habit-guards.mjs:42-53) + redirect rules,
# with the documented false-positive fixes: no read_text, /tmp + /dev/null
# exempt, source-token requirement for sed/perl (no unconditional fallback),
# write_bytes/open-mode/.write coverage, tee/awk/ruby/node -e writers.
# ---------------------------------------------------------------------------

_SOURCE_EXT = r"(?:mjs|cjs|js|ts|tsx|jsx|rs|ex|exs|py|go|html|css|json|toml|md|java|c|cc|cpp|h|hpp|cs|rb|php|swift|kt|scala|sh|bash|zsh|yml|yaml|sql|lua|pl|pm|r|jl|vue|svelte|txt)"
_SOURCE_EXTS = {
    ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".java", ".c", ".cc", ".cpp",
    ".h", ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".swift", ".kt", ".scala",
    ".sh", ".bash", ".zsh", ".yml", ".yaml", ".toml", ".json", ".md", ".txt",
    ".html", ".css", ".sql", ".lua", ".pl", ".pm", ".r", ".jl", ".vue", ".svelte",
}

_RE_SED = re.compile(r"\bsed\s+-[a-zA-Z]*i\b")
_RE_SED_TOKEN = re.compile(r"[^\s;|&]*\." + _SOURCE_EXT + r"\b")
_RE_REDIR = re.compile(r"(?<![\w.])([0-9]*>>?)\s*([^\s;|&]+)")
_RE_PERL = re.compile(r"\bperl\s+-[a-zA-Z]*i\b")
_RE_RUBY = re.compile(r"\bruby\s+-[a-zA-Z]*i\b")
_RE_AWK = re.compile(r"\bawk\s+-i\s+inplace\b")
_RE_TEE = re.compile(r"\btee\s+(?:-a\s+)?(?!/dev/null\b|/tmp/)[^\s;|&]+\." + _SOURCE_EXT + r"\b")
_RE_CAT_HEREDOC = re.compile(
    r"\bcat\s+(?:<<[^\n]+>\s*(?!/dev/null\b|/tmp/)[^\s;|&]+\." + _SOURCE_EXT + r"\b"
    r"|>\s*(?!/dev/null\b|/tmp/)[^\s;|&]+\." + _SOURCE_EXT + r"\b\s+<<)")
# inline python/node writers: writeFileSync/writeFile/write_text/write_bytes/
# writelines/open(...,'w'|'a')/os.write/shutil.copyfile — require a source
# target token nearby (no unconditional fallback).
_RE_PYWRITE = re.compile(
    r"(?:writeFileSync\s*\(|writeFile\s*\(|\.\s*write_text\s*\(|\.\s*write_bytes\s*\(|"
    r"writelines\s*\(|os\.write\s*\(|shutil\.copyfile\s*\(|"
    r"open\s*\([^)]*['\"][wa][btx+]?['\"])")
_RE_TOUCH = re.compile(r"\btouch\s+([^\s;|&]+)")

_EXEMPT_MARKERS = (
    "modulator-guard:allow-shell-patch",
    "MODULATOR_GUARD_ALLOW",
)
_EXEMPT_DIRS = ("node_modules/", ".git/", "__pycache__/", "dist/", "build/")
_SAFE_OUTPUT_DIRS = ("/tmp/", "/var/tmp/", "/dev/null", "/dev/stdout", "/dev/stderr")


def _is_source(path: str) -> bool:
    base = path.strip().strip("'\"")
    if any(part in base for part in _EXEMPT_DIRS):
        return False
    lowered = base.lower()
    if lowered.startswith(_SAFE_OUTPUT_DIRS):
        return False
    ext = Path(base).suffix.lower()
    return ext in _SOURCE_EXTS


# Docs/data extensions: treated as source ONLY for in-place editors and
# explicit writers, never for bare redirects (pytest > test-results.txt,
# coverage > coverage.json, git log > changes.md are legitimate outputs).
_DOC_EXTS = frozenset({".txt", ".md", ".json", ".yml", ".yaml", ".toml"})


def _strip_heredoc_bodies(command: str) -> str:
    """Blank heredoc bodies so quoted text inside them (e.g. a python -c
    string mentioning `cat > x.py`) cannot trip the cat-heredoc gate.
    Keeps the opener line (`cat > file <<EOF`) intact."""
    out: list[str] = []
    lines = command.splitlines()
    delim: Optional[str] = None
    for line in lines:
        if delim is None:
            out.append(line)
            m = re.search(r"<<-?\s*['\"]?(\w+)['\"]?", line)
            if m and re.search(r"\bcat\b|>\s*\S+\s*<<|<<\s*['\"]?\w+", line):
                delim = m.group(1)
            continue
        if line.strip() == delim:
            delim = None
            out.append(line)
        # body lines dropped
    return "\n".join(out)


def _shell_patch_reason(command: str) -> Optional[str]:
    """Return a reason if command looks like it writes a source file via shell.

    Exempt: /tmp, /dev/null, /var/tmp outputs; marker bypass. Bare
    redirects only trip on code extensions (not .txt/.md/.json outputs);
    in-place editors and explicit writers still cover docs/data.
    Heredoc bodies are stripped before the cat-heredoc check.
    """
    if any(m in command for m in _EXEMPT_MARKERS):
        return None
    command = _strip_heredoc_bodies(command)
    m = _RE_CAT_HEREDOC.search(command)
    if m:
        return "heredoc cat redirect writes a source file"
    # tee with source target
    m = _RE_TEE.search(command)
    if m:
        return f"tee writes {m.group(0).strip()[:80]}"
    # generic redirects: code extensions only (docs/data outputs allowed);
    # fd-prefixed forms (`1>`, `2>>`) count too.
    for hit in _RE_REDIR.finditer(command):
        target = hit.group(2)
        if target.startswith(">") or target.startswith(_SAFE_OUTPUT_DIRS):
            continue
        if _is_source(target) and Path(target).suffix.lower() not in _DOC_EXTS:
            return f"redirect writes {target} (append={'>>' in hit.group(1)})"
    # in-place editors: require a source token (no unconditional fallback)
    for pat, label in ((_RE_SED, "sed -i"), (_RE_PERL, "perl -pi"),
                       (_RE_RUBY, "ruby -i"), (_RE_AWK, "awk -i inplace")):
        m = pat.search(command)
        if m:
            tail = command[m.start():m.start() + 600]
            hit = _RE_SED_TOKEN.search(tail)
            if hit and _is_source(hit.group(0)):
                return f"{label} edits {hit.group(0)}"
            # in-place editor with no source token: still a patch attempt
            # on an unknown file — block only if a path-like token exists.
            tok = re.search(r"(?:^|\s)([^\s;|&]+\.[A-Za-z0-9]{1,5})\b", tail)
            if tok and tok.group(1) not in ("/dev/null",):
                return f"{label} in-place edit"
    # cp/mv into a source target
    m2 = re.search(r"\b(?:cp|mv)\s+(?:-\w+\s+)*\S+\s+(\S+)", command)
    if m2 and _is_source(m2.group(1)):
        return f"cp/mv writes {m2.group(1)}"
    # inline python/node file writers (source token required nearby)
    m = _RE_PYWRITE.search(command)
    if m:
        for tok in re.findall(r"['\"]([\w./\-]+\.[A-Za-z0-9]{1,5})['\"]", command):
            if _is_source(tok):
                return f"inline writer writes {tok}"
        # writer present but no source path token: check Path('...')/open('...')
        for tok in re.findall(r"(?:Path|open)\s*\(\s*['\"]([^'\"]+)['\"]", command):
            if _is_source(tok):
                return f"inline writer writes {tok}"
        # writer present but no source path token: allow (no-token writers
        # like open('/tmp/x.log','w') or open('out.log','w') are outputs,
        # not patches — review consensus over the old block-by-default).
        return None
    m = _RE_TOUCH.search(command)
    if m and _is_source(m.group(1)):
        return f"touch creates {m.group(1)}"
    return None


def _command_blob(tool_name: str, args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    if tool_name in ("terminal",):
        return str(args.get("command") or "")
    if tool_name in ("execute_code",):
        return str(args.get("code") or "")
    return ""


# ---------------------------------------------------------------------------
# Spec detection (structured_junior_protocol)
# ---------------------------------------------------------------------------

_RE_REQ = re.compile(r"(?m)^#{2,4}\s*REQ-\d+\b")
_RE_ACCEPT = re.compile(r"(?im)^#{1,4}\s*Acceptance")
# "Acceptance & Verification" and "Verification commands" both count:
# specs in the wild use either heading style.
_RE_VERIFY = re.compile(r"(?im)^#{1,4}\s*.*Verification")


def _looks_like_spec(text: str) -> bool:
    """Upstream shouldActivateJuniorProtocol shape: 5+ REQs + Acceptance +
    Verification sections. The 4000-char medium/hard threshold is applied
    by _is_medium_hard_spec at arming points (both read and auto-detect)."""
    if not text:
        return False
    reqs = len(_RE_REQ.findall(text))
    return reqs >= 5 and bool(_RE_ACCEPT.search(text)) and bool(_RE_VERIFY.search(text))


def _spec_stats(text: str) -> dict[str, Any]:
    sections = len(re.findall(r"(?m)^#{1,3}\s+\S", text or ""))
    return {"chars": len(text or ""), "reqs": len(_RE_REQ.findall(text or "")),
            "sections": sections}


def _is_medium_hard_spec(text: str) -> bool:
    """Medium/hard spec: >=4000 chars AND >=5 REQs AND spec shape
    (Acceptance + Verification sections). A bare 4000-char doc with
    ## REQ-n headings (CHANGELOG) must not arm the gate (consensus)."""
    if not _looks_like_spec(text):
        return False
    s = _spec_stats(text)
    return s["chars"] >= 4000 and s["reqs"] >= 5


def _is_test_path(path: str) -> bool:
    low = (path or "").lower().replace("\\", "/")
    name = Path(path).name.lower()
    parts = [p for p in low.split("/") if p]
    return ("tests" in parts or "__tests__" in parts
            or name.startswith("test_") or name.endswith("_test.py")
            or ".test." in name or ".spec." in name
            or name.endswith("_test.go") or name.endswith("_test.rs"))


def _is_production_edit(tool_name: str, args: Any) -> bool:
    if tool_name in ("patch", "write_file") and isinstance(args, dict):
        path = str(args.get("path") or "")
        if path:
            if _is_test_path(path):
                return False
            if Path(path).name == "spec.md":
                return False
            return _is_source(path)
    return False


def _normalize_failure_signature(text: str) -> str:
    """Upstream normalizeFailureSignature: strip paths/numbers/hex, lower."""
    t = (text or "")[:4000]
    t = re.sub(r"(/[\w./\-]+)", "<path>", t)
    t = re.sub(r"\b0x[0-9a-fA-F]+\b", "<hex>", t)
    t = re.sub(r"\b\d+\b", "<n>", t)
    t = re.sub(r"\s+", " ", t).strip().lower()
    return t[:300]


def _changed_files(cwd: Optional[str] = None) -> list[str]:
    ok, out, _ = _git(cwd, "status", "--porcelain", "--untracked-files=all")
    files: list[str] = []
    if ok:
        for line in out.splitlines():
            # porcelain v1: XY<space>path... ; untracked is "?? path"
            if len(line) > 3:
                f = line[3:].strip()
                if " -> " in f:
                    f = f.split(" -> ")[-1]
                files.append(f)
            elif len(line) > 2:
                f = line[2:].strip()
                if f:
                    files.append(f)
    return files


def _inspect_hygiene(cwd: Optional[str] = None) -> list[str]:
    """Upstream inspectPreCommitHygiene (subset): git diff --check
    (exit-2 aware), untracked whitespace scan, syntax compile for touched
    .py, warning-suppression additions, stray tmp files."""
    issues: list[str] = []
    root = cwd or str(Path.cwd())
    # `git diff --check HEAD` exits 2 when findings exist — branch on
    # output presence, not on ok (review fix). Skip when HEAD doesn't
    # exist yet (empty repo): git's own complaint is not a hygiene issue.
    _has_head = _git_head(root) is not None
    for argv, label in ((("diff", "--check", "HEAD"), "diff-check"),
                        (("diff", "--cached", "--check"), "staged diff-check")):
        if label == "diff-check" and not _has_head:
            continue
        ok, out, _rc = _git(root, *argv)
        if out.strip() and "ambiguous argument" not in out and "unknown revision" not in out \
                and "unknown option" not in out and "usage:" not in out.splitlines()[0:1]:
            for line in out.splitlines()[:5]:
                if "fatal:" in line or "unknown option" in line or line.startswith("usage:"):
                    continue
                issues.append(f"{label}: {line[:160]}")
    changed = _changed_files(root)
    # Added-line trailing whitespace from the diff itself (not whole-file
    # scans): pre-existing whitespace in a touched file must not block.
    _added_ws: dict[str, int] = {}
    okd, outd, _ = _git(root, "diff", "HEAD")
    if okd:
        cur = ""
        for line in (outd or "").splitlines():
            if line.startswith("+++ "):
                cur = line[4:].strip().lstrip("b/")
            elif line.startswith("+") and not line.startswith("+++") and cur:
                if line[1:].rstrip() != line[1:] and cur not in _added_ws:
                    _added_ws[cur] = 1
    for f in changed:
        full = Path(root) / f if not Path(f).is_absolute() else Path(f)
        if full.suffix == ".py":
            try:
                if full.is_file():
                    compile(full.read_text(encoding="utf-8", errors="replace"), f, "exec")
            except SyntaxError as exc:
                issues.append(f"syntax: {f}: {exc.msg} (line {exc.lineno})")
            except OSError as exc:
                issues.append(f"unreadable: {f}: {exc}")
        # whitespace: text/source files only, added lines only (untracked
        # files have no diff hunks, so scan them whole but capped).
        if full.suffix.lower() in _SOURCE_EXTS and f in _added_ws:
            issues.append(f"trailing whitespace (added): {f}")
        if re.match(r"^(tmp_|scratch_).*\.(py|mjs|js|sh|txt)$", Path(f).name, re.I):
            issues.append(f"stray tmp artifact: {f}")
    ok3, out3, _ = _git(root, "diff", "HEAD")
    if ok3:
        cur = ""
        for line in out3.splitlines():
            if line.startswith("+++ "):
                cur = line[4:].strip().lstrip("b/")
            elif line.startswith("+") and not line.startswith("+++"):
                # the scanner's own source contains these literals; skip it
                if "modulator-guard/__init__.py" in cur:
                    continue
                if re.search(r"eslint-disable|@ts-ignore|@ts-expect-error|#\[allow\(", line):
                    issues.append(f"warning suppression added: {line.strip()[:120]}")
                    break
    return issues[:12]


_REVIEW_EXEC_HINT = re.compile(
    r"(?:^|[\s;&|])(?:node|npm|npx|pnpm|yarn|bun|pytest|python3?|go|cargo|make|tsc|eslint|vitest|jest)\b"
)


def _is_review_execution(blob: str) -> bool:
    """Search anywhere in the blob (review fix: `cd x && npm test` and
    execute_code probes count)."""
    if not blob:
        return False
    if _looks_like_test_run(blob):
        return True
    return bool(_REVIEW_EXEC_HINT.search(blob))


def _truncate_command_for_error(cmd: str, limit: int = 120) -> str:
    """Redact credential-bearing substrings before echoing commands in
    errors (review fix: no verbatim credential echo)."""
    c = " ".join((cmd or "").split())[:limit]
    c = re.sub(r"(://[^:/@\s]+:)[^@/\s]+@", r"\1***@", c)
    c = re.sub(r"(?i)(password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S+",
               r"\1=***", c)
    return c


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

def pre_tool_call(**kwargs: Any) -> Optional[dict[str, str]]:
    try:
        return _pre_tool_call(**kwargs)
    except Exception:  # noqa: BLE001 — a hook must never crash the turn
        logger.debug("modulator-guard pre_tool_call failed", exc_info=True)
        return None


def _pre_tool_call(**kwargs: Any) -> Optional[dict[str, str]]:
    tool_name = str(kwargs.get("tool_name") or "").strip()
    args = kwargs.get("args") if isinstance(kwargs.get("args"), dict) else {}
    if not tool_name:
        return None
    if _disabled():
        return None
    sid = _session_id(kwargs)
    st = _state(sid)
    if st is None:
        return None  # stateless caller: no stable session id
    with _lock:
        shadow = _shadow(sid, st)
        bypassed = _session_bypassed(st)

        _observe_repo_root(st, kwargs)

        # --- broad traversal refusal (upstream safety gate) -----------------
        # NEVER bypassed by the per-session tool (host env only), and NEVER
        # shadowed: rm -rf / must block even in shadow mode (consensus fix
        # over upstream shadow parity — safety beats telemetry).
        if tool_name in ("terminal", "execute_code"):
            blob = _command_blob(tool_name, args)
            reason = _broad_traversal_reason(blob, st.get("repo_root"))
            if reason:
                msg = (
                    f"BLOCKED (modulator-guard safety): {reason} via `{tool_name}`. "
                    "Refused broad recursive traversal. Narrow the target to a "
                    "specific repo path, then retry."
                )
                _mark_fired(st, "broad_traversal_guard", nudge=False)
                return {"action": "block", "message": msg}

        # --- shell-patch gate (bypassable per-session) ----------------------
        if (not bypassed and _cfg("shell_patch_block", True)
                and tool_name in ("terminal", "execute_code")):
            blob = _command_blob(tool_name, args)
            if blob:
                reason = _shell_patch_reason(blob)
                if reason:
                    msg = (
                        f"BLOCKED (modulator-guard shell-patch guard): {reason} via "
                        f"`{tool_name}`. Use the native file tools instead: "
                        "`patch` for edits, `write_file` for new/rewritten files "
                        "(project rule: never patch source through bash heredoc/sed/"
                        "perl/inline writers). If this write is genuinely not source "
                        "(generated file, fixture), add the marker "
                        "`modulator-guard:allow-shell-patch` to the command."
                    )
                    return _block_or_shadow(st, "stop_shell_patching",
                                            shadow=shadow, message=msg)

        # --- spec auto-detection (once per session) + read-based detection --
        _auto_detect_spec(st, kwargs)
        if tool_name in ("read_file", "patch", "write_file") and isinstance(args, dict):
            content = str(args.get("content") or args.get("new_string") or "")
            path = str(args.get("path") or "")
            # Arm ONLY on a medium/hard spec (4000+ chars AND 5+ REQs),
            # on both paths (review fix). A bare spec.md path with tiny
            # content no longer arms.
            if _is_medium_hard_spec(content):
                st["spec_seen"] = True
                st["spec_path"] = path or st.get("spec_path")
                st["spec_reqs"] = len(_RE_REQ.findall(content))
                st["spec_chars"] = len(content)

        # --- junior-protocol matrix gate (bypassable per-session) -----------
        if (not bypassed and _cfg("matrix_block", True) and st.get("spec_seen")
                and not st.get("matrix")):
            if _is_production_edit(tool_name, args):
                msg = (
                    "BLOCKED (modulator-guard junior-protocol gate): this session "
                    "read a medium/hard spec (5+ REQ-* + Acceptance & Verification) "
                    "but no requirements-to-test matrix has been filed yet. Call "
                    "`modulator_guard_matrix` once with one row per REQ-* "
                    "(id, clause, edge/fault cases, planned test file, verification "
                    "command) before the first production edit."
                )
                return _block_or_shadow(st, "structured_junior_protocol",
                                        shadow=shadow, message=msg)
        # --- v2 engine tool_call (COMMON check-and-act atomicity deviation) --
        # post_tool_call cannot prevent the call, so the engine decision runs
        # here. JSON-serializable dict only; Hermes parses it back. Implicit
        # blocking here: the tool never executes when v2 refuses.
        if not bypassed and not shadow and not st.get("v2_disabled"):
            try:
                start_res = _v2_start_if_needed(st, sid)
                if start_res:
                    eng0 = _v2_engine(st, sid)
                    start_msgs = []
                    for a in (start_res.get("actions") or []):
                        if a.get("action_type") == "tell" and a.get("message"):
                            start_msgs.append(str(a["message"]))
                            rid0 = str(a.get("rule_id") or "")
                            if rid0:
                                st.setdefault("acted", {})[rid0] = (
                                    int(st["acted"].get(rid0, 0)) + 1)
                            if eng0 is not None:
                                _v2_report(
                                    eng0, record_id=a.get("record_id"), rule_id=rid0,
                                    status="delivered",
                                    injected_bytes=len(str(a["message"]).encode("utf-8", "ignore")))
                    st["v2_start_note"] = "\n\n".join(start_msgs)
                call_res = _v2_evaluate(
                    st, sid,
                    _v2_call_event(st, sid, tool_name, args,
                                   call_id=kwargs.get("call_id")))
                if call_res:
                    eng = _v2_engine(st, sid)
                    for a in (call_res.get("actions") or []):
                        rid = str(a.get("rule_id") or "")
                        if a.get("action_type") == "refuse":
                            msg = str(a.get("message") or
                                      f"v2 rule {rid} refused this call")
                            if eng is not None:
                                _v2_report(eng, record_id=a.get("record_id"),
                                           rule_id=rid, status="delivered",
                                           injected_bytes=len(msg.encode("utf-8", "ignore")))
                            st.setdefault("acted", {})[rid] = (
                                int(st.get("acted", {}).get(rid, 0)) + 1)
                            return {"action": "block", "message": msg}
                        if a.get("action_type") == "change" and a.get("transform") == "limit_command_time":
                            # change_input=False: cannot rewrite args. Shadow-
                            # report as failed with the reason (fail-closed,
                            # no silent no-op / no silent green).
                            if eng is not None:
                                _v2_report(
                                    eng, record_id=a.get("record_id"), rule_id=rid,
                                    status="failed",
                                    injected_bytes=0,
                                    failure_reason=("Hermes cannot rewrite tool "
                                                    "input (change_input=False)"))
            except Exception as exc:  # noqa: BLE001 — never crash the turn
                logger.debug("modulator-guard v2 pre_tool_call failed: %s", exc)
        return None


def post_tool_call(**kwargs: Any) -> None:
    try:
        _post_tool_call(**kwargs)
    except Exception:  # noqa: BLE001
        logger.debug("modulator-guard post_tool_call failed", exc_info=True)


def _post_tool_call(**kwargs: Any) -> None:
    tool_name = str(kwargs.get("tool_name") or "").strip()
    args = kwargs.get("args") if isinstance(kwargs.get("args"), dict) else {}
    if _disabled():
        return
    sid = _session_id(kwargs)
    st = _state(sid)
    if st is None:
        return
    with _lock:
        st["turn"] = int(st.get("turn") or 0) + 1

        # track serial single-read turns for the batching tip
        if tool_name == "read_file":
            st["serial_reads"] = int(st.get("serial_reads") or 0) + 1
        elif tool_name in ("patch", "write_file"):
            st["serial_reads"] = 0

        _observe_repo_root(st, kwargs)

        if tool_name == "modulator_guard_matrix":
            st["matrix"] = True
        if tool_name == "modulator_guard_bypass":
            st["bypass"] = True
        if tool_name in ("modulator_guard_complete_build",):
            st["completed_build"] = st.get("completed_build") or False
        if tool_name in ("modulator_guard_complete_review",):
            st["completed_review"] = st.get("completed_review") or False

        # --- role + touched-file tracking -----------------------------------
        if tool_name in ("patch", "write_file"):
            p = str(args.get("path") or "")
            if p:
                st["last_edit_turn"] = int(st.get("turn") or 0)
                st["saw_diff_after_edit"] = False
                st["saw_blackbox_after_edit"] = False
                st["saw_mutant_after_edit"] = False
                # later edits invalidate completion/certification (review fix)
                st["completed_build"] = False
                st["completed_review"] = False
                st["certified"] = False
                if _is_test_path(p):
                    if p not in st.setdefault("touched_tests", []):
                        st["touched_tests"].append(p)
                elif _is_source(p):
                    if p not in st.setdefault("touched_prod", []):
                        st["touched_prod"].append(p)
                    st["role"] = st.get("role") or "build"

        # --- review counters (unconditional; role classified at completion) --
        # Count every tool call so ambient review sessions accrue counters
        # even before complete_review sets role=review (review fix).
        st["review_tool_calls"] = int(st.get("review_tool_calls") or 0) + 1
        if tool_name in ("terminal", "execute_code"):
            if _is_review_execution(_command_blob(tool_name, args)):
                st["review_exec_calls"] = int(st.get("review_exec_calls") or 0) + 1
            # observed test runs also count as review executions
            if _looks_like_test_run(_command_blob(tool_name, args)):
                st["review_exec_calls"] = int(st.get("review_exec_calls") or 0) + 1

        # --- verification observations (cold-diff / blackbox / mutant) ------
        if tool_name in ("terminal", "execute_code"):
            blob = _command_blob(tool_name, args)
            low_b = blob.lower()
            if re.search(r"\bgit\s+diff\b", low_b):
                st["saw_diff_after_edit"] = True
            if _looks_like_test_run(blob) is None and re.search(
                    r"\b(curl|wget|httpie|http\s+(get|post))\b", low_b):
                st["saw_blackbox_after_edit"] = True
            if "mutant" in low_b or re.search(r"stryker|mutmut|cosmic-ray", low_b):
                st["saw_mutant_after_edit"] = True

        # --- stuck-repair failure signatures ----------------------------------
        _sig_text = _result_text(kwargs.get("result"))[:4000]
        _status_s = str(kwargs.get("status") or "").strip().lower()
        _failed = _status_s not in ("", "ok", "success") or (
            isinstance(kwargs.get("result"), str)
            and ('"error"' in _sig_text[:2000] or "traceback" in _sig_text.lower()[:2000]
                 or "assertionerror" in _sig_text.lower()[:2000]))
        if _failed and tool_name in ("terminal", "execute_code", "patch", "write_file"):
            sig = _normalize_failure_signature(_sig_text)
            if sig:
                st.setdefault("fail_signatures", []).append(sig)
                if len(st["fail_signatures"]) > 30:
                    st["fail_signatures"] = st["fail_signatures"][-30:]

        # --- observe test runs; maintain green checkpoint -------------------
        _rtext = _result_text(kwargs.get("result"))[:4000]
        _m = re.search(r"(/[\w./\-]+)\s*$", _rtext, re.M)
        if _m and ("." in Path(_m.group(1)).name):
            st["_last_abs_path"] = _m.group(1)

        if tool_name in ("terminal", "execute_code"):
            blob = _command_blob(tool_name, args)
            test_cmd = _looks_like_test_run(blob)
            if test_cmd:
                # masked commands (`pytest || true`) never count as passing
                passed = _result_passed(kwargs) and not _command_masks_failure(blob)
                st.setdefault("test_runs", []).append(
                    {"command": blob.strip()[:300], "passed": passed,
                     "turn": int(st.get("turn") or 0)}
                )
                if len(st["test_runs"]) > 20:
                    st["test_runs"] = st["test_runs"][-20:]
                if passed:
                    st["green_sha"] = _git_head(st.get("repo_root")) or "(no-git)"
                    st["green_turn"] = int(st.get("turn") or 0)
                    st["regress_streak"] = 0
                elif st.get("green_sha"):
                    st["regress_streak"] = int(st.get("regress_streak") or 0) + 1

        if tool_name in ("patch", "write_file"):
            st["edit_count"] = int(st.get("edit_count") or 0) + 1

        result = kwargs.get("result")
        status = str(kwargs.get("status") or "").strip().lower()
        failed = status not in ("", "ok", "success") and status != ""
        if isinstance(result, str):
            low = result.lower()
            failed = failed or ('"error"' in low[:2000] or "error:" in low[:2000])
        elif isinstance(result, dict):
            failed = failed or bool(result.get("error"))
        if tool_name == "patch" and failed:
            path = str(args.get("path") or "?")
            st["patch_failures"][path] = int(st["patch_failures"].get(path, 0)) + 1
        elif tool_name == "patch":
            path = str(args.get("path") or "?")
            st["patch_failures"].pop(path, None)

        # --- v2 engine tool_result (after legacy state; engine independent) -
        if not _session_bypassed(st) and not st.get("v2_disabled"):
            try:
                _v2_start_if_needed(st, sid)
                # Recompute the observed test run for this call (mirrors the
                # legacy block above; engine history accumulates separately).
                matched_test = None
                test_passed = False
                exit_code: Optional[int] = None
                res_blob = _result_text(kwargs.get("result"))
                m_ec = re.search(r'"(?:exit_code|returncode)"\s*:\s*(-?\d+)', res_blob)
                if m_ec:
                    exit_code = int(m_ec.group(1))
                if tool_name in ("terminal", "execute_code"):
                    blob2 = _command_blob(tool_name, args)
                    matched_test = _looks_like_test_run(blob2)
                    if matched_test:
                        test_passed = _result_passed(kwargs) \
                            and not _command_masks_failure(blob2)
                result_res = _v2_evaluate(
                    st, sid,
                    _v2_result_event(st, sid, tool_name, args,
                                     kwargs.get("result"),
                                     is_error=bool(failed),
                                     exit_code=exit_code,
                                     matched_test=matched_test,
                                     test_passed=test_passed))
                if result_res:
                    eng = _v2_engine(st, sid)
                    for a in (result_res.get("actions") or []):
                        rid = str(a.get("rule_id") or "")
                        if a.get("action_type") == "tell" and a.get("message"):
                            st.setdefault("v2_pending_notes", []).append(
                                str(a["message"]))
                            if eng is not None:
                                _v2_report(
                                    eng, record_id=a.get("record_id"), rule_id=rid,
                                    status="delivered",
                                    injected_bytes=len(str(a["message"]).encode("utf-8", "ignore")))
                            st.setdefault("acted", {})[rid] = (
                                int(st.get("acted", {}).get(rid, 0)) + 1)
                        elif a.get("action_type") == "change" and a.get("transform"):
                            # Applied by transform_tool_result on this call.
                            st.setdefault("v2_pending_transforms", []).append(a)
                st["v2_pending_notes"] = (st.get("v2_pending_notes") or [])[-8:]
            except Exception as exc:  # noqa: BLE001
                logger.debug("modulator-guard v2 post_tool_call failed: %s", exc)


def _brace_balance(content: str) -> tuple[int, int, int]:
    """Count {}, (), [] outside strings/comments (rough; # and // comments and
    '...'/\"...\" strings skipped). Returns (brace, paren, bracket) deltas."""
    brace = paren = bracket = 0
    i, n = 0, len(content)
    in_str: Optional[str] = None
    in_line_comment = False
    in_block_comment = False
    while i < n:
        ch = content[i]
        nxt = content[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_str:
            if ch == "\\":
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "#" and (i == 0 or content[i - 1] in "\n\t "):
            in_line_comment = True
            i += 1
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in "'\"`":
            in_str = ch
            i += 1
            continue
        if ch == "{":
            brace += 1
        elif ch == "}":
            brace -= 1
        elif ch == "(":
            paren += 1
        elif ch == ")":
            paren -= 1
        elif ch == "[":
            bracket += 1
        elif ch == "]":
            bracket -= 1
        i += 1
    return brace, paren, bracket


def _truncate_note(result: Any, tool_name: str, args: dict) -> Optional[str]:
    if tool_name != "write_file" or not _cfg("nudge_truncated", True):
        return None
    path = str(args.get("path") or "")
    content = str(args.get("content") or "")
    if len(content) < 120:
        return None
    problems: list[str] = []
    b, p, k = _brace_balance(content)
    if b > 0:
        problems.append(f"{b} unclosed '{{'")
    if p > 0:
        problems.append(f"{p} unclosed '('")
    if k > 0:
        problems.append(f"{k} unclosed '['")
    tail = content[-400:]
    if re.search(r"(?:=|\.\.\.|['\"])\s*$", tail.strip()):
        problems.append("dangling expression at EOF")
    ext = Path(path).suffix.lower()
    detail = ""
    if ext == ".json":
        # Upstream 73bd359: flag truncated JSON, but configs complete apart
        # from comments/trailing commas/BOM are not truncated.
        problem = _json_truncation_problem(content)
        if problem:
            problems.append(problem)
    if ext == ".py":
        try:
            compile(content, path or "<write>", "exec")
        except SyntaxError as exc:  # noqa: BLE001
            problems.append(f"python syntax error: {exc.msg} (line {exc.lineno})")
    elif ext in (".mjs", ".js", ".ts"):
        detail = " run the repo typecheck/lint to confirm syntax"
    err_text = _result_text(result).lower()[:2000]
    tool_err = ("error" in err_text and ('"error"' in err_text or "error:" in err_text))
    if not problems and not tool_err:
        return None
    if not problems and tool_err:
        return (
            f"[modulator-guard partial-write check] {path}: write result reported "
            f"an error.{detail} Re-emit the complete file and re-verify."
        )
    return (
        f"[modulator-guard partial-write check] {path} looks truncated: "
        f"{', '.join(problems)}.{detail} Re-emit the complete file (or close "
        "the block) and re-verify syntax before continuing."
    )


def _jsonc_to_json(source: str) -> str:
    """Blank BOM, // and /* */ comments and trailing commas (positions kept).
    Upstream 73bd359 jsoncToJson. Raises SyntaxError on unterminated block
    comment so incomplete files still read as truncated."""
    src2 = source.replace("^\ufeff", " ", 1) if source.startswith("\ufeff") else source
    if src2 == source and source.startswith("\ufeff"):
        src2 = " " + source[1:]
    out: list[str] = []
    i, n = 0, len(src2)
    in_str = False
    esc = False
    while i < n:
        ch = src2[i]
        nxt = src2[i + 1] if i + 1 < n else ""
        if in_str:
            out.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True; out.append(ch); i += 1; continue
        if ch == "/" and nxt == "/":
            while i < n and src2[i] not in ("\n", "\r"):
                out.append(" "); i += 1
            continue
        if ch == "/" and nxt == "*":
            close = src2.find("*/", i + 2)
            if close == -1:
                raise SyntaxError(f"Unterminated block comment at position {i}")
            end = close + 2
            out.extend(" " if c != "\n" else "\n" for c in src2[i:end])
            i = end
            continue
        out.append(ch); i += 1
    s = "".join(out)
    # trailing commas: blank a comma whose next non-space is } or ] and
    # whose previous non-space is a value terminator (not { [ ,)
    res: list[str] = []
    in_str = False; esc = False
    for j, ch in enumerate(s):
        if in_str:
            res.append(ch)
            if esc: esc = False
            elif ch == "\\": esc = True
            elif ch == '"': in_str = False
            continue
        if ch == '"':
            in_str = True; res.append(ch); continue
        if ch == ",":
            k = j + 1
            while k < len(s) and s[k].isspace(): k += 1
            p = j - 1
            while p >= 0 and s[p].isspace(): p -= 1
            if k < len(s) and s[k] in "}]" and p >= 0 and s[p] not in "[{,":
                res.append(" "); continue
        res.append(ch)
    return "".join(res)


def _json_truncation_problem(content: str) -> Optional[str]:
    """Return a truncated-JSON problem string, or None when the file parses
    (strictly, or as jsonc-complete). Upstream 73bd359 checkJson."""
    try:
        json.loads(content)
        return None
    except Exception:
        pass
    try:
        json.loads(_jsonc_to_json(content))
        return None  # complete apart from jsonc extras: never truncated
    except SyntaxError:
        return "json: unterminated comment"
    except Exception as exc:  # noqa: BLE001
        return f"json parse error: {exc}"


def _result_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    try:
        return json.dumps(result)[:8000]
    except Exception:  # noqa: BLE001
        return str(result)[:8000]


def transform_tool_result(**kwargs: Any) -> Optional[str]:
    try:
        return _transform_tool_result(**kwargs)
    except Exception:  # noqa: BLE001
        logger.debug("modulator-guard transform failed", exc_info=True)
        return None


def _transform_tool_result(**kwargs: Any) -> Optional[str]:
    tool_name = str(kwargs.get("tool_name") or "").strip()
    args = kwargs.get("args") if isinstance(kwargs.get("args"), dict) else {}
    result = kwargs.get("result")
    if _disabled():
        return None
    sid = _session_id(kwargs)
    st = _state(sid)
    if st is None:
        return None
    with _lock:
        if _session_bypassed(st):
            return None
        shadow = _shadow(sid, st)
        text = _result_text(result)
        low = text.lower()
        notes: list[str] = []

        # --- edit anchor nudge -----------------------------------------------
        if _cfg("nudge_anchor", True) and tool_name == "patch" and _can_fire(st, "fix_edit_anchor"):
            path = str(args.get("path") or "")
            fails = int(st.get("patch_failures", {}).get(path, 0))
            if fails >= 2 and ("not found" in low or "match" in low or "error" in low[:1000]):
                if shadow:
                    _mark_shadow(st, "fix_edit_anchor")
                else:
                    _mark_fired(st, "fix_edit_anchor")
                    notes.append(
                        f"[modulator-guard edit anchor] Exact-text mismatch in {path} "
                        f"({fails} failures). Re-read the region and take a larger unique "
                        "anchor (3+ surrounding lines); merge overlapping edits into one."
                    )

        # --- missing path nudge ----------------------------------------------
        if (_cfg("nudge_missing_path", True) and tool_name in ("read_file", "patch", "write_file")
                and _can_fire(st, "fix_missing_path")):
            path = str(args.get("path") or "")
            if path and ("no such file" in low or "not exist" in low or "file not found" in low):
                parent = Path(path).parent
                siblings: list[str] = []
                try:
                    if parent.is_dir():
                        siblings = sorted(p.name for p in parent.iterdir())[:8]
                except Exception:  # noqa: BLE001
                    siblings = []
                hint = f" Nearby: {', '.join(siblings)}." if siblings else ""
                if shadow:
                    _mark_shadow(st, "fix_missing_path")
                else:
                    _mark_fired(st, "fix_missing_path")
                    notes.append(
                        f"[modulator-guard path inventory] {path} does not exist.{hint} "
                        "Use only verified checkout-relative paths."
                    )

        # --- partial write nudge ---------------------------------------------
        if _can_fire(st, "recover_partial_write"):
            n = _truncate_note(result, tool_name, args)
            if n:
                if shadow:
                    _mark_shadow(st, "recover_partial_write")
                else:
                    _mark_fired(st, "recover_partial_write")
                    notes.append(n)

        # --- serial-read batching tip ----------------------------------------
        if tool_name == "read_file" and int(st.get("serial_reads") or 0) >= 4 and _can_fire(st, "parallelize_midrun_tools"):
            if shadow:
                _mark_shadow(st, "parallelize_midrun_tools")
            else:
                _mark_fired(st, "parallelize_midrun_tools")
                notes.append(
                    "[modulator-guard batching tip] Several single-file reads in a row. "
                    "Batch independent reads/searches in one turn (parallel tool calls) "
                    "to cut round-trips."
                )

        # --- green checkpoint regression nudge -------------------------------
        if (_cfg("nudge_green_regression", True) and tool_name in ("terminal", "execute_code")
                and _can_fire(st, "keep_best_green_checkpoint")):
            blob = _command_blob(tool_name, args)
            if _looks_like_test_run(blob):
                streak = int(st.get("regress_streak") or 0)
                sha = st.get("green_sha")
                if streak >= 2 and sha:
                    sha_s = str(sha)
                    diff = ("(not a git repo — checkpoint turn only)"
                            if sha_s == "(no-git)" else _diff_stat_since(sha_s, st.get("repo_root")))
                    if shadow:
                        _mark_shadow(st, "keep_best_green_checkpoint")
                    else:
                        _mark_fired(st, "keep_best_green_checkpoint")
                        notes.append(
                            f"[modulator-guard green checkpoint] {streak} consecutive "
                            f"failing test runs since last green ({sha} at turn "
                            f"{st.get('green_turn')}). Diff since green: {diff} "
                            "Repair or restore the regressed behavior, re-run the "
                            "passing tests, then certify."
                        )

        # --- hygiene nudge after git commit ----------------------------------
        if _cfg("nudge_hygiene", True) and tool_name in ("terminal", "execute_code") and _can_fire(st, "pre_commit_hygiene_check"):
            blob = _command_blob(tool_name, args)
            if re.search(r"\bgit\s+commit\b", blob or ""):
                issues = _inspect_hygiene(st.get("repo_root"))
                if issues:
                    if shadow:
                        _mark_shadow(st, "pre_commit_hygiene_check")
                    else:
                        _mark_fired(st, "pre_commit_hygiene_check")
                        notes.append(
                            "[modulator-guard hygiene check] Detected pre-commit issue: "
                            + "; ".join(issues[:4])
                            + ". Fix defects; preserve intentional/pre-existing files."
                        )

        # --- stuck-repair pivot nudge ----------------------------------------
        if _can_fire(st, "stuck_repair_pivot"):
            sigs = st.get("fail_signatures") or []
            if len(sigs) >= 3 and sigs[-1] and sigs[-1] == sigs[-2] == sigs[-3]:
                if shadow:
                    _mark_shadow(st, "stuck_repair_pivot")
                else:
                    _mark_fired(st, "stuck_repair_pivot")
                    notes.append(
                        "[modulator-guard stuck repair] The same failure signature "
                        "repeated 3x. Pivot: re-read the failing code path, form a new "
                        "hypothesis, and try a structurally different fix instead of "
                        "repeating the last edit."
                    )

        # --- review inspection nudges (seam audit + live probe) --------------
        # Fire when review-shaped: role=review, OR no build role yet and
        # review counters accrued (ambient review). Counters are unconditional.
        if st.get("role") == "review" or (st.get("role") is None and int(st.get("review_tool_calls") or 0) >= 2):
            calls = int(st.get("review_tool_calls") or 0)
            if calls >= 2 and _can_fire(st, "audit_caller_and_producer_seams"):
                if shadow:
                    _mark_shadow(st, "audit_caller_and_producer_seams")
                else:
                    _mark_fired(st, "audit_caller_and_producer_seams")
                    notes.append(
                        "[modulator-guard Review seam audit] Check the changed symbols' "
                        "parent wrappers, callers, and upstream producers. Batch any "
                        "missing reads in one turn. Look for shared wrappers that "
                        "expose extra actions or drop producer fields."
                    )
            if calls >= 4 and int(st.get("review_exec_calls") or 0) == 0 and _can_fire(st, "verify_review_with_live_probe"):
                if shadow:
                    _mark_shadow(st, "verify_review_with_live_probe")
                else:
                    _mark_fired(st, "verify_review_with_live_probe")
                    notes.append(
                        "[modulator-guard Review live probe] No execution check has run "
                        "yet. Re-running only the author's own test file does not verify "
                        "unexercised spec clauses. Run an independent read-only probe "
                        "covering boundary and fault paths before finalizing."
                    )
            # parallelize review reads (upstream dose entry, now wired)
            if calls >= 4 and _can_fire(st, "parallelize_review_tools") and int(st.get("serial_reads") or 0) >= 4:
                if shadow:
                    _mark_shadow(st, "parallelize_review_tools")
                else:
                    _mark_fired(st, "parallelize_review_tools")
                    notes.append(
                        "[modulator-guard Review batching] Batch independent review "
                        "reads/searches in one turn instead of serial lookups."
                    )

        if not notes:
            notes = list(st.get("v2_pending_notes") or [])

        # --- v2 queued tell notes (post_tool_call engine) -------------------
        # Flushed here (transform runs after post on the same call) so the
        # model SEES them; v2_pending_notes already reported delivered.
        # Dedupes also drop the legacy instance-facts copy when a v2 copy
        # of the same rule text is present (avoids double-output).
        v2_notes = list(st.get("v2_pending_notes") or [])
        if st.get("v2_start_note"):
            v2_notes.append(str(st.pop("v2_start_note")))
            st["v2_pending_notes"] = []
        if v2_notes:
            st["v2_pending_notes"] = []
            existing = "\n".join(notes)
            for vn in v2_notes:
                if vn not in existing:
                    notes.append(vn)
            # instance-facts duplication: legacy note repeats the v2 text
            notes = [n for n in notes
                     if not (n.startswith("[modulator-guard instance facts]")
                             and any(n.split("]", 1)[-1].strip()[:80] in v[:200]
                                     for v in v2_notes))]

        # --- v2 change_output transforms (compact / store-and-reference) ----
        # Anchored on the SAME result event post_tool_call already evaluated:
        # reuse its stored record outcome instead of evaluating a second
        # time (a second evaluate would double-fire / double-count).
        # Shortcut: if post_tool_call ran shadow/bypass, transform is skipped
        # here (notes path above already handles shadow accounting).
        text_out: Optional[str] = None
        changed = False
        if not _session_bypassed(st) and not st.get("v2_disabled"):
            try:
                eng2 = _v2_engine(st, sid)
                pending = list(st.pop("v2_pending_transforms", []) or [])
                if eng2 is not None and pending:
                    reg2 = _v2_imports(registry_only=True)[2].default_registry()
                    base_text = text if isinstance(text, str) else ""
                    for a in pending:
                        tdef = reg2.get_transform(str(a.get("transform") or ""))
                        if tdef is None:
                            continue
                        rid2 = str(a.get("rule_id") or "")
                        tp = a.get("transform_params") if isinstance(
                            a.get("transform_params"), dict) else {}
                        ctx: dict[str, Any] = {}
                        if a.get("transform") == "store_and_reference":
                            ctx["store"] = st.setdefault("v2_output_store", {})
                        try:
                            new_text = tdef["run"](
                                {"content": base_text,
                                 "tool": _V2_TOOL_MAP.get(tool_name, tool_name),
                                 "args": args if isinstance(args, dict) else {},
                                 "observations": {"facts": {}}},
                                tp, ctx)
                        except Exception as exc:  # noqa: BLE001
                            new_text = None
                            logger.debug("modulator-guard v2 transform %s failed: %s",
                                         a.get("transform"), exc)
                        if isinstance(new_text, str) and new_text != base_text:
                            base_text = new_text
                            changed = True
                            _v2_report(eng2, record_id=a.get("record_id"),
                                       rule_id=rid2, status="delivered",
                                       injected_bytes=len(base_text.encode("utf-8", "ignore")))
                            st.setdefault("acted", {})[rid2] = (
                                int(st.get("acted", {}).get(rid2, 0)) + 1)
                        elif isinstance(new_text, str):
                            _v2_report(eng2, record_id=a.get("record_id"),
                                       rule_id=rid2, status="delivered",
                                       injected_bytes=len(base_text.encode("utf-8", "ignore")))
                    text_out = base_text if changed else None
            except Exception as exc:  # noqa: BLE001
                logger.debug("modulator-guard v2 transform failed: %s", exc)
                text_out = None

        if not notes and text_out is None:
            return None
        note = "\n".join(notes)
        # Apply transform output to the result text we return.
        if isinstance(result, str):
            base_ret = text_out if text_out is not None else result
            return (base_ret + "\n\n" + note) if (base_ret.strip() and note) else (base_ret or note)
        ret_note = note if text_out is None else (text_out + ("\n\n" + note if note else ""))
        return ret_note


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def _args_dict(args: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Hermes dispatches tool handlers as handler(args_dict, **context); the
    legacy **kwargs call shape (tests, other hosts) is also accepted."""
    if isinstance(args, dict):
        merged = dict(kwargs)
        merged.update(args)
        return merged
    merged = dict(kwargs)
    if isinstance(args, str) and args.strip().startswith("{"):
        try:
            parsed = json.loads(args)
            if isinstance(parsed, dict):
                merged.update(parsed)
        except Exception:  # noqa: BLE001
            pass
    return merged


def _require_state(merged: dict[str, Any]) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    sid = _session_id(merged)
    st = _state(sid)
    return sid, st


_DEFAULT_MIN_MATRIX_ROWS = 3
_SELF_REVIEW_FLAGS = (
    "baseline_tests_intact", "no_untested_clauses", "boundary_and_fault_paths_checked",
)


def _is_external_or_traversal(path: str) -> bool:
    p = (path or "").strip()
    if not p:
        return True
    if p.startswith(("http://", "https://", "/", "~", "\\")):
        return True
    if ".." in Path(p).parts:
        return True
    return False


def _matrix_tool(args: Any = None, **kwargs: Any) -> str:
    """modulator_guard_matrix — file the pre-edit requirements-to-test matrix.

    Full upstream validation (junior-protocol.validateRequirementsTestMatrix):
    3-8 rows (min rows from spec REQ count via computeMinMatrixRows,
    clamped 3..8), unique ids, 8+ char clauses, >=1 edge case each,
    checkout-relative planned_test_file, no traversal paths. Matrix ids are
    STORED and required by certify (REQ coverage).
    """
    merged = _args_dict(args, kwargs)
    sid, st = _require_state(merged)
    if st is None:
        return json.dumps({"ok": False, "error": "no stable session id (conversation_id/session_id required)"})
    with _lock:
        rows = merged.get("requirements") or []
        if not isinstance(rows, list) or not rows:
            return json.dumps({"ok": False, "error": "requirements must be a non-empty list"})
        # min rows: upstream computeMinMatrixRows(spec) clamped 3..8
        spec_reqs = int(st.get("spec_reqs") or 0)
        min_rows = _DEFAULT_MIN_MATRIX_ROWS
        if spec_reqs:
            min_rows = max(_DEFAULT_MIN_MATRIX_ROWS, min(8, spec_reqs))
        bad: list[str] = []
        ids: list[str] = []
        seen: set[str] = set()
        if len(rows) < min_rows:
            bad.append(f"matrix has {len(rows)} requirement rows (minimum {min_rows} required)")
        for i, r in enumerate(rows):
            if not isinstance(r, dict):
                bad.append(f"row[{i}] is not an object")
                continue
            rid = r.get("id")
            if not isinstance(rid, str) or not rid.strip():
                bad.append(f"row[{i}]: missing string id")
                continue
            if rid in seen:
                bad.append(f"duplicate requirement id: {rid}")
            seen.add(rid)
            ids.append(rid)
            if len(str(r.get("clause") or "").strip()) < 8:
                bad.append(f"row[{rid}]: missing concrete spec clause summary (8+ chars)")
            edge = r.get("edge_or_fault_cases")
            # Upstream 926cb2d: a single string normalizes to a one-item list.
            if isinstance(edge, str) and edge.strip():
                edge = [edge]
                r["edge_or_fault_cases"] = edge
            if not isinstance(edge, list) or not edge or not all(
                    isinstance(c, str) and c.strip() for c in edge):
                bad.append(f"row[{rid}]: must list at least one edge/error/fault case")
            planned = str(r.get("planned_test_file") or "").strip()
            verify = str(r.get("verification_command") or "").strip()
            if not planned and not verify:
                bad.append(f"row[{rid}]: missing planned_test_file or verification_command")
            elif planned and _is_external_or_traversal(planned):
                bad.append(f"row[{rid}]: planned_test_file ({planned}) must be checkout-relative")
        if bad:
            return json.dumps({"ok": False, "error": "matrix incomplete: " + "; ".join(bad)})
        st["matrix"] = True
        st["matrix_ids"] = ids
        st["role"] = st.get("role") or "build"
        return json.dumps({"ok": True, "rows": len(rows), "ids": ids, "session": sid})


def _certify_tool(args: Any = None, **kwargs: Any) -> str:
    """modulator_guard_certify — record the completion checklist.

    Full upstream validation (validateDoneCertification): a valid matrix
    must exist; EVERY matrix id must appear exactly once with
    status=verified + last_run_passed=true + non-empty last_run_command;
    all three self_review flags must be true; every claimed run must be
    backed by an observed passing run (exact normalized-command match,
    after the last edit). The error does NOT advertise bypass.
    """
    merged = _args_dict(args, kwargs)
    sid, st = _require_state(merged)
    if st is None:
        return json.dumps({"ok": False, "error": "no stable session id (conversation_id/session_id required)"})
    with _lock:
        if not st.get("matrix"):
            return json.dumps({"ok": False, "error": "certification requires a filed requirements-to-test matrix (call modulator_guard_matrix first)"})
        verified = merged.get("verified_requirements") or []
        if not isinstance(verified, list) or not verified:
            return json.dumps({"ok": False, "error": "verified_requirements must be a non-empty list"})
        # shape + coverage validation (upstream validateDoneCertification)
        errs: list[str] = []
        by_id: dict[str, Any] = {}
        for i, v in enumerate(verified):
            if not isinstance(v, dict):
                errs.append(f"row[{i}] is not an object")
                continue
            rid = v.get("req_id")
            if not isinstance(rid, str) or not rid.strip():
                errs.append(f"row[{i}] missing req_id (expected a non-empty string)")
                continue
            # Upstream 926cb2d: status aliases normalize before validation.
            if v.get("status") in ("pass", "passed"):
                v["status"] = "verified"
            if rid in by_id:
                errs.append(f"duplicate certification: {rid}")
            by_id[rid] = v
        matrix_ids = list(st.get("matrix_ids") or [])
        for rid in matrix_ids:
            entry = by_id.get(rid)
            if not entry:
                errs.append(f"requirement {rid} from matrix is missing in certification")
                continue
            if entry.get("status") != "verified" or entry.get("last_run_passed") is not True:
                errs.append(f"requirement {rid} is not certified verified with last_run_passed=true")
            if not str(entry.get("last_run_command") or "").strip():
                errs.append(f"requirement {rid} missing last_run_command proof")
        self_review = merged.get("self_review") or {}
        if not isinstance(self_review, dict):
            self_review = {}
        for flag in _SELF_REVIEW_FLAGS:
            if self_review.get(flag) is not True:
                errs.append(f"self_review.{flag} must be certified true before completing")
        unrun = [str(v.get("req_id")) for v in verified
                 if isinstance(v, dict) and v.get("status") == "verified"
                 and v.get("last_run_passed") is not True]
        for rid in unrun:
            if rid not in errs:
                errs.append(f"requirements marked verified without a passing run: {rid}")
        if errs:
            return json.dumps({"ok": False, "error": "certification invalid: " + "; ".join(errs)})
        if _cfg("certify_verified", True):
            unbacked = _certify_cross_check(st, verified)
            if unbacked and not _cfg("certify_allow_unobserved", False):
                observed = [_truncate_command_for_error(str(r.get("command", ""))[:120])
                            for r in (st.get("test_runs") or []) if r.get("passed")]
                return json.dumps({
                    "ok": False,
                    "error": (
                        "certification not backed by an observed passing run in this "
                        f"session: {', '.join(unbacked)}. Observed passing runs: "
                        f"{observed or 'none'}. Run the claimed tests first "
                        "(terminal/execute_code), then re-certify. Claimed commands "
                        "must match observed commands exactly (normalized)."
                    ),
                })
        st["certified"] = True
        st["completed_build"] = False
        st["completed_review"] = False
        return json.dumps({"ok": True, "verified": len(verified), "session": sid})


def _refusal(st: dict[str, Any], rule_id: str, message: str, *, build: bool) -> str:
    """Refusal accounting (consensus fix): the cap bounds the *message*
    for an identical refusal, never acceptance. Completion is only ever
    accepted by the gate re-evaluation passing — never by hitting the cap.
    Counters are per-tool (build refusal cannot consume review's budget).
    Identical refusals past the cap return the same error (no accept)."""
    raw = _cfg("shared_completion_refusals", 1)
    cap = int(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else 1
    cap = max(cap, 1)
    key = "completion_refusals_build" if build else "completion_refusals_review"
    counts = st.setdefault("rule_counts", {})
    acted = st.setdefault("acted", {})
    counts[rule_id] = int(counts.get(rule_id, 0)) + 1
    acted[rule_id] = int(acted.get(rule_id, 0)) + 1
    n = int(st.get(key) or 0)
    if n < cap:
        st[key] = n + 1
        st["completion_refusals"] = int(st.get("completion_refusals") or 0) + 1
    # past cap: same refusal, still not accepted (gates decide on retry)
    return json.dumps({"ok": False, "error": message, "rule": rule_id})


def _complete_build_tool(args: Any = None, **kwargs: Any) -> str:
    """modulator_guard_complete_build — evaluate build completion gates."""
    merged = _args_dict(args, kwargs)
    sid, st = _require_state(merged)
    if st is None:
        return json.dumps({"ok": True, "note": "modulator-guard stateless (no stable session id)"})
    with _lock:
        if _disabled():
            return json.dumps({"ok": True, "note": "modulator-guard disabled"})
        if st.get("completed_build"):
            return json.dumps({"ok": True, "note": "already completed"})
        shadow = _shadow(sid, st)
        summary = str(merged.get("summary") or "")
        tests_run = merged.get("tests_run") or []
        if not isinstance(tests_run, list):
            tests_run = [str(tests_run)]
        repo = st.get("repo_root")

        def refuse_or_shadow(rule_id: str, msg: str) -> str:
            if shadow:
                _mark_shadow(st, rule_id)
                # shadow never marks completion: a later non-shadow call
                # must still evaluate the real gates.
                return json.dumps({"ok": True, "shadow": True, "would_refuse": rule_id})
            return _refusal(st, rule_id, msg, build=True)

        # rejected_findings (upstream 2fa7b60): builder disputes review
        # findings. Validated + recorded for the user; does not gate.
        rejected = merged.get("rejected_findings") or []
        if rejected and not isinstance(rejected, list):
            return refuse_or_shadow(
                "verification_gate",
                "Build completion refused (rejected_findings): must be a list.")
        if rejected and isinstance(rejected, list) and len(rejected) > 20:
            return refuse_or_shadow(
                "verification_gate",
                "Build completion refused (rejected_findings): at most 20 entries.")
        if rejected and isinstance(rejected, list):
            for i, rf in enumerate(rejected):
                if not isinstance(rf, dict):
                    return refuse_or_shadow(
                        "verification_gate",
                        f"Build completion refused (rejected_findings): entry[{i}] "
                        "is not an object.")
                has_req = bool(str(rf.get("requirement") or "").strip())
                has_ev = bool(str(rf.get("evidence") or "").strip())
                if has_req == has_ev:
                    return refuse_or_shadow(
                        "verification_gate",
                        f"Build completion refused (rejected_findings): entry[{i}] "
                        "needs exactly one of requirement or evidence.")
                if has_ev and not re.search(r"[\w./-]+:\d+:", str(rf.get("evidence") or "")):
                    return refuse_or_shadow(
                        "verification_gate",
                        f"Build completion refused (rejected_findings): entry[{i}] "
                        "evidence must cite path:line (e.g. src/a.py:12: ...).")
            st["rejected_findings"] = rejected

        # hygiene gate (scoped to session repo)
        if _cfg("hygiene_gate", True):
            issues = _inspect_hygiene(repo)
            if issues:
                return refuse_or_shadow(
                    "pre_commit_hygiene_check",
                    "Build completion refused (hygiene): " + "; ".join(issues[:4])
                    + ". Fix defects, re-run verification, and resubmit.")

        # green checkpoint gate
        if _cfg("green_gate", True) and st.get("green_sha") and int(st.get("regress_streak") or 0) >= 2:
            return refuse_or_shadow(
                "keep_best_green_checkpoint",
                f"Build completion refused (green checkpoint): regressed "
                f"{st.get('regress_streak')} runs since green {st.get('green_sha')} "
                f"(turn {st.get('green_turn')}). Repair/restore, re-run passing "
                "tests, and resubmit.")

        # junior done-done gate (spec sessions only)
        if _cfg("junior_done_gate", True) and st.get("spec_seen"):
            if not st.get("matrix"):
                return refuse_or_shadow(
                    "structured_junior_protocol",
                    "Build completion refused (junior protocol): no matrix filed. "
                    "Call modulator_guard_matrix, then modulator_guard_certify.")
            if not st.get("certified"):
                return refuse_or_shadow(
                    "structured_junior_protocol",
                    "Build completion refused (junior protocol): certification "
                    "missing. Call modulator_guard_certify after a passing run.")
            if st.get("touched_prod") and not st.get("touched_tests"):
                return refuse_or_shadow(
                    "structured_junior_protocol",
                    "Build completion refused (junior protocol): production files "
                    "touched but no test file updated. Add/update a focused test "
                    "and re-run verification.")

        # cold-diff audit gate (>=40 changed lines, no git diff observed)
        if _cfg("cold_diff_gate", True) and st.get("touched_prod") and not st.get("saw_diff_after_edit"):
            ok, out, _ = _git(repo, "diff", "--shortstat", "HEAD")
            m = re.search(r"(\d+)\s+insertion", out or "")
            insertions = int(m.group(1)) if m else 0
            ok2, out2, _ = _git(repo, "diff", "--numstat", "HEAD")
            lines = 0
            if ok2:
                for ln in (out2 or "").splitlines():
                    parts = ln.split()
                    if len(parts) >= 2 and parts[0].isdigit():
                        lines += int(parts[0]) + (int(parts[1]) if parts[1].isdigit() else 0)
            changed = lines or insertions
            if changed >= 40:
                return refuse_or_shadow(
                    "cold_diff_audit",
                    f"Build completion refused (cold diff): {changed} changed lines "
                    "and no `git diff` inspection was observed after your last edit. "
                    "Run `git diff` (or `git diff --stat HEAD`), audit against the "
                    "spec, and resubmit.")

        # verification gate: EVERY claimed test must have been observed passing
        # after the last edit (review fix: one-of-many no longer passes;
        # spec sessions must claim tests — empty tests_run refuses there).
        if _cfg("verification_gate", True):
            if tests_run:
                observed_pass = [r for r in (st.get("test_runs") or [])
                                 if r.get("passed") and int(r.get("turn") or 0) > int(st.get("last_edit_turn") or 0)]
                missing = []
                for t in tests_run:
                    if not any(_command_matches(str(t), str(r.get("command") or ""))
                               for r in observed_pass):
                        missing.append(_truncate_command_for_error(str(t)))
                if missing:
                    return refuse_or_shadow(
                        "verification_gate",
                        f"Build completion refused (verification): claimed tests not "
                        f"observed passing after the last edit: {missing}. Run them via "
                        "terminal/execute_code (exact commands), then resubmit.")
            elif st.get("spec_seen"):
                return refuse_or_shadow(
                    "verification_gate",
                    "Build completion refused (verification): spec session with no "
                    "tests_run claimed. Pass tests_run with the exact verification "
                    "commands you ran and observed passing.")

        # --- v2 finish gate (upstream refuse-finish obligations) ------------
        # Engine may refuse finish while obligations are open / facts stale.
        # Fail-closed: engine error disables v2 (never blocks completion here).
        if not shadow and not st.get("v2_disabled"):
            try:
                _v2_start_if_needed(st, sid)
                fin_res = _v2_evaluate(
                    st, sid,
                    _v2_finish_event(st, sid, role="build"))
                if fin_res:
                    eng = _v2_engine(st, sid)
                    for a in (fin_res.get("actions") or []):
                        if a.get("action_type") == "refuse":
                            rid = str(a.get("rule_id") or "v2_finish_gate")
                            msg = str(a.get("message") or
                                      "v2 engine refused finish")
                            if eng is not None:
                                _v2_report(eng, record_id=a.get("record_id"),
                                           rule_id=rid, status="delivered",
                                           injected_bytes=len(msg.encode("utf-8", "ignore")))
                            return refuse_or_shadow(
                                f"v2:{rid}",
                                f"Build completion refused (v2 {rid}): {msg}")
            except Exception as exc:  # noqa: BLE001
                logger.debug("modulator-guard v2 finish gate failed: %s", exc)

        st["completed_build"] = True
        _mark_fired(st, "modulator_guard_complete_build", nudge=False)
        return json.dumps({"ok": True, "note": "build completion accepted",
                           "summary": summary[:300] if summary else None,
                           "session": sid})


_DEMOTED_RE = re.compile(
    r"(not\s+actionable|advisory|non-?blocking|minor\s+(defect|drift|deviation)|"
    r"no\s+(current\s+)?(?:caller|consumer)s?\s+(?:is|are)\s+affected|"
    r"recorded\s+as\s+.*(?:ambiguity|advisory|non-blocking)|"
    r"set\s+aside\s+as)", re.I)
_EDGE_RE = re.compile(
    r"\b(null|undefined|empty|malformed|invalid|surrogate|edge|hypothetical|"
    r"what if|out.of.range|boundary|race|concurrent|untrusted|injection|NaN|Infinity)\b",
    re.I)
_WITNESS_RE = re.compile(
    r"\b(called\s+(?:by|from)|invoked|entry.?point|reachable|via\s+[\w./-]+\.\w+:\d+|"
    r"reproduced|test\s+case\s+in)\b", re.I)


def _complete_review_tool(args: Any = None, **kwargs: Any) -> str:
    """modulator_guard_complete_review — evaluate review verdict gates."""
    merged = _args_dict(args, kwargs)
    sid, st = _require_state(merged)
    if st is None:
        return json.dumps({"ok": True, "note": "modulator-guard stateless (no stable session id)"})
    with _lock:
        if _disabled():
            return json.dumps({"ok": True, "note": "modulator-guard disabled"})
        st["role"] = "review"
        if st.get("completed_review"):
            return json.dumps({"ok": True, "note": "already completed"})
        shadow = _shadow(sid, st)
        verdict = str(merged.get("verdict") or "pass").strip().lower()
        findings = merged.get("findings") or []
        limitations = merged.get("limitations") or []
        if not isinstance(findings, list):
            findings = []
        if not isinstance(limitations, list):
            limitations = []

        def refuse_or_shadow(rule_id: str, msg: str) -> str:
            if shadow:
                _mark_shadow(st, rule_id)
                return json.dumps({"ok": True, "shadow": True, "would_refuse": rule_id})
            return _refusal(st, rule_id, msg, build=False)

        actionable = [f for f in findings if isinstance(f, dict) and f.get("actionable")]
        non_actionable = [f for f in findings if isinstance(f, dict) and not f.get("actionable")]

        # pass verdict must carry zero actionable findings (consensus fix)
        if verdict == "pass" and actionable:
            return refuse_or_shadow(
                "triage_blocking_findings",
                f"Review completion refused: verdict=pass with "
                f"{len(actionable)} actionable finding(s). Return needs-fix, "
                "or demote only with concrete evidence each is benign.")

        # escalate_demoted_finding: pass verdict must not bury a real defect
        if verdict == "pass":
            for f in non_actionable:
                blob = " ".join(str(f.get(k) or "") for k in ("title", "evidence", "correction"))
                sev = str(f.get("severity") or "").upper()
                if sev in ("HIGH", "MED") and _DEMOTED_RE.search(blob):
                    return refuse_or_shadow(
                        "escalate_demoted_finding",
                        "Review completion refused: a HIGH/MED finding is recorded "
                        "as non-actionable/advisory. If it violates the spec or "
                        "breaks real behavior, promote it to actionable and return "
                        "needs-fix; otherwise explain concretely why it is benign.")
            for lim in limitations:
                if isinstance(lim, str) and _DEMOTED_RE.search(lim):
                    return refuse_or_shadow(
                        "escalate_demoted_finding",
                        "Review completion refused: limitations contain a demoted "
                        "defect. Promote real defects to findings; limitations are "
                        "for scope/environment boundaries only.")

        # triage_blocking_findings: cap distinct blockers at 3
        if len(actionable) > 3:
            return refuse_or_shadow(
                "triage_blocking_findings",
                f"Review completion refused: {len(actionable)} actionable findings "
                "(target <= 3 distinct root causes). Merge duplicate symptoms and "
                "demote optional nits to LOW (actionable: false). Keep every "
                "distinct actionable defect even above the target.")

        # trace_prod_from_test_flaw: evidence-only rejections trace production
        if actionable and all(
            (str(f.get("category") or "").lower() in ("evidence", "test", "tests")
             or _is_test_path(str(f.get("file") or "")))
            for f in actionable
        ):
            return refuse_or_shadow(
                "trace_prod_from_test_flaw",
                "Review completion refused: all actionable findings concern tests "
                "or evidence. Trace the changed production code path behind each "
                "gap for independent defects (or keep actionable only where an "
                "explicit acceptance criterion lacks exercising coverage).")

        # unwitnessed edge-case findings (upstream findUnwitnessedEdgeCaseFindings)
        unwitnessed = [
            f for f in actionable
            if isinstance(f, dict)
            and _EDGE_RE.search(str(f.get("title") or "") + " " + str(f.get("evidence") or ""))
            and not _WITNESS_RE.search(str(f.get("evidence") or "") + " " + str(f.get("correction") or ""))
        ]
        if unwitnessed:
            return refuse_or_shadow(
                "verify_review_with_live_probe",
                "Review completion refused: edge-case findings lack a witnessed "
                "caller/input. Trace a specific caller or input (or run a probe) "
                "before claiming the defect.")

        # live-probe requirement (require_zero_exec_commands in upstream profile):
        # counts executions observed ANY time in the session (counters are
        # unconditional now), including observed test runs.
        if verdict == "pass" and int(st.get("review_exec_calls") or 0) == 0 \
                and int(st.get("review_tool_calls") or 0) >= 4:
            return refuse_or_shadow(
                "verify_review_with_live_probe",
                "Review completion refused: no execution check ran during review. "
                "Run an independent read-only probe (focused test / compiler / "
                "runtime check) covering unexercised clauses, then resubmit.")

        st["completed_review"] = True
        _mark_fired(st, "modulator_guard_complete_review", nudge=False)
        return json.dumps({"ok": True, "note": "review completion accepted",
                           "verdict": verdict, "session": sid})


# env fact sheet: upstream-style allowlist (build vars only) + value
# redaction. NEVER dumps arbitrary environment (review fix).
_ENV_ALLOWLIST_BUILD = (
    "LANG", "LC_ALL", "TZ", "NODE_ENV", "CI",
    "MIX_BUILD_PATH", "MIX_HOME", "HEX_HOME", "ELIXIR_HOME", "ERL_ROOT",
)
_ENV_ALLOWLIST_REVIEW_EXTRA = (
    "NODE_PATH", "PYTHONPATH", "CARGO_HOME", "RUSTFLAGS", "GOFLAGS",
    "GOPATH", "GOROOT", "JAVA_HOME",
)


def _env_fact_sheet(cwd: Optional[str] = None, *, review: bool = False,
                    max_chars: int = 480) -> str:
    """Upstream env-fact-sheet (subset): host, toolchain, git facts +
    allowlisted build vars with value redaction. No arbitrary env dump."""
    root = cwd or str(Path.cwd())
    lines: list[str] = []
    try:
        import platform as _plat
        import shutil as _sh
        lines.append(f"host: {_plat.system()} {_plat.machine()} py={_plat.python_version()}")
        for tool in ("node", "git", "python3"):
            p = _sh.which(tool)
            if p:
                try:
                    out = subprocess.run([tool, "--version"], capture_output=True,
                                         text=True, timeout=2)
                    v = ((out.stdout or "") + (out.stderr or "")).splitlines()[0][:60]
                except Exception:  # noqa: BLE001
                    v = "?"
                lines.append(f"{tool}: {v}")
    except Exception:  # noqa: BLE001
        lines.append("host: unknown")
    ok, out, _ = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if ok:
        lines.append(f"git_branch: {out.strip()[:60]}")
    ok, out, _ = _git(root, "status", "--porcelain")
    changed = [l for l in (out or "").splitlines() if l.strip()]
    lines.append(f"git_dirty_files: {len(changed)}")
    if review:
        lines.append("review_fs: checkout=read-only writable_scratch=$TMPDIR")
    allow = list(_ENV_ALLOWLIST_BUILD)
    if review:
        allow.extend(_ENV_ALLOWLIST_REVIEW_EXTRA)
    for key in allow:
        v = os.environ.get(key)
        if v:
            lines.append(f"env {key}={_truncate_command_for_error(str(v), 60)}")
    text = "\n".join(lines)
    if len(text) > max_chars:
        half = max_chars // 2
        text = text[:half] + "\n...\n" + text[-(max_chars - half - 5):]
    return text


def _env_sheet_tool(args: Any = None, **kwargs: Any) -> str:
    merged = _args_dict(args, kwargs)
    sid, st = _require_state(merged)
    if st is None:
        return json.dumps({"ok": False, "error": "no stable session id (conversation_id/session_id required)"})
    with _lock:
        # review:true argument sets the session role (review fix)
        if merged.get("review") is True:
            st["role"] = "review"
        review = bool(st.get("role") == "review" or merged.get("review"))
        raw_cap = merged.get("max_chars")
        cap_default = 640 if review else 480
        try:
            cap = int(raw_cap) if isinstance(raw_cap, (int, float, str)) and str(raw_cap).isdigit() else cap_default
        except (TypeError, ValueError):
            cap = cap_default
        cap = max(120, min(cap_default, cap))
        repo = None
        if st.get("repo_root"):
            repo = str(st["repo_root"])
        text = _env_fact_sheet(repo, review=review, max_chars=cap)
        st["env_sheet_sent"] = True
        rule = "review_env_fact_sheet" if review else "env_fact_sheet"
        if _can_fire(st, rule):
            _mark_fired(st, rule, nudge=False)
        return json.dumps({"ok": True, "text": text, "chars": len(text)})


def _metrics_tool(args: Any = None, **kwargs: Any) -> str:
    merged = _args_dict(args, kwargs)
    sid, st = _require_state(merged)
    base = {"ok": True}
    if st is None:
        return json.dumps({**base, "note": "stateless (no stable session id)"})
    with _lock:
        return json.dumps({
            **base,
            "turns": int(st.get("turn") or 0),
            "edits": int(st.get("edit_count") or 0),
            "test_runs": len(st.get("test_runs") or []),
            "passing_runs": sum(1 for r in (st.get("test_runs") or []) if r.get("passed")),
            "acted": st.get("acted") or {},
            "would_have_fired": st.get("would_have_fired") or {},
            "rule_counts": st.get("rule_counts") or {},
            "completed_build": bool(st.get("completed_build")),
            "completed_review": bool(st.get("completed_review")),
            "certified": bool(st.get("certified")),
            "matrix": bool(st.get("matrix")),
            "matrix_ids": st.get("matrix_ids") or [],
            "bypass": bool(st.get("bypass")),
            "bypass_reason": st.get("bypass_reason"),
            "repo_root": st.get("repo_root"),
            "spec_seen": bool(st.get("spec_seen")),
            "rejected_findings": st.get("rejected_findings") or [],
            # v2 engine surface (fail-closed visibility: never hidden)
            "v2": {
                "enabled": not st.get("v2_disabled"),
                "disabled": bool(st.get("v2_disabled")),
                "error": st.get("v2_error"),
                "started": bool(st.get("v2_started")),
                "records": len(st.get("v2_records") or []),
                "open_obligations": [
                    o.get("rule_id") for o in (
                        _v2_engine(st, sid).get_open_obligations(sid)
                        if (_state(sid) is not None and not st.get("v2_disabled")
                            and _v2_engine(st, sid) is not None) else [])
                ] if not st.get("v2_disabled") else [],
                "unsupported_rules": st.get("v2_unsupported_rules") or [],
            },
        })


_TURN0_CONTRACT = (
    "[modulator-guard build contract] Read spec + targets in parallel batches. "
    "Implement every requirement with native patch/write_file. Verify with the "
    "spec's exact commands. File a requirements-to-test matrix "
    "(modulator_guard_matrix) before the first production edit on medium/hard "
    "specs, certify after a passing run (modulator_guard_certify), and finish "
    "with modulator_guard_complete_build."
)


def pre_llm_call(**kwargs: Any) -> Optional[str]:
    """Turn-0 contract hint (upstream turn0_rule) + per-LLM-turn nudge
    budget reset (review fix: budget is per LLM turn, not per tool call).
    Hermes has no system-section injection via legacy hooks, so we return
    a short hint string; hosts that surface it get the contract, others
    simply ignore it."""
    try:
        if _disabled():
            return None
        sid = _session_id(kwargs)
        st = _state(sid)
        if st is None:
            return None
        with _lock:
            st["nudges_this_turn"] = 0
            # Capture the active model for v2 events (exclude_group rules
            # need it; without it every model matches every condition).
            _model = kwargs.get("model") or kwargs.get("model_id")
            if isinstance(_model, str) and _model:
                st["model"] = _model
            if int(st.get("turn") or 0) > 0:
                return None
            if _shadow(sid, st):
                # shadow must not inject: record would-have-fired only
                _mark_shadow(st, "core_build_contract")
                return None
            if not _can_fire(st, "core_build_contract"):
                return None
            _mark_fired(st, "core_build_contract", nudge=False)
            return _TURN0_CONTRACT
    except Exception:  # noqa: BLE001
        return None


def _bypass_tool(args: Any = None, **kwargs: Any) -> str:
    """modulator_guard_bypass — deliberate per-session escape hatch.

    Disables NUDGE and BLOCK gates for this session only. It does NOT
    disable the broad-traversal safety block (host env only) and does NOT
    fake certify/complete state. The reason is REQUIRED and recorded in
    metrics; a reasonless bypass is refused.
    """
    merged = _args_dict(args, kwargs)
    sid, st = _require_state(merged)
    if st is None:
        return json.dumps({"ok": False, "error": "no stable session id (conversation_id/session_id required)"})
    reason = str(merged.get("reason") or "").strip()
    if len(reason) < 4:
        return json.dumps({"ok": False, "error": "bypass requires a reason (4+ chars); recorded in metrics"})
    with _lock:
        st["bypass"] = True
        st["bypass_reason"] = reason[:200]
        return json.dumps({"ok": True, "session": sid, "note": "bypass active for this session (safety traversal block unaffected)"})


_MATRIX_SCHEMA = {
    "name": "modulator_guard_matrix",
    "description": (
        "File the pre-edit requirements-to-test matrix (upstream junior "
        "protocol). One row per REQ-*: 3-8 rows, unique ids, concrete "
        "clause (8+ chars), >=1 edge/fault case, planned_test_file "
        "(checkout-relative) or verification_command. Stored ids are "
        "required by modulator_guard_certify. Must be filed and accepted "
        "before the first production edit on medium/hard specs."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "clause": {"type": "string"},
                        "edge_or_fault_cases": {"type": "array", "items": {"type": "string"}},
                        "planned_test_file": {"type": "string"},
                        "verification_command": {"type": "string"},
                    },
                    "required": ["id", "clause", "edge_or_fault_cases"],
                },
            },
        },
        "required": ["requirements"],
    },
}

_CERTIFY_SCHEMA = {
    "name": "modulator_guard_certify",
    "description": (
        "Record the done-certification checklist (upstream junior protocol). "
        "Requires a filed matrix; EVERY matrix id must appear with "
        "status=verified, last_run_passed=true, and last_run_command "
        "exactly matching an observed passing run after the last edit. "
        "self_review must certify baseline_tests_intact, "
        "no_untested_clauses, boundary_and_fault_paths_checked."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "verified_requirements": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "req_id": {"type": "string"},
                        "status": {"type": "string", "enum": ["verified", "unverified"]},
                        "last_run_passed": {"type": "boolean"},
                        "last_run_command": {"type": "string"},
                    },
                    "required": ["req_id", "status"],
                },
            },
            "self_review": {
                "type": "object",
                "properties": {
                    "baseline_tests_intact": {"type": "boolean"},
                    "no_untested_clauses": {"type": "boolean"},
                    "boundary_and_fault_paths_checked": {"type": "boolean"},
                },
            },
        },
        "required": ["verified_requirements"],
    },
}

_COMPLETE_BUILD_SCHEMA = {
    "name": "modulator_guard_complete_build",
    "description": (
        "Finish a build task. Evaluates completion gates (hygiene, green "
        "checkpoint, junior done-done, cold-diff audit, verification) and "
        "either accepts or refuses with the exact gap to fix. At most one "
        "refusal per session (upstream shared_completion_refusals cap). "
        "Every claimed test must have been observed passing after the "
        "last edit (exact command match)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "Files changed mapped to verified requirements."},
            "tests_run": {"type": "array", "items": {"type": "string"},
                          "description": "Exact verification commands executed and observed passing."},
            "rejected_findings": {
                "type": "array",
                "description": "Review findings disputed with evidence (upstream 2fa7b60); exactly one of requirement|evidence per entry.",
                "items": {"type": "object", "properties": {
                    "finding": {"type": ["integer", "string"]},
                    "requirement": {"type": "string"},
                    "evidence": {"type": "string"}},
                    "required": ["finding"]},
            },
            "notes": {"type": "string"},
        },
        "required": ["summary"],
    },
}

_COMPLETE_REVIEW_SCHEMA = {
    "name": "modulator_guard_complete_review",
    "description": (
        "Finish a review task. Re-checks verdict discipline: demoted "
        "findings escalated, blocker triage (<=3), evidence-only findings "
        "traced to production, unwitnessed edge cases witnessed, live "
        "probe required for pass verdicts. Refuses with the exact gap."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["pass", "needs-fix"]},
            "summary": {"type": "string"},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "severity": {"type": "string", "enum": ["HIGH", "MED", "LOW"]},
                        "category": {"type": "string"},
                        "file": {"type": "string"},
                        "symbol": {"type": "string"},
                        "actionable": {"type": "boolean"},
                        "title": {"type": "string"},
                        "evidence": {"type": "string"},
                        "correction": {"type": "string"},
                    },
                },
            },
            "limitations": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["verdict"],
    },
}

_ENV_SCHEMA = {
    "name": "modulator_guard_env_sheet",
    "description": (
        "Return a compact host/toolchain/git fact sheet (<=480 chars build, "
        "<=640 review), secret-redacted, allowlisted vars only. Call once "
        "at task start to ground environment assumptions. review:true "
        "marks this session as a review session."
    ),
    "parameters": {"type": "object", "properties": {"review": {"type": "boolean"}}},
}

_METRICS_SCHEMA = {
    "name": "modulator_guard_metrics",
    "description": "Return this session's modulator-guard metrics (turns, acted/would-have-fired counts, test runs, completion state).",
    "parameters": {"type": "object", "properties": {}},
}

_BYPASS_SCHEMA = {
    "name": "modulator_guard_bypass",
    "description": (
        "Deliberately disable modulator-guard nudges/blocks for THIS session "
        "only. The broad-traversal safety block is unaffected (host env "
        "MODULATOR_GUARD_OFF only). A reason (4+ chars) is required and "
        "recorded in metrics. Do not use to evade certify/completion "
        "verification."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "Why gates are being bypassed (recorded, min 4 chars)."},
        },
        "required": ["reason"],
    },
}


def register(ctx: Any) -> None:
    """Register modulator-guard hooks and tools (legacy register(ctx) API)."""
    # settings may arrive via ctx in newer hosts; fall back to defaults.
    try:
        get = getattr(ctx, "get_setting", None) or getattr(ctx, "setting", None)
        if callable(get):
            for key in ("enabled", "shadow_mode", "dose_caps", "max_nudges_per_turn",
                        "shared_completion_refusals", "shell_patch_block", "matrix_block",
                        "nudge_truncated", "nudge_anchor", "nudge_missing_path",
                        "nudge_green_regression", "nudge_hygiene",
                        "certify_verified", "certify_allow_unobserved",
                        "hygiene_gate", "green_gate", "junior_done_gate",
                        "cold_diff_gate", "verification_gate", "bypass_env"):
                try:
                    _SETTINGS[key] = get(key)
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass

    # BENCH ISOLATION (round-2 review): when MODULATOR_GUARD_OFF is set at
    # registration time, do NOT register tools/hooks at all. Prior behavior
    # registered every tool unconditionally, so vanilla A/B arms still saw
    # modulator_guard_* tools (contamination: vanilla bucket result
    # literally called complete_build). Hooks check _disabled() anyway;
    # tools must simply not exist when disabled. Checked BEFORE any
    # registration so disabled hosts get zero guard surface.
    if _disabled():
        logger.info("modulator-guard disabled at registration (env/config); tools/hooks not registered")
        return

    try:
        ctx.register_tool(
            name="modulator_guard_matrix",
            toolset="modulator_guard",
            schema=_MATRIX_SCHEMA,
            handler=_matrix_tool,
        )
        ctx.register_tool(
            name="modulator_guard_certify",
            toolset="modulator_guard",
            schema=_CERTIFY_SCHEMA,
            handler=_certify_tool,
        )
        ctx.register_tool(
            name="modulator_guard_bypass",
            toolset="modulator_guard",
            schema=_BYPASS_SCHEMA,
            handler=_bypass_tool,
        )
        ctx.register_tool(
            name="modulator_guard_complete_build",
            toolset="modulator_guard",
            schema=_COMPLETE_BUILD_SCHEMA,
            handler=_complete_build_tool,
        )
        ctx.register_tool(
            name="modulator_guard_complete_review",
            toolset="modulator_guard",
            schema=_COMPLETE_REVIEW_SCHEMA,
            handler=_complete_review_tool,
        )
        ctx.register_tool(
            name="modulator_guard_env_sheet",
            toolset="modulator_guard",
            schema=_ENV_SCHEMA,
            handler=_env_sheet_tool,
        )
        ctx.register_tool(
            name="modulator_guard_metrics",
            toolset="modulator_guard",
            schema=_METRICS_SCHEMA,
            handler=_metrics_tool,
        )
    except Exception:  # noqa: BLE001
        logger.warning("modulator-guard: tool registration unavailable", exc_info=True)

    if hasattr(ctx, "register_hook"):
        ctx.register_hook("pre_tool_call", pre_tool_call)
        ctx.register_hook("post_tool_call", post_tool_call)
        ctx.register_hook("transform_tool_result", transform_tool_result)
        try:
            ctx.register_hook("pre_llm_call", pre_llm_call)
        except Exception:  # noqa: BLE001
            logger.debug("modulator-guard: pre_llm_call unavailable", exc_info=True)
    logger.info("modulator-guard loaded (shell_patch_block=%s matrix_block=%s shadow=%s)",
                _cfg("shell_patch_block", True), _cfg("matrix_block", True), _shadow())
