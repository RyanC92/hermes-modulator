# Hermes-modulator

**Runtime guards for Hermes Agent coding sessions — silent until a known failure pattern fires, then a short nudge or a completion refusal.** No LLM calls inside the guard; zero bytes injected on clean turns.

Ported from [PathGuided/pi-modulator](https://github.com/PathGuided/pi-modulator) (`@pathguided/pi-modulator`, Pi v1.9+) onto Hermes hooks. Fork base `cef43d9`, realigned daily (see [CHANGELOG](CHANGELOG.md)).

```sh
git clone https://github.com/RyanC92/hermes-modulator
cp -a hermes-modulator/hermes/plugins/modulator-guard ~/.hermes/plugins/
hermes plugins enable hermes-modulator
python3 ~/.hermes/plugins/modulator-guard/tests/test_guard.py   # 48/48
```

Then start a fresh Hermes session. On a medium/hard spec the first production edit is blocked until a requirements-to-test matrix is filed; shell writes to source files are blocked (use native edit tools); completion refuses while tests are regressed or certification doesn't match an observed passing run.

## What it catches

| Failure pattern | Response |
|---|---|
| Patching source via `cat >` / `sed -i` / heredoc | **Blocked** (`pre_tool_call`) — marker `modulator-guard:allow-shell-patch` exempts deliberate writes |
| Editing a medium/hard spec with no test matrix | **Blocked** until `modulator_guard_matrix` filed |
| `rm -rf /`, `find /`, `$HOME` recursion, system-dir redirects | **Blocked** |
| Test passed, then failed twice; finish attempted | **Refused** — holds until the same check passes again (names `regressed_check` + cases) |
| `npm test \| tail` / `npm test & wait` as "proof" | **Rejected** — masked runs don't satisfy obligations; `pipefail` pipelines do |
| Certifying a test that never ran (or failed) | **Refused** — cross-checked against observed in-session runs |
| Truncated write, missed edit anchor ×2, 4+ serial reads, same failure ×3 | Nudge with the exact gap to fix |
| Frontier models on workhorse rules | Skipped — but GPT-5 mini/nano and GPT-6 Luna still get guarded |

Full primitive table, honest limits, and A/B harness below. Upstream Pi runtime docs follow under [Upstream](#upstream-pathguidedpi-modulator).

## Layout

- `hermes/plugins/modulator-guard/` — enforcement plugin (`plugin.yaml` + `__init__.py`, 7 tools, 4 hooks) + `modulator_v2/` rule engine and bundled packs (universal + stack: TS, Go, Elixir, Rust, Python, git, prisma).
- `hermes/skills/modulator-spec|build|review/` — upstream skills hand-ported to Hermes tools (`read_file`/`search_files`/`patch`/`write_file`/`terminal`).
- `hermes/profiles/validate_profiles.py` — fail-closed validator for `profiles/*.profile.json` (schema + SHA-256 pins); the two DeepSeek profiles' 18 rules are encoded as dose caps in the plugin.
- `hermes/scripts/ab_hermes.py` — A/B harness: `vanilla` / `shadow` / `profiled` arms via `hermes chat`, graded by each task's `check` command.

Upstream Pi runtime (`extensions/`, `src/*.mjs`, demo, HTML report) is kept intact for diffability; Pi-only surfaces and why they're unported are recorded in [CHANGELOG](CHANGELOG.md).

## Why this exists

Coding models fail in different ways. Claude Opus usually writes boundary tests and recovers from failed edits on its own. DeepSeek V4.1 Flash can write the same code, yet often patches files through shell scripts, reads one file per turn, or stops before testing error paths. Upstream pi-modulator answers this with model-matched JSON profiles bound to engine primitives: silent until a known failure pattern fires, then a short nudge or a completion refusal.

Hermes has no Pi API to load that engine into, so this port rebuilds the same primitives on Hermes hooks. The behavior is intentionally boring and deterministic: no LLM calls inside the guard, zero bytes injected on clean turns (except the optional turn-0 contract hint), and every block/nudge/refusal carries the exact gap to fix.

## Install (Hermes)

Requires Hermes Agent with plugin support.

```sh
git clone https://github.com/RyanC92/hermes-modulator
cp -a hermes-modulator/hermes/plugins/modulator-guard ~/.hermes/plugins/
hermes plugins enable hermes-modulator
```

Skills (optional but recommended; the build gate arms on spec reads):

```sh
mkdir -p ~/.hermes/skills/software-development
cp -a hermes-modulator/hermes/skills/modulator-spec ~/.hermes/skills/software-development/
cp -a hermes-modulator/hermes/skills/modulator-build ~/.hermes/skills/software-development/
cp -a hermes-modulator/hermes/skills/modulator-review ~/.hermes/skills/software-development/
```

Verify:

```sh
hermes plugins doctor ~/.hermes/plugins/modulator-guard
python3 ~/.hermes/plugins/modulator-guard/tests/test_guard.py   # 48/48
python3 hermes/profiles/validate_profiles.py                     # profile pins
```

Then start a fresh Hermes session. On a medium/hard spec (5+ `REQ-*` + Acceptance & Verification, 4000+ chars), the first production edit is blocked until `modulator_guard_matrix` is filed. Shell writes to source files (`cat >`, `sed -i`, `perl -pi`, inline writers) are blocked — use `patch`/`write_file`. Deliberate bypasses: marker `modulator-guard:allow-shell-patch` in a terminal command, tool `modulator_guard_bypass` (this session), or env `MODULATOR_GUARD_OFF=1` (global). Shadow mode: `MODULATOR_GUARD_SHADOW=1` (guards log would-have-fired instead of blocking/nudging).

## What the guard does

| Upstream primitive / rule | Hermes hook | Behavior |
|---|---|---|
| `shell_patch_guard` (`stop_shell_patching`) | `pre_tool_call` block | Blocks `terminal`/`execute_code` writes to source files; marker exempts deliberate writes. |
| broad traversal safety (habit-guards) | `pre_tool_call` block | Refuses `rm -rf /`, `find /`, `$HOME` recursion, system-dir redirects. |
| `junior_protocol_gate` pre-edit matrix | `pre_tool_call` block | First production edit on a medium/hard spec blocked until `modulator_guard_matrix` filed. |
| `junior_protocol_gate` done-done | `modulator_guard_certify` + `modulator_guard_complete_build` | Certify cross-checks `verified` + `last_run_passed` against observed passing runs; complete refuses without matrix/certification/test updates. |
| `partial_write_recovery` | `transform_tool_result` nudge | Brace/paren balance + dangling-EOF + Python `compile()` + strict/jsonc JSON parse check after writes (upstream `73bd359`). |
| `edit_ergonomics` | nudge | After 2 patch failures on one file: re-read, larger unique anchor. |
| `missing_path_inventory` | nudge | Nonexistent path → nearby verified siblings listed. |
| `parallelize_serial_tools` / `serial_lookup_stop` | nudge | 4+ single-file reads → batch in one turn. |
| `green_checkpoint_guard` | observation + nudge + gate | Git HEAD after a passing test run; 2+ failures nudge with diff-since-green; completion refuses while regressed. V2 engine: `tests_regressed_twice` rewritten to upstream semantics (per-case counts since last pass, finish recheck holds until the same check passes again, refusal names `regressed_check` + cases; upstream `57fd6ce`–`cef43d9`). |
| `frontier` model group | v2 `when.model.exclude_group` | Shared frontier group (upstream `54aba88`): workhorse rules skip frontier models but still apply to GPT-5 mini/nano and GPT-6 Luna; unknown groups fail closed in validation and matching. |
| `exit_code_proves` | v2 obligation `expect.command` | Exit 0 proves the named command only when it ends the list unmasked (upstream `200cfd4`): pipes, `||`, backgrounding, early `exit`/`exec` do not count; `set -o pipefail` pipelines do. |
| `pre_commit_hygiene` | nudge after `git commit` + gate | `git diff --check`, touched `.py` syntax, warning-suppression additions, stray `tmp_*` files. |
| `stuck_repair_pivot` | nudge | Same normalized failure signature 3× → pivot to a new hypothesis. |
| `cold_diff_audit` | `modulator_guard_complete_build` gate | 40+ changed lines without an observed `git diff` inspection → refuse. |
| `verification_gate` | `modulator_guard_complete_build` gate | Claimed `tests_run` must have been observed passing in-session. `timeout`/`time`-wrapped runs match bare claims (upstream `2ee0ff4`); `||`/`;`/`|` masking still rejected. |
| `rejected_findings` (builder disputes a review finding) | `modulator_guard_complete_build` arg | Exactly one of `requirement`/`evidence` (`path:line` required); validated + recorded in metrics for user verification (upstream `2fa7b60`). |
| `env_fact_sheet` | `modulator_guard_env_sheet` tool | Host/toolchain/git facts, secret-redacted, ≤480 chars (≤640 review). |
| `turn0_rule` (build contract) | `pre_llm_call` hint | Short contract text on turn 0; hosts without hint surfacing ignore it. |
| `review_inspection_nudges` | nudges | Seam audit after 2 review calls; live-probe nudge after 4 calls with zero execution. |
| `review_verdict_gates` | `modulator_guard_complete_review` | Escalates demoted findings, triages blockers (≤3), traces evidence-only findings to production, witnesses edge cases, requires a live probe for pass verdicts. |
| engine composition (`max_doses`, nudge budget, refusal cap, shadow) | state machine | Per-rule dose caps, ≤2 nudges/turn, ≤1 completion refusal/session, shadow telemetry mode. |

Profiles: upstream ships two DeepSeek V4.1 Flash profiles (`deepseek-official-v2` for `deepseek/deepseek-flash`, `deepseek-isoquant-v2` for `isoquant/deepseek-v4.1-flash`), 18 rules each. The plugin does not load profile JSON at runtime — `_RULE_DOSES` hardcodes the upstream dose table (identical doses in both profiles; only pathways differ). The pathway differences (`stop_shell_patching` native-contract vs nudge; `stop_serial_lookups` prefill vs nudge) collapse in Hermes: blocking is `pre_tool_call`, nudging is `transform_tool_result`, prefill has no equivalent (batching nudge instead).

A/B evaluation (Hermes):

```sh
python3 hermes/scripts/ab_hermes.py run --tasks tasks.json --model deepseek/deepseek-flash
python3 hermes/scripts/ab_hermes.py summary ./ab-out
```

Each task is `{"id", "repo", "prompt", "check"|"expected_contains"}`. The upstream HTML report (`scripts/visualize-ab.mjs`) and proof-bundle packaging are Pi-specific and not ported; the Hermes summary is JSON. Also deliberately unported: `fresh_context_subsession` and engine `beforeSettle` (Hermes subagents have no engine-identical fresh-context contract).

## Honest limits

- **Certify trusts command identity, not test quality.** Cross-checking proves the claimed command ran and passed in-session; it cannot prove the tests are meaningful. Review gates are heuristic checks over your JSON, not a second reviewer.
- **Spec arming is read-based first.** The matrix gate arms when a medium/hard spec is read in-session, plus a cwd/ancestor `spec.md` scan at first hook entry. If the gateway cwd is unrelated to the task workdir, arming may wait for the first spec read.
- **Nudges fire after the fact.** Like upstream, nudges append to tool results; blocks (shell-patch, traversal, pre-edit matrix) are the only pre-emptive gates.
- **No Pi runtime needed.** `src/*.mjs`, `extensions/modulator.ts`, `demo/`, and upstream `scripts/ab.mjs` remain upstream-only (Pi required); kept for diffability and Pi-side evaluation.
- **Refusal cap.** Completion gates refuse at most once per session (`shared_completion_refusals: 1`, upstream parity) — bounded annoyance by design.
- **Gateway reload.** Tool-signature changes need a plugin disable/enable cycle (or `hermes gateway restart` from outside the gateway); hooks reload sooner.

## Upstream alignment

This repo tracks [PathGuided/pi-modulator](https://github.com/PathGuided/pi-modulator) daily: new upstream commits are reviewed for portable primitives (engine guards, profiles, skills, harness ideas), ported into `hermes/`, tested, and committed with the upstream SHA in the message. Pi-only changes (extension API, demo runner, HTML report) are recorded in `CHANGELOG.md` and left unported with the reason noted.

Forked from upstream commit `cef43d9` ("fix(stacks): require passing checks in each edited project (#231)"). The v2 engine/packs are ported into `hermes/plugins/modulator-guard/` (see CHANGELOG `[hermes 0.5.0]`/`[0.6.0]`); Pi-only adapters/harness/eval surfaces remain unported with reasons recorded there.

---

<details>
<summary><strong>Upstream Pi runtime docs (@pathguided/pi-modulator)</strong> — click to expand</summary>

# Upstream: @pathguided/pi-modulator

Model-specific runtime guards and spec, build, and review skills for [Pi](https://www.npmjs.com/package/@earendil-works/pi-coding-agent) (v1.9+).

`@pathguided/pi-modulator` loads a JSON rule profile matched to Pi's active `provider/model`. During normal chat (`ambient` mode), its guards stay out of the prompt unless a tool call hits a known failure pattern such as patching files through `bash`, truncating a write, or missing an edit anchor. For structured feature and audit work, three bundled skills (`/skill:modulator-spec`, `/skill:modulator-build`, `/skill:modulator-review`) add specification writing, pre-edit test planning, and read-only code review.

This repository includes the runtime, the profile JSON schema (`pathguided-modulator-profile/v1`), the three skills, a local A/B runner and offline HTML report generator, and two profiles for DeepSeek V4.1 Flash:

- `deepseek-official-v2` (`deepseek/deepseek-flash`, default) for the official DeepSeek API.
- `deepseek-isoquant-v2` (`isoquant/deepseek-v4.1-flash`) for US-hosted Zero Data Retention (ZDR) inference through Isoquant.

## How It Works

Coding models fail in different ways. Claude Opus usually writes boundary tests and recovers from failed edits on its own. DeepSeek V4.1 Flash can write the code for the same task, yet often patches files through shell scripts, reads one file per turn, or stops before testing error paths. Applying one shared prompt to every model wastes tokens and can interfere with models that do not share those habits.

Instead of prompt prose or custom plugin code per model, each profile is a JSON list of rules bound to built-in engine primitives. Here is one rule from [`profiles/deepseek-official-v2.profile.json`](profiles/deepseek-official-v2.profile.json):

```json
{
  "id": "fix_edit_anchor",
  "primitive": "edit_ergonomics",
  "role": "build",
  "mode": "ambient",
  "priority": 65,
  "when": { "difficulties": ["easy", "medium", "hard"] },
  "pathway": "tool_result_nudge",
  "fallback_pathway": null,
  "max_doses": 3,
  "cooldown_turns": 0,
  "params": {
    "context_lines": 12,
    "normalize_overlapping_edits": true,
    "excerpt_after_consecutive_errors": 2,
    "excerpt_radius_lines": 20
  },
  "templates": {
    "nudge": "[edit anchor] Exact text mismatch in {{path}}. Current region:\n{{excerpt}}"
  }
}
```

Until `edit` fails twice in a row on the same file, `fix_edit_anchor` injects nothing and leaves the provider's KV prompt cache intact. Keeping rules in SHA-256-pinned JSON also lets teams adjust or swap profiles when model weights change without editing the extension.

For quick questions or small scripts, these guards rarely fire. They matter most on multi-file changes in large existing codebases where single-pass edits tend to miss caller contracts, catalog invariants, or edge-case refusals. You can inspect a reproducible [PostgreSQL 17 temporal tables run](#postgresql-17-example-system-versioned-temporal-tables) in this repository, or read the 28-scenario multi-model evaluation in the [PathGuided Workhorses report](https://pathguided.com/reports/workhorses).

## Install

Requires Node.js `>= 22.19.0` and Pi `>= 1.9`.

```sh
# From npm
pi install npm:@pathguided/pi-modulator

# Or from GitHub
pi install git:github.com/PathGuided/pi-modulator
```

To try it for one session from a local checkout without installing globally:

```sh
pi -e /path/to/pi-modulator/extensions/modulator.ts
```

## Quick Demo (No API Key)

Run an in-process Pi session against Pi's scripted test provider. It makes no network calls, needs no API key, and leaves `~/.pi` untouched:

```sh
git clone https://github.com/PathGuided/pi-modulator
cd pi-modulator
npm run demo
```

The script replays common failure modes (truncated writes, shell heredoc patching, missing paths, repeated edit mismatches, serial one-file reads, pre-edit test-matrix blocks, and review completion checks) under `deepseek-official-v2` and shadow mode (`MODULATOR_SHADOW=1`). It prints the note appended when each guard fires and confirms that silent turns inject zero bytes.

## Bundled Profiles

Both profiles validate against `pathguided-modulator-profile/v1` and define 18 language-neutral rules (11 build, 7 review):

| Profile ID | Target `provider/model` | Hosting / Data Policy | Notes | SHA-256 |
| --- | --- | --- | --- | --- |
| `deepseek-official-v2` *(default)* | `deepseek/deepseek-flash` | DeepSeek Official API | Uses `native_tool_contract` (`apply_patch`) and `assistant_prefill` pathways alongside tool-result nudges and completion gates. | `e6cfa2b67b4c8e88ee6c5b8d37cdbc97e82631df2e3607909d3fa1fbfd109031` |
| `deepseek-isoquant-v2` | `isoquant/deepseek-v4.1-flash` | US-hosted Zero Data Retention (ZDR) | US inference via Isoquant. Uses tool-result nudges and completion gates while keeping the caller's thinking level. | `4e571cc7f94a982382435bff10a384b428eb13c2983fecda3504d25954125e12` |

Select the Isoquant ZDR profile with `--modulator-profile deepseek-isoquant-v2` at startup or `/modulator load deepseek-isoquant-v2` inside Pi.

## Modes: Ambient Chat and the Skill Loop

### 1. Ambient mode (default)

In a normal Pi session (`--modulator-role ambient`), the extension activates whenever the active `provider/model` matches the loaded profile:

- Enables Pi's `grep`, `find`, and `ls` discovery tools.
- Caps the thinking level at the profile's ceiling (lowering if needed, never raising above your chosen setting).
- Adds a brief Turn-1 host, toolchain, and Git summary (`env_fact_sheet`).
- Watches tool calls and results for overlapping edits, repeated anchor mismatches, truncated file writes, missing paths, shell file-patching, serial single-file reads, pre-commit hygiene issues, and test regressions after a passing run.

### 2. Spec, Build, and Review skills

For multi-file tasks or branch reviews, invoke the bundled skills explicitly (`disable-model-invocation: true`). They run in any Git repository without extra services:

```text
1. /skill:modulator-spec   "Add rate-limit headers to /api/search"
2. /skill:modulator-build  .modulator/specs/add-rate-limit-headers/spec.md
3. /skill:modulator-review .modulator/specs/add-rate-limit-headers/spec.md HEAD~1..HEAD
```

`/skill:modulator-spec <goal> [--out path/to/spec.md]` reads the repository in parallel batches and writes `spec.md` (default `.modulator/specs/<slug>/spec.md`) with the four sections parsed by `src/spec-parser.mjs`: `## Overview & Scope`, `## Shared Contracts`, `## Requirements` (`### REQ-1`, `### REQ-2`, ...), and `## Acceptance & Verification`. It settles routine design choices from existing repository conventions without touching application files.

`/skill:modulator-build [path/to/spec.md]` switches the extension to the `build` role, attaches `spec.md`, and enables `modulator_artifact` and `modulator_complete_build`. On medium and hard specs under `deepseek-official-v2`, it requires a Requirements-to-Test Matrix (`modulator_artifact` with `kind: "matrix"`) before editing production files, then verifies completion through `modulator_complete_build` (at most one refusal per run).

`/skill:modulator-review [path/to/spec.md] [git-range]` switches the extension to the `review` role, attaches `spec.md`, and enables `modulator_artifact` and `modulator_complete_review`. The reviewer reads each changed file in full, checks callers outside the diff, runs read-only verification commands or reproduction probes, and records findings and a `pass` or `needs-fix` verdict through `modulator_complete_review`.

## Commands, Flags, and Environment Variables

### In-session `/modulator` command

| Command | Effect |
| --- | --- |
| `/modulator` or `/modulator status` | Show active role, matched profile and SHA-256, attached spec, turn count, `acted`, and `wouldHaveFired`. |
| `/modulator load <id\|path\|url> [sha256]` | Load, verify, validate, and activate a profile without restarting Pi. |
| `/modulator spec <path>` | Parse and attach a `spec.md` file to the session (omit `<path>` to clear). |
| `/modulator build [specPath]` | Switch to `build` role, optionally attach `specPath`, and enable build completion tools. |
| `/modulator review [specPath]` | Switch to `review` role, optionally attach `specPath`, and enable review completion tools. |
| `/modulator ambient` | Switch to `ambient` role and disable task-contract tools. |
| `/modulator off` | Disable all modulation hooks and tools for the current session. |

### CLI flags and environment variables

| CLI flag | Environment variable | Default | Purpose |
| --- | --- | --- | --- |
| `--modulator-profile <id\|path\|url\|off>` | `PI_MODULATOR_PROFILE` | `deepseek-official-v2` | Profile ID, local JSON path, HTTPS URL, or `off`. |
| `--modulator-sha256 <hex>` | `PI_MODULATOR_SHA256` | *(none)* | Expected SHA-256 hex digest for remote or file profiles. |
| `--modulator-role <ambient\|build\|review\|off>` | `PI_MODULATOR_ROLE` | `ambient` | Initial modulation role. |
| `--modulator-spec <path>` | `PI_MODULATOR_SPEC` | *(none)* | Initial `spec.md` to parse and attach. |
| *(env only)* | `PI_MODULATOR_OFF=1` | `0` | Disable extension hooks completely. |
| *(env only)* | `MODULATOR_SHADOW=1` | `0` | Record `wouldHaveFired` telemetry without injecting notes or blocking calls. |
| *(env only)* | `PI_OFFLINE=1` | `0` | Load remote profiles only from the local verified cache. |

## Loading External Profiles

Load a profile from a local path or HTTPS URL with SHA-256 pinning:

```sh
pi \
  --modulator-profile https://example.com/profiles/deepseek-official-v2.profile.json \
  --modulator-sha256 <64-hex-sha256>
```

Or inside a running Pi session:

```text
/modulator load https://example.com/profiles/my-model.profile.json <64-hex-sha256>
```

### Profile safety model

Profiles are plain JSON validated against [`schema/profile.schema.json`](schema/profile.schema.json) (`additionalProperties: false`). They cannot contain JavaScript, shell commands, imports, or user-supplied regular expressions. Every rule must name one of the built-in primitives in `src/engine.mjs`; unknown keys, primitives, or template placeholders fail validation before the profile loads.

Remote URLs must use `https://` (plain `http://` is allowed only for `localhost`/`127.0.0.1` tests), stay under 1 MiB, and match `--modulator-sha256` before parsing or caching under `<agentDir>/modulator-cache/` (`PI_OFFLINE=1`). At runtime, a profile activates only when Pi's active `provider/model` matches `match.selector` or `match.aliases` (ignoring `:thinking` suffixes), and system prompt rules are inserted via Pi's `systemPromptOptions.sections` so provider KV caches remain valid.

## PostgreSQL 17 Example: System-Versioned Temporal Tables

- Interactive report: [https://pathguided.github.io/pi-modulator/pg17-sysver/](https://pathguided.github.io/pi-modulator/pg17-sysver/)
- Write-up and artifacts: [`examples/pg17-sysver/README.md`](examples/pg17-sysver/README.md) · [`spec.md`](examples/pg17-sysver/spec.md) · [`grader/check.mjs`](examples/pg17-sysver/grader/check.mjs) · [`vanilla.patch`](examples/pg17-sysver/artifacts/vanilla.patch) · [`profiled.patch`](examples/pg17-sysver/artifacts/profiled.patch)
- Full JSONL transcripts: [GitHub Release `proof-pg17-sysver-v1`](https://github.com/PathGuided/pi-modulator/releases/tag/proof-pg17-sysver-v1)

[`examples/pg17-sysver/`](examples/pg17-sysver/README.md) captures an end-to-end A/B run (`n=1`, `deepseek/deepseek-flash`, `--thinking max`) implementing SQL:2011 system-versioned temporal tables in PostgreSQL 17.12 (`REL_17_STABLE`, commit `74523aec0df9fa0bbe53d421fa5d56ea7fda0cf7`, ~1.7M LOC C). Both arms started from the same 15 KB specification ([`spec.md`](examples/pg17-sysver/spec.md)) and were graded by an external 28-check `--enable-cassert` test suite covering two-session `EvalPlanQual` concurrency, TOAST, Row-Level Security, `CREATE VIEW` / `pg_get_viewdef()`, lockstep `ALTER TABLE ... TYPE USING`, `ecpg`, and `psql \d`.

| Arm | 28-Check Grader | Verified Defects (Head-to-Head) | Patch Size | Turns / Single-Call % | Native File Edits | API Cost |
| --- | --- | --- | --- | --- | --- | --- |
| `vanilla` (stock Pi) | 26/28 (FAIL) | 9 (2 grader failures + 7 found in review) | 31 files (`+3,240/-50`) | 367 / 72% | `0` edit, `0` write (`559` `bash`) | $1.82 |
| `profiled` (`deepseek-official-v2`, Build -> Review -> Repair) | 28/28 (PASS) | 0 where Vanilla passes | 35 files (`+4,356/-50`) | 527 / 35% | `95` edit, `3` write | $2.67 (`+$0.85`) |

The two grader failures in `vanilla.patch` are C runtime errors: updating any row larger than 8 KB fails with `ERROR 54000: row is too big` because the companion history table has no TOAST table (`NewRelationCreateToastTable()`), and referencing an outer column in `LATERAL (... FOR SYSTEM_TIME AS OF o.ts)` hits internal planner error `XX000` instead of returning `42P10`. Running one fresh-context review pass ($0.41) against `vanilla.patch` found 7 more defects confirmed with `psql`, including an immutability bypass where an auto-updatable view over the history table lets callers insert, update, and delete archived rows.

`deepseek-official-v2` contains no C or PostgreSQL rules; 12 generic rules fired 34 times during the profiled run. During the profiled run's own review pass, live `psql` probes caught 3 C bugs outside the 28-check grader (view deparsing after table/column renames in `ruleutils.c`, synthetic `SELECT *` breaking column-level `GRANT SELECT(col)` and unrelated `ALTER`/`DROP` in `parse_clause.c`, and nested `FROM ... TO` lexer state in `parser.c` and `ecpg`), which the repair pass fixed. Anyone can apply and grade both patches locally in three commands using [`examples/pg17-sysver/README.md`](examples/pg17-sysver/README.md#reproduce-locally-in-3-commands). For multi-model results across 28 production scenarios, see the [PathGuided Workhorses report](https://pathguided.com/reports/workhorses).

## Running Local A/B Comparisons

Point `npm run ab` at a local Git repository using a `tasks.json` manifest:

```sh
export DEEPSEEK_API_KEY=...
npm run ab -- run \
  --tasks ./tasks.json \
  --model deepseek/deepseek-flash \
  --profile deepseek-official-v2 \
  --arms vanilla,profiled \
  --review-repair \
  --repeats 1 \
  --thinking max \
  --timeout-min 0 \
  --out ./modulator-ab

# Print summary table, generate offline report.html, and package proof-bundle.zip
npm run ab -- summary ./modulator-ab
npm run ab -- visualize ./modulator-ab
npm run ab -- bundle ./modulator-ab --out ./modulator-ab/proof-bundle.zip
```

`visualize` renders a self-contained `report.html` with an arm comparison table, per-requirement check matrix, turn timeline with injected notes, `check.log` output, and unified diffs. `bundle` packs `summary.json`, `report.html`, and each run's `result.json`, `check-report.json`, `check.log`, `candidate.patch`, and `events.jsonl` into a `.zip` archive without working trees or environment secrets. Run `node scripts/ab.mjs --help` for all CLI options.

Keep grading scripts outside the target repository (for example via `$AB_TASK_DIR`) so the agent cannot read or edit its grader. `scripts/ab.mjs` exports each run's working tree with `git archive HEAD` into an isolated temp directory outside `--out` and strips `GH_TOKEN` and `GITHUB_TOKEN`. When benchmarking tasks from public repositories, block outbound internet access for agent subprocesses except for the model API endpoint; otherwise models with open network access may search for or fetch upstream patches with `curl`.

## Development

```sh
npm test      # Unit tests for profile loader, schema validator, spec parser, and engine
npm run demo  # In-process Pi session demo (no API key)
npm run smoke # End-to-end Pi CLI install and extension smoke test in an isolated agent dir
```

## License

GPL-3.0-only. See [LICENSE](LICENSE).

</details>
