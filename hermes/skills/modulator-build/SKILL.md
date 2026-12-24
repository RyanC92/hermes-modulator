---
name: modulator-build
description: Implement a spec with a pre-edit test matrix.
version: 0.1.0
author: PathGuided contributors, Hermes Agent
license: GPL-3.0-only
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Build, Modulator, TDD]
    related_skills: [modulator-spec, modulator-review]
---

# Modulator Build Skill

Port of PathGuided/pi-modulator `modulator-build` to Hermes tools
(`read_file`/`search_files`/`patch`/`write_file`/`terminal`).
Pi tools (`modulator_artifact`, `modulator_complete_build`) map to the
`modulator-guard` plugin tools `modulator_guard_matrix` /
`modulator_guard_certify`: the plugin blocks the first production edit on
a medium/hard spec session until the matrix is filed, and blocks
shell-patching of source files (`terminal`/`execute_code` writes).
Fallback (plugin off): emit the JSON matrix/certification in your reply.

## When to Use

- Implementing a `spec.md` (modulator-spec format) or a medium/hard multi-file task.
- Don't use for: trivial one-line fixes, or tasks where tests already exist and pass.

## Procedure

1. **Batched parallel discovery.** Read the spec + target/adjacent/test files
   in parallel `read_file`/`search_files` batches; no filler narration between
   calls. Extract every `REQ-*`, Shared Contract, target file, and verification
   command before editing. Completion: full context loaded.
2. **Pre-edit Requirements-to-Test Matrix (medium/hard only).** Before the
   first production edit (spec >=4000 chars and >=5 REQs, or any multi-file
   medium/hard spec), call `modulator_guard_matrix` (plugin gate blocks the
   edit until you do). Field shape (also accepted as a JSON block in reply
   when the plugin is off):

   ```json
   {"requirements":[{"id":"REQ-1","clause":"<8+ chars>","edge_or_fault_cases":["..."],"planned_test_file":"test/example.test.mjs","verification_command":"npm test"}]}
   ```

   Every REQ maps to a test file or command + at least one edge/fault case
   that fails if the behavior is missing or subtly wrong.

   An invalid matrix returns an error that says what to fix. Correct the
   payload and submit it again before you edit. (Hermes deviation: the
   guard blocks the first production edit until a valid matrix is filed —
   it checks submission, not only content; upstream v1 checks submitted
   matrices only.)
3. **Native edits only.** Use Hermes `patch`/`write_file` for source+tests.
   Never patch source through `terminal` shell (`cat <<EOF`, `sed -i`,
   `perl -pi`, inline writers) — modulates DeepSeek's shell-patching habit.
   Copy `old_string` verbatim from just-read text with 3+ unique surrounding
   lines. Fix root causes; grep every caller of anything you modify.
4. **Verify for real.** Run the spec's exact verification commands via
   `terminal`; add/update focused tests rejecting the named failure
   hypotheses (boundaries, error paths, atomicity). Never weaken assertions;
   no brittle UI-copy/CSS/DOM assertions. Keep best-green: if edits regress
   a passing run, diff since last green (`git diff <sha>`) and repair/restore
   before finishing. Check `git status` + `git diff --check`; remove stray
   temp/debug files + unjustified suppressions. Read your full diff with
   `git diff HEAD` (`--stat`/`--name-only` do not show the changes) and
   re-read any untracked files before finishing.
5. **Certification + completion.** After the final passing run, call
   `modulator_guard_certify` (or emit this JSON block when the plugin is off):

   ```json
   {"verified_requirements":[{"req_id":"REQ-1","status":"verified","last_run_passed":true,"last_run_command":"npm test"}],"self_review":{"baseline_tests_intact":true,"no_untested_clauses":true,"boundary_and_fault_paths_checked":true}}
   ```

   Include every requirement ID from the matrix. The certification is
   rejected if an entry is missing, not verified, or has no passing
   command. Fix the requirement and re-run its command; never mark an
   unverified requirement as verified. If a gap remains, skip the
   certification and report the gap in `notes`.

   Then report: summary (files -> verified REQs), exact tests_run commands,
   residual caveats. Never finish on red or with an untested clause.

6. **Rejecting a review finding (upstream `2fa7b60`).** If an isolated
   review returns `needs-fix`, check each finding against the spec and the
   user's requests before changing code. Fix the correct ones. For each
   incorrect finding, include it in `rejected_findings` on
   `modulator_guard_complete_build` with **exactly one** of:
   - `requirement`: quote the exact words of the spec/user request that
     contradict the finding;
   - `evidence`: cite `path:line` + at least 8 exact characters from that
     line (factual-error case).

   The user sees each rejection and verifies the interpretation.

## DeepSeek profile rules

Upstream `deepseek-official-v2` (18 rules, `deepseek/deepseek-flash`) ported as
self-checks: `references/deepseek-profile-rules.md` — read it when running a
DeepSeek route. Pi enforces these automatically; Hermes does not.

## Plugin enforcement (modulator-guard v0.3.1)

Enforced by `~/.hermes/plugins/modulator-guard` (legacy `pre_tool_call` /
`post_tool_call` / `transform_tool_result` hooks): shell-patch writes to
source blocked; first production edit on a medium/hard spec session blocked
until `modulator_guard_matrix` filed; `modulator_guard_certify` cross-
checks `verified` + `last_run_passed` claims against test runs observed in
this session (rejects unbacked claims — run tests first, then certify);
green-checkpoint regression nudge with diff-since-green; edit-anchor /
missing-path / partial-write (brace balance + py compile) / batching
nudges. Finish every build with `modulator_guard_complete_build`
(it re-evaluates hygiene/green/junior/cold-diff/verification gates;
a refusal never auto-accepts on retry). Escape hatches (deliberate only): marker
`modulator-guard:allow-shell-patch`, tool `modulator_guard_bypass`
(per-session), or env `MODULATOR_GUARD_OFF=1` (global). Spec detection:
spec-shaped content (>=4000 chars + 5+ REQ-* + Acceptance &
Verification sections) via cwd/ancestor `spec.md` scan or write/patch
content in-session; real Hermes `read_file` args carry no content, so
arming on a bare read relies on the auto-scan finding `spec.md`.

## Pitfalls

- Skipping the matrix on medium/hard specs (plugin gate blocks the edit).
- Serial single-file reads; batch discovery instead.
- Truncated writes: re-emit the complete file; verify syntax before continuing.

## Verification

- Matrix emitted pre-edit (when required); certification matches final run.
- All spec verification commands pass on the final tree; diff scoped to spec.
