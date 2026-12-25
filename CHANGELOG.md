# Changelog

All notable changes to `@pathguided/pi-modulator` (and the Hermes fork) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [hermes 0.6.0] - 2026-12-25

Daily upstream realign to `cef43d9` (83 commits since `74b51ce` reviewed; full list in `74b51ce..cef43d9`).

### Ported from upstream
- **Frontier model group (`54aba88` + `constants.mjs`/`model-id.mjs`)**: shared `frontier` group via `when.model.exclude_group`; validators accept it and reject unknown groups; unknown groups match no model (fail-closed, existing packs cannot start billed rules); exclusion beats inclusion; GPT-5 mini/nano and GPT-6 Luna (+ dated/batch/fast variants) are no longer excluded from workhorse rules. Universal + Elixir packs converted (universal digest now matches upstream `08ca4c35…`).
- **Exit-code proof (`200cfd4`, `a9fde87`)**: obligation `expect.command` now requires exit 0 to *prove* the named command ran — full POSIX-subset port of upstream `exitCodeProves`/`splitShellCommand` (shortest matching slice, pipefail tracking, `||` shielding, `!` negation, early `exit`/`exec` veto, 100-segment cap). Piped/masked runs no longer satisfy expectations; `command_unreadable` still blocks. Verified against upstream's own test table (33 cases, 0 mismatches).
- **Green-checkpoint regression (`57fd6ce`, `02d56d3`, `48e1cbc`, `706d3e9`, `7f67dd9`, `cef43d9`)**: `tests_regressed_twice` rewritten to upstream semantics — per-case failure counts (`recordTestRun` now tracks cases with `count`/`line`, `failing`, `passedRevision`; names exist only after a pass in that check; bounded LRU 500 cases/check, 200 checks/session), `additionalMatches` per regressed check, `origin.check`/`regressed_cases`, and finish-time recheck: a check that passed earlier and failed latest holds the finish until that same check passes again (refusal names `regressed_check` + cases). Fixed latent crash exposed by the port: deferred finish triggers were stored in a `set` but contain dicts — now identity-keyed.
- **Packs**: TS/Elixir refuse text now warns pipes hide results (#212, #219, #231); Go pack 1.1.0 with `go-generate` rule (#227/#229); new `git` (#230) and `prisma` (#229) stack packs synced verbatim. All 9 bundled pack digests verify.
- Guard tests 48/48 (8 new: frontier group ×2, exit-code table, regressed detector + finish recheck, adapter-shaped runs, malformed model conditions, pack digests, round-2 seams).
- **Review rounds** (PR #7, 3-model): DeepSeek round-1 needs-fix (adapter run shape inert, string include/exclude fail-open, plugin version) → all fixed + probed. Reviewer B round-1 (tests_green stale `runs` key, Go pack dropped by unregistered `stack_signal`, masked-run obligation bypass, silent deferred exception, `model=None` adapter gap) → all fixed: `tests_green` rewritten on the case record, `stack_signal`/`git_status_changes` detectors registered, obligation seam vetoes masked event commands, model captured in `pre_llm_call`, deferred faults logged. Reviewer B round-2 (Bedrock IDs fail frontier exclusion, prefixed masked commands) → `normalize_model_id` ported (vendor/router/variant stripping); `_exit_code_proves` upstream parity verified (19 true + 21 false cases, 0 mismatches vs upstream Node on the one divergent probe). Round-2 verdicts: DeepSeek pass, Reviewer A pass, Reviewer B pass except MED silent-swallow → fixed (`logger.warning`), round-3 **pass** (obligation stays open + WARNING probed). All three reviewers pass; PR #7 squash-merged.

### Not ported (Pi-only / no Hermes surface)
- Pi/DSH/OpenCode adapters and probes (`src/adapters/*`, `extensions/modulator.ts`, #119–#231 adapter work), isolated build reviews, review-brief/live-probe internals beyond what the guard already covers, harness/behavior protocols and corpora (`src/harness`, `research/behavior/*`, #209–#228 eval work), distill session-habit mining (`src/distill`, #122), coverage screening (`src/eval`, #188–#228), `scripts/ab.mjs`/`ab-reviews.mjs`/rehearsal surfaces, docs restructuring. Hermes equivalents (hooks, `hermes chat` reviews, JSON records) cover the behavior.

### Deferred (unclear — question recorded)
- Opinion packs (6, #215 opt-in build preferences) and Next.js/Expo stacks (#218): need per-package scoping + a framework detector in Hermes. Question: port the `framework` detector or keep opinion packs as documentation until Hermes has package-scoped sessions?
- New `git`/`prisma` packs reference `git_status_changes`/`stack_signal` detectors not yet registered in Hermes (pack synced, rule inert). Wire the detectors or drop the packs from the bundled set?
- Stack packs for Rust/Go/Python `verify-after-edit` (#182/#193/#195 check tracking): Hermes `_result_passed` is exit-code-first; per-case summaries remain unparsed (see 0.4.0 deferred note).

Fork base: upstream `cef43d9`.

## [hermes 0.5.0] - 2026-12-25

### Added (v2 engine port)
- **v2 rule engine in the Hermes guard** (`modulator_v2/` + bundled `packs/`): contracts (constants/patterns/validators, fail-closed), state/obligations/conflicts/timing core, detector helpers + registry (universal/review/file-check/TS/Elixir + 5 transforms), pack loader/resolver with team>stack>universal precedence, SHA-256 trust store for repo packs, budget ceilings clamp-never-relax, JSONL record store, explain. 17 universal rules active with truthful Hermes caps (`tell`, `change_output`, `refuse_call`, `refuse_finish`); 4 rules explicitly disabled (`limit-root-search-time`, `limit-test-time`, `limit-command-time` need `change_input`; `fresh-self-review` needs `isolated_review`) — visible in metrics `v2.unsupported_rules`, never silently dropped. Hermes `pre_tool_call` covers the tool_call refuse (check-and-act atomicity deviation), `transform_tool_result` covers `change_output` (compact/store-and-reference applied from the post_tool_call evaluation, no double-fire); `modulator_guard_complete_build` adds a v2 finish gate. Engine failure disables v2 for the session (fail-closed, error in metrics) and legacy gates continue.
- Guard tests 40/40 (5 new v2 tests: digest tamper, unapproved repo pack + privilege key, ceiling clamp, engine wiring + metrics, compact/store transform).

## [hermes 0.4.0] - 2026-12-24

Daily upstream realign to `74b51ce` (68 commits since fork base `d31263d` reviewed; full list in the commit history `d31263d..74b51ce`).

### Ported from upstream
- **Test-run wrappers + pipes (`2ee0ff4`)**: `timeout`/`gtimeout`/`time` prefixes unwrap for certify/verification matching (`timeout 60 npm test` certifies `npm test`); unknown options fail closed. `||`, `;`, `|` masking unchanged — a wrapped pipe is still rejected.
- **Test-summary reading ideas** (`2ee0ff4`, `349b830`, `c412ac6`): recorded as deferred — Hermes `_result_passed` is exit-code-first and never reads summaries, so per-case regression matching (`testCaseName`) and lint-total handling have no Hermes surface today. Question: should a passing exit code with a FAILED summary line ever override?
- **Truncated JSON writes (`73bd359`)**: `.json` writes are parse-checked; files complete apart from jsonc extras (comments, trailing commas, BOM) are not flagged; unterminated block comments are reported.
- **Matrix/certify validation (`926cb2d`)**: single-string `edge_or_fault_cases` normalizes to a list; `status: pass|passed` normalizes to `verified`; non-string `req_id` rejected with the expected shape. (Error-surface parity only — Hermes already enforced submission, unlike upstream v1.)
- **Builder may dispute findings (`2fa7b60`)**: `modulator_guard_complete_build.rejected_findings` validated (list, ≤20 entries, exactly one of `requirement`/`evidence`, `path:line:` shape required for evidence) and recorded; exposed via metrics for user verification. Does not gate acceptance.
- **Build skill text (`926cb2d`, `2fa7b60`, `c9fd74f`)**: full `git diff HEAD` before finishing, certification-coverage rule, invalid-matrix correction loop, `rejected_findings` procedure.
- Guard tests 35/35.
- Reviews: first round both models **needs-fix** (infinite loop in `_strip_time_wrappers` on `timeout --kill-after 5`; `--help` fail-open in test-run recognition; lax `rejected_findings`). All three fixed and re-verified pass by both models; Beam's `gtimeout` recording gap also fixed. Residual fail-closed gap: spaced `-k 5`/`-s KILL` do not unwrap (attached forms do) — false refusals only, never false passes.

### Not ported (Pi-only / no Hermes surface)
- v2 rule engine, contracts, packs, resolvers, trust store, detectors/transforms, replay, distill, eval/screening, CLI, `modulator-harness`, `MODULATOR_*` env unification (Hermes uses `MODULATOR_GUARD_*`), Pi/Dsh/OpenCode adapters and probes, isolated same-model self-review, `limit-test-time` (Pi sessions only), hangup/signal handling in `scripts/ab.mjs` and the checkpoint runner, demo/HTML report, package rename + Apache-2.0 relicense (this fork stays GPL-3.0-only), docs restructuring. Hermes equivalents (hooks, JSON summary, external reviewers) cover the behavior; per-commit detail in `d31263d..74b51ce`.

### Deferred (unclear — question recorded)
- Per-case regression + summary-based pass/fail (see above): does summary parsing belong in `_result_passed`, or stay exit-code-only?
- `e3cb31f` live-check-only-with-shell: Hermes review sessions always have `terminal`; revisit if a shell-less review toolset appears.
- `ebcc7bc`/`28bdb8d` committed-work self-review: Hermes has no isolated review subsession; the builder's own `complete_review` covers verdict shape only.
- `0dbef73` `MODULATOR_DISABLE_RULES`: no per-rule disable config in Hermes; per-session bypass + env kill switch exist instead.

Fork base: upstream `74b51ce`.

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
