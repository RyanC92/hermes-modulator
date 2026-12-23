"""Hermes port of pi-modulator enforcement (Hermes-modulator).

Maps pi-modulator primitives to Hermes legacy hooks:
- stop_shell_patching (native_tool_contract) -> pre_tool_call block of
  terminal/execute_code writes to source files; upstream also refuses
  broad recursive traversal (rm -rf /, find / ...) in pre_tool_call.
- structured_junior_protocol (completion_gate) -> pre_tool_call block of the
  first production edit on a medium/hard spec session until a matrix tool
  call (modulator_guard_matrix) has been made this session; certify
  (modulator_guard_certify) cross-checks last_run_passed claims against
  observed test runs in this session.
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

Design: deterministic, no LLM calls. Fails open on its own errors except
where a gate explicitly decides (documented at each return). Session key:
conversation_id, falling back to session_id then turn_id (execute_code
scripts arrive with task_id only; the session is resolved via the task
map conduit_push maintains — here we key on whatever id is present).

Implemented upstream parity (v0.3.0):
- per-rule dose caps + nudge budget (canFire/markFired, max_doses)
- shadow mode (MODULATOR_GUARD_SHADOW=1 / config shadow_mode): gates log
  would-have-fired instead of blocking/nudging
- broad traversal refusal (habit-guards broadTraversalRefusal)
- pre-commit hygiene scan after git commit + at complete_build
- stuck-repair pivot detection (identical failure signature x3)
- cold-diff audit gate at complete_build (40+ changed lines, no git diff
  inspection observed)
- review inspection nudges (seam audit + live probe) after review reads
- review verdict gates at complete_review (escalate/triage/trace)
- env fact sheet tool (host/toolchain/git, secret-redacted, capped)
- run metrics tool (turns, acted/would-have-fired, test runs)
- turn-0 contract text via pre_llm_call hint + env mutation guard
  (EDITS env var check mirrors env-fact-sheet downstream dirty detection)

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
import subprocess
import threading
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("modulator_guard")

# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_sessions: dict[str, dict[str, Any]] = {}
_MAX_SESSIONS = 64


def _session_id(kwargs: dict[str, Any]) -> str:
    for key in ("conversation_id", "session_id", "turn_id", "task_id"):
        v = kwargs.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return "__global__"


def _state(sid: str) -> dict[str, Any]:
    with _lock:
        st = _sessions.get(sid)
        if st is None:
            if len(_sessions) >= _MAX_SESSIONS:
                _sessions.pop(next(iter(_sessions)))
            st = {
                "matrix": False,
                "spec_seen": False,
                "edit_count": 0,
                "patch_failures": {},  # path -> count
                "pass_turns": 0,
                "last_tool": None,
                "serial_reads": 0,     # consecutive single read_file turns
                "turn": 0,
                "bypass": False,       # per-session kill switch (tool)
                "test_runs": [],       # [{command, passed, turn}] observed
                "green_sha": None,     # git HEAD at last passing test run
                "green_turn": None,
                "spec_auto_checked": False,
                # v0.3 parity
                "rule_counts": {},     # rule_id -> fired count (dose caps)
                "nudges_this_turn": 0,
                "shadow_mode": False,
                "completion_refusals": 0,
                "completed": False,
                "touched_prod": [],
                "touched_tests": [],
                "last_edit_turn": 0,
                "saw_diff_after_edit": False,
                "saw_blackbox_after_edit": False,
                "saw_mutant_after_edit": False,
                "fail_signatures": [],  # normalized failure strings
                "review_tool_calls": 0,
                "review_exec_calls": 0,
                "role": None,          # 'build' | 'review' | None (ambient)
                "env_sheet_sent": False,
            }
            _sessions[sid] = st
        return st


_SETTINGS: dict[str, Any] = {}


def _cfg(key: str, default: Any) -> Any:
    v = _SETTINGS.get(key, None)
    return default if v is None else v


def _disabled(sid: Optional[str] = None) -> bool:
    if not _cfg("enabled", True):
        return True
    env_name = str(_cfg("bypass_env", "") or "MODULATOR_GUARD_OFF")
    if os.environ.get(env_name):
        return True
    if sid:
        with _lock:
            st = _sessions.get(sid)
        if st and st.get("bypass"):
            return True
    return False


# ---------------------------------------------------------------------------
# Dose caps, shadow mode, metrics (upstream engine parity)
# ---------------------------------------------------------------------------

# upstream deepseek-official-v2 / isoquant-v2 max_doses per rule id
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


def _shadow(sid: Optional[str] = None) -> bool:
    if _cfg("shadow_mode", False):
        return True
    if os.environ.get("MODULATOR_GUARD_SHADOW"):
        return True
    if sid:
        with _lock:
            st = _sessions.get(sid)
        if st and st.get("shadow_mode"):
            return True
    return False


def _can_fire(st: dict[str, Any], rule_id: str) -> bool:
    """Dose cap + per-turn nudge budget (upstream canFireRule)."""
    if not _cfg("dose_caps", True):
        return True
    cap = _RULE_DOSES.get(rule_id, 99)
    if int(st.get("rule_counts", {}).get(rule_id, 0)) >= cap:
        return False
    max_per_turn = int(_cfg("max_nudges_per_turn", 2) or 2)
    if int(st.get("nudges_this_turn") or 0) >= max_per_turn:
        # blocks (shell/matrix/traversal) are not nudges; callers pass
        # rule_id=None for non-nudge gates — they skip this check.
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


# ---------------------------------------------------------------------------
# Broad traversal refusal (upstream habit-guards broadTraversalRefusal)
# ---------------------------------------------------------------------------

_RE_BROAD = re.compile(
    r"(?:^|[\s;&|])(?:rm\s+-\S*[rf]\S*\s+(?:/\s*(?:$|[;&|])|\.\.|~(?:$|[\s;&|])|/\*|"
    r"\$\{?HOME\}?|\$HOME\b)"
    r"|(?:find|fd)\s+/(?:\s|$)"
    r"|(?:chmod|chown)\s+-\S*[Rr]\S*\s+/(?:\s|$)"
    r"|>\s*/(?:etc|usr|var|sys|proc|dev)/)",
)
_RE_RECURSIVE_WIDE = re.compile(
    r"(?:^|[\s;&|])(?:rm\s+-\S*[rf]\S*\s+(\S+)|find\s+(\S+)\s+.*-(?:delete|exec))"
)


def _broad_traversal_reason(blob: str) -> Optional[str]:
    if not blob:
        return None
    m = _RE_BROAD.search(blob)
    if m:
        return "broad recursive traversal/deletion targeting /, ~, $HOME, or system dirs"
    m = _RE_RECURSIVE_WIDE.search(blob)
    if m:
        target = (m.group(1) or m.group(2) or "").strip()
        if target in ("/", "~", "$HOME", "${HOME}", "/*", ".", "..") or target.startswith(("/etc", "/usr", "/var", "/sys")):
            return f"recursive operation on {target!r}"
    return None


# ---------------------------------------------------------------------------
# Test-run observation, green checkpoint, spec scan (skipped-item fixes)
# ---------------------------------------------------------------------------

_TEST_CMD_RE = re.compile(
    r"(?:^|[\s;&|])(?:npm\s+(?:run\s+)?test|pytest|python\s+-m\s+pytest|"
    r"node\s+--test|bun\s+test|go\s+test|cargo\s+test|make\s+test|"
    r"python\S*\s+\S*test\S*\.py|node\s+\S*test\S*\.m?js)\b"
)


def _looks_like_test_run(blob: str) -> Optional[str]:
    m = _TEST_CMD_RE.search(blob or "")
    return m.group(0).strip() if m else None


def _result_passed(kwargs: dict[str, Any]) -> bool:
    status = str(kwargs.get("status") or "").strip().lower()
    if status in ("ok", "success", "succeeded", "pass", "passed"):
        return True
    if status:
        return False
    result = kwargs.get("result")
    if isinstance(result, dict):
        if isinstance(result.get("error"), str) and result["error"]:
            return False
        return True
    if isinstance(result, str):
        low = result[:4000].lower()
        if "traceback" in low or "assertionerror" in low or "command failed" in low:
            return False
        if '"error"' in low[:2000]:
            return False
        ec = result[:2000]
        m = re.search(r'"exit_code"\s*:\s*(\d+)', ec)
        if m:
            return int(m.group(1)) == 0
        return True
    return True


def _git_head(cwd: Optional[str] = None) -> Optional[str]:
    try:
        import subprocess

        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd or None, capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0:
            return out.stdout.strip()[:12] or None
    except Exception:  # noqa: BLE001
        pass
    return None


def _diff_stat_since(sha: str, cwd: Optional[str] = None) -> str:
    try:
        import subprocess

        out = subprocess.run(
            ["git", "diff", "--stat", sha],
            cwd=cwd or None, capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0:
            lines = [l for l in out.stdout.splitlines() if l.strip()]
            return lines[-1].strip()[:160] if lines else "(no diff)"
    except Exception:  # noqa: BLE001
        pass
    return "(diff unavailable)"


def _auto_detect_spec(st: dict[str, Any], kwargs: Optional[dict[str, Any]] = None) -> None:
    """Scan cwd (+ parent dirs, + the edit's path ancestors when given) for
    spec.md files; arm the matrix gate if a medium/hard spec is present.
    Runs once per session, on first hook entry."""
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
    # the path being edited (patch/write_file): resolve it against the cwd
    # AND walk up from the repo root that contains it. Hermes passes tool
    # args with paths as the model wrote them (often relative to the task
    # workdir, not the gateway cwd), so try every ancestor of every root.
    # The resolved absolute path Hermes actually edited (result text from a
    # prior call names it) is also harvested via st['_last_abs_path'].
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
                # also: the path may be relative to a workdir we can find by
                # searching common roots for an existing file match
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
            if _looks_like_spec(text):
                st["spec_seen"] = True
                st["spec_path"] = str(p)
                return


def _certify_cross_check(st: dict[str, Any], verified: list) -> list[str]:
    """Return req_ids whose 'verified + last_run_passed' claim is NOT backed
    by an observed passing run of the claimed command in this session."""
    runs = st.get("test_runs") or []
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
        # observed: a recorded run whose command text contains/includes the
        # claimed command (or vice versa) and passed, after the last edit.
        last_edit_turn = 0
        matched = False
        for run in runs:
            if not run.get("passed"):
                continue
            rc = str(run.get("command") or "")
            if cmd in rc or rc in cmd or (
                _looks_like_test_run(cmd) and _looks_like_test_run(rc)
                and _looks_like_test_run(cmd) == _looks_like_test_run(rc)
            ):
                matched = True
                break
        if not matched:
            unverified.append(rid)
    return unverified


# ---------------------------------------------------------------------------
# Shell-patch detection (stop_shell_patching)
# ---------------------------------------------------------------------------

_SOURCE_EXTS = {
    ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".java", ".c", ".cc", ".cpp",
    ".h", ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".swift", ".kt", ".scala",
    ".sh", ".bash", ".zsh", ".yml", ".yaml", ".toml", ".json", ".md", ".txt",
    ".html", ".css", ".sql", ".lua", ".pl", ".pm", ".r", ".jl", ".vue", ".svelte",
}

_RE_DIRECT = re.compile(
    r"(?:^|[\s;&|])(?:cat|echo|printf|tee|cp|mv|install|dd|python3?|node|perl|ruby)\b"
    r"(?:(?!\n).)*?(?:>>?|\btee\b|\bcp\b|\bmv\b)",
    re.S,
)
_RE_SED = re.compile(r"\bsed\s+(?:-[a-zA-Z]*i|[^|;\n]*?-i\b)")
_RE_REDIR = re.compile(r"(?<![\w.])(>>?)\s*([^\s;|&]+)")
_RE_HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?")
_RE_PYWRITE = re.compile(
    r"(?:open\s*\([^)]*\)\s*\.write|Path\([^)]*\)\s*\.\s*write_text|"
    r"write_text\s*\(|read_text\s*\(\))",
)
_RE_PERL = re.compile(r"\bperl\s+(?:-[a-zA-Z]*i|-pi)\b")
_RE_TOUCH = re.compile(r"\btouch\s+([^\s;|&]+)")

_EXEMPT_MARKERS = (
    "modulator-guard:allow-shell-patch",
    "MODULATOR_GUARD_ALLOW",
)
_EXEMPT_DIRS = ("node_modules/", ".git/", "__pycache__/", "dist/", "build/")


def _is_source(path: str) -> bool:
    base = path.strip().strip("'\"")
    if any(part in base for part in _EXEMPT_DIRS):
        return False
    ext = Path(base).suffix.lower()
    return ext in _SOURCE_EXTS


def _shell_patch_reason(command: str) -> Optional[str]:
    """Return a reason if command looks like it writes a source file via shell."""
    if any(m in command for m in _EXEMPT_MARKERS):
        return None
    # heredoc into a redirect to a source path
    m = _RE_HEREDOC.search(command)
    if m:
        for hit in _RE_REDIR.finditer(command):
            if _is_source(hit.group(2)):
                return f"heredoc redirect writes {hit.group(2)}"
    for hit in _RE_REDIR.finditer(command):
        target = hit.group(2)
        if target.startswith(">"):
            continue
        if _is_source(target):
            return f"redirect writes {target} (append={hit.group(1) == '>>'})"
    for pat, label in ((_RE_SED, "sed -i"), (_RE_PERL, "perl -pi")):
        m = pat.search(command)
        if m:
            tail = command[m.start():]
            for tok in re.findall(r"[\w./\-]+\.[A-Za-z0-9]{1,5}\b", tail[:400]):
                if _is_source(tok):
                    return f"{label} edits {tok}"
        # if the tool is present but file token missed, still block on -i alone
        if m:
            return f"{label} in-place edit"
    m = _RE_PYWRITE.search(command)
    if m:
        # find a plausible target path near the write call
        for tok in re.findall(r"['\"]([\w./\-]+\.[A-Za-z0-9]{1,5})['\"]", command):
            if _is_source(tok):
                return f"inline writer writes {tok}"
        return "inline python/node file writer"
    m = _RE_TOUCH.search(command)
    if m and _is_source(m.group(1)):
        return f"touch creates {m.group(1)}"
    # loose: cat/echo/printf with redirect already covered; cp/mv into source
    if re.search(r"\b(?:cp|mv)\s+(?:-\w+\s+)*\S+\s+(\S+)", command):
        m2 = re.search(r"\b(?:cp|mv)\s+(?:-\w+\s+)*\S+\s+(\S+)", command)
        if m2 and _is_source(m2.group(1)):
            return f"cp/mv writes {m2.group(1)}"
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
_RE_VERIFY = re.compile(r"(?im)^#{1,4}\s*Verification commands")


def _looks_like_spec(text: str) -> bool:
    if not text:
        return False
    reqs = len(_RE_REQ.findall(text))
    # upstream shouldActivateJuniorProtocol: >=4000 chars AND >=5 REQs
    # (or >=5 sections when REQs are unnumbered). Keep the REQ gate strict
    # for auto-detect; read-based arming accepts 5+REQs + Acceptance/Verify.
    return reqs >= 5 and bool(_RE_ACCEPT.search(text)) and bool(_RE_VERIFY.search(text))


def _spec_stats(text: str) -> dict[str, Any]:
    sections = len(re.findall(r"(?m)^#{1,3}\s+\S", text or ""))
    return {"chars": len(text or ""), "reqs": len(_RE_REQ.findall(text or "")),
            "sections": sections}


def _is_medium_hard_spec(text: str) -> bool:
    s = _spec_stats(text)
    return s["chars"] >= 4000 and s["reqs"] >= 5


def _is_production_edit(tool_name: str, args: Any) -> bool:
    if tool_name in ("patch", "write_file") and isinstance(args, dict):
        path = str(args.get("path") or "")
        if path:
            # test/spec edits are not production edits
            low = path.lower()
            if "/test" in low or low.startswith("test/)") or "test_" in Path(path).name or Path(path).name.endswith((".test.js", ".test.mjs", ".test.ts", ".spec.js", ".spec.mjs")):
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


def _is_test_path(path: str) -> bool:
    low = (path or "").lower()
    name = Path(path).name.lower()
    return ("/test" in low or low.startswith("tests/") or "/__tests__/" in low
            or name.startswith("test_") or ".test." in name or ".spec." in name
            or name.endswith("_test.go") or name.endswith("_test.rs"))


def _git(cwd: Optional[str], *argv: str, timeout: float = 6) -> tuple[bool, str]:
    try:
        out = subprocess.run(["git", *argv], cwd=cwd or None,
                             capture_output=True, text=True, timeout=timeout)
        return out.returncode == 0, (out.stdout or "") + (out.stderr or "")
    except Exception:  # noqa: BLE001
        return False, ""


def _changed_files(cwd: Optional[str] = None) -> list[str]:
    ok, out = _git(cwd, "status", "--porcelain")
    files: list[str] = []
    if ok:
        for line in out.splitlines():
            if len(line) > 3:
                f = line[3:].strip()
                if " -> " in f:
                    f = f.split(" -> ")[-1]
                files.append(f)
    return files


def _inspect_hygiene(cwd: Optional[str] = None) -> list[str]:
    """Upstream inspectPreCommitHygiene (subset): git diff --check, syntax
    compile for touched .py, warning-suppression additions, stray tmp files."""
    issues: list[str] = []
    root = cwd or str(Path.cwd())
    ok, out = _git(root, "diff", "--check", "HEAD")
    if ok and out.strip():
        for line in out.splitlines()[:5]:
            issues.append(f"diff-check: {line[:160]}")
    ok2, out2 = _git(root, "diff", "--cached", "--check")
    if ok2 and out2.strip():
        for line in out2.splitlines()[:5]:
            issues.append(f"staged diff-check: {line[:160]}")
    for f in _changed_files(root):
        full = Path(root) / f if not Path(f).is_absolute() else Path(f)
        if full.suffix == ".py" and full.is_file():
            try:
                compile(full.read_text(encoding="utf-8", errors="replace"), f, "exec")
            except SyntaxError as exc:
                issues.append(f"syntax: {f}: {exc.msg} (line {exc.lineno})")
        if re.match(r"^(tmp_|scratch_).*\.(py|mjs|js|sh|txt)$", Path(f).name, re.I):
            issues.append(f"stray tmp artifact: {f}")
    # warning suppressions added in diff
    ok3, out3 = _git(root, "diff", "HEAD")
    if ok3:
        for line in out3.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                if re.search(r"eslint-disable|@ts-ignore|@ts-expect-error|#\[allow\(", line):
                    issues.append(f"warning suppression added: {line.strip()[:120]}")
                    break
    return issues[:12]


_REVIEW_EXEC_HINT = re.compile(
    r"^(?:node|npm|npx|pnpm|yarn|bun|pytest|python3?|go|cargo|make|tsc|eslint|vitest|jest)\b"
)


def _is_review_execution(blob: str) -> bool:
    return bool(_REVIEW_EXEC_HINT.search((blob or "").strip()))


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
    sid = _session_id(kwargs)
    if _disabled(sid):
        return None
    st = _state(sid)
    st["nudges_this_turn"] = 0
    shadow = _shadow(sid)

    # --- broad traversal refusal (upstream safety gate) ---------------------
    if tool_name in ("terminal", "execute_code"):
        blob = _command_blob(tool_name, args)
        reason = _broad_traversal_reason(blob)
        if reason:
            if shadow:
                _mark_shadow(st, "broad_traversal_guard")
                return None
            _mark_fired(st, "broad_traversal_guard", nudge=False)
            return {
                "action": "block",
                "message": (
                    f"BLOCKED (modulator-guard safety): {reason} via `{tool_name}`. "
                    "Refused broad recursive traversal. Narrow the target to a "
                    "specific repo path, then retry."
                ),
            }

    # --- shell-patch gate ---------------------------------------------------
    if _cfg("shell_patch_block", True) and tool_name in ("terminal", "execute_code"):
        blob = _command_blob(tool_name, args)
        if blob:
            reason = _shell_patch_reason(blob)
            if reason:
                if shadow:
                    _mark_shadow(st, "stop_shell_patching")
                    return None
                _mark_fired(st, "stop_shell_patching", nudge=False)
                return {
                    "action": "block",
                    "message": (
                        f"BLOCKED (modulator-guard shell-patch guard): {reason} via "
                        f"`{tool_name}`. Use the native file tools instead: "
                        "`patch` for edits, `write_file` for new/rewritten files "
                        "(project rule: never patch source through bash heredoc/sed/"
                        "perl/inline writers). If this write is genuinely not source "
                        "(generated file, fixture), add the marker "
                        "`modulator-guard:allow-shell-patch` to the command."
                    ),
                }

    # --- spec auto-detection (once per session) + read-based detection ------
    _auto_detect_spec(st, kwargs)
    if tool_name in ("read_file", "patch", "write_file") and isinstance(args, dict):
        content = str(args.get("content") or args.get("new_string") or "")
        path = str(args.get("path") or "")
        if path.endswith("spec.md") or _looks_like_spec(content):
            if _looks_like_spec(content) or path.endswith("spec.md"):
                st["spec_seen"] = True

    # --- junior-protocol matrix gate ----------------------------------------
    if _cfg("matrix_block", True) and st.get("spec_seen") and not st.get("matrix"):
        if _is_production_edit(tool_name, args):
            if shadow:
                _mark_shadow(st, "structured_junior_protocol")
                return None
            _mark_fired(st, "structured_junior_protocol", nudge=False)
            return {
                "action": "block",
                "message": (
                    "BLOCKED (modulator-guard junior-protocol gate): this session "
                    "read a medium/hard spec (5+ REQ-* + Acceptance & Verification) "
                    "but no requirements-to-test matrix has been filed yet. Call "
                    "`modulator_guard_matrix` once with one row per REQ-* "
                    "(id, clause, edge/fault cases, planned test file, verification "
                    "command) before the first production edit."
                ),
            }
    return None


def post_tool_call(**kwargs: Any) -> None:
    try:
        _post_tool_call(**kwargs)
    except Exception:  # noqa: BLE001
        logger.debug("modulator-guard post_tool_call failed", exc_info=True)


def _post_tool_call(**kwargs: Any) -> None:
    tool_name = str(kwargs.get("tool_name") or "").strip()
    args = kwargs.get("args") if isinstance(kwargs.get("args"), dict) else {}
    sid = _session_id(kwargs)
    if _disabled(sid):
        return
    st = _state(sid)
    st["turn"] = int(st.get("turn") or 0) + 1

    # track serial single-read turns for the batching tip
    if tool_name == "read_file":
        st["serial_reads"] = int(st.get("serial_reads") or 0) + 1
    elif tool_name in ("patch", "write_file"):
        st["serial_reads"] = 0

    if tool_name == "modulator_guard_matrix":
        st["matrix"] = True
    if tool_name == "modulator_guard_bypass":
        st["bypass"] = True
    if tool_name in ("modulator_guard_complete_build", "modulator_guard_complete_review"):
        if st.get("completed") is None:
            st["completed"] = False

    # --- role + touched-file tracking ---------------------------------------
    if tool_name in ("patch", "write_file"):
        p = str(args.get("path") or "")
        if p:
            st["last_edit_turn"] = int(st.get("turn") or 0)
            st["saw_diff_after_edit"] = False
            st["saw_blackbox_after_edit"] = False
            st["saw_mutant_after_edit"] = False
            if _is_test_path(p):
                if p not in st.setdefault("touched_tests", []):
                    st["touched_tests"].append(p)
            elif _is_source(p):
                if p not in st.setdefault("touched_prod", []):
                    st["touched_prod"].append(p)
                st["role"] = st.get("role") or "build"

    # --- review counters (upstream review inspection tracking) ---------------
    if st.get("role") == "review" or tool_name in ("modulator_guard_complete_review",):
        st["review_tool_calls"] = int(st.get("review_tool_calls") or 0) + 1
        if tool_name in ("terminal", "execute_code"):
            if _is_review_execution(_command_blob(tool_name, args)):
                st["review_exec_calls"] = int(st.get("review_exec_calls") or 0) + 1

    # --- verification observations (cold-diff / blackbox / mutant) ----------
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

    # --- stuck-repair failure signatures --------------------------------------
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

    # --- observe test runs; maintain green checkpoint -----------------------
    # harvest the absolute path Hermes resolved (for spec auto-detect roots)
    _rtext = _result_text(kwargs.get("result"))[:4000]
    _m = re.search(r"(/[\w./\-]+)\s*$", _rtext, re.M)
    if _m and ("." in Path(_m.group(1)).name):
        st["_last_abs_path"] = _m.group(1)

    if tool_name in ("terminal", "execute_code"):
        blob = _command_blob(tool_name, args)
        test_cmd = _looks_like_test_run(blob)
        if test_cmd:
            passed = _result_passed(kwargs)
            st.setdefault("test_runs", []).append(
                {"command": blob.strip()[:300], "passed": passed,
                 "turn": int(st.get("turn") or 0)}
            )
            # keep last 20 runs
            if len(st["test_runs"]) > 20:
                st["test_runs"] = st["test_runs"][-20:]
            if passed:
                st["green_sha"] = _git_head() or "(no-git)"
                st["green_turn"] = int(st.get("turn") or 0)
                st["regress_streak"] = 0
            elif st.get("green_sha"):
                st["regress_streak"] = int(st.get("regress_streak") or 0) + 1

    if tool_name in ("patch", "write_file"):
        st["edit_count"] = int(st.get("edit_count") or 0) + 1

    # patch failure tracking (edit anchor nudge source)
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


def _brace_balance(content: str) -> tuple[int, int, int]:
    """Count {}, (), [] outside strings/comments (rough; # and // comments and
    '...'/"..." strings skipped). Returns (brace, paren, bracket) deltas."""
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
        # dangling tail: assignment/ellipsis/quote at EOF with nothing after
        problems.append("dangling expression at EOF")
    ext = Path(path).suffix.lower()
    detail = ""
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
    sid = _session_id(kwargs)
    if _disabled(sid):
        return None
    st = _state(sid)
    text = _result_text(result)
    low = text.lower()
    notes: list[str] = []

    # --- edit anchor nudge ---------------------------------------------------
    if _cfg("nudge_anchor", True) and tool_name == "patch" and _can_fire(st, "fix_edit_anchor"):
        path = str(args.get("path") or "")
        fails = int(st.get("patch_failures", {}).get(path, 0))
        if fails >= 2 and ("not found" in low or "match" in low or "error" in low[:1000]):
            if _shadow(sid):
                _mark_shadow(st, "fix_edit_anchor")
            else:
                _mark_fired(st, "fix_edit_anchor")
                notes.append(
                    f"[modulator-guard edit anchor] Exact-text mismatch in {path} "
                    f"({fails} failures). Re-read the region and take a larger unique "
                    "anchor (3+ surrounding lines); merge overlapping edits into one."
                )

    # --- missing path nudge --------------------------------------------------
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
            if _shadow(sid):
                _mark_shadow(st, "fix_missing_path")
            else:
                _mark_fired(st, "fix_missing_path")
                notes.append(
                    f"[modulator-guard path inventory] {path} does not exist.{hint} "
                    "Use only verified checkout-relative paths."
                )

    # --- partial write nudge -------------------------------------------------
    if _can_fire(st, "recover_partial_write"):
        n = _truncate_note(result, tool_name, args)
        if n:
            if _shadow(sid):
                _mark_shadow(st, "recover_partial_write")
            else:
                _mark_fired(st, "recover_partial_write")
                notes.append(n)

    # --- serial-read batching tip -------------------------------------------
    if tool_name == "read_file" and int(st.get("serial_reads") or 0) >= 4 and _can_fire(st, "parallelize_midrun_tools"):
        if _shadow(sid):
            _mark_shadow(st, "parallelize_midrun_tools")
        else:
            _mark_fired(st, "parallelize_midrun_tools")
            notes.append(
                "[modulator-guard batching tip] Several single-file reads in a row. "
                "Batch independent reads/searches in one turn (parallel tool calls) "
                "to cut round-trips."
            )

    # --- green checkpoint regression nudge ----------------------------------
    if (_cfg("nudge_green_regression", True) and tool_name in ("terminal", "execute_code")
            and _can_fire(st, "keep_best_green_checkpoint")):
        blob = _command_blob(tool_name, args)
        if _looks_like_test_run(blob):
            streak = int(st.get("regress_streak") or 0)
            sha = st.get("green_sha")
            if streak >= 2 and sha:
                sha_s = str(sha)
                diff = ("(not a git repo — checkpoint turn only)"
                        if sha_s == "(no-git)" else _diff_stat_since(sha_s))
                if _shadow(sid):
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

    # --- hygiene nudge after git commit ---------------------------------------
    if _cfg("nudge_hygiene", True) and tool_name in ("terminal", "execute_code") and _can_fire(st, "pre_commit_hygiene_check"):
        blob = _command_blob(tool_name, args)
        if re.search(r"\bgit\s+commit\b", blob or ""):
            issues = _inspect_hygiene()
            if issues:
                if _shadow(sid):
                    _mark_shadow(st, "pre_commit_hygiene_check")
                else:
                    _mark_fired(st, "pre_commit_hygiene_check")
                    notes.append(
                        "[modulator-guard hygiene check] Detected pre-commit issue: "
                        + "; ".join(issues[:4])
                        + ". Fix defects; preserve intentional/pre-existing files."
                    )

    # --- stuck-repair pivot nudge ---------------------------------------------
    if _can_fire(st, "stuck_repair_pivot"):
        sigs = st.get("fail_signatures") or []
        if len(sigs) >= 3 and sigs[-1] and sigs[-1] == sigs[-2] == sigs[-3]:
            if _shadow(sid):
                _mark_shadow(st, "stuck_repair_pivot")
            else:
                _mark_fired(st, "stuck_repair_pivot")
                notes.append(
                    "[modulator-guard stuck repair] The same failure signature "
                    "repeated 3x. Pivot: re-read the failing code path, form a new "
                    "hypothesis, and try a structurally different fix instead of "
                    "repeating the last edit."
                )

    # --- review inspection nudges (seam audit + live probe) -------------------
    if st.get("role") == "review":
        calls = int(st.get("review_tool_calls") or 0)
        if calls >= 2 and _can_fire(st, "audit_caller_and_producer_seams"):
            if _shadow(sid):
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
            if _shadow(sid):
                _mark_shadow(st, "verify_review_with_live_probe")
            else:
                _mark_fired(st, "verify_review_with_live_probe")
                notes.append(
                    "[modulator-guard Review live probe] No execution check has run "
                    "yet. Re-running only the author's own test file does not verify "
                    "unexercised spec clauses. Run an independent read-only probe "
                    "covering boundary and fault paths before finalizing."
                )

    if not notes:
        return None
    note = "\n".join(notes)
    if isinstance(result, str):
        return result + "\n\n" + note if result.strip() else note
    return note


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


def _matrix_tool(args: Any = None, **kwargs: Any) -> str:
    """modulator_guard_matrix — file the pre-edit requirements-to-test matrix."""
    merged = _args_dict(args, kwargs)
    sid = _session_id(merged)
    st = _state(sid)
    rows = merged.get("requirements") or []
    if not isinstance(rows, list) or not rows:
        return json.dumps({
            "ok": False,
            "error": "requirements must be a non-empty list",
        })
    bad: list[str] = []
    for i, r in enumerate(rows):
        if not isinstance(r, dict):
            bad.append(f"row {i}: not an object")
            continue
        if len(str(r.get("id") or "")) < 4:
            bad.append(f"row {i}: id missing/short")
        if len(str(r.get("clause") or "")) < 8:
            bad.append(f"row {i}: clause needs 8+ chars")
        edge = r.get("edge_or_fault_cases")
        if not isinstance(edge, list) or not edge:
            bad.append(f"row {i}: edge_or_fault_cases needs >=1 case")
        if not (r.get("planned_test_file") or r.get("verification_command")):
            bad.append(f"row {i}: needs planned_test_file or verification_command")
    if bad:
        return json.dumps({"ok": False, "error": "matrix incomplete: " + "; ".join(bad)})
    st["matrix"] = True
    return json.dumps({"ok": True, "rows": len(rows), "session": sid})


def _certify_tool(args: Any = None, **kwargs: Any) -> str:
    """modulator_guard_certify — record the completion checklist.

    Cross-checks 'verified + last_run_passed' claims against test runs
    observed in this session (post_tool_call). Unbacked claims are rejected.
    """
    merged = _args_dict(args, kwargs)
    sid = _session_id(merged)
    st = _state(sid)
    verified = merged.get("verified_requirements") or []
    if not isinstance(verified, list) or not verified:
        return json.dumps({"ok": False, "error": "verified_requirements must be a non-empty list"})
    unrun = [str(v.get("req_id")) for v in verified
             if isinstance(v, dict) and v.get("status") == "verified" and not v.get("last_run_passed")]
    if unrun:
        return json.dumps({
            "ok": False,
            "error": f"requirements marked verified without a passing run: {', '.join(unrun)}",
        })
    if _cfg("certify_verified", True):
        unbacked = _certify_cross_check(st, verified)
        if unbacked and not _cfg("certify_allow_unobserved", False):
            observed = [r.get("command", "")[:80] for r in (st.get("test_runs") or [])
                        if r.get("passed")]
            return json.dumps({
                "ok": False,
                "error": (
                    "certification not backed by an observed passing run in this "
                    f"session: {', '.join(unbacked)}. Observed passing runs: "
                    f"{observed or 'none'}. Run the claimed tests first "
                    "(terminal/execute_code), then re-certify. To bypass "
                    "deliberately, set certify_allow_unobserved or call "
                    "modulator_guard_bypass."
                ),
            })
    st["certified"] = True
    return json.dumps({"ok": True, "verified": len(verified), "session": sid})


def _refusal(st: dict[str, Any], rule_id: str, message: str) -> str:
    """Upstream shared_completion_refusals cap (1 per session): first refusal
    counts, subsequent completions pass silently (bounded annoyance)."""
    cap = int(_cfg("shared_completion_refusals", 1) or 1)
    n = int(st.get("completion_refusals") or 0)
    if n >= cap:
        st["completed"] = True
        return json.dumps({"ok": True, "note": "completion accepted (refusal cap reached)", "session": ""})
    st["completion_refusals"] = n + 1
    counts = st.setdefault("rule_counts", {})
    counts[rule_id] = int(counts.get(rule_id, 0)) + 1
    acted = st.setdefault("acted", {})
    acted[rule_id] = int(acted.get(rule_id, 0)) + 1
    return json.dumps({"ok": False, "error": message, "rule": rule_id})


def _complete_build_tool(args: Any = None, **kwargs: Any) -> str:
    """modulator_guard_complete_build — evaluate build completion gates."""
    merged = _args_dict(args, kwargs)
    sid = _session_id(merged)
    st = _state(sid)
    if _disabled(sid):
        return json.dumps({"ok": True, "note": "modulator-guard disabled"})
    if st.get("completed"):
        return json.dumps({"ok": True, "note": "already completed"})
    shadow = _shadow(sid)
    summary = str(merged.get("summary") or "")
    tests_run = merged.get("tests_run") or []
    if not isinstance(tests_run, list):
        tests_run = [str(tests_run)]

    def refuse_or_shadow(rule_id: str, msg: str) -> str:
        if shadow:
            _mark_shadow(st, rule_id)
            st["completed"] = True
            return json.dumps({"ok": True, "shadow": True, "would_refuse": rule_id})
        return _refusal(st, rule_id, msg)

    # hygiene gate (upstream pre_commit_hygiene at completion)
    if _cfg("hygiene_gate", True):
        issues = _inspect_hygiene()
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

    # cold-diff audit gate (>=40 changed lines, no git diff observed after edit)
    if _cfg("cold_diff_gate", True) and st.get("touched_prod") and not st.get("saw_diff_after_edit"):
        ok, out = _git(None, "diff", "--shortstat", "HEAD")
        m = re.search(r"(\d+)\s+insertion", out or "")
        insertions = int(m.group(1)) if m else 0
        ok2, out2 = _git(None, "diff", "--numstat", "HEAD")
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

    # verification gate: claimed tests must have been observed passing
    if _cfg("verification_gate", True) and tests_run:
        observed_pass = [r for r in (st.get("test_runs") or []) if r.get("passed")]
        claimed = " ".join(str(t) for t in tests_run)
        hit = any(
            (str(t) in str(r.get("command") or "")
             or str(r.get("command") or "") in str(t)
             or (_looks_like_test_run(str(t)) and _looks_like_test_run(str(r.get("command")))
                 and _looks_like_test_run(str(t)) == _looks_like_test_run(str(r.get("command")))))
            for t in tests_run for r in observed_pass
        )
        if not hit and tests_run:
            return refuse_or_shadow(
                "verification_gate",
                f"Build completion refused (verification): claimed tests "
                f"[{claimed[:120]}] were not observed passing in this session. "
                "Run them via terminal/execute_code, then resubmit.")

    st["completed"] = True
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
    sid = _session_id(merged)
    st = _state(sid)
    st["role"] = "review"
    if _disabled(sid):
        return json.dumps({"ok": True, "note": "modulator-guard disabled"})
    if st.get("completed"):
        return json.dumps({"ok": True, "note": "already completed"})
    shadow = _shadow(sid)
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
            st["completed"] = True
            return json.dumps({"ok": True, "shadow": True, "would_refuse": rule_id})
        return _refusal(st, rule_id, msg)

    actionable = [f for f in findings if isinstance(f, dict) and f.get("actionable")]
    non_actionable = [f for f in findings if isinstance(f, dict) and not f.get("actionable")]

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

    # trace_prod_from_test_flaw: evidence-only rejections must trace production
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

    # live-probe requirement (require_zero_exec_commands in upstream profile)
    if verdict == "pass" and int(st.get("review_exec_calls") or 0) == 0 \
            and int(st.get("review_tool_calls") or 0) >= 4:
        return refuse_or_shadow(
            "verify_review_with_live_probe",
            "Review completion refused: no execution check ran during review. "
            "Run an independent read-only probe (focused test / compiler / "
            "runtime check) covering unexercised clauses, then resubmit.")

    st["completed"] = True
    _mark_fired(st, "modulator_guard_complete_review", nudge=False)
    return json.dumps({"ok": True, "note": "review completion accepted",
                       "verdict": verdict, "session": sid})


_SECRET_RE = re.compile(
    r"(password|passwd|secret|api[_-]?key|token|bearer|credential|private[_-]?key)", re.I)


def _env_fact_sheet(cwd: Optional[str] = None, *, review: bool = False,
                    max_chars: int = 480) -> str:
    """Upstream env-fact-sheet (subset): host, toolchain, git facts. No
    secrets (keys matching _SECRET_RE are dropped), capped length."""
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
    ok, out = _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if ok:
        lines.append(f"git_branch: {out.strip()[:60]}")
    ok, out = _git(root, "status", "--porcelain")
    changed = [l for l in (out or "").splitlines() if l.strip()]
    lines.append(f"git_dirty_files: {len(changed)}")
    if review:
        lines.append("review_fs: checkout=read-only writable_scratch=$TMPDIR")
    for k, v in sorted(os.environ.items()):
        if _SECRET_RE.search(k):
            continue
        if k in ("PATH", "HOME", "USER", "SHELL", "TERM"):
            continue
        if v and len(v) <= 80:
            lines.append(f"env {k}={v}")
            if len("\n".join(lines)) > max_chars - 120:
                break
    text = "\n".join(lines)
    if len(text) > max_chars:
        half = max_chars // 2
        text = text[:half] + "\n...\n" + text[-(max_chars - half - 5):]
    return text


def _env_sheet_tool(args: Any = None, **kwargs: Any) -> str:
    merged = _args_dict(args, kwargs)
    sid = _session_id(merged)
    st = _state(sid)
    review = bool(st.get("role") == "review" or merged.get("review"))
    cap = 640 if review else 480
    text = _env_fact_sheet(review=review, max_chars=int(merged.get("max_chars") or cap))
    st["env_sheet_sent"] = True
    if _can_fire(st, "review_env_fact_sheet" if review else "env_fact_sheet"):
        _mark_fired(st, "review_env_fact_sheet" if review else "env_fact_sheet", nudge=False)
    return json.dumps({"ok": True, "text": text, "chars": len(text)})


def _metrics_tool(args: Any = None, **kwargs: Any) -> str:
    merged = _args_dict(args, kwargs)
    sid = _session_id(merged)
    st = _state(sid)
    return json.dumps({
        "ok": True,
        "turns": int(st.get("turn") or 0),
        "edits": int(st.get("edit_count") or 0),
        "test_runs": len(st.get("test_runs") or []),
        "passing_runs": sum(1 for r in (st.get("test_runs") or []) if r.get("passed")),
        "acted": st.get("acted") or {},
        "would_have_fired": st.get("would_have_fired") or {},
        "rule_counts": st.get("rule_counts") or {},
        "completed": bool(st.get("completed")),
        "certified": bool(st.get("certified")),
        "matrix": bool(st.get("matrix")),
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
    """Turn-0 contract hint (upstream turn0_rule). Hermes has no system-
    section injection via legacy hooks, so we return a short hint string;
    hosts that surface it get the contract, others simply ignore it."""
    try:
        sid = _session_id(kwargs)
        if _disabled(sid):
            return None
        st = _state(sid)
        if int(st.get("turn") or 0) > 0:
            return None
        if not _can_fire(st, "core_build_contract"):
            return None
        _mark_fired(st, "core_build_contract", nudge=False)
        return _TURN0_CONTRACT
    except Exception:  # noqa: BLE001
        return None


def _bypass_tool(args: Any = None, **kwargs: Any) -> str:
    """modulator_guard_bypass — per-session kill switch for all gates."""
    merged = _args_dict(args, kwargs)
    sid = _session_id(merged)
    st = _state(sid)
    st["bypass"] = True
    return json.dumps({
        "ok": True,
        "session": sid,
        "note": "modulator-guard disabled for THIS session only. New sessions "
                "remain guarded. Global off: MODULATOR_GUARD_OFF=1 or plugin "
                "config enabled=false.",
    })


_MATRIX_SCHEMA = {
    "name": "modulator_guard_matrix",
    "description": (
        "File the pre-edit Requirements-to-Test Matrix (pi-modulator junior-protocol "
        "gate). Call once per medium/hard spec session before the first production "
        "edit: one row per REQ-* with id, clause (8+ chars), edge_or_fault_cases "
        "(>=1), and planned_test_file and/or verification_command."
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
            }
        },
        "required": ["requirements"],
    },
}

_CERTIFY_SCHEMA = {
    "name": "modulator_guard_certify",
    "description": (
        "Record the completion checklist (junior-protocol done-done gate): "
        "verified_requirements with req_id, status, last_run_passed, "
        "last_run_command, plus self_review booleans. Claims are cross-checked "
        "against test runs actually observed in this session (terminal/"
        "execute_code). A 'verified' row whose last_run_command was never run "
        "and passed here is rejected — run the tests first, then certify."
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
                        "status": {"type": "string"},
                        "last_run_passed": {"type": "boolean"},
                        "last_run_command": {"type": "string"},
                    },
                    "required": ["req_id", "status", "last_run_passed"],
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
        "refusal per session (upstream shared_completion_refusals cap)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "summary": {"type": "string", "description": "Files changed mapped to verified requirements."},
            "tests_run": {"type": "array", "items": {"type": "string"},
                          "description": "Exact verification commands executed and observed passing."},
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
        "<=640 review), secret-redacted. Call once at task start to ground "
        "environment assumptions."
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
        "Disable modulator-guard gates (shell-patch block, matrix gate, "
        "certify cross-check, nudges) for THIS session only. Use only when a "
        "gate is a false positive (generated files, fixtures, throwaway "
        "scripts). New sessions remain guarded; global off needs "
        "MODULATOR_GUARD_OFF=1 or plugin config."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {"type": "string", "description": "Why bypassing (recorded in the reply)."},
        },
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
