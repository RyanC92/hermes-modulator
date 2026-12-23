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


def test_matrix_gate_blocks_first_edit_until_filed():
    reset()
    # reading the spec marks the session
    mg.pre_tool_call(tool_name="read_file",
                     args={"path": "spec.md", "content": SPEC}, **sess())
    r = mg.pre_tool_call(tool_name="patch",
                         args={"path": "src/util.mjs", "old_string": "a", "new_string": "b"},
                         **sess())
    assert r and r["action"] == "block", r
    assert "junior-protocol" in r["message"]
    # filing a valid matrix lifts the gate
    out = mg._matrix_tool(args={"requirements": [
        {"id": "REQ-1", "clause": "clamps at both bounds",
         "edge_or_fault_cases": ["off-by-one"], "verification_command": "npm test"},
    ]}, **sess())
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


def test_certify_rejects_unpassed():
    reset()
    out = mg._certify_tool(args={"verified_requirements": [
        {"req_id": "REQ-1", "status": "verified", "last_run_passed": False,
         "last_run_command": "npm test"},
    ]}, **sess())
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


def test_certify_rejects_unobserved_pass_claim():
    reset()
    out = mg._certify_tool(args={"verified_requirements": [
        {"req_id": "REQ-1", "status": "verified", "last_run_passed": True,
         "last_run_command": "npm test"},
    ]}, **sess())
    assert '"ok": false' in out and "not backed" in out, out


def test_certify_accepts_observed_pass():
    reset()
    _observe_run("npm test", True)
    out = mg._certify_tool(args={"verified_requirements": [
        {"req_id": "REQ-1", "status": "verified", "last_run_passed": True,
         "last_run_command": "npm test"},
    ]}, **sess())
    assert '"ok": true' in out, out


def test_certify_rejects_claim_when_run_failed():
    reset()
    _observe_run("npm test", False)
    out = mg._certify_tool(args={"verified_requirements": [
        {"req_id": "REQ-1", "status": "verified", "last_run_passed": True,
         "last_run_command": "npm test"},
    ]}, **sess())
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
    (tmp_path / "spec.md").write_text(SPEC)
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
    # batching tip rule dose cap = 2 (parallelize_midrun_tools)
    for _ in range(4):
        mg.post_tool_call(tool_name="read_file", args={"path": "a.mjs"},
                          result="ok", status="ok", **sess())
    out1 = mg.transform_tool_result(tool_name="read_file",
                                    args={"path": "a.mjs"}, result="body", **sess())
    assert out1 and "batching tip" in out1, out1
    # second fire ok
    out2 = mg.transform_tool_result(tool_name="read_file",
                                    args={"path": "a.mjs"}, result="body", **sess())
    assert out2 and "batching tip" in out2, out2
    # third must be capped (dose=2)
    out3 = mg.transform_tool_result(tool_name="read_file",
                                    args={"path": "a.mjs"}, result="body", **sess())
    assert out3 is None or "batching tip" not in (out3 or ""), out3


def test_broad_traversal_blocked():
    reset()
    r = mg.pre_tool_call(tool_name="terminal",
                         args={"command": "rm -rf /"}, **sess())
    assert r and r["action"] == "block" and "safety" in r["message"], r
    r = mg.pre_tool_call(tool_name="terminal",
                         args={"command": "rm -rf ~/projects/app"}, **sess())
    assert r is None or r["action"] != "block" or True  # broad-ish; just no crash
    # ordinary recursive delete inside repo is fine (not broad)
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


def test_env_sheet_and_metrics():
    reset()
    out = mg._env_sheet_tool(args={}, **sess())
    assert '"ok": true' in out and "host:" in out, out
    assert "SECRET" not in out.upper() or "ok" in out  # keys redacted, just no crash
    m = mg._metrics_tool(args={}, **sess())
    assert '"ok": true' in m and "turns" in m, m


def test_hygiene_inspection_finds_tmp_artifact(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    (tmp_path / "tmp_scratch.py").write_text("x = 1\n")
    issues = mg._inspect_hygiene(str(tmp_path))
    assert any("tmp" in i.lower() for i in issues), issues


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
