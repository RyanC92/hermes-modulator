---
name: modulator-build
description: Implement a feature or fix against a spec.md (or inline task) using parallel file discovery, a pre-edit Requirements-to-Test Matrix on medium/hard specs, native file edits, verification commands, and modulator_complete_build. Invoke via /skill:modulator-build.
disable-model-invocation: true
license: GPL-3.0-only
---

# Modulator Build

Implement the requested spec or task, verify it with runnable commands, and finish via `modulator_complete_build`.

## Arguments

Accept `[path/to/spec.md]` (optional) and/or an inline task description.

## Phase 1: Batched Parallel Discovery (No Serial 1-File Turns)

1. Read `spec.md` (if provided) together with any known target files, adjacent modules, and existing tests in **parallel tool batches**.
2. Do not emit filler narration between tool calls ("Now I will read...", "Let me check..."). Call tools directly until you have full context.
3. Ground yourself in the live code before editing:
   - Identify every `REQ-*` clause, `Shared Contracts` boundary, target file, and verification command in `spec.md`.
   - Reuse existing helpers, types, and test patterns instead of introducing duplicate utilities or speculative abstractions.

## Phase 2: Pre-Edit Requirements-to-Test Matrix (Medium / Hard Specs)

Before making your **first production file edit** on a complex spec (4,000+ chars and 5+ requirements, or any multi-file medium/hard spec), submit a JSON **Requirements-to-Test Matrix** via `modulator_artifact({ kind: "matrix", payload })` where `payload` is a JSON string matching:

```json
{
  "requirements": [
    {
      "id": "REQ-1",
      "clause": "Concrete behavioral summary from spec.md (8+ chars)",
      "edge_or_fault_cases": ["boundary or error case to verify"],
      "planned_test_file": "test/example.test.mjs",
      "verification_command": "npm test"
    }
  ]
}
```

Every `REQ-*` clause must map to a checkout-relative `planned_test_file` (or `verification_command`) and at least one concrete edge/error/fault case that fails if the behavior is missing or subtly wrong.

## Phase 3: Minimal, Native Implementation

- **Use native `edit` and `write` tools exclusively** for file changes. Never patch or write source/test files through `bash` (`cat <<EOF`, `sed -i`, `perl -pi`, or inline `node`/`python` file writers).
- **Clean edit anchors:** When calling `edit`, copy `oldText` verbatim from the file you just read with 3+ unique surrounding lines so anchors match on the first attempt. Combine nearby changes in one file cleanly instead of making redundant overlapping edits.
- **Minimal diff in the right place:**
  - Fix root causes, not symptom paths; check other callers of anything you modify.
  - Keep changes strictly scoped to the spec and its tests—no unrelated refactoring, no speculative flags/shims, no dead code.
  - Preserve brownfield invariants and trust-boundary validation.

## Phase 4: Real Verification & Hygiene

1. Run the exact verification commands listed in `spec.md`'s `## Acceptance & Verification` (plus focused tests as you iterate).
2. Add or update focused tests that reject the named failure hypotheses:
   - Exercise real behavior, error paths, and boundary conditions (`>` vs. `>=`, empty/null inputs, failure atomicity).
   - Never weaken existing assertions to make tests pass.
   - Never add brittle UI presentation assertions (exact copy strings, CSS classes, DOM snapshots, render-only smoke tests).
3. Maintain a clean, green state:
   - Do not finish while regressed from an earlier passing test run.
   - Check `git status` and `git diff --check` before finishing: remove stray temporary files, debug logs, and unjustified lint/type suppression comments.
   - If the user or workflow expects commits, commit coherent, clean changes and re-run verification on the committed tree.

## Phase 5: Final Check and Completion

Before finishing:

1. Inspect your full diff (`git diff` or `git diff --stat`) and verify every `REQ-*` and `Shared Contracts` obligation is actually implemented and tested (not partially wired or stubbed).
2. On complex specs where you submitted a pre-edit `matrix`, record your completion checklist via `modulator_artifact({ kind: "certification", payload })` (JSON string) after your final passing test run:

```json
{
  "verified_requirements": [
    {
      "req_id": "REQ-1",
      "status": "verified",
      "last_run_passed": true,
      "last_run_command": "npm test"
    }
  ],
  "self_review": {
    "baseline_tests_intact": true,
    "no_untested_clauses": true,
    "boundary_and_fault_paths_checked": true
  }
}
```

3. Call `modulator_complete_build` with:
   - `summary`: concise summary mapping changed files to verified requirements,
   - `tests_run`: array of exact verification commands you executed and observed passing,
   - `notes`: optional residual caveats or follow-ups (omit if none).
4. If `modulator_complete_build` returns a refusal, read the refusal carefully, fix the exact gap (missing matrix, missing certification, missing test coverage, hygiene issue, or regression), re-run verification, and call `modulator_complete_build` again.
5. Always finish by calling `modulator_complete_build`—do not stop with a prose-only reply.
