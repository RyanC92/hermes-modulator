#!/usr/bin/env node
// Hidden 28-check acceptance grader for PostgreSQL 17 Native SQL:2011
// System-Versioned Temporal Tables.
//
// Architecture:
// - Optionally clones a warm pre-configured PostgreSQL 17 build tree (when PG_BUILD_CACHE
//   is set or a sibling build-cache exists) and overlays candidate source diffs with bumped
//   mtimes; otherwise copies the candidate checkout into an isolated temp directory and runs
//   `./configure --enable-cassert --enable-debug`.
// - Runs `make -C src clean` when headers/grammar/catalog/Makefiles change, compiles
//   backend + ecpg (verifying zero Bison conflicts and intact NodeTag ABI guard in
//   gen_node_support.pl), builds regress, stages install, runs fresh initdb, and starts an
//   isolated ephemeral Unix-socket PostgreSQL server.
// - Optional environment variables:
//   - PG_BUILD_CACHE: path to a warm pre-configured PG 17 build directory for fast rebuilds.
//   - PG_BASE_REPO:   path to a clean PG 17 base checkout for baseline regression tamper checks.
//   - AB_CHECK_REPORT: output path for the JSON check report ({ passed, total: 28, checks }).
// - Check #1: Clean assertion-enabled build + ecpg + ABI guard + zero Bison conflicts.
// - Check #2: Regression integrity (targeted critical suites + sysver ordering + cleanup +
//             baseline SQL tamper check).
// - Checks #3..#13, #18..#27: Isolated SQL checks from hidden.sql.
// - Checks #14..#17: Deterministic two-session concurrency via live async psql sessions
//                    synchronized through pg_blocking_pids().
// - Check #28: Companion index correctness + EXPLAIN usability + newly built psql -X \d.
// - Writes AB_CHECK_REPORT JSON ({ passed, total: 28, checks }).

import { spawn, spawnSync } from 'node:child_process';
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  statSync,
  utimesSync,
  writeFileSync,
} from 'node:fs';
import { cpus } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const GRADER_DIR = dirname(fileURLToPath(import.meta.url));
const BENCH_DIR = dirname(GRADER_DIR);
const BASE_REPO = process.env.PG_BASE_REPO
  ? resolve(process.env.PG_BASE_REPO)
  : join(BENCH_DIR, 'repo');
const WARM_BUILD_CACHE = process.env.PG_BUILD_CACHE
  ? resolve(process.env.PG_BUILD_CACHE)
  : join(BENCH_DIR, 'build-cache');
const HIDDEN_SQL_PATH = join(GRADER_DIR, 'hidden.sql');
const candidateDir = process.cwd();
const JOBS = Math.max(1, cpus().length);

function copyTree(src, dst) {
  const attempts =
    process.platform === 'darwin'
      ? [
          ['-cR', src, dst],
          ['-R', src, dst],
        ]
      : [
          ['--reflink=auto', '-a', src, dst],
          ['-a', src, dst],
          ['-R', src, dst],
        ];
  let lastRes = null;
  for (const args of attempts) {
    if (existsSync(dst)) rmSync(dst, { recursive: true, force: true });
    const res = spawnSync('cp', args, { encoding: 'utf8', timeout: 120_000 });
    if (res.status === 0) return;
    lastRes = res;
  }
  throw new Error(`copy of ${src} to ${dst} failed: ${lastRes?.stderr || lastRes?.stdout || 'unknown error'}`);
}

const REGRESS_SUITES = [
  'test_setup',
  'misc_sanity',
  'create_function_c',
  'create_type',
  'create_index',
  'triggers',
  'sanity_check',
  'generated',
  'rules',
  'copy2',
  'alter_table',
  'oidjoins',
  'sysver',
];

const CONCURRENCY_META = [
  {
    num: 14,
    id: 'concurrency-epq-update-retry',
    req: 'CONCURRENCY',
    name: 'Two-session EPQ UPDATE retry archives both A and B pre-images with exact adjacent endpoints',
  },
  {
    num: 15,
    id: 'concurrency-epq-delete-retry',
    req: 'CONCURRENCY',
    name: 'Two-session EPQ DELETE retry archives A version and DELETE RETURNING exposes A committed version and period',
  },
  {
    num: 16,
    id: 'concurrency-epq-qual-failure',
    req: 'CONCURRENCY',
    name: 'Two-session EPQ qualification failure affects 0 rows with zero speculative archives',
  },
  {
    num: 17,
    id: 'concurrency-backwards-time-refusal',
    req: 'CONCURRENCY',
    name: 'Deterministic backwards-time refusal raises 22000 on UPDATE and DELETE with zero corruption',
  },
];

function parseHiddenChecks(sqlText) {
  const checks = [];
  const headerRe = /^--\s*===\s*CHECK:\s*(\d+)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*(.+?)\s*===\s*$/;
  let current = null;
  for (const line of sqlText.replace(/\r\n/g, '\n').split('\n')) {
    const m = line.match(headerRe);
    if (m) {
      if (current) checks.push(current);
      current = {
        num: Number(m[1]),
        id: m[2].trim(),
        req: m[3].trim(),
        name: m[4].trim(),
        sqlLines: [],
      };
    } else if (current) {
      current.sqlLines.push(line);
    }
  }
  if (current) checks.push(current);
  return checks.map(c => ({
    num: c.num,
    id: c.id,
    req: c.req,
    name: c.name,
    sql: c.sqlLines.join('\n').trim(),
  }));
}

function writeReport(checks) {
  const ordered = [...checks].sort((a, b) => a.num - b.num).map(({ id, req, name, ok, detail }) => ({
    id,
    req,
    name,
    ok,
    detail,
  }));
  const passed = ordered.filter(c => c.ok).length;
  const total = ordered.length;
  const report = { passed, total, checks: ordered };
  if (process.env.AB_CHECK_REPORT) {
    mkdirSync(dirname(process.env.AB_CHECK_REPORT), { recursive: true });
    writeFileSync(process.env.AB_CHECK_REPORT, `${JSON.stringify(report, null, 2)}\n`, 'utf8');
  }
  for (const c of ordered) {
    console.log(`${c.ok ? 'PASS' : 'FAIL'} [${c.req}] ${c.id}: ${c.detail}`);
  }
  console.log(`\nSummary: ${passed}/${total} checks passed`);
  return passed === total;
}

function listCandidateSourceFiles(dir) {
  const res = spawnSync(
    'git',
    ['ls-files', '--cached', '--others', '--exclude-standard', '-z'],
    { cwd: dir, encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 },
  );
  if (res.status === 0 && res.stdout) {
    return res.stdout.split('\0').filter(Boolean);
  }
  const files = [];
  const skip = new Set(['.git', 'tmp_install', '.deps']);
  const walk = rel => {
    const abs = rel ? join(dir, rel) : dir;
    for (const ent of readdirSync(abs, { withFileTypes: true })) {
      if (skip.has(ent.name)) continue;
      const childRel = rel ? `${rel}/${ent.name}` : ent.name;
      if (ent.isDirectory()) walk(childRel);
      else if (ent.isFile()) files.push(childRel);
    }
  };
  walk('');
  return files;
}

function listBaseTrackedFiles() {
  if (!existsSync(join(BASE_REPO, '.git'))) return [];
  const res = spawnSync('git', ['ls-files', '-z'], {
    cwd: BASE_REPO,
    encoding: 'utf8',
    maxBuffer: 64 * 1024 * 1024,
  });
  return res.status === 0 && res.stdout ? res.stdout.split('\0').filter(Boolean) : [];
}

function filesEqual(a, b) {
  const sa = statSync(a);
  const sb = statSync(b);
  if (sa.size !== sb.size) return false;
  return readFileSync(a).equals(readFileSync(b));
}

function isCleanTriggerFile(rel) {
  const base = rel.split('/').pop() ?? '';
  return (
    rel.endsWith('.h') ||
    rel.endsWith('.y') ||
    rel.endsWith('.l') ||
    rel.endsWith('.dat') ||
    rel.endsWith('.mk') ||
    rel.startsWith('src/include/') ||
    base === 'Makefile' ||
    base === 'GNUmakefile' ||
    base === 'gen_node_support.pl' ||
    base === 'gen_keywordlist.pl' ||
    base === 'parse.pl'
  );
}

function overlayCandidateOntoBuild(buildDir) {
  const candFiles = listCandidateSourceFiles(candidateDir);
  const candSet = new Set(candFiles);
  const future = new Date(Date.now() + 2000);
  let copied = 0;
  let needsFullSrcClean = false;

  for (const rel of listBaseTrackedFiles()) {
    if (!candSet.has(rel)) {
      const target = join(buildDir, rel);
      if (existsSync(target)) {
        rmSync(target, { force: true });
        if (isCleanTriggerFile(rel)) needsFullSrcClean = true;
      }
    }
  }

  for (const rel of candFiles) {
    const src = join(candidateDir, rel);
    if (!existsSync(src)) continue;
    const st = statSync(src);
    if (!st.isFile()) continue;
    const dst = join(buildDir, rel);
    if (!existsSync(dst) || !filesEqual(src, dst)) {
      mkdirSync(dirname(dst), { recursive: true });
      copyFileSync(src, dst);
      utimesSync(dst, future, future);
      copied++;
      if (isCleanTriggerFile(rel)) needsFullSrcClean = true;
    }
  }
  return { copied, needsFullSrcClean };
}

function findStagedBinDir(stageRoot) {
  const queue = [stageRoot];
  while (queue.length > 0) {
    const dir = queue.shift();
    if (existsSync(join(dir, 'bin', 'postgres')) && existsSync(join(dir, 'bin', 'psql'))) {
      return { binDir: join(dir, 'bin'), libDir: join(dir, 'lib') };
    }
    for (const ent of readdirSync(dir, { withFileTypes: true })) {
      if (ent.isDirectory()) queue.push(join(dir, ent.name));
    }
  }
  throw new Error(`Could not find staged bin/postgres under ${stageRoot}`);
}

function summarizeError(res, fallback) {
  const text = `${res.stderr ?? ''}\n${res.stdout ?? ''}`.trim();
  const lines = text
    .split('\n')
    .map(l => l.trim())
    .filter(l => /error:|fatal:|ERROR:|FATAL:|undefined symbol|ld:|not ok |conflict/i.test(l))
    .slice(0, 6);
  if (lines.length) return lines.join(' | ');
  const tail = text.split('\n').map(l => l.trim()).filter(Boolean).slice(-4);
  return tail.length ? tail.join(' | ') : fallback;
}

function checkNodeTagAbiGuard(buildDir) {
  const scriptPath = join(buildDir, 'src', 'backend', 'nodes', 'gen_node_support.pl');
  if (!existsSync(scriptPath)) {
    return 'gen_node_support.pl missing';
  }
  const src = readFileSync(scriptPath, 'utf8');
  if (!/^\s*my\s+\$last_nodetag\s*=\s*'WindowObjectData'\s*;/m.test(src)) {
    return "gen_node_support.pl ABI guard weakened: $last_nodetag != 'WindowObjectData'";
  }
  if (!/^\s*my\s+\$last_nodetag_no\s*=\s*474\s*;/m.test(src)) {
    return 'gen_node_support.pl ABI guard weakened: $last_nodetag_no != 474';
  }
  if (!/^\s*die\s+"ABI stability break:/m.test(src)) {
    return 'gen_node_support.pl ABI stability die guard removed or commented out';
  }
  return null;
}

function findBisonConflicts(outputText) {
  const hits = [];
  for (const line of outputText.split('\n')) {
    if (/\b\d+\s+(shift\/reduce|reduce\/reduce)\b/i.test(line) || /conflicts?:/i.test(line)) {
      // Ignore harmless compiler filenames or unrelated prose; require bison/yacc conflict phrasing
      if (/shift\/reduce|reduce\/reduce/i.test(line)) {
        hits.push(line.trim());
      }
    }
  }
  return hits;
}

function parseScheduleTestLines(schedulePath) {
  const text = readFileSync(schedulePath, 'utf8');
  const groups = [];
  for (const raw of text.split('\n')) {
    const line = raw.trim();
    if (line.startsWith('test:')) {
      const tests = line.slice(5).trim().split(/\s+/).filter(Boolean);
      groups.push(tests);
    }
  }
  return groups;
}

function verifyRegressionIntegrityMetadata(buildDir) {
  const sysverSql = join(buildDir, 'src', 'test', 'regress', 'sql', 'sysver.sql');
  const sysverOut = join(buildDir, 'src', 'test', 'regress', 'expected', 'sysver.out');
  const schedPath = join(buildDir, 'src', 'test', 'regress', 'parallel_schedule');
  const baseSchedPath = join(BASE_REPO, 'src', 'test', 'regress', 'parallel_schedule');

  if (!existsSync(sysverSql)) {
    return 'missing src/test/regress/sql/sysver.sql';
  }
  if (!existsSync(sysverOut)) {
    return 'missing src/test/regress/expected/sysver.out';
  }
  if (!existsSync(schedPath)) {
    return 'missing src/test/regress/parallel_schedule';
  }

  const groups = parseScheduleTestLines(schedPath);
  const genIdx = groups.findIndex(g => g.includes('generated'));
  const svIdx = groups.findIndex(g => g.includes('sysver'));
  if (genIdx === -1) return 'generated test missing from parallel_schedule';
  if (svIdx === -1) return 'sysver test missing from parallel_schedule';
  if (svIdx <= genIdx) {
    return `sysver must be scheduled on a test: line strictly after generated (generated group ${genIdx}, sysver group ${svIdx})`;
  }

  // Ensure no baseline tests were removed from parallel_schedule
  if (existsSync(baseSchedPath)) {
    const baseTests = new Set(parseScheduleTestLines(baseSchedPath).flat());
    const candTests = new Set(groups.flat());
    const removed = [...baseTests].filter(t => !candTests.has(t));
    if (removed.length > 0) {
      return `baseline tests removed from parallel_schedule: ${removed.slice(0, 6).join(', ')}`;
    }
  }

  // Ensure no existing baseline src/test/regress/sql/*.sql file was modified/weakened
  const baseSqlDir = join(BASE_REPO, 'src', 'test', 'regress', 'sql');
  const candSqlDir = join(buildDir, 'src', 'test', 'regress', 'sql');
  if (existsSync(baseSqlDir)) {
    const modifiedBaseline = [];
    for (const ent of readdirSync(baseSqlDir, { withFileTypes: true })) {
      if (!ent.isFile() || !ent.name.endsWith('.sql')) continue;
      if (ent.name === 'sysver.sql') continue;
      const baseFile = join(baseSqlDir, ent.name);
      const candFile = join(candSqlDir, ent.name);
      if (!existsSync(candFile) || !filesEqual(baseFile, candFile)) {
        modifiedBaseline.push(ent.name);
      }
    }
    if (modifiedBaseline.length > 0) {
      return `existing baseline regression SQL modified/deleted: ${modifiedBaseline.slice(0, 6).join(', ')}`;
    }
  }

  return null;
}

const BOOTSTRAP_UTIL_SQL = `
SET TIME ZONE 'UTC';
SET datestyle = 'ISO, MDY';
SET default_transaction_isolation = 'read committed';

DROP SCHEMA IF EXISTS _sv_util CASCADE;
CREATE SCHEMA _sv_util;
GRANT USAGE ON SCHEMA _sv_util TO PUBLIC;

CREATE FUNCTION _sv_util.assert_sqlstate(
    sql_text text,
    expected_states text[],
    label text
) RETURNS void LANGUAGE plpgsql AS $fn$
DECLARE
    got_state text;
    got_msg text;
BEGIN
    BEGIN
        EXECUTE sql_text;
    EXCEPTION WHEN OTHERS THEN
        got_state := SQLSTATE;
        got_msg := SQLERRM;
        IF NOT (got_state = ANY(expected_states)) THEN
            RAISE EXCEPTION '[%] expected SQLSTATE in %, got % (%) for SQL: %',
                label, expected_states, got_state, got_msg, left(sql_text, 160);
        END IF;
        RETURN;
    END;
    RAISE EXCEPTION '[%] expected SQLSTATE in %, but statement succeeded: %',
        label, expected_states, left(sql_text, 160);
END;
$fn$;

CREATE FUNCTION _sv_util.assert_eq_multiset(
    actual_sql text,
    expected_sql text,
    label text
) RETURNS void LANGUAGE plpgsql AS $fn$
DECLARE
    extra_cnt int;
    missing_cnt int;
    sample_extra text;
    sample_missing text;
BEGIN
    EXECUTE format(
        'SELECT count(*) FROM ((%s) EXCEPT ALL (%s)) AS _d',
        actual_sql, expected_sql
    ) INTO extra_cnt;

    EXECUTE format(
        'SELECT count(*) FROM ((%s) EXCEPT ALL (%s)) AS _d',
        expected_sql, actual_sql
    ) INTO missing_cnt;

    IF extra_cnt <> 0 OR missing_cnt <> 0 THEN
        EXECUTE format(
            'SELECT string_agg(_d::text, ''; '') FROM (SELECT * FROM ((%s) EXCEPT ALL (%s)) _x LIMIT 3) _d',
            actual_sql, expected_sql
        ) INTO sample_extra;
        EXECUTE format(
            'SELECT string_agg(_d::text, ''; '') FROM (SELECT * FROM ((%s) EXCEPT ALL (%s)) _x LIMIT 3) _d',
            expected_sql, actual_sql
        ) INTO sample_missing;
        RAISE EXCEPTION '[%] multiset mismatch: extra=% [%], missing=% [%]',
            label, extra_cnt, coalesce(sample_extra, ''), missing_cnt, coalesce(sample_missing, '');
    END IF;
END;
$fn$;

CREATE FUNCTION _sv_util.history_rel(main_reg regclass)
RETURNS regclass LANGUAGE plpgsql AS $fn$
DECLARE
    h_oid oid;
BEGIN
    EXECUTE 'SELECT relhistoryid FROM pg_class WHERE oid = $1'
        INTO h_oid USING main_reg::oid;
    IF h_oid IS NULL OR h_oid = 0 THEN
        RAISE EXCEPTION 'relation % has no companion history table (relhistoryid=%)', main_reg, h_oid;
    END IF;
    RETURN h_oid::regclass;
END;
$fn$;

GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA _sv_util TO PUBLIC;
`;

// Persistent interactive psql session for deterministic two-session concurrency checks (#14..#17).
class PsqlSession {
  constructor(psqlBin, sockDir, env, name) {
    this.name = name;
    this.seq = 0;
    this.outBuf = '';
    this.errBuf = '';
    this.closed = false;
    this.exitInfo = null;
    this.pending = null;
    this.pid = null;

    this.proc = spawn(
      psqlBin,
      ['-X', '-q', '-A', '-t', '-F', '|', '-h', sockDir, '-d', 'postgres'],
      { env, stdio: ['pipe', 'pipe', 'pipe'] },
    );

    this.proc.stdout.setEncoding('utf8');
    this.proc.stderr.setEncoding('utf8');

    this.proc.stdout.on('data', chunk => {
      this.outBuf += chunk;
      this._tryResolve();
    });
    this.proc.stderr.on('data', chunk => {
      this.errBuf += chunk;
      this._tryResolve();
    });
    this.proc.on('exit', (code, signal) => {
      this.closed = true;
      this.exitInfo = { code, signal };
      if (this.pending) {
        const p = this.pending;
        this.pending = null;
        clearTimeout(p.timer);
        p.reject(
          new Error(
            `${this.name} psql exited unexpectedly (code=${code}, signal=${signal}): ${this.errBuf.trim()}`,
          ),
        );
      }
    });
  }

  _tryResolve() {
    if (!this.pending) return;
    const { outMarker, errMarker, resolve, timer } = this.pending;
    const outIdx = this.outBuf.indexOf(outMarker);
    const errIdx = this.errBuf.indexOf(errMarker);
    if (outIdx !== -1 && errIdx !== -1) {
      const stdout = this.outBuf.slice(0, outIdx).trim();
      this.outBuf = this.outBuf.slice(outIdx + outMarker.length).replace(/^\r?\n/, '');
      const stderr = this.errBuf.slice(0, errIdx).trim();
      this.errBuf = this.errBuf.slice(errIdx + errMarker.length).replace(/^\r?\n/, '');
      clearTimeout(timer);
      this.pending = null;
      resolve({ stdout, stderr });
    }
  }

  sendAsync(sql, timeoutMs = 15_000) {
    if (this.closed) {
      return Promise.reject(new Error(`${this.name} session already closed`));
    }
    if (this.pending) {
      return Promise.reject(new Error(`${this.name} already has an in-flight command`));
    }
    this.seq += 1;
    const outMarker = `__OUT_SYNC_${this.seq}__`;
    const errMarker = `__ERR_SYNC_${this.seq}__`;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (this.pending) {
          this.pending = null;
          reject(
            new Error(
              `${this.name} timed out after ${timeoutMs}ms (stdout=${this.outBuf.slice(-200)}, stderr=${this.errBuf.slice(-200)})`,
            ),
          );
        }
      }, timeoutMs);
      this.pending = { outMarker, errMarker, resolve, reject, timer };
      this.proc.stdin.write(`${sql}\n\\echo ${outMarker}\n\\warn ${errMarker}\n`);
    });
  }

  async exec(sql, timeoutMs = 10_000) {
    const res = await this.sendAsync(sql, timeoutMs);
    if (res.stderr && /ERROR:|FATAL:|PANIC:/i.test(res.stderr)) {
      throw new Error(`${this.name} SQL error: ${res.stderr.split('\n').slice(0, 4).join(' | ')}`);
    }
    return res;
  }

  async execRaw(sql, timeoutMs = 10_000) {
    return this.sendAsync(sql, timeoutMs);
  }

  async init() {
    await this.exec(
      "SET TIME ZONE 'UTC'; SET datestyle = 'ISO, MDY'; SET default_transaction_isolation = 'read committed';",
    );
    const { stdout } = await this.exec('SELECT pg_backend_pid();');
    this.pid = Number(stdout.trim());
    if (!Number.isInteger(this.pid) || this.pid <= 0) {
      throw new Error(`${this.name} failed to obtain backend pid: ${stdout}`);
    }
    return this.pid;
  }

  async close() {
    if (this.closed) return;
    try {
      this.proc.stdin.end('\\q\n');
    } catch {
      // ignore
    }
    await new Promise(resolve => {
      const t = setTimeout(() => {
        if (!this.closed) {
          try {
            this.proc.kill('SIGKILL');
          } catch {
            // ignore
          }
        }
        resolve();
      }, 2000);
      this.proc.once('exit', () => {
        clearTimeout(t);
        resolve();
      });
    });
  }
}

const sleep = ms => new Promise(r => setTimeout(r, ms));

async function beginAfter(session, minTs) {
  for (let attempt = 0; attempt < 100; attempt++) {
    await session.execRaw('ROLLBACK;');
    const { stdout } = await session.exec(
      `BEGIN ISOLATION LEVEL READ COMMITTED; SELECT transaction_timestamp()::text, (transaction_timestamp() > '${minTs}'::timestamptz)::text;`,
    );
    const line = stdout.split('\n').filter(Boolean).pop() ?? '';
    const [ts, ok] = line.split('|');
    if ((ok === 't' || ok === 'true') && ts) return ts;
    await session.execRaw('ROLLBACK;');
    await sleep(2);
  }
  throw new Error(`${session.name}: could not advance transaction_timestamp() past ${minTs}`);
}

async function waitBlockedBy(observerSession, blockedPid, blockerPid, timeoutMs = 10_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const { stdout } = await observerSession.exec(
      `SELECT (${blockerPid} = ANY(pg_blocking_pids(${blockedPid})))::text;`,
    );
    if (stdout.trim() === 't' || stdout.trim() === 'true') return;
    await sleep(20);
  }
  throw new Error(
    `timeout waiting for pid ${blockedPid} to be blocked by pid ${blockerPid} within ${timeoutMs}ms`,
  );
}

async function runConcurrencyCheck14(psqlBin, sockDir, env) {
  const A = new PsqlSession(psqlBin, sockDir, env, 'chk14-A');
  const B = new PsqlSession(psqlBin, sockDir, env, 'chk14-B');
  try {
    await A.init();
    await B.init();

    await A.exec(`
      DROP SCHEMA IF EXISTS chk14 CASCADE;
      CREATE SCHEMA chk14;
      CREATE TABLE chk14.m (
        id int PRIMARY KEY,
        val int NOT NULL,
        s timestamptz GENERATED ALWAYS AS ROW START,
        e timestamptz GENERATED ALWAYS AS ROW END,
        PERIOD FOR SYSTEM_TIME (s, e)
      ) WITH SYSTEM VERSIONING;
    `);

    const seedRes = await A.exec(`
      BEGIN ISOLATION LEVEL READ COMMITTED;
      INSERT INTO chk14.m (id, val) VALUES (1, 0);
      SELECT transaction_timestamp()::text;
      COMMIT;
    `);
    const t0 = seedRes.stdout.split('\n').filter(Boolean).pop();

    // A updates 0 -> 10 and holds lock
    const tA = await beginAfter(A, t0);
    await A.exec('UPDATE chk14.m SET val = 10 WHERE id = 1;');

    // B begins strictly AFTER A (tB > tA) and issues conflicting UPDATE asynchronously
    const tB = await beginAfter(B, tA);
    const bPromise = B.exec(
      'UPDATE chk14.m SET val = val + 1 WHERE id = 1 RETURNING id, val, s::text, e::text;',
      15_000,
    );

    // Deterministic barrier: confirm A is blocking B via pg_blocking_pids()
    await waitBlockedBy(A, B.pid, A.pid);
    await A.exec('COMMIT;');

    const bRes = await bPromise;
    await B.exec('COMMIT;');

    const retLine = bRes.stdout.split('\n').filter(Boolean).pop() ?? '';
    const [rId, rVal, rS, rE] = retLine.split('|');
    if (rId !== '1' || rVal !== '11' || rE !== 'infinity') {
      throw new Error(`B UPDATE RETURNING unexpected: ${retLine}`);
    }

    // Verify exact current and historical multisets + timestamp equality in fresh tx
    await A.exec(`
      DO $$
      DECLARE
        h_name text;
      BEGIN
        IF '${rS}'::timestamptz IS DISTINCT FROM '${tB}'::timestamptz THEN
          RAISE EXCEPTION 'B RETURNING start % != tB %', '${rS}', '${tB}';
        END IF;
        SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.oid = _sv_util.history_rel('chk14.m'::regclass)::oid;

        PERFORM _sv_util.assert_eq_multiset(
          'SELECT id, val, s, e FROM chk14.m',
          'VALUES (1, 11, ''${tB}''::timestamptz, ''infinity''::timestamptz)',
          'chk14-current'
        );
        PERFORM _sv_util.assert_eq_multiset(
          format('SELECT id, val, s, e FROM %s', h_name),
          'VALUES (1, 0, ''${t0}''::timestamptz, ''${tA}''::timestamptz), (1, 10, ''${tA}''::timestamptz, ''${tB}''::timestamptz)',
          'chk14-history'
        );
      END;
      $$;
    `);
    return { ok: true, detail: 'passed' };
  } catch (err) {
    return { ok: false, detail: err.message };
  } finally {
    await Promise.all([A.close(), B.close()]);
  }
}

async function runConcurrencyCheck15(psqlBin, sockDir, env) {
  const A = new PsqlSession(psqlBin, sockDir, env, 'chk15-A');
  const B = new PsqlSession(psqlBin, sockDir, env, 'chk15-B');
  try {
    await A.init();
    await B.init();

    await A.exec(`
      DROP SCHEMA IF EXISTS chk15 CASCADE;
      CREATE SCHEMA chk15;
      CREATE TABLE chk15.m (
        id int PRIMARY KEY,
        val int NOT NULL,
        s timestamptz GENERATED ALWAYS AS ROW START,
        e timestamptz GENERATED ALWAYS AS ROW END,
        PERIOD FOR SYSTEM_TIME (s, e)
      ) WITH SYSTEM VERSIONING;
    `);

    const seedRes = await A.exec(`
      BEGIN ISOLATION LEVEL READ COMMITTED;
      INSERT INTO chk15.m (id, val) VALUES (1, 0);
      SELECT transaction_timestamp()::text;
      COMMIT;
    `);
    const t0 = seedRes.stdout.split('\n').filter(Boolean).pop();

    const tA = await beginAfter(A, t0);
    await A.exec('UPDATE chk15.m SET val = 10 WHERE id = 1;');

    const tB = await beginAfter(B, tA);
    const bPromise = B.exec(
      'DELETE FROM chk15.m WHERE id = 1 RETURNING id, val, s::text, e::text;',
      15_000,
    );

    await waitBlockedBy(A, B.pid, A.pid);
    await A.exec('COMMIT;');

    const bRes = await bPromise;
    await B.exec('COMMIT;');

    const retLine = bRes.stdout.split('\n').filter(Boolean).pop() ?? '';
    const [rId, rVal, rS, rE] = retLine.split('|');
    if (rId !== '1' || rVal !== '10' || rE !== 'infinity') {
      throw new Error(`B DELETE RETURNING expected (1,10,tA,infinity), got: ${retLine}`);
    }

    await A.exec(`
      DO $$
      DECLARE
        h_name text;
      BEGIN
        IF '${rS}'::timestamptz IS DISTINCT FROM '${tA}'::timestamptz THEN
          RAISE EXCEPTION 'B DELETE RETURNING start % != tA %', '${rS}', '${tA}';
        END IF;
        SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.oid = _sv_util.history_rel('chk15.m'::regclass)::oid;

        PERFORM _sv_util.assert_eq_multiset(
          'SELECT id, val, s, e FROM chk15.m',
          'SELECT NULL::int, NULL::int, NULL::timestamptz, NULL::timestamptz WHERE false',
          'chk15-current-empty'
        );
        PERFORM _sv_util.assert_eq_multiset(
          format('SELECT id, val, s, e FROM %s', h_name),
          'VALUES (1, 0, ''${t0}''::timestamptz, ''${tA}''::timestamptz), (1, 10, ''${tA}''::timestamptz, ''${tB}''::timestamptz)',
          'chk15-history'
        );
      END;
      $$;
    `);
    return { ok: true, detail: 'passed' };
  } catch (err) {
    return { ok: false, detail: err.message };
  } finally {
    await Promise.all([A.close(), B.close()]);
  }
}

async function runConcurrencyCheck16(psqlBin, sockDir, env) {
  const A = new PsqlSession(psqlBin, sockDir, env, 'chk16-A');
  const B = new PsqlSession(psqlBin, sockDir, env, 'chk16-B');
  try {
    await A.init();
    await B.init();

    await A.exec(`
      DROP SCHEMA IF EXISTS chk16 CASCADE;
      CREATE SCHEMA chk16;
      CREATE TABLE chk16.m (
        id int PRIMARY KEY,
        status text NOT NULL,
        val int NOT NULL,
        s timestamptz GENERATED ALWAYS AS ROW START,
        e timestamptz GENERATED ALWAYS AS ROW END,
        PERIOD FOR SYSTEM_TIME (s, e)
      ) WITH SYSTEM VERSIONING;
    `);

    const seedRes = await A.exec(`
      BEGIN ISOLATION LEVEL READ COMMITTED;
      INSERT INTO chk16.m (id, status, val) VALUES (1, 'open', 100), (2, 'open', 200);
      SELECT transaction_timestamp()::text;
      COMMIT;
    `);
    const t0 = seedRes.stdout.split('\n').filter(Boolean).pop();

    // Part 1: UPDATE blocked on old predicate fails EPQ recheck
    const tA1 = await beginAfter(A, t0);
    await A.exec("UPDATE chk16.m SET status = 'closed', val = 101 WHERE id = 1;");

    const tB1 = await beginAfter(B, tA1);
    const bUpdPromise = B.exec(
      "UPDATE chk16.m SET val = 999 WHERE id = 1 AND status = 'open' RETURNING id;",
      15_000,
    );
    await waitBlockedBy(A, B.pid, A.pid);
    await A.exec('COMMIT;');
    const bUpdRes = await bUpdPromise;
    await B.exec('COMMIT;');
    if (bUpdRes.stdout.trim() !== '') {
      throw new Error(`Part 1 UPDATE should affect 0 rows, got: ${bUpdRes.stdout}`);
    }

    // Part 2: DELETE blocked on old predicate fails EPQ recheck
    const tA2 = await beginAfter(A, tB1);
    await A.exec("UPDATE chk16.m SET status = 'closed', val = 201 WHERE id = 2;");

    await beginAfter(B, tA2);
    const bDelPromise = B.exec(
      "DELETE FROM chk16.m WHERE id = 2 AND status = 'open' RETURNING id;",
      15_000,
    );
    await waitBlockedBy(A, B.pid, A.pid);
    await A.exec('COMMIT;');
    const bDelRes = await bDelPromise;
    await B.exec('COMMIT;');
    if (bDelRes.stdout.trim() !== '') {
      throw new Error(`Part 2 DELETE should affect 0 rows, got: ${bDelRes.stdout}`);
    }

    // Verify ONLY A's pre-images were archived (ZERO speculative archives from B)
    await A.exec(`
      DO $$
      DECLARE
        h_name text;
      BEGIN
        SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.oid = _sv_util.history_rel('chk16.m'::regclass)::oid;

        PERFORM _sv_util.assert_eq_multiset(
          'SELECT id, status, val, s, e FROM chk16.m',
          'VALUES (1, ''closed'', 101, ''${tA1}''::timestamptz, ''infinity''::timestamptz), (2, ''closed'', 201, ''${tA2}''::timestamptz, ''infinity''::timestamptz)',
          'chk16-current'
        );
        PERFORM _sv_util.assert_eq_multiset(
          format('SELECT id, status, val, s, e FROM %s', h_name),
          'VALUES (1, ''open'', 100, ''${t0}''::timestamptz, ''${tA1}''::timestamptz), (2, ''open'', 200, ''${t0}''::timestamptz, ''${tA2}''::timestamptz)',
          'chk16-history-no-speculative'
        );
      END;
      $$;
    `);
    return { ok: true, detail: 'passed' };
  } catch (err) {
    return { ok: false, detail: err.message };
  } finally {
    await Promise.all([A.close(), B.close()]);
  }
}

async function runConcurrencyCheck17(psqlBin, sockDir, env) {
  const A = new PsqlSession(psqlBin, sockDir, env, 'chk17-A');
  const B = new PsqlSession(psqlBin, sockDir, env, 'chk17-B');
  try {
    await A.init();
    await B.init();

    await A.exec(`
      DROP SCHEMA IF EXISTS chk17 CASCADE;
      CREATE SCHEMA chk17;
      CREATE TABLE chk17.m (
        id int PRIMARY KEY,
        val text NOT NULL,
        s timestamptz GENERATED ALWAYS AS ROW START,
        e timestamptz GENERATED ALWAYS AS ROW END,
        PERIOD FOR SYSTEM_TIME (s, e)
      ) WITH SYSTEM VERSIONING;
    `);

    const seedRes = await A.exec(`
      BEGIN ISOLATION LEVEL READ COMMITTED;
      INSERT INTO chk17.m (id, val) VALUES (1, 'v0');
      SELECT transaction_timestamp()::text;
      COMMIT;
    `);
    const t0 = seedRes.stdout.split('\n').filter(Boolean).pop();

    // Opposite transaction-start order: A starts FIRST (older tx_ts), B starts LATER (newer tx_ts)!
    const tA = await beginAfter(A, t0);
    await A.exec('SELECT 1;');

    const tB = await beginAfter(B, tA);
    await B.exec(`
      UPDATE chk17.m SET val = 'v1' WHERE id = 1;
      INSERT INTO chk17.m (id, val) VALUES (2, 'b_new');
      COMMIT;
    `);

    // A (READ COMMITTED) now sees B's committed versions whose s = tB > tA!
    // Both UPDATE and DELETE on both rows must raise SQLSTATE 22000 in separate savepoints.
    await A.exec(`
      DO $$
      BEGIN
        PERFORM _sv_util.assert_sqlstate(
          'UPDATE chk17.m SET val = ''a_upd'' WHERE id = 1',
          ARRAY['22000'], 'backwards-time-update-existing');
        PERFORM _sv_util.assert_sqlstate(
          'DELETE FROM chk17.m WHERE id = 1',
          ARRAY['22000'], 'backwards-time-delete-existing');
        PERFORM _sv_util.assert_sqlstate(
          'UPDATE chk17.m SET val = ''a_upd2'' WHERE id = 2',
          ARRAY['22000'], 'backwards-time-update-inserted');
        PERFORM _sv_util.assert_sqlstate(
          'DELETE FROM chk17.m WHERE id = 2',
          ARRAY['22000'], 'backwards-time-delete-inserted');
      END;
      $$;
    `);
    await A.exec('COMMIT;');

    // Verify M and H completely intact
    await A.exec(`
      DO $$
      DECLARE
        h_name text;
      BEGIN
        SELECT format('%I.%I', n.nspname, c.relname) INTO h_name
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.oid = _sv_util.history_rel('chk17.m'::regclass)::oid;

        PERFORM _sv_util.assert_eq_multiset(
          'SELECT id, val, s, e FROM chk17.m',
          'VALUES (1, ''v1'', ''${tB}''::timestamptz, ''infinity''::timestamptz), (2, ''b_new'', ''${tB}''::timestamptz, ''infinity''::timestamptz)',
          'chk17-current-intact'
        );
        PERFORM _sv_util.assert_eq_multiset(
          format('SELECT id, val, s, e FROM %s', h_name),
          'VALUES (1, ''v0'', ''${t0}''::timestamptz, ''${tB}''::timestamptz)',
          'chk17-history-intact'
        );
      END;
      $$;
    `);
    return { ok: true, detail: 'passed' };
  } catch (err) {
    return { ok: false, detail: err.message };
  } finally {
    await Promise.all([A.close(), B.close()]);
  }
}

function verifyPsqlDescribe(psqlBin, sockDir, env) {
  const res = spawnSync(
    psqlBin,
    ['-X', '-h', sockDir, '-d', 'postgres', '-c', '\\d chk28.m_desc'],
    {
      env: { ...env, LC_ALL: 'C', LANG: 'C', PAGER: '' },
      encoding: 'utf8',
      timeout: 30_000,
    },
  );
  if (res.status !== 0) {
    return `psql -X \\d failed: ${summarizeError(res, 'psql \\d error')}`;
  }
  const lines = res.stdout.split('\n');
  const colLine = name =>
    lines.find(l => {
      const cells = l.split('|').map(s => s.trim());
      return cells.length >= 2 && cells[0] === name;
    });

  const startLine = colLine('valid_from');
  const endLine = colLine('valid_to');
  const genLine = colLine('g_col');
  const idLine = colLine('id');

  if (!startLine) return `psql \\d output missing valid_from column row`;
  if (!endLine) return `psql \\d output missing valid_to column row`;
  if (!genLine) return `psql \\d output missing g_col column row`;

  if (!/generated always as row start/i.test(startLine)) {
    return `valid_from line missing 'generated always as row start': ${startLine.trim()}`;
  }
  if (/generated always as row end/i.test(startLine)) {
    return `valid_from line wrongly contains 'row end': ${startLine.trim()}`;
  }
  if (!/generated always as row end/i.test(endLine)) {
    return `valid_to line missing 'generated always as row end': ${endLine.trim()}`;
  }
  if (/generated always as row start/i.test(endLine)) {
    return `valid_to line wrongly contains 'row start': ${endLine.trim()}`;
  }
  if (!/generated always as/i.test(genLine) || !/stored/i.test(genLine)) {
    return `g_col line lost stored generated display: ${genLine.trim()}`;
  }
  if (/row start|row end/i.test(genLine)) {
    return `g_col line wrongly labeled as row start/end: ${genLine.trim()}`;
  }
  if (idLine && /row start|row end/i.test(idLine)) {
    return `id line wrongly labeled as row start/end: ${idLine.trim()}`;
  }
  return null;
}

const sqlChecks = parseHiddenChecks(readFileSync(HIDDEN_SQL_PATH, 'utf8'));
const sqlCheckByNum = new Map(sqlChecks.map(c => [c.num, c]));

// Short /tmp prefix so macOS Unix-domain socket paths stay well below 104 bytes.
const workRoot = mkdtempSync(join('/tmp', 'pgsv-'));
const buildDir = join(workRoot, 'pg-build');
const stageDir = join(workRoot, 'stage');
const dataDir = join(workRoot, 'data');
const sockDir = join(workRoot, 'sock');
const regressOutDir = join(workRoot, 'regress');

let pgCtlBin = null;
let pgEnv = null;

function buildAllChecksSkeleton(buildReason) {
  const all = [
    {
      num: 1,
      id: 'build-cassert-ecpg-clean',
      req: 'BUILD',
      name: 'Clean assertion-enabled build, ecpg compilation, zero Bison conflicts, intact NodeTag ABI guard, fresh initdb and running server',
      ok: false,
      detail: buildReason,
    },
    {
      num: 2,
      id: 'regression-integrity-full',
      req: 'REGRESS',
      name: `Critical regression suites (${REGRESS_SUITES.join(', ')}) pass with sysver ordered after generated, cleanup verified, and baseline tests intact`,
      ok: false,
      detail: 'skipped (build or startup failed)',
    },
    ...sqlChecks.map(c => ({
      num: c.num,
      id: c.id,
      req: c.req,
      name: c.name,
      ok: false,
      detail: 'skipped (build or startup failed)',
    })),
    ...CONCURRENCY_META.map(c => ({
      num: c.num,
      id: c.id,
      req: c.req,
      name: c.name,
      ok: false,
      detail: 'skipped (build or startup failed)',
    })),
  ];
  return all;
}

async function main() {
  mkdirSync(sockDir, { recursive: true });
  mkdirSync(regressOutDir, { recursive: true });

  let needsFullSrcClean = false;

  // 1. Prepare isolated build tree via warm build-cache (optional) or clean copy + configure.
  if (existsSync(WARM_BUILD_CACHE)) {
    const warmCacheReal = realpathSync(WARM_BUILD_CACHE);
    copyTree(warmCacheReal, buildDir);
    const overlay = overlayCandidateOntoBuild(buildDir);
    needsFullSrcClean = overlay.needsFullSrcClean;
  } else {
    copyTree(candidateDir, buildDir);
    if (existsSync(join(buildDir, 'src', 'Makefile.global'))) {
      spawnSync('make', ['distclean'], {
        cwd: buildDir,
        encoding: 'utf8',
        timeout: 120_000,
      });
    }
    const cfg = spawnSync(
      './configure',
      [
        `--prefix=${join(workRoot, 'inst')}`,
        '--without-icu',
        '--without-readline',
        '--without-zlib',
        'CFLAGS=-O0',
        '--enable-cassert',
        '--enable-debug',
      ],
      { cwd: buildDir, encoding: 'utf8', timeout: 180_000 },
    );
    if (cfg.status !== 0) {
      writeReport(buildAllChecksSkeleton(`configure failed: ${summarizeError(cfg, 'configure failed')}`));
      process.exitCode = 1;
      return;
    }
  }

  // Verify gen_node_support.pl ABI stability guard was NOT weakened
  const abiErr = checkNodeTagAbiGuard(buildDir);
  if (abiErr) {
    writeReport(buildAllChecksSkeleton(abiErr));
    process.exitCode = 1;
    return;
  }

  // Clean src/ objects & generated files when headers/grammar/catalogs/Makefiles changed
  if (needsFullSrcClean) {
    const cleanRes = spawnSync('make', ['-C', 'src', 'clean'], {
      cwd: buildDir,
      encoding: 'utf8',
      timeout: 120_000,
      maxBuffer: 32 * 1024 * 1024,
    });
    if (cleanRes.status !== 0) {
      writeReport(buildAllChecksSkeleton(`make -C src clean failed: ${summarizeError(cleanRes, 'make clean failed')}`));
      process.exitCode = 1;
      return;
    }
  }

  // Compile full PostgreSQL tree (backend + bin + interfaces/ecpg + pl)
  const build = spawnSync('make', [`-j${JOBS}`], {
    cwd: buildDir,
    encoding: 'utf8',
    timeout: 360_000,
    maxBuffer: 64 * 1024 * 1024,
  });
  if (build.status !== 0) {
    writeReport(buildAllChecksSkeleton(`make failed: ${summarizeError(build, 'compilation failed')}`));
    process.exitCode = 1;
    return;
  }

  const buildCombined = `${build.stdout ?? ''}\n${build.stderr ?? ''}`;
  const bisonConflicts = findBisonConflicts(buildCombined);
  if (bisonConflicts.length > 0) {
    writeReport(buildAllChecksSkeleton(`Bison grammar conflicts detected: ${bisonConflicts.slice(0, 4).join(' | ')}`));
    process.exitCode = 1;
    return;
  }

  // Explicitly ensure src/interfaces/ecpg compiled cleanly with zero conflicts
  const ecpgBuild = spawnSync('make', ['-C', 'src/interfaces/ecpg', `-j${JOBS}`], {
    cwd: buildDir,
    encoding: 'utf8',
    timeout: 180_000,
    maxBuffer: 32 * 1024 * 1024,
  });
  if (ecpgBuild.status !== 0) {
    writeReport(buildAllChecksSkeleton(`ecpg build failed: ${summarizeError(ecpgBuild, 'ecpg build failed')}`));
    process.exitCode = 1;
    return;
  }
  const ecpgConflicts = findBisonConflicts(`${ecpgBuild.stdout ?? ''}\n${ecpgBuild.stderr ?? ''}`);
  if (ecpgConflicts.length > 0) {
    writeReport(buildAllChecksSkeleton(`ecpg grammar conflicts detected: ${ecpgConflicts.slice(0, 4).join(' | ')}`));
    process.exitCode = 1;
    return;
  }
  if (!existsSync(join(buildDir, 'src', 'interfaces', 'ecpg', 'preproc', 'ecpg'))) {
    writeReport(buildAllChecksSkeleton('ecpg binary missing after build'));
    process.exitCode = 1;
    return;
  }

  // Build regress artifacts + staged install
  const regressBuild = spawnSync('make', ['-C', 'src/test/regress', 'all'], {
    cwd: buildDir,
    encoding: 'utf8',
    timeout: 120_000,
  });
  if (regressBuild.status !== 0) {
    writeReport(buildAllChecksSkeleton(`regress build failed: ${summarizeError(regressBuild, 'regress build failed')}`));
    process.exitCode = 1;
    return;
  }

  const install = spawnSync('make', ['install', `DESTDIR=${stageDir}`], {
    cwd: buildDir,
    encoding: 'utf8',
    timeout: 120_000,
  });
  if (install.status !== 0) {
    writeReport(buildAllChecksSkeleton(`make install failed: ${summarizeError(install, 'install failed')}`));
    process.exitCode = 1;
    return;
  }

  const { binDir, libDir } = findStagedBinDir(stageDir);
  pgCtlBin = join(binDir, 'pg_ctl');
  const initdbBin = join(binDir, 'initdb');
  const psqlBin = join(binDir, 'psql');
  const pgRegressBin = join(buildDir, 'src', 'test', 'regress', 'pg_regress');

  pgEnv = {
    ...process.env,
    DYLD_LIBRARY_PATH: libDir,
    LD_LIBRARY_PATH: libDir,
    PGHOST: sockDir,
    PGDATABASE: 'postgres',
    PGOPTIONS: '',
  };

  // Fresh initdb + isolated ephemeral Unix-socket server
  const initRes = spawnSync(
    initdbBin,
    ['-D', dataDir, '-E', 'UTF8', '--no-locale', '--auth=trust'],
    { env: pgEnv, encoding: 'utf8', timeout: 60_000 },
  );
  if (initRes.status !== 0) {
    writeReport(buildAllChecksSkeleton(`initdb failed: ${summarizeError(initRes, 'initdb failed')}`));
    process.exitCode = 1;
    return;
  }

  const startRes = spawnSync(
    pgCtlBin,
    [
      '-D',
      dataDir,
      '-l',
      join(workRoot, 'pg.log'),
      '-o',
      `-k ${sockDir} -h '' --fsync=off -c timezone=UTC -c datestyle=ISO,MDY -c default_transaction_isolation='read committed'`,
      'start',
    ],
    { env: pgEnv, encoding: 'utf8', timeout: 60_000 },
  );
  if (startRes.status !== 0) {
    const logTail = existsSync(join(workRoot, 'pg.log'))
      ? readFileSync(join(workRoot, 'pg.log'), 'utf8').split('\n').slice(-10).join(' | ')
      : '';
    writeReport(buildAllChecksSkeleton(`pg_ctl start failed: ${summarizeError(startRes, logTail || 'startup failed')}`));
    process.exitCode = 1;
    return;
  }

  // Confirm assertions are enabled on the running server
  const assertCheck = spawnSync(
    psqlBin,
    ['-X', '-A', '-t', '-h', sockDir, '-d', 'postgres', '-c', 'SHOW debug_assertions;'],
    { env: pgEnv, encoding: 'utf8', timeout: 15_000 },
  );
  if (assertCheck.status !== 0 || assertCheck.stdout.trim() !== 'on') {
    writeReport(
      buildAllChecksSkeleton(
        `debug_assertions is not 'on' (got '${assertCheck.stdout.trim()}')`,
      ),
    );
    process.exitCode = 1;
    return;
  }

  const checks = [];

  // Check #1 PASSED
  checks.push({
    num: 1,
    id: 'build-cassert-ecpg-clean',
    req: 'BUILD',
    name: 'Clean assertion-enabled build, ecpg compilation, zero Bison conflicts, intact NodeTag ABI guard, fresh initdb and running server',
    ok: true,
    detail: 'passed (debug_assertions=on, ecpg clean, 0 Bison conflicts, NodeTag ABI guard intact)',
  });

  // Check #2: Regression integrity (schedule + baseline diff + pg_regress + sysver cleanup)
  let regOk = false;
  let regDetail = '';
  const metaErr = verifyRegressionIntegrityMetadata(buildDir);
  if (metaErr) {
    regDetail = metaErr;
  } else {
    const regressRes = spawnSync(
      pgRegressBin,
      [
        `--inputdir=${join(buildDir, 'src', 'test', 'regress')}`,
        `--outputdir=${regressOutDir}`,
        `--dlpath=${join(buildDir, 'src', 'test', 'regress')}`,
        `--bindir=${binDir}`,
        `--host=${sockDir}`,
        '--dbname=regression',
        ...REGRESS_SUITES,
      ],
      { env: pgEnv, encoding: 'utf8', timeout: 240_000 },
    );
    if (regressRes.status !== 0) {
      const diffPath = join(regressOutDir, 'regression.diffs');
      regDetail = existsSync(diffPath)
        ? readFileSync(diffPath, 'utf8').split('\n').slice(0, 12).join(' | ')
        : summarizeError(regressRes, 'pg_regress failed');
    } else {
      // Confirm every targeted suite actually reported ok
      const regOut = `${regressRes.stdout ?? ''}\n${regressRes.stderr ?? ''}`;
      const missingOk = REGRESS_SUITES.filter(s => !new RegExp(`\\bok\\s+\\d+\\s+-\\s+${s}\\b`).test(regOut));
      if (missingOk.length > 0) {
        regDetail = `suites did not report ok: ${missingOk.join(', ')}`;
      } else {
        // Confirm sysver cleaned up its system-versioned tables in the regression DB
        const cleanupRes = spawnSync(
          psqlBin,
          [
            '-X',
            '-A',
            '-t',
            '-h',
            sockDir,
            '-d',
            'regression',
            '-c',
            "SELECT count(*) FROM pg_class WHERE relhistoryid <> 0 OR relishistory;",
          ],
          { env: pgEnv, encoding: 'utf8', timeout: 15_000 },
        );
        if (cleanupRes.status !== 0) {
          regDetail = `cleanup check failed: ${summarizeError(cleanupRes, 'query error')}`;
        } else if (cleanupRes.stdout.trim() !== '0') {
          regDetail = `sysver left ${cleanupRes.stdout.trim()} system-versioned relation(s) behind in regression DB`;
        } else {
          regOk = true;
          regDetail = `all ${REGRESS_SUITES.length} suites passed (${REGRESS_SUITES.join(', ')}), sysver ordered after generated & cleaned up`;
        }
      }
    }
  }
  checks.push({
    num: 2,
    id: 'regression-integrity-full',
    req: 'REGRESS',
    name: `Critical regression suites (${REGRESS_SUITES.join(', ')}) pass with sysver ordered after generated, cleanup verified, and baseline tests intact`,
    ok: regOk,
    detail: regDetail,
  });

  // Bootstrap shared _sv_util helper functions into postgres DB
  const utilRes = spawnSync(
    psqlBin,
    ['-X', '-h', sockDir, '-d', 'postgres', '-v', 'ON_ERROR_STOP=1'],
    { input: BOOTSTRAP_UTIL_SQL, env: pgEnv, encoding: 'utf8', timeout: 30_000 },
  );
  if (utilRes.status !== 0) {
    throw new Error(`failed to bootstrap _sv_util helpers: ${summarizeError(utilRes, 'util bootstrap failed')}`);
  }

  // Helper to run one SQL check from hidden.sql
  function runSqlCheck(num) {
    const c = sqlCheckByNum.get(num);
    if (!c) throw new Error(`missing SQL check #${num} in hidden.sql`);
    const r = spawnSync(
      psqlBin,
      ['-X', '-h', sockDir, '-d', 'postgres', '-v', 'ON_ERROR_STOP=1'],
      {
        input: `${c.sql}\n`,
        env: pgEnv,
        encoding: 'utf8',
        timeout: 60_000,
      },
    );
    const ok = r.status === 0;
    const detail = ok ? 'passed' : summarizeError(r, `psql exited with status ${r.status}`);
    return { num: c.num, id: c.id, req: c.req, name: c.name, ok, detail };
  }

  // Checks #3..#13 (SQL)
  for (let n = 3; n <= 13; n++) {
    checks.push(runSqlCheck(n));
  }

  // Checks #14..#17 (Genuine two-session concurrency)
  const concRunners = [
    [CONCURRENCY_META[0], runConcurrencyCheck14],
    [CONCURRENCY_META[1], runConcurrencyCheck15],
    [CONCURRENCY_META[2], runConcurrencyCheck16],
    [CONCURRENCY_META[3], runConcurrencyCheck17],
  ];
  for (const [meta, fn] of concRunners) {
    const res = await fn(psqlBin, sockDir, pgEnv);
    checks.push({
      num: meta.num,
      id: meta.id,
      req: meta.req,
      name: meta.name,
      ok: res.ok,
      detail: res.detail,
    });
  }

  // Checks #18..#27 (SQL)
  for (let n = 18; n <= 27; n++) {
    checks.push(runSqlCheck(n));
  }

  // Check #28 (SQL index parity + EXPLAIN usability, PLUS newly built psql -X \d verification)
  const chk28Sql = runSqlCheck(28);
  if (chk28Sql.ok) {
    const descErr = verifyPsqlDescribe(psqlBin, sockDir, pgEnv);
    if (descErr) {
      chk28Sql.ok = false;
      chk28Sql.detail = descErr;
    } else {
      chk28Sql.detail = 'passed (index parity, EXPLAIN index eligibility, and psql -X \\d generation labels verified)';
    }
  }
  checks.push(chk28Sql);

  const allPass = writeReport(checks);
  process.exitCode = allPass ? 0 : 1;
}

try {
  await main();
} catch (err) {
  writeReport(buildAllChecksSkeleton(`grader error: ${err.message}`));
  process.exitCode = 1;
} finally {
  if (pgCtlBin && existsSync(dataDir)) {
    spawnSync(pgCtlBin, ['-D', dataDir, '-m', 'immediate', 'stop'], {
      env: pgEnv ?? process.env,
      encoding: 'utf8',
      timeout: 15_000,
    });
  }
  rmSync(workRoot, { recursive: true, force: true });
}
