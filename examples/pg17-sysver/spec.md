# Native SQL:2011 System-Versioned Temporal Tables in PostgreSQL 17

## 1. Goal

Implement native SQL:2011 System-Versioned Temporal Tables in PostgreSQL 17 (`REL_17_STABLE`) supporting DDL (`CREATE TABLE ... WITH SYSTEM VERSIONING`, `DROP TABLE`, lockstep `ALTER TABLE`), DML (`INSERT`, `UPDATE`, `DELETE`, `ON CONFLICT`, `MERGE`, `COPY FROM`), `FOR SYSTEM_TIME` temporal queries (`AS OF`, `FROM ... TO`, `BETWEEN ... AND`, `ALL`) with Row-Level Security and `CREATE VIEW` / `pg_get_viewdef()` round-tripping, and `psql \d` display.

The implementation must compile cleanly with `--enable-cassert --enable-debug` (including `ecpg` and zero Bison shift/reduce or reduce/reduce conflicts), preserve existing `NodeTag` ABI numbers (`1..474`) without relaxing `gen_node_support.pl`'s stability guard, pass PostgreSQL's full `make check` regression suite without weakening existing assertions, and introduce zero external dependencies.

---

## 2. Catalog & Companion History Architecture

System-versioned tables are backed by a separate linked companion history table in PostgreSQL's catalogs:

- **`pg_class` fixed catalog columns:**
  - `Oid relhistoryid` (default `0`, optional catalog foreign-key reference to `pg_class(oid)`): on a system-versioned main table `M`, holds the OID of its companion history table `H`; `0` on all other relations including `H`.
  - `bool relishistory` (default `false`): `true` on companion history tables `H`, `false` on all other relations.
- **`pg_attribute` period generation markers (`attgenerated`):**
  - `'b'` (`ATTRIBUTE_GENERATED_ROW_START`) for the `GENERATED ALWAYS AS ROW START` column.
  - `'e'` (`ATTRIBUTE_GENERATED_ROW_END`) for the `GENERATED ALWAYS AS ROW END` column.
- **`catversion.h`:** Bump `CATALOG_VERSION_NO` for the catalog schema change.
- **Companion history relation `H` invariants after `CREATE TABLE M (...) WITH SYSTEM VERSIONING`:**
  - `M` has `relkind = 'r'`, `relhistoryid = H.oid`, `relishistory = false`.
  - `H` has `relkind = 'r'`, `relname = 'pg_sysver_' || M.oid`, same `relnamespace`, `relpersistence`, `relowner`, and `reltablespace` as `M`, `relhistoryid = 0`, `relishistory = true`.
  - `H` has a `DEPENDENCY_INTERNAL` dependency in `pg_depend` on `M` (`DROP TABLE H` fails; `DROP TABLE M` atomically drops `M`, `H`, and `H`'s indexes).
  - On `M`, `<start_col>` has `atttypid = TIMESTAMPTZOID`, `attnotnull = true`, `attgenerated = 'b'`, `atthasdef = false`; `<end_col>` has `atttypid = TIMESTAMPTZOID`, `attnotnull = true`, `attgenerated = 'e'`, `atthasdef = false`.
  - On `H`, every user column of `M` is mirrored in identical `attnum` order, name, type, typmod, and collation, with `attgenerated = '\0'`, `atthasdef = false`, `attnotnull = false` (period columns on `H` may remain `NOT NULL` or nullable), and no `PRIMARY KEY`, `UNIQUE`, `FOREIGN KEY`, `CHECK`, `IDENTITY`, stored-generated expressions, or user triggers.
  - An automatic B-tree index is created on `H` over `(<end_col>, <start_col>)` (usable by temporal queries on `H`).
  - Note: Period columns may have any user-chosen column names (not restricted to `sys_start`/`sys_end`) and may appear in any column position/order (including `<end_col>` declared physically before `<start_col>`).

---

## 3. SQL:2011 Syntax & Keyword Compatibility

- **Unreserved keywords:** `PERIOD`, `SYSTEM_TIME`, and `VERSIONING` must be unreserved keywords (usable unquoted as table, column, and alias names). Existing SQL — including `WITH (fillfactor = ...)`, `WITH system AS (...)` CTEs, and `SELECT ... FOR UPDATE` / `FOR SHARE` / `FOR KEY SHARE` / `FOR NO KEY UPDATE` — must continue parsing identically in both the backend and `ecpg` with zero grammar conflicts.
- **`CREATE TABLE` syntax:**
  ```sql
  CREATE [ [ GLOBAL | LOCAL ] { TEMPORARY | TEMP } | UNLOGGED ] TABLE [ IF NOT EXISTS ] <name> (
      ...,
      <start_col> timestamptz GENERATED ALWAYS AS ROW START [ NOT NULL ],
      <end_col>   timestamptz GENERATED ALWAYS AS ROW END [ NOT NULL ],
      ...,
      PERIOD FOR SYSTEM_TIME (<start_col>, <end_col>)
  ) [ WITH ( <storage_parameters> ) | WITHOUT OIDS ] [ WITH SYSTEM VERSIONING ]
    [ ON COMMIT ... ] [ TABLESPACE ... ];
  ```
  Both standalone `WITH SYSTEM VERSIONING` and `WITH (<storage_parameters>) WITH SYSTEM VERSIONING` must be accepted.
- **`FOR SYSTEM_TIME` `FROM`-item syntax (preceding optional `[AS] alias [ (col_aliases) ]`):**
  - `<rel> FOR SYSTEM_TIME AS OF <expr> [ [AS] alias [ (col_aliases) ] ]`
  - `<rel> FOR SYSTEM_TIME FROM <expr1> TO <expr2> [ [AS] alias [ (col_aliases) ] ]`
  - `<rel> FOR SYSTEM_TIME BETWEEN <expr1> AND <expr2> [ [AS] alias [ (col_aliases) ] ]`
  - `<rel> FOR SYSTEM_TIME ALL [ [AS] alias [ (col_aliases) ] ]`

---

## 4. DML Timestamp Stamping, Archiving & Transaction Semantics

- **Timestamp source:** Current transaction start timestamp (`GetCurrentTransactionStartTimestamp()`); open-ended infinity is `'infinity'::timestamptz`.
- **Row stamping:** On every insertion path (`INSERT ... VALUES`, `INSERT ... SELECT`, `DEFAULT VALUES`, `INSERT ... ON CONFLICT DO UPDATE`, `MERGE`, `COPY FROM` with ordinary columns) and every `UPDATE`, stamp `<start_col> = tx_ts` and `<end_col> = 'infinity'` **after** `BEFORE` row triggers and **before** stored-generated column computation, `WITH CHECK OPTION`, and table constraints (`CHECK`/`NOT NULL`/etc.). (Standard PostgreSQL rules prohibiting one generated column from referencing another generated column remain unchanged.)
- **Historical pre-image archiving:** On every committed/successful `UPDATE` and `DELETE` (including `ON CONFLICT DO UPDATE`, `MERGE`, and concurrent `EvalPlanQual` retries under `READ COMMITTED`), archive the **actually superseded** tuple version into `H` exactly once (and never speculatively if a concurrent retry fails qualification or a statement fails/rolls back):
  - **Outcome rules for `(old_sys_start, old_xmin, tx_ts)`:**
    1. `old_sys_start > tx_ts` → raise `ERROR` (`ERRCODE_DATA_EXCEPTION`, `22000`) and abort the statement atomically with zero changes to `M` or `H`.
    2. `old_sys_start == tx_ts` AND the superseded tuple was created/updated by the **same transaction** (including released or nested subtransactions/`SAVEPOINT`s) → collapse in place without inserting an intermediate version into `H`.
    3. `old_sys_start < tx_ts` OR (`old_sys_start == tx_ts` from a **different** committed transaction) → insert the superseded tuple's pre-image into `H` with `<start_col> = old_sys_start` and `<end_col> = tx_ts` (preserving all other live column values, NULLs, and large TOASTed payloads) and maintain `H`'s index(es). (Note: this outcome table is authoritative; equal timestamps from two distinct transactions legitimately archive a zero-width history row.)
- **Atomicity, constraints & `RETURNING`:**
  - Native `PRIMARY KEY`, `UNIQUE`, `FOREIGN KEY`, and `CHECK` constraints apply on `M` (current rows) without being broken by historical rows in `H`.
  - `ROLLBACK`, `ROLLBACK TO SAVEPOINT`, and mid-statement multi-row constraint errors restore both `M` and `H` atomically.
  - `INSERT`/`UPDATE ... RETURNING` returns the newly stamped current row (`<start_col> = tx_ts`, `<end_col> = 'infinity'`); `DELETE ... RETURNING` returns the deleted pre-image row with its original `<start_col>` and `<end_col>`.
  - Direct DML (`INSERT`, `UPDATE`, `DELETE`, `MERGE`, `COPY FROM`) on `H`, explicit non-`DEFAULT` writes to period columns, and `COPY ... (<period_col>)` must be rejected per §7.

---

## 5. `FOR SYSTEM_TIME` Query Semantics, Security (RLS) & Views

- **Exact SQL:2011 boundary predicates (row columns `S = <start_col>`, `E = <end_col>`):**
  - `AS OF t`: `S <= t AND E > t` (`t IS NULL` → 0 rows).
  - `FROM t1 TO t2`: `t1 < t2 AND S < t2 AND E > t1` (`t1 >= t2` or either `NULL` → 0 rows).
  - `BETWEEN t1 AND t2`: `t1 <= t2 AND S <= t2 AND E > t1` (`t1 > t2` or either `NULL` → 0 rows; `t1 = t2` equals `AS OF t1`).
  - `ALL`: unfiltered union of `M` and `H`.
- **Temporal bound expressions:** Coerced to `timestamptz`. Constants, prepared-statement parameters (`$1`), `IMMUTABLE`/`STABLE` expressions (`now()`, `CURRENT_TIMESTAMP`, `statement_timestamp()`), and uncorrelated scalar subqueries (including subqueries referencing views) are supported. Column references (`Var`s), aggregates, window functions, set-returning functions, and `VOLATILE` functions (e.g., `clock_timestamp()`) must be rejected per §7.
- **Query composition & execution:** Must work in temporal self-joins with different bounds, CTEs, aggregates, column-list aliases, repeated prepared-statement executions with varying/NULL parameters (including generic plans), whole-row references (`SELECT m FROM m FOR SYSTEM_TIME ...`), post-`DROP COLUMN` projections, and `EXPLAIN` (with `H`'s `(end_col, start_col)` index eligible for planner use).
- **Authorization & Row-Level Security (RLS):**
  - Querying `M FOR SYSTEM_TIME ...` requires `SELECT` privilege on `M` only (no direct privilege on `H` is required, and direct `SELECT` on `H` remains governed by normal privileges).
  - When `M` has `ENABLE ROW LEVEL SECURITY`, `M`'s `SELECT` RLS policies MUST gate **both** current rows from `M` and historical rows from `H` — evaluated against each version's own column values (never bypassing RLS on history and never authorizing historical rows by current-row ownership), including after ordinary columns have been dropped.
- **Views & `pg_get_viewdef()`:**
  - `CREATE VIEW v AS SELECT ... FROM M FOR SYSTEM_TIME ...` persists cleanly in `pg_rewrite`, survives reconnects, deparses via `pg_get_viewdef()` into valid executable SQL preserving the `FOR SYSTEM_TIME` clause before the alias, and rejects automatic updatability (`INSERT`/`UPDATE`/`DELETE` through `v`).

---

## 6. Lockstep `ALTER TABLE` Evolution, `psql \d` & Regression Integration

- **Lockstep schema evolution on `M` (atomic within one transaction):**
  - `ADD COLUMN` (ordinary column): propagates to `H` with defaults, `NOT NULL`, `CHECK`, `GENERATED`, and `IDENTITY` stripped so pre-existing historical rows read `NULL`, current rows get native main-table semantics, and subsequent updates archive the populated values.
  - `DROP COLUMN` (ordinary column): propagates to `H`; subsequent `SELECT *`, named projections, qualified predicates, self-joins, whole-row `SELECT m`, and post-drop DML via `FOR SYSTEM_TIME` must remain accurately aligned.
  - `ALTER COLUMN ... TYPE` (ordinary column, including non-binary-coercible conversions and `USING` expressions referencing other live columns): atomically converts and rewrites existing historical rows in `H` using each historical row's own values; if conversion fails on historical data (even when all current rows succeed), the entire statement rolls back atomically. Note that a subsequent `UPDATE` later in the same transaction as a heap-rewriting `ALTER` must still archive rows whose `sys_start < tx_ts`.
  - `RENAME COLUMN`, `SET SCHEMA`, and `OWNER TO` propagate to `H`. `RENAME TO` renames `M` only (`H` keeps its OID-based name).
- **`psql \d`:** Display `generated always as row start` for `'b'` columns and `generated always as row end` for `'e'` columns.
- **Regression suite:** Add a committed `sysver` regression test (`src/test/regress/sql/sysver.sql` + `expected/sysver.out`) scheduled in `parallel_schedule` after `generated` (cleaning up its system-versioned test tables on exit), update `expected/oidjoins.out` for `pg_class.relhistoryid`, and ensure full `make check` under `--enable-cassert` passes with zero regressions.
- **Deliberate omissions (not required in v1):** `ALTER TABLE ... ADD/DROP SYSTEM VERSIONING`, partitioned/inherited/typed/foreign system-versioned tables, direct `FOR SYSTEM_TIME` on a `VIEW`, `pg_dump`/`pg_upgrade`, logical replication, custom history table naming, retention/purge DDL, and application-time periods.

---

## 7. Required Error / Refusal SQLSTATE Matrix

Every refusal must abort atomically with zero committed side effects to `M`, `H`, or system catalogs:

| Condition | Required `ERRCODE_*` (SQLSTATE) |
|---|---|
| `WITH SYSTEM VERSIONING` without `PERIOD FOR SYSTEM_TIME` | `ERRCODE_INVALID_TABLE_DEFINITION` (`42P16`) |
| `PERIOD FOR SYSTEM_TIME` or `ROW START`/`ROW END` without matching `WITH SYSTEM VERSIONING` + period | `ERRCODE_INVALID_TABLE_DEFINITION` (`42P16`) |
| Duplicate `ROW START`, duplicate `ROW END`, or duplicate `PERIOD FOR SYSTEM_TIME` | `ERRCODE_INVALID_TABLE_DEFINITION` (`42P16`) |
| `PERIOD FOR SYSTEM_TIME (a, b)` referencing nonexistent column | `ERRCODE_UNDEFINED_COLUMN` (`42703`) |
| `PERIOD FOR SYSTEM_TIME (a, b)` where `a` is not `ROW START` or `b` is not `ROW END` | `ERRCODE_INVALID_TABLE_DEFINITION` (`42P16`) |
| `ROW START` or `ROW END` column type `!= timestamptz` | `ERRCODE_DATATYPE_MISMATCH` (`42804`) |
| `ROW START` or `ROW END` combined with explicit `NULL`, `DEFAULT`, `GENERATED ... STORED`, or `GENERATED ... AS IDENTITY` | `ERRCODE_INVALID_TABLE_DEFINITION` (`42P16`) |
| `WITH SYSTEM VERSIONING` on partitioned (`PARTITION BY`), inherited (`INHERITS`), typed (`OF type`), or foreign table | `ERRCODE_FEATURE_NOT_SUPPORTED` (`0A000`) |
| `CREATE TABLE child (...) INHERITS (sysver_parent)` | `ERRCODE_FEATURE_NOT_SUPPORTED` (`0A000`) |
| Direct `DROP TABLE <H>` | `ERRCODE_DEPENDENT_OBJECTS_STILL_EXIST` (`2BP01`) |
| `TRUNCATE <M>` (explicit or reached via `CASCADE`) | `ERRCODE_FEATURE_NOT_SUPPORTED` (`0A000`) |
| `TRUNCATE <H>` (explicit or reached via `CASCADE`) | `ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE` (`55000`) |
| Explicit non-`DEFAULT` value for period column in `INSERT` or `UPDATE` | `ERRCODE_GENERATED_ALWAYS` (`428C9`) |
| Period column named in `COPY ... (col_list)` | `ERRCODE_INVALID_COLUMN_REFERENCE` (`42P10`) |
| Direct `INSERT`, `UPDATE`, `DELETE`, `MERGE`, or `COPY FROM` on `<H>` | `ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE` (`55000`) |
| `UPDATE`/`DELETE` where `old.<start_col> > GetCurrentTransactionStartTimestamp()` | `ERRCODE_DATA_EXCEPTION` (`22000`) |
| `FOR SYSTEM_TIME` on non-versioned table or directly on `<H>` | `ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE` (`55000`) |
| `FOR SYSTEM_TIME` directly on a `VIEW` | `ERRCODE_FEATURE_NOT_SUPPORTED` (`0A000`) |
| `FOR SYSTEM_TIME` with `FOR UPDATE` / `FOR NO KEY UPDATE` / `FOR SHARE` / `FOR KEY SHARE` | `ERRCODE_FEATURE_NOT_SUPPORTED` (`0A000`) |
| `FOR SYSTEM_TIME` argument containing column `Var`s | `ERRCODE_INVALID_COLUMN_REFERENCE` (`42P10`) |
| `FOR SYSTEM_TIME` argument containing aggregates / window functions / SRFs | `42803` / `42P20` / `0A000` |
| `FOR SYSTEM_TIME` argument containing `VOLATILE` functions | `ERRCODE_INVALID_PARAMETER_VALUE` (`22023`) |
| Direct user `ALTER TABLE <H> ...` | `ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE` (`55000`) |
| `ALTER TABLE <M>` dropping, retyping, or `DROP NOT NULL` on period columns | `ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE` (`55000`) |
| `ALTER TABLE <M> ALTER COLUMN <generated_col> ADD GENERATED ... AS IDENTITY` | `ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE` (`55000`) |
| `ALTER TABLE ... INHERIT` or `ATTACH PARTITION` involving `<M>` or `<H>` | `ERRCODE_FEATURE_NOT_SUPPORTED` (`0A000`) |
