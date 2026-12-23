---
name: modulator-review
description: Audit changes against a spec and git range.
version: 0.1.0
author: PathGuided contributors, Hermes Agent
license: GPL-3.0-only
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Review, Modulator, Audit]
    related_skills: [modulator-spec, modulator-build]
---

# Modulator Review Skill

Port of PathGuided/pi-modulator `modulator-review` to Hermes tools.
Read-only audit; never modify tracked source/tests. Pi's
`modulator_complete_review` maps to the Hermes tool
`modulator_guard_complete_review` (call it with your verdict + findings;
it enforces the review gates). Without the plugin, fall back to the
structured JSON verdict in your reply (or a kanban review handoff).

## When to Use

- Auditing a diff/branch against a `spec.md`, or a code review with caller-seam checks.
- Don't use for: implementing fixes (use modulator-build) or trivial diffs needing one pass.

## Procedure

1. **Batch-read everything.** In parallel: `git status` + exact diff
   (`git diff <range>` / `git show --stat`), full `spec.md`, and every changed
   non-generated source/test file end-to-end via `read_file` (never verdict on
   truncated reads). Default range: args, else uncommitted, else `HEAD~1..HEAD`.
2. **Audit lenses.** (a) Spec/contract fidelity: every REQ, signature shape
   (null vs undefined vs 0 vs []), error codes, boundary inequalities.
   (b) Caller/producer seams outside the diff via `search_files`: arity,
   sync/async, error propagation, backward compat. (c) Test rigor: both
   operands traced to real values (two undefineds compare equal); tests must
   reject the spec's failure hypotheses; flag brittle UI assertions.
   (d) Correctness/security: swallowed errors, silent fallbacks, unchecked
   null/bounds, races, injection/traversal/redaction, stale identifiers.
3. **Live probes.** Run spec verification commands + targeted read-only
   probes (`terminal`, focused tests) to confirm suspected defects with
   observed output. Unrunnable checks go in `limitations` — never claim a
   pass without running it.
4. **Report discipline.** Every finding: file+symbol, traced failing input,
   concrete harm. Severity HIGH (data loss/security/crash/wrong contract),
   MED (degraded/contract-drift/missing required coverage), LOW (advisory).
   `actionable:true` only for HIGH/MED correctness/security/guardrail/
   evidence (explicit requirement lacking exercising coverage). Never demote
   a real defect to `limitations` to force pass; trace test defects to the
   production root cause. Verdict `needs-fix` iff any actionable finding.
5. **Submit structured verdict:**

   ```json
   {"verdict":"pass|needs-fix","summary":"...","findings":[{"id":"F1","severity":"HIGH","category":"correctness","file":"...","symbol":"...","line":0,"actionable":true,"title":"...","evidence":"...","correction":"..."}],"limitations":[]}
   ```

## Pitfalls

- Reviewing hunks only, ignoring callers outside the diff.
- Re-running only the author's tests and calling unexercised clauses verified.
- Flooding with nits: keep blockers to distinct root causes (target <=3).

## Verification

- Every changed file read in full; seams checked; probes actually run.
- Verdict matches actionable findings (no demoted defects).
