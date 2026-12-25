"""Fail-closed v2 contract validation (port of upstream
src/contracts/validators.mjs, condensed to the shapes the Hermes guard
loads: rule packs, adapter capabilities, events, records).

Every validator returns {"ok": bool, "errors": [...], "issues": [...]} and
NEVER raises on malformed input — unknown keys, wrong types, bad enums,
incompatible actions, missing expect/if_ignored pairing, unknown
detectors/transforms/facts, malformed placeholders, duplicate rule ids,
layer mismatches and bad digests are all collected as issues.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .constants import (
    ACTION_TARGET_SET, ACTION_TYPES, ALLOWED_ACTIONS_BY_EVENT,
    CAPABILITY_FLAG_SET, CONTRACT_ERROR_CODES, DELIVERY_STATUS_SET,
    EVENT_TYPE_SET, FINDING_SEVERITY_SET, FINISH_KIND_SET,
    FINISH_STATUS_SET, MODEL_GROUPS, PACK_LAYER_SET, RECORD_MODES,
    RESPONSE_STATUS_SET, REVIEW_VERDICT_SET, ROLE_SET, RUN_MODE_SET,
    SCHEMA_VERSIONS, SUPPRESSION_REASON_SET, TRANSFORM_TARGET_SET,
)
from .patterns import (
    command_match, compute_pack_digest, extract_template_placeholders,
)

E = CONTRACT_ERROR_CODES

_RE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_RE_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_RE_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:[-.][A-Za-z0-9.-]+)?$")
_RE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def _issue(code: str, path: str, message: str, rule_id: Optional[str] = None) -> dict:
    d = {"code": code, "path": path, "message": message}
    if rule_id:
        d["rule_id"] = rule_id
    return d


def _result(issues: list[dict]) -> dict:
    return {"ok": not issues, "errors": [i["message"] for i in issues], "issues": issues}


def _is_plain(v: Any) -> bool:
    return isinstance(v, dict)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# ---------------------------------------------------------------------------
# Model conditions (upstream matchesModelCondition / normalizeModelId)
# ---------------------------------------------------------------------------

_RE_VARIANT_SUFFIX = re.compile(
    r":(?:thinking|off|minimal|low|medium|high|xhigh|max|free|exacto|nitro|floor|online|extended|0|1)$", re.I)
_RE_BEDROCK_VENDOR_PREFIX = re.compile(
    r"^(?:[a-z-]+\.)?(anthropic|openai|amazon|meta|mistral|cohere|deepseek)\.", re.I)


def normalize_model_id(model: Any) -> str:
    """Port of upstream normalizeModelId (canonical segment only): strips
    variant suffixes, router/provider path prefixes, and the Bedrock
    vendor prefix (`us.anthropic.claude-opus-4-6-v1:0` -> `claude-opus-4-6-v1`)."""
    if not isinstance(model, str):
        return ""
    s = model.strip().lower()
    if not s:
        return ""
    s = _RE_VARIANT_SUFFIX.sub("", s)
    last = s.split("/")[-1].strip()
    m = _RE_BEDROCK_VENDOR_PREFIX.match(last)
    if m:
        last = last[m.end():]
    return last.strip()


def _model_pattern_match(pattern: str, target: str) -> bool:
    pat = normalize_model_id(pattern) if "*" not in pattern else pattern.strip().lower()
    if "*" not in pat:
        return target == pat
    return command_match(pat, target)


def matches_model_condition(cond: Any, model: Any) -> bool:
    if cond is None:
        return True
    target = normalize_model_id(model)
    if isinstance(cond, str):
        return target == normalize_model_id(cond)
    if isinstance(cond, dict):
        inc = cond.get("include")
        exc = cond.get("exclude")
        group = cond.get("exclude_group")
        if group is not None:
            if not (isinstance(group, str) and group in MODEL_GROUPS):
                return False
            if matches_model_condition(MODEL_GROUPS[group], model):
                return False
        # Malformed shapes fail closed (match nothing) — same policy as
        # unknown exclude_group; validators reject these at load time.
        if inc is not None and not (isinstance(inc, (list, tuple)) and inc
                                    and all(isinstance(x, str) and x for x in inc)):
            return False
        if exc is not None and not (isinstance(exc, (list, tuple)) and exc
                                    and all(isinstance(x, str) and x for x in exc)):
            return False
        # Exclusions always win over inclusions (upstream semantics).
        if isinstance(exc, (list, tuple)) and exc:
            if any(_model_pattern_match(x, target) for x in exc if isinstance(x, str)):
                return False
        if isinstance(inc, (list, tuple)) and inc:
            if not any(_model_pattern_match(x, target) for x in inc if isinstance(x, str)):
                return False
        return True
    return False


# ---------------------------------------------------------------------------
# Rule pack validation
# ---------------------------------------------------------------------------

_RULE_KEYS = {"id", "pack", "enabled", "description", "when", "do", "expect",
              "if_ignored", "limit", "tags"}
_WHEN_KEYS = {"event", "role", "model", "detector", "params", "tool", "path",
              "command", "verdict", "finish_kind"}
_DO_KEYS = {"tell", "change", "refuse", "review"}
_EXPECT_KEYS = {"detector", "params", "command", "within_turns"}
_IF_IGNORED_KEYS = {"refuse", "blocks_review"}
_LIMIT_KEYS = {"per_session", "cooldown_turns"}
_PACK_KEYS = {"schema_version", "pack_id", "layer", "version", "owner",
              "digest", "description", "disabled_rules", "rules"}


def _validate_placeholders(template: Any, path: str, issues: list[dict],
                           known_facts: Optional[set], rule_id: Optional[str]) -> None:
    if not isinstance(template, str):
        issues.append(_issue(E["INVALID_TYPE"], path, f"{path}: expected string template", rule_id))
        return
    ext = extract_template_placeholders(template)
    for bad in ext["malformed"]:
        issues.append(_issue(E["MALFORMED_PLACEHOLDER"], path,
                             f"{path}: malformed placeholder {bad!r}", rule_id))
    if known_facts is not None:
        for name in ext["placeholders"]:
            if name not in known_facts:
                issues.append(_issue(E["UNKNOWN_FACT"], path,
                                     f"{path}: unknown fact placeholder {{{name}}}", rule_id))


def _validate_params(params: Any, path: str, issues: list[dict],
                     spec: Optional[dict], rule_id: Optional[str]) -> None:
    if params is None:
        return
    if not _is_plain(params):
        issues.append(_issue(E["INVALID_TYPE"], path, f"{path}: expected object", rule_id))
        return
    for k, v in params.items():
        if not isinstance(k, str):
            issues.append(_issue(E["INVALID_TYPE"], path, f"{path}: param keys must be strings", rule_id))
        elif isinstance(v, bool) or v is None or isinstance(v, (str, int, float)):
            pass
        elif isinstance(v, list) and all(isinstance(x, (str, int, float, bool)) for x in v):
            pass
        elif isinstance(v, dict):
            pass
        else:
            issues.append(_issue(E["INVALID_TYPE"], f"{path}.{k}",
                                 f"{path}.{k}: unsupported param value type", rule_id))
    if spec:
        for k, s in spec.items():
            if k in params:
                _validate_param_value(params[k], f"{path}.{k}", s, issues, rule_id)


def _validate_param_value(v: Any, path: str, spec: Any, issues: list[dict],
                          rule_id: Optional[str]) -> None:
    if not _is_plain(spec):
        return
    t = spec.get("type")
    if t == "integer":
        if not isinstance(v, int) or isinstance(v, bool):
            issues.append(_issue(E["INVALID_TYPE"], path, f"{path}: expected integer", rule_id))
            return
    elif t == "number":
        if not _is_num(v):
            issues.append(_issue(E["INVALID_TYPE"], path, f"{path}: expected number", rule_id))
            return
    elif t == "string":
        if not isinstance(v, str):
            issues.append(_issue(E["INVALID_TYPE"], path, f"{path}: expected string", rule_id))
            return
    elif t == "boolean":
        if not isinstance(v, bool):
            issues.append(_issue(E["INVALID_TYPE"], path, f"{path}: expected boolean", rule_id))
            return
    elif t == "enum":
        vals = spec.get("values") or []
        if v not in vals:
            issues.append(_issue(E["INVALID_ENUM"], path,
                                 f"{path}: {v!r} not in {vals}", rule_id))
            return
    else:
        return
    if _is_num(v):
        if _is_num(spec.get("min")) and v < spec["min"]:
            issues.append(_issue(E["INVALID_RANGE"], path, f"{path}: {v} < min {spec['min']}", rule_id))
        if _is_num(spec.get("max")) and v > spec["max"]:
            issues.append(_issue(E["INVALID_RANGE"], path, f"{path}: {v} > max {spec['max']}", rule_id))


def validate_rule_pack(pack: Any, *, known_detectors: Optional[set] = None,
                       known_transforms: Optional[set] = None,
                       known_facts: Optional[set] = None,
                       expect_detectors: Optional[set] = None,
                       transform_targets: Optional[dict] = None) -> dict:
    issues: list[dict] = []
    if not _is_plain(pack):
        issues.append(_issue(E["INVALID_TYPE"], "pack", "pack: expected object"))
        return _result(issues)
    for k in pack:
        if k not in _PACK_KEYS:
            issues.append(_issue(E["UNKNOWN_KEY"], f"pack.{k}", f"pack.{k}: unknown key"))
    if pack.get("schema_version") != SCHEMA_VERSIONS["RULE_PACK"]:
        issues.append(_issue(E["INVALID_ENUM"], "pack.schema_version",
                             f"pack.schema_version: expected {SCHEMA_VERSIONS['RULE_PACK']}"))
    pid = pack.get("pack_id")
    if not isinstance(pid, str) or not _RE_SLUG.match(pid or ""):
        issues.append(_issue(E["INVALID_FORMAT"], "pack.pack_id", "pack.pack_id: invalid slug"))
    layer = pack.get("layer")
    if layer not in PACK_LAYER_SET:
        issues.append(_issue(E["INVALID_ENUM"], "pack.layer", f"pack.layer: {layer!r} not a layer"))
    ver = pack.get("version")
    if not isinstance(ver, str) or not _RE_VERSION.match(ver or ""):
        issues.append(_issue(E["INVALID_FORMAT"], "pack.version", "pack.version: invalid semver"))
    owner = pack.get("owner")
    if not isinstance(owner, str) or not owner.strip():
        issues.append(_issue(E["MISSING_REQUIRED"], "pack.owner", "pack.owner: required"))
    digest = pack.get("digest")
    if digest is not None:
        if not isinstance(digest, str) or not _RE_DIGEST.match(digest):
            issues.append(_issue(E["INVALID_DIGEST"], "pack.digest", "pack.digest: malformed digest"))
        else:
            try:
                if compute_pack_digest(pack) != digest:
                    issues.append(_issue(E["INVALID_DIGEST"], "pack.digest",
                                         "pack.digest: digest mismatch (pack tampered or stale)"))
            except Exception as exc:  # noqa: BLE001
                issues.append(_issue(E["INVALID_DIGEST"], "pack.digest", f"pack.digest: {exc}"))
    disabled = pack.get("disabled_rules")
    if disabled is not None:
        if not isinstance(disabled, list) or not all(isinstance(x, str) for x in disabled):
            issues.append(_issue(E["INVALID_TYPE"], "pack.disabled_rules", "pack.disabled_rules: expected string[]"))
    rules = pack.get("rules")
    if not isinstance(rules, list) or not rules:
        issues.append(_issue(E["MISSING_REQUIRED"], "pack.rules", "pack.rules: non-empty list required"))
        return _result(issues)
    seen: set[str] = set()
    for idx, rule in enumerate(rules):
        _validate_rule(rule, idx, layer, issues, known_detectors,
                       known_transforms, known_facts, expect_detectors,
                       transform_targets, seen)
    return _result(issues)


def _validate_rule(rule: Any, idx: int, layer: Any, issues: list[dict],
                   known_detectors, known_transforms, known_facts,
                   expect_detectors, transform_targets, seen: set) -> None:
    base = f"pack.rules[{idx}]"
    if not _is_plain(rule):
        issues.append(_issue(E["INVALID_TYPE"], base, f"{base}: expected object"))
        return
    rid = rule.get("id")
    if not isinstance(rid, str) or not _RE_ID.match(rid or ""):
        issues.append(_issue(E["INVALID_FORMAT"], f"{base}.id", f"{base}.id: invalid rule id"))
        rid = rid if isinstance(rid, str) else None
    elif rid in seen:
        issues.append(_issue(E["DUPLICATE_RULE_ID"], f"{base}.id",
                             f"{base}.id: duplicate rule id {rid}", rid))
    else:
        seen.add(rid)
    for k in rule:
        if k not in _RULE_KEYS:
            issues.append(_issue(E["UNKNOWN_KEY"], f"{base}.{k}",
                                 f"{base}.{k}: unknown key", rid))
    if "description" in rule and not isinstance(rule["description"], str):
        issues.append(_issue(E["INVALID_TYPE"], f"{base}.description",
                             f"{base}.description: expected string", rid))
    if "tags" in rule and (not isinstance(rule["tags"], list)
                           or not all(isinstance(t, str) for t in rule["tags"])):
        issues.append(_issue(E["INVALID_TYPE"], f"{base}.tags",
                             f"{base}.tags: expected string[]", rid))
    when = rule.get("when")
    if not _is_plain(when):
        issues.append(_issue(E["MISSING_REQUIRED"], f"{base}.when", f"{base}.when: required object", rid))
        return
    for k in when:
        if k not in _WHEN_KEYS:
            issues.append(_issue(E["UNKNOWN_KEY"], f"{base}.when.{k}",
                                 f"{base}.when.{k}: unknown key", rid))
    event = when.get("event")
    if event not in EVENT_TYPE_SET:
        issues.append(_issue(E["INVALID_ENUM"], f"{base}.when.event",
                             f"{base}.when.event: {event!r} not an event type", rid))
    role = when.get("role")
    if role is not None:
        roles = role if isinstance(role, list) else [role]
        for r in roles:
            if r not in ROLE_SET:
                issues.append(_issue(E["INVALID_ENUM"], f"{base}.when.role",
                                     f"{base}.when.role: {r!r} not a role", rid))
    det_name = when.get("detector")
    if det_name is not None and known_detectors is not None and det_name not in known_detectors:
        issues.append(_issue(E["UNKNOWN_DETECTOR"], f"{base}.when.detector",
                             f"{base}.when.detector: unknown detector {det_name!r}", rid))
    _validate_params(when.get("params"), f"{base}.when.params", issues, None, rid)
    for field in ("tool", "path", "command"):
        v = when.get(field)
        if v is not None and not (isinstance(v, str) or (isinstance(v, list) and all(isinstance(x, str) for x in v))):
            issues.append(_issue(E["INVALID_TYPE"], f"{base}.when.{field}",
                                 f"{base}.when.{field}: expected string or string[]", rid))
    if "verdict" in when and when["verdict"] not in REVIEW_VERDICT_SET:
        issues.append(_issue(E["INVALID_ENUM"], f"{base}.when.verdict",
                             f"{base}.when.verdict: invalid verdict", rid))
    if "finish_kind" in when and when["finish_kind"] not in FINISH_KIND_SET:
        issues.append(_issue(E["INVALID_ENUM"], f"{base}.when.finish_kind",
                             f"{base}.when.finish_kind: invalid finish_kind", rid))
    if "model" in when:
        mc = when["model"]
        if not (isinstance(mc, str) or _is_plain(mc)):
            issues.append(_issue(E["INVALID_TYPE"], f"{base}.when.model",
                                 f"{base}.when.model: expected string or object", rid))
        elif _is_plain(mc):
            for k in mc:
                if k not in ("include", "exclude", "exclude_group"):
                    issues.append(_issue(E["UNKNOWN_KEY"], f"{base}.when.model.{k}",
                                         f"{base}.when.model.{k}: unknown key", rid))
            for _mk in ("include", "exclude"):
                if _mk in mc:
                    _mv = mc[_mk]
                    if not (isinstance(_mv, list) and _mv
                            and all(isinstance(x, str) and x for x in _mv)):
                        issues.append(_issue(E["INVALID_TYPE"], f"{base}.when.model.{_mk}",
                                             f"{base}.when.model.{_mk}: expected non-empty string[]", rid))
            if not mc:
                issues.append(_issue(E["MISSING_REQUIRED"], f"{base}.when.model",
                                     f'{base}.when.model: model condition must specify at least one of '
                                     f'"include", "exclude" or "exclude_group"', rid))
            if "exclude_group" in mc and not (isinstance(mc["exclude_group"], str)
                                              and mc["exclude_group"] in MODEL_GROUPS):
                issues.append(_issue(E["INVALID_ENUM"], f"{base}.when.model.exclude_group",
                                     f"{base}.when.model.exclude_group: expected one of: "
                                     f"{', '.join(MODEL_GROUPS)}", rid))

    do = rule.get("do")
    if not _is_plain(do):
        issues.append(_issue(E["MISSING_REQUIRED"], f"{base}.do", f"{base}.do: required object", rid))
        return
    for k in do:
        if k not in _DO_KEYS:
            issues.append(_issue(E["UNKNOWN_KEY"], f"{base}.do.{k}",
                                 f"{base}.do.{k}: unknown key", rid))
    actions = [k for k in ("tell", "change", "refuse", "review") if k in do]
    if len(actions) != 1:
        issues.append(_issue(E["INCOMPATIBLE_EVENT_ACTION"], f"{base}.do",
                             f"{base}.do: exactly one action required, got {actions}", rid))
    action = actions[0] if actions else None
    if action and event in ALLOWED_ACTIONS_BY_EVENT \
            and action not in ALLOWED_ACTIONS_BY_EVENT[event]:
        issues.append(_issue(E["INCOMPATIBLE_EVENT_ACTION"], f"{base}.do.{action}",
                             f"{base}.do.{action}: {action} not allowed on {event} (allowed: "
                             f"{ALLOWED_ACTIONS_BY_EVENT[event]})", rid))
    if action == "change":
        ch = do["change"]
        if isinstance(ch, str):
            tname = ch
            _validate_placeholders("", f"{base}.do.change", issues, set(), rid) if False else None
        elif _is_plain(ch):
            tname = ch.get("transform")
            if not isinstance(tname, str):
                issues.append(_issue(E["INVALID_TYPE"], f"{base}.do.change.transform",
                                     f"{base}.do.change.transform: expected string", rid))
                tname = None
            _validate_params(ch.get("params"), f"{base}.do.change.params", issues, None, rid)
        else:
            issues.append(_issue(E["INVALID_TYPE"], f"{base}.do.change",
                                 f"{base}.do.change: expected string or object", rid))
            tname = None
        if isinstance(tname, str):
            if known_transforms is not None and tname not in known_transforms:
                issues.append(_issue(E["UNKNOWN_TRANSFORM"], f"{base}.do.change",
                                     f"{base}.do.change: unknown transform {tname!r}", rid))
            elif transform_targets is not None:
                tgt = transform_targets.get(tname)
                want = "input" if event == "tool_call" else "output"
                if tgt is not None and tgt != want:
                    issues.append(_issue(E["INCOMPATIBLE_TRANSFORM_TARGET"], f"{base}.do.change",
                                         f"{base}.do.change: transform {tname!r} targets {tgt}, "
                                         f"rule on {event} needs {want}", rid))
    elif action in ("tell", "refuse", "review"):
        _validate_placeholders(do.get(action), f"{base}.do.{action}", issues, known_facts, rid)

    expect = rule.get("expect")
    if expect is not None:
        if not _is_plain(expect):
            issues.append(_issue(E["INVALID_TYPE"], f"{base}.expect", f"{base}.expect: expected object", rid))
        else:
            for k in expect:
                if k not in _EXPECT_KEYS:
                    issues.append(_issue(E["UNKNOWN_KEY"], f"{base}.expect.{k}",
                                         f"{base}.expect.{k}: unknown key", rid))
            ed = expect.get("detector")
            if ed is not None and expect_detectors is not None and ed not in expect_detectors:
                issues.append(_issue(E["UNSUPPORTED_EXPECT_DETECTOR"], f"{base}.expect.detector",
                                     f"{base}.expect.detector: {ed!r} cannot verify expectations", rid))
            if "within_turns" in expect and not (isinstance(expect["within_turns"], int)
                                                 and not isinstance(expect["within_turns"], bool)
                                                 and expect["within_turns"] > 0):
                issues.append(_issue(E["INVALID_RANGE"], f"{base}.expect.within_turns",
                                     f"{base}.expect.within_turns: positive int required", rid))
            _validate_params(expect.get("params"), f"{base}.expect.params", issues, None, rid)
    if_ignored = rule.get("if_ignored")
    if if_ignored is not None:
        if not _is_plain(if_ignored):
            issues.append(_issue(E["INVALID_TYPE"], f"{base}.if_ignored",
                                 f"{base}.if_ignored: expected object", rid))
        else:
            for k in if_ignored:
                if k not in _IF_IGNORED_KEYS:
                    issues.append(_issue(E["UNKNOWN_KEY"], f"{base}.if_ignored.{k}",
                                         f"{base}.if_ignored.{k}: unknown key", rid))
            if not isinstance(if_ignored.get("refuse"), str) or not if_ignored.get("refuse"):
                issues.append(_issue(E["MISSING_REQUIRED"], f"{base}.if_ignored.refuse",
                                     f"{base}.if_ignored.refuse: required string", rid))
            else:
                _validate_placeholders(if_ignored["refuse"], f"{base}.if_ignored.refuse",
                                       issues, known_facts, rid)
            if expect is None:
                issues.append(_issue(E["MISSING_EXPECT_FOR_IF_IGNORED"], f"{base}.if_ignored",
                                     f"{base}.if_ignored requires an expect check", rid))
    lim = rule.get("limit")
    if lim is not None:
        if not _is_plain(lim):
            issues.append(_issue(E["INVALID_TYPE"], f"{base}.limit", f"{base}.limit: expected object", rid))
        else:
            for k in lim:
                if k not in _LIMIT_KEYS:
                    issues.append(_issue(E["UNKNOWN_KEY"], f"{base}.limit.{k}",
                                         f"{base}.limit.{k}: unknown key", rid))
            for k in ("per_session", "cooldown_turns"):
                if k in lim and not (isinstance(lim[k], int) and not isinstance(lim[k], bool) and lim[k] >= 0):
                    issues.append(_issue(E["INVALID_RANGE"], f"{base}.limit.{k}",
                                         f"{base}.limit.{k}: non-negative int required", rid))


def check_rule_capabilities(rule: Any, capabilities: dict) -> dict:
    """Return capability issues for one rule against adapter capabilities."""
    issues: list[dict] = []
    if not _is_plain(rule):
        return _result([_issue(E["INVALID_TYPE"], "rule", "rule: expected object")])
    rid = rule.get("id") if isinstance(rule.get("id"), str) else None
    when = rule.get("when") if _is_plain(rule.get("when")) else {}
    do = rule.get("do") if _is_plain(rule.get("do")) else {}
    event = when.get("event")

    def need(flag: str, why: str) -> None:
        if not capabilities.get(flag, False):
            issues.append(_issue(E["UNSUPPORTED_CAPABILITY"], f"rule.{rid or '?'}.do",
                                 f"rule {rid}: requires {flag} ({why}); adapter lacks it — "
                                 f"disable the rule or upgrade the adapter", rid))

    if "tell" in do:
        need("tell", "telling the model")
    if "change" in do:
        need("change_input" if event == "tool_call" else "change_output", "transforming tool I/O")
    if "refuse" in do:
        need("refuse_call" if event == "tool_call" else "refuse_finish", "refusing")
    if "review" in do:
        need("isolated_review", "isolated review subsession")
    return _result(issues)


def validate_adapter_capabilities(caps: Any) -> dict:
    issues: list[dict] = []
    if not _is_plain(caps):
        issues.append(_issue(E["INVALID_TYPE"], "capabilities", "capabilities: expected object"))
        return _result(issues)
    if caps.get("schema_version") != SCHEMA_VERSIONS["ADAPTER_CAPABILITIES"]:
        issues.append(_issue(E["INVALID_ENUM"], "capabilities.schema_version",
                             f"capabilities.schema_version: expected {SCHEMA_VERSIONS['ADAPTER_CAPABILITIES']}"))
    for k, v in caps.items():
        if k in ("schema_version", "budgets", "conflict_resolution", "mode"):
            continue
        if k not in CAPABILITY_FLAG_SET:
            issues.append(_issue(E["UNKNOWN_KEY"], f"capabilities.{k}", f"capabilities.{k}: unknown key"))
        elif not isinstance(v, bool):
            issues.append(_issue(E["INVALID_TYPE"], f"capabilities.{k}",
                                 f"capabilities.{k}: expected boolean"))
    if "mode" in caps and caps["mode"] not in RUN_MODE_SET:
        issues.append(_issue(E["INVALID_ENUM"], "capabilities.mode",
                             f"capabilities.mode: {caps['mode']!r} invalid"))
    return _result(issues)


def validate_event(event: Any) -> dict:
    issues: list[dict] = []
    if not _is_plain(event):
        issues.append(_issue(E["INVALID_TYPE"], "event", "event: expected object"))
        return _result(issues)
    if event.get("schema_version") != SCHEMA_VERSIONS["EVENT"]:
        issues.append(_issue(E["INVALID_ENUM"], "event.schema_version",
                             f"event.schema_version: expected {SCHEMA_VERSIONS['EVENT']}"))
    if event.get("type") not in EVENT_TYPE_SET:
        issues.append(_issue(E["INVALID_ENUM"], "event.type", f"event.type: {event.get('type')!r} invalid"))
    if event.get("role") not in ROLE_SET:
        issues.append(_issue(E["INVALID_ENUM"], "event.role", f"event.role: {event.get('role')!r} invalid"))
    fs = event.get("finish_status")
    if fs is not None and fs not in FINISH_STATUS_SET:
        issues.append(_issue(E["INVALID_ENUM"], "event.finish_status",
                             f"event.finish_status: {fs!r} invalid"))
    fk = event.get("finish_kind")
    if fk is not None and fk not in FINISH_KIND_SET:
        issues.append(_issue(E["INVALID_ENUM"], "event.finish_kind",
                             f"event.finish_kind: {fk!r} invalid"))
    vd = event.get("verdict")
    if vd is not None and vd not in REVIEW_VERDICT_SET:
        issues.append(_issue(E["INVALID_ENUM"], "event.verdict", f"event.verdict: {vd!r} invalid"))
    return _result(issues)


def validate_record(record: Any) -> dict:
    issues: list[dict] = []
    if not _is_plain(record):
        issues.append(_issue(E["INVALID_TYPE"], "record", "record: expected object"))
        return _result(issues)
    for k in ("schema_version", "record_id", "session_id", "phase", "role",
              "mode", "opportunity", "decision", "delivery", "response", "cost", "trace"):
        if k not in record:
            issues.append(_issue(E["MISSING_REQUIRED"], f"record.{k}", f"record.{k}: required"))
    if "schema_version" in record and record["schema_version"] != SCHEMA_VERSIONS["RECORD"]:
        issues.append(_issue(E["INVALID_ENUM"], "record.schema_version",
                             f"record.schema_version: expected {SCHEMA_VERSIONS['RECORD']}"))
    if "mode" in record and record["mode"] not in RECORD_MODES:
        issues.append(_issue(E["INVALID_ENUM"], "record.mode", f"record.mode: {record['mode']!r} invalid"))
    dec = record.get("decision") if _is_plain(record.get("decision")) else {}
    dlv = record.get("delivery") if _is_plain(record.get("delivery")) else {}
    resp = record.get("response") if _is_plain(record.get("response")) else {}
    if dec.get("status") == "suppressed":
        if not dec.get("suppression_reason"):
            issues.append(_issue(E["INVALID_RECORD_INVARIANT"], "record.decision.suppression_reason",
                                 "record.decision.suppression_reason: required when suppressed"))
        elif dec["suppression_reason"] not in SUPPRESSION_REASON_SET:
            issues.append(_issue(E["INVALID_ENUM"], "record.decision.suppression_reason",
                                 f"record.decision.suppression_reason: {dec['suppression_reason']!r} invalid"))
        if dlv.get("status") != "not_attempted" or dlv.get("injected_bytes") != 0:
            issues.append(_issue(E["INVALID_RECORD_INVARIANT"], "record.delivery",
                                 "record.delivery: suppressed records must be not_attempted with 0 bytes"))
    if dec.get("status") == "selected":
        if dec.get("suppression_reason") is not None:
            issues.append(_issue(E["INVALID_RECORD_INVARIANT"], "record.decision.suppression_reason",
                                 "record.decision.suppression_reason: must be null when selected"))
        if dlv.get("status") not in ("proposed", "delivered", "failed"):
            issues.append(_issue(E["INVALID_RECORD_INVARIANT"], "record.delivery.status",
                                 "record.delivery.status: selected records need proposed/delivered/failed"))
    if record.get("mode") in ("silent", "replay"):
        if dlv.get("status") not in ("proposed", "not_attempted") or dlv.get("injected_bytes") != 0:
            issues.append(_issue(E["INVALID_RECORD_INVARIANT"], "record.delivery",
                                 "record.delivery: silent/replay records inject 0 bytes"))
    if resp.get("status") is not None and resp["status"] not in RESPONSE_STATUS_SET:
        issues.append(_issue(E["INVALID_ENUM"], "record.response.status",
                             f"record.response.status: {resp['status']!r} invalid"))
    if dlv.get("status") is not None and dlv["status"] not in DELIVERY_STATUS_SET:
        issues.append(_issue(E["INVALID_ENUM"], "record.delivery.status",
                             f"record.delivery.status: {dlv['status']!r} invalid"))
    return _result(issues)
