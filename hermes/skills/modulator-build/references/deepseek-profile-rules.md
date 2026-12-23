# pi-modulator DeepSeek profile rules (Hermes port)

Source: PathGuided/pi-modulator `profiles/deepseek-official-v2.profile.json`
(upstream d31263d, sha256 e6cfa2b67b4c8e88ee6c5b8d37cdbc97e82631df2e3607909d3fa1fbfd109031).
Match: `deepseek/deepseek-flash`. 18 rules. In Hermes there is no Pi runtime
to enforce these; apply them as self-checks when the active route is a
DeepSeek workhorse model. In Pi they fire automatically as zero-byte-when-silent
nudges; here they are manual discipline.

## Build rules

1. `core_build_contract` — read spec + targets in parallel; implement via
   native edit/write; verify with focused + exact spec commands.
2. `recover_partial_write` — truncated/incomplete write: re-emit the complete
   file or close the block; re-run verification before continuing.
3. `env_fact_sheet` — turn 1: pin host/toolchain/Git facts; work from them.
4. `pre_commit_hygiene_check` — fix reported commit defects; preserve
   intentional/pre-existing files; never sweep-unrelated into the change.
5. `keep_best_green_checkpoint` — edits after a green run that regress checks:
   diff since last green (sha + stat), repair or restore, re-pass, then finish.
6. `structured_junior_protocol` — pre-edit test matrix + post-run certification
   (see modulator-build skill); finish only when every row is verified.
7. `fix_edit_anchor` — exact-text mismatch twice on one file: re-read the
   region, take a larger unique anchor; merge overlapping edits.
8. `fix_missing_path` — nonexistent path: list nearby verified siblings;
   use only checkout-relative paths you have confirmed exist.
9. `stop_shell_patching` — never patch source via bash heredoc/sed/perl/inline
   writers; switch to native edit tools immediately.
10. `parallelize_midrun_tools` — stop issuing one independent call per turn;
    batch reads/edits/checks in a single turn.
11. `stop_serial_lookups` — after repeated 1-call lookups, batch all remaining
    independent discovery, then edit.

## Review rules

1. `escalate_demoted_finding` — a real spec/behavior defect recorded as
   advisory must be promoted to actionable `needs-fix`, or proven benign.
2. `triage_blocking_findings` — merge duplicate symptoms; keep distinct
   blockers (target <=3); demote optional nits to LOW non-actionable.
3. `trace_prod_from_test_flaw` — if all findings are test/evidence, trace the
   production path behind each gap before submitting.
4. `audit_caller_and_producer_seams` — check wrappers/callers/producers of
   changed symbols, incl. extra actions or dropped fields.
5. `verify_review_with_live_probe` — run an independent read-only probe;
   the author's own tests alone do not verify unexercised clauses.
6. `parallelize_review_tools` — batch review reads/searches in one turn.

## Hermes mapping

| Pi pathway | Hermes equivalent |
|---|---|
| `tool_result_nudge` | model self-check after the tool result (this file) |
| `native_tool_contract` (`apply_patch`) | forbid shell patching; use `patch`/`write_file` |
| `assistant_prefill` | batch the next turn's calls (self-applied) |
| `completion_gate` | matrix/certification JSON blocks (modulator-build) |
| `turn0_system_rule` | skill body loaded at task start |
| `runtime_plumbing` (env fact sheet) | first-turn `terminal` facts (node/git/os) |

Not ported (Pi-only): profile loader/validator, `src/engine.mjs` enforcement,
`modulator_artifact`/`modulator_complete_*` tools, A/B harness `scripts/ab.mjs`.
An `isoquant/deepseek-v4.1-flash` variant (`deepseek-isoquant-v2`) differs only
in match/hosting; same 18 rules.
