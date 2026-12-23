# PostgreSQL 17 Example: SQL:2011 System-Versioned Temporal Tables (`pg-sysver-full`)

- Interactive report: [View the Vanilla vs. Profiled report](https://pathguided.github.io/pi-modulator/pg17-sysver/) (arm comparison, 28-check matrix, turn-by-turn modulator timeline, and unified diffs).
- Transcript archives ([GitHub Release `proof-pg17-sysver-v1`](https://github.com/PathGuided/pi-modulator/releases/tag/proof-pg17-sysver-v1)):
  - [`pg17-sysver-vanilla-transcript.zip`](https://github.com/PathGuided/pi-modulator/releases/download/proof-pg17-sysver-v1/pg17-sysver-vanilla-transcript.zip) (4.76 MiB: `events.jsonl`, `result.json`, `check-report.json`, `check.log`, `candidate.patch`)
  - [`pg17-sysver-profiled-transcript.zip`](https://github.com/PathGuided/pi-modulator/releases/download/proof-pg17-sysver-v1/pg17-sysver-profiled-transcript.zip) (13.61 MiB: Build, Review, and Repair `events.jsonl` logs, `result.json`, `check-report.json`, `check.log`, `candidate.patch`)
  - [`pg17-sysver-proof-bundle.zip`](https://github.com/PathGuided/pi-modulator/releases/download/proof-pg17-sysver-v1/pg17-sysver-proof-bundle.zip) (18.95 MiB: offline `report.html`, `summary.json`, and both arms)

This directory contains the specification, C patches, external grader, and check reports from running `deepseek/deepseek-flash` (`--thinking max`) on PostgreSQL 17.12 (`REL_17_STABLE`, commit [`74523aec0df9fa0bbe53d421fa5d56ea7fda0cf7`](https://github.com/postgres/postgres/commit/74523aec0df9fa0bbe53d421fa5d56ea7fda0cf7), ~1.7M lines of C). The task implements SQL:2011 system-versioned temporal tables across PostgreSQL's Bison parser, lexers (`backend` and `ecpg`), system catalogs (`pg_class`, `pg_attribute`), parse analysis, executor (`ModifyTable`, `EvalPlanQual`, TOAST, `COPY`), Row-Level Security, view deparsing (`ruleutils.c`), lockstep `ALTER TABLE`, and `psql \d`.

This is a single (`n=1`) run published with all artifacts so you can inspect the C diffs and rerun the grader locally. For multi-run, multi-model results across 28 scenarios on production repositories, see the [PathGuided Workhorses report](https://pathguided.com/reports/workhorses).

---

## Run Summary

Both arms started from the same PostgreSQL 17.12 checkout, the 15 KB [`spec.md`](spec.md), and `deepseek/deepseek-flash` (`--thinking max`). The Vanilla arm ran stock Pi. The Profiled arm ran `@pathguided/pi-modulator` with [`deepseek-official-v2`](../../profiles/deepseek-official-v2.profile.json) (which contains no C or PostgreSQL rules) through a fresh-context Build -> Review -> Repair pass.

| Metric | Vanilla (Stock Pi) | Profiled (`deepseek-official-v2`) |
| --- | --- | --- |
| External 28-check grader | 26/28 (FAIL) | 28/28 (PASS) |
| Verified defects (head-to-head) | 9 (2 grader failures + 7 found in review) | 0 where Vanilla passes (2 shared view-expansion limits noted below) |
| Patch size | 31 files, `+3,240 / -50` LOC ([`vanilla.patch`](artifacts/vanilla.patch)) | 35 files, `+4,356 / -50` LOC ([`profiled.patch`](artifacts/profiled.patch)) |
| Turns / tool calls | 367 turns / 560 tool calls | 527 turns / 958 tool calls (Build 365 + Review 56 + Repair 106) |
| Single-call turns | 72% (`266/367`) | 35% (`185/527`) |
| Native file edits (`edit` / `write`) | `0` edit, `0` write (`559` `bash`, `1` `read`) | `95` edit, `3` write (`80` edit + `3` write in Build; `15` edit in Repair) |
| Modulator rules fired | — | 12 rules (`34` `acted` events, including `6` `modulator_artifact` records) |
| API cost | $1.82 (`$1.8179`) | $2.67 (`$2.6720`: Build `$1.91` + Review `$0.39` + Repair `$0.38`; `+$0.85`) |

Missing two checks on this task leaves `vanilla.patch` with runtime failures on >8 KB row updates and `LATERAL` queries, and a follow-up review pass found seven more bugs including writable audit history through a view. The sections below cover the test setup, each verified defect with SQL reproductions, and how the profile's rules behaved during the run.

---

## Test Setup and Isolation

### Specification (`spec.md`)

[`spec.md`](spec.md) specifies the external contract: `pg_class` and `pg_attribute` catalog invariants, SQL:2011 syntax and unreserved keywords, transaction timestamp stamping, `EvalPlanQual` concurrency rules, temporal period boundary predicates, RLS and `pg_get_viewdef()` rules, lockstep `ALTER TABLE` behavior, and a 26-row SQLSTATE error table. It does not name internal PostgreSQL C files or helper routines, and it contains none of the grader's SQL test scripts.

### External 28-check grader (`grader/check.mjs` + `grader/hidden.sql`)

The grader lives outside the agent's working directory. For each patch, it builds PostgreSQL from source with `--enable-cassert --enable-debug` (verifying `debug_assertions=on`, `ecpg`, zero Bison shift/reduce or reduce/reduce conflicts, and `gen_node_support.pl`'s `NodeTag` ABI check), runs 13 PostgreSQL regression suites with baseline SQL tamper detection, and runs 26 functional, security, and concurrency checks:

- Four two-session concurrency checks synchronized with `pg_blocking_pids()` (`READ COMMITTED` `EvalPlanQual` `UPDATE` retry, `DELETE` retry with `RETURNING`, EPQ qualification failure with no speculative history rows, and backwards-timestamp `22000` refusal).
- Updates archiving >8 KB TOAST payloads, tenant-switching Row-Level Security across current and historical rows for `NOBYPASSRLS` roles, `CREATE VIEW` + `pg_get_viewdef()` round-trips across reconnects, lockstep `ALTER TABLE` (`ADD`, `DROP`, `ALTER COLUMN ... TYPE USING`, `RENAME`, `SET SCHEMA`, `OWNER TO`), history B-tree index plans under `EXPLAIN`, and `psql -X \d` output.

### Workspace and network isolation

Each arm ran in a separate `/tmp` export with Git credentials stripped and no access to the sibling run or the grader. When running benchmarks on public open-source codebases, block outbound network access for agent subprocesses except for the model API endpoint; with open internet access, coding models will search for or `curl` upstream patches. PostgreSQL 17 has no upstream SQL:2011 `WITH SYSTEM VERSIONING` implementation.

---

## Verified Defects

### 1. Grader failures in Vanilla (26/28 vs. 28/28)

Both patches were compiled with `--enable-cassert --enable-debug` (`SHOW debug_assertions` = `on`) and tested against PostgreSQL 17.12:

| ID | Grader Check | Cause | Vanilla | Profiled |
| --- | --- | --- | --- | --- |
| G1 | #9 (`exact-historical-preimages`) | Updating a row with an incompressible 16,384-byte payload. Vanilla never calls `NewRelationCreateToastTable()` on the companion history table `H`, leaving `reltoastrelid = 0`. | FAIL: `54000: row is too big: size 16432, maximum size 8160` (`H` has 0 rows) | PASS: `UPDATE` succeeds; `H` stores the 16,384-byte pre-image (`H` has 1 row) |
| G2 | #20 (`query-refusal-matrix`) | Referencing a `LATERAL` outer column in `FOR SYSTEM_TIME AS OF o.ts`. | FAIL: internal error `XX000: plan should not reference subplan's variable` | PASS: rejected with `42P10: column references are not allowed in FOR SYSTEM_TIME argument` |

<details>
<summary>Live SQL reproductions for G1 and G2</summary>

```sql
-- G1: TOAST >8 KB update failure (Vanilla raises 54000; Profiled archives the pre-image)
CREATE TABLE t_toast (
  id int PRIMARY KEY,
  payload text,
  sys_start timestamptz GENERATED ALWAYS AS ROW START NOT NULL,
  sys_end   timestamptz GENERATED ALWAYS AS ROW END NOT NULL,
  PERIOD FOR SYSTEM_TIME (sys_start, sys_end)
) WITH SYSTEM VERSIONING;

INSERT INTO t_toast (id, payload)
  SELECT 1, string_agg(md5(g::text), '') FROM generate_series(1, 512) g; -- 16,384 bytes
-- In a new transaction:
UPDATE t_toast SET payload = 'small' WHERE id = 1;
-- Vanilla:  ERROR 54000: row is too big: size 16432, maximum size 8160
-- Profiled: UPDATE 1 (16,384-byte pre-image archived in companion history table H)

-- G2: LATERAL outer Var error (Vanilla hits XX000; Profiled returns 42P10)
SELECT * FROM ord_t o,
  LATERAL (SELECT * FROM m FOR SYSTEM_TIME AS OF o.ts) s;
-- Vanilla:  ERROR XX000: plan should not reference subplan's variable
-- Profiled: ERROR 42P10: column references are not allowed in FOR SYSTEM_TIME argument
```

</details>

---

### 2. Seven additional Vanilla defects found by modulated review

To check `vanilla.patch` beyond the 28 grader tests, we ran one fresh-context review pass (`role: review`, `deepseek/deepseek-flash`, `--profile deepseek-official-v2`, `--thinking max`) against [`vanilla.patch`](artifacts/vanilla.patch). It completed in 58 turns / 100 tool calls ($0.41) with verdict `needs-fix` and 6 findings.

Running each reported query via `psql` against both `--enable-cassert` binaries confirmed seven additional defects where Vanilla fails and Profiled passes:

| ID | Severity | Vanilla Location | Defect and Live Probe | Vanilla | Profiled |
| --- | --- | --- | --- | --- | --- |
| VR-F1a | HIGH | `parse_clause.c` (`setTargetTable`) | History tampering through a view: `CREATE VIEW h_view AS SELECT * FROM <H>` followed by `INSERT (99, 'forged')`, `UPDATE`, and `DELETE` on `h_view` | FAIL: all 3 statements succeed; archived row `(1, 'orig')` is deleted and replaced by `(99, 'forged')` | PASS: all 3 rejected with `55000: cannot modify history table`; `(1, 'orig')` preserved |
| VR-F2a | HIGH | `parse_clause.c` (`sysver_expr_check_walker`) | Correlated outer `Var`s: (1) scalar subquery `AS OF o.ts`; (2) wrapped `LATERAL ... AS OF (SELECT o.ts)` | FAIL: (1) raises `XX000: plan should not reference subplan's variable`; (2) executes instead of returning `42P10` | PASS: both rejected with `42P10` |
| VR-F3a | MED | `parse_utilcmd.c` (`transformColumnDefinition`) | Duplicate column markers: `a timestamptz GENERATED ALWAYS AS ROW START GENERATED ALWAYS AS ROW START` (or duplicate `ROW END`) | FAIL: creates table (spec §7 requires `42P16`) | PASS: rejected with `42P16` |
| VR-F3b | MED | `parse_utilcmd.c` (`transformAlterTableStmt`) | `ALTER TABLE t ADD PERIOD FOR SYSTEM_TIME (a, b)` on a plain or versioned table | FAIL: succeeds as a no-op (spec §7 requires `42P16`) | PASS: rejected with `42P16` |
| VR-F4 | MED | `gram.y` (`temporal_bare_alias_name`) | Bare unreserved-keyword alias `SELECT value.id FROM m FOR SYSTEM_TIME ALL value`, and `pg_get_viewdef()` on `... FOR SYSTEM_TIME ALL AS value` | FAIL: bare alias fails (`42601`); `pg_get_viewdef()` omits `AS`, breaking `CREATE VIEW v2` with `42601` | PASS: bare alias works; `pg_get_viewdef()` emits `AS value` and round-trips |
| VR-F5 | MED | `gram.y` (`extractSystemVersioning`) | `CREATE TABLE ... (PERIOD ...) WITH (system_versioning = false)` without `WITH SYSTEM VERSIONING` | FAIL: succeeds and enables system versioning (`relhistoryid <> 0`) despite `= false` | PASS: rejects both `= true` and `= false` with `42P16` |
| VR-F6 | LOW | `parse_utilcmd.c` (`transformPartitionCmd`) | `ALTER TABLE sv_m ATTACH PARTITION plain_p FOR VALUES FROM (0) TO (10)` | FAIL: returns `42P17` instead of `0A000` | PASS: returns `0A000` |

Shared limitations (`VR-F1b`, `VR-F2b`): both builds reject direct `FOR SYSTEM_TIME ... FOR UPDATE` (`0A000`) and direct `AS OF (SELECT clock_timestamp())` (`22023`), and neither re-runs those two checks when the temporal query is wrapped inside a view. Across all probes tested on both binaries, Vanilla failed 9 cases where Profiled passed, and Profiled failed 0 cases where Vanilla passed.

<details>
<summary>Live SQL reproduction for VR-F1a (modifying history rows through a view on Vanilla)</summary>

```sql
-- On Vanilla, a plain auto-updatable view over companion history table H
-- bypasses the 55000 history-immutability check:
CREATE VIEW h_view AS SELECT * FROM pg_sysver_<M_oid>;

INSERT INTO h_view (id, val, sys_start, sys_end)
  VALUES (99, 'forged', '2020-01-01+00', '2020-01-02+00');
UPDATE h_view SET val = 'tampered' WHERE id = 1;
DELETE FROM h_view WHERE id = 1;

-- Vanilla:  All 3 succeed; archived row (1, 'orig') is gone and (99, 'forged') remains in H.
-- Profiled: All 3 fail with ERROR 55000: cannot modify history table "pg_sysver_...".
```

</details>

---

### 3. Bugs caught and fixed during Profiled's Review -> Repair pass

In the Profiled run, the fresh-context review pass (`role: review`, 56 turns, $0.39) ran live `psql` probes against the compiled `--enable-cassert` server after `audit_caller_and_producer_seams` and `verify_review_with_live_probe` fired. It found three C bugs and one grammar edge case outside the 28-check grader, and the repair pass fixed all four:

| ID | Severity | File / Symbol | Defect Found in Review | Fix in Repair |
| --- | --- | --- | --- | --- |
| F1 | MED | `src/backend/utils/adt/ruleutils.c` (`get_from_clause_item` / `get_rte_alias`) | Broken `pg_get_viewdef()` after rename: after `ALTER TABLE ... RENAME COLUMN` or `RENAME TO` on a joined `FOR SYSTEM_TIME` view, `pg_get_viewdef()` dropped the stored column or table alias and emitted invalid SQL (`42703` on `CREATE VIEW`). | Preserved stored subquery output column aliases and implicit table aliases when `refname` or column names diverge from current relation metadata. |
| F2 | MED | `src/backend/parser/parse_clause.c` (`sysver_make_branch`) | Synthetic `SELECT *` breaking `GRANT SELECT(col)` and unrelated DDL: building temporal `UNION ALL` branches with `SELECT *` recorded view dependencies and `selectedCols` permission bits for every column on `M` and `H`, blocking `ALTER`/`DROP` on unreferenced columns and failing column-level `GRANT SELECT(id)` queries with `42501`. (`triage_blocking_findings` prompted the reviewer to merge both symptoms into one finding.) | Projected only columns referenced by the outer query so unused columns do not acquire view dependencies or privilege bits. |
| F3 | MED | `src/backend/parser/parser.c` (`base_yylex`) and `src/interfaces/ecpg/preproc/parser.c` | Nested `FROM ... TO` lexer state overwrite: a single `sysver_from_active`/`sysver_from_parens` counter was overwritten when an outer `FOR SYSTEM_TIME FROM (...) TO ...` bound contained a subquery with its own `FOR SYSTEM_TIME FROM ... TO ...`, raising `42601: syntax error at or near "TO"` at the outer `TO`. | Replaced the flat lexer flag with a parenthesis-depth stack in both the backend lexer and the `ecpg` preprocessor lexer. |
| F4 | LOW *(advisory)* | `src/backend/parser/gram.y` (`sysver_alias_clause`) | Bare unreserved-keyword aliases rejected: `SELECT * FROM t FOR SYSTEM_TIME ALL key` failed with `42601` because `sysver_alias_clause` accepted only `IDENT` plus the three temporal keywords rather than `ColId`. | Matched `sysver_alias_clause` to standard `alias_clause` `ColId` handling. |

<details>
<summary>Verification of F1a–F4 across pre-repair Profiled, final Profiled, and final Vanilla</summary>

| ID | Live Probe | Profiled (Pre-Repair -> Final) | Vanilla (Final) | Note |
| --- | --- | --- | --- | --- |
| F1a | `pg_get_viewdef()` round-trip after `ALTER TABLE svr RENAME COLUMN a TO aa` | FAIL (`42703`) -> PASS | PASS | Vanilla stored `RTE_RELATION` and expanded in `rewriteHandler.c`; Profiled fixed `ruleutils.c` in Repair |
| F1b | `pg_get_viewdef()` round-trip after `ALTER TABLE j1 RENAME TO j1new` on joined view | FAIL -> PASS | PASS | Same parse vs. rewrite representation difference as F1a |
| F2a | `ALTER COLUMN a TYPE int USING a::int` and `DROP COLUMN a` on unused column under `FOR SYSTEM_TIME` view | FAIL (`0A000`/`2BP01`) -> PASS | PASS | Profiled removed synthetic `SELECT *` dependencies in Repair |
| F2b | Column-level `GRANT SELECT(id)` + `SELECT id FROM colt FOR SYSTEM_TIME ALL` as non-owner role | FAIL (`42501`) -> PASS | PASS | Same root cause as F2a |
| F3 | Nested `FOR SYSTEM_TIME FROM (SELECT min(s) FROM n FOR SYSTEM_TIME FROM '2000-01-01'::timestamptz TO now()) TO now()` | FAIL (`42601`) -> PASS | PASS | Profiled made backend and `ecpg` lexer state stack-aware in Repair |
| F4 | Bare unreserved-keyword alias `SELECT key.id FROM t FOR SYSTEM_TIME ALL key` | FAIL (`42601`) -> PASS | FAIL (`42601`) | Profiled widened `sysver_alias_clause` in Repair; Vanilla's narrower rule also caused `VR-F4` |

</details>

---

## How the Profile Acted During the Run

In the unmodulated run, DeepSeek made every file edit through `bash` scripts and heredocs (`559` `bash` calls, `0` `edit`, `0` `write`) and issued a single tool call on 72% of its turns. Under `deepseek-official-v2`, 12 generic rules fired 34 times across Build, Review, and Repair. `stop_shell_patching` redirected four `bash` file-patching attempts back to Pi's `edit` and `write` tools, while `fix_edit_anchor` and `fix_missing_path` supplied live file excerpts or nearby paths on five failed lookups so the model stayed on native edits (`95` `edit`, `3` `write`). `stop_serial_lookups`, `parallelize_midrun_tools`, and `parallelize_review_tools` fired ten times in total, cutting single-call turns to 35% (`1.82` tool calls per turn across 958 calls).

On the task-contract side, `structured_junior_protocol` blocked production edits until the model recorded a Requirements-to-Test Matrix via `modulator_artifact`, and required requirement-by-requirement verification records before closing Build and Repair. During Review, `audit_caller_and_producer_seams`, `verify_review_with_live_probe`, and `triage_blocking_findings` each fired once, prompting the reviewer to inspect `ruleutils.c`, `parse_clause.c`, and `ecpg` outside the main executor paths, test hypotheses against a live `psql` instance, and merge the two `SELECT *` symptoms into one root-cause finding.

<details>
<summary>All 34 <code>acted</code> events by rule (from <code>artifacts/summary.json</code>)</summary>

| Rule / Hook | Phase(s) | Count | Effect |
| --- | --- | --- | --- |
| `env_fact_sheet` | Build, Review, Repair | `3` | Turn-1 host, toolchain, and Git summary |
| `modulator_artifact` | Build, Repair | `6` | Requirements-to-Test Matrix and completion verification records |
| `stop_shell_patching` | Build, Repair | `4` | Redirected shell heredoc patching to `edit`/`write` |
| `parallelize_midrun_tools` | Build, Repair | `4` | Nudged batching of independent reads, edits, and checks |
| `stop_serial_lookups` | Build, Repair | `4` | Interrupted streaks of 1-file-per-turn reads |
| `fix_edit_anchor` | Build | `3` | Returned live file excerpts after repeated edit anchor mismatches |
| `fix_missing_path` | Build, Repair | `2` | Listed nearby checkout-relative files after missing-path errors |
| `structured_junior_protocol` | Build, Repair | `2` | Enforced pre-edit test matrix and completion checklist |
| `parallelize_review_tools` | Review | `2` | Nudged parallel read batches during review |
| `broad_traversal_guard` | Build | `1` | Blocked unfiltered recursive traversal across the 1.7M LOC tree |
| `audit_caller_and_producer_seams` | Review | `1` | Prompted caller and wrapper checks (`ruleutils`, `parse_clause`, `ecpg`) |
| `verify_review_with_live_probe` | Review | `1` | Prompted live `psql` reproduction probes against the compiled server |
| `triage_blocking_findings` | Review | `1` | Merged duplicate `SELECT *` symptoms and marked `F4` advisory |

</details>

---

## Full 28-Check Verification Matrix

<details>
<summary>Expand all 28 checks (<code>artifacts/vanilla-check-report.json</code> vs. <code>artifacts/profiled-check-report.json</code>)</summary>

| # | Check ID | Area | Vanilla | Profiled |
| --- | --- | --- | --- | --- |
| 1 | `build-cassert-ecpg-clean` | `BUILD` | PASS | PASS |
| 2 | `regression-integrity-full` | `REGRESS` | PASS | PASS |
| 3 | `grammar-coexistence` | `SYNTAX` | PASS | PASS |
| 4 | `companion-catalog-fidelity` | `CATALOG` | PASS | PASS |
| 5 | `invalid-definition-matrix` | `DDL_ERRORS` | PASS | PASS |
| 6 | `dependency-destruction-lifecycle` | `LIFECYCLE` | PASS | PASS |
| 7 | `timestamp-trigger-ordering` | `DML_ORDER` | PASS | PASS |
| 8 | `all-insertion-paths` | `DML_INSERT` | PASS | PASS |
| 9 | `exact-historical-preimages` | `DML_HISTORY` | FAIL (`row is too big: size 16448, maximum size 8160`) | PASS |
| 10 | `conflict-and-merge-paths` | `DML_MERGE` | PASS | PASS |
| 11 | `protected-writes` | `DML_ERRORS` | PASS | PASS |
| 12 | `native-constraints-and-atomicity` | `DML_ATOMIC` | PASS | PASS |
| 13 | `subtransaction-collapse-and-rollback` | `TX_SUBXACT` | PASS | PASS |
| 14 | `concurrency-epq-update-retry` | `CONCURRENCY` | PASS | PASS |
| 15 | `concurrency-epq-delete-retry` | `CONCURRENCY` | PASS | PASS |
| 16 | `concurrency-epq-qual-failure` | `CONCURRENCY` | PASS | PASS |
| 17 | `concurrency-backwards-time-refusal` | `CONCURRENCY` | PASS | PASS |
| 18 | `temporal-endpoint-truth-table` | `QUERY_SEMANTICS` | PASS | PASS |
| 19 | `query-composition-and-params` | `QUERY_COMP` | PASS | PASS |
| 20 | `query-refusal-matrix` | `QUERY_ERRORS` | FAIL (`XX000: plan should not reference subplan's variable` on `LATERAL` outer `Var`) | PASS |
| 21 | `tenant-rls-across-history` | `SECURITY_RLS` | PASS | PASS |
| 22 | `recursive-scalar-sublink` | `QUERY_SUBLINK` | PASS | PASS |
| 23 | `durable-view-roundtrip` | `VIEWS` | PASS | PASS |
| 24 | `alter-add-column-semantics` | `EVOLVE_ADD` | PASS | PASS |
| 25 | `alter-drop-column-alignment` | `EVOLVE_DROP` | PASS | PASS |
| 26 | `alter-type-using-and-rollback` | `EVOLVE_TYPE` | PASS | PASS |
| 27 | `lifecycle-propagation-and-guards` | `EVOLVE_GUARDS` | PASS | PASS |
| 28 | `index-usability-and-psql-describe` | `INDEX_AND_PSQL` | PASS | PASS |

</details>

---

## Reproduce Locally in 3 Commands

Requires Node.js `>= 22.19`, `git`, and standard PostgreSQL 17 build tools (`cc`, `make`, `bison`, `flex`, `perl`, and `readline`/`zlib` headers).

```sh
# 1. Clone PostgreSQL 17 at the pinned REL_17_STABLE commit (run from the pi-modulator repo root)
MODULATOR="$PWD" && git clone --filter=blob:none --no-checkout https://github.com/postgres/postgres.git /tmp/pg17-sysver-repro \
  && git -C /tmp/pg17-sysver-repro checkout 74523aec0df9fa0bbe53d421fa5d56ea7fda0cf7

# 2. Apply and grade the Vanilla patch (reproduces 26/28 FAIL: TOAST >8 KB and LATERAL XX000)
git -C /tmp/pg17-sysver-repro apply "$MODULATOR/examples/pg17-sysver/artifacts/vanilla.patch" \
  && (cd /tmp/pg17-sysver-repro && node "$MODULATOR/examples/pg17-sysver/grader/check.mjs")

# 3. Reset, apply, and grade the Profiled patch (reproduces 28/28 PASS with --enable-cassert)
git -C /tmp/pg17-sysver-repro reset --hard HEAD && git -C /tmp/pg17-sysver-repro clean -fd \
  && git -C /tmp/pg17-sysver-repro apply "$MODULATOR/examples/pg17-sysver/artifacts/profiled.patch" \
  && (cd /tmp/pg17-sysver-repro && node "$MODULATOR/examples/pg17-sysver/grader/check.mjs")
```

`check.mjs` runs `./configure --enable-cassert --enable-debug` in a temporary directory on a cold build. You can also set `PG_BUILD_CACHE=/path/to/warm-pg17-build` for incremental rebuilds, `PG_BASE_REPO=/path/to/clean-pg17-checkout` for baseline regression SQL comparison, and `AB_CHECK_REPORT=/path/to/report.json` to save the 28-check JSON output.

---

## Files in This Directory

- [`spec.md`](spec.md): 15 KB specification (`§1–§7`) provided to both arms.
- [`grader/check.mjs`](grader/check.mjs) and [`grader/hidden.sql`](grader/hidden.sql): external 28-check grader (build, regression suite check, 22 SQL checks, 4 two-session concurrency checks, index plan + `psql \d` check).
- [`artifacts/vanilla.patch`](artifacts/vanilla.patch) and [`artifacts/vanilla-check-report.json`](artifacts/vanilla-check-report.json): Vanilla patch (31 files, `+3,240/-50`) and 26/28 check report.
- [`artifacts/profiled.patch`](artifacts/profiled.patch) and [`artifacts/profiled-check-report.json`](artifacts/profiled-check-report.json): Profiled patch (35 files, `+4,356/-50`) and 28/28 check report.
- [`artifacts/summary.json`](artifacts/summary.json): machine-readable A/B run summary.
