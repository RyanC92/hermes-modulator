"""Pure pattern matching, bounded template interpolation, canonical JSON +
pack digest (port of upstream src/contracts/patterns.mjs)."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Optional

from .constants import MAX_INTERPOLATED_FACT_BYTES

_RE_ESCAPE = re.compile(r"([.+^${}()|[\]\\?])")
_RE_PLACEHOLDER_TOKEN = re.compile(r"\{([a-z][a-z0-9_]*)\}|(\{[^}]*\}|[{}])")
_RE_VALID_PLACEHOLDER = re.compile(r"\{([a-z][a-z0-9_]*)\}")


def _escape_regex(s: str) -> str:
    return _RE_ESCAPE.sub(r"\\\1", s)


def glob_match(pattern: Any, target: Any) -> bool:
    if not isinstance(pattern, str) or not isinstance(target, str):
        return False
    if not pattern or not target:
        return False
    norm_pattern = pattern.replace("\\", "/")
    norm_target = target.replace("\\", "/")
    if not norm_pattern.startswith("./") and norm_target.startswith("./"):
        norm_target = norm_target[2:]
    regex_str = "^" + _escape_regex(norm_pattern).replace(
        "**/", "\x00").replace("**", "\x01").replace("*", "\x02") + "$"
    regex_str = (regex_str.replace("\x00", "(?:.*/)?")
                 .replace("\x01", ".*")
                 .replace("\x02", "[^/]*"))
    return re.match(regex_str, norm_target) is not None


def command_match(pattern: Any, command: Any) -> bool:
    """Pure `*` matcher across newlines; linear scan (no regex)."""
    if not isinstance(pattern, str) or not isinstance(command, str):
        return False
    if not pattern:
        return False
    if "*" not in pattern:
        return command == pattern
    parts = pattern.split("*")
    head, tail = parts[0], parts[-1]
    middle = parts[1:-1]
    if not command.startswith(head) or not command.endswith(tail):
        return False
    at = len(head)
    for part in middle:
        found = command.find(part, at)
        if found < 0:
            return False
        at = found + len(part)
    return at <= len(command) - len(tail)


def extract_template_placeholders(template: Any) -> dict[str, list[str]]:
    if not isinstance(template, str):
        return {"placeholders": [], "malformed": ["<non-string>"]}
    placeholders: list[str] = []
    malformed: list[str] = []
    for m in _RE_PLACEHOLDER_TOKEN.finditer(template):
        if m.group(1):
            placeholders.append(m.group(1))
        elif m.group(2):
            malformed.append(m.group(2))
    return {"placeholders": placeholders, "malformed": malformed}


def _truncate_utf8(s: str, max_bytes: int, suffix: str = "... [truncated]") -> tuple[str, bool]:
    b = s.encode("utf-8", errors="replace")
    if len(b) <= max_bytes:
        return s, False
    sb = suffix.encode("utf-8", errors="replace")
    if max_bytes <= len(sb):
        return sb[:max(0, max_bytes)].decode("utf-8", errors="ignore"), True
    budget = max_bytes - len(sb)
    return b[:budget].decode("utf-8", errors="ignore") + suffix, True


def _format_fact(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return ", ".join(_format_fact(v) for v in value)
    return ""


def interpolate_facts(template: str, facts: Optional[dict] = None,
                      *, max_fact_bytes: int = MAX_INTERPOLATED_FACT_BYTES,
                      missing_fallback: str = "[unavailable]") -> dict[str, Any]:
    if not isinstance(template, str):
        raise TypeError("interpolate_facts expects a string template")
    facts = facts or {}
    truncated: list[str] = []
    missing: list[str] = []

    def repl(m: re.Match) -> str:
        name = m.group(1)
        if name not in facts or facts[name] is None:
            missing.append(name)
            return missing_fallback
        raw = _format_fact(facts[name]).replace("\x00", "")
        text, was = _truncate_utf8(raw, max_fact_bytes)
        if was:
            truncated.append(name)
        return text

    text = _RE_VALID_PLACEHOLDER.sub(repl, template)
    return {"text": text, "bytes": len(text.encode("utf-8")),
            "truncated_facts": truncated, "missing_facts": missing}


def canonical_json(value: Any) -> str:
    if value is None or not isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    keys = sorted(value.keys())
    entries = []
    for k in keys:
        if value[k] is None and k not in value:  # undefined absent in Python dicts
            continue
        entries.append(json.dumps(k, ensure_ascii=False) + ":" + canonical_json(value[k]))
    return "{" + ",".join(entries) + "}"


def compute_pack_digest(pack: Any) -> str:
    if not isinstance(pack, dict):
        raise TypeError("compute_pack_digest expects a plain rule pack object")
    clone = {k: v for k, v in pack.items() if k != "digest"}
    h = hashlib.sha256(canonical_json(clone).encode("utf-8")).hexdigest()
    return f"sha256:{h}"
