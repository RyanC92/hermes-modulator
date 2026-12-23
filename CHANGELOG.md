# Changelog

All notable changes to `@pathguided/pi-modulator` (and the Hermes fork) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [hermes 0.3.1] - 2026-12-23

### Fixed (dual-model review consensus: DeepSeek V4.1 Flash + Beam Contributor both NEEDS-FIX)
- `_result_passed` now FAILS CLOSED (explicit exit_code/status-OK signals only; unknown shapes are not passes) — green checkpoint/certify can no longer be poisoned by failing runs recorded as passes.
- Certify/verification matching is now exact normalized-command equality (no substring, no test-token fallback) and requires observed runs AFTER the last edit (`run.turn > last_edit_turn`); `complete_build` requires EVERY claimed test observed and (in spec sessions) a non-empty `tests_run`.
- Matrix validation is full upstream parity (`validateRequirementsTestMatrix`): 3-8 rows, unique ids, 8+ char clauses, edge cases, checkout-relative `planned_test_file`; matrix ids are STORED. Certify enforces full REQ coverage + all three `self_review` flags (`validateDoneCertification`).
- Env fact sheet is allowlist-only (build vars + review extras, value-redacted); `max_chars` clamped to 480/640 and type-validated. Error messages redact credential-bearing command substrings.
- Per-session repo root resolved from tool args and scopes ALL git/hygiene/cold-diff/green calls (no more gateway-cwd mismatches).
- Spec arming uses `_is_medium_hard_spec` (4000+ chars AND 5+ REQs) on BOTH read and auto-detect paths; bare `spec.md` paths no longer arm. `_is_production_edit` reuses `_is_test_path` (fixed `tests/` typo).
- Shell-patch detector: upstream `INLINE_SHELL_PATCH_RE` token coverage (tee/ruby/awk/node -e writers, `write_bytes`/`open(...,'w')`), source-token requirement for in-place editors (no unconditional fallback), `/tmp`+`/dev/null` exempt, `read_text` removed.
- Broad-traversal refusal is tokenized (`shlex` per segment, `~`/`$HOME` expansion, absolute resolution, strict-ancestor-of-cwd/home) — no longer scans Python literals or flags `find .` / `rm -rf ../old-build` inside the repo.
- Dose/budget semantics: nudge budget resets per LLM turn (`pre_llm_call`), missing dose entries added (`stuck_repair_pivot`, `cold_diff_audit`, `verification_gate`, `broad_traversal_guard`), block gates document dose-tracking (still block when capped — safety > budget).
- Per-tool `completed_build`/`completed_review` flags (no cross-latch); later edits clear `completed`/`certified`; `shared_completion_refusals: 0` honored.
- Session keying uses ONLY stable ids (`conversation_id`/`session_id`); unstable callers are stateless (no `__global__` sharing, no per-turn fragmentation). All state mutation serialized under one `RLock`; FIFO eviction touches-on-access.
- Hygiene: `git diff --check` exit-2 aware, untracked-file coverage (`--untracked-files=all`), empty-repo safe, OSError-hardened.
- Profile validator finds the repo-root `profiles/` dir, pins BOTH profiles, and FAILS on zero files (never vacuous pass).
- A/B harness: env scrubbed per arm (both guard keys set explicitly), git baseline commit per arm copy, `results.json`-only summary, plugin-load probe recorded per arm.
- Bypass: requires a reason (recorded in metrics), never disables the broad-traversal safety block, and certify errors no longer advertise it.
- Review-role gates count unconditionally (role classified at completion); `_is_review_execution` searches anywhere in the blob; observed test runs count as review executions.

### Added (Hermes port, 0.3.0) — see below

## [hermes 0.3.0] - 2026-12-23

### Added (Hermes port)
- Hermes plugin `hermes/plugins/modulator-guard/` (7 tools, 4 hooks): shell-patch + broad-traversal blocks, pre-edit matrix gate, certify cross-check against observed test runs, green-checkpoint regression nudge/gate, hygiene scan, stuck-repair pivot, cold-diff + verification gates at `modulator_guard_complete_build`, review verdict gates at `modulator_guard_complete_review`, env fact sheet, metrics, turn-0 contract hint, per-rule dose caps, ≤2 nudges/turn, ≤1 completion refusal/session, shadow mode.
- Hermes skills `modulator-spec` / `modulator-build` / `modulator-review` (hand-ported).
- Profile validator `hermes/profiles/validate_profiles.py` (schema subset + SHA-256 pins).
- Hermes A/B harness `hermes/scripts/ab_hermes.py` (vanilla/shadow/profiled arms).
- Guard tests 29/29.

### Not ported (Pi-only, recorded)
- `extensions/modulator.ts` Pi API binding, `demo/run-demo.mjs` (Pi scripted provider), `scripts/visualize-ab.mjs` HTML report + proof-bundle zip, upstream `npm run ab` Pi runner. Hermes equivalents cover the behavior (live probes, JSON summary); Pi-specific surfaces have no Hermes equivalent.
- Upstream pathways with no Hermes target: `native_tool_contract` (`apply_patch` as a contracted tool) and `assistant_prefill` — collapsed to `pre_tool_call` blocks and batching nudges respectively.
- `fresh_context_subsession` and engine `beforeSettle` (engine.mjs): Hermes subagents have no engine-identical fresh-context contract; recorded here as deliberately unported.

Fork base: upstream `d31263d`.

## [0.1.0] - 2026-12-20

### Added
- JSON profile schema (`schema/profile.schema.json`, `pathguided-modulator-profile/v1`) with `additionalProperties: false` and an 18-primitive allowlist (no executable code, shell commands, or user-supplied regular expressions).
- Bundled DeepSeek V4.1 Flash profiles (`profiles/deepseek-official-v2.profile.json` and `profiles/deepseek-isoquant-v2.profile.json`), each with 18 rules (11 build, 7 review).
- Schema validator (`src/schema-validator.mjs`), profile loader with SHA-256 verification and offline cache (`src/profile-loader.mjs`), and `spec.md` parser (`src/spec-parser.mjs`).
- Modulation engine (`src/engine.mjs`) covering ambient tool guards, edit anchor recovery, partial-write checks, pre-commit hygiene, passing-test checkpoint tracking, pre-edit requirement-to-test matrix gates, and review completion checks.
- Pi 1.9+ extension (`extensions/modulator.ts`) and three standalone skills (`/skill:modulator-spec`, `/skill:modulator-build`, `/skill:modulator-review`).
- Scripted Pi demo (`npm run demo`), A/B runner and HTML report generator (`npm run ab`, `npm run visualize`), package smoke test (`npm run smoke`), and PostgreSQL 17 temporal tables example (`examples/pg17-sysver/`).
