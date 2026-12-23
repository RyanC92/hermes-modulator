---
name: modulator-spec
description: Write a self-contained spec.md from repository code, with shared contracts, numbered REQ-* requirements, and runnable verification commands. Invoke via /skill:modulator-spec.
disable-model-invocation: true
license: GPL-3.0-only
---

# Modulator Spec

Write a self-contained `spec.md` for a feature, bugfix, or refactor based on the repository's code. Do not modify application or test files while writing a spec; write only `spec.md`.

## Arguments & Output Path

Accept `<goal or task description>` and an optional output path (for example `--out path/to/spec.md` or a `.md` path in the request).

- If the user specifies a `.md` path, write there.
- Otherwise, derive a lowercase kebab-case `<slug>` from the feature title and write to `.modulator/specs/<slug>/spec.md`.

## Step 1: Parallel Repository Grounding

Before drafting a single line of the spec, inspect the repository in parallel tool batches (no serial one-file lookup turns and no filler narration between read calls):

1. Inspect repository structure, manifest/config (`package.json`, `pyproject.toml`, `Cargo.toml`, `go.mod`, `Makefile`, etc.), and existing test scripts.
2. Locate the exact modules, entry points, types, callers, and adjacent test files touched by the goal using `find`, `grep`, and `read`.
3. Note existing conventions: language/runtime versions, error handling style, export conventions, and runnable test/lint/typecheck commands.

### Engineering Decisions (No Open-Questions List)

Resolve ordinary engineering choices directly from repository conventions, existing contracts, and minimal-implementation principles:

- **Reuse before inventing:** Check whether an existing helper, type, or module already owns the concern before proposing a new file or abstraction.
- **Minimal implementation:** Avoid speculative flags, extension points, compatibility shims, or extra layers unless required by the goal or observed callers.
- **No open questions:** Do not leave an "Open Questions" or "TBD" section. For any ambiguity that can be settled from repo precedent or safe defaults, choose the simplest sound option and state the decision explicitly. Only stop and ask the user if a destructive, irreversible, security, or core product-direction choice cannot be determined from the request or repository.

## Step 2: Author `spec.md` (Exact Compatible Structure)

Write the spec using the exact top-level heading structure parsed by `@pathguided/pi-modulator` (`src/spec-parser.mjs`):

```markdown
# <Feature Title>

## Overview & Scope

<2–4 sentences stating the problem/goal and concrete outcome.>

### Target files
- `path/to/file-to-modify.ext` — <responsibility / change>
- `path/to/new-file.ext` — <responsibility> (new)
- `path/to/tests.test.ext` — <behavioral verification>

### Out of scope
- <Explicit boundary of what will NOT be changed>

### Brownfield invariants
- <Existing public behavior, callers, or data contracts that must remain intact>

## Shared Contracts

<Specify external and cross-module boundaries in full; leave private internal helper structure to the implementer.>

- **Exported symbols & signatures:** Exact names, parameter shapes (positional vs. options object), defaults, and return shapes (distinguish `null` vs. `undefined` vs. `0` vs. `[]`).
- **Schemas / data shapes:** Exact keys, types, and nullability grounded in observed repo code or the user's stated contract.
- **Error / refusal matrix:** `Condition -> exact error type/code, exit code (if CLI), and atomicity/no-op behavior`.
- **State transitions & boundary rules:** Exact inequalities (`>` vs. `>=`, `<` vs. `<=`), sort order, tie-breaking, and trust-boundary invariants (path containment, validation, redaction).

## Requirements

### REQ-1: <Short Concrete Behavior Name>
- <Falsifiable, observable behavioral clause.>
- <Edge case / boundary condition / non-happy-path behavior.>

### REQ-2: <Short Concrete Behavior Name>
- <Falsifiable, observable behavioral clause.>
- <Interaction with existing callers or error path.>

## Acceptance & Verification

### Verification commands
Run these exact commands from the repository root:

```sh
<exact test command, e.g. npm test>
<exact typecheck/build command if applicable>
```

### Failure hypotheses to reject
- **REQ-1:** <Concrete plausible bug or wrong implementation that tests must catch and fail on.>
- **REQ-2:** <Concrete plausible bug or edge-case regression that tests must catch and fail on.>

### Regression suites to preserve
- <Existing suites/checks that must continue to pass without weakening assertions.>
```

## Authoring Guardrails

- **Anti-hallucination:** Cite exact file paths, symbol names, CLI flags, keys, or closed enums only when verified in the live repository or explicitly specified by the user. Never invent ungrounded paths or APIs.
- **Falsifiable clauses:** Every `REQ-N` must be objectively verifiable without subjective judgment. Include non-happy-path and boundary behaviors.
- **No brittle presentation assertions:** Never require tests that assert exact UI copy, CSS classes, DOM markup snapshots, or render-without-crash checks. Specify behavioral contracts and real inputs/outputs instead.
- **Proportionality:** Scale the spec to the change. Small changes usually need 2–4 `REQ-*` entries; multi-file changes should cover every cross-module contract and failure path.

## Step 3: Handoff

After writing `spec.md`, reply concisely with:
1. The exact written path (`spec.md`),
2. The count of `REQ-*` clauses and target files,
3. The exact next command to build it: `/skill:modulator-build <path/to/spec.md>`.
