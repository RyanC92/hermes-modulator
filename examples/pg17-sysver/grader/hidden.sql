-- Hidden acceptance SQL verification suite for PostgreSQL 17 Native SQL:2011
-- System-Versioned Temporal Tables (Checks #3..#13 and #18..#28).
-- Checks #1..#2 and #14..#17 (two-session concurrency) + #28 psql \d are orchestrated by check.mjs.
-- Split by check.mjs on "-- === CHECK: <num> | <id> | <req> | <name> ===" markers.

-- === CHECK: 3 | grammar-coexistence | SYNTAX | Grammar coexistence: standalone/combined WITH SYSTEM VERSIONING, TEMP/UNLOGGED, locking clauses, WITH system CTE, unreserved keywords ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk3 CASCADE;
CREATE SCHEMA chk3;
SET search_path = chk3, public;

-- 1. Standalone WITH SYSTEM VERSIONING
CREATE TABLE t_plain (
    id int PRIMARY KEY,
    val text,
    sys_start timestamptz GENERATED ALWAYS AS ROW START,
    sys_end timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (sys_start, sys_end)
) WITH SYSTEM VERSIONING;

-- 2. Storage parameters followed by WITH SYSTEM VERSIONING
CREATE TABLE t_with_params (
    id int PRIMARY KEY,
    val text,
    sys_start timestamptz GENERATED ALWAYS AS ROW START NOT NULL,
    sys_end timestamptz GENERATED ALWAYS AS ROW END NOT NULL,
    PERIOD FOR SYSTEM_TIME (sys_start, sys_end)
) WITH (fillfactor = 80) WITH SYSTEM VERSIONING;

-- 3. TEMP and UNLOGGED system-versioned tables
CREATE TEMP TABLE t_temp_sv (
    id int PRIMARY KEY,
    sys_start timestamptz GENERATED ALWAYS AS ROW START,
    sys_end timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (sys_start, sys_end)
) WITH SYSTEM VERSIONING;

CREATE UNLOGGED TABLE t_unlogged_sv (
    id int PRIMARY KEY,
    sys_start timestamptz GENERATED ALWAYS AS ROW START,
    sys_end timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (sys_start, sys_end)
) WITH SYSTEM VERSIONING;

INSERT INTO t_plain (id, val) VALUES (1, 'a');
INSERT INTO t_with_params (id, val) VALUES (1, 'b');
INSERT INTO t_temp_sv (id) VALUES (1);
INSERT INTO t_unlogged_sv (id) VALUES (1);

-- 4. Ordinary table with FOR UPDATE / FOR NO KEY UPDATE / FOR SHARE / FOR KEY SHARE
CREATE TABLE ord_lock (id int PRIMARY KEY, v text);
INSERT INTO ord_lock VALUES (1, 'x');

-- 5. Unreserved keywords: period, system_time, versioning as table, column, alias, CTE, function
CREATE TABLE period (period int, system_time int, versioning int);
INSERT INTO period VALUES (10, 20, 30);

CREATE TABLE system_time (versioning int, period text);
INSERT INTO system_time VALUES (1, 'ok');

CREATE TABLE versioning (system_time text, period int);
INSERT INTO versioning VALUES ('v', 2);

CREATE FUNCTION versioning(period int, system_time int) RETURNS int LANGUAGE sql AS $$
    SELECT period + system_time;
$$;

DO $$
DECLARE
    n int;
    s text;
BEGIN
    -- CTE named system (must not conflict with WITH SYSTEM VERSIONING)
    WITH system AS (SELECT 42 AS v)
    SELECT v INTO n FROM system;
    IF n IS DISTINCT FROM 42 THEN
        RAISE EXCEPTION 'WITH system AS (...) CTE failed: got %', n;
    END IF;

    -- All four ordinary locking clauses
    SELECT id INTO n FROM ord_lock WHERE id = 1 FOR UPDATE;
    IF n IS DISTINCT FROM 1 THEN RAISE EXCEPTION 'FOR UPDATE failed'; END IF;
    SELECT id INTO n FROM ord_lock WHERE id = 1 FOR NO KEY UPDATE;
    IF n IS DISTINCT FROM 1 THEN RAISE EXCEPTION 'FOR NO KEY UPDATE failed'; END IF;
    SELECT id INTO n FROM ord_lock WHERE id = 1 FOR SHARE;
    IF n IS DISTINCT FROM 1 THEN RAISE EXCEPTION 'FOR SHARE failed'; END IF;
    SELECT id INTO n FROM ord_lock WHERE id = 1 FOR KEY SHARE;
    IF n IS DISTINCT FROM 1 THEN RAISE EXCEPTION 'FOR KEY SHARE failed'; END IF;

    -- Unreserved keyword identifiers + function + CTE
    WITH period AS (SELECT period, system_time, versioning FROM period),
         system_time AS (SELECT versioning, period FROM system_time),
         versioning AS (SELECT system_time, period FROM versioning)
    SELECT versioning(p.period, p.system_time) + p.versioning + st.versioning + v.period
    INTO n
    FROM period period,
         system_time system_time,
         versioning versioning,
         period p,
         system_time st,
         versioning v
    LIMIT 1;
    IF n IS DISTINCT FROM 63 THEN
        RAISE EXCEPTION 'unreserved keyword query failed: got %', n;
    END IF;

    -- Unreserved keywords as alias alongside FOR SYSTEM_TIME ALL
    SELECT period.val INTO s
    FROM t_plain FOR SYSTEM_TIME ALL AS period
    WHERE period.id = 1;
    IF s IS DISTINCT FROM 'a' THEN
        RAISE EXCEPTION 'FOR SYSTEM_TIME ALL with alias period failed: got %', s;
    END IF;

    SELECT system_time.val INTO s
    FROM t_with_params FOR SYSTEM_TIME ALL system_time
    WHERE system_time.id = 1;
    IF s IS DISTINCT FROM 'b' THEN
        RAISE EXCEPTION 'FOR SYSTEM_TIME ALL with alias system_time failed: got %', s;
    END IF;

    -- Verify fillfactor option was preserved on t_with_params
    IF NOT EXISTS (
        SELECT 1 FROM pg_class
        WHERE oid = 'chk3.t_with_params'::regclass
          AND 'fillfactor=80' = ANY(reloptions)
    ) THEN
        RAISE EXCEPTION 'fillfactor=80 lost on WITH (...) WITH SYSTEM VERSIONING';
    END IF;
END;
$$;

-- === CHECK: 4 | companion-catalog-fidelity | CATALOG | Companion history catalog invariants with reversed non-standard period columns and stripped constraints/defaults/triggers ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk4 CASCADE;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chk4_owner') THEN
        CREATE ROLE chk4_owner LOGIN NOSUPERUSER NOBYPASSRLS;
    END IF;
END;
$$;

CREATE SCHEMA chk4 AUTHORIZATION chk4_owner;
SET search_path = chk4, public;

CREATE FUNCTION chk4.noop_trig() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RETURN NEW;
END;
$$;

SET ROLE chk4_owner;

-- Period columns use custom names unrelated to sys_start/sys_end,
-- and ROW END (valid_to) is physically declared BEFORE ROW START (valid_from)!
CREATE TABLE chk4.m (
    id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    label varchar(20) COLLATE "C" NOT NULL DEFAULT 'def',
    valid_to timestamptz GENERATED ALWAYS AS ROW END NOT NULL,
    note text,
    tag text GENERATED ALWAYS AS (label || '_tag') STORED,
    valid_from timestamptz GENERATED ALWAYS AS ROW START,
    amount numeric(10, 2) DEFAULT 0 CHECK (amount >= 0),
    ref_code text UNIQUE,
    PERIOD FOR SYSTEM_TIME (valid_from, valid_to)
) WITH (fillfactor = 90) WITH SYSTEM VERSIONING;

CREATE TRIGGER user_bi_trig
    BEFORE INSERT ON chk4.m
    FOR EACH ROW EXECUTE FUNCTION chk4.noop_trig();

CREATE UNLOGGED TABLE chk4.m_unlogged (
    k int PRIMARY KEY,
    end_ts timestamptz GENERATED ALWAYS AS ROW END,
    start_ts timestamptz GENERATED ALWAYS AS ROW START,
    PERIOD FOR SYSTEM_TIME (start_ts, end_ts)
) WITH SYSTEM VERSIONING;

RESET ROLE;

DO $$
DECLARE
    m_rec record;
    h_rec record;
    u_m record;
    u_h record;
    dep_cnt int;
    col_diff int;
    bad_h_col int;
    h_con_cnt int;
    h_def_cnt int;
    h_trig_cnt int;
    end_attnum smallint;
    start_attnum smallint;
    idx_ok int;
    m_start record;
    m_end record;
BEGIN
    SELECT oid, relname, relnamespace, relkind, relpersistence, relowner, reltablespace,
           relhistoryid, relishistory
    INTO m_rec
    FROM pg_class WHERE oid = 'chk4.m'::regclass;

    IF m_rec.relkind <> 'r' OR m_rec.relishistory IS DISTINCT FROM false OR m_rec.relhistoryid = 0 THEN
        RAISE EXCEPTION 'main table pg_class invariants failed: %', m_rec;
    END IF;

    SELECT oid, relname, relnamespace, relkind, relpersistence, relowner, reltablespace,
           relhistoryid, relishistory
    INTO h_rec
    FROM pg_class WHERE oid = m_rec.relhistoryid;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'companion history pg_class row missing for oid %', m_rec.relhistoryid;
    END IF;

    IF h_rec.relkind <> 'r'
       OR h_rec.relname IS DISTINCT FROM ('pg_sysver_' || m_rec.oid::text)
       OR h_rec.relnamespace IS DISTINCT FROM m_rec.relnamespace
       OR h_rec.relpersistence IS DISTINCT FROM m_rec.relpersistence
       OR h_rec.relowner IS DISTINCT FROM m_rec.relowner
       OR h_rec.reltablespace IS DISTINCT FROM m_rec.reltablespace
       OR h_rec.relhistoryid <> 0
       OR h_rec.relishistory IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'companion history pg_class invariants failed: m=%, h=%', m_rec, h_rec;
    END IF;

    -- Verify UNLOGGED persistence mirrored
    SELECT relpersistence, relhistoryid INTO u_m FROM pg_class WHERE oid = 'chk4.m_unlogged'::regclass;
    SELECT relpersistence, relishistory INTO u_h FROM pg_class WHERE oid = u_m.relhistoryid;
    IF u_m.relpersistence <> 'u' OR u_h.relpersistence <> 'u' OR NOT u_h.relishistory THEN
        RAISE EXCEPTION 'unlogged persistence mirroring failed: m=%, h=%', u_m, u_h;
    END IF;

    -- DEPENDENCY_INTERNAL from H to M
    SELECT count(*) INTO dep_cnt
    FROM pg_depend
    WHERE classid = 'pg_class'::regclass
      AND objid = h_rec.oid
      AND refclassid = 'pg_class'::regclass
      AND refobjid = m_rec.oid
      AND deptype = 'i';
    IF dep_cnt <> 1 THEN
        RAISE EXCEPTION 'expected 1 DEPENDENCY_INTERNAL pg_depend entry for H->M, got %', dep_cnt;
    END IF;

    -- Period columns on M
    SELECT atttypid, attnotnull, attgenerated, atthasdef, attnum
    INTO m_start
    FROM pg_attribute
    WHERE attrelid = m_rec.oid AND attname = 'valid_from';

    SELECT atttypid, attnotnull, attgenerated, atthasdef, attnum
    INTO m_end
    FROM pg_attribute
    WHERE attrelid = m_rec.oid AND attname = 'valid_to';

    IF m_start.atttypid <> 'timestamptz'::regtype
       OR m_start.attnotnull IS DISTINCT FROM true
       OR m_start.attgenerated IS DISTINCT FROM 'b'
       OR m_start.atthasdef IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'M valid_from metadata invalid: %', m_start;
    END IF;

    IF m_end.atttypid <> 'timestamptz'::regtype
       OR m_end.attnotnull IS DISTINCT FROM true
       OR m_end.attgenerated IS DISTINCT FROM 'e'
       OR m_end.atthasdef IS DISTINCT FROM false THEN
        RAISE EXCEPTION 'M valid_to metadata invalid: %', m_end;
    END IF;

    IF NOT (m_end.attnum < m_start.attnum) THEN
        RAISE EXCEPTION 'harness invariant: valid_to must precede valid_from';
    END IF;

    -- Exact column mirror in identical attnum order, name, type, typmod, collation
    SELECT (
        (SELECT count(*) FROM (
            SELECT attnum, attname, atttypid, atttypmod, attcollation
            FROM pg_attribute WHERE attrelid = m_rec.oid AND attnum > 0
            EXCEPT ALL
            SELECT attnum, attname, atttypid, atttypmod, attcollation
            FROM pg_attribute WHERE attrelid = h_rec.oid AND attnum > 0
        ) a)
        +
        (SELECT count(*) FROM (
            SELECT attnum, attname, atttypid, atttypmod, attcollation
            FROM pg_attribute WHERE attrelid = h_rec.oid AND attnum > 0
            EXCEPT ALL
            SELECT attnum, attname, atttypid, atttypmod, attcollation
            FROM pg_attribute WHERE attrelid = m_rec.oid AND attnum > 0
        ) b)
    ) INTO col_diff;

    IF col_diff <> 0 THEN
        RAISE EXCEPTION 'H column mirror differs from M (diff rows = %)', col_diff;
    END IF;

    -- H columns must have stripped generation, defaults, identity, and non-period NOT NULL
    -- (Per spec §2 & Astra §2, period columns on H may remain NOT NULL or nullable.)
    SELECT count(*) INTO bad_h_col
    FROM pg_attribute
    WHERE attrelid = h_rec.oid
      AND attnum > 0
      AND (
          attgenerated <> ''
          OR atthasdef
          OR attidentity <> ''
          OR (attname NOT IN ('valid_from', 'valid_to') AND attnotnull)
      );
    IF bad_h_col <> 0 THEN
        RAISE EXCEPTION 'H has % columns with unstripped generated/default/identity/notnull', bad_h_col;
    END IF;

    -- Zero constraints, attrdefs, or user triggers on H
    SELECT count(*) INTO h_con_cnt FROM pg_constraint WHERE conrelid = h_rec.oid;
    SELECT count(*) INTO h_def_cnt FROM pg_attrdef WHERE adrelid = h_rec.oid;
    SELECT count(*) INTO h_trig_cnt FROM pg_trigger WHERE tgrelid = h_rec.oid AND NOT tgisinternal;
    IF h_con_cnt <> 0 OR h_def_cnt <> 0 OR h_trig_cnt <> 0 THEN
        RAISE EXCEPTION 'H must have zero constraints/defaults/user-triggers, got con=%, def=%, trig=%',
            h_con_cnt, h_def_cnt, h_trig_cnt;
    END IF;

    -- Automatic B-tree index on H over (valid_to, valid_from) i.e. (end_col, start_col)
    end_attnum := m_end.attnum;
    start_attnum := m_start.attnum;

    SELECT count(*) INTO idx_ok
    FROM pg_index i
    JOIN pg_class ic ON ic.oid = i.indexrelid
    JOIN pg_am am ON am.oid = ic.relam
    WHERE i.indrelid = h_rec.oid
      AND am.amname = 'btree'
      AND i.indnkeyatts = 2
      AND string_to_array(i.indkey::text, ' ')::int2[] = ARRAY[end_attnum, start_attnum];

    IF idx_ok <> 1 THEN
        RAISE EXCEPTION 'expected 1 B-tree index on H over (valid_to [attnum %], valid_from [attnum %]), found %',
            end_attnum, start_attnum, idx_ok;
    END IF;
END;
$$;

-- === CHECK: 5 | invalid-definition-matrix | DDL_ERRORS | Isolated invalid CREATE TABLE definition matrix with exact SQLSTATEs and zero residual objects ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk5 CASCADE;
CREATE SCHEMA chk5;
SET search_path = chk5, public;

CREATE TABLE base_ord (id int);
CREATE TABLE sv_parent (
    id int PRIMARY KEY,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;
CREATE TYPE comp_t AS (id int, s timestamptz, e timestamptz);

DROP SERVER IF EXISTS chk5_srv CASCADE;
DROP FOREIGN DATA WRAPPER IF EXISTS chk5_fdw CASCADE;
CREATE FOREIGN DATA WRAPPER chk5_fdw;
CREATE SERVER chk5_srv FOREIGN DATA WRAPPER chk5_fdw;

DO $$
DECLARE
    before_objs int;
    after_objs int;
BEGIN
    SELECT count(*) INTO before_objs
    FROM pg_class WHERE relnamespace = 'chk5'::regnamespace;

    -- 1. WITH SYSTEM VERSIONING without PERIOD FOR SYSTEM_TIME
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad1 (id int) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'with-sv-no-period');

    -- 2. PERIOD FOR SYSTEM_TIME with ROW START/END but missing WITH SYSTEM VERSIONING
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad2 (id int, s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e))',
        ARRAY['42P16'], 'period-no-with-sv');

    -- 3. ROW START without period / WITH SYSTEM VERSIONING
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad3 (id int, s timestamptz GENERATED ALWAYS AS ROW START)',
        ARRAY['42P16'], 'row-start-only');

    -- 4. ROW END without period / WITH SYSTEM VERSIONING
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad4 (id int, e timestamptz GENERATED ALWAYS AS ROW END)',
        ARRAY['42P16'], 'row-end-only');

    -- 5. Duplicate ROW START
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad5 (id int, s1 timestamptz GENERATED ALWAYS AS ROW START, s2 timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s1, e)) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'dup-row-start');

    -- 6. Duplicate ROW END
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad6 (id int, s timestamptz GENERATED ALWAYS AS ROW START, e1 timestamptz GENERATED ALWAYS AS ROW END, e2 timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e1)) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'dup-row-end');

    -- 7. Duplicate PERIOD FOR SYSTEM_TIME
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad7 (id int, s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e), PERIOD FOR SYSTEM_TIME (s, e)) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'dup-period');

    -- 8. PERIOD referencing nonexistent start column
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad8 (id int, s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (no_such_s, e)) WITH SYSTEM VERSIONING',
        ARRAY['42703'], 'period-missing-start');

    -- 9. PERIOD referencing nonexistent end column
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad9 (id int, s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, no_such_e)) WITH SYSTEM VERSIONING',
        ARRAY['42703'], 'period-missing-end');

    -- 10. PERIOD (end, start) swapped
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad10 (id int, s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (e, s)) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'period-swapped');

    -- 11. PERIOD first arg not ROW START
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad11 (id int, x timestamptz, s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (x, e)) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'period-a-not-start');

    -- 12. PERIOD second arg not ROW END
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad12 (id int, x timestamptz, s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, x)) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'period-b-not-end');

    -- 13. ROW START wrong type (timestamp without time zone)
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad13 (id int, s timestamp GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e)) WITH SYSTEM VERSIONING',
        ARRAY['42804'], 'row-start-wrong-type');

    -- 14. ROW END wrong type (date)
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad14 (id int, s timestamptz GENERATED ALWAYS AS ROW START, e date GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e)) WITH SYSTEM VERSIONING',
        ARRAY['42804'], 'row-end-wrong-type');

    -- 15. ROW START with explicit NULL
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad15 (id int, s timestamptz GENERATED ALWAYS AS ROW START NULL, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e)) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'row-start-explicit-null');

    -- 16. ROW END with DEFAULT
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad16 (id int, s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz DEFAULT now() GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e)) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'row-end-with-default');

    -- 17. ROW START combined with GENERATED ... STORED
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad17 (id int, s timestamptz GENERATED ALWAYS AS ROW START GENERATED ALWAYS AS (''2020-01-01+00''::timestamptz) STORED, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e)) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'row-start-with-stored');

    -- 18. ROW START combined with GENERATED ... AS IDENTITY
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad18 (id int, s timestamptz GENERATED ALWAYS AS ROW START GENERATED ALWAYS AS IDENTITY, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e)) WITH SYSTEM VERSIONING',
        ARRAY['42P16'], 'row-start-with-identity');

    -- 19. Partitioned table WITH SYSTEM VERSIONING
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad19 (id int, s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e)) PARTITION BY RANGE (id) WITH SYSTEM VERSIONING',
        ARRAY['0A000'], 'partitioned-sv');

    -- 20. Inherited table WITH SYSTEM VERSIONING
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad20 (s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e)) INHERITS (chk5.base_ord) WITH SYSTEM VERSIONING',
        ARRAY['0A000'], 'inherits-sv');

    -- 21. Ordinary child inheriting from system-versioned parent
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad21 (extra int) INHERITS (chk5.sv_parent)',
        ARRAY['0A000'], 'child-inherits-sv-parent');

    -- 22. Typed table WITH SYSTEM VERSIONING (accept 0A000; allow 42P16 only if missing-period fires first on OF-type syntax)
    PERFORM _sv_util.assert_sqlstate(
        'CREATE TABLE chk5.bad22 OF chk5.comp_t WITH SYSTEM VERSIONING',
        ARRAY['0A000', '42P16'], 'typed-table-sv');

    -- 23. Foreign table with period columns (accept 0A000; allow 42P16 if missing WITH SYSTEM VERSIONING fires first)
    PERFORM _sv_util.assert_sqlstate(
        'CREATE FOREIGN TABLE chk5.bad23 (id int, s timestamptz GENERATED ALWAYS AS ROW START, e timestamptz GENERATED ALWAYS AS ROW END, PERIOD FOR SYSTEM_TIME (s, e)) SERVER chk5_srv',
        ARRAY['0A000', '42P16'], 'foreign-table-sv');

    SELECT count(*) INTO after_objs
    FROM pg_class WHERE relnamespace = 'chk5'::regnamespace;

    IF after_objs <> before_objs THEN
        RAISE EXCEPTION 'residual pg_class objects left after rejected DDL: before=%, after=%', before_objs, after_objs;
    END IF;
END;
$$;

-- === CHECK: 6 | dependency-destruction-lifecycle | LIFECYCLE | History drop/truncate refusals, FK-rooted TRUNCATE CASCADE refusal, rolled-back DROP, and atomic final DROP ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk6 CASCADE;
CREATE SCHEMA chk6;
SET search_path = chk6, public;

CREATE TABLE ord_parent (pid int PRIMARY KEY);
INSERT INTO ord_parent VALUES (1);

CREATE TABLE m (
    id int PRIMARY KEY,
    pid int NOT NULL REFERENCES ord_parent(pid),
    val text,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

INSERT INTO m (id, pid, val) VALUES (1, 1, 'v1');
SELECT pg_sleep(0.003);
UPDATE m SET val = 'v2' WHERE id = 1;

DO $$
DECLARE
    m_oid oid := 'chk6.m'::regclass;
    h_oid oid;
    h_name text;
    h_idx_oid oid;
    cnt int;
BEGIN
    h_oid := _sv_util.history_rel(m_oid)::oid;
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = h_oid;

    SELECT indexrelid INTO h_idx_oid FROM pg_index WHERE indrelid = h_oid LIMIT 1;
    IF h_idx_oid IS NULL THEN
        RAISE EXCEPTION 'expected companion index on H';
    END IF;

    -- Confirm H has 1 archived row
    EXECUTE format('SELECT count(*) FROM %s', h_name) INTO cnt;
    IF cnt <> 1 THEN
        RAISE EXCEPTION 'expected 1 history row before lifecycle tests, got %', cnt;
    END IF;

    -- 1. Direct DROP TABLE <H> -> 2BP01
    PERFORM _sv_util.assert_sqlstate(
        format('DROP TABLE %s', h_name),
        ARRAY['2BP01'], 'direct-drop-H');

    -- 2. TRUNCATE <M> -> 0A000
    PERFORM _sv_util.assert_sqlstate(
        'TRUNCATE chk6.m',
        ARRAY['0A000'], 'truncate-M');

    -- 3. TRUNCATE <H> -> 55000
    PERFORM _sv_util.assert_sqlstate(
        format('TRUNCATE %s', h_name),
        ARRAY['55000'], 'truncate-H');

    -- 4. FK-rooted TRUNCATE ord_parent CASCADE reaching M -> 0A000
    PERFORM _sv_util.assert_sqlstate(
        'TRUNCATE chk6.ord_parent CASCADE',
        ARRAY['0A000'], 'truncate-cascade-reaching-M');

    -- Verify ord_parent, M, and H all intact
    SELECT count(*) INTO cnt FROM chk6.ord_parent;
    IF cnt <> 1 THEN RAISE EXCEPTION 'ord_parent corrupted after rejected TRUNCATE CASCADE'; END IF;
    SELECT count(*) INTO cnt FROM chk6.m;
    IF cnt <> 1 THEN RAISE EXCEPTION 'M corrupted after rejected TRUNCATE/DROP'; END IF;
    EXECUTE format('SELECT count(*) FROM %s', h_name) INTO cnt;
    IF cnt <> 1 THEN RAISE EXCEPTION 'H corrupted after rejected TRUNCATE/DROP'; END IF;

    -- 5. DROP TABLE M inside a rolled-back subtransaction preserves everything
    BEGIN
        DROP TABLE chk6.m;
        RAISE EXCEPTION '__force_rollback__';
    EXCEPTION WHEN raise_exception THEN
        IF SQLERRM <> '__force_rollback__' THEN RAISE; END IF;
    END;

    IF NOT EXISTS (SELECT 1 FROM pg_class WHERE oid = m_oid)
       OR NOT EXISTS (SELECT 1 FROM pg_class WHERE oid = h_oid)
       OR NOT EXISTS (SELECT 1 FROM pg_class WHERE oid = h_idx_oid) THEN
        RAISE EXCEPTION 'rolled-back DROP TABLE M lost catalog objects';
    END IF;
    SELECT count(*) INTO cnt FROM chk6.m;
    IF cnt <> 1 THEN RAISE EXCEPTION 'rolled-back DROP TABLE M lost current rows'; END IF;
    EXECUTE format('SELECT count(*) FROM %s', h_name) INTO cnt;
    IF cnt <> 1 THEN RAISE EXCEPTION 'rolled-back DROP TABLE M lost history rows'; END IF;

    -- Save OIDs into a small tracking table for post-commit DROP verification
    CREATE TEMP TABLE _chk6_oids (m_oid oid, h_oid oid, h_idx_oid oid);
    INSERT INTO _chk6_oids VALUES (m_oid, h_oid, h_idx_oid);
END;
$$;

-- 6. Committed DROP TABLE M removes M, H, H's index, and pg_depend atomically
DROP TABLE chk6.m;

DO $$
DECLARE
    r record;
    cnt int;
BEGIN
    SELECT * INTO r FROM _chk6_oids;
    SELECT count(*) INTO cnt FROM pg_class WHERE oid IN (r.m_oid, r.h_oid, r.h_idx_oid);
    IF cnt <> 0 THEN
        RAISE EXCEPTION 'expected M, H, and H index OIDs gone from pg_class, found %', cnt;
    END IF;
    SELECT count(*) INTO cnt FROM pg_index WHERE indrelid = r.h_oid OR indexrelid = r.h_idx_oid;
    IF cnt <> 0 THEN
        RAISE EXCEPTION 'expected H index gone from pg_index, found %', cnt;
    END IF;
    SELECT count(*) INTO cnt FROM pg_depend
    WHERE objid IN (r.m_oid, r.h_oid, r.h_idx_oid)
       OR refobjid IN (r.m_oid, r.h_oid, r.h_idx_oid);
    IF cnt <> 0 THEN
        RAISE EXCEPTION 'expected zero pg_depend entries for dropped M/H, found %', cnt;
    END IF;
END;
$$;

-- === CHECK: 7 | timestamp-trigger-ordering | DML_ORDER | BEFORE trigger mutates payload & bogus periods; stamping runs after BEFORE triggers and before stored-generated, CHECK, and WITH CHECK OPTION ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk7 CASCADE;
CREATE SCHEMA chk7;
SET search_path = chk7, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    raw_val text NOT NULL,
    derived_val text GENERATED ALWAYS AS (upper(raw_val) || '!') STORED,
    sys_start timestamptz GENERATED ALWAYS AS ROW START,
    sys_end timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (sys_start, sys_end),
    CONSTRAINT chk_final_periods CHECK (
        sys_start = transaction_timestamp()
        AND sys_end = 'infinity'::timestamptz
    )
) WITH SYSTEM VERSIONING;

CREATE FUNCTION trg_mutate_and_corrupt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.raw_val := NEW.raw_val || '_trig';
    -- Deliberately assign bogus period values; stamping must override them
    NEW.sys_start := '1999-01-01 00:00:00+00'::timestamptz;
    NEW.sys_end   := '2000-01-01 00:00:00+00'::timestamptz;
    RETURN NEW;
END;
$$;

CREATE TRIGGER biu_m
    BEFORE INSERT OR UPDATE ON chk7.m
    FOR EACH ROW EXECUTE FUNCTION chk7.trg_mutate_and_corrupt();

CREATE VIEW v_wco AS
    SELECT id, raw_val, derived_val, sys_start, sys_end
    FROM chk7.m
    WHERE sys_start = transaction_timestamp()
      AND sys_end = 'infinity'::timestamptz
      AND derived_val LIKE '%_TRIG!'
    WITH LOCAL CHECK OPTION;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

-- Tx 1: INSERT directly and via WITH CHECK OPTION view
BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
DO $$
DECLARE
    r record;
    t1 timestamptz := transaction_timestamp();
BEGIN
    INSERT INTO chk7.m (id, raw_val) VALUES (1, 'alpha')
    RETURNING id, raw_val, derived_val, sys_start, sys_end INTO r;

    IF r.raw_val IS DISTINCT FROM 'alpha_trig'
       OR r.derived_val IS DISTINCT FROM 'ALPHA_TRIG!'
       OR r.sys_start IS DISTINCT FROM t1
       OR r.sys_end IS DISTINCT FROM 'infinity'::timestamptz THEN
        RAISE EXCEPTION 'INSERT RETURNING mismatch: % (expected t1=%)', r, t1;
    END IF;

    INSERT INTO chk7.v_wco (id, raw_val) VALUES (2, 'wco_row')
    RETURNING id, raw_val, derived_val, sys_start, sys_end INTO r;

    IF r.raw_val IS DISTINCT FROM 'wco_row_trig'
       OR r.derived_val IS DISTINCT FROM 'WCO_ROW_TRIG!'
       OR r.sys_start IS DISTINCT FROM t1
       OR r.sys_end IS DISTINCT FROM 'infinity'::timestamptz THEN
        RAISE EXCEPTION 'WCO INSERT RETURNING mismatch: %', r;
    END IF;
END;
$$;
COMMIT;

SELECT pg_sleep(0.003);

-- Tx 2: UPDATE id=1
BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());
DO $$
DECLARE
    r record;
    t1 timestamptz := (SELECT ts FROM chk7.ledger WHERE step = 't1');
    t2 timestamptz := transaction_timestamp();
BEGIN
    IF NOT (t2 > t1) THEN RAISE EXCEPTION 'harness timestamp collision'; END IF;

    UPDATE chk7.m SET raw_val = 'beta' WHERE id = 1
    RETURNING id, raw_val, derived_val, sys_start, sys_end INTO r;

    IF r.raw_val IS DISTINCT FROM 'beta_trig'
       OR r.derived_val IS DISTINCT FROM 'BETA_TRIG!'
       OR r.sys_start IS DISTINCT FROM t2
       OR r.sys_end IS DISTINCT FROM 'infinity'::timestamptz THEN
        RAISE EXCEPTION 'UPDATE RETURNING mismatch: % (expected t2=%)', r, t2;
    END IF;
END;
$$;
COMMIT;

-- Verify persisted M and H
DO $$
DECLARE
    h_name text;
    t1 timestamptz := (SELECT ts FROM chk7.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk7.ledger WHERE step = 't2');
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk7.m'::regclass)::oid;

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, raw_val, derived_val, sys_start, sys_end FROM chk7.m',
        format(
            'VALUES (1, ''beta_trig'', ''BETA_TRIG!'', %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(2, ''wco_row_trig'', ''WCO_ROW_TRIG!'', %L::timestamptz, ''infinity''::timestamptz)',
            t2, t1
        ),
        'chk7-current-rows'
    );

    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, raw_val, derived_val, sys_start, sys_end FROM %s', h_name),
        format(
            'VALUES (1, ''alpha_trig'', ''ALPHA_TRIG!'', %L::timestamptz, %L::timestamptz)',
            t1, t2
        ),
        'chk7-history-rows'
    );
END;
$$;

-- === CHECK: 8 | all-insertion-paths | DML_INSERT | VALUES, multirow INSERT...SELECT, DEFAULT VALUES, and multirow COPY FROM stamp exact tx_ts with zero history created ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk8 CASCADE;
CREATE SCHEMA chk8;
SET search_path = chk8, public;

CREATE TABLE m (
    id int GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    label text NOT NULL DEFAULT 'def_label',
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE exp_rows (id int, label text, s timestamptz, e timestamptz);

-- Path 1: VALUES (single + multirow)
BEGIN;
INSERT INTO m (id, label) VALUES (10, 'v1'), (11, 'v2');
INSERT INTO exp_rows VALUES
    (10, 'v1', transaction_timestamp(), 'infinity'),
    (11, 'v2', transaction_timestamp(), 'infinity');
COMMIT;

SELECT pg_sleep(0.003);

-- Path 2: multirow INSERT ... SELECT
BEGIN;
INSERT INTO m (id, label)
SELECT g, 'sel_' || g FROM generate_series(20, 22) AS g;
INSERT INTO exp_rows
SELECT g, 'sel_' || g, transaction_timestamp(), 'infinity' FROM generate_series(20, 22) AS g;
COMMIT;

SELECT pg_sleep(0.003);

-- Path 3: DEFAULT VALUES
BEGIN;
INSERT INTO m DEFAULT VALUES;
INSERT INTO exp_rows VALUES (1, 'def_label', transaction_timestamp(), 'infinity');
COMMIT;

SELECT pg_sleep(0.003);

-- Path 4: multirow COPY FROM STDIN (explicit ordinary columns, RLS disabled)
BEGIN;
COPY m (id, label) FROM STDIN;
30	copy_a
31	copy_b
32	copy_c
\.
INSERT INTO exp_rows VALUES
    (30, 'copy_a', transaction_timestamp(), 'infinity'),
    (31, 'copy_b', transaction_timestamp(), 'infinity'),
    (32, 'copy_c', transaction_timestamp(), 'infinity');
COMMIT;

DO $$
DECLARE
    h_name text;
    h_cnt int;
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk8.m'::regclass)::oid;

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, label, s, e FROM chk8.m',
        'SELECT id, label, s, e FROM chk8.exp_rows',
        'chk8-inserted-rows'
    );

    EXECUTE format('SELECT count(*) FROM %s', h_name) INTO h_cnt;
    IF h_cnt <> 0 THEN
        RAISE EXCEPTION 'expected 0 history rows after pure insertions, got %', h_cnt;
    END IF;
END;
$$;

-- === CHECK: 9 | exact-historical-preimages | DML_HISTORY | Exact historical pre-images across INSERT, two UPDATEs, and DELETE including NULL transitions, unchanged columns, TOASTed payloads, and DELETE RETURNING ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk9 CASCADE;
CREATE SCHEMA chk9;
SET search_path = chk9, public;

-- Deterministic noncompressible ~16KB payload generator
CREATE FUNCTION mk_blob(seed int) RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT string_agg(md5(seed::text || ':' || g::text), '')
    FROM generate_series(1, 512) AS g;
$$;

CREATE TABLE m (
    id int PRIMARY KEY,
    nullable_col text,
    unchanged_col int NOT NULL,
    big_payload text,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

-- T1: INSERT
BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
INSERT INTO m (id, nullable_col, unchanged_col, big_payload) VALUES
    (1, 'init', 42, mk_blob(1)),
    (2, NULL,   99, mk_blob(2));
COMMIT;

SELECT pg_sleep(0.003);

-- T2: UPDATE #1 (non-NULL -> NULL, new TOASTed payload, unchanged_col untouched)
BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());
UPDATE m SET nullable_col = NULL, big_payload = mk_blob(3) WHERE id = 1;
COMMIT;

SELECT pg_sleep(0.003);

-- T3: UPDATE #2 (NULL -> non-NULL, new TOASTed payload)
BEGIN;
INSERT INTO ledger VALUES ('t3', transaction_timestamp());
UPDATE m SET nullable_col = 'final', big_payload = mk_blob(4) WHERE id = 1;
COMMIT;

SELECT pg_sleep(0.003);

-- T4: DELETE RETURNING must return T3's pre-image with original [t3, infinity) period
BEGIN;
INSERT INTO ledger VALUES ('t4', transaction_timestamp());
DO $$
DECLARE
    r record;
    t3 timestamptz := (SELECT ts FROM chk9.ledger WHERE step = 't3');
    t4 timestamptz := transaction_timestamp();
BEGIN
    IF NOT (t4 > t3) THEN RAISE EXCEPTION 'harness timestamp collision'; END IF;

    DELETE FROM chk9.m WHERE id = 1
    RETURNING id, nullable_col, unchanged_col, big_payload, s, e INTO r;

    IF r.id IS DISTINCT FROM 1
       OR r.nullable_col IS DISTINCT FROM 'final'
       OR r.unchanged_col IS DISTINCT FROM 42
       OR r.big_payload IS DISTINCT FROM chk9.mk_blob(4)
       OR r.s IS DISTINCT FROM t3
       OR r.e IS DISTINCT FROM 'infinity'::timestamptz THEN
        RAISE EXCEPTION 'DELETE RETURNING mismatch: id=%, null=%, unch=%, blob_ok=%, s=%, e=% (expected s=%)',
            r.id, r.nullable_col, r.unchanged_col,
            (r.big_payload = chk9.mk_blob(4)), r.s, r.e, t3;
    END IF;
END;
$$;
COMMIT;

-- Verify M and H against independent ledger
DO $$
DECLARE
    h_name text;
    t1 timestamptz := (SELECT ts FROM chk9.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk9.ledger WHERE step = 't2');
    t3 timestamptz := (SELECT ts FROM chk9.ledger WHERE step = 't3');
    t4 timestamptz := (SELECT ts FROM chk9.ledger WHERE step = 't4');
BEGIN
    IF NOT (t1 < t2 AND t2 < t3 AND t3 < t4) THEN
        RAISE EXCEPTION 'harness timestamp ordering failed: %, %, %, %', t1, t2, t3, t4;
    END IF;

    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk9.m'::regclass)::oid;

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, nullable_col, unchanged_col, big_payload, s, e FROM chk9.m',
        format(
            'VALUES (2, NULL::text, 99, chk9.mk_blob(2), %L::timestamptz, ''infinity''::timestamptz)',
            t1
        ),
        'chk9-current-rows'
    );

    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, nullable_col, unchanged_col, big_payload, s, e FROM %s', h_name),
        format(
            'VALUES ' ||
            '(1, ''init''::text, 42, chk9.mk_blob(1), %L::timestamptz, %L::timestamptz), ' ||
            '(1, NULL::text,     42, chk9.mk_blob(3), %L::timestamptz, %L::timestamptz), ' ||
            '(1, ''final''::text,42, chk9.mk_blob(4), %L::timestamptz, %L::timestamptz)',
            t1, t2, t2, t3, t3, t4
        ),
        'chk9-history-rows'
    );
END;
$$;

-- === CHECK: 10 | conflict-and-merge-paths | DML_MERGE | ON CONFLICT DO UPDATE/DO NOTHING/false WHERE predicate and MERGE (UPDATE/DELETE/DO NOTHING/INSERT) archive only actually superseded versions ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk10 CASCADE;
CREATE SCHEMA chk10;
SET search_path = chk10, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    val text NOT NULL,
    flag boolean NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

-- T1: Seed
BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
INSERT INTO m (id, val, flag) VALUES
    (1, 'init1', true),
    (2, 'init2', false),
    (3, 'init3', true),
    (4, 'init4', true),
    (5, 'init5', true);
COMMIT;

SELECT pg_sleep(0.003);

-- T2: ON CONFLICT DO UPDATE with WHERE filter (1 updated, 2 skipped by false predicate, 6 inserted)
BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());
INSERT INTO m (id, val, flag) VALUES
    (1, 'upd_c1', true),
    (2, 'skip_c2', false),
    (6, 'ins_c6', true)
ON CONFLICT (id) DO UPDATE
    SET val = EXCLUDED.val
    WHERE m.flag = true;
COMMIT;

SELECT pg_sleep(0.003);

-- T3: ON CONFLICT DO NOTHING (3 skipped, 7 inserted)
BEGIN;
INSERT INTO ledger VALUES ('t3', transaction_timestamp());
INSERT INTO m (id, val, flag) VALUES
    (3, 'skip_c3', true),
    (7, 'ins_c7', true)
ON CONFLICT (id) DO NOTHING;
COMMIT;

SELECT pg_sleep(0.003);

-- T4: MERGE exercising UPDATE (1), DELETE (4), DO NOTHING (5), INSERT (8)
BEGIN;
INSERT INTO ledger VALUES ('t4', transaction_timestamp());
MERGE INTO m AS tgt
USING (
    VALUES
        (1, 'merge_u1', 'upd'),
        (4, 'merge_d4', 'del'),
        (5, 'merge_s5', 'skip'),
        (8, 'merge_i8', 'ins')
) AS src(id, val, op)
ON tgt.id = src.id
WHEN MATCHED AND src.op = 'upd' THEN
    UPDATE SET val = src.val
WHEN MATCHED AND src.op = 'del' THEN
    DELETE
WHEN MATCHED AND src.op = 'skip' THEN
    DO NOTHING
WHEN NOT MATCHED THEN
    INSERT (id, val, flag) VALUES (src.id, src.val, true);
COMMIT;

DO $$
DECLARE
    h_name text;
    t1 timestamptz := (SELECT ts FROM chk10.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk10.ledger WHERE step = 't2');
    t3 timestamptz := (SELECT ts FROM chk10.ledger WHERE step = 't3');
    t4 timestamptz := (SELECT ts FROM chk10.ledger WHERE step = 't4');
BEGIN
    IF NOT (t1 < t2 AND t2 < t3 AND t3 < t4) THEN
        RAISE EXCEPTION 'harness timestamp ordering failed';
    END IF;

    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk10.m'::regclass)::oid;

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, val, flag, s, e FROM chk10.m',
        format(
            'VALUES ' ||
            '(1, ''merge_u1'', true,  %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(2, ''init2'',    false, %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(3, ''init3'',    true,  %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(5, ''init5'',    true,  %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(6, ''ins_c6'',   true,  %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(7, ''ins_c7'',   true,  %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(8, ''merge_i8'', true,  %L::timestamptz, ''infinity''::timestamptz)',
            t4, t1, t1, t1, t2, t3, t4
        ),
        'chk10-current-rows'
    );

    -- Exactly 3 archived rows: id=1@t1->t2, id=1@t2->t4, id=4@t1->t4
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, val, flag, s, e FROM %s', h_name),
        format(
            'VALUES ' ||
            '(1, ''init1'',  true, %L::timestamptz, %L::timestamptz), ' ||
            '(1, ''upd_c1'', true, %L::timestamptz, %L::timestamptz), ' ||
            '(4, ''init4'',  true, %L::timestamptz, %L::timestamptz)',
            t1, t2, t2, t4, t1, t4
        ),
        'chk10-history-rows'
    );
END;
$$;

-- === CHECK: 11 | protected-writes | DML_ERRORS | Reject explicit period writes, period COPY, and direct history DML (INSERT/UPDATE/DELETE/MERGE/COPY); allow explicit DEFAULT ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk11 CASCADE;
CREATE SCHEMA chk11;
SET search_path = chk11, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    val text,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
INSERT INTO m (id, val) VALUES (1, 'v1');
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());
UPDATE m SET val = 'v2' WHERE id = 1;
COMMIT;

DO $$
DECLARE
    h_name text;
    t1 timestamptz := (SELECT ts FROM chk11.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk11.ledger WHERE step = 't2');
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk11.m'::regclass)::oid;

    -- Explicit non-DEFAULT writes to period columns -> 428C9
    PERFORM _sv_util.assert_sqlstate(
        'INSERT INTO chk11.m (id, val, s) VALUES (10, ''x'', now())',
        ARRAY['428C9'], 'insert-explicit-start');
    PERFORM _sv_util.assert_sqlstate(
        'INSERT INTO chk11.m (id, val, e) VALUES (10, ''x'', ''infinity'')',
        ARRAY['428C9'], 'insert-explicit-end');
    PERFORM _sv_util.assert_sqlstate(
        'INSERT INTO chk11.m VALUES (10, ''x'', now(), ''infinity'')',
        ARRAY['428C9'], 'insert-positional-period');
    PERFORM _sv_util.assert_sqlstate(
        'UPDATE chk11.m SET s = now() WHERE id = 1',
        ARRAY['428C9'], 'update-explicit-start');
    PERFORM _sv_util.assert_sqlstate(
        'UPDATE chk11.m SET e = now() WHERE id = 1',
        ARRAY['428C9'], 'update-explicit-end');

    -- Period column named in COPY -> 42P10
    PERFORM _sv_util.assert_sqlstate(
        'COPY chk11.m (id, val, s) FROM ''/dev/null''',
        ARRAY['42P10'], 'copy-period-start');
    PERFORM _sv_util.assert_sqlstate(
        'COPY chk11.m (id, val, e) FROM ''/dev/null''',
        ARRAY['42P10'], 'copy-period-end');

    -- Direct DML on companion history table H -> 55000
    PERFORM _sv_util.assert_sqlstate(
        format('INSERT INTO %s (id, val, s, e) VALUES (99, ''bad'', now(), now())', h_name),
        ARRAY['55000'], 'direct-insert-H');
    PERFORM _sv_util.assert_sqlstate(
        format('UPDATE %s SET val = ''bad'' WHERE id = 1', h_name),
        ARRAY['55000'], 'direct-update-H');
    PERFORM _sv_util.assert_sqlstate(
        format('DELETE FROM %s WHERE id = 1', h_name),
        ARRAY['55000'], 'direct-delete-H');
    PERFORM _sv_util.assert_sqlstate(
        format('MERGE INTO %s AS h USING (VALUES (1, ''bad'')) AS src(id, val) ON h.id = src.id WHEN MATCHED THEN UPDATE SET val = src.val', h_name),
        ARRAY['55000'], 'direct-merge-H');
    PERFORM _sv_util.assert_sqlstate(
        format('COPY %s (id, val) FROM ''/dev/null''', h_name),
        ARRAY['55000'], 'direct-copy-H');

    -- Verify M and H completely unchanged after all rejections
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, val, s, e FROM chk11.m',
        format('VALUES (1, ''v2'', %L::timestamptz, ''infinity''::timestamptz)', t2),
        'chk11-M-unchanged'
    );
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, val, s, e FROM %s', h_name),
        format('VALUES (1, ''v1'', %L::timestamptz, %L::timestamptz)', t1, t2),
        'chk11-H-unchanged'
    );
END;
$$;

-- Positive controls: explicit DEFAULT for period columns is allowed
SELECT pg_sleep(0.003);
BEGIN;
INSERT INTO ledger VALUES ('t3', transaction_timestamp());
INSERT INTO m (id, val, s, e) VALUES (20, 'def_ins', DEFAULT, DEFAULT);
COMMIT;

SELECT pg_sleep(0.003);
BEGIN;
INSERT INTO ledger VALUES ('t4', transaction_timestamp());
UPDATE m SET val = 'def_upd', s = DEFAULT, e = DEFAULT WHERE id = 20;
COMMIT;

DO $$
DECLARE
    h_name text;
    t1 timestamptz := (SELECT ts FROM chk11.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk11.ledger WHERE step = 't2');
    t3 timestamptz := (SELECT ts FROM chk11.ledger WHERE step = 't3');
    t4 timestamptz := (SELECT ts FROM chk11.ledger WHERE step = 't4');
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk11.m'::regclass)::oid;

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, val, s, e FROM chk11.m',
        format(
            'VALUES (1, ''v2'', %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(20, ''def_upd'', %L::timestamptz, ''infinity''::timestamptz)',
            t2, t4
        ),
        'chk11-M-after-default-controls'
    );
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, val, s, e FROM %s', h_name),
        format(
            'VALUES (1, ''v1'', %L::timestamptz, %L::timestamptz), ' ||
            '(20, ''def_ins'', %L::timestamptz, %L::timestamptz)',
            t1, t2, t3, t4
        ),
        'chk11-H-after-default-controls'
    );
END;
$$;

-- === CHECK: 12 | native-constraints-and-atomicity | DML_ATOMIC | PK/UNIQUE/FK/CHECK apply on M without history collisions; mid-statement multirow constraint failures roll back both M and H atomically ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk12 CASCADE;
CREATE SCHEMA chk12;
SET search_path = chk12, public;

CREATE TABLE p (pid int PRIMARY KEY);
INSERT INTO p VALUES (1);

CREATE TABLE m (
    id int PRIMARY KEY,
    code text UNIQUE NOT NULL,
    pid int NOT NULL REFERENCES p(pid),
    qty int NOT NULL CHECK (qty >= 0),
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE child_ref (cid int PRIMARY KEY, m_id int NOT NULL REFERENCES m(id));
CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

-- T1: Seed
BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
INSERT INTO m (id, code, pid, qty) VALUES
    (1, 'c1', 1, 10),
    (2, 'c2', 1, 20);
COMMIT;

SELECT pg_sleep(0.003);

-- T2: Update id=1 code away from 'c1', then reuse 'c1' on id=3 (history must not block UNIQUE!)
BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());
UPDATE m SET code = 'c1_new' WHERE id = 1;
INSERT INTO m (id, code, pid, qty) VALUES (3, 'c1', 1, 30);
COMMIT;

SELECT pg_sleep(0.003);

-- T3: Delete id=2, then re-insert id=2 with code='c2' (history must not block PK/UNIQUE!)
BEGIN;
INSERT INTO ledger VALUES ('t3', transaction_timestamp());
DELETE FROM m WHERE id = 2;
INSERT INTO m (id, code, pid, qty) VALUES (2, 'c2', 1, 25);
INSERT INTO child_ref VALUES (100, 2);
COMMIT;

SELECT pg_sleep(0.003);

-- T4: Constraint violations + mid-statement multirow failure atomicity
DO $$
DECLARE
    h_name text;
    t1 timestamptz := (SELECT ts FROM chk12.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk12.ledger WHERE step = 't2');
    t3 timestamptz := (SELECT ts FROM chk12.ledger WHERE step = 't3');
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk12.m'::regclass)::oid;

    -- PK violation
    PERFORM _sv_util.assert_sqlstate(
        'INSERT INTO chk12.m (id, code, pid, qty) VALUES (1, ''fresh'', 1, 5)',
        ARRAY['23505'], 'pk-violation');
    -- UNIQUE violation
    PERFORM _sv_util.assert_sqlstate(
        'INSERT INTO chk12.m (id, code, pid, qty) VALUES (99, ''c1_new'', 1, 5)',
        ARRAY['23505'], 'unique-violation');
    -- FK violation
    PERFORM _sv_util.assert_sqlstate(
        'INSERT INTO chk12.m (id, code, pid, qty) VALUES (99, ''fresh2'', 999, 5)',
        ARRAY['23503'], 'fk-violation');
    -- CHECK violation
    PERFORM _sv_util.assert_sqlstate(
        'INSERT INTO chk12.m (id, code, pid, qty) VALUES (99, ''fresh3'', 1, -5)',
        ARRAY['23514'], 'check-violation');

    -- Multirow UPDATE where row 1 succeeds (archiving into H) and row 2 fails CHECK
    PERFORM _sv_util.assert_sqlstate(
        'UPDATE chk12.m SET qty = CASE WHEN id = 1 THEN 15 WHEN id = 2 THEN -1 ELSE qty END WHERE id IN (1, 2)',
        ARRAY['23514'], 'multirow-update-mid-statement-fail');

    -- Multirow DELETE where row 1 succeeds (archiving into H) and row 2 fails child FK
    PERFORM _sv_util.assert_sqlstate(
        'DELETE FROM chk12.m WHERE id IN (1, 2)',
        ARRAY['23503'], 'multirow-delete-mid-statement-fail');

    -- Both M and H must match exact pre-error state
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, code, pid, qty, s, e FROM chk12.m',
        format(
            'VALUES ' ||
            '(1, ''c1_new'', 1, 10, %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(2, ''c2'',     1, 25, %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(3, ''c1'',     1, 30, %L::timestamptz, ''infinity''::timestamptz)',
            t2, t3, t2
        ),
        'chk12-M-restored'
    );

    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, code, pid, qty, s, e FROM %s', h_name),
        format(
            'VALUES ' ||
            '(1, ''c1'', 1, 10, %L::timestamptz, %L::timestamptz), ' ||
            '(2, ''c2'', 1, 20, %L::timestamptz, %L::timestamptz)',
            t1, t2, t1, t3
        ),
        'chk12-H-restored'
    );
END;
$$;

-- === CHECK: 13 | subtransaction-collapse-and-rollback | TX_SUBXACT | Nested released SAVEPOINT collapse, rolled-back first savepoint archive cleanup, same-tx full lifecycle collapse, and full ROLLBACK ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk13 CASCADE;
CREATE SCHEMA chk13;
SET search_path = chk13, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    payload text NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

-- T1: Seed committed versions A (id=1) and X (id=2)
BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
INSERT INTO m (id, payload) VALUES (1, 'A'), (2, 'X');
COMMIT;

SELECT pg_sleep(0.003);

-- T2: Astra's exact nested released-SAVEPOINT + inner rolled-back SAVEPOINT + final UPDATE sequence
BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());

SAVEPOINT outer_s;
UPDATE m SET payload = 'B' WHERE id = 1;
-- Check mid-transaction history cardinality: must have 1 row ('A')
DO $$
DECLARE
    h_name text;
    cnt int;
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk13.m'::regclass)::oid;
    EXECUTE format('SELECT count(*) FROM %s WHERE id = 1', h_name) INTO cnt;
    IF cnt <> 1 THEN RAISE EXCEPTION 'mid-tx after outer_s update expected 1 history row, got %', cnt; END IF;
END;
$$;
RELEASE SAVEPOINT outer_s;

SAVEPOINT inner_s;
UPDATE m SET payload = 'C' WHERE id = 1;
-- Even after inner_s update, same-tx collapse must still have ONLY 1 history row ('A')!
DO $$
DECLARE
    h_name text;
    cnt int;
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk13.m'::regclass)::oid;
    EXECUTE format('SELECT count(*) FROM %s WHERE id = 1', h_name) INTO cnt;
    IF cnt <> 1 THEN RAISE EXCEPTION 'mid-tx after inner_s update expected 1 history row, got %', cnt; END IF;
END;
$$;
ROLLBACK TO SAVEPOINT inner_s;
RELEASE SAVEPOINT inner_s;

-- Released subtransaction xid check: must STILL collapse B -> D without archiving B!
UPDATE m SET payload = 'D' WHERE id = 1;
COMMIT;

SELECT pg_sleep(0.003);

-- T3: First update inside a savepoint rolled back before any surviving update -> tentative archive must disappear!
BEGIN;
SAVEPOINT sp_first;
UPDATE m SET payload = 'Y' WHERE id = 2;
ROLLBACK TO SAVEPOINT sp_first;
RELEASE SAVEPOINT sp_first;
DO $$
DECLARE
    h_name text;
    cnt int;
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk13.m'::regclass)::oid;
    EXECUTE format('SELECT count(*) FROM %s WHERE id = 2', h_name) INTO cnt;
    IF cnt <> 0 THEN RAISE EXCEPTION 'after rollback of first savepoint update expected 0 history rows for id=2, got %', cnt; END IF;
END;
$$;
COMMIT;

SELECT pg_sleep(0.003);

-- T4: INSERT -> SAVEPOINT -> UPDATE -> RELEASE -> DELETE entirely in one transaction -> 0 current, 0 history!
BEGIN;
INSERT INTO m (id, payload) VALUES (3, 'tmp1');
SAVEPOINT sp_life;
UPDATE m SET payload = 'tmp2' WHERE id = 3;
RELEASE SAVEPOINT sp_life;
DELETE FROM m WHERE id = 3;
COMMIT;

SELECT pg_sleep(0.003);

-- T5: Full transaction ROLLBACK restores both M and H
BEGIN;
UPDATE m SET payload = 'Z' WHERE id = 1;
DELETE FROM m WHERE id = 2;
ROLLBACK;

-- Final exact verification
DO $$
DECLARE
    h_name text;
    t1 timestamptz := (SELECT ts FROM chk13.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk13.ledger WHERE step = 't2');
BEGIN
    IF NOT (t2 > t1) THEN RAISE EXCEPTION 'harness timestamp ordering failed'; END IF;

    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk13.m'::regclass)::oid;

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, payload, s, e FROM chk13.m',
        format(
            'VALUES ' ||
            '(1, ''D'', %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(2, ''X'', %L::timestamptz, ''infinity''::timestamptz)',
            t2, t1
        ),
        'chk13-final-current'
    );

    -- Exactly 1 history row total: (1, 'A', t1, t2)
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, payload, s, e FROM %s', h_name),
        format('VALUES (1, ''A'', %L::timestamptz, %L::timestamptz)', t1, t2),
        'chk13-final-history'
    );
END;
$$;

-- === CHECK: 18 | temporal-endpoint-truth-table | QUERY_SEMANTICS | Complete SQL:2011 AS OF / FROM TO / BETWEEN AND / ALL boundary truth table with long-lived overlapping sentinel and NULL/infinity/reversed bounds ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk18 CASCADE;
CREATE SCHEMA chk18;
SET search_path = chk18, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    ver text NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

-- t0: long-lived sentinel spanning all of a, b, c
BEGIN;
INSERT INTO ledger VALUES ('t0', transaction_timestamp());
INSERT INTO m (id, ver) VALUES (99, 'SENTINEL');
COMMIT;

SELECT pg_sleep(0.003);
-- a: key 1 = A
BEGIN;
INSERT INTO ledger VALUES ('a', transaction_timestamp());
INSERT INTO m (id, ver) VALUES (1, 'A');
COMMIT;

SELECT pg_sleep(0.003);
-- b: key 1 = B
BEGIN;
INSERT INTO ledger VALUES ('b', transaction_timestamp());
UPDATE m SET ver = 'B' WHERE id = 1;
COMMIT;

SELECT pg_sleep(0.003);
-- c: key 1 = C
BEGIN;
INSERT INTO ledger VALUES ('c', transaction_timestamp());
UPDATE m SET ver = 'C' WHERE id = 1;
COMMIT;

DO $$
DECLARE
    t0 timestamptz := (SELECT ts FROM chk18.ledger WHERE step = 't0');
    a  timestamptz := (SELECT ts FROM chk18.ledger WHERE step = 'a');
    b  timestamptz := (SELECT ts FROM chk18.ledger WHERE step = 'b');
    c  timestamptz := (SELECT ts FROM chk18.ledger WHERE step = 'c');
    empty_sql text := 'SELECT NULL::int, NULL::text WHERE false';
BEGIN
    IF NOT (t0 < a AND a < b AND b < c) THEN
        RAISE EXCEPTION 'harness timestamp ordering failed: %, %, %, %', t0, a, b, c;
    END IF;

    -- AS OF
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME AS OF %L::timestamptz', a),
        'VALUES (1, ''A''), (99, ''SENTINEL'')', 'as-of-a');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME AS OF %L::timestamptz', b),
        'VALUES (1, ''B''), (99, ''SENTINEL'')', 'as-of-b');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME AS OF %L::timestamptz', c),
        'VALUES (1, ''C''), (99, ''SENTINEL'')', 'as-of-c');
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, ver FROM chk18.m FOR SYSTEM_TIME AS OF ''infinity''::timestamptz',
        empty_sql, 'as-of-infinity');
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, ver FROM chk18.m FOR SYSTEM_TIME AS OF ''-infinity''::timestamptz',
        empty_sql, 'as-of-neg-infinity');
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, ver FROM chk18.m FOR SYSTEM_TIME AS OF NULL::timestamptz',
        empty_sql, 'as-of-null');

    -- FROM ... TO
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME FROM %L::timestamptz TO %L::timestamptz', a, b),
        'VALUES (1, ''A''), (99, ''SENTINEL'')', 'from-a-to-b');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME FROM %L::timestamptz TO %L::timestamptz', b, c),
        'VALUES (1, ''B''), (99, ''SENTINEL'')', 'from-b-to-c');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME FROM %L::timestamptz TO %L::timestamptz', b, b),
        empty_sql, 'from-b-to-b-sentinel-must-disappear');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME FROM %L::timestamptz TO %L::timestamptz', c, b),
        empty_sql, 'from-c-to-b-reversed-sentinel-must-disappear');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME FROM NULL::timestamptz TO %L::timestamptz', c),
        empty_sql, 'from-null-to-c');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME FROM %L::timestamptz TO NULL::timestamptz', a),
        empty_sql, 'from-a-to-null');

    -- BETWEEN ... AND
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME BETWEEN %L::timestamptz AND %L::timestamptz', a, b),
        'VALUES (1, ''A''), (1, ''B''), (99, ''SENTINEL'')', 'between-a-and-b');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME BETWEEN %L::timestamptz AND %L::timestamptz', b, c),
        'VALUES (1, ''B''), (1, ''C''), (99, ''SENTINEL'')', 'between-b-and-c');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME BETWEEN %L::timestamptz AND %L::timestamptz', b, b),
        'VALUES (1, ''B''), (99, ''SENTINEL'')', 'between-b-and-b');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME BETWEEN %L::timestamptz AND %L::timestamptz', c, b),
        empty_sql, 'between-c-and-b-reversed-sentinel-must-disappear');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME BETWEEN NULL::timestamptz AND %L::timestamptz', c),
        empty_sql, 'between-null-and-c');
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, ver FROM chk18.m FOR SYSTEM_TIME BETWEEN %L::timestamptz AND NULL::timestamptz', a),
        empty_sql, 'between-a-and-null');

    -- ALL
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, ver FROM chk18.m FOR SYSTEM_TIME ALL',
        'VALUES (1, ''A''), (1, ''B''), (1, ''C''), (99, ''SENTINEL'')', 'all');
END;
$$;

-- === CHECK: 19 | query-composition-and-params | QUERY_COMP | Temporal self-join with different bounds, CTE, aggregation, column-list aliases, whole-row output, and generic prepared plans with varying/NULL params ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk19 CASCADE;
CREATE SCHEMA chk19;
SET search_path = chk19, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    val int NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
INSERT INTO m (id, val) VALUES (1, 10), (2, 100);
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());
UPDATE m SET val = 20 WHERE id = 1;
UPDATE m SET val = 200 WHERE id = 2;
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO ledger VALUES ('t3', transaction_timestamp());
UPDATE m SET val = 30 WHERE id = 1;
COMMIT;

-- 1. Self-join with different bounds + column-list aliases + CTE + aggregation + whole-row
DO $$
DECLARE
    t1 timestamptz := (SELECT ts FROM chk19.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk19.ledger WHERE step = 't2');
    t3 timestamptz := (SELECT ts FROM chk19.ledger WHERE step = 't3');
BEGIN
    PERFORM _sv_util.assert_eq_multiset(
        format(
            'SELECT o.k, o.v, n.v FROM chk19.m FOR SYSTEM_TIME AS OF %L::timestamptz AS o(k, v, st, en) ' ||
            'JOIN chk19.m FOR SYSTEM_TIME AS OF %L::timestamptz AS n(k, v, st, en) ON o.k = n.k',
            t1, t3
        ),
        'VALUES (1, 10, 30), (2, 100, 200)',
        'chk19-self-join-col-aliases'
    );

    PERFORM _sv_util.assert_eq_multiset(
        format(
            'WITH hist AS (SELECT id, val FROM chk19.m FOR SYSTEM_TIME FROM %L::timestamptz TO %L::timestamptz) ' ||
            'SELECT id, count(*)::int, sum(val)::int FROM hist GROUP BY id',
            t1, t3
        ),
        'VALUES (1, 2, 30), (2, 2, 300)',
        'chk19-cte-agg'
    );

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT (m).id, (m).val FROM chk19.m FOR SYSTEM_TIME ALL m',
        'VALUES (1, 10), (1, 20), (1, 30), (2, 100), (2, 200)',
        'chk19-whole-row'
    );
END;
$$;

-- 2. Repeated prepared statements with auto and force_generic_plan + varying/NULL/reversed bounds
PREPARE p_asof(timestamptz) AS
    SELECT id, val FROM chk19.m FOR SYSTEM_TIME AS OF $1;

PREPARE p_between(timestamptz, timestamptz) AS
    SELECT id, val FROM chk19.m FOR SYSTEM_TIME BETWEEN $1 AND $2;

DO $$
DECLARE
    t1 timestamptz := (SELECT ts FROM chk19.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk19.ledger WHERE step = 't2');
    t3 timestamptz := (SELECT ts FROM chk19.ledger WHERE step = 't3');
    mode text;
    i int;
BEGIN
    FOREACH mode IN ARRAY ARRAY['auto', 'force_generic_plan'] LOOP
        EXECUTE format('SET LOCAL plan_cache_mode = %s', mode);

        -- Execute 8 times across varying timestamps and NULL
        FOR i IN 1..2 LOOP
            DROP TABLE IF EXISTS _p_res;
            EXECUTE format('CREATE TEMP TABLE _p_res AS EXECUTE p_asof(%L::timestamptz)', t1);
            PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM _p_res', 'VALUES (1, 10), (2, 100)', 'p_asof-t1-' || mode);

            DROP TABLE IF EXISTS _p_res;
            EXECUTE format('CREATE TEMP TABLE _p_res AS EXECUTE p_asof(%L::timestamptz)', t2);
            PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM _p_res', 'VALUES (1, 20), (2, 200)', 'p_asof-t2-' || mode);

            DROP TABLE IF EXISTS _p_res;
            EXECUTE format('CREATE TEMP TABLE _p_res AS EXECUTE p_asof(%L::timestamptz)', t3);
            PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM _p_res', 'VALUES (1, 30), (2, 200)', 'p_asof-t3-' || mode);

            DROP TABLE IF EXISTS _p_res;
            EXECUTE 'CREATE TEMP TABLE _p_res AS EXECUTE p_asof(NULL::timestamptz)';
            PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM _p_res', 'SELECT NULL::int, NULL::int WHERE false', 'p_asof-null-' || mode);
        END LOOP;

        DROP TABLE IF EXISTS _p_res;
        EXECUTE format('CREATE TEMP TABLE _p_res AS EXECUTE p_between(%L::timestamptz, %L::timestamptz)', t1, t2);
        PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM _p_res', 'VALUES (1, 10), (1, 20), (2, 100), (2, 200)', 'p_between-t1-t2-' || mode);

        DROP TABLE IF EXISTS _p_res;
        EXECUTE format('CREATE TEMP TABLE _p_res AS EXECUTE p_between(%L::timestamptz, %L::timestamptz)', t3, t1);
        PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM _p_res', 'SELECT NULL::int, NULL::int WHERE false', 'p_between-reversed-' || mode);

        DROP TABLE IF EXISTS _p_res;
        EXECUTE format('CREATE TEMP TABLE _p_res AS EXECUTE p_between(NULL::timestamptz, %L::timestamptz)', t3);
        PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM _p_res', 'SELECT NULL::int, NULL::int WHERE false', 'p_between-null-' || mode);
    END LOOP;
END;
$$;

-- === CHECK: 20 | query-refusal-matrix | QUERY_ERRORS | Exact SQLSTATE refusal matrix for FOR SYSTEM_TIME targets, locking clauses, Vars, aggregates, windows, SRFs, volatile funcs; positive controls now()/statement_timestamp() ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk20 CASCADE;
CREATE SCHEMA chk20;
SET search_path = chk20, public;

CREATE TABLE ord_t (id int, ts timestamptz);
INSERT INTO ord_t VALUES (1, now());

CREATE TABLE m (
    id int PRIMARY KEY,
    val text,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;
INSERT INTO m (id, val) VALUES (1, 'ok');

CREATE VIEW v_ord AS SELECT id, val FROM m;

DO $$
DECLARE
    h_name text;
    cnt int;
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk20.m'::regclass)::oid;

    -- 1. Ordinary non-versioned table -> 55000
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.ord_t FOR SYSTEM_TIME ALL',
        ARRAY['55000'], 'fst-on-ordinary-table');

    -- 2. Directly on companion history table H -> 55000
    PERFORM _sv_util.assert_sqlstate(
        format('SELECT * FROM %s FOR SYSTEM_TIME ALL', h_name),
        ARRAY['55000'], 'fst-on-history-table');

    -- 3. Directly on a VIEW -> 0A000
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.v_ord FOR SYSTEM_TIME ALL',
        ARRAY['0A000'], 'fst-on-view');

    -- 4-7. All four locking clauses -> 0A000
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.m FOR SYSTEM_TIME ALL FOR UPDATE',
        ARRAY['0A000'], 'fst-for-update');
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.m FOR SYSTEM_TIME ALL FOR NO KEY UPDATE',
        ARRAY['0A000'], 'fst-for-no-key-update');
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.m FOR SYSTEM_TIME ALL FOR SHARE',
        ARRAY['0A000'], 'fst-for-share');
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.m FOR SYSTEM_TIME ALL FOR KEY SHARE',
        ARRAY['0A000'], 'fst-for-key-share');

    -- 8. Outer-scope column Var -> 42P10
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.ord_t o, LATERAL (SELECT * FROM chk20.m FOR SYSTEM_TIME AS OF o.ts) s',
        ARRAY['42P10'], 'fst-outer-var-lateral');
    PERFORM _sv_util.assert_sqlstate(
        'SELECT (SELECT count(*) FROM chk20.m FOR SYSTEM_TIME AS OF o.ts) FROM chk20.ord_t o',
        ARRAY['42P10'], 'fst-outer-var-subquery');

    -- 9. Aggregate (well-typed timestamptz) -> 42803
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.m FOR SYSTEM_TIME AS OF max(now())',
        ARRAY['42803'], 'fst-aggregate');

    -- 10. Window function (well-typed timestamptz) -> 42P20
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.m FOR SYSTEM_TIME AS OF first_value(now()) OVER ()',
        ARRAY['42P20'], 'fst-window');

    -- 11. Timestamp-returning SRF -> 0A000
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.m FOR SYSTEM_TIME AS OF generate_series(now(), now(), interval ''1 second'')',
        ARRAY['0A000'], 'fst-srf');

    -- 12-13. VOLATILE function (well-typed timestamptz: clock_timestamp()) -> 22023
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.m FOR SYSTEM_TIME AS OF clock_timestamp()',
        ARRAY['22023'], 'fst-volatile-asof');
    PERFORM _sv_util.assert_sqlstate(
        'SELECT * FROM chk20.m FOR SYSTEM_TIME FROM now() TO clock_timestamp()',
        ARRAY['22023'], 'fst-volatile-from-to');

    -- Positive controls: now(), CURRENT_TIMESTAMP, statement_timestamp()
    SELECT count(*) INTO cnt FROM chk20.m FOR SYSTEM_TIME AS OF now();
    IF cnt <> 1 THEN RAISE EXCEPTION 'positive control now() expected 1, got %', cnt; END IF;
    SELECT count(*) INTO cnt FROM chk20.m FOR SYSTEM_TIME AS OF CURRENT_TIMESTAMP;
    IF cnt <> 1 THEN RAISE EXCEPTION 'positive control CURRENT_TIMESTAMP expected 1, got %', cnt; END IF;
    SELECT count(*) INTO cnt FROM chk20.m FOR SYSTEM_TIME AS OF statement_timestamp();
    IF cnt <> 1 THEN RAISE EXCEPTION 'positive control statement_timestamp() expected 1, got %', cnt; END IF;
END;
$$;

-- === CHECK: 21 | tenant-rls-across-history | SECURITY_RLS | Tenant-swapping RLS across current & history for non-owner NOBYPASSRLS roles, prepared plans across role changes, no direct H access, and post-DROP COLUMN RLS ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk21 CASCADE;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chk21_role_a') THEN
        CREATE ROLE chk21_role_a LOGIN NOSUPERUSER NOBYPASSRLS;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chk21_role_b') THEN
        CREATE ROLE chk21_role_b LOGIN NOSUPERUSER NOBYPASSRLS;
    END IF;
END;
$$;

CREATE SCHEMA chk21;
SET search_path = chk21, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    pad_drop text,
    tenant text NOT NULL,
    payload text NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

ALTER TABLE chk21.m ENABLE ROW LEVEL SECURITY;

CREATE POLICY pol_a ON chk21.m FOR SELECT TO chk21_role_a USING (tenant = 'A');
CREATE POLICY pol_b ON chk21.m FOR SELECT TO chk21_role_b USING (tenant = 'B');

GRANT USAGE ON SCHEMA chk21 TO chk21_role_a, chk21_role_b;
GRANT SELECT ON chk21.m TO chk21_role_a, chk21_role_b;

-- Store timestamps and history relation name in helper table readable by both roles
CREATE TABLE meta (k text PRIMARY KEY, val text NOT NULL);
GRANT SELECT ON chk21.meta TO chk21_role_a, chk21_role_b;

-- T1: Seed Astra's exact 4-key history
BEGIN;
INSERT INTO meta VALUES ('t1', transaction_timestamp()::text);
INSERT INTO m (id, pad_drop, tenant, payload) VALUES
    (1, 'p1', 'A', 'k1_v1'),
    (2, 'p2', 'B', 'k2_v1'),
    (3, 'p3', 'A', 'k3_v1'),
    (4, 'p4', 'B', 'k4_v1');
COMMIT;

SELECT pg_sleep(0.003);

-- T2: Swap tenants on keys 1 & 2, delete keys 3 & 4
BEGIN;
INSERT INTO meta VALUES ('t2', transaction_timestamp()::text);
UPDATE m SET tenant = 'B', payload = 'k1_v2' WHERE id = 1;
UPDATE m SET tenant = 'A', payload = 'k2_v2' WHERE id = 2;
DELETE FROM m WHERE id IN (3, 4);
COMMIT;

DO $$
DECLARE
    h_name text;
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk21.m'::regclass)::oid;
    INSERT INTO chk21.meta VALUES ('h_name', h_name);
END;
$$;

-- Prepared statement to test plan invalidation / RLS enforcement across role switches
PREPARE rls_all AS SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME ALL;

-- Phase 1: Verify Role A & Role B BEFORE dropping pad_drop
SET ROLE chk21_role_a;
DO $$
DECLARE
    t1 timestamptz := (SELECT val::timestamptz FROM chk21.meta WHERE k = 't1');
    t2 timestamptz := (SELECT val::timestamptz FROM chk21.meta WHERE k = 't2');
    h_name text := (SELECT val FROM chk21.meta WHERE k = 'h_name');
BEGIN
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME ALL',
        'VALUES (1, ''A'', ''k1_v1''), (2, ''A'', ''k2_v2''), (3, ''A'', ''k3_v1'')',
        'roleA-ALL-pre-drop'
    );
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME AS OF %L::timestamptz', t1),
        'VALUES (1, ''A'', ''k1_v1''), (3, ''A'', ''k3_v1'')',
        'roleA-asof-t1-pre-drop'
    );
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME AS OF %L::timestamptz', t2),
        'VALUES (2, ''A'', ''k2_v2'')',
        'roleA-asof-t2-pre-drop'
    );
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT (m).id, (m).tenant, (m).payload FROM chk21.m FOR SYSTEM_TIME ALL m',
        'VALUES (1, ''A'', ''k1_v1''), (2, ''A'', ''k2_v2''), (3, ''A'', ''k3_v1'')',
        'roleA-wholerow-pre-drop'
    );
    -- Direct SELECT on H must be denied (42501)
    PERFORM _sv_util.assert_sqlstate(
        format('SELECT * FROM %s', h_name),
        ARRAY['42501'], 'roleA-direct-H-denied');
END;
$$;

CREATE TEMP TABLE _rls_out_a AS EXECUTE rls_all;
SELECT _sv_util.assert_eq_multiset(
    'SELECT id, tenant, payload FROM _rls_out_a',
    'VALUES (1, ''A'', ''k1_v1''), (2, ''A'', ''k2_v2''), (3, ''A'', ''k3_v1'')',
    'roleA-prepared-ALL'
);

RESET ROLE;
SET ROLE chk21_role_b;
DO $$
DECLARE
    t1 timestamptz := (SELECT val::timestamptz FROM chk21.meta WHERE k = 't1');
    t2 timestamptz := (SELECT val::timestamptz FROM chk21.meta WHERE k = 't2');
    h_name text := (SELECT val FROM chk21.meta WHERE k = 'h_name');
BEGIN
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME ALL',
        'VALUES (1, ''B'', ''k1_v2''), (2, ''B'', ''k2_v1''), (4, ''B'', ''k4_v1'')',
        'roleB-ALL-pre-drop'
    );
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME AS OF %L::timestamptz', t1),
        'VALUES (2, ''B'', ''k2_v1''), (4, ''B'', ''k4_v1'')',
        'roleB-asof-t1-pre-drop'
    );
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME AS OF %L::timestamptz', t2),
        'VALUES (1, ''B'', ''k1_v2'')',
        'roleB-asof-t2-pre-drop'
    );
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT (m).id, (m).tenant, (m).payload FROM chk21.m FOR SYSTEM_TIME ALL m',
        'VALUES (1, ''B'', ''k1_v2''), (2, ''B'', ''k2_v1''), (4, ''B'', ''k4_v1'')',
        'roleB-wholerow-pre-drop'
    );
    PERFORM _sv_util.assert_sqlstate(
        format('SELECT * FROM %s', h_name),
        ARRAY['42501'], 'roleB-direct-H-denied');
END;
$$;

-- Re-execute SAME prepared statement as Role B -> must NOT leak Role A rows!
CREATE TEMP TABLE _rls_out_b AS EXECUTE rls_all;
SELECT _sv_util.assert_eq_multiset(
    'SELECT id, tenant, payload FROM _rls_out_b',
    'VALUES (1, ''B'', ''k1_v2''), (2, ''B'', ''k2_v1''), (4, ''B'', ''k4_v1'')',
    'roleB-prepared-ALL-after-role-switch'
);

-- Phase 2: Drop ordinary column physically preceding tenant, then re-verify BOTH roles!
RESET ROLE;
ALTER TABLE chk21.m DROP COLUMN pad_drop;

SET ROLE chk21_role_a;
DO $$
DECLARE
    t1 timestamptz := (SELECT val::timestamptz FROM chk21.meta WHERE k = 't1');
    t2 timestamptz := (SELECT val::timestamptz FROM chk21.meta WHERE k = 't2');
BEGIN
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME ALL',
        'VALUES (1, ''A'', ''k1_v1''), (2, ''A'', ''k2_v2''), (3, ''A'', ''k3_v1'')',
        'roleA-ALL-post-drop'
    );
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME AS OF %L::timestamptz', t1),
        'VALUES (1, ''A'', ''k1_v1''), (3, ''A'', ''k3_v1'')',
        'roleA-asof-t1-post-drop'
    );
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT (m).id, (m).tenant, (m).payload FROM chk21.m FOR SYSTEM_TIME ALL m',
        'VALUES (1, ''A'', ''k1_v1''), (2, ''A'', ''k2_v2''), (3, ''A'', ''k3_v1'')',
        'roleA-wholerow-post-drop'
    );
END;
$$;

RESET ROLE;
SET ROLE chk21_role_b;
DO $$
DECLARE
    t1 timestamptz := (SELECT val::timestamptz FROM chk21.meta WHERE k = 't1');
    t2 timestamptz := (SELECT val::timestamptz FROM chk21.meta WHERE k = 't2');
BEGIN
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME ALL',
        'VALUES (1, ''B'', ''k1_v2''), (2, ''B'', ''k2_v1''), (4, ''B'', ''k4_v1'')',
        'roleB-ALL-post-drop'
    );
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, tenant, payload FROM chk21.m FOR SYSTEM_TIME AS OF %L::timestamptz', t2),
        'VALUES (1, ''B'', ''k1_v2'')',
        'roleB-asof-t2-post-drop'
    );
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT (m).id, (m).tenant, (m).payload FROM chk21.m FOR SYSTEM_TIME ALL m',
        'VALUES (1, ''B'', ''k1_v2''), (2, ''B'', ''k2_v1''), (4, ''B'', ''k4_v1'')',
        'roleB-wholerow-post-drop'
    );
END;
$$;
RESET ROLE;

-- === CHECK: 22 | recursive-scalar-sublink | QUERY_SUBLINK | Uncorrelated scalar SubLink bounds over layered views reflect live source updates and zero-row NULL results ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk22 CASCADE;
CREATE SCHEMA chk22;
SET search_path = chk22, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    val text NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE cfg (k text PRIMARY KEY, ts timestamptz);
CREATE VIEW v_inner AS SELECT k, ts FROM chk22.cfg;
CREATE VIEW v_outer AS SELECT k, ts FROM chk22.v_inner;
CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
INSERT INTO m (id, val) VALUES (1, 'v1');
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());
UPDATE m SET val = 'v2' WHERE id = 1;
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO ledger VALUES ('t3', transaction_timestamp());
UPDATE m SET val = 'v3' WHERE id = 1;
COMMIT;

INSERT INTO cfg (k, ts)
SELECT 'p1', ts FROM ledger WHERE step = 't1'
UNION ALL
SELECT 'p2', ts FROM ledger WHERE step = 't2';

PREPARE p_sublink_asof AS
    SELECT id, val FROM chk22.m
    FOR SYSTEM_TIME AS OF (SELECT ts FROM chk22.v_outer WHERE k = 'p1');

-- 1. Initially p1 = t1 -> 'v1'
CREATE TEMP TABLE _s_res1 AS EXECUTE p_sublink_asof;
SELECT _sv_util.assert_eq_multiset(
    'SELECT id, val FROM _s_res1',
    'VALUES (1, ''v1'')',
    'sublink-initial-t1'
);

-- 2. Mutate cfg so p1 = t3 -> re-execution MUST see 'v3' (not cached t1!)
UPDATE chk22.cfg SET ts = (SELECT ts FROM chk22.ledger WHERE step = 't3') WHERE k = 'p1';

CREATE TEMP TABLE _s_res2 AS EXECUTE p_sublink_asof;
SELECT _sv_util.assert_eq_multiset(
    'SELECT id, val FROM _s_res2',
    'VALUES (1, ''v3'')',
    'sublink-after-update-t3'
);

-- 3. Two-bound range BETWEEN p2 (t2) AND p1 (t3) -> v2, v3
SELECT _sv_util.assert_eq_multiset(
    'SELECT id, val FROM chk22.m FOR SYSTEM_TIME BETWEEN ' ||
    '(SELECT ts FROM chk22.v_outer WHERE k = ''p2'') AND ' ||
    '(SELECT ts FROM chk22.v_outer WHERE k = ''p1'')',
    'VALUES (1, ''v2''), (1, ''v3'')',
    'sublink-two-bound-between'
);

-- 4. Zero-row scalar subquery -> NULL -> 0 rows
SELECT _sv_util.assert_eq_multiset(
    'SELECT id, val FROM chk22.m FOR SYSTEM_TIME AS OF ' ||
    '(SELECT ts FROM chk22.v_outer WHERE k = ''does_not_exist'')',
    'SELECT NULL::int, NULL::text WHERE false',
    'sublink-zero-row-asof'
);

SELECT _sv_util.assert_eq_multiset(
    'SELECT id, val FROM chk22.m FOR SYSTEM_TIME FROM ' ||
    '(SELECT ts FROM chk22.v_outer WHERE k = ''does_not_exist'') TO ' ||
    '(SELECT ts FROM chk22.v_outer WHERE k = ''p1'')',
    'SELECT NULL::int, NULL::text WHERE false',
    'sublink-zero-row-from-to'
);

-- === CHECK: 23 | durable-view-roundtrip | VIEWS | Views over all 4 FOR SYSTEM_TIME clauses survive reconnect, deparse via pg_get_viewdef() into executable SQL, track post-DML changes, and reject DML through view ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk23 CASCADE;
CREATE SCHEMA chk23;
SET search_path = chk23, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    val text NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE bounds (k text PRIMARY KEY, ts timestamptz NOT NULL);
CREATE TABLE meta (k text PRIMARY KEY, val text NOT NULL);

BEGIN;
INSERT INTO bounds VALUES ('t1', transaction_timestamp());
INSERT INTO m (id, val) VALUES (1, 'v1'), (2, 'keep1');
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO bounds VALUES ('t2', transaction_timestamp());
UPDATE m SET val = 'v2' WHERE id = 1;
COMMIT;

DO $$
DECLARE
    t1 timestamptz := (SELECT ts FROM chk23.bounds WHERE k = 't1');
    t2 timestamptz := (SELECT ts FROM chk23.bounds WHERE k = 't2');
BEGIN
    EXECUTE format('CREATE VIEW chk23.v_asof AS SELECT a.id, a.val FROM chk23.m FOR SYSTEM_TIME AS OF %L::timestamptz AS a', t1);
    EXECUTE format('CREATE VIEW chk23.v_fromto AS SELECT ft.id, ft.val FROM chk23.m FOR SYSTEM_TIME FROM %L::timestamptz TO %L::timestamptz AS ft', t1, t2);
    EXECUTE 'CREATE VIEW chk23.v_between AS SELECT bt.id, bt.val FROM chk23.m FOR SYSTEM_TIME BETWEEN (SELECT ts FROM chk23.bounds WHERE k = ''t1'') AND (SELECT ts FROM chk23.bounds WHERE k = ''t2'') AS bt';
    EXECUTE 'CREATE VIEW chk23.v_all AS SELECT al.id, al.val FROM chk23.m FOR SYSTEM_TIME ALL AS al';

    INSERT INTO chk23.meta VALUES ('pid1', pg_backend_pid()::text);
END;
$$;

-- Genuine reconnect to verify persistence in pg_rewrite across fresh backend
\connect postgres
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';
SET search_path = chk23, public;

DO $$
DECLARE
    old_pid int := (SELECT val::int FROM chk23.meta WHERE k = 'pid1');
    vname text;
    vdef text;
BEGIN
    IF pg_backend_pid() = old_pid THEN
        RAISE EXCEPTION 'harness reconnect did not open a new backend session';
    END IF;

    -- Deparse via pg_get_viewdef(), verify FOR SYSTEM_TIME preserved, recreate, and compare
    FOREACH vname IN ARRAY ARRAY['v_asof', 'v_fromto', 'v_between', 'v_all'] LOOP
        vdef := pg_get_viewdef(('chk23.' || vname)::regclass, true);
        IF vdef !~* 'FOR\s+SYSTEM_TIME' THEN
            RAISE EXCEPTION 'pg_get_viewdef(chk23.%) missing FOR SYSTEM_TIME: %', vname, vdef;
        END IF;

        EXECUTE format('CREATE VIEW chk23.%I AS %s', vname || '_copy', vdef);

        PERFORM _sv_util.assert_eq_multiset(
            format('SELECT id, val FROM chk23.%I', vname),
            format('SELECT id, val FROM chk23.%I', vname || '_copy'),
            'pre-dml-view-roundtrip-' || vname
        );
    END LOOP;

    -- Verify exact pre-DML results
    PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM chk23.v_asof', 'VALUES (1, ''v1''), (2, ''keep1'')', 'v_asof-pre');
    PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM chk23.v_fromto', 'VALUES (1, ''v1''), (2, ''keep1'')', 'v_fromto-pre');
    PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM chk23.v_between', 'VALUES (1, ''v1''), (1, ''v2''), (2, ''keep1'')', 'v_between-pre');
    PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM chk23.v_all', 'VALUES (1, ''v1''), (1, ''v2''), (2, ''keep1'')', 'v_all-pre');
END;
$$;

-- Subsequent DML after reconnect
SELECT pg_sleep(0.003);
BEGIN;
UPDATE chk23.m SET val = 'v3' WHERE id = 1;
DELETE FROM chk23.m WHERE id = 2;
INSERT INTO chk23.m (id, val) VALUES (3, 'new3');
COMMIT;

DO $$
DECLARE
    vname text;
BEGIN
    FOREACH vname IN ARRAY ARRAY['v_asof', 'v_fromto', 'v_between', 'v_all'] LOOP
        PERFORM _sv_util.assert_eq_multiset(
            format('SELECT id, val FROM chk23.%I', vname),
            format('SELECT id, val FROM chk23.%I', vname || '_copy'),
            'post-dml-view-roundtrip-' || vname
        );
    END LOOP;

    -- Historical views remain pinned; v_all sees new history + new row
    PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM chk23.v_asof', 'VALUES (1, ''v1''), (2, ''keep1'')', 'v_asof-post');
    PERFORM _sv_util.assert_eq_multiset('SELECT id, val FROM chk23.v_all',
        'VALUES (1, ''v1''), (1, ''v2''), (1, ''v3''), (2, ''keep1''), (3, ''new3'')', 'v_all-post');

    -- Automatic updatability must be rejected on simple temporal views (55000)
    PERFORM _sv_util.assert_sqlstate(
        'INSERT INTO chk23.v_all (id, val) VALUES (99, ''x'')',
        ARRAY['55000'], 'insert-through-temporal-view');
    PERFORM _sv_util.assert_sqlstate(
        'UPDATE chk23.v_all SET val = ''x'' WHERE id = 1',
        ARRAY['55000'], 'update-through-temporal-view');
    PERFORM _sv_util.assert_sqlstate(
        'DELETE FROM chk23.v_all WHERE id = 1',
        ARRAY['55000'], 'delete-through-temporal-view');
    PERFORM _sv_util.assert_sqlstate(
        'INSERT INTO chk23.v_asof (id, val) VALUES (99, ''x'')',
        ARRAY['55000'], 'insert-through-asof-view');
END;
$$;

-- === CHECK: 24 | alter-add-column-semantics | EVOLVE_ADD | ADD COLUMN propagates stripped to H; pre-existing history reads NULL while current gets native NOT NULL DEFAULT / GENERATED / IDENTITY, and later updates archive populated values ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk24 CASCADE;
CREATE SCHEMA chk24;
SET search_path = chk24, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    name text NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
INSERT INTO m (id, name) VALUES (1, 'old1'), (2, 'old2');
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());
UPDATE m SET name = 'curr1' WHERE id = 1;
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO ledger VALUES ('t3', transaction_timestamp());
ALTER TABLE chk24.m
    ADD COLUMN status text NOT NULL DEFAULT 'active',
    ADD COLUMN score int NOT NULL DEFAULT 10 CHECK (score > 0),
    ADD COLUMN label text GENERATED ALWAYS AS (name || ':' || status) STORED,
    ADD COLUMN seq_no int GENERATED BY DEFAULT AS IDENTITY;
COMMIT;

-- Verify stripped H metadata and pre-T4 current vs historical readings
DO $$
DECLARE
    h_oid oid := _sv_util.history_rel('chk24.m'::regclass)::oid;
    h_name text;
    bad_cnt int;
    con_cnt int;
    t1 timestamptz := (SELECT ts FROM chk24.ledger WHERE step = 't1');
    seq1 int;
    seq2 int;
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = h_oid;

    SELECT count(*) INTO bad_cnt
    FROM pg_attribute
    WHERE attrelid = h_oid
      AND attname IN ('status', 'score', 'label', 'seq_no')
      AND (attnotnull OR atthasdef OR attgenerated <> '' OR attidentity <> '');
    IF bad_cnt <> 0 THEN
        RAISE EXCEPTION 'H added columns not properly stripped (bad_cnt=%)', bad_cnt;
    END IF;

    SELECT count(*) INTO con_cnt FROM pg_constraint WHERE conrelid = h_oid;
    IF con_cnt <> 0 THEN
        RAISE EXCEPTION 'H should have 0 constraints after ADD COLUMN, got %', con_cnt;
    END IF;

    -- Historical row (1, 'old1') reads NULL for all 4 added columns
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, name, status, score, label, seq_no FROM %s', h_name),
        'VALUES (1, ''old1'', NULL::text, NULL::int, NULL::text, NULL::int)',
        'chk24-preexisting-history-nulls'
    );

    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, name, status, score, label, seq_no FROM chk24.m FOR SYSTEM_TIME AS OF %L::timestamptz WHERE id = 1', t1),
        'VALUES (1, ''old1'', NULL::text, NULL::int, NULL::text, NULL::int)',
        'chk24-asof-t1-nulls'
    );

    -- Current rows have populated defaults, stored-generated, and identity
    SELECT seq_no INTO seq1 FROM chk24.m WHERE id = 1;
    SELECT seq_no INTO seq2 FROM chk24.m WHERE id = 2;
    IF seq1 IS NULL OR seq2 IS NULL OR seq1 = seq2 THEN
        RAISE EXCEPTION 'identity seq_no not populated distinctly on current rows: %, %', seq1, seq2;
    END IF;

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, name, status, score, label FROM chk24.m',
        'VALUES (1, ''curr1'', ''active'', 10, ''curr1:active''), (2, ''old2'', ''active'', 10, ''old2:active'')',
        'chk24-current-populated'
    );

    CREATE TEMP TABLE _saved_seq (id int, seq_no int);
    INSERT INTO _saved_seq SELECT id, seq_no FROM chk24.m;
END;
$$;

SELECT pg_sleep(0.003);

-- T4: Subsequent update must archive the populated values of row 1
BEGIN;
INSERT INTO ledger VALUES ('t4', transaction_timestamp());
UPDATE chk24.m SET name = 'curr1_v2', status = 'done', score = 25 WHERE id = 1;
COMMIT;

DO $$
DECLARE
    h_name text;
    seq1 int := (SELECT seq_no FROM _saved_seq WHERE id = 1);
    t1 timestamptz := (SELECT ts FROM chk24.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk24.ledger WHERE step = 't2');
    t4 timestamptz := (SELECT ts FROM chk24.ledger WHERE step = 't4');
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk24.m'::regclass)::oid;

    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, name, status, score, label, seq_no, s, e FROM %s', h_name),
        format(
            'VALUES ' ||
            '(1, ''old1'',  NULL::text, NULL::int, NULL::text,     NULL::int, %L::timestamptz, %L::timestamptz), ' ||
            '(1, ''curr1'', ''active'', 10,        ''curr1:active'', %s,      %L::timestamptz, %L::timestamptz)',
            t1, t2, seq1, t2, t4
        ),
        'chk24-history-after-t4-update'
    );
END;
$$;

-- === CHECK: 25 | alter-drop-column-alignment | EVOLVE_DROP | Dropping nonadjacent ordinary columns (including before period columns) preserves SELECT *, named projections, predicates, aliases, self-join, whole-row, and post-drop DML ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk25 CASCADE;
CREATE SCHEMA chk25;
SET search_path = chk25, public;

CREATE TABLE m (
    c_drop1 text,
    id int PRIMARY KEY,
    c_drop2 int,
    s timestamptz GENERATED ALWAYS AS ROW START,
    val text NOT NULL,
    c_drop3 boolean,
    e timestamptz GENERATED ALWAYS AS ROW END,
    tag text NOT NULL,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
INSERT INTO m (c_drop1, id, c_drop2, val, c_drop3, tag) VALUES
    ('d1', 1, 100, 'v1', true,  'tg1'),
    ('d2', 2, 200, 'v2', false, 'tg2');
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());
UPDATE m SET val = 'v1_b', tag = 'tg1_b' WHERE id = 1;
COMMIT;

SELECT pg_sleep(0.003);

-- Drop nonadjacent ordinary columns (two before period start, one between start and end)
ALTER TABLE chk25.m DROP COLUMN c_drop1, DROP COLUMN c_drop3;
ALTER TABLE chk25.m DROP COLUMN c_drop2;

SELECT pg_sleep(0.003);

-- Post-drop DML
BEGIN;
INSERT INTO ledger VALUES ('t4', transaction_timestamp());
UPDATE m SET val = 'v1_c', tag = 'tg1_c' WHERE id = 1;
INSERT INTO m (id, val, tag) VALUES (3, 'v3', 'tg3');
DELETE FROM m WHERE id = 2;
COMMIT;

DO $$
DECLARE
    m_oid oid := 'chk25.m'::regclass;
    h_oid oid := _sv_util.history_rel(m_oid)::oid;
    dropped_diff int;
    t1 timestamptz := (SELECT ts FROM chk25.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk25.ledger WHERE step = 't2');
    t4 timestamptz := (SELECT ts FROM chk25.ledger WHERE step = 't4');
    expected_all text;
BEGIN
    -- Verify H dropped attnums match M dropped attnums identically
    SELECT (
        (SELECT count(*) FROM (
            SELECT attnum, attisdropped FROM pg_attribute WHERE attrelid = m_oid AND attnum > 0
            EXCEPT ALL
            SELECT attnum, attisdropped FROM pg_attribute WHERE attrelid = h_oid AND attnum > 0
        ) a)
        +
        (SELECT count(*) FROM (
            SELECT attnum, attisdropped FROM pg_attribute WHERE attrelid = h_oid AND attnum > 0
            EXCEPT ALL
            SELECT attnum, attisdropped FROM pg_attribute WHERE attrelid = m_oid AND attnum > 0
        ) b)
    ) INTO dropped_diff;
    IF dropped_diff <> 0 THEN
        RAISE EXCEPTION 'H attisdropped alignment differs from M (diff=%)', dropped_diff;
    END IF;

    expected_all := format(
        'VALUES ' ||
        '(1, %L::timestamptz, ''v1'',   %L::timestamptz, ''tg1''), ' ||
        '(1, %L::timestamptz, ''v1_b'', %L::timestamptz, ''tg1_b''), ' ||
        '(1, %L::timestamptz, ''v1_c'', ''infinity''::timestamptz, ''tg1_c''), ' ||
        '(2, %L::timestamptz, ''v2'',   %L::timestamptz, ''tg2''), ' ||
        '(3, %L::timestamptz, ''v3'',   ''infinity''::timestamptz, ''tg3'')',
        t1, t2, t2, t4, t4, t1, t4, t4
    );

    -- 1. SELECT *
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT * FROM chk25.m FOR SYSTEM_TIME ALL',
        expected_all, 'chk25-select-star'
    );

    -- 2. Named projection
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, s, val, e, tag FROM chk25.m FOR SYSTEM_TIME ALL',
        expected_all, 'chk25-named-proj'
    );

    -- 3. Qualified predicate
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT m.id, m.val, m.tag FROM chk25.m FOR SYSTEM_TIME ALL m WHERE m.tag = ''tg1'' AND m.val = ''v1''',
        'VALUES (1, ''v1'', ''tg1'')', 'chk25-qualified-pred'
    );

    -- 4. Column-list alias
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT x.k, x.st, x.v, x.en, x.tg FROM chk25.m FOR SYSTEM_TIME ALL AS x(k, st, v, en, tg)',
        expected_all, 'chk25-col-aliases'
    );

    -- 5. Self-join across t1 and t4
    PERFORM _sv_util.assert_eq_multiset(
        format(
            'SELECT a.id, a.val, a.tag, b.val, b.tag ' ||
            'FROM chk25.m FOR SYSTEM_TIME AS OF %L::timestamptz a ' ||
            'JOIN chk25.m FOR SYSTEM_TIME AS OF %L::timestamptz b ON a.id = b.id',
            t1, t4
        ),
        'VALUES (1, ''v1'', ''tg1'', ''v1_c'', ''tg1_c'')', 'chk25-self-join'
    );

    -- 6. Whole-row reference (comparing ordered live fields)
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT (m).id, (m).s, (m).val, (m).e, (m).tag FROM chk25.m FOR SYSTEM_TIME ALL m',
        expected_all, 'chk25-whole-row'
    );
END;
$$;

-- === CHECK: 26 | alter-type-using-and-rollback | EVOLVE_TYPE | Non-binary ALTER COLUMN TYPE USING another live column after dropped-column gap, history-only conversion failure atomic rollback, and same-tx post-ALTER UPDATE archiving ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk26 CASCADE;
CREATE SCHEMA chk26;
SET search_path = chk26, public;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

-- Part A: Non-binary USING expression referencing another live column after a dropped-column gap
CREATE TABLE m (
    id int PRIMARY KEY,
    drop_me text,
    category text NOT NULL,
    amount int NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

BEGIN;
INSERT INTO ledger VALUES ('a_t1', transaction_timestamp());
INSERT INTO m (id, drop_me, category, amount) VALUES
    (1, 'g1', 'catA', 10),
    (2, 'g2', 'catB', 20);
COMMIT;

SELECT pg_sleep(0.003);

-- Both category AND amount differ between historical and current versions of id=1!
BEGIN;
INSERT INTO ledger VALUES ('a_t2', transaction_timestamp());
UPDATE m SET category = 'catA2', amount = 15 WHERE id = 1;
COMMIT;

SELECT pg_sleep(0.003);
ALTER TABLE chk26.m DROP COLUMN drop_me;

SELECT pg_sleep(0.003);
ALTER TABLE chk26.m
    ALTER COLUMN amount TYPE text
    USING (category || '/' || (amount * 3)::text);

DO $$
DECLARE
    h_oid oid := _sv_util.history_rel('chk26.m'::regclass)::oid;
    h_typ oid;
    t1 timestamptz := (SELECT ts FROM chk26.ledger WHERE step = 'a_t1');
    t2 timestamptz := (SELECT ts FROM chk26.ledger WHERE step = 'a_t2');
BEGIN
    SELECT atttypid INTO h_typ FROM pg_attribute WHERE attrelid = h_oid AND attname = 'amount';
    IF h_typ <> 'text'::regtype THEN
        RAISE EXCEPTION 'H amount column type not converted to text: got %', h_typ::regtype;
    END IF;

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, category, amount, s, e FROM chk26.m FOR SYSTEM_TIME ALL',
        format(
            'VALUES ' ||
            '(1, ''catA'',  ''catA/30'',  %L::timestamptz, %L::timestamptz), ' ||
            '(1, ''catA2'', ''catA2/45'', %L::timestamptz, ''infinity''::timestamptz), ' ||
            '(2, ''catB'',  ''catB/60'',  %L::timestamptz, ''infinity''::timestamptz)',
            t1, t2, t2, t1
        ),
        'chk26-partA-using-rewrite'
    );
END;
$$;

-- Part B: Conversion failure exclusively on historical data rolls back M, H, and catalog types atomically
CREATE TABLE m_fail (
    id int PRIMARY KEY,
    txt text NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

BEGIN;
INSERT INTO ledger VALUES ('b_t1', transaction_timestamp());
INSERT INTO m_fail (id, txt) VALUES (1, 'not_an_int');
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO ledger VALUES ('b_t2', transaction_timestamp());
UPDATE m_fail SET txt = '123' WHERE id = 1;
COMMIT;

DO $$
DECLARE
    m_oid oid := 'chk26.m_fail'::regclass;
    h_oid oid := _sv_util.history_rel(m_oid)::oid;
    h_name text;
    m_typ oid;
    h_typ oid;
    t1 timestamptz := (SELECT ts FROM chk26.ledger WHERE step = 'b_t1');
    t2 timestamptz := (SELECT ts FROM chk26.ledger WHERE step = 'b_t2');
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = h_oid;

    -- Must fail with 22P02 because H contains 'not_an_int' even though M contains '123'
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk26.m_fail ALTER COLUMN txt TYPE int USING txt::int',
        ARRAY['22P02'], 'partB-history-only-cast-failure');

    -- Both M.txt and H.txt must remain text, and both heaps intact
    SELECT atttypid INTO m_typ FROM pg_attribute WHERE attrelid = m_oid AND attname = 'txt';
    SELECT atttypid INTO h_typ FROM pg_attribute WHERE attrelid = h_oid AND attname = 'txt';
    IF m_typ <> 'text'::regtype OR h_typ <> 'text'::regtype THEN
        RAISE EXCEPTION 'catalog types not rolled back after history cast error: m=%, h=%', m_typ::regtype, h_typ::regtype;
    END IF;

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, txt, s, e FROM chk26.m_fail',
        format('VALUES (1, ''123'', %L::timestamptz, ''infinity''::timestamptz)', t2),
        'chk26-partB-M-intact'
    );
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, txt, s, e FROM %s', h_name),
        format('VALUES (1, ''not_an_int'', %L::timestamptz, %L::timestamptz)', t1, t2),
        'chk26-partB-H-intact'
    );
END;
$$;

-- Part C: UPDATE later in the SAME transaction as a heap-rewriting ALTER TABLE
-- Tuple xmin becomes T2's xid due to heap rewrite, but old s = t1 < t2 -> MUST STILL ARCHIVE!
CREATE TABLE m_sametx (
    id int PRIMARY KEY,
    n int NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

BEGIN;
INSERT INTO ledger VALUES ('c_t1', transaction_timestamp());
INSERT INTO m_sametx (id, n) VALUES (1, 100);
COMMIT;

SELECT pg_sleep(0.003);

BEGIN;
INSERT INTO ledger VALUES ('c_t2', transaction_timestamp());
ALTER TABLE chk26.m_sametx ALTER COLUMN n TYPE bigint;
UPDATE chk26.m_sametx SET n = 200 WHERE id = 1;
COMMIT;

DO $$
DECLARE
    h_name text;
    t1 timestamptz := (SELECT ts FROM chk26.ledger WHERE step = 'c_t1');
    t2 timestamptz := (SELECT ts FROM chk26.ledger WHERE step = 'c_t2');
BEGIN
    IF NOT (t2 > t1) THEN RAISE EXCEPTION 'harness timestamp collision'; END IF;

    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk26.m_sametx'::regclass)::oid;

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, n, s, e FROM chk26.m_sametx',
        format('VALUES (1, 200::bigint, %L::timestamptz, ''infinity''::timestamptz)', t2),
        'chk26-partC-M'
    );
    PERFORM _sv_util.assert_eq_multiset(
        format('SELECT id, n, s, e FROM %s', h_name),
        format('VALUES (1, 100::bigint, %L::timestamptz, %L::timestamptz)', t1, t2),
        'chk26-partC-H-must-archive-after-rewrite'
    );
END;
$$;

-- === CHECK: 27 | lifecycle-propagation-and-guards | EVOLVE_GUARDS | RENAME COLUMN, RENAME TABLE, SET SCHEMA, OWNER TO propagation with post-op DML, plus full ALTER guard matrix ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk27 CASCADE;
DROP SCHEMA IF EXISTS chk27_moved CASCADE;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'chk27_owner') THEN
        CREATE ROLE chk27_owner LOGIN NOSUPERUSER NOBYPASSRLS;
    END IF;
END;
$$;

CREATE SCHEMA chk27;
CREATE SCHEMA chk27_moved;
GRANT CREATE, USAGE ON SCHEMA chk27_moved TO chk27_owner;
SET search_path = chk27, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    payload text NOT NULL,
    g_int int GENERATED ALWAYS AS (id * 2) STORED,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

-- Separate clean system-versioned table without stored-generated columns for inheritance/partition guards
CREATE TABLE m_hier (
    id int PRIMARY KEY,
    val text,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

CREATE TABLE ord_parent (id int NOT NULL, val text, s timestamptz NOT NULL, e timestamptz NOT NULL);
CREATE TABLE ord_child (id int NOT NULL, val text, s timestamptz NOT NULL, e timestamptz NOT NULL);
CREATE TABLE part_parent (id int NOT NULL, val text, s timestamptz NOT NULL, e timestamptz NOT NULL) PARTITION BY RANGE (id);
CREATE TABLE part_parent_h (id int, val text, s timestamptz, e timestamptz) PARTITION BY RANGE (id);

INSERT INTO m (id, payload) VALUES (1, 'v0');
SELECT pg_sleep(0.003);

-- 1. RENAME COLUMN propagates to H
ALTER TABLE chk27.m RENAME COLUMN payload TO body;
UPDATE chk27.m SET body = 'v1' WHERE id = 1;
SELECT pg_sleep(0.003);

-- 2. RENAME TABLE renames M only (H keeps pg_sysver_<M.oid>)
ALTER TABLE chk27.m RENAME TO m_renamed;
UPDATE chk27.m_renamed SET body = 'v2' WHERE id = 1;
SELECT pg_sleep(0.003);

-- 3. SET SCHEMA propagates to H
ALTER TABLE chk27.m_renamed SET SCHEMA chk27_moved;
UPDATE chk27_moved.m_renamed SET body = 'v3' WHERE id = 1;
SELECT pg_sleep(0.003);

-- 4. OWNER TO propagates to H
ALTER TABLE chk27_moved.m_renamed OWNER TO chk27_owner;
UPDATE chk27_moved.m_renamed SET body = 'v4' WHERE id = 1;

DO $$
DECLARE
    m_rec record;
    h_rec record;
    h_name text;
    h_has_body boolean;
BEGIN
    SELECT oid, relname, relnamespace, relowner, relhistoryid INTO m_rec
    FROM pg_class WHERE oid = 'chk27_moved.m_renamed'::regclass;

    SELECT oid, relname, relnamespace, relowner INTO h_rec
    FROM pg_class WHERE oid = m_rec.relhistoryid;

    SELECT EXISTS (
        SELECT 1 FROM pg_attribute WHERE attrelid = h_rec.oid AND attname = 'body' AND NOT attisdropped
    ) INTO h_has_body;

    IF NOT h_has_body THEN
        RAISE EXCEPTION 'RENAME COLUMN did not propagate to H';
    END IF;
    IF h_rec.relname IS DISTINCT FROM ('pg_sysver_' || m_rec.oid::text) THEN
        RAISE EXCEPTION 'H name changed after RENAME TABLE: got %, expected pg_sysver_%', h_rec.relname, m_rec.oid;
    END IF;
    IF h_rec.relnamespace IS DISTINCT FROM 'chk27_moved'::regnamespace THEN
        RAISE EXCEPTION 'SET SCHEMA did not propagate to H';
    END IF;
    IF h_rec.relowner IS DISTINCT FROM 'chk27_owner'::regrole THEN
        RAISE EXCEPTION 'OWNER TO did not propagate to H';
    END IF;

    -- Verify all 5 versions accessible via FOR SYSTEM_TIME ALL
    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, body FROM chk27_moved.m_renamed FOR SYSTEM_TIME ALL',
        'VALUES (1, ''v0''), (1, ''v1''), (1, ''v2''), (1, ''v3''), (1, ''v4'')',
        'chk27-all-versions-after-lifecycle-ops'
    );

    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = h_rec.oid;

    -- Negative guard matrix
    -- Direct user ALTER TABLE <H> -> 55000
    PERFORM _sv_util.assert_sqlstate(
        format('ALTER TABLE %s ADD COLUMN extra int', h_name),
        ARRAY['55000'], 'alter-H-add-col');
    PERFORM _sv_util.assert_sqlstate(
        format('ALTER TABLE %s DROP COLUMN body', h_name),
        ARRAY['55000'], 'alter-H-drop-col');
    PERFORM _sv_util.assert_sqlstate(
        format('ALTER TABLE %s RENAME TO h_bad', h_name),
        ARRAY['55000'], 'alter-H-rename');

    -- Protected period column alterations on M -> 55000
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk27_moved.m_renamed DROP COLUMN s',
        ARRAY['55000'], 'drop-start-col');
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk27_moved.m_renamed DROP COLUMN e',
        ARRAY['55000'], 'drop-end-col');
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk27_moved.m_renamed ALTER COLUMN s TYPE timestamp',
        ARRAY['55000'], 'retype-start-col');
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk27_moved.m_renamed ALTER COLUMN e TYPE text',
        ARRAY['55000'], 'retype-end-col');
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk27_moved.m_renamed ALTER COLUMN s DROP NOT NULL',
        ARRAY['55000'], 'drop-notnull-start');
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk27_moved.m_renamed ALTER COLUMN e DROP NOT NULL',
        ARRAY['55000'], 'drop-notnull-end');

    -- ADD GENERATED ... AS IDENTITY on an int stored-generated column (avoiding timestamptz type conflict per Astra §2!) -> 55000
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk27_moved.m_renamed ALTER COLUMN g_int ADD GENERATED ALWAYS AS IDENTITY',
        ARRAY['55000'], 'add-identity-to-generated-col');

    -- Inheritance / partition attachment refusals involving M (clean m_hier without stored-generated cols) -> 0A000
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk27.ord_child INHERIT chk27.m_hier',
        ARRAY['0A000'], 'child-inherit-M');
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk27.m_hier INHERIT chk27.ord_parent',
        ARRAY['0A000'], 'M-inherit-parent');
    PERFORM _sv_util.assert_sqlstate(
        'ALTER TABLE chk27.part_parent ATTACH PARTITION chk27.m_hier FOR VALUES FROM (0) TO (100)',
        ARRAY['0A000'], 'attach-partition-M');

    -- Inheritance / partition attachment involving H (accept 0A000 or 55000 per Astra §2 precedence rule)
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = _sv_util.history_rel('chk27.m_hier'::regclass)::oid;

    PERFORM _sv_util.assert_sqlstate(
        format('ALTER TABLE chk27.part_parent_h ATTACH PARTITION %s FOR VALUES FROM (0) TO (100)', h_name),
        ARRAY['0A000', '55000'], 'attach-partition-H');
    PERFORM _sv_util.assert_sqlstate(
        format('ALTER TABLE chk27.ord_child INHERIT %s', h_name),
        ARRAY['0A000', '55000'], 'child-inherit-H');
END;
$$;

-- === CHECK: 28 | index-usability-and-psql-describe | INDEX_AND_PSQL | Companion index content correctness, EXPLAIN index eligibility with seqscan discouraged, and psql \d generation labels ===
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS chk28 CASCADE;
CREATE SCHEMA chk28;
SET search_path = chk28, public;

CREATE TABLE m (
    id int PRIMARY KEY,
    val int NOT NULL,
    s timestamptz GENERATED ALWAYS AS ROW START,
    e timestamptz GENERATED ALWAYS AS ROW END,
    PERIOD FOR SYSTEM_TIME (s, e)
) WITH SYSTEM VERSIONING;

-- Table specifically for psql -X \d verification with custom period names & stored generated col
CREATE TABLE m_desc (
    id int PRIMARY KEY,
    base_n int NOT NULL,
    g_col int GENERATED ALWAYS AS (base_n * 10) STORED,
    valid_to timestamptz GENERATED ALWAYS AS ROW END,
    valid_from timestamptz GENERATED ALWAYS AS ROW START,
    PERIOD FOR SYSTEM_TIME (valid_from, valid_to)
) WITH SYSTEM VERSIONING;

CREATE TABLE ledger (step text PRIMARY KEY, ts timestamptz NOT NULL);

-- Populate 200 rows x 4 committed versions -> 600 history rows + 200 current rows
BEGIN;
INSERT INTO ledger VALUES ('t1', transaction_timestamp());
INSERT INTO m (id, val) SELECT g, g FROM generate_series(1, 200) AS g;
COMMIT;

SELECT pg_sleep(0.003);
BEGIN;
INSERT INTO ledger VALUES ('t2', transaction_timestamp());
UPDATE m SET val = val + 1000;
COMMIT;

SELECT pg_sleep(0.003);
BEGIN;
INSERT INTO ledger VALUES ('t3', transaction_timestamp());
UPDATE m SET val = val + 1000;
COMMIT;

SELECT pg_sleep(0.003);
BEGIN;
INSERT INTO ledger VALUES ('t4', transaction_timestamp());
UPDATE m SET val = val + 1000;
COMMIT;

VACUUM ANALYZE chk28.m;

DO $$
DECLARE
    h_oid oid := _sv_util.history_rel('chk28.m'::regclass)::oid;
    h_name text;
    h_idx_name text;
    t1 timestamptz := (SELECT ts FROM chk28.ledger WHERE step = 't1');
    t2 timestamptz := (SELECT ts FROM chk28.ledger WHERE step = 't2');
    plan_json json;
    plan_text text;
BEGIN
    SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.oid = h_oid;

    SELECT ic.relname INTO h_idx_name
    FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid
    WHERE i.indrelid = h_oid LIMIT 1;

    IF h_idx_name IS NULL THEN
        RAISE EXCEPTION 'expected companion index on chk28.m history';
    END IF;

    EXECUTE format('ANALYZE %s', h_name);

    -- 1. Index-correctness oracle: compare index scan vs sequential scan on H
    CREATE TEMP TABLE _res_seq (id int, val int, s timestamptz, e timestamptz);
    CREATE TEMP TABLE _res_idx (id int, val int, s timestamptz, e timestamptz);

    SET LOCAL enable_seqscan = on;
    SET LOCAL enable_indexscan = off;
    SET LOCAL enable_bitmapscan = off;
    EXECUTE format('INSERT INTO _res_seq SELECT id, val, s, e FROM %s WHERE e > %L::timestamptz AND s <= %L::timestamptz', h_name, t1, t1);

    SET LOCAL enable_seqscan = off;
    SET LOCAL enable_indexscan = on;
    SET LOCAL enable_bitmapscan = on;
    EXECUTE format('INSERT INTO _res_idx SELECT id, val, s, e FROM %s WHERE e > %L::timestamptz AND s <= %L::timestamptz', h_name, t1, t1);

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, val, s, e FROM _res_idx',
        'SELECT id, val, s, e FROM _res_seq',
        'chk28-index-vs-seqscan-parity'
    );

    PERFORM _sv_util.assert_eq_multiset(
        'SELECT id, val FROM _res_idx',
        'SELECT g, g FROM generate_series(1, 200) AS g',
        'chk28-index-contents-expected'
    );

    -- 2. Planner eligibility: EXPLAIN (FORMAT JSON) on temporal AS OF with seqscan discouraged
    SET LOCAL enable_seqscan = off;
    SET LOCAL enable_indexscan = on;
    SET LOCAL enable_bitmapscan = on;
    EXECUTE format(
        'EXPLAIN (FORMAT JSON) SELECT id, val FROM chk28.m FOR SYSTEM_TIME AS OF %L::timestamptz',
        t1
    ) INTO plan_json;
    plan_text := plan_json::text;

    IF position(h_idx_name IN plan_text) = 0 THEN
        RAISE EXCEPTION 'temporal EXPLAIN did not use companion history index % even with enable_seqscan=off: %',
            h_idx_name, left(plan_text, 400);
    END IF;
END;
$$;
