---
name: modulator-spec
description: Write a self-contained spec.md from repo code.
version: 0.1.0
author: PathGuided contributors, Hermes Agent
license: GPL-3.0-only
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Spec, Modulator, TDD]
    related_skills: [modulator-build, modulator-review]
---

# Modulator Spec Skill

Port of PathGuided/pi-modulator `modulator-spec` (upstream commit d31263d) to
Hermes tools. Writes only `spec.md`; never modifies application or test files.
The spec structure stays compatible with pi-modulator's `src/spec-parser.mjs`.

## When to Use

- User asks for a spec before a feature, bugfix, or refactor.
-spec-driven work where a falsifiable `REQ-*` contract is needed.
- Don't use for: one-line fixes already fully specified, or questions needing no file output.

## Procedure

1. **Parallel grounding (no serial lookups).** In parallel batches via
   `search_files` / `read_file`: repo structure + manifest/config
   (`package.json`, `pyproject.toml`, `Cargo.toml`, `go.mod`, `Makefile`),
   runnable test/lint/typecheck commands, exact target modules, entry points,
   callers, adjacent tests, and existing conventions (language/runtime,
   error style, exports). Completion: every path/symbol named in the spec was
   verified live.
2. **Decide, don't defer.** Resolve ordinary engineering choices from repo
   precedent + minimal implementation: reuse before inventing; no speculative
   flags/shims/extension points; no "Open Questions"/TBD section. Stop only
   for a destructive, irreversible, security, or product-direction choice
   that neither the request nor the repo settles.
3. **Write `spec.md`** (user-given `.md` path, else `.modulator/specs/<slug>/spec.md`)
   with exactly this structure:

   ```markdown
   # <Feature Title>

   ## Overview & Scope
   <2-4 sentences: problem + concrete outcome.>
   ### Target files
   - `path/to/file.ext` — responsibility/change
   - `path/to/tests.test.ext` — behavioral verification
   ### Out of scope
   - explicit boundary
   ### Brownfield invariants
   - existing public behavior/callers/data contracts to preserve

   ## Shared Contracts
   - Exported symbols & signatures (exact shapes; null vs undefined vs 0 vs [])
   - Schemas/data shapes (exact keys, types, nullability)
   - Error/refusal matrix (condition -> error/code, exit code, atomicity)
   - State transitions & boundary rules (> vs >=, sort order, tie-breaks)

   ## Requirements
   ### REQ-1: <Short Concrete Behavior Name>
   - falsifiable behavioral clause + edge/boundary clause
   ### REQ-2: ...

   ## Acceptance & Verification
   ### Verification commands
   ```sh
   <exact commands from repo root>
   ```
   ### Failure hypotheses to reject
   - **REQ-1:** plausible wrong implementation tests must catch
   ### Regression suites to preserve
   - existing suites that must pass unweakened
   ```
4. **Guardrails.** Anti-hallucination: cite only verified paths/symbols/flags.
   Every `REQ-*` objectively verifiable incl. non-happy paths. No brittle
   presentation assertions (exact UI copy/CSS/DOM snapshots). Scale: small
   changes 2-4 REQs; multi-file covers every cross-module contract.
5. **Handoff.** Reply with: spec path, REQ count + target file count, next
   step `skill_view(name='modulator-build')` then build that spec. Note:
   the `modulator-guard` plugin arms its matrix gate when it sees this
   spec read (5+ REQ-* + Acceptance & Verification) in the session.

## Pitfalls

- Serial one-file-at-a-time grounding: batch reads/searches instead.
- Invented APIs/flags: verify against live files or lockfile/types.
- Spec creep into code: stop at `spec.md`.

## Verification

- `spec.md` has all four top sections + numbered `REQ-*` + exact commands.
- No `TBD`/open-questions section; every REQ has a failure hypothesis.
