# Review task: hermes-modulator v0.3.0 port

You are reviewing a Hermes Agent port of PathGuided/pi-modulator. Judge correctness, not style. For each finding give: severity (HIGH/MED/LOW), file:line, evidence, and the fix. End with a verdict line: `VERDICT: APPROve` or `VERDICT: NEEDS-FIX <n findings>`.

## What was ported

`hermes/plugins/modulator-guard/__init__.py` (v0.3.0):
- shell-patch + broad-traversal blocks (`pre_tool_call`)
- pre-edit matrix gate on medium/hard specs + certify cross-check vs observed test runs
- green-checkpoint regression nudge/gate, hygiene scan, stuck-repair pivot (identical normalized failure signature x3), cold-diff + verification gates in `modulator_guard_complete_build`
- review verdict gates in `modulator_guard_complete_review` (demoted findings, triage cap 3, evidence-only trace, unwitnessed edge cases, live-probe requirement)
- env fact sheet tool (secret-redacted), metrics tool, turn-0 hint (`pre_llm_call`)
- upstream engine parity: per-rule dose caps, max 2 nudges/turn, max 1 completion refusal/session, shadow mode (`MODULATOR_GUARD_SHADOW=1`)

Plus: `hermes/profiles/validate_profiles.py` (profile schema subset + SHA-256 pins), `hermes/scripts/ab_hermes.py` (vanilla/shadow/profiled arms), Hermes README, CHANGELOG.

Claimed not-ported (Pi-only): `extensions/modulator.ts` binding, `demo/run-demo.mjs`, HTML report + proof bundle, upstream `scripts/ab.mjs`; pathways `native_tool_contract` and `assistant_prefill` collapsed to blocks/nudges.

## Review checks

1. Any gate that can crash the host tool dispatch, deadlock, or block tools it should not (false positives on ordinary repo work)?
2. Do dose caps / refusal cap / budget behave sanely (no infinite nudge loops, no silent permanent disable)?
3. Is certify's observed-run cross-check sound (can a model game it trivially? does it wrongly reject legit flows)?
4. Any secret leakage in env sheet / metrics / logs?
5. Concurrency: session state mutated from multiple threads — are locks sufficient?
6. Are the claimed "Pi-only" skips honest, or is anything actually portable that was skipped?

Output findings only, then the VERDICT line. No summary prose beyond findings.
