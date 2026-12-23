---
name: modulator-review
description: Audit code changes against a spec.md and git range by reading full changed files, checking callers outside the diff, running live verification probes, and submitting findings via modulator_complete_review. Invoke via /skill:modulator-review.
disable-model-invocation: true
license: GPL-3.0-only
---

# Modulator Review

Conduct an independent, read-only audit of code changes against `spec.md` (when provided) and repository invariants, then submit structured findings and a verdict via `modulator_complete_review`. Never modify tracked source or test files during review.

## Arguments

Accept optional `[path/to/spec.md]` and optional `[git-range]` (for example `main..HEAD` or `HEAD~1..HEAD`). If no git range is supplied, inspect uncommitted changes (`git status`, `git diff`, `git diff --cached`) when present, or `HEAD~1..HEAD` when the working tree is clean.

## Phase 1: Batch-Read Diff, Spec & Full Changed Files

Collect full context in **parallel tool batches** with no filler narration between calls:

1. Inspect `git status` and the exact diff for the target range (`git diff <range>` / `git show --stat`).
2. Read `spec.md` (if provided) completely.
3. Read every changed non-generated source and test file **end-to-end** (`read` with full coverage, not just diff hunks). Never return `verdict: "pass"` on truncated or partial file reads.

## Phase 2: Audit Lenses

Apply every lens below across the changed files and their surrounding seams:

1. **Spec & Shared Contract Fidelity**
   - Verify every `REQ-*` behavioral clause and every `Shared Contracts` export name, parameter/return shape (`null` vs. `undefined` vs. `0` vs. `[]`), error/refusal code, sort order, and boundary inequality (`>` vs. `>=`, `<` vs. `<=`).
   - Flag missing or drifted required contracts as actionable `MED` or `HIGH` (`correctness` or `guardrail`).

2. **Caller & Producer Seams Outside the Diff**
   - Use `grep` and `read` to inspect callers, importers, and host adapters/callbacks outside the changed files.
   - Verify arity, sync/async return shapes, bound arguments, error propagation, and brownfield backward compatibility. A changed contract whose real callers were not updated or exercised is a real finding.

3. **Test & Evidence Rigor**
   - Trace both operands of every new or changed equality/property assertion to actual values produced by the code under test (two `undefined` properties compare equal).
   - Verify tests actually exercise the required behavior and would fail on plausible wrong implementations (rejecting the spec's failure hypotheses).
   - Flag newly added brittle UI presentation assertions (exact copy strings, CSS classes, DOM markup snapshots, render-without-crash tests) as `simplification` to remove; never request one.

4. **Correctness, Security & AI-Authorship Tells**
   - Check error-swallowing `catch` blocks, silent fallbacks, unchecked key/null/bounds access, race conditions, path-traversal/injection/redaction boundaries, misunderstood third-party APIs (verify against installed types/lockfile), stale copy-paste identifiers, and unrequested scope creep.

## Phase 3: Live Verification & Reproduction Probes

Whenever executable in this environment without modifying tracked files:

- Run the verification commands from `spec.md`'s `## Acceptance & Verification` (or the repository's relevant focused test/typecheck commands) via `bash`.
- When you suspect an edge-case defect, run a targeted read-only probe (for example `node -e ...` or a focused test invocation) to confirm the failure with observed output rather than speculating.
- If a required check cannot run in this environment, record the exact gap in `limitations`—never claim a check passed without executing it.

## Phase 4: Report Discipline, Severity & Verdict

- **Concrete harm:** Every finding must cite a file and symbol, trace a specific failing input, interleaving, caller, or contract mismatch, and state what breaks if unfixed. Drop speculative complaints, style/naming preferences, and hypothetical concerns in unshown code.
- **Severity:**
  - `HIGH`: data loss, security vulnerability, crash, wrong results in normal/edge flows, or broken required contract.
  - `MED`: degraded behavior under specific conditions, contract drift, missing required test coverage for an explicit requirement, or confirmed code duplication.
  - `LOW`: minor advisory improvement (does not trigger `needs-fix`).
- **Actionability:**
  - `actionable: true` for `HIGH` or `MED` in `correctness`, `security`, `guardrail`, or `evidence` (only when an explicit requirement/hypothesis lacks exercising coverage or relies on a vacuous assertion), plus `MED` `simplification` for confirmed duplication or stale copy.
  - `actionable: false` for `LOW` findings and optional extra edge-case suggestions.
- **Root-cause & triage discipline:**
  - Never demote a real defect into `limitations` just to return `verdict: "pass"`. Use `limitations` strictly for genuine scope/environment/measurement boundaries (e.g., an unrun integration test due to missing credentials).
  - If a test-file defect reveals or correlates with a production bug, trace the production code and cite the production file—do not return `needs-fix` citing only test files when production code is responsible.
  - Keep blocking findings focused on real defects (triage and prioritize the highest-impact blockers rather than flooding with minor nits).
- **Verdict:** `"needs-fix"` if and only if at least one finding has `actionable: true`; otherwise `"pass"`.

## Phase 5: Submit Verdict via `modulator_complete_review`

Finish by calling `modulator_complete_review`:

```json
{
  "verdict": "pass | needs-fix",
  "summary": "Concise summary of files audited, live checks run, and overall verdict.",
  "findings": [
    {
      "id": "F1",
      "severity": "HIGH | MED | LOW",
      "category": "correctness | security | perf | simplification | guardrail | evidence",
      "file": "path/to/file.ext",
      "symbol": "nearestFunctionOrClassName",
      "line": 42,
      "actionable": true,
      "title": "Short concrete defect title",
      "evidence": "Observed code/probe output and traced failing input or caller.",
      "correction": "Minimal concrete fix required."
    }
  ],
  "limitations": []
}
```

If `modulator_complete_review` returns a refusal, address the specific audit gap it names (for example inspecting caller seams, running a live probe, escalating a demoted defect, tracing a production root cause, or triaging blocking findings) and re-submit. Always finish via `modulator_complete_review` rather than a prose-only reply.
