"""Pack loading, layer resolution, trust store, JSONL record store,
explain report, stack detection (port of upstream src/packs/*).

Same safety rules as upstream:
- team > stack > universal whole-rule replacement; same-layer collision rejected
- protected safety IDs can never be declared/disabled
- budget ceilings clamp candidates down, never relax
- privilege keys (permissions, spend authorization, bypass...) rejected anywhere
- capability-missing rules fail closed, EXCEPT automatically loaded packs
  (default/detected): those are disabled with a visible reason, never a
  silent downgrade
- repo team packs need (repoPath, packId, digest) trust approval; else skipped
  (or hard-rejected with strict_unapproved_error=True)

IO note: file writes go through this module only (not the engine). JSONL
records are validated, redacted of obvious secrets, and never written inside
the repo unless explicitly allowed.
"""

from __future__ import annotations

import copy
import glob as _glob
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

from .constants import (
    CONTRACT_ERROR_CODES, DEFAULT_BUDGETS, ENGINE_CONTRACT_VERSION,
    PACK_LAYERS, PACK_LAYER_SET, PACK_PRECEDENCE, SCHEMA_VERSIONS,
)
from .patterns import compute_pack_digest
from .validators import (
    check_rule_capabilities, matches_model_condition, normalize_model_id,
    validate_record, validate_rule_pack,
)

E = CONTRACT_ERROR_CODES

RESERVED_SAFETY_PREFIXES = ("safety.", "adapter.", "ceiling.", "system.", "budget.", "permission.")
RESERVED_SAFETY_RULE_IDS = frozenset({
    "adapter-safety-check", "spend-ceiling", "retry-ceiling", "time-ceiling",
    "tool-permission-guard", "recursive-review-guard", "approval-gate",
})
SOURCE_LAYERS = {"repo_team": "team", "bundled_universal": "universal", "bundled_stack": "stack"}

FORBIDDEN_PRIVILEGE_KEYS = frozenset({
    "permissions", "tool_permissions", "allow_tools", "allowed_tools",
    "grant_tools", "grant_permissions", "shell_allowlist", "bypass_approval",
    "bypass_safety", "auto_approve", "authorize_spending", "spend_authorization",
    "spend_limit", "max_spend_usd", "budget_override", "relax_ceilings",
    "override_ceilings",
})

_RE_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_RE_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_RE_STACK_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _is_plain(v: Any) -> bool:
    return isinstance(v, dict)


def _issue(code: str, path: str, message: str, rule_id: Optional[str] = None) -> dict:
    d = {"code": code, "path": path, "message": message}
    if rule_id:
        d["rule_id"] = rule_id
    return d


def _digest_of(pack: Any) -> str:
    try:
        return compute_pack_digest(pack)
    except Exception:  # noqa: BLE001
        return "sha256:" + "0" * 64


def canonicalize_repo_path(repo_path: Any) -> Optional[str]:
    if not isinstance(repo_path, (str, os.PathLike)) or not str(repo_path):
        return None
    try:
        return str(Path(repo_path).resolve())
    except Exception:  # noqa: BLE001
        return None


def is_inside_dir(path: str, root: str) -> bool:
    try:
        p = Path(path).resolve()
        r = Path(root).resolve()
        return p == r or r in p.parents
    except Exception:  # noqa: BLE001
        return False


def _short_digest(digest: Any) -> str:
    if not isinstance(digest, str):
        return "unknown"
    if digest.startswith("sha256:") and len(digest) > 19:
        return f"{digest[:19]}..."
    return digest


def is_protected_rule_id(rule_id: Any, extra: Optional[list] = None) -> bool:
    if not isinstance(rule_id, str) or not rule_id:
        return False
    if rule_id in RESERVED_SAFETY_RULE_IDS:
        return True
    if any(rule_id.startswith(p) for p in RESERVED_SAFETY_PREFIXES):
        return True
    return bool(extra) and rule_id in extra


def scan_privilege_expansion(value: Any, path_prefix: str = "pack") -> list[dict]:
    issues: list[dict] = []

    def walk(v: Any, p: str) -> None:
        if isinstance(v, list):
            for i, item in enumerate(v):
                walk(item, f"{p}[{i}]")
            return
        if not _is_plain(v):
            return
        for k, child in v.items():
            cp = f"{p}.{k}"
            if k in FORBIDDEN_PRIVILEGE_KEYS:
                issues.append(_issue(E["UNKNOWN_KEY"], cp,
                                     f'{cp}: packs cannot declare "{k}" '
                                     "(tool permission expansion, spend authorization, or safety bypass is forbidden)"))
            walk(child, cp)

    walk(value, path_prefix)
    return issues


def assert_pack_no_privilege_expansion(pack: Any) -> dict:
    issues: list[dict] = []
    if not _is_plain(pack):
        issues.append(_issue(E["INVALID_TYPE"], "pack", "pack: expected plain object"))
        return {"ok": False, "errors": [i["message"] for i in issues], "issues": issues}
    issues.extend(scan_privilege_expansion(pack))
    rules = pack.get("rules")
    if isinstance(rules, list):
        for idx, rule in enumerate(rules):
            if not _is_plain(rule) or not _is_plain(rule.get("do")):
                continue
            for action_key in rule["do"]:
                if action_key not in ("tell", "change", "refuse", "review"):
                    issues.append(_issue(E["UNKNOWN_KEY"], f"pack.rules[{idx}].do.{action_key}",
                                         f'pack.rules[{idx}].do.{action_key}: unauthorized action "{action_key}" '
                                         "(packs cannot execute commands, expand tool permissions, or authorize spending)"))
    return {"ok": not issues, "errors": [i["message"] for i in issues], "issues": issues}


# ---------------------------------------------------------------------------
# budgets: ceilings clamp candidates, never relax
# ---------------------------------------------------------------------------

def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _clamp_max(ceiling: Any, requested: Any, path: str, clamped: list) -> Any:
    if requested is None and path not in _REQUESTED_PRESENT:
        return ceiling
    if ceiling is not None:
        if not _is_num(requested) or requested > ceiling:
            clamped.append({"path": path, "requested": requested, "ceiling": ceiling,
                            "effective": ceiling, "reason": "cannot relax user/adapter ceiling"})
            return ceiling
        return max(0, requested)
    if _is_num(requested) and requested >= 0:
        return requested
    return ceiling


def _clamp_min(ceiling: Any, requested: Any, path: str, clamped: list) -> Any:
    if requested is None and path not in _REQUESTED_PRESENT:
        return ceiling
    if not _is_num(requested) or requested < ceiling:
        clamped.append({"path": path, "requested": requested, "ceiling": ceiling,
                        "effective": ceiling, "reason": "cannot reduce minimum cooldown below user/adapter floor"})
        return ceiling
    return requested


def _clamp_true_lock(ceiling: Any, requested: Any, path: str, clamped: list) -> Any:
    if requested is None and path not in _REQUESTED_PRESENT:
        return ceiling
    if ceiling is True and requested is not True:
        clamped.append({"path": path, "requested": requested, "ceiling": True,
                        "effective": True, "reason": "cannot disable user/adapter safety invariant"})
        return True
    return bool(requested)


class _PresentTracker(dict):
    pass


_REQUESTED_PRESENT: set = set()


def _merge_section(base: dict, over: Any) -> dict:
    out = dict(base)
    if _is_plain(over):
        out.update(over)
    return out


def enforce_budget_ceilings(user_ceilings: Optional[dict] = None,
                            candidate_budgets: Optional[dict] = None) -> dict:
    """Candidates may tighten limits, never relax them."""
    global _REQUESTED_PRESENT
    user = user_ceilings if _is_plain(user_ceilings) else {}
    base = {
        "start": _merge_section(DEFAULT_BUDGETS["start"], user.get("start")),
        "mid_session": _merge_section(DEFAULT_BUDGETS["mid_session"], user.get("mid_session")),
        "retries": _merge_section(DEFAULT_BUDGETS["retries"], user.get("retries")),
        "parent_task_limits": _merge_section(DEFAULT_BUDGETS["parent_task_limits"], user.get("parent_task_limits")),
    }
    if not _is_plain(candidate_budgets):
        return {"effective": base, "clamped": [], "was_clamped": False}

    clamped: list[dict] = []
    c_start = candidate_budgets.get("start") if _is_plain(candidate_budgets.get("start")) else {}
    c_mid = candidate_budgets.get("mid_session") if _is_plain(candidate_budgets.get("mid_session")) else {}
    c_ret = candidate_budgets.get("retries") if _is_plain(candidate_budgets.get("retries")) else {}
    c_par = candidate_budgets.get("parent_task_limits") if _is_plain(candidate_budgets.get("parent_task_limits")) else {}

    # Track which keys were actually present (absent != None request).
    _REQUESTED_PRESENT = set()
    for sec, c in (("start", c_start), ("mid_session", c_mid), ("retries", c_ret), ("parent_task_limits", c_par)):
        for k in c:
            _REQUESTED_PRESENT.add(f"budgets.{sec}.{k}")

    effective = {
        "start": {
            "max_bytes": _clamp_max(base["start"].get("max_bytes"), c_start.get("max_bytes"), "budgets.start.max_bytes", clamped),
            "max_tokens": _clamp_max(base["start"].get("max_tokens"), c_start.get("max_tokens"), "budgets.start.max_tokens", clamped),
            "max_messages": _clamp_max(base["start"].get("max_messages"), c_start.get("max_messages"), "budgets.start.max_messages", clamped),
            "stable_prefix": _clamp_true_lock(base["start"].get("stable_prefix"), c_start.get("stable_prefix"), "budgets.start.stable_prefix", clamped),
        },
        "mid_session": {
            "max_messages_per_turn": _clamp_max(base["mid_session"].get("max_messages_per_turn"), c_mid.get("max_messages_per_turn"), "budgets.mid_session.max_messages_per_turn", clamped),
            "max_bytes_per_turn": _clamp_max(base["mid_session"].get("max_bytes_per_turn"), c_mid.get("max_bytes_per_turn"), "budgets.mid_session.max_bytes_per_turn", clamped),
            "default_cooldown_turns": _clamp_min(base["mid_session"].get("default_cooldown_turns"), c_mid.get("default_cooldown_turns"), "budgets.mid_session.default_cooldown_turns", clamped),
            "append_at_turn_tail": _clamp_true_lock(base["mid_session"].get("append_at_turn_tail"), c_mid.get("append_at_turn_tail"), "budgets.mid_session.append_at_turn_tail", clamped),
        },
        "retries": {
            "max_tool_refusals_per_session": _clamp_max(base["retries"].get("max_tool_refusals_per_session"), c_ret.get("max_tool_refusals_per_session"), "budgets.retries.max_tool_refusals_per_session", clamped),
            "max_finish_refusals_per_session": _clamp_max(base["retries"].get("max_finish_refusals_per_session"), c_ret.get("max_finish_refusals_per_session"), "budgets.retries.max_finish_refusals_per_session", clamped),
            "max_refusals_per_unresolved_state": _clamp_max(base["retries"].get("max_refusals_per_unresolved_state"), c_ret.get("max_refusals_per_unresolved_state"), "budgets.retries.max_refusals_per_unresolved_state", clamped),
            "max_review_passes_per_session": _clamp_max(base["retries"].get("max_review_passes_per_session"), c_ret.get("max_review_passes_per_session"), "budgets.retries.max_review_passes_per_session", clamped),
            "max_review_depth": _clamp_max(base["retries"].get("max_review_depth"), c_ret.get("max_review_depth"), "budgets.retries.max_review_depth", clamped),
        },
        "parent_task_limits": {
            "max_elapsed_ms": _clamp_max(base["parent_task_limits"].get("max_elapsed_ms"), c_par.get("max_elapsed_ms"), "budgets.parent_task_limits.max_elapsed_ms", clamped),
            "max_spend_usd": _clamp_max(base["parent_task_limits"].get("max_spend_usd"), c_par.get("max_spend_usd"), "budgets.parent_task_limits.max_spend_usd", clamped),
            "charge_reviews_and_retries": _clamp_true_lock(base["parent_task_limits"].get("charge_reviews_and_retries"), c_par.get("charge_reviews_and_retries"), "budgets.parent_task_limits.charge_reviews_and_retries", clamped),
        },
    }
    _REQUESTED_PRESENT = set()
    return {"effective": effective, "clamped": clamped, "was_clamped": len(clamped) > 0}


def enforce_tool_permissions(adapter_allowed_tools: Any, pack_or_config: Any) -> dict:
    allowed = sorted(set(adapter_allowed_tools or []))
    violations: list[str] = []
    if pack_or_config is not None:
        priv = assert_pack_no_privilege_expansion(pack_or_config)
        if not priv["ok"]:
            violations.extend(priv["errors"])
    return {"ok": not violations, "allowed_tools": allowed, "violations": violations}


def required_capabilities_for_rule(rule: Any) -> list[str]:
    if not _is_plain(rule) or not _is_plain(rule.get("when")) or not _is_plain(rule.get("do")):
        return []
    needed: list[str] = []
    event = rule["when"].get("event")
    do = rule["do"]
    if "tell" in do:
        needed.append("tell")
    if "change" in do:
        if event == "tool_call":
            needed.append("change_input")
        elif event == "tool_result":
            needed.append("change_output")
    if "refuse" in do:
        if event == "tool_call":
            needed.append("refuse_call")
        elif event == "finish":
            needed.append("refuse_finish")
    if "review" in do:
        needed.append("isolated_review")
    if _is_plain(rule.get("if_ignored")) and "refuse" in rule["if_ignored"]:
        if "refuse_finish" not in needed:
            needed.append("refuse_finish")
    return needed


def _cap_missing(rule: dict, capabilities: Any) -> list[str]:
    caps = capabilities.get("capabilities") if _is_plain(capabilities) and _is_plain(capabilities.get("capabilities")) else capabilities
    if not _is_plain(caps):
        caps = {}
    return [c for c in required_capabilities_for_rule(rule) if caps.get(c) is not True]


def filter_rules_for_model(resolved_rules: list, model: Any) -> dict:
    normalized = normalize_model_id(model)
    matched, excluded = [], []
    for resolved in resolved_rules or []:
        cond = ((resolved.get("rule") or {}).get("when") or {}).get("model")
        if matches_model_condition(cond, model):
            matched.append(resolved)
        else:
            excluded.append({
                "resolved": resolved,
                "reason": f'model "{model}" (normalized "{normalized}") does not match rule model condition',
            })
    return {"matched": matched, "excluded": excluded, "normalized_model": normalized}


# ---------------------------------------------------------------------------
# explain report
# ---------------------------------------------------------------------------

_STATUS_ORDER = ("active", "overridden", "disabled", "rejected")


def _layer_rank(layer: Any) -> int:
    try:
        return PACK_PRECEDENCE.index(layer)
    except ValueError:
        return len(PACK_PRECEDENCE)


def build_explain_report(resolution: Any) -> dict:
    if isinstance(resolution, list):
        raw_entries = resolution
        is_res = False
        res_ok = None
        model_raw = None
        packs = []
        warnings_src = []
        structured = None
        errors = []
    else:
        raw_entries = (resolution or {}).get("explain") or []
        is_res = True
        res_ok = (resolution or {}).get("ok")
        model_raw = (resolution or {}).get("model") if isinstance((resolution or {}).get("model"), str) and (resolution or {}).get("model", "").strip() else None
        packs = (resolution or {}).get("packs") or []
        warnings_src = (resolution or {}).get("warnings") or []
        structured = (resolution or {}).get("structured_warnings")
        errors = (resolution or {}).get("errors") or []
    entries = copy.deepcopy(list(raw_entries))
    entries.sort(key=lambda e: (_layer_rank(e.get("pack_layer")),
                                str(e.get("rule_id") or ""), str(e.get("pack_id") or "")))
    grouped: dict[str, list] = {"active": [], "overridden": [], "disabled": [], "rejected": []}
    for e in entries:
        grouped[e.get("status") if e.get("status") in grouped else "rejected"].append(e)
    if structured is not None:
        warnings = copy.deepcopy(structured)
    else:
        warnings = [{"message": w} if isinstance(w, str) else copy.deepcopy(w) for w in warnings_src]
    return {
        "ok": (len(grouped["rejected"]) == 0) if not is_res else bool(res_ok),
        "model": {"raw": model_raw, "normalized": normalize_model_id(model_raw)} if model_raw else None,
        "summary": {
            "total": len(entries),
            "active": len(grouped["active"]),
            "overridden": len(grouped["overridden"]),
            "disabled": len(grouped["disabled"]),
            "rejected": len(grouped["rejected"]),
        },
        "packs": copy.deepcopy(packs),
        "entries": entries,
        "grouped": grouped,
        "warnings": warnings,
        "errors": list(errors),
    }


def format_explain(inp: Any, *, full_digest: bool = False, show_packs: bool = True) -> str:
    if isinstance(inp, dict) and inp.get("grouped") and inp.get("summary"):
        report = inp
    else:
        report = build_explain_report(inp)
    lines = ["Modulator Rule Resolution (`explain`)"]
    s = report["summary"]
    lines.append(f"Summary: {s['active']} active, {s['overridden']} overridden, {s['disabled']} disabled, {s['rejected']} rejected ({s['total']} total)")
    if report.get("model"):
        lines.append(f"Model: {report['model']['raw']} (normalized: {report['model']['normalized']})")
    if show_packs and report.get("packs"):
        lines.append("")
        lines.append("Packs:")
        for p in report["packs"]:
            dstr = p.get("digest") if full_digest else _short_digest(p.get("digest"))
            path_str = f" path={p.get('source_path')}" if p.get("source_path") else " path=<in-memory>"
            status_str = f" [{p.get('status')}]" if p.get("status") else ""
            detected = f" loaded automatically because of {p.get('detected_from')}" if p.get("detected_from") else ""
            lines.append(f"  - {p.get('pack_id')} (layer={p.get('layer')}, v{p.get('version')}, digest={dstr}{path_str}){status_str}{detected}")
        if any(p.get("detected_from") for p in report["packs"]):
            lines.append('  To load no pack automatically, set "stacks": [] in .modulator/config.json or MODULATOR_STACK=none.')
    if report.get("errors"):
        lines.append("")
        lines.append("Errors:")
        for err in report["errors"]:
            lines.append(f"  ! {err}")
    if report.get("warnings"):
        lines.append("")
        lines.append("Warnings:")
        for w in report["warnings"]:
            code = f"[{w.get('code')}] " if isinstance(w, dict) and w.get("code") else ""
            msg = w.get("message") if isinstance(w, dict) else str(w)
            lines.append(f"  ! {code}{msg}")
    labels = {"active": "Active Rules", "overridden": "Overridden Rules",
              "disabled": "Disabled Rules", "rejected": "Rejected Rules"}
    for status in _STATUS_ORDER:
        items = report["grouped"].get(status) or []
        lines.append("")
        lines.append(f"{labels[status]} ({len(items)}):")
        if not items:
            lines.append("  (none)")
            continue
        for item in items:
            dstr = item.get("pack_digest") if full_digest else _short_digest(item.get("pack_digest"))
            origin = f"{item.get('pack_id')}@{item.get('pack_version')} [{item.get('pack_layer')}] digest={dstr}"
            path_part = f" path={item.get('source_path')}" if item.get("source_path") else " path=<in-memory>"
            detail = ""
            if status == "overridden" and item.get("overridden_by_pack_id"):
                by_layer = f" [{item['overridden_by_layer']}]" if item.get("overridden_by_layer") else ""
                by_ver = f"@{item['overridden_by_version']}" if item.get("overridden_by_version") else ""
                detail = f" -> overridden by {item['overridden_by_pack_id']}{by_ver}{by_layer}"
            elif status == "disabled":
                by = f" (by {item['disabled_by']})" if item.get("disabled_by") else ""
                reason = f": {item['reason']}" if item.get("reason") else ""
                detail = f"{by}{reason}"
            elif status == "rejected" and item.get("reason"):
                detail = f" -> {item['reason']}"
            lines.append(f"  - {item.get('rule_id')} <- {origin}{path_part}{detail}")
    return "\n".join(lines) + "\n"


def format_unsupported_rules(resolution: Any, *, host: str = "Hermes", adapter: str = "hermes") -> str:
    unsupported = (resolution or {}).get("unsupported_rules") or []
    if not unsupported:
        return ""
    return (f"modulator: {host} cannot run these rules, so they are off: "
            f"{', '.join(sorted(unsupported))}. See `modulator explain --adapter {adapter}`.\n")


# ---------------------------------------------------------------------------
# trust store
# ---------------------------------------------------------------------------

TRUST_STORE_SCHEMA_VERSION = "pathguided-modulator-trust-store/v2"


def default_state_dir() -> str:
    xdg = os.environ.get("XDG_STATE_HOME")
    base = xdg if (xdg and os.path.isabs(xdg)) else str(Path.home() / ".local" / "state")
    nxt = Path(base) / "modulator"
    legacy = Path(base) / "pi-modulator"
    if not nxt.exists() and legacy.exists():
        return str(legacy)
    return str(nxt)


def default_trust_store_path(state_dir: Optional[str] = None) -> str:
    return str(Path(state_dir or default_state_dir()) / "trust-store.json")


def _binding_key(canonical_repo: str, pack_id: str) -> str:
    return f"{canonical_repo}\x00{pack_id}"


def _bounded_id(prefix: str, *parts: Any) -> str:
    raw = "-".join([str(prefix)] + [str(p) for p in parts])
    raw = re.sub(r"[^A-Za-z0-9._:-]", "_", raw)
    if len(raw) <= 128:
        return raw
    h = hashlib.sha256(json.dumps(list(parts)).encode("utf-8")).hexdigest()
    return f"{prefix}-{h}"


def create_trust_audit_entry(*, event=None, repo_path=None, pack_id=None, digest=None,
                             previous_digest=None, source_path=None, reason=None,
                             interactive=False, timestamp=None) -> dict:
    ts = timestamp or _now_iso()
    return {
        "type": "unapproved_pack",
        "event": event or "pack_skipped",
        "repo_path": repo_path,
        "pack_id": pack_id,
        "digest": digest,
        "previous_digest": previous_digest,
        "source_path": source_path,
        "interactive": bool(interactive),
        "reason": reason,
        "timestamp": ts,
    }


def create_unapproved_pack_audit_record(*, session_id="pack-activation", phase="activation",
                                        role="build", mode="active", model="unknown-model",
                                        pack_id=None, pack_version="0.0.0", pack_digest=None,
                                        rule_id="unapproved-repo-pack", event_type="start",
                                        action_type="tell", turn=0, seq=0, reason=None,
                                        timestamp=None) -> dict:
    ts = timestamp or _now_iso()
    safe_pack = pack_id if (isinstance(pack_id, str) and _RE_SLUG.match(pack_id)) else "unapproved-pack"
    safe_rule = rule_id if (isinstance(rule_id, str) and _RE_SLUG.match(rule_id)) else "unapproved-repo-pack"
    safe_version = pack_version if (isinstance(pack_version, str)
                                    and re.match(r"^[0-9]+\.[0-9]+\.[0-9]+([+-][0-9A-Za-z.-]+)?$", pack_version)) else "0.0.0"
    safe_digest = pack_digest if (isinstance(pack_digest, str) and _RE_SHA256.match(pack_digest)) else None
    normalized = normalize_model_id(model)
    record = {
        "schema_version": SCHEMA_VERSIONS["RECORD"],
        "record_id": _bounded_id("audit-unapproved", session_id, safe_pack, safe_rule, safe_digest, ts, str(seq)),
        "session_id": session_id,
        "phase": phase,
        "role": role,
        "mode": mode,
        "opportunity": {
            "event_type": event_type,
            "turn": turn,
            "seq": seq,
            "call_id": None,
            "rule_id": safe_rule,
            "pack_id": safe_pack,
            "pack_layer": "team",
            "pack_version": safe_version,
            "pack_digest": safe_digest,
            "engine_version": ENGINE_CONTRACT_VERSION,
            "model": model or "unknown-model",
            **({"normalized_model": normalized} if normalized else {}),
            "action_type": action_type,
            "target": "start" if event_type == "start" else "output",
            "obligation_armed": False,
            "obligation_id": None,
        },
        "decision": {"status": "suppressed", "suppression_reason": "unapproved_pack"},
        "delivery": {"status": "not_attempted", "injected_bytes": 0, "proposed_bytes": 0, "prompt_position": None},
        "response": {"status": "none", "detail": str(reason or "Repository pack is not approved for this repository and digest.")[:1000]},
        "cost": {"direct": {"injected_bytes": 0}, "total": None},
        "trace": {"incomplete": False, "redacted": False, "replayable": True, "timestamp": ts},
    }
    check = validate_record(record)
    if not check["ok"]:
        raise ValueError(f"Failed to construct valid unapproved_pack audit record: {'; '.join(check['errors'])}")
    return record


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class TrustStore:
    """File-backed (path, pack_id, digest) trust store. Fails closed."""

    def __init__(self, store_path: Optional[str] = None, state_dir: Optional[str] = None, now=None):
        self.store_path = str(Path(store_path).resolve()) if store_path else default_trust_store_path(state_dir)
        self._now = now

    def _now_iso(self) -> str:
        return self._now() if callable(self._now) else _now_iso()

    def _check_location(self, canonical_repo: Optional[str]) -> None:
        if canonical_repo and is_inside_dir(self.store_path, canonical_repo):
            raise ValueError(f"trust store must live outside the repo: {self.store_path}")

    def _read(self) -> dict:
        p = Path(self.store_path)
        if not p.exists():
            return {"schema_version": TRUST_STORE_SCHEMA_VERSION, "approvals": {}}
        try:
            parsed = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"Corrupt trust store JSON at {self.store_path}: {exc}") from exc
        if not _is_plain(parsed) or parsed.get("schema_version") != TRUST_STORE_SCHEMA_VERSION \
                or not _is_plain(parsed.get("approvals")):
            raise ValueError(f"Invalid trust store format at {self.store_path}")
        return parsed

    def _write(self, data: dict) -> None:
        p = Path(self.store_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, p)

    def _resolve_inputs(self, *, repo_path, pack_id=None, digest=None, pack=None):
        canonical_repo = canonicalize_repo_path(repo_path)
        if canonical_repo is None:
            raise ValueError(f"Invalid repoPath {repo_path!r}")
        resolved_id, resolved_digest, declared_mismatch = pack_id, digest, False
        if pack is not None:
            if not _is_plain(pack):
                raise TypeError("pack must be a plain rule pack object")
            if pack_id is not None and pack_id != pack.get("pack_id"):
                raise ValueError("Provided packId does not match pack.pack_id")
            resolved_id = pack.get("pack_id")
            computed = _digest_of(pack)
            if "digest" in pack and pack.get("digest") != computed:
                declared_mismatch = True
            if resolved_digest is not None and resolved_digest != computed:
                raise ValueError(f"Provided digest ({resolved_digest}) does not match computed pack digest ({computed})")
            resolved_digest = computed
        if not isinstance(resolved_id, str) or not _RE_SLUG.match(resolved_id):
            raise ValueError(f'Invalid packId "{resolved_id}": must match slug')
        if not isinstance(resolved_digest, str) or not _RE_SHA256.match(resolved_digest):
            raise ValueError(f'Invalid pack digest "{resolved_digest}": expected sha256:<64-hex>')
        return canonical_repo, resolved_id, resolved_digest, declared_mismatch

    def approve(self, *, repo_path, pack_id=None, digest=None, pack=None,
                pack_version=None, source_path=None, approved_by="operator") -> dict:
        if pack is not None:
            if pack.get("layer") != "team":
                raise ValueError(f'Only team repository packs require/accept trust approval (got layer "{pack.get("layer")}")')
            sec = assert_pack_no_privilege_expansion(pack)
            if not sec["ok"]:
                raise ValueError(f"Refused to approve pack with privilege expansion: {'; '.join(sec['errors'])}")
        canonical_repo, resolved_id, resolved_digest, declared_mismatch = self._resolve_inputs(
            repo_path=repo_path, pack_id=pack_id, digest=digest, pack=pack)
        if declared_mismatch:
            raise ValueError(f'Refused to approve pack "{resolved_id}": embedded pack.digest does not match computed digest {resolved_digest}')
        self._check_location(canonical_repo)
        data = self._read()
        key = _binding_key(canonical_repo, resolved_id)
        existing = data["approvals"].get(key)
        ts = self._now_iso()
        history = list(existing.get("history") or []) if existing else []
        renewed = bool(existing and (existing.get("digest") != resolved_digest or existing.get("status") == "revoked"))
        previous_digest = (existing or {}).get("digest")
        if existing:
            history.append({
                "action": "reapproved_after_revoke" if existing.get("status") == "revoked" else "renewed",
                "previous_digest": existing.get("digest"),
                "new_digest": resolved_digest,
                "timestamp": ts,
                "by": approved_by,
            })
        else:
            history.append({"action": "approved", "new_digest": resolved_digest, "timestamp": ts, "by": approved_by})
        entry = {
            "repo_path": canonical_repo,
            "pack_id": resolved_id,
            "digest": resolved_digest,
            "pack_version": pack_version or (pack or {}).get("version") or (existing or {}).get("pack_version"),
            "source_path": str(Path(source_path).resolve()) if source_path else (existing or {}).get("source_path"),
            "status": "approved",
            "approved_at": ts,
            "approved_by": approved_by,
            "revoked_at": None,
            "revoke_reason": None,
            "history": history,
        }
        data["approvals"][key] = entry
        self._write(data)
        return {"approved": True, "renewed": renewed, "previous_digest": previous_digest, "entry": copy.deepcopy(entry)}

    def check(self, *, repo_path, pack_id=None, digest=None, pack=None, source_path=None,
              interactive=False, session_id="pack-activation", model="unknown-model") -> dict:
        ts = self._now_iso()
        if pack is not None:
            sec = assert_pack_no_privilege_expansion(pack)
            if not sec["ok"]:
                canonical_repo = canonicalize_repo_path(repo_path)
                pid = pack.get("pack_id") if isinstance(pack.get("pack_id"), str) else (pack_id or "unknown-pack")
                computed = _digest_of(pack)
                reason = f'Pack "{pid}" rejected: {"; ".join(sec["errors"])}'
                return {
                    "approved": False, "status": "privilege_violation",
                    "repo_path": canonical_repo, "pack_id": pid, "digest": computed,
                    "previous_digest": None, "reason": reason,
                    "warning": {"code": E["UNAPPROVED_PACK"], "status": "privilege_violation",
                                "repo_path": canonical_repo, "pack_id": pid, "digest": computed,
                                "source_path": source_path, "message": reason},
                    "audit_entry": create_trust_audit_entry(event="privilege_violation", repo_path=canonical_repo,
                                                            pack_id=pid, digest=computed, source_path=source_path,
                                                            reason=reason, interactive=interactive, timestamp=ts),
                    "audit_record": create_unapproved_pack_audit_record(
                        session_id=session_id, model=model, pack_id=pid,
                        pack_version=pack.get("version"), pack_digest=computed, reason=reason, timestamp=ts),
                }
        canonical_repo, resolved_id, resolved_digest, declared_mismatch = self._resolve_inputs(
            repo_path=repo_path, pack_id=pack_id, digest=digest, pack=pack)
        self._check_location(canonical_repo)
        data = self._read()
        existing = data["approvals"].get(_binding_key(canonical_repo, resolved_id))

        def _denied(status: str, reason: str, code: str) -> dict:
            return {
                "approved": False, "status": status,
                "repo_path": canonical_repo, "pack_id": resolved_id, "digest": resolved_digest,
                "previous_digest": (existing or {}).get("digest"), "reason": reason,
                "warning": {"code": code, "status": status, "repo_path": canonical_repo,
                            "pack_id": resolved_id, "digest": resolved_digest,
                            "previous_digest": (existing or {}).get("digest"),
                            "source_path": source_path, "message": reason},
                "audit_entry": create_trust_audit_entry(event=status, repo_path=canonical_repo, pack_id=resolved_id,
                                                        digest=resolved_digest,
                                                        previous_digest=(existing or {}).get("digest"),
                                                        source_path=source_path, reason=reason,
                                                        interactive=interactive, timestamp=ts),
                "audit_record": create_unapproved_pack_audit_record(
                    session_id=session_id, model=model, pack_id=resolved_id,
                    pack_version=(pack or {}).get("version") if pack else None,
                    pack_digest=resolved_digest, reason=reason, timestamp=ts),
            }

        if declared_mismatch:
            return _denied("digest_mismatch",
                           f'Repository pack "{resolved_id}" failed digest verification '
                           f"(embedded digest does not match computed {resolved_digest}); skipping fail-closed.",
                           E["INVALID_DIGEST"])
        if not existing:
            return _denied("unapproved",
                           f'Repository pack "{resolved_id}" ({resolved_digest}) is not approved for this repository.',
                           E["UNAPPROVED_PACK"])
        if existing.get("status") == "revoked":
            return _denied("revoked",
                           f'Repository pack "{resolved_id}" approval was revoked; re-approve to activate.',
                           E["UNAPPROVED_PACK"])
        if existing.get("digest") != resolved_digest:
            return _denied("digest_changed",
                           f'Repository pack "{resolved_id}" changed since approval '
                           f'(approved {existing.get("digest")}, current {resolved_digest}); skipping fail-closed.',
                           E["UNAPPROVED_PACK"])
        return {"approved": True, "status": "approved", "repo_path": canonical_repo,
                "pack_id": resolved_id, "digest": resolved_digest,
                "previous_digest": existing.get("digest"), "entry": copy.deepcopy(existing)}

    def revoke(self, *, repo_path, pack_id=None, digest=None, pack=None, reason="revoked by operator") -> dict:
        canonical_repo, resolved_id, resolved_digest, _mismatch = self._resolve_inputs(
            repo_path=repo_path, pack_id=pack_id, digest=digest, pack=pack)
        self._check_location(canonical_repo)
        data = self._read()
        key = _binding_key(canonical_repo, resolved_id)
        existing = data["approvals"].get(key)
        if not existing:
            return {"revoked": False, "entry": None}
        ts = self._now_iso()
        existing = dict(existing)
        existing["status"] = "revoked"
        existing["revoked_at"] = ts
        existing["revoke_reason"] = reason
        existing.setdefault("history", []).append(
            {"action": "revoked", "previous_digest": existing.get("digest"), "timestamp": ts, "reason": reason})
        data["approvals"][key] = existing
        self._write(data)
        return {"revoked": True, "entry": copy.deepcopy(existing)}

    def list_approvals(self, repo_path: Optional[str] = None) -> list[dict]:
        data = self._read()
        out = list(data["approvals"].values())
        if repo_path:
            canon = canonicalize_repo_path(repo_path)
            out = [e for e in out if e.get("repo_path") == canon]
        return copy.deepcopy(out)


def create_trust_store(*, store_path=None, state_dir=None, now=None) -> TrustStore:
    return TrustStore(store_path=store_path, state_dir=state_dir, now=now)


# ---------------------------------------------------------------------------
# record store (JSONL, append-only snapshots, validated)
# ---------------------------------------------------------------------------

_REDACTION_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"(?i)(api[_-]?key|password|secret|token)\s*[:=]\s*\S+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
]


def redact_text(text: Any) -> str:
    if not isinstance(text, str):
        return text if text is None else str(text)
    out = text
    for pat in _REDACTION_PATTERNS:
        out = pat.sub("[redacted]", out)
    return out


def redact_record(record: dict) -> dict:
    def walk(v: Any) -> Any:
        if isinstance(v, str):
            return redact_text(v)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v
    return walk(copy.deepcopy(record))


def default_records_dir(state_dir: Optional[str] = None) -> str:
    return str(Path(state_dir or default_state_dir()) / "records")


def _safe_session_filename(session_id: Any) -> str:
    sid = str(session_id or "")
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", sid)[:120] or "session"
    return f"{safe}.jsonl"


class RecordStore:
    """Append-only JSONL sink. Snapshots of the same record replace earlier
    ones when read back (latest wins). Writes outside the repo only."""

    def __init__(self, *, state_dir=None, records_dir=None, repo_path=None,
                 allow_inside_repo=False, now=None, on_write_error=None):
        self.state_dir = str(Path(state_dir or default_state_dir()).resolve())
        self.records_dir = str(Path(records_dir or default_records_dir(self.state_dir)).resolve())
        self.repo_path = canonicalize_repo_path(repo_path) if repo_path else None
        self.allow_inside_repo = allow_inside_repo
        self._now = now
        self.on_write_error = on_write_error
        self._stopped = False
        self._check_location()

    def _now_iso(self) -> str:
        return self._now() if callable(self._now) else _now_iso()

    def _check_location(self) -> None:
        if not self.allow_inside_repo and self.repo_path and is_inside_dir(self.records_dir, self.repo_path):
            raise ValueError(f"records dir must live outside the repo: {self.records_dir}")

    def write(self, record: dict) -> None:
        check = validate_record(record)
        if not check["ok"]:
            raise ValueError(f"Refused invalid record:\n- {'; '.join(check['errors'])}")
        snapshot = copy.deepcopy(record)
        if not (snapshot.get("trace") or {}).get("timestamp"):
            snapshot.setdefault("trace", {})["timestamp"] = self._now_iso()
        snapshot = redact_record(snapshot)
        target = Path(self.records_dir) / _safe_session_filename(snapshot.get("session_id"))
        line = json.dumps(snapshot, ensure_ascii=False) + "\n"
        if self._stopped:
            return
        try:
            self._check_location()
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception as exc:  # noqa: BLE001
            if not self.on_write_error:
                raise
            self._stopped = True
            self.on_write_error(exc)

    def _read_entries(self, session_id: Optional[str] = None) -> list[dict]:
        self._check_location()
        root = Path(self.records_dir)
        if session_id is not None:
            files = [root / _safe_session_filename(session_id)]
        elif root.exists():
            files = sorted(root.glob("*.jsonl"))
        else:
            files = []
        by_key: dict[str, dict] = {}
        order = 0
        for f in files:
            if not f.exists():
                continue
            for idx, line in enumerate(f.read_text(encoding="utf-8").splitlines()):
                if not line.strip():
                    continue
                try:
                    parsed = json.loads(line)
                except Exception as exc:  # noqa: BLE001
                    raise ValueError(f"Invalid JSON at {f} line {idx + 1}") from exc
                if not validate_record(parsed)["ok"] \
                        or _safe_session_filename(parsed.get("session_id")) != f.name \
                        or (session_id is not None and parsed.get("session_id") != session_id):
                    raise ValueError(f"Invalid record or session mismatch at {f} line {idx + 1}")
                order += 1
                by_key[f"{parsed.get('session_id')}\x00{parsed.get('record_id')}"] = {
                    "record": parsed, "order": order}
        return sorted(by_key.values(), key=lambda e: e["order"])

    def read_all(self, session_id: Optional[str] = None) -> list[dict]:
        return [copy.deepcopy(e["record"]) for e in self._read_entries(session_id)]

    def read_session(self, session_id: str) -> list[dict]:
        if not isinstance(session_id, str) or not session_id:
            raise TypeError("sessionId must be a non-empty string")
        return self.read_all(session_id)

    def list_sessions(self) -> list[str]:
        return sorted({e["record"].get("session_id") for e in self._read_entries()})

    def prune(self, *, max_age_days=None, max_records=None) -> dict:
        if max_age_days is None and max_records is None:
            raise ValueError("Explicit retention pruning requires maxAgeDays and/or maxRecords")
        if max_age_days is not None and (not _is_num(max_age_days) or max_age_days < 0):
            raise ValueError("maxAgeDays must be a non-negative finite number")
        if max_records is not None and (not isinstance(max_records, int) or isinstance(max_records, bool) or max_records < 0):
            raise ValueError("maxRecords must be a non-negative integer")
        from datetime import datetime, timezone
        cutoff = None
        if max_age_days is not None:
            cutoff = datetime.now(timezone.utc).timestamp() - max_age_days * 86400
        entries = self._read_entries()
        removed = 0
        kept = list(entries)
        if cutoff is not None:
            before = len(kept)
            kept = [e for e in kept
                    if not (isinstance(e["record"].get("trace", {}).get("timestamp"), str)
                            and _parse_ts(e["record"]["trace"]["timestamp"]) is not None
                            and _parse_ts(e["record"]["trace"]["timestamp"]) < cutoff)]
            removed += before - len(kept)
        if max_records is not None and len(kept) > max_records:
            removed += len(kept) - max_records
            kept = kept[-max_records:] if max_records > 0 else []
        # rewrite remaining grouped by session
        grouped: dict[str, list[dict]] = {}
        for e in kept:
            grouped.setdefault(e["record"].get("session_id"), []).append(e["record"])
        for sid, recs in grouped.items():
            target = Path(self.records_dir) / _safe_session_filename(sid)
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8") as fh:
                for r in recs:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        return {"removed": removed, "kept": len(kept)}


def _parse_ts(ts: str) -> Optional[float]:
    from datetime import datetime
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        return None


def create_record_store(**kwargs: Any) -> RecordStore:
    return RecordStore(**kwargs)


# ---------------------------------------------------------------------------
# pack loading / discovery / repo config
# ---------------------------------------------------------------------------

MODULATOR_DIR_NAME = ".modulator"
MODULATOR_CONFIG_FILE = "config.json"
MODULATOR_PACK_FILE = "pack.json"
MODULATOR_RULES_FILE = "rules.json"
_PRIVILEGE_REJECT_KEYS = FORBIDDEN_PRIVILEGE_KEYS | {"capabilities", "adapter_capabilities"}


def validate_repo_config(config: Any) -> dict:
    """Fail closed on unknown/privilege keys, bad stacks, bad budgets."""
    issues: list[dict] = []
    if not _is_plain(config):
        issues.append(_issue(E["INVALID_TYPE"], "config", "config: expected plain object"))
        return {"ok": False, "errors": [i["message"] for i in issues], "issues": issues}

    allowed = {"budgets", "stacks", "disabled_rules", "include_universal", "mode"}
    for k in config:
        if k in _PRIVILEGE_REJECT_KEYS:
            issues.append(_issue(E["UNKNOWN_KEY"], f"config.{k}",
                                 f'config.{k}: repositories cannot set "{k}" '
                                 "(permission/spend/capability escalation is forbidden)"))
        elif k not in allowed:
            issues.append(_issue(E["UNKNOWN_KEY"], f"config.{k}", f"config.{k}: unknown config key"))
    if "stacks" in config:
        stacks = config["stacks"]
        if not isinstance(stacks, list) or not all(isinstance(s, str) and _RE_STACK_NAME.match(s) for s in stacks):
            issues.append(_issue(E["INVALID_FORMAT"], "config.stacks", "config.stacks: expected list of stack names"))
    if "disabled_rules" in config:
        dr = config["disabled_rules"]
        if not isinstance(dr, list) or not all(isinstance(x, str) for x in dr):
            issues.append(_issue(E["INVALID_TYPE"], "config.disabled_rules", "config.disabled_rules: expected string[]"))
        else:
            for rid in dr:
                if is_protected_rule_id(rid):
                    issues.append(_issue(E["UNKNOWN_KEY"], f"config.disabled_rules.{rid}",
                                         f'config.disabled_rules.{rid}: cannot disable reserved safety rule "{rid}"', rid))
    if "include_universal" in config and not isinstance(config["include_universal"], bool):
        issues.append(_issue(E["INVALID_TYPE"], "config.include_universal", "config.include_universal: expected boolean"))
    if "mode" in config and config["mode"] not in ("active", "silent", "off", "replay"):
        issues.append(_issue(E["INVALID_ENUM"], "config.mode", f'config.mode: {config["mode"]!r} invalid'))
    budgets = config.get("budgets")
    if budgets is not None:
        if not _is_plain(budgets):
            issues.append(_issue(E["INVALID_TYPE"], "config.budgets", "config.budgets: expected object"))
        else:
            for sec in ("start", "mid_session", "retries", "parent_task_limits"):
                if sec in budgets and not _is_plain(budgets[sec]):
                    issues.append(_issue(E["INVALID_TYPE"], f"config.budgets.{sec}", f"config.budgets.{sec}: expected object"))
            for path, val, kind in _budget_violations(budgets):
                issues.append(_issue(E["INVALID_RANGE"], path, val))
    return {"ok": not issues, "errors": [i["message"] for i in issues], "issues": issues}


def _budget_violations(budgets: dict) -> list[tuple[str, str, str]]:
    out = []
    known = {
        "start": {"max_bytes", "max_tokens", "max_messages", "stable_prefix"},
        "mid_session": {"max_messages_per_turn", "max_bytes_per_turn", "default_cooldown_turns", "append_at_turn_tail"},
        "retries": {"max_tool_refusals_per_session", "max_finish_refusals_per_session",
                    "max_refusals_per_unresolved_state", "max_review_passes_per_session", "max_review_depth"},
        "parent_task_limits": {"max_elapsed_ms", "max_spend_usd", "charge_reviews_and_retries"},
    }
    for sec, vals in budgets.items():
        if sec not in known:
            out.append((f"config.budgets.{sec}", f"config.budgets.{sec}: unknown budget section", "unknown"))
            continue
        if not _is_plain(vals):
            continue
        for k, v in vals.items():
            if k not in known[sec]:
                out.append((f"config.budgets.{sec}.{k}", f"config.budgets.{sec}.{k}: unknown budget key", "unknown"))
            elif not isinstance(v, bool) and v is not None and not _is_num(v):
                out.append((f"config.budgets.{sec}.{k}", f"config.budgets.{sec}.{k}: expected number or null", "type"))
            elif _is_num(v) and v < 0:
                out.append((f"config.budgets.{sec}.{k}", f"config.budgets.{sec}.{k}: must be >= 0", "range"))
    return out


def _read_json_file(path: Path) -> tuple[bool, Any, Optional[str], Optional[str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, None, E["MISSING_REQUIRED"], f"{path}: pack file not found"
    except Exception as exc:  # noqa: BLE001
        return False, None, "READ_ERROR", f"{path}: {exc}"
    try:
        return True, json.loads(text), None, None
    except Exception as exc:  # noqa: BLE001
        return False, None, E["INVALID_FORMAT"], f"{path}: invalid JSON ({exc})"


def default_bundled_packs_dir() -> str:
    return str(Path(__file__).resolve().parent.parent / "packs")


def load_pack_file(file_path: Any, *, expected_layer=None, source_kind="explicit",
                   repo_path=None, registry=None, verify_digest=True,
                   validate_schema=True) -> dict:
    abs_path = str(Path(file_path).resolve())
    ok, value, code, err = _read_json_file(Path(abs_path))
    if not ok:
        return {"ok": False, "loaded": None, "errors": [err],
                "issues": [_issue(code or E["INVALID_FORMAT"], abs_path, err or "unreadable")]}
    pack_obj = value
    if not _is_plain(pack_obj):
        msg = f"{abs_path}: expected plain rule pack JSON object"
        return {"ok": False, "loaded": None, "errors": [msg],
                "issues": [_issue(E["INVALID_TYPE"], abs_path, msg)]}
    issues: list[dict] = []
    issues.extend(assert_pack_no_privilege_expansion(pack_obj)["issues"])
    computed = _digest_of(pack_obj)
    declared = pack_obj.get("digest") if isinstance(pack_obj.get("digest"), str) else None
    if verify_digest and declared is not None and declared != computed:
        issues.append(_issue(E["INVALID_DIGEST"], f"{abs_path}:pack.digest",
                             f"{abs_path}: pack digest mismatch (declared {declared}, computed {computed})"))
    if expected_layer and expected_layer in PACK_LAYER_SET and pack_obj.get("layer") != expected_layer:
        issues.append(_issue(E["LAYER_MISMATCH"], f"{abs_path}:pack.layer",
                             f'{abs_path}: expected pack layer "{expected_layer}", found "{pack_obj.get("layer")}"'))
    if validate_schema:
        kw: dict[str, Any] = {}
        if registry is not None:
            kw = {
                "known_detectors": registry.detector_names() if hasattr(registry, "detector_names") else None,
                "known_transforms": registry.transform_names() if hasattr(registry, "transform_names") else None,
                "known_facts": registry.fact_names() if hasattr(registry, "fact_names") else None,
                "expect_detectors": registry.expect_detector_names() if hasattr(registry, "expect_detector_names") else None,
                "transform_targets": registry.transform_targets() if hasattr(registry, "transform_targets") else None,
            }
        res = validate_rule_pack(pack_obj, **kw)
        for iss in res["issues"]:
            if iss["code"] == E["INVALID_DIGEST"] and any(i["code"] == E["INVALID_DIGEST"] for i in issues):
                continue
            issues.append({**iss, "path": f"{abs_path}:{iss['path']}"})
    loaded = {
        "pack": pack_obj,
        "pack_id": pack_obj.get("pack_id") if isinstance(pack_obj.get("pack_id"), str) else Path(abs_path).stem,
        "layer": pack_obj.get("layer") if isinstance(pack_obj.get("layer"), str) else (expected_layer or "team"),
        "version": pack_obj.get("version") if isinstance(pack_obj.get("version"), str) else "0.0.0",
        "digest": computed,
        "declared_digest": declared,
        "source_path": abs_path,
        "source_kind": source_kind,
        "repo_path": canonicalize_repo_path(repo_path) if repo_path else None,
    }
    return {"ok": not issues, "loaded": loaded,
            "errors": [i["message"] for i in issues], "issues": issues}


def _find_pack_files(base: str, root: Path) -> list[str]:
    candidates: list[str] = []
    direct = f"{base}.json"
    if Path(direct).exists():
        candidates.append(direct)
    base_path = Path(base)
    if base_path.is_dir():
        pack_json = base_path / "pack.json"
        if pack_json.exists():
            candidates.append(str(pack_json))
        else:
            for f in sorted(base_path.glob("*.json")):
                candidates.append(str(f))
    # traversal guard: only inside root
    out = []
    for c in candidates:
        rc = Path(c).resolve()
        if rc == root.resolve() or is_inside_dir(str(rc), str(root)):
            out.append(str(rc))
    return out


def load_bundled_packs(*, packs_dir=None, stacks=None, include_universal=True,
                       require_universal=False, registry=None) -> dict:
    root = Path(packs_dir or default_bundled_packs_dir()).resolve()
    packs: list[dict] = []
    errors: list[str] = []
    issues: list[dict] = []

    def find_files(base: str) -> list[str]:
        try:
            return _find_pack_files(base, root)
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
            issues.append(_issue("READ_ERROR", base, str(exc)))
            return []

    is_default_root = (root == Path(default_bundled_packs_dir()).resolve())
    if include_universal or require_universal:
        base = str(root / "universal")
        files = find_files(base)
        if not files and require_universal:
            msg = f"Universal pack not found under {base}"
            errors.append(msg)
            issues.append(_issue("PACK_NOT_FOUND", base, msg))
        for f in files:
            res = load_pack_file(f, expected_layer="universal", source_kind="bundled_universal", registry=registry)
            if res["ok"] and res["loaded"]:
                loaded = dict(res["loaded"])
                if is_default_root:
                    loaded["default_pack"] = True
                packs.append(loaded)
            else:
                errors.extend(res["errors"])
                issues.extend(res["issues"])
    for stack_name in (stacks or []):
        if not isinstance(stack_name, str) or not _RE_STACK_NAME.match(stack_name):
            msg = f"Invalid stack pack name {stack_name!r}"
            errors.append(msg)
            issues.append(_issue(E["INVALID_FORMAT"], f"stacks.{stack_name}", msg))
            continue
        base = str(root / "stack" / stack_name)
        files = find_files(base)
        if not files:
            msg = f'Stack pack "{stack_name}" not found under {base}'
            errors.append(msg)
            issues.append(_issue("PACK_NOT_FOUND", base, msg))
            continue
        for f in files:
            res = load_pack_file(f, expected_layer="stack", source_kind="bundled_stack", registry=registry)
            if res["ok"] and res["loaded"]:
                packs.append(res["loaded"])
            else:
                errors.extend(res["errors"])
                issues.extend(res["issues"])
    return {"ok": not issues, "packs": packs, "errors": errors, "issues": issues}


def _normalize_shorthand_rules(payload: Any, repo_path: str) -> dict:
    """rules.json shorthand: a list of rules -> team pack envelope."""
    if isinstance(payload, list):
        pack_id = "team-" + (Path(repo_path).name or "repo")
        pack = {
            "schema_version": SCHEMA_VERSIONS["RULE_PACK"],
            "pack_id": _RE_SLUG.match(pack_id) and pack_id or "team-repo",
            "layer": "team",
            "version": "0.1.0",
            "owner": "local",
            "rules": payload,
        }
        pack["digest"] = _digest_of(pack)
        return {"ok": True, "pack": pack, "error": None}
    if _is_plain(payload) and isinstance(payload.get("rules"), list):
        return {"ok": True, "pack": payload, "error": None}
    return {"ok": False, "pack": None, "error": "rules.json: expected a rule list or a pack object with rules"}


def load_repo_config(repo_path: Any) -> dict:
    root = Path(repo_path) if repo_path else Path.cwd()
    cfg_path = root / MODULATOR_DIR_NAME / MODULATOR_CONFIG_FILE
    if not cfg_path.exists():
        return {"ok": True, "config": {}, "config_path": str(cfg_path), "found": False, "errors": [], "issues": []}
    ok, value, code, err = _read_json_file(cfg_path)
    if not ok:
        return {"ok": False, "config": {}, "config_path": str(cfg_path), "found": True,
                "errors": [err], "issues": [_issue(code or E["INVALID_FORMAT"], str(cfg_path), err or "bad config")]}
    check = validate_repo_config(value)
    return {"ok": check["ok"], "config": value if _is_plain(value) else {},
            "config_path": str(cfg_path), "found": True,
            "errors": check["errors"], "issues": check["issues"]}


def load_repo_modulator_dir(repo_path: Any, *, registry=None) -> dict:
    root = Path(repo_path).resolve()
    base = root / MODULATOR_DIR_NAME
    packs: list[dict] = []
    errors: list[str] = []
    issues: list[dict] = []
    for fname, kind in ((MODULATOR_PACK_FILE, "pack"), (MODULATOR_RULES_FILE, "rules")):
        f = base / fname
        if not f.exists():
            continue
        if kind == "rules":
            ok, value, code, err = _read_json_file(f)
            if not ok:
                errors.append(err or "rules unreadable")
                issues.append(_issue(code or E["INVALID_FORMAT"], str(f), err or "rules unreadable"))
                continue
            norm = _normalize_shorthand_rules(value, str(root))
            if not norm["ok"]:
                errors.append(norm["error"])
                issues.append(_issue(E["UNKNOWN_KEY"], str(f), norm["error"]))
                continue
            # write through validate path with computed digest
            pack_obj = norm["pack"]
            res = load_pack_file(str(f), expected_layer="team", source_kind="repo_team",
                                 repo_path=str(root), registry=registry, verify_digest=False)
            # rules.json shorthand has no embedded digest guarantee; trust the normalized pack
            if _is_plain(pack_obj):
                loaded = {
                    "pack": pack_obj,
                    "pack_id": pack_obj.get("pack_id"),
                    "layer": "team",
                    "version": pack_obj.get("version") or "0.1.0",
                    "digest": _digest_of(pack_obj),
                    "declared_digest": pack_obj.get("digest"),
                    "source_path": str(f),
                    "source_kind": "repo_team",
                    "repo_path": str(root),
                }
                packs.append(loaded)
            else:
                errors.extend(res["errors"])
                issues.extend(res["issues"])
        else:
            res = load_pack_file(str(f), expected_layer="team", source_kind="repo_team",
                                 repo_path=str(root), registry=registry)
            if res["ok"] and res["loaded"]:
                packs.append(res["loaded"])
            else:
                errors.extend(res["errors"])
                issues.extend(res["issues"])
    return {"ok": not issues, "packs": packs, "errors": errors, "issues": issues}


# ---------------------------------------------------------------------------
# stack detection (git ls-files, depth <= 3, skip deps/test folders)
# ---------------------------------------------------------------------------

_STACK_MARKERS = {
    "typescript-node": ["tsconfig.json"],
    "elixir": ["mix.exs"],
    "rust": ["Cargo.toml"],
    "go": ["go.mod"],
}


def _read_small_inside(root: Path, rel: str) -> Optional[str]:
    try:
        target = (root / rel).resolve()
        if not is_inside_dir(str(target), str(root)):
            return None
        if not target.is_file() or target.stat().st_size > 1024 * 1024:
            return None
        return target.read_text(encoding="utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        return None


def _git_ls_files(root: Path, names: list[str]) -> list[str]:
    patterns: list[str] = []
    for name in names:
        for depth in range(1, 4):
            patterns.append(f":(glob){'*/' * depth}{name}")
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", *patterns],
            cwd=str(root), capture_output=True, text=True, timeout=10, check=False)
        if out.returncode != 0:
            return []
        return [p for p in out.stdout.split("\x00") if p]
    except Exception:  # noqa: BLE001
        return []


def detect_stacks(root: Any) -> list[dict]:
    root_path = Path(root).resolve() if root else Path.cwd()
    names = ["mix.exs", "tsconfig.json", "package.json", "Cargo.toml", "go.mod",
             "pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini", "mypy.ini", ".mypy.ini"]
    skipped = {"node_modules", "deps", "_build", "vendor", "test", "tests",
               "fixtures", "__fixtures__", "examples"}
    tracked = []
    for p in _git_ls_files(root_path, names):
        if any(ord(c) < 32 for c in p):
            continue
        parts = Path(p).parts[:-1]
        if any(part in skipped for part in parts):
            continue
        tracked.append(p)
    tracked.sort(key=lambda p: (len(Path(p).parts), p))

    def find(name: str, accepts=None) -> Optional[str]:
        candidates = [name] + [p for p in tracked if Path(p).name == name][:200]
        for cand in candidates:
            text = _read_small_inside(root_path, cand)
            if text is None:
                continue
            if accepts is None or accepts(text):
                return cand
        return None

    def _depends_ts(text: str) -> bool:
        try:
            data = json.loads(text)
            deps = {}
            for section in (data.get("dependencies") or {}, data.get("devDependencies") or {}):
                if _is_plain(section):
                    deps.update(section)
            return "typescript" in deps
        except Exception:  # noqa: BLE001
            return False

    def _has_pytest(text: str) -> bool:
        return "pytest" in text

    def _has_mypy_section(text: str) -> bool:
        return bool(re.search(r"^[ \t]*\[tool\.mypy\]", text, re.M))

    results = [
        {"stack": "typescript-node", "file": find("tsconfig.json") or find("package.json", _depends_ts)},
        {"stack": "elixir", "file": find("mix.exs")},
        {"stack": "rust", "file": find("Cargo.toml")},
        {"stack": "go", "file": find("go.mod")},
        {"stack": "python-pytest",
         "file": find("pytest.ini") or find("pyproject.toml", _has_pytest)
         or find("setup.cfg", lambda t: "[tool:pytest]" in t)
         or find("tox.ini", lambda t: "[pytest]" in t)},
        {"stack": "python-mypy",
         "file": find("mypy.ini") or find(".mypy.ini")
         or find("pyproject.toml", _has_mypy_section)
         or find("setup.cfg", lambda t: "[mypy]" in t)},
    ]
    return [{"stack": r["stack"], "file": r["file"]} for r in results if r["file"]]


def discover_packs(*, repo_path=None, packs_dir=None, stacks=None, include_universal=True,
                   registry=None, env=None) -> dict:
    """Bundled (universal + detected/requested stacks) + repo team packs + config."""
    env = env if env is not None else os.environ
    root = canonicalize_repo_path(repo_path) if repo_path else None
    cfg_res = load_repo_config(root) if root else {"ok": True, "config": {}, "found": False, "errors": [], "issues": []}
    config = cfg_res.get("config") or {}
    stack_names: list[str] = []
    detected: list[dict] = []
    if stacks is None:
        env_stack = env.get("MODULATOR_STACK")
        if env_stack is not None:
            if env_stack.strip().lower() == "none" or env_stack.strip() == "":
                stack_names = []
            else:
                stack_names = [s.strip() for s in env_stack.split(",") if s.strip()]
        elif "stacks" in config:
            stack_names = list(config.get("stacks") or [])
        elif root:
            detected = detect_stacks(root)
            stack_names = [d["stack"] for d in detected]
    else:
        stack_names = list(stacks)
    include_uni = config.get("include_universal", include_universal) if isinstance(include_universal, bool) else include_universal
    bundled = load_bundled_packs(packs_dir=packs_dir, stacks=stack_names,
                                 include_universal=bool(include_uni), registry=registry)
    team = load_repo_modulator_dir(root, registry=registry) if root else {"ok": True, "packs": [], "errors": [], "issues": []}
    detected_map = {d["stack"]: d["file"] for d in detected}
    packs_out = []
    for p in bundled.get("packs") or []:
        item = dict(p)
        if p.get("layer") == "stack" and detected_map.get(p.get("pack_id")) is None:
            # mark detected stack packs by directory name match
            pass
        packs_out.append(item)
    # annotate detected_from on stack packs whose id matches a detected stack
    for item in packs_out:
        if item.get("layer") == "stack":
            for d in detected:
                if f"stack/{d['stack']}" in str(item.get("source_path") or ""):
                    item["detected_from"] = d["file"]
                    break
    packs_out.extend(team.get("packs") or [])
    issues = list(cfg_res.get("issues") or []) + list(bundled.get("issues") or []) + list(team.get("issues") or [])
    errors = list(cfg_res.get("errors") or []) + list(bundled.get("errors") or []) + list(team.get("errors") or [])
    return {
        "ok": cfg_res.get("ok", True) and bundled.get("ok", True) and team.get("ok", True),
        "packs": packs_out,
        "detected_stacks": detected,
        "config": config if _is_plain(config) else {},
        "config_path": cfg_res.get("config_path"),
        "errors": errors,
        "issues": issues,
    }


# ---------------------------------------------------------------------------
# resolver: validate + trust + layering + capabilities + model filter
# ---------------------------------------------------------------------------

def _normalize_pack_input(item: Any) -> dict:
    if _is_plain(item) and _is_plain(item.get("pack")):
        return {
            "pack": item["pack"],
            "source_path": item.get("source_path") if isinstance(item.get("source_path"), str) else None,
            "repo_path": item.get("repo_path") if isinstance(item.get("repo_path"), str) else None,
            "source_kind": item.get("source_kind") if isinstance(item.get("source_kind"), str) else "explicit",
            "detected_from": item.get("detected_from") if isinstance(item.get("detected_from"), str) else None,
            "default_pack": item.get("default_pack") is True,
        }
    return {"pack": item, "source_path": None, "repo_path": None, "source_kind": "explicit",
            "detected_from": None, "default_pack": False}


def _make_origin(pack: Any, digest: str, source_path: Optional[str]) -> dict:
    return {
        "pack_id": pack.get("pack_id") if _is_plain(pack) and isinstance(pack.get("pack_id"), str) else "<unknown>",
        "pack_layer": pack.get("layer") if _is_plain(pack) and isinstance(pack.get("layer"), str) else "team",
        "pack_version": pack.get("version") if _is_plain(pack) and isinstance(pack.get("version"), str) else "0.0.0",
        "pack_digest": digest,
        "source_path": source_path,
    }


def resolve_packs(pack_inputs: Any, *, registry=None, capabilities=None,
                  trust_store=None, repo_path=None, approved_team_digests=None,
                  interactive=False, strict_unapproved_error=False,
                  disabled_rules=None, disabled_rules_source=None,
                  built_in_rules=None, protected_rule_ids=None,
                  model=None, check_capabilities_before_model=False,
                  user_ceilings=None, repo_budgets=None,
                  session_id=None, now=None) -> dict:
    issues: list[dict] = []
    warnings: list[str] = []
    structured_warnings: list[dict] = []
    audit_entries: list[dict] = []
    audit_records: list[dict] = []
    explain: list[dict] = []
    pack_summaries: list[dict] = []
    now_ts = (now() if callable(now) else _now_iso())

    adapter_budgets = capabilities.get("budgets") if _is_plain(capabilities) else None
    limits = enforce_budget_ceilings(adapter_budgets, user_ceilings)
    repo_check = validate_repo_config({"budgets": repo_budgets}) if repo_budgets is not None else None
    if repo_check and not repo_check["ok"]:
        issues.extend(repo_check["issues"])
    budget_check = enforce_budget_ceilings(limits["effective"], repo_budgets if (repo_check and repo_check["ok"]) else None)
    if limits["was_clamped"]:
        budget_check["clamped"] = list(limits["clamped"]) + list(budget_check["clamped"])
        budget_check["was_clamped"] = True

    def _finish(ok: bool, active: list) -> dict:
        res = {
            "ok": ok,
            "active_rules": active,
            "explain": explain,
            "packs": pack_summaries,
            "warnings": warnings,
            "structured_warnings": structured_warnings,
            "audit_entries": audit_entries,
            "audit_records": audit_records,
            "effective_budgets": budget_check,
            "model": model,
            "errors": [i["message"] for i in issues],
            "issues": issues,
        }
        res["explain_report"] = build_explain_report(res)
        return res

    if not isinstance(pack_inputs, list):
        issues.append(_issue(E["INVALID_TYPE"], "packs", "packs: expected array of rule packs"))
        return _finish(False, [])

    if budget_check["was_clamped"]:
        for c in budget_check["clamped"]:
            msg = (f"Clamped {c['path']} from {json.dumps(c.get('requested'))} to user/adapter ceiling "
                   f"{json.dumps(c.get('ceiling'))} ({c.get('reason')})")
            warnings.append(msg)
            structured_warnings.append({"code": "CEILING_CLAMPED", "path": c["path"],
                                        "requested": c.get("requested"), "ceiling": c.get("ceiling"),
                                        "effective": c.get("effective"), "message": msg})

    protected_ids = list(protected_rule_ids or [])
    approved_set = set(approved_team_digests or [])
    validated_packs: list[dict] = []

    for i, raw in enumerate(pack_inputs):
        normalized = _normalize_pack_input(raw)
        pack = normalized["pack"]
        source_path = normalized["source_path"]
        if not _is_plain(pack):
            issues.append(_issue(E["INVALID_TYPE"], f"packs[{i}]", f"packs[{i}]: expected plain rule pack object"))
            continue
        digest = _digest_of(pack)
        origin = _make_origin(pack, digest, source_path)

        def reject_pack(status: str, failures: list[dict], _i=i, _origin=origin, _digest=digest,
                        _pack=pack, _source=source_path) -> None:
            for iss in failures:
                issues.append({**iss, "path": f"packs[{_i}].{iss['path']}"})
            pack_summaries.append({
                "pack_id": _origin["pack_id"], "layer": _origin["pack_layer"],
                "version": _origin["pack_version"], "digest": _digest,
                "source_path": _source, "status": status,
            })
            rules = _pack.get("rules") if isinstance(_pack.get("rules"), list) and _pack.get("rules") else [{"id": "<pack>"}]
            for idx, rule in enumerate(rules):
                path = f"pack.rules[{idx}]"
                found = next((f for f in failures if f["path"] == path or f["path"].startswith(f"{path}.")), failures[0] if failures else None)
                explain.append({
                    "rule_id": rule.get("id") if _is_plain(rule) and isinstance(rule.get("id"), str) else "<unknown>",
                    "status": "rejected", **_origin,
                    "reason": (found or {}).get("message", "rejected"),
                })

        source_layer = SOURCE_LAYERS.get(normalized["source_kind"])
        if source_layer and source_layer != pack.get("layer"):
            reject_pack("rejected_invalid", [_issue(E["LAYER_MISMATCH"], "pack.layer",
                                                    f'Expected {source_layer} layer for {normalized["source_kind"]} pack "{origin["pack_id"]}"')])
            continue

        priv = assert_pack_no_privilege_expansion(pack)
        if not priv["ok"]:
            reject_pack("rejected_privilege_violation", priv["issues"])
            continue

        if pack.get("layer") == "team":
            if not isinstance(pack.get("pack_id"), str) or not _RE_SLUG.match(pack["pack_id"]):
                reject_pack("rejected_invalid", [_issue(E["INVALID_FORMAT"], "pack.pack_id", "Invalid team pack ID")])
                continue
            repo_path_raw = repo_path or normalized["repo_path"]
            if repo_path is not None and normalized["repo_path"] is not None \
                    and canonicalize_repo_path(repo_path) != canonicalize_repo_path(normalized["repo_path"]):
                reject_pack("rejected_invalid", [_issue(E["UNAPPROVED_PACK"], "repo_path",
                                                        f'Pack "{origin["pack_id"]}" was discovered in a different repository')])
                continue
            approved = False
            trust_failure = None
            if trust_store is not None and repo_path_raw:
                check = trust_store.check(repo_path=repo_path_raw, pack=pack, source_path=source_path,
                                          interactive=interactive, session_id=session_id or "pack-activation",
                                          model=model or "unknown-model")
                approved = bool(check.get("approved"))
                if not approved:
                    trust_failure = check
            else:
                declared_mismatch = "digest" in pack and pack.get("digest") != digest
                scoped = normalized["source_kind"] == "repo_team" or repo_path_raw is not None
                approved = (not scoped and trust_store is None and not declared_mismatch
                            and digest in approved_set)
                if not approved:
                    canonical_repo = canonicalize_repo_path(repo_path_raw) if repo_path_raw else None
                    missing_path = trust_store is not None and not repo_path_raw
                    status = "digest_mismatch" if declared_mismatch else ("missing_repo_path" if missing_path else "unapproved")
                    reason = (f'Repository pack "{origin["pack_id"]}" digest mismatch (computed {digest}).'
                              if declared_mismatch else
                              f'Repository pack "{origin["pack_id"]}" cannot be verified without a canonical repoPath.'
                              if missing_path else
                              f'Repository pack "{origin["pack_id"]}" ({digest}) is not approved for this repository.')
                    trust_failure = {
                        "reason": reason,
                        "warning": {"code": E["INVALID_DIGEST"] if declared_mismatch else E["UNAPPROVED_PACK"],
                                    "status": status, "repo_path": canonical_repo,
                                    "pack_id": origin["pack_id"], "digest": digest,
                                    "source_path": source_path, "message": reason},
                        "audit_entry": create_trust_audit_entry(event=status, repo_path=canonical_repo,
                                                                pack_id=origin["pack_id"], digest=digest,
                                                                source_path=source_path, reason=reason,
                                                                interactive=interactive, timestamp=now_ts),
                        "audit_record": create_unapproved_pack_audit_record(
                            session_id=session_id or "pack-activation", model=model or "unknown-model",
                            pack_id=origin["pack_id"], pack_version=origin["pack_version"],
                            pack_digest=digest, reason=reason, timestamp=now_ts),
                    }
            if not approved:
                pack_summaries.append({
                    "pack_id": origin["pack_id"], "layer": origin["pack_layer"],
                    "version": origin["pack_version"], "digest": digest,
                    "source_path": source_path, "status": "skipped_unapproved",
                })
                reason = (trust_failure or {}).get("reason", "unapproved team pack")
                warnings.append(reason)
                if (trust_failure or {}).get("warning"):
                    structured_warnings.append(trust_failure["warning"])
                if (trust_failure or {}).get("audit_entry"):
                    audit_entries.append(trust_failure["audit_entry"])
                if (trust_failure or {}).get("audit_record"):
                    audit_records.append(trust_failure["audit_record"])
                rules = pack.get("rules") if isinstance(pack.get("rules"), list) and pack.get("rules") else [{"id": "<pack>"}]
                for r in rules:
                    explain.append({
                        "rule_id": r.get("id") if _is_plain(r) and isinstance(r.get("id"), str) else "<unknown>",
                        "status": "rejected", **origin,
                        "reason": f"unapproved_pack: {reason}",
                    })
                if strict_unapproved_error:
                    issues.append(_issue(E["UNAPPROVED_PACK"], f"packs[{i}]", reason))
                continue

        kw: dict[str, Any] = {}
        if registry is not None:
            kw = {
                "known_detectors": registry.detector_names() if hasattr(registry, "detector_names") else None,
                "known_transforms": registry.transform_names() if hasattr(registry, "transform_names") else None,
                "known_facts": registry.fact_names() if hasattr(registry, "fact_names") else None,
                "expect_detectors": registry.expect_detector_names() if hasattr(registry, "expect_detector_names") else None,
                "transform_targets": registry.transform_targets() if hasattr(registry, "transform_targets") else None,
            }
        val_res = validate_rule_pack(pack, **kw)
        if not val_res["ok"]:
            reject_pack("rejected_invalid", val_res["issues"])
            continue

        safety_violation = False
        for rule in pack.get("rules") or []:
            rid = rule.get("id") if _is_plain(rule) else None
            if is_protected_rule_id(rid, protected_ids):
                safety_violation = True
                msg = f'rule "{rid}" in pack "{origin["pack_id"]}" cannot override reserved adapter safety check or ceiling ID'
                issues.append(_issue(E["UNKNOWN_KEY"], f"packs[{i}].rules.{rid}", msg, rid))
                explain.append({"rule_id": rid, "status": "rejected", **origin, "reason": msg})
        for disabled_id in (pack.get("disabled_rules") or []):
            if is_protected_rule_id(disabled_id, protected_ids):
                safety_violation = True
                msg = f'pack "{origin["pack_id"]}" cannot disable reserved adapter safety check or ceiling ID "{disabled_id}"'
                issues.append(_issue(E["UNKNOWN_KEY"], f"packs[{i}].disabled_rules.{disabled_id}", msg, disabled_id))
                explain.append({"rule_id": disabled_id, "status": "rejected", **origin, "reason": msg})
        if safety_violation:
            pack_summaries.append({
                "pack_id": origin["pack_id"], "layer": origin["pack_layer"],
                "version": origin["pack_version"], "digest": digest,
                "source_path": source_path, "status": "rejected_safety_boundary",
            })
            continue

        summary = {
            "pack_id": origin["pack_id"], "layer": origin["pack_layer"],
            "version": origin["pack_version"], "digest": digest,
            "source_path": source_path, "status": "loaded",
        }
        if normalized.get("detected_from"):
            summary["detected_from"] = normalized["detected_from"]
        pack_summaries.append(summary)
        validated_packs.append({
            "pack": pack, "digest": digest, "source_path": source_path, "origin": origin,
            "automatic": bool(normalized.get("default_pack") or normalized.get("detected_from")),
        })

    # same-layer collisions rejected even if masked/disabled later
    seen_by_layer: dict[str, dict[str, dict]] = {layer: {} for layer in PACK_LAYERS}
    recorded_first: set[str] = set()
    for item in validated_packs:
        layer = item["pack"].get("layer")
        layer_map = seen_by_layer.setdefault(layer, {})
        for rule in item["pack"].get("rules") or []:
            rid = rule.get("id") if _is_plain(rule) else None
            if rid in layer_map:
                first = layer_map[rid]
                msg = (f'same-layer collision for rule "{rid}" in layer "{layer}" '
                       f'(packs "{first["origin"]["pack_id"]}" and "{item["origin"]["pack_id"]}")')
                issues.append(_issue(E["DUPLICATE_RULE_ID"], f"layer.{layer}.{rid}", msg, rid))
                first_key = f"{layer}\x00{rid}\x00{first['origin']['pack_id']}"
                if first_key not in recorded_first:
                    recorded_first.add(first_key)
                    explain.append({"rule_id": rid, "status": "rejected", **first["origin"], "reason": msg})
                explain.append({"rule_id": rid, "status": "rejected", **item["origin"], "reason": msg})
            elif rid:
                layer_map[rid] = item

    extra_disabled = list(disabled_rules or [])

    def _disabled_source(rid: str) -> str:
        if callable(disabled_rules_source):
            return str(disabled_rules_source(rid))
        return str(disabled_rules_source or "config")

    for disabled_id in extra_disabled:
        if is_protected_rule_id(disabled_id, protected_ids):
            src = _disabled_source(disabled_id)
            msg = f'{src} cannot disable reserved adapter safety check or ceiling ID "{disabled_id}"'
            issues.append(_issue(E["UNKNOWN_KEY"], f"disabledRules.{disabled_id}", msg, disabled_id))
            explain.append({
                "rule_id": disabled_id, "status": "rejected",
                "pack_id": src, "pack_layer": "team", "pack_version": "0.0.0",
                "pack_digest": None, "source_path": None, "reason": msg,
            })

    if issues:
        return _finish(False, [])

    def _layer_order(layer: Any) -> int:
        return PACK_LAYERS.index(layer) if layer in PACK_LAYERS else len(PACK_LAYERS)

    ordered = sorted(validated_packs, key=lambda it: (_layer_order(it["pack"].get("layer")),
                                                     str(it["origin"]["pack_id"])))
    resolved_by_id: dict[str, dict] = {}
    for item in ordered:
        pack, digest, source_path, origin = item["pack"], item["digest"], item["source_path"], item["origin"]
        for rule in pack.get("rules") or []:
            rid = rule.get("id")
            prev = resolved_by_id.get(rid) if rid else None
            if prev:
                explain.append({
                    "rule_id": rid, "status": "overridden",
                    "pack_id": prev["resolved"]["pack_id"],
                    "pack_layer": prev["resolved"]["pack_layer"],
                    "pack_version": prev["resolved"]["pack_version"],
                    "pack_digest": prev["resolved"]["pack_digest"],
                    "source_path": prev["resolved"]["source_path"],
                    "overridden_by_pack_id": pack.get("pack_id"),
                    "overridden_by_layer": pack.get("layer"),
                    "overridden_by_version": pack.get("version"),
                    "overridden_by_digest": digest,
                    "overridden_by_path": source_path,
                    "reason": (f"whole-rule override by {pack.get('pack_id')} ({pack.get('layer')}); "
                               "replaced disabled lower-layer rule" if prev.get("disabled")
                               else f"whole-rule override by {pack.get('pack_id')} ({pack.get('layer')})"),
                })
            normalized_rule = copy.deepcopy(rule)
            normalized_rule["pack"] = pack.get("layer")
            resolved_by_id[rid] = {
                "resolved": {
                    "rule": normalized_rule,
                    "pack_id": pack.get("pack_id"),
                    "pack_layer": pack.get("layer"),
                    "pack_version": pack.get("version"),
                    "pack_digest": digest,
                    "source_path": source_path,
                },
                "automatic": item.get("automatic", False),
                "disabled": rule.get("enabled") is False,
                "disabled_by": pack.get("pack_id") if rule.get("enabled") is False else None,
                "disabled_reason": "rule.enabled is false" if rule.get("enabled") is False else None,
            }
        for target_id in (pack.get("disabled_rules") or []):
            own_ids = {r.get("id") for r in (pack.get("rules") or []) if _is_plain(r)}
            if target_id in seen_by_layer.get(pack.get("layer"), {}) and target_id not in own_ids:
                continue
            existing = resolved_by_id.get(target_id)
            if existing:
                existing["disabled"] = True
                existing["disabled_by"] = pack.get("pack_id")
                existing["disabled_reason"] = f'disabled via disabled_rules in {pack.get("pack_id")} ({pack.get("layer")})'
            else:
                explain.append({
                    "rule_id": target_id, "status": "disabled", **origin,
                    "disabled_by": pack.get("pack_id"),
                    "reason": f'disabled via disabled_rules in {pack.get("pack_id")} (no lower-layer rule defined)',
                })

    for target_id in extra_disabled:
        src = _disabled_source(target_id)
        existing = resolved_by_id.get(target_id)
        if existing:
            existing["disabled"] = True
            existing["disabled_by"] = src
            existing["disabled_reason"] = f"explicitly disabled via {src}"
        else:
            explain.append({
                "rule_id": target_id, "status": "disabled",
                "pack_id": src, "pack_layer": "team", "pack_version": "0.0.0",
                "pack_digest": None, "source_path": None, "disabled_by": src,
                "reason": f"explicitly disabled via {src} (rule not defined in loaded packs)",
            })

    active_rules: list[dict] = []
    built_in_rules: list[str] = []
    unsupported_rules: list[str] = []
    raw_model = model.strip() if isinstance(model, str) and model.strip() else None
    normalized_model = normalize_model_id(raw_model) if raw_model else None

    for rule_id, entry in resolved_by_id.items():
        base_entry = {
            "rule_id": rule_id,
            "pack_id": entry["resolved"]["pack_id"],
            "pack_layer": entry["resolved"]["pack_layer"],
            "pack_version": entry["resolved"]["pack_version"],
            "pack_digest": entry["resolved"]["pack_digest"],
            "source_path": entry["resolved"]["source_path"],
        }
        if entry.get("disabled"):
            explain.append({**base_entry, "status": "disabled",
                            "disabled_by": entry.get("disabled_by"),
                            "reason": entry.get("disabled_reason") or f'disabled by {entry.get("disabled_by")}'})
            continue
        rule = entry["resolved"]["rule"]
        model_excluded = bool(raw_model) and not matches_model_condition((rule.get("when") or {}).get("model"), raw_model)
        if capabilities is not None and (not model_excluded or check_capabilities_before_model):
            missing = _cap_missing(rule, capabilities)
            ch = (rule.get("do") or {}).get("change")
            transform = ch if isinstance(ch, str) else (ch.get("transform") if _is_plain(ch) else None)
            if (len(missing) == 1 and missing[0] == "change_input" and transform == "limit_command_time"
                    and _is_plain(built_in_rules) and rule_id in built_in_rules):
                pass  # explicit built-in shorthand handled below via plain dict param
            if _is_plain(built_in_rules) and rule_id in built_in_rules and missing and \
                    missing[0] == "change_input" and transform == "limit_command_time":
                built_in_rules_list = built_in_rules  # type: ignore[assignment]
                explain.append({**base_entry, "status": "disabled", "disabled_by": "adapter",
                                "reason": built_in_rules[rule_id]})  # type: ignore[index]
                continue
            if missing and entry.get("automatic"):
                built_in_rules.append(rule_id)
                unsupported_rules.append(rule_id)
                explain.append({**base_entry, "status": "disabled", "disabled_by": "adapter",
                                "reason": (f"the adapter does not support {', '.join(missing)}; "
                                           "the other rules of this automatically loaded pack apply")})
                continue
            if missing:
                cap_issues = []
                for cap in missing:
                    cap_issues.append(_issue(E["UNSUPPORTED_CAPABILITY"], f"rule.{rule_id}.do",
                                             f'rule "{rule_id}": requires adapter capability "{cap}" which is unsupported '
                                             "(fail-closed; refusing to downgrade)", rule_id))
                issues.extend(cap_issues)
                explain.append({**base_entry, "status": "rejected", "reason": cap_issues[0]["message"]})
                continue
        if model_excluded:
            explain.append({**base_entry, "status": "disabled", "disabled_by": "model_condition",
                            "reason": f'model "{raw_model}" (normalized "{normalized_model}") does not match rule model condition'})
            continue
        active_rules.append(entry["resolved"])
        explain.append({**base_entry, "status": "active"})

    if issues:
        for e in explain:
            if e.get("status") == "active":
                e["status"] = "rejected"
                e["reason"] = "Activation stopped because the adapter does not support all required capabilities."
        return _finish(False, [])

    def _prec(layer: Any) -> int:
        return PACK_PRECEDENCE.index(layer) if layer in PACK_PRECEDENCE else len(PACK_PRECEDENCE)

    active_rules.sort(key=lambda r: (_prec(r.get("pack_layer")), str((r.get("rule") or {}).get("id") or "")))
    res = _finish(True, active_rules)
    res["built_in_rules"] = built_in_rules
    res["unsupported_rules"] = unsupported_rules
    res["explain_report"] = build_explain_report(res)
    return res


def engine_pack_options(discovery: Any, resolution: Any) -> dict:
    if not (discovery or {}).get("ok") or not (resolution or {}).get("ok"):
        raise ValueError("Pack activation failed")
    loaded_digests = {p.get("digest") for p in (resolution.get("packs") or []) if p.get("status") == "loaded"}
    selected = [p for p in (discovery.get("packs") or []) if p.get("digest") in loaded_digests]
    return {
        "packs": [p.get("pack") for p in selected],
        "approved_team_digests": [d for d in (p.get("digest") for p in selected if p.get("layer") == "team") if d],
        "disabled_rules": ((discovery.get("config") or {}).get("disabled_rules") or []),
    }


__all__ = [
    "RESERVED_SAFETY_PREFIXES", "RESERVED_SAFETY_RULE_IDS", "SOURCE_LAYERS",
    "FORBIDDEN_PRIVILEGE_KEYS", "TRUST_STORE_SCHEMA_VERSION",
    "canonicalize_repo_path", "is_inside_dir", "is_protected_rule_id",
    "scan_privilege_expansion", "assert_pack_no_privilege_expansion",
    "enforce_budget_ceilings", "enforce_tool_permissions",
    "required_capabilities_for_rule", "filter_rules_for_model",
    "build_explain_report", "format_explain", "format_unsupported_rules",
    "default_state_dir", "default_trust_store_path", "create_trust_audit_entry",
    "create_unapproved_pack_audit_record", "TrustStore", "create_trust_store",
    "redact_text", "redact_record", "default_records_dir", "RecordStore",
    "create_record_store",
    "MODULATOR_DIR_NAME", "MODULATOR_CONFIG_FILE", "MODULATOR_PACK_FILE",
    "MODULATOR_RULES_FILE", "validate_repo_config", "default_bundled_packs_dir",
    "load_pack_file", "load_bundled_packs", "load_repo_config",
    "load_repo_modulator_dir", "detect_stacks", "discover_packs",
    "resolve_packs", "engine_pack_options",
]
