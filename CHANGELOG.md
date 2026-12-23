# Changelog

All notable changes to `@pathguided/pi-modulator` (and the Hermes fork) will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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

Fork base: upstream `d31263d`.

## [0.1.0] - 2026-12-20

### Added
- JSON profile schema (`schema/profile.schema.json`, `pathguided-modulator-profile/v1`) with `additionalProperties: false` and an 18-primitive allowlist (no executable code, shell commands, or user-supplied regular expressions).
- Bundled DeepSeek V4.1 Flash profiles (`profiles/deepseek-official-v2.profile.json` and `profiles/deepseek-isoquant-v2.profile.json`), each with 18 rules (11 build, 7 review).
- Schema validator (`src/schema-validator.mjs`), profile loader with SHA-256 verification and offline cache (`src/profile-loader.mjs`), and `spec.md` parser (`src/spec-parser.mjs`).
- Modulation engine (`src/engine.mjs`) covering ambient tool guards, edit anchor recovery, partial-write checks, pre-commit hygiene, passing-test checkpoint tracking, pre-edit requirement-to-test matrix gates, and review completion checks.
- Pi 1.9+ extension (`extensions/modulator.ts`) and three standalone skills (`/skill:modulator-spec`, `/skill:modulator-build`, `/skill:modulator-review`).
- Scripted Pi demo (`npm run demo`), A/B runner and HTML report generator (`npm run ab`, `npm run visualize`), package smoke test (`npm run smoke`), and PostgreSQL 17 temporal tables example (`examples/pg17-sysver/`).
