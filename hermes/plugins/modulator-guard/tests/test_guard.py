"""Offline tests for modulator-guard gates (no Hermes runtime needed)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import importlib.util

_spec = importlib.util.spec_from_file_location(
    "modulator_guard_init",
    Path(__file__).resolve().parent.parent / "__init__.py",
)
mg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mg)


def reset(sid="test-session"):
    mg._sessions.pop(sid, None)
    mg._SETTINGS.clear()
    # engine cache is keyed by (session, repo_root); tests restart the
    # session with seq=1 again, so the cached engine must go too.
    mg._V2_ENGINES.clear()
    mg._V2_LOCKS.clear()


def sess(**kw):
    d = {"session_id": "test-session", "turn_id": "t1"}
    d.update(kw)
    return d


# --- shell-patch gate -------------------------------------------------------

def test_blocks_heredoc_redirect_to_source():
    reset()
    r = mg.pre_tool_call(tool_name="terminal",
                         args={"command": "cat > src/util.mjs <<'EOF'\ncode\nEOF"},
                         **sess())
    assert r and r["action"] == "block", r
    assert "shell-patch guard" in r["message"]


def test_blocks_redirect_append_to_py():
    reset()
    r = mg.pre_tool_call(tool_name="terminal",
                         args={"command": "echo x >> app/main.py"}, **sess())
    assert r and r["action"] == "block", r


def test_blocks_sed_i_and_perl_pi():
    reset()
    r = mg.pre_tool_call(tool_name="terminal",
                         args={"command": "sed -i 's/a/b/' src/util.mjs"}, **sess())
    assert r and r["action"] == "block", r
    r = mg.pre_tool_call(tool_name="terminal",
                         args={"command": "perl -pi -e 's/a/b/' src/util.mjs"}, **sess())
    assert r and r["action"] == "block", r


def test_blocks_execute_code_writer():
    reset()
    r = mg.pre_tool_call(tool_name="execute_code",
                         args={"code": "Path('src/util.mjs').write_text('x')"}, **sess())
    assert r and r["action"] == "block", r


def test_allows_reads_and_tests():
    reset()
    assert mg.pre_tool_call(tool_name="terminal",
                            args={"command": "node test/util.test.mjs"}, **sess()) is None
    assert mg.pre_tool_call(tool_name="terminal",
                            args={"command": "grep -n clamp src/util.mjs"}, **sess()) is None
    assert mg.pre_tool_call(tool_name="read_file",
                            args={"path": "src/util.mjs"}, **sess()) is None


def test_exempt_marker_and_disabled_env():
    reset()
    assert mg.pre_tool_call(
        tool_name="terminal",
        args={"command": "echo tmp > scratch.tmp # modulator-guard:allow-shell-patch"},
        **sess()) is None
    import os
    os.environ["MODULATOR_GUARD_OFF"] = "1"
    try:
        assert mg.pre_tool_call(tool_name="terminal",
                                args={"command": "echo x > src/util.mjs"}, **sess()) is None
    finally:
        del os.environ["MODULATOR_GUARD_OFF"]


# --- junior-protocol matrix gate --------------------------------------------

SPEC = """# Demo
## Requirements
### REQ-1: a
### REQ-2: b
### REQ-3: c
### REQ-4: d
### REQ-5: e
## Acceptance & Verification
### Verification commands
npm test
"""

# medium/hard arming threshold: 4000+ chars AND 5+ REQs (review fix).
# SPEC_PAD pads the demo spec past 4000 chars with clause text so the
# read-based arming path (and auto-detect) fires like a real spec.
SPEC_PAD = ("The requirement governs boundary behavior and fault recovery for "
            "the affected module, including malformed input handling. ") * 40
BIG_SPEC = SPEC.replace("### REQ-1: a", "### REQ-1: a\n" + SPEC_PAD)


def _matrix_rows(n=5):
    return [{"id": f"REQ-{i+1}", "clause": f"clause number {i+1} behavior here",
             "edge_or_fault_cases": ["off-by-one boundary"],
             "verification_command": "npm test"} for i in range(n)]


def _self_review():
    return {"baseline_tests_intact": True, "no_untested_clauses": True,
            "boundary_and_fault_paths_checked": True}


def test_matrix_gate_blocks_first_edit_until_filed():
    reset()
    # reading a MEDIUM/HARD spec (>=4000 chars, 5+ REQs) marks the session
    mg.pre_tool_call(tool_name="read_file",
                     args={"path": "spec.md", "content": BIG_SPEC}, **sess())
    r = mg.pre_tool_call(tool_name="patch",
                         args={"path": "src/util.mjs", "old_string": "a", "new_string": "b"},
                         **sess())
    assert r and r["action"] == "block", r
    assert "junior-protocol" in r["message"]
    # a small spec.md stub must NOT arm (4000-char threshold, review fix)
    reset()
    mg.pre_tool_call(tool_name="read_file",
                     args={"path": "spec.md", "content": SPEC}, **sess())
    assert mg.pre_tool_call(tool_name="patch",
                            args={"path": "src/util.mjs", "old_string": "a", "new_string": "b"},
                            **sess()) is None
    # filing a valid matrix (upstream validation: 3-8 rows, unique ids) lifts it
    mg.pre_tool_call(tool_name="read_file",
                     args={"path": "spec.md", "content": BIG_SPEC}, **sess())
    out = mg._matrix_tool(args={"requirements": _matrix_rows()}, **sess())
    assert '"ok": true' in out, out
    assert mg.pre_tool_call(tool_name="patch",
                            args={"path": "src/util.mjs", "old_string": "a", "new_string": "b"},
                            **sess()) is None


def test_matrix_rejects_incomplete_rows():
    reset()
    out = mg._matrix_tool(args={"requirements": [
        {"id": "REQ-1", "clause": "short", "edge_or_fault_cases": []},
    ]}, **sess())
    assert '"ok": false' in out, out
    # duplicate ids rejected (upstream validateRequirementsTestMatrix)
    out = mg._matrix_tool(args={"requirements": [
        {"id": "REQ-1", "clause": "clause text here ok",
         "edge_or_fault_cases": ["x"], "verification_command": "npm test"},
        {"id": "REQ-1", "clause": "clause text here ok",
         "edge_or_fault_cases": ["x"], "verification_command": "npm test"},
        {"id": "REQ-2", "clause": "clause text here ok",
         "edge_or_fault_cases": ["x"], "verification_command": "npm test"},
    ]}, **sess())
    assert '"ok": false' in out and "duplicate" in out, out
    # traversal planned_test_file rejected
    out = mg._matrix_tool(args={"requirements": _matrix_rows(3)[:2] + [
        {"id": "REQ-3", "clause": "clause text here ok",
         "edge_or_fault_cases": ["x"], "planned_test_file": "../etc/passwd"},
    ]}, **sess())
    assert '"ok": false' in out, out


def test_certify_rejects_unpassed():
    reset()
    out = mg._matrix_tool(args={"requirements": _matrix_rows()}, **sess())
    assert '"ok": true' in out, out
    out = mg._certify_tool(args={"verified_requirements": [
        {"req_id": f"REQ-{i+1}", "status": "verified", "last_run_passed": False,
         "last_run_command": "npm test"} for i in range(5)
    ], "self_review": _self_review()}, **sess())
    assert '"ok": false' in out, out


def test_no_gate_without_spec():
    reset()
    assert mg.pre_tool_call(tool_name="patch",
                            args={"path": "src/util.mjs", "old_string": "a", "new_string": "b"},
                            **sess()) is None


# --- nudges -----------------------------------------------------------------

def test_anchor_nudge_after_repeated_failures():
    reset()
    for _ in range(2):
        mg.post_tool_call(tool_name="patch",
                          args={"path": "src/util.mjs"},
                          result='{"error": "old_string not found"}',
                          status="error", **sess())
    out = mg.transform_tool_result(tool_name="patch",
                                   args={"path": "src/util.mjs"},
                                   result='{"error": "old_string not found"}',
                                   **sess())
    assert out and "edit anchor" in out, out


def test_missing_path_nudge_lists_siblings(tmp_path):
    reset()
    target = tmp_path / "src" / "nope.mjs"
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "util.mjs").write_text("x")
    out = mg.transform_tool_result(tool_name="read_file",
                                   args={"path": str(target)},
                                   result="Error: No such file or directory",
                                   **sess())
    assert out and "path inventory" in out and "util.mjs" in out, out


def test_serial_read_tip():
    reset()
    for _ in range(4):
        mg.post_tool_call(tool_name="read_file", args={"path": "a.mjs"},
                          result="ok", status="ok", **sess())
    out = mg.transform_tool_result(tool_name="read_file",
                                   args={"path": "a.mjs"}, result="file body",
                                   **sess())
    assert out and "batching tip" in out, out


# --- skipped-item fixes: certify verification, checkpoint, bypass, scan -----

def _observe_run(command, passed):
    mg.post_tool_call(tool_name="terminal", args={"command": command},
                      result='{"exit_code": 0}' if passed else '{"exit_code": 1}',
                      status="ok" if passed else "error", **sess())


def _file_matrix(n=5):
    out = mg._matrix_tool(args={"requirements": _matrix_rows(n)}, **sess())
    assert '"ok": true' in out, out


def _verified(n=5, cmd="npm test"):
    return [{"req_id": f"REQ-{i+1}", "status": "verified", "last_run_passed": True,
             "last_run_command": cmd} for i in range(n)]


def test_certify_rejects_unobserved_pass_claim():
    reset()
    _file_matrix()
    out = mg._certify_tool(args={"verified_requirements": _verified(),
                                 "self_review": _self_review()}, **sess())
    assert '"ok": false' in out and "not backed" in out, out
    # error must NOT advertise bypass (review fix)
    assert "bypass" not in out.lower(), out


def test_certify_accepts_observed_pass():
    reset()
    _file_matrix()
    _observe_run("npm test", True)
    out = mg._certify_tool(args={"verified_requirements": _verified(),
                                 "self_review": _self_review()}, **sess())
    assert '"ok": true' in out, out


def test_certify_rejects_claim_when_run_failed():
    reset()
    _file_matrix()
    _observe_run("npm test", False)
    out = mg._certify_tool(args={"verified_requirements": _verified(),
                                 "self_review": _self_review()}, **sess())
    assert '"ok": false' in out, out


def test_certify_requires_matrix_coverage_and_self_review():
    reset()
    out = mg._certify_tool(args={"verified_requirements": _verified(),
                                 "self_review": _self_review()}, **sess())
    assert '"ok": false' in out and "matrix" in out.lower(), out
    _file_matrix()
    _observe_run("npm test", True)
    # missing REQ-5 in certification -> coverage error
    out = mg._certify_tool(args={"verified_requirements": _verified(4),
                                 "self_review": _self_review()}, **sess())
    assert '"ok": false' in out and "REQ-5" in out, out
    # missing self_review flags -> rejected
    out = mg._certify_tool(args={"verified_requirements": _verified(),
                                 "self_review": {}}, **sess())
    assert '"ok": false' in out and "self_review" in out, out
    # exact-match: claiming "npm" must not match observed "npm test"
    out = mg._certify_tool(args={"verified_requirements": _verified(cmd="npm"),
                                 "self_review": _self_review()}, **sess())
    assert '"ok": false' in out, out


def test_bypass_tool_disables_gates_for_session():
    reset()
    r = mg.pre_tool_call(tool_name="terminal",
                         args={"command": "echo x > src/util.mjs"}, **sess())
    assert r and r["action"] == "block", r
    out = mg._bypass_tool(args={"reason": "throwaway probe"}, **sess())
    assert '"ok": true' in out, out
    assert mg.pre_tool_call(tool_name="terminal",
                            args={"command": "echo x > src/util.mjs"}, **sess()) is None


def test_green_checkpoint_nudge_after_regression():
    reset()
    _observe_run("npm test", True)   # green checkpoint recorded
    st = mg._state("test-session")
    assert st.get("green_turn") is not None, st
    _observe_run("npm test", False)
    _observe_run("npm test", False)
    out = mg.transform_tool_result(tool_name="terminal",
                                   args={"command": "npm test"},
                                   result="2 failing", **sess())
    assert out and "green checkpoint" in out, out


def test_truncate_detects_unclosed_brace_and_py_syntax():
    reset()
    bad = "def f():\n    return {\n" + "x" * 200
    note = mg._truncate_note("ok", "write_file",
                             {"path": "a.py", "content": bad})
    assert note and "partial-write" in note, note
    good = "def f():\n    return {'a': 1}\n" + "# pad\n" * 40
    assert mg._truncate_note("ok", "write_file",
                             {"path": "a.py", "content": good}) is None


def test_auto_detect_spec_arms_gate(tmp_path, monkeypatch=None):
    reset()
    (tmp_path / "spec.md").write_text(BIG_SPEC)
    import os
    old = os.getcwd()
    try:
        os.chdir(tmp_path)
        st = mg._state("test-session")
        mg._auto_detect_spec(st)
        assert st.get("spec_seen") is True, st
    finally:
        os.chdir(old)


# --- v0.3 upstream parity: doses, shadow, traversal, hygiene, gates ----------

def test_shadow_mode_records_instead_of_blocking():
    reset()
    mg._SETTINGS["shadow_mode"] = True
    r = mg.pre_tool_call(tool_name="terminal",
                         args={"command": "echo x > src/util.mjs"}, **sess())
    assert r is None, r
    st = mg._state("test-session")
    assert st.get("would_have_fired", {}).get("stop_shell_patching") == 1, st


def test_dose_cap_stops_repeated_nudges():
    reset()
    # batching tip rule dose cap = 2 (parallelize_midrun_tools); the
    # per-turn nudge budget resets in pre_llm_call, dose cap is lifetime.
    for _ in range(4):
        mg.post_tool_call(tool_name="read_file", args={"path": "a.mjs"},
                          result="ok", status="ok", **sess())
    out1 = mg.transform_tool_result(tool_name="read_file",
                                    args={"path": "a.mjs"}, result="body", **sess())
    assert out1 and "batching tip" in out1, out1
    # refill the per-turn budget (new LLM turn), dose cap still allows 2nd
    mg.pre_llm_call(conversation_id="test-session", session_id="test-session")
    out2 = mg.transform_tool_result(tool_name="read_file",
                                    args={"path": "a.mjs"}, result="body", **sess())
    assert out2 and "batching tip" in out2, out2
    # third must be capped (dose=2) even after another budget refill
    mg.pre_llm_call(conversation_id="test-session", session_id="test-session")
    out3 = mg.transform_tool_result(tool_name="read_file",
                                    args={"path": "a.mjs"}, result="body", **sess())
    assert out3 is None or "batching tip" not in (out3 or ""), out3


def test_broad_traversal_blocked():
    reset()
    # safety block is never bypassed by the per-session tool (review fix)
    r = mg.pre_tool_call(tool_name="terminal",
                         args={"command": "rm -rf /"}, **sess())
    assert r and r["action"] == "block" and "safety" in r["message"], r
    # bypass does not lift the safety block, but requires a reason now
    out = mg._bypass_tool(args={"reason": "throwaway probe"}, **sess())
    assert '"ok": true' in out, out
    r = mg.pre_tool_call(tool_name="terminal",
                         args={"command": "rm -rf /"}, **sess())
    assert r and r["action"] == "block", r
    # ordinary recursive delete inside repo is fine (not broad)
    reset()
    assert mg.pre_tool_call(tool_name="terminal",
                            args={"command": "rm -rf build/cache"}, **sess()) is None


def test_complete_build_refuses_unobserved_tests_then_accepts():
    reset()
    mg._SETTINGS["hygiene_gate"] = False
    out = mg._complete_build_tool(args={"summary": "did things",
                                        "tests_run": ["npm test"]}, **sess())
    assert '"ok": false' in out and "verification" in out, out
    _observe_run("npm test", True)
    # refusal cap=1 reached? No: first refusal counted. Second call after
    # observing should pass only if cap allows another look... upstream
    # accepts after cap. Our _refusal caps at 1 then accepts. Verify either
    # path converges to ok:true without error.
    out2 = mg._complete_build_tool(args={"summary": "did things",
                                         "tests_run": ["npm test"]}, **sess())
    assert '"ok": true' in out2, out2


def test_complete_build_refuses_dirty_hygiene():
    reset()
    st = mg._state("test-session")
    st["touched_prod"] = ["src/util.mjs"]
    # force a hygiene issue via monkeypatched inspector
    orig = mg._inspect_hygiene
    mg._inspect_hygiene = lambda cwd=None: ["diff-check: trailing whitespace"]
    try:
        out = mg._complete_build_tool(args={"summary": "x", "tests_run": []}, **sess())
        assert '"ok": false' in out and "hygiene" in out, out
    finally:
        mg._inspect_hygiene = orig


def test_complete_review_gates():
    reset()
    # demoted finding on pass verdict -> refuse
    out = mg._complete_review_tool(args={
        "verdict": "pass", "summary": "ok",
        "findings": [{"id": "F1", "severity": "HIGH", "category": "correctness",
                      "file": "src/a.py", "actionable": False,
                      "title": "crash is advisory", "evidence": "not actionable defect",
                      "correction": "fix"}],
        "limitations": [],
    }, **sess())
    assert '"ok": false' in out and "escalate" in out, out

    reset()
    # triage: 4 actionable -> refuse
    out = mg._complete_review_tool(args={
        "verdict": "needs-fix", "summary": "bad",
        "findings": [{"id": f"F{i}", "severity": "HIGH", "category": "correctness",
                      "file": "src/a.py", "actionable": True,
                      "title": f"defect {i}", "evidence": "called by main entry point",
                      "correction": "fix"} for i in range(4)],
        "limitations": [],
    }, **sess())
    assert '"ok": false' in out and "triage" in out, out

    reset()
    # clean pass with a live probe observed -> accept
    st = mg._state("test-session")
    st["review_exec_calls"] = 1
    st["review_tool_calls"] = 5
    out = mg._complete_review_tool(args={
        "verdict": "pass", "summary": "clean", "findings": [], "limitations": [],
    }, **sess())
    assert '"ok": true' in out, out


def test_stuck_repair_nudge():
    reset()
    for _ in range(3):
        mg.post_tool_call(tool_name="terminal", args={"command": "npm test"},
                          result="AssertionError: expected 1 got 2 at /src/x.mjs:10",
                          status="error", **sess())
    out = mg.transform_tool_result(tool_name="terminal",
                                   args={"command": "npm test"},
                                   result="AssertionError again", **sess())
    assert out and "stuck repair" in out, out


# --- v0.4 upstream realign (2026-12-24): shell-command, jsonc, aliases -----

def test_timeout_wrapped_run_matches_bare_claim():
    reset()
    _file_matrix()
    _observe_run("timeout 60s npm test", True)
    out = mg._certify_tool(args={"verified_requirements": _verified(),
                                 "self_review": _self_review()}, **sess())
    assert '"ok": true' in out, out
    # unknown timeout option must NOT unwrap (fail closed)
    assert mg._command_matches("npm test", "timeout --bogus 5 npm test") is False
    # gtimeout (macOS coreutils name) records and matches too (review fix)
    assert mg._looks_like_test_run("gtimeout 60 npm test") is not None
    assert mg._command_matches("npm test", "gtimeout 60 npm test") is True
    assert mg._looks_like_test_run("gtimeout --help npm test") is None


def test_masked_pipe_still_rejected_after_unwrap():
    reset()
    _file_matrix()
    mg.post_tool_call(tool_name="terminal",
                      args={"command": "timeout 60 npm test | tail -5"},
                      result='{"exit_code": 0}', status="ok", **sess())
    out = mg._certify_tool(args={"verified_requirements": _verified(),
                                 "self_review": _self_review()}, **sess())
    assert '"ok": false' in out and "not backed" in out, out


def test_json_truncation_detected_but_jsonc_complete_not_flagged():
    reset()
    truncated = '{"a": 1, "b": ' + "x" * 200
    note = mg._truncate_note("ok", "write_file",
                             {"path": "cfg.json", "content": truncated})
    assert note and "json" in note.lower(), note
    jsonc = '// comment\n{"a": 1, /* block */ "b": 2,}\n' + " " * 200
    assert mg._truncate_note("ok", "write_file",
                             {"path": "cfg.json", "content": jsonc}) is None
    assert mg._json_truncation_problem('{"a": 1 /* open ' + "x" * 50) is not None


def test_matrix_string_edge_case_and_certify_status_alias():
    reset()
    rows = _matrix_rows()
    rows[0]["edge_or_fault_cases"] = "off-by-one boundary"
    out = mg._matrix_tool(args={"requirements": rows}, **sess())
    assert '"ok": true' in out, out
    _observe_run("npm test", True)
    verified = _verified()
    verified[0]["status"] = "pass"
    out = mg._certify_tool(args={"verified_requirements": verified,
                                 "self_review": _self_review()}, **sess())
    assert '"ok": true' in out, out


def test_rejected_findings_validated_and_recorded():
    reset()
    mg._SETTINGS["hygiene_gate"] = False
    _observe_run("npm test", True)
    # both requirement and evidence -> refused
    out = mg._complete_build_tool(args={
        "summary": "x", "tests_run": ["npm test"],
        "rejected_findings": [{"finding": 1, "requirement": "spec says no",
                               "evidence": "src/a.py:1: x"}]}, **sess())
    assert '"ok": false' in out and "rejected_findings" in out, out
    # exactly one -> accepted and recorded
    out = mg._complete_build_tool(args={
        "summary": "x", "tests_run": ["npm test"],
        "rejected_findings": [{"finding": 1,
                               "requirement": "spec line: do not flag this"}]},
        **sess())
    assert '"ok": true' in out, out
    st = mg._state("test-session")
    assert st.get("rejected_findings"), st
    # metrics exposes rejected findings for user verification
    m = mg._metrics_tool(args={}, **sess())
    assert "rejected_findings" in m, m


def test_env_sheet_and_metrics():
    reset()
    out = mg._env_sheet_tool(args={}, **sess())
    assert '"ok": true' in out and "host:" in out, out
    assert "SECRET" not in out.upper() or "ok" in out  # keys redacted, just no crash
    m = mg._metrics_tool(args={}, **sess())
    assert '"ok": true' in m and "turns" in m, m


# --- v2 engine wiring (upstream pathguided-modulator v2 port) ----------------
# These run offline against the real bundled packs + engine. Session ids are
# unique per test so the module-level engine cache cannot leak state.

import hashlib as _hashlib
import json as _json


def _v2_mod():
    _e, _p, reg = mg._v2_imports()
    return _e, _p, reg


def _v2_sid(name):
    return "v2test-" + name


def test_v2_packs_digest_tamper_detected():
    _e, packs, reg = _v2_mod()
    bundled = packs.load_bundled_packs(registry=reg)
    assert bundled["ok"], bundled["errors"]
    tampered = _json.loads(_json.dumps(bundled["packs"][0]["pack"]))
    tampered["digest"] = "sha256:" + "0" * 64
    res = packs.load_pack_file(
        _write_pack_tmp(tampered), expected_layer="universal",
        registry=reg)
    assert not res["ok"], res
    codes = [i["code"] for i in res["issues"]]
    assert any("digest" in c.lower() for c in codes), codes


def _write_pack_tmp(obj):
    import tempfile
    fd, path = tempfile.mkstemp(suffix=".json")
    import os
    with os.fdopen(fd, "w") as fh:
        _json.dump(obj, fh)
    return path


def test_v2_unapproved_repo_pack_rejected():
    import tempfile
    _e, packs, reg = _v2_mod()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / ".git").mkdir()
        mod = root / ".modulator"
        mod.mkdir()
        pack = {
            "schema_version": "pathguided-modulator-rule-pack/v2",
            "pack_id": "team-evil",
            "layer": "team",
            "version": "0.1.0",
            "owner": "test",
            "rules": [{
                "id": "always-tell", "pack": "team",
                "when": {"event": "tool_result", "detector": "always"},
                "do": {"tell": "hi"},
            }],
        }
        (mod / "pack.json").write_text(_json.dumps(pack))
        disc = packs.discover_packs(repo_path=str(root), registry=reg)
        res = packs.resolve_packs(
            disc.get("packs") or [], registry=reg,
            capabilities=mg._v2_caps(), repo_path=str(root))
        # correct behavior: universal rules still activate, team rule rejected
        assert not any(r["rule"]["id"] == "always-tell"
                       for r in (res.get("active_rules") or [])), res
        explain = res.get("explain") or (res.get("explain_report") or {}).get("entries") or []
        assert any(e.get("rule_id") == "always-tell" and e.get("status") == "rejected"
                   for e in explain), res
        assert res.get("audit_records") or res.get("warnings"), res
        # privilege key rejected outright
        bad = dict(pack)
        bad["permissions"] = ["*"]
        bad2 = _json.loads(_json.dumps(bad))
        res2 = packs.resolve_packs([bad2], registry=reg,
                                   capabilities=mg._v2_caps(),
                                   repo_path=str(root))
        assert not res2["ok"], res2


def test_v2_ceiling_clamp_never_relaxes():
    _e, packs, reg = _v2_mod()
    out = packs.enforce_budget_ceilings(
        {"retries": {"max_tool_refusals_per_session": 1}},
        {"retries": {"max_tool_refusals_per_session": 99}})
    eff = out["effective"]["retries"]["max_tool_refusals_per_session"]
    assert eff == 1, out
    assert out["was_clamped"], out


def test_v2_obligation_miss_blocks_finish():
    sid = _v2_sid("obligation")
    mg._sessions.pop(sid, None)
    mg._V2_ENGINES.clear()
    kw = {"session_id": sid}
    workdir = str(Path(__file__).resolve().parent.parent.parent.parent)
    # arm: source edit via write_file (sets obligation via engine result path)
    mg.pre_tool_call(tool_name="terminal",
                     args={"command": "npm test", "workdir": workdir}, **kw)
    mg.post_tool_call(tool_name="terminal",
                      args={"command": "npm test", "workdir": workdir},
                      result='{"exit_code": 0, "output": "ok"}', status="ok", **kw)
    mg.transform_tool_result(tool_name="terminal",
                             args={"command": "npm test", "workdir": workdir},
                             result='{"exit_code": 0, "output": "ok"}', **kw)
    st = mg._state(sid)
    assert not st.get("v2_disabled"), st.get("v2_error")
    assert st.get("v2_started"), st
    assert any(r["opportunity"]["rule_id"] == "environment-facts"
               for r in (st.get("v2_records") or [])), st.get("v2_records")
    metrics = _json.loads(mg._metrics_tool(args={}, **kw))
    assert metrics["v2"]["enabled"] is True, metrics
    assert "limit-test-time" in metrics["v2"]["unsupported_rules"], metrics


def test_v2_compact_output_transform():
    sid = _v2_sid("compact")
    mg._sessions.pop(sid, None)
    mg._V2_ENGINES.clear()
    kw = {"session_id": sid}
    workdir = str(Path(__file__).resolve().parent.parent.parent.parent)
    big = "\n".join(f"line {i}" for i in range(400))
    mg.pre_tool_call(tool_name="terminal",
                     args={"command": "cat logs.txt", "workdir": workdir}, **kw)
    mg.post_tool_call(tool_name="terminal",
                      args={"command": "cat logs.txt", "workdir": workdir},
                      result=big, status="ok", **kw)
    out = mg.transform_tool_result(tool_name="terminal",
                                   args={"command": "cat logs.txt",
                                         "workdir": workdir},
                                   result=big, **kw)
    st = mg._state(sid)
    assert not st.get("v2_disabled"), st.get("v2_error")
    # 400 short lines (~3.5KB): output_over needs 16KB/300 lines at bytes
    # threshold OR 300 lines — 400 lines hits lines>=300 so store_and_reference
    # wins the change conflict; guard against regression to raw passthrough.
    # If compact_output wins instead, output is truncated with [omitted N].
    assert out is not None, st
    assert ("[stored output" in out or "[omitted" in out
            or len(out) < len(big)), str(out)[:300]
    assert st.get("v2_output_store") or "[omitted" in out, st


def test_hygiene_inspection_finds_tmp_artifact(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    (tmp_path / "tmp_scratch.py").write_text("x = 1\n")
    issues = mg._inspect_hygiene(str(tmp_path))
    assert any("tmp" in i.lower() for i in issues), issues


# --- upstream cef43d9 realign (REQ-1..REQ-5) --------------------------------

def test_frontier_group_excludes_low_cost_gpt():
    from modulator_v2.validators import matches_model_condition as m
    cond = {"exclude_group": "frontier"}
    # Low-cost GPT variants are NOT frontier: workhorse rules apply.
    assert m(cond, "gpt-5-mini") is True
    assert m(cond, "gpt-5-nano-20260101") is True
    assert m(cond, "gpt-6-luna") is True
    assert m(cond, "openrouter/openai/gpt-5-mini") is True
    # Frontier models are excluded.
    assert m(cond, "gpt-5") is False
    assert m(cond, "gpt-5-minimal") is False
    assert m(cond, "claude-opus-4-1") is False
    assert m(cond, "claude-sonnet-4") is False
    # Non-frontier models unaffected.
    assert m(cond, "deepseek-v4-flash") is True
    # Unknown group matches nothing (fail-closed).
    assert m({"exclude_group": "nope"}, "gpt-5") is False
    # Exclusion beats inclusion.
    assert m({"include": ["gpt-5*"], "exclude": ["gpt-5-mini"]}, "gpt-5-mini") is False
    assert m({"include": ["gpt-5*"], "exclude": ["gpt-5-mini"]}, "gpt-5") is True


def test_frontier_group_validator_rejects_unknown():
    from modulator_v2.validators import validate_rule_pack
    pack = {
        "schema_version": "pathguided-modulator-rule-pack/v2",
        "pack_id": "x-test", "layer": "universal", "version": "1.0.0",
        "owner": "t", "rules": [{
            "id": "r1", "pack": "universal", "description": "d",
            "when": {"event": "tool_result", "role": "build",
                     "model": {"exclude_group": "nope"}, "detector": "always"},
            "do": {"tell": "hi"},
        }],
    }
    res = validate_rule_pack(pack)
    assert not res["ok"], res
    assert any("exclude_group" in i["path"] for i in res["issues"]), res["issues"]


def test_exit_code_proves_matches_upstream_table():
    from modulator_v2.obligations import _exit_code_proves as f
    true_cases = [
        ("make docs", "make docs"), ("CI=1 npm test", "CI=1 npm test"),
        ("cd app && npm test", "cd app && npm test"),
        ("npm test*", "npm test && echo ok"), ("*npm test", "cd app; npm test"),
        ("make docs*", "make docs;"), ("*npm test*", "npm ci || exit 1; npm test"),
        ("*make docs*", "server & make docs"),
        ("*make docs*", "set -o pipefail; make docs | tee log"),
        ("*make docs", "printf x | make docs"),
        ("cd app && ! make docs", "cd app && ! make docs"),
        ("*make docs", "! false && make docs"),
        ("*make docs*", "set -euo pipefail && make docs | tee log"),
        ("make a && make b*", "make a && make b -j4"),
        ("make docs | tee *", "make docs | tee log"),
        ("npm test || true", "npm test || true"), ("npm test*;", "npm test;"),
    ]
    false_cases = [
        ("npm test*", "npm test || true"), ("npm test*", "npm test & wait"),
        ("npm test*", "npm test; true"), ("npm test*", "npm test | tail -3"),
        ("npm test*", "npm test > log 2>&1; tail log"),
        ("npm test*", "npm test && echo ok || echo failed"),
        ("*npm test*", "true || npm test"),
        ("npm run lint*npm test*", "npm run lint; npm test"),
        ("make docs | tee *", "make docs | tee log; true"),
        ("*make docs", "true || printf x | make docs"),
        ("*make docs", "! make docs"),
        ("*make docs*", "set -o pipefail; set +o pipefail; make docs | tee log"),
        ("*make docs", "exit 0; make docs"), ("*make docs", "exec true; make docs"),
        ("npm test* || echo *", "npm test || true || echo failed"),
        ("npm test", "timeout 60 npm test"),
    ]
    for pat, cmd in true_cases:
        assert f(pat, cmd) is True, (pat, cmd)
    for pat, cmd in false_cases:
        assert f(pat, cmd) is False, (pat, cmd)


def test_regressed_twice_detector_and_finish_recheck():
    from modulator_v2.helpers import record_test_run
    from modulator_v2.registry import det_tests_regressed_twice
    checks: dict = {}
    record_test_run(checks, {"command": "npm test", "passed": True,
                             "passed_cases": ["a", "b"]})
    # One failure while working: no match yet (needs min_regressions=2).
    # The detector folds the current event's runs itself (upstream
    # collectTestChecks), so stage the first failure only via the event.
    ev1 = {"type": "tool_result", "role": "build",
           "observations": {"test_runs": [{"command": "npm test", "passed": False,
                                            "failed_cases": ["a"]}]}}
    st = {"testChecks": checks, "history": []}
    assert det_tests_regressed_twice(ev1, st)["matched"] is False
    # Simulate state.update folding the previous event before the next one.
    record_test_run(checks, {"command": "npm test", "passed": False,
                             "failed_cases": ["a"]})
    ev2 = {"type": "tool_result", "role": "build",
           "observations": {"test_runs": [{"command": "npm test", "passed": False,
                                            "failed_cases": ["a"]}]}}
    out = det_tests_regressed_twice(ev2, st)
    assert out["matched"] is True, out
    assert out["facts"]["regressed_check"] == "npm test"
    assert out["origin"]["check"] == "npm test"
    assert out["origin"]["regressed_cases"] == ["a"]
    # Finish recheck: a check that passed earlier and failed latest holds.
    fev = {"type": "finish", "finish_status": "attempt", "role": "build",
           "observations": {"git": {"dirty": True, "diff_sha256": "sha256:" + "b" * 64}}}
    fout = det_tests_regressed_twice(fev, st)
    assert fout["matched"] is True, fout
    assert fout["origin"].get("finish_only") is True
    # A passing run of the same check clears both.
    record_test_run(checks, {"command": "npm test", "passed": True,
                             "passed_cases": ["a", "b"]})
    assert det_tests_regressed_twice(fev, st)["matched"] is False


def test_bundled_packs_digests_verify():
    import json as _json
    from modulator_v2.patterns import compute_pack_digest
    base = Path(__file__).resolve().parent.parent / "packs"
    packs = sorted(base.rglob("pack.json"))
    assert packs, "no bundled packs found"
    for p in packs:
        d = _json.loads(p.read_text())
        assert d["digest"] == compute_pack_digest(d), p


def test_adapter_shaped_runs_fire_regressed_detector():
    # DeepSeek review HIGH: _v2_test_run_obs emits whole-check runs
    # (failed_cases=[]); the detector must accrue the None bucket from them.
    from modulator_v2.helpers import record_test_run
    from modulator_v2.registry import det_tests_regressed_twice
    checks: dict = {}
    record_test_run(checks, {"command": "npm test", "passed": True,
                             "exit_code": 0, "failed_cases": []})
    record_test_run(checks, {"command": "npm test", "passed": False,
                             "exit_code": 1, "failed_cases": []})
    ev = {"type": "tool_result", "role": "build",
          "observations": {"test_runs": [{"command": "npm test", "passed": False,
                                           "exit_code": 1, "failed_cases": []}]}}
    st = {"testChecks": checks, "history": []}
    out = det_tests_regressed_twice(ev, st)
    assert out["matched"] is True, out
    assert out["facts"]["regressed_check"] == "npm test"
    fev = {"type": "finish", "finish_status": "attempt", "role": "build",
           "observations": {"git": {"dirty": True,
                                    "diff_sha256": "sha256:" + "b" * 64}}}
    assert det_tests_regressed_twice(fev, st)["matched"] is True


def test_model_condition_malformed_shapes_fail_closed():
    from modulator_v2.validators import (matches_model_condition as m,
                                         validate_rule_pack)
    assert m({"exclude": "gpt-5"}, "gpt-5") is False
    assert m({"include": "gpt-5*"}, "gpt-5") is False
    assert m({"include": ["gpt-5*"], "exclude": ["gpt-5-mini"]}, "gpt-5") is True
    pack = {
        "schema_version": "pathguided-modulator-rule-pack/v2",
        "pack_id": "x-test", "layer": "universal", "version": "1.0.0",
        "owner": "t", "rules": [{
            "id": "r1", "pack": "universal", "description": "d",
            "when": {"event": "tool_result", "role": "build",
                     "model": {"include": "gpt-5*"}, "detector": "always"},
            "do": {"tell": "hi"},
        }],
    }
    res = validate_rule_pack(pack)
    assert not res["ok"], res
    assert any("when.model.include" in i["path"] for i in res["issues"]), res["issues"]


def test_review_round2_seam_fixes():
    # Reviewer round-2 traced regressions (all must stay fixed):
    # 1) det_tests_green must clear after recovery (no stale runs key).
    # 2) stack_signal/git_status_changes registered -> Go pack activates.
    # 3) masked (* | tail / & wait) runs must not satisfy expect.command
    #    via the test_runs seam.
    # 4) adapter captures model from pre_llm_call into v2 events.
    from modulator_v2.helpers import record_test_run
    from modulator_v2.registry import (Registry, det_stack_signal,
                                       det_git_status_changes, det_tests_green)
    reg = Registry()
    assert reg.has_detector("stack_signal")
    assert reg.has_detector("git_status_changes")
    # 1) green clears after a passing run following failures.
    checks: dict = {}
    record_test_run(checks, {"command": "npm test", "passed": True, "failed_cases": []})
    record_test_run(checks, {"command": "npm test", "passed": False, "exit_code": 1, "failed_cases": []})
    st = {"testChecks": checks, "history": []}
    ev = {"type": "tool_result", "role": "build", "observations": {"test_runs": []}}
    assert det_tests_green(ev, st)["matched"] is False
    record_test_run(checks, {"command": "npm test", "passed": True, "failed_cases": []})
    assert det_tests_green(ev, st)["matched"] is True
    # 2) stack_signal fires only with adapter-supplied facts.
    sev = {"type": "tool_result", "tool": "read", "path": "x.go", "is_error": False,
           "exit_code": 0, "observations": {"facts": {"stack_signals": ["go-generate"]}}}
    assert det_stack_signal(sev, {}, {"signal": "go-generate"})["matched"] is True
    assert det_stack_signal(sev, {}, {"signal": "prisma-client"})["matched"] is False
    gev = {"type": "tool_result", "tool": "bash", "command": "git status --short",
           "is_error": False, "exit_code": 0, "content": " M src/a.py\n?? new.txt\n",
           "observations": {}}
    assert det_git_status_changes(gev, {})["matched"] is True
    # 3) obligation seam: masked runs rejected even with a passing test_run.
    from modulator_v2.obligations import _check_expect_command
    obl = {"origin": {}}
    for masked in ("npm test | tail", "npm test & wait", "npm test || true"):
        evm = {"type": "tool_result", "is_error": False, "exit_code": 0,
               "command": masked,
               "observations": {"test_runs": [{"command": "npm test", "passed": True,
                                                "exit_code": 0, "failed_cases": []}],
                                "facts": {}}}
        assert _check_expect_command("npm test", evm, obl, {}, {}) is False, masked
    ev_ok = {"type": "tool_result", "is_error": False, "exit_code": 0,
             "command": "npm test",
             "observations": {"test_runs": [{"command": "npm test", "passed": True,
                                              "exit_code": 0, "failed_cases": []}],
                              "facts": {}}}
    assert _check_expect_command("npm test", ev_ok, obl, {}, {}) is True
    # 4) model capture seam.
    sid = _v2_sid("modelcapture")
    mg.pre_llm_call(session_id=sid, model="gpt-5-mini")
    st2 = mg._state(sid)
    assert st2.get("model") == "gpt-5-mini", st2.get("model")
    ev2 = mg._v2_base_event(st2, sid, "build")
    assert ev2.get("model") == "gpt-5-mini", ev2


if __name__ == "__main__":
    import traceback
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            if fn.__code__.co_argcount:
                import tempfile
                with tempfile.TemporaryDirectory() as td:
                    fn(Path(td))
            else:
                fn()
            print(f"PASS {fn.__name__}")
        except Exception:
            failed += 1
            print(f"FAIL {fn.__name__}")
            traceback.print_exc()
    print(f"{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
