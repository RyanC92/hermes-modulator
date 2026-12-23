"""Profile loader/validator for Hermes-modulator (port of upstream
src/profile-loader.mjs + src/schema-validator.mjs subset).

Hermes has no declarative profile runtime, so profiles ship as reference
JSON plus this validator: fail-closed schema checks (allowed primitives/
pathways, required keys, SHA-256 pinning) so profile edits are caught
before they reach the guard plugin's dose table.

Usage:
    python3 hermes/profiles/validate_profiles.py
"""
import hashlib
import json
import re
import sys
from pathlib import Path

SCHEMA_VERSION = "pathguided-modulator-profile/v1"

ALLOWED_PRIMITIVES = {
    "env_fact_sheet", "edit_ergonomics", "partial_write_recovery",
    "missing_path_inventory", "shell_patch_guard", "serial_lookup_stop",
    "parallelize_serial_tools", "pre_commit_hygiene", "green_checkpoint_guard",
    "stuck_repair_pivot", "runtime_plumbing", "turn0_rule",
    "junior_protocol_gate", "cold_diff_audit", "verification_gate",
    "review_inspection_nudges", "review_verdict_gates",
    "fresh_context_subsession",
}
ALLOWED_PATHWAYS = {
    "turn0_system_rule", "runtime_plumbing", "tool_result_nudge",
    "completion_gate", "fresh_context_subsession", "native_tool_contract",
    "assistant_prefill",
}
ALLOWED_ROLES = {"ambient", "build", "review", "off", "all"}
ALLOWED_MODES = {"ambient", "task_contract"}


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_profile(doc: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["profile must be an object"]
    if doc.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION!r}")
    if not doc.get("profile_id"):
        errors.append("profile_id required")
    rules = doc.get("rules")
    if not isinstance(rules, list) or not rules:
        errors.append("rules must be a non-empty list")
        return errors
    seen: set[str] = set()
    for i, r in enumerate(rules):
        if not isinstance(r, dict):
            errors.append(f"rules[{i}] must be an object")
            continue
        for k in ("id", "primitive", "role", "pathway"):
            if not r.get(k):
                errors.append(f"rules[{i}] missing {k}")
        rid = r.get("id")
        if not isinstance(rid, str) or not rid:
            errors.append(f"rules[{i}] id must be a non-empty string")
        elif rid in seen:
            errors.append(f"duplicate rule id: {rid}")
        if isinstance(rid, str):
            seen.add(rid)
        if r.get("primitive") not in ALLOWED_PRIMITIVES:
            errors.append(f"rules[{i}] unknown primitive: {r.get('primitive')}")
        if r.get("pathway") not in ALLOWED_PATHWAYS:
            errors.append(f"rules[{i}] unknown pathway: {r.get('pathway')}")
        if r.get("role") not in ALLOWED_ROLES:
            errors.append(f"rules[{i}] unknown role: {r.get('role')}")
        if r.get("mode") is not None and r.get("mode") not in ALLOWED_MODES:
            errors.append(f"rules[{i}] unknown mode: {r.get('mode')}")
        md = r.get("max_doses")
        if md is not None and not (isinstance(md, int) and not isinstance(md, bool)
                                   and 0 <= md <= 10):
            errors.append(f"rules[{i}] max_doses must be int 0..10 (bool rejected)")
    comp = doc.get("composition")
    if comp is not None:
        if not isinstance(comp, dict):
            errors.append("composition must be an object")
        else:
            for ck, cv in comp.items():
                if not isinstance(ck, str) or not isinstance(cv, (str, int, bool)):
                    errors.append(f"composition[{ck!r}] must be str/int/bool")
    return errors


def load_and_validate(path: Path, expected_sha: str | None = None) -> tuple[dict | None, list[str]]:
    raw = path.read_text(encoding="utf-8")
    errors: list[str] = []
    if expected_sha:
        actual = sha256_hex(raw)
        if actual.lower() != expected_sha.lower():
            errors.append(f"sha256 mismatch: expected {expected_sha[:12]}... got {actual[:12]}...")
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, errors + [f"JSON parse error: {exc}"]
    errors.extend(validate_profile(doc))
    return doc, errors


# upstream pins (see upstream README profile table) — BOTH profiles pinned
EXPECTED_SHA = {
    "deepseek-official-v2.profile.json":
        "e6cfa2b67b4c8e88ee6c5b8d37cdbc97e82631df2e3607909d3fa1fbfd109031",
    "deepseek-isoquant-v2.profile.json":
        "4e571cc7f94a982382435bff10a384b428eb13c2983fecda3504d25954125e12",
}


def main() -> int:
    here = Path(__file__).resolve()
    # This file lives at hermes/profiles/validate_profiles.py; the profile
    # JSONs live at the REPO ROOT profiles/ (upstream layout). Search
    # ancestors for a profiles/ dir containing *.profile.json files, and
    # FAIL when zero profiles are found (never pass vacuously).
    prof_dir: Path | None = None
    profiles: list[Path] = []
    for anc in [here.parent, *here.parents]:
        cand = anc / "profiles"
        if cand.is_dir():
            hits = sorted(cand.glob("*.profile.json"))
            if hits:
                prof_dir, profiles = cand, hits
                break
    if prof_dir is None or not profiles:
        print("FAIL: no *.profile.json found under any profiles/ dir "
              "(validator must not pass vacuously)", file=sys.stderr)
        return 2
    failed = 0
    # Exact-set pinning (consensus): every discovered profile MUST be in
    # EXPECTED_SHA, and every pinned profile MUST be present. An unpinned
    # or missing profile fails closed instead of passing silently.
    found = {p.name for p in profiles}
    expected = set(EXPECTED_SHA)
    for name in sorted(found - expected):
        failed += 1
        print(f"FAIL {name}: not pinned in EXPECTED_SHA")
    for name in sorted(expected - found):
        failed += 1
        print(f"FAIL {name}: pinned profile missing on disk")
    for p in profiles:
        if p.name not in EXPECTED_SHA:
            continue
        _, errors = load_and_validate(p, EXPECTED_SHA[p.name])
        if errors:
            failed += 1
            print(f"FAIL {p.name}")
            for e in errors:
                print(f"  - {e}")
        else:
            print(f"PASS {p.name} sha256={sha256_hex(p.read_text())[:12]}...")
    print(f"{failed} failing profile(s) of {len(profiles)}")
    return 1 if failed or not profiles else 0


if __name__ == "__main__":
    raise SystemExit(main())
