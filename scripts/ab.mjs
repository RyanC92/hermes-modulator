#!/usr/bin/env node
// Standalone, reproducible A/B evaluation harness for @pathguided/pi-modulator.
//
//   node scripts/ab.mjs run --tasks tasks.json --model deepseek/deepseek-flash [options]
//   node scripts/ab.mjs summary <out dir>
//   node scripts/ab.mjs visualize <out dir> [--out <report.html>]
//   node scripts/ab.mjs bundle <out dir> [--out <proof-bundle.zip>]
//
// Arms:
//   vanilla    stock Pi (--no-extensions --no-skills)
//   profiled   Pi with extensions/modulator.ts + --skill <skills> + --modulator-profile <profile>
//   shadow     same as profiled with MODULATOR_SHADOW=1 (zero injected bytes, telemetry only)
//
// Task roles in tasks.json:
//   role: "build" (default)
//     - Runs in a fresh clone/copy of `repo`.
//     - If `spec` is set, passes `--modulator-role build --modulator-spec <absSpecPath>` on non-vanilla arms.
//     - Grades via `check` command (executed in working copy with AB_TASK_DIR, AB_RUN_DIR,
//       AB_RESULT_FILE, and AB_CHECK_REPORT set; exit 0 = pass).
//   role: "review"
//     - Applies optional `patch` file onto the fresh clone before running Pi.
//     - Passes `--modulator-role review` (and `--modulator-spec <absSpecPath>` if set) on non-vanilla arms.
//     - Grades via `check` command or `expected_verdict` matched against `reviewVerdict`.

import { spawn, spawnSync } from 'node:child_process';
import {
  cpSync,
  createWriteStream,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';
import { deflateRawSync } from 'node:zlib';
import { metricsFromJsonl } from '../src/run-metrics.mjs';
import { computeArmSummary, generateAbHtmlReport } from './visualize-ab.mjs';

export const EXTENSION_PATH = fileURLToPath(new URL('../extensions/modulator.ts', import.meta.url));
export const SKILLS_PATH = fileURLToPath(new URL('../skills', import.meta.url));
export const VALID_ARMS = Object.freeze(['vanilla', 'shadow', 'profiled']);

export const BUNDLE_RUN_FILES = Object.freeze([
  'result.json',
  'check-report.json',
  'check.log',
  'candidate.patch',
  'events.jsonl',
]);

export const USAGE = `Usage:
  node scripts/ab.mjs run --tasks tasks.json --model provider/model [options]
  node scripts/ab.mjs summary [out-dir]
  node scripts/ab.mjs visualize <out-dir> [--out <report.html>]
  node scripts/ab.mjs bundle <out-dir> [--out <proof-bundle.zip>]

Options:
  --tasks PATH              Path to tasks.json (required for run)
  --model PROVIDER/MODEL    Model selector passed to pi (required for run)
  --profile ID|PATH|URL     Modulator profile (default: deepseek-official-v2)
  --sha256 HEX              Optional SHA-256 hex pin for profile
  --arms LIST               Comma-separated arms: vanilla,profiled[,shadow] (default: vanilla,profiled)
  --role ROLE               Default role override for tasks without explicit role (build|review)
  --spec PATH               Default spec.md path for tasks without explicit spec
  --repeats N               Runs per task and arm (default: 1)
  --thinking LEVEL          Starting thinking level passed to pi
  --out PATH                Output directory (run) or destination file (visualize/bundle)
  --timeout-min N           Per-run timeout in minutes (default: 30)
  --pi PATH                 Path to pi executable (default: pi)
  --review-repair           Run fresh-context review + bounded repair pass on profiled build arms
  --keep                    Keep working copies after grading
  -h, --help                Show this help text`;

function fail(message) {
  console.error(message);
  process.exit(1);
}

export function normalizeArmName(raw) {
  const name = String(raw ?? '').trim().toLowerCase();
  if (name === 'modulated') return 'profiled';
  return name;
}

export function parseAbArgs(argv = process.argv.slice(2)) {
  const { values, positionals } = parseArgs({
    args: argv,
    allowPositionals: true,
    options: {
      tasks: { type: 'string' },
      model: { type: 'string' },
      profile: { type: 'string' },
      sha256: { type: 'string' },
      arms: { type: 'string' },
      role: { type: 'string' },
      spec: { type: 'string' },
      repeats: { type: 'string' },
      thinking: { type: 'string' },
      out: { type: 'string' },
      'timeout-min': { type: 'string' },
      pi: { type: 'string' },
      'review-repair': { type: 'boolean' },
      keep: { type: 'boolean' },
      help: { type: 'boolean', short: 'h' },
    },
  });
  return { values, positionals };
}

export function validateRunOptions(values) {
  if (!values.tasks || !values.model) {
    throw new Error('Missing required flags: --tasks <tasks.json> and --model <provider/model>');
  }
  const arms = (values.arms ?? 'vanilla,profiled')
    .split(',')
    .map(normalizeArmName)
    .filter(Boolean);
  if (arms.length === 0) throw new Error('At least one arm must be specified via --arms');
  for (const arm of arms) {
    if (!VALID_ARMS.includes(arm)) {
      throw new Error(`Unknown arm ${JSON.stringify(arm)}; expected one of ${VALID_ARMS.join(', ')}`);
    }
  }
  const repeats = Number(values.repeats ?? 1);
  if (!Number.isInteger(repeats) || repeats < 1) {
    throw new Error(`Invalid --repeats ${JSON.stringify(values.repeats)}; expected positive integer`);
  }
  const timeoutMin = Number(values['timeout-min'] ?? 30);
  if (!Number.isFinite(timeoutMin) || timeoutMin < 0) {
    throw new Error(`Invalid --timeout-min ${JSON.stringify(values['timeout-min'])}; expected non-negative number (0 disables timeout)`);
  }
  return {
    tasksFile: resolve(values.tasks),
    model: values.model,
    profile: values.profile ?? 'deepseek-official-v2',
    sha256: values.sha256 ?? null,
    arms,
    defaultRole: values.role ?? null,
    defaultSpec: values.spec ?? null,
    repeats,
    thinking: values.thinking ?? null,
    outDir: resolve(values.out ?? 'modulator-ab'),
    timeoutMs: timeoutMin * 60_000,
    pi: values.pi ?? 'pi',
    reviewRepair: Boolean(values['review-repair']),
    keep: Boolean(values.keep),
  };
}

export function mergeCounterMaps(maps) {
  const merged = {};
  for (const map of maps) {
    if (!map || typeof map !== 'object') continue;
    for (const [key, count] of Object.entries(map)) {
      const n = Number(count);
      if (Number.isFinite(n) && n > 0) {
        merged[key] = (merged[key] ?? 0) + n;
      }
    }
  }
  return merged;
}

export function detectInfraError(metrics, piRun = {}) {
  const stop = metrics?.lastStopReason ?? null;
  const msg = String(metrics?.lastErrorMessage ?? '');
  if (piRun?.signal === 'SIGTERM' || piRun?.signal === 'SIGKILL') {
    return { infraError: true, infraErrorMessage: `process terminated by ${piRun.signal}` };
  }
  if (
    stop === 'error'
    && /\b(ECONNRESET|ETIMEDOUT|EPIPE|EAI_AGAIN|ENOTFOUND|socket hang up|fetch failed|terminated|rate.?limit|overloaded|429|502|503|529)\b/i.test(msg)
  ) {
    return { infraError: true, infraErrorMessage: msg };
  }
  return { infraError: false, infraErrorMessage: null };
}

export function mergePhaseMetrics(phases) {
  const valid = phases.filter(Boolean);
  const sum = field => valid.reduce((acc, p) => acc + (Number(p[field]) || 0), 0);
  const lastReview = [...valid].reverse().find(p => p.reviewVerdict != null);
  const lastPhase = valid[valid.length - 1] ?? null;
  return {
    wallMs: sum('wallMs'),
    turns: sum('turns'),
    singleCallTurns: sum('singleCallTurns'),
    toolCalls: sum('toolCalls'),
    errors: sum('errors'),
    lastStopReason: lastPhase?.lastStopReason ?? null,
    lastErrorMessage: lastPhase?.lastErrorMessage ?? null,
    inputTokens: sum('inputTokens'),
    outputTokens: sum('outputTokens'),
    cacheReadTokens: sum('cacheReadTokens'),
    cacheWriteTokens: sum('cacheWriteTokens'),
    costUsd: Number(sum('costUsd').toFixed(6)),
    acted: mergeCounterMaps(valid.map(p => p.acted)),
    wouldHaveFired: mergeCounterMaps(valid.map(p => p.wouldHaveFired)),
    reviewVerdict: lastReview?.reviewVerdict ?? null,
    reviewFindingsCount: lastReview?.reviewFindingsCount ?? 0,
    buildCompleted: valid.some(p => Boolean(p.buildCompleted)),
  };
}

export function extractReviewFindingsForRepair(jsonlText) {
  let latest = null;
  for (const rawLine of String(jsonlText ?? '').split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    let ev;
    try {
      ev = JSON.parse(line);
    } catch {
      continue;
    }
    if (ev.type === 'tool_execution_end' && ev.toolName === 'modulator_complete_review' && !ev.isError) {
      const details = ev.result?.details;
      if (details && typeof details === 'object' && details.verdict) {
        latest = details;
      }
    }
  }
  return latest;
}

/**
 * Builds the exact Pi CLI arguments and environment overrides for a single arm run.
 */
export function buildArmPiInvocation({
  arm,
  model,
  profile = 'deepseek-official-v2',
  sha256 = null,
  thinking = null,
  role = 'build',
  specPath = null,
  prompt,
  extensionPath = EXTENSION_PATH,
  skillsPath = SKILLS_PATH,
}) {
  const normalizedArm = normalizeArmName(arm);
  const args = ['--mode', 'json', '--no-session', '--no-extensions'];
  const env = {};

  if (normalizedArm === 'vanilla') {
    args.push('--no-skills');
  } else if (normalizedArm === 'profiled' || normalizedArm === 'shadow') {
    args.push('-e', extensionPath, '--no-skills');
    if (skillsPath) args.push('--skill', skillsPath);
    args.push('--modulator-profile', profile);
    if (sha256) args.push('--modulator-sha256', sha256);

    if (role === 'review') {
      args.push('--modulator-role', 'review');
      if (specPath) args.push('--modulator-spec', specPath);
    } else if (specPath) {
      args.push('--modulator-role', 'build', '--modulator-spec', specPath);
    } else if (role === 'build') {
      args.push('--modulator-role', 'build');
    }

    if (normalizedArm === 'shadow') {
      env.MODULATOR_SHADOW = '1';
    }
  }

  args.push('--model', model);
  if (thinking) args.push('--thinking', thinking);
  args.push(prompt);
  return { args, env };
}

function runPi({ pi, cwd, args, env, outFile, timeoutMs }) {
  return new Promise(resolvePromise => {
    const started = Date.now();
    const childEnv = { ...process.env, ...env, GIT_TERMINAL_PROMPT: '0' };
    delete childEnv.GH_TOKEN;
    delete childEnv.GITHUB_TOKEN;
    const child = spawn(pi, args, {
      cwd,
      env: childEnv,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    const out = createWriteStream(outFile);
    let stderr = '';
    child.stdout.pipe(out);
    child.stderr.on('data', d => {
      stderr = (stderr + d).slice(-4000);
    });
    const timer = timeoutMs > 0 ? setTimeout(() => child.kill('SIGTERM'), timeoutMs) : null;
    child.on('close', (code, signal) => {
      if (timer) clearTimeout(timer);
      out.end(() => resolvePromise({ code, signal, stderr, wallMs: Date.now() - started }));
    });
  });
}

function copyRepository(repo, work) {
  const git = (...args) => spawnSync('git', args, { cwd: work, encoding: 'utf8' });
  mkdirSync(work, { recursive: true });
  if (existsSync(join(repo, '.git'))) {
    // Export HEAD cleanly via `git archive` so zero dangling objects, stashes,
    // remotes, or upstream history can leak into the working copy.
    const archive = spawnSync('git', ['archive', '--format=tar', 'HEAD'], {
      cwd: repo,
      maxBuffer: 512 * 1024 * 1024,
    });
    if (archive.status === 0 && archive.stdout?.length) {
      const untar = spawnSync('tar', ['-xf', '-'], {
        cwd: work,
        input: archive.stdout,
        encoding: 'utf8',
      });
      if (untar.status !== 0) fail(`tar extract failed for ${repo}: ${untar.stderr}`);
    } else {
      cpSync(repo, work, {
        recursive: true,
        filter: src => !src.endsWith('/.git') && !src.includes('/.git/'),
      });
    }
  } else {
    cpSync(repo, work, {
      recursive: true,
      filter: src => !src.endsWith('/.git') && !src.includes('/.git/'),
    });
  }
  git('init', '--quiet');
  git('add', '.');
  const commit = git(
    '-c', 'user.name=modulator-ab',
    '-c', 'user.email=modulator-ab@example.invalid',
    'commit', '--quiet', '-m', 'task start',
  );
  if (commit.status !== 0) fail(`could not commit copy of ${repo}: ${commit.stderr}`);
}

function applyReviewPatch(work, patchPath) {
  const apply = spawnSync('git', ['apply', '--whitespace=nowarn', patchPath], { cwd: work, encoding: 'utf8' });
  if (apply.status !== 0) {
    fail(`git apply failed for patch ${patchPath}: ${apply.stderr || apply.stdout}`);
  }
}

function getHeadSha(work) {
  const res = spawnSync('git', ['rev-parse', 'HEAD'], { cwd: work, encoding: 'utf8' });
  return res.status === 0 ? res.stdout.trim() : 'HEAD';
}

function isExcludedPatchPath(relPath) {
  const p = relPath.replace(/\\/g, '/');
  const segments = p.split('/');
  if (segments.includes('node_modules') || segments.includes('.git') || segments.includes('target')) return true;
  if (/\.(sqlite|sqlite3|db)(-wal|-shm|-journal)?$/i.test(p)) return true;
  return false;
}

/**
 * Capture unified diff of all tracked modifications and untracked non-node_modules files
 * in `workDir` against `baseRef` (default: HEAD), restoring intent-to-add state afterwards.
 */
export function captureCandidatePatch(workDir, patchFile, baseRef = 'HEAD') {
  const git = (args, opts = {}) =>
    spawnSync('git', args, { cwd: workDir, encoding: 'utf8', maxBuffer: 20 * 1024 * 1024, ...opts });

  let addedIntent = [];
  if (existsSync(join(workDir, '.git'))) {
    const untracked = git(['ls-files', '--others', '--exclude-standard', '-z']);
    if (untracked.status === 0 && untracked.stdout) {
      addedIntent = untracked.stdout
        .split('\0')
        .filter(Boolean)
        .filter(rel => !isExcludedPatchPath(rel));
    }
    if (addedIntent.length > 0) {
      git(['add', '-N', '--', ...addedIntent]);
    }
  }

  let patch = '';
  try {
    const diff = git(['diff', '--no-ext-diff', baseRef]);
    if (diff.status === 0) {
      patch = diff.stdout ?? '';
    }
  } finally {
    if (addedIntent.length > 0) {
      git(['reset', '--quiet', '--', ...addedIntent]);
    }
  }

  if (patchFile) {
    mkdirSync(dirname(patchFile), { recursive: true });
    writeFileSync(patchFile, patch, 'utf8');
  }
  return patch;
}

export function resolveTaskSpec(specRaw, tasksDir, workDir) {
  if (!specRaw) return null;
  if (isAbsolute(specRaw)) return specRaw;
  const inWork = resolve(workDir, specRaw);
  if (existsSync(inWork)) return inWork;
  const fromTasks = resolve(tasksDir, specRaw);
  if (existsSync(fromTasks)) return fromTasks;
  return specRaw;
}

/**
 * Read and normalize a grader's `check-report.json` (`{ passed, total, checks }`).
 */
export function readCheckReport(reportPath) {
  if (!reportPath || !existsSync(reportPath)) return null;
  try {
    const raw = JSON.parse(readFileSync(reportPath, 'utf8'));
    if (!raw || typeof raw !== 'object') return null;
    const checks = Array.isArray(raw.checks) ? raw.checks : [];
    const total = Number.isFinite(Number(raw.total)) ? Number(raw.total) : checks.length;
    const passed = Number.isFinite(Number(raw.passed))
      ? Number(raw.passed)
      : checks.filter(c => c && (c.ok === true || c.pass === true)).length;
    return { passed, total, checks };
  } catch {
    return null;
  }
}

/**
 * Grade a completed run for either build or review role.
 */
export function gradeRun({
  task,
  workDir,
  tasksDir,
  runDir,
  resultFile,
  checkReportFile,
  metrics,
  execCheck = (cmd, opts) => spawnSync('sh', ['-c', cmd], opts),
}) {
  const role = task.role ?? 'build';
  const resolvedRunDir = runDir ?? dirname(resultFile);
  const resolvedCheckReport = checkReportFile ?? join(resolvedRunDir, 'check-report.json');

  if (task.check) {
    const check = execCheck(task.check, {
      cwd: workDir,
      encoding: 'utf8',
      timeout: 10 * 60_000,
      env: {
        ...process.env,
        AB_TASK_DIR: tasksDir,
        AB_RESULT_FILE: resultFile,
        AB_RUN_DIR: resolvedRunDir,
        AB_CHECK_REPORT: resolvedCheckReport,
      },
    });
    const checkReport = readCheckReport(resolvedCheckReport);
    const reportValid = checkReport
      ? (checkReport.total > 0 && checkReport.passed === checkReport.total && (!Array.isArray(checkReport.checks) || checkReport.checks.length === 0 || checkReport.checks.every(c => c.ok)))
      : true;
    return {
      pass: check.status === 0 && reportValid,
      checkLog: `${check.stdout ?? ''}${check.stderr ?? ''}`,
      gradedBy: 'check',
      checkReport,
    };
  }

  if (role === 'review' && task.expected_verdict) {
    const actual = metrics.reviewVerdict ?? null;
    const expected = String(task.expected_verdict).trim().toLowerCase();
    const pass = actual === expected;
    return {
      pass,
      checkLog: `expected_verdict=${expected}, actual_reviewVerdict=${actual ?? '(none)'}\n`,
      gradedBy: 'expected_verdict',
      checkReport: null,
    };
  }

  throw new Error(`Task ${JSON.stringify(task.name)} has no grading mechanism ("check" or review "expected_verdict")`);
}

function validateTask(task, tasksDir, defaultRole, defaultSpec) {
  const role = (task.role ?? defaultRole ?? 'build').trim().toLowerCase();
  if (role !== 'build' && role !== 'review') {
    throw new Error(`Task ${JSON.stringify(task.name ?? task)} has invalid role ${JSON.stringify(role)}; expected "build" or "review"`);
  }
  for (const key of ['name', 'repo', 'prompt']) {
    if (!task[key]) throw new Error(`Task ${JSON.stringify(task.name ?? task)} is missing "${key}"`);
  }
  if (role === 'build' && !task.check) {
    throw new Error(`Build task ${JSON.stringify(task.name)} is missing "check"`);
  }
  if (role === 'review' && !task.check && !task.expected_verdict) {
    throw new Error(`Review task ${JSON.stringify(task.name)} requires either "check" or "expected_verdict"`);
  }
  const repo = resolve(tasksDir, task.repo);
  if (!existsSync(repo)) throw new Error(`Task ${JSON.stringify(task.name)} repo does not exist: ${repo}`);
  let patch = null;
  if (task.patch) {
    patch = resolve(tasksDir, task.patch);
    if (!existsSync(patch)) throw new Error(`Task ${JSON.stringify(task.name)} patch does not exist: ${patch}`);
  }
  return {
    ...task,
    role,
    repo,
    patch,
    spec: task.spec ?? defaultSpec ?? null,
  };
}

const median = xs => {
  if (!xs.length) return 0;
  const s = [...xs].sort((a, b) => a - b);
  return s.length % 2 ? s[(s.length - 1) / 2] : (s[s.length / 2 - 1] + s[s.length / 2]) / 2;
};

export function collectResults(outDir) {
  const results = [];
  if (!existsSync(outDir)) return results;
  for (const taskEntry of readdirSync(outDir).sort()) {
    const taskDir = join(outDir, taskEntry);
    if (!statSync(taskDir).isDirectory()) continue;
    for (const runEntry of readdirSync(taskDir).sort()) {
      const runDir = join(taskDir, runEntry);
      if (!statSync(runDir).isDirectory()) continue;
      const file = join(runDir, 'result.json');
      if (existsSync(file)) {
        const result = JSON.parse(readFileSync(file, 'utf8'));
        // Backfill check-report.json if present on disk and not yet embedded in result.json
        if (result.checksTotal == null) {
          const report = readCheckReport(join(runDir, 'check-report.json'));
          if (report) {
            result.checksPassed = report.passed;
            result.checksTotal = report.total;
            result.checks = report.checks;
          }
        }
        results.push(result);
      }
    }
  }
  return results;
}

export function summarizeResults(results) {
  const armOrder = a => {
    const idx = VALID_ARMS.indexOf(normalizeArmName(a));
    return idx === -1 ? 99 : idx;
  };
  const arms = [...new Set(results.map(r => r.arm))].sort((a, b) => armOrder(a) - armOrder(b));
  return arms.map(arm => {
    const rs = results.filter(r => r.arm === arm);
    const validRs = rs.filter(r => !r.infraError);
    const infraCount = rs.length - validRs.length;
    const acted = {};
    const shadow = {};
    for (const r of validRs) {
      for (const [id, n] of Object.entries(r.acted ?? {})) acted[id] = (acted[id] ?? 0) + n;
      for (const [id, n] of Object.entries(r.wouldHaveFired ?? {})) shadow[id] = (shadow[id] ?? 0) + n;
    }
    const totalTurns = validRs.reduce((a, r) => a + (r.turns ?? 0), 0);
    const totalSingle = validRs.reduce((a, r) => a + (r.singleCallTurns ?? 0), 0);
    const withChecks = validRs.filter(r => Number(r.checksTotal ?? 0) > 0);
    const checksPassedSum = withChecks.reduce((a, r) => a + Number(r.checksPassed ?? 0), 0);
    const checksTotalSum = withChecks.reduce((a, r) => a + Number(r.checksTotal ?? 0), 0);

    return {
      arm,
      runs: validRs.length,
      passed: infraCount > 0
        ? `${validRs.filter(r => r.pass).length}/${validRs.length} (+${infraCount} infra)`
        : `${validRs.filter(r => r.pass).length}/${validRs.length}`,
      checks: checksTotalSum > 0 ? `${checksPassedSum}/${checksTotalSum}` : '—',
      'median wall s': (median(validRs.map(r => r.wallMs ?? 0)) / 1000).toFixed(0),
      'median turns': median(validRs.map(r => r.turns ?? 0)),
      'single-call turns': `${Math.round((100 * totalSingle) / Math.max(1, totalTurns))}%`,
      'median cost $': median(validRs.map(r => r.costUsd ?? 0)).toFixed(4),
      acted: Object.entries(acted).sort().map(([id, n]) => `${id}×${n}`).join(' ') || '—',
      'would have fired': Object.entries(shadow).sort().map(([id, n]) => `${id}×${n}`).join(' ') || '—',
    };
  });
}

export function printSummary(outDir) {
  const results = collectResults(outDir);
  if (!results.length) fail(`No result.json files under ${outDir}`);
  const rows = summarizeResults(results);
  console.log(`\n${results.length} runs in ${outDir}\n`);
  console.table(rows);
  console.log('Small samples vary run to run. Use --repeats and multiple tasks before drawing conclusions.');
  return rows;
}

// --- Pure-Node ZIP archive builder (IEEE CRC32 + DEFLATE/STORE) ---

const CRC32_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i += 1) {
    let c = i;
    for (let k = 0; k < 8; k += 1) {
      c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    }
    table[i] = c >>> 0;
  }
  return table;
})();

function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i += 1) {
    c = CRC32_TABLE[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}

function writeZipNode(baseDir, relFiles, outZipPath) {
  const localParts = [];
  const centralParts = [];
  let offset = 0;

  for (const rel of relFiles) {
    const posixName = rel.replace(/\\/g, '/');
    const nameBuf = Buffer.from(posixName, 'utf8');
    const data = readFileSync(join(baseDir, rel));
    const checksum = crc32(data);
    const deflated = deflateRawSync(data);
    const useDeflate = deflated.length < data.length;
    const method = useDeflate ? 8 : 0;
    const payload = useDeflate ? deflated : data;

    const localHeader = Buffer.alloc(30);
    localHeader.writeUInt32LE(0x04034b50, 0);
    localHeader.writeUInt16LE(20, 4);
    localHeader.writeUInt16LE(0x0800, 6);
    localHeader.writeUInt16LE(method, 8);
    localHeader.writeUInt16LE(0, 10);
    localHeader.writeUInt16LE(0x0021, 12);
    localHeader.writeUInt32LE(checksum, 14);
    localHeader.writeUInt32LE(payload.length, 18);
    localHeader.writeUInt32LE(data.length, 22);
    localHeader.writeUInt16LE(nameBuf.length, 26);
    localHeader.writeUInt16LE(0, 28);

    localParts.push(localHeader, nameBuf, payload);

    const centralHeader = Buffer.alloc(46);
    centralHeader.writeUInt32LE(0x02014b50, 0);
    centralHeader.writeUInt16LE(20, 4);
    centralHeader.writeUInt16LE(20, 6);
    centralHeader.writeUInt16LE(0x0800, 8);
    centralHeader.writeUInt16LE(method, 10);
    centralHeader.writeUInt16LE(0, 12);
    centralHeader.writeUInt16LE(0x0021, 14);
    centralHeader.writeUInt32LE(checksum, 16);
    centralHeader.writeUInt32LE(payload.length, 20);
    centralHeader.writeUInt32LE(data.length, 24);
    centralHeader.writeUInt16LE(nameBuf.length, 28);
    centralHeader.writeUInt16LE(0, 30);
    centralHeader.writeUInt16LE(0, 32);
    centralHeader.writeUInt16LE(0, 34);
    centralHeader.writeUInt16LE(0, 36);
    centralHeader.writeUInt32LE(0, 38);
    centralHeader.writeUInt32LE(offset, 42);

    centralParts.push(centralHeader, nameBuf);
    offset += localHeader.length + nameBuf.length + payload.length;
  }

  const centralBuf = Buffer.concat(centralParts);
  const eocd = Buffer.alloc(22);
  eocd.writeUInt32LE(0x06054b50, 0);
  eocd.writeUInt16LE(0, 4);
  eocd.writeUInt16LE(0, 6);
  eocd.writeUInt16LE(relFiles.length, 8);
  eocd.writeUInt16LE(relFiles.length, 10);
  eocd.writeUInt32LE(centralBuf.length, 12);
  eocd.writeUInt32LE(offset, 16);
  eocd.writeUInt16LE(0, 20);

  mkdirSync(dirname(outZipPath), { recursive: true });
  writeFileSync(outZipPath, Buffer.concat([...localParts, centralBuf, eocd]));
}

export function createZipArchive(baseDir, relFiles, outZipPath, { preferNode = false } = {}) {
  const absBase = resolve(baseDir);
  const absZip = resolve(outZipPath);
  mkdirSync(dirname(absZip), { recursive: true });
  rmSync(absZip, { force: true });

  if (!preferNode) {
    const zipRun = spawnSync('zip', ['-q', absZip, '--', ...relFiles], {
      cwd: absBase,
      encoding: 'utf8',
    });
    if (zipRun.status === 0 && existsSync(absZip)) {
      return { zipPath: absZip, engine: 'system-zip', fileCount: relFiles.length };
    }
  }

  writeZipNode(absBase, relFiles, absZip);
  return { zipPath: absZip, engine: 'node-zip', fileCount: relFiles.length };
}

/**
 * Build a portable, secret-free summary object for `summary.json`.
 */
export function buildSummaryData(outDir) {
  const results = collectResults(outDir);
  if (!results.length) {
    throw new Error(`No result.json files under ${outDir}`);
  }
  return {
    generatedAt: new Date().toISOString(),
    totalRuns: results.length,
    arms: computeArmSummary(results),
    table: summarizeResults(results),
    runs: results.map(r => ({
      task: r.task,
      role: r.role ?? 'build',
      arm: r.arm,
      repeat: r.repeat ?? 1,
      model: r.model ?? null,
      profile: r.profile ?? null,
      thinking: r.thinking ?? null,
      pass: Boolean(r.pass),
      gradedBy: r.gradedBy ?? 'check',
      checksPassed: r.checksPassed ?? null,
      checksTotal: r.checksTotal ?? null,
      wallMs: r.wallMs ?? 0,
      turns: r.turns ?? 0,
      singleCallTurns: r.singleCallTurns ?? 0,
      toolCalls: r.toolCalls ?? 0,
      errors: r.errors ?? 0,
      costUsd: r.costUsd ?? 0,
      acted: r.acted ?? {},
      wouldHaveFired: r.wouldHaveFired ?? {},
      buildCompleted: Boolean(r.buildCompleted),
      reviewVerdict: r.reviewVerdict ?? null,
    })),
  };
}

/**
 * Generate `summary.json`, `report.html`, and a clean portable `.zip` proof bundle
 * excluding any `work/` checkouts or environment secrets.
 */
export function createProofBundle(outDir, zipPath = join(resolve(outDir), 'proof-bundle.zip'), options = {}) {
  const absOutDir = resolve(outDir);
  const absZipPath = resolve(zipPath);

  const summaryData = buildSummaryData(absOutDir);
  const summaryPath = join(absOutDir, 'summary.json');
  writeFileSync(summaryPath, `${JSON.stringify(summaryData, null, 2)}\n`, 'utf8');

  const reportPath = join(absOutDir, 'report.html');
  generateAbHtmlReport(absOutDir, reportPath);

  const relFiles = ['summary.json', 'report.html'];
  for (const taskEntry of readdirSync(absOutDir).sort()) {
    const taskDir = join(absOutDir, taskEntry);
    if (!statSync(taskDir).isDirectory()) continue;
    for (const runEntry of readdirSync(taskDir).sort()) {
      const runDir = join(taskDir, runEntry);
      if (!statSync(runDir).isDirectory()) continue;
      if (!existsSync(join(runDir, 'result.json'))) continue;
      for (const fileName of BUNDLE_RUN_FILES) {
        if (existsSync(join(runDir, fileName))) {
          relFiles.push(`${taskEntry}/${runEntry}/${fileName}`);
        }
      }
    }
  }

  const archive = createZipArchive(absOutDir, relFiles, absZipPath, options);
  return {
    ...archive,
    summaryPath,
    reportPath,
    files: relFiles,
  };
}

async function runAb(values) {
  let opts;
  try {
    opts = validateRunOptions(values);
  } catch (err) {
    fail(`${err.message}\n\n${USAGE}`);
  }

  const parsed = JSON.parse(readFileSync(opts.tasksFile, 'utf8'));
  if (!Array.isArray(parsed.tasks) || parsed.tasks.length === 0) {
    fail('tasks.json needs a non-empty "tasks" array');
  }
  const tasksDir = dirname(opts.tasksFile);
  let tasks;
  try {
    tasks = parsed.tasks.map(t => validateTask(t, tasksDir, opts.defaultRole, opts.defaultSpec));
  } catch (err) {
    fail(err.message);
  }

  // Interleave arms inside each repeat so provider variance affects all arms equally.
  for (let n = 1; n <= opts.repeats; n += 1) {
    for (const task of tasks) {
      for (const arm of opts.arms) {
        const dir = join(opts.outDir, task.name, `${arm}-${n}`);
        rmSync(dir, { recursive: true, force: true });
        mkdirSync(dir, { recursive: true });
        // Isolate working copy in a fresh temp dir outside outDir so sibling arms/repeats
        // and prior check logs or candidate patches are never reachable via relative paths.
        const isolatedParent = opts.keep ? dir : mkdtempSync(join(realpathSync(tmpdir()), 'modulator-ab-work-'));
        const work = join(isolatedParent, 'work');
        copyRepository(task.repo, work);
        if (task.role === 'review' && task.patch) {
          applyReviewPatch(work, task.patch);
        }
        const baseSha = getHeadSha(work);

        const specPath = resolveTaskSpec(task.spec, tasksDir, work);
        const { args, env } = buildArmPiInvocation({
          arm,
          model: opts.model,
          profile: opts.profile,
          sha256: opts.sha256,
          thinking: opts.thinking,
          role: task.role,
          specPath,
          prompt: task.prompt,
        });

        process.stdout.write(`${task.name} [${task.role}] · ${arm} · run ${n}: `);
        const eventsFile = join(dir, 'events.jsonl');
        const piRun = await runPi({
          pi: opts.pi,
          cwd: work,
          args,
          env,
          outFile: eventsFile,
          timeoutMs: opts.timeoutMs,
        });

        const buildEventsText = readFileSync(eventsFile, 'utf8');
        const buildMetrics = metricsFromJsonl(buildEventsText);
        let combinedMetrics = { ...buildMetrics, wallMs: piRun.wallMs };
        let phases = null;

        if (opts.reviewRepair && task.role === 'build' && arm === 'profiled' && piRun.code === 0) {
          const reviewEventsFile = join(dir, 'review-events.jsonl');
          const diffStatRes = spawnSync('git', ['diff', '--stat', baseSha], { cwd: work, encoding: 'utf8' });
          const diffStatText = diffStatRes.status === 0 ? diffStatRes.stdout.trim() : '';
          const seamContextBlock = diffStatText
            ? `\n\nChanged files summary (\`git diff --stat ${baseSha}\`):\n\`\`\`\n${diffStatText.slice(0, 3000)}\n\`\`\``
            : '';
          const reviewPrompt =
            `Perform a fresh-context code review of all changes since ${baseSha} (\`git diff ${baseSha}\` and any untracked files) against the specification (${specPath ? 'attached spec.md' : 'spec.md'}). ` +
            'Inspect callers/producers outside the diff, run independent live verification probes against untested edge/fault clauses, and submit your verdict via modulator_complete_review.' +
            seamContextBlock;
          const reviewInv = buildArmPiInvocation({
            arm: 'profiled',
            model: opts.model,
            profile: opts.profile,
            sha256: opts.sha256,
            thinking: opts.thinking,
            role: 'review',
            specPath,
            prompt: reviewPrompt,
          });
          const reviewRun = await runPi({
            pi: opts.pi,
            cwd: work,
            args: reviewInv.args,
            env: reviewInv.env,
            outFile: reviewEventsFile,
            timeoutMs: opts.timeoutMs > 0 ? Math.min(opts.timeoutMs, 15 * 60_000) : 0,
          });
          const reviewEventsText = readFileSync(reviewEventsFile, 'utf8');
          const reviewMetrics = metricsFromJsonl(reviewEventsText);
          const reviewPayload = extractReviewFindingsForRepair(reviewEventsText);

          let repairPhase = null;
          let repairEventsText = '';
          const actionableFindings = Array.isArray(reviewPayload?.findings)
            ? reviewPayload.findings.filter(f => f && f.actionable !== false)
            : [];
          const hasNonEvidenceFinding = actionableFindings.length === 0
            || actionableFindings.some(f => {
              const p = String(f.file ?? f.path ?? '').trim();
              if (!p) return true;
              return !/(?:^|\/)(?:test|tests|__tests__|spec|docs?)\/|(?:\.test\.|\.spec\.|_test\.|\.md$|\.out$)/i.test(p);
            });
          if (reviewMetrics.reviewVerdict === 'needs-fix' && hasNonEvidenceFinding) {
            const repairEventsFile = join(dir, 'repair-events.jsonl');
            const findingsBlock = JSON.stringify(reviewPayload?.findings ?? [], null, 2);
            const repairPrompt =
              `A fresh-context review of your implementation returned needs-fix.\n\n` +
              `Summary: ${reviewPayload?.summary ?? 'Actionable defects found.'}\n\n` +
              `Findings:\n${findingsBlock}${seamContextBlock}\n\n` +
              `Fix every valid production defect cleanly without regressing existing tests, re-run verification, commit your edits, and call modulator_complete_build.`;
            const repairInv = buildArmPiInvocation({
              arm: 'profiled',
              model: opts.model,
              profile: opts.profile,
              sha256: opts.sha256,
              thinking: opts.thinking,
              role: 'build',
              specPath,
              prompt: repairPrompt,
            });
            const repairRun = await runPi({
              pi: opts.pi,
              cwd: work,
              args: repairInv.args,
              env: repairInv.env,
              outFile: repairEventsFile,
              timeoutMs: opts.timeoutMs > 0 ? Math.min(opts.timeoutMs, 15 * 60_000) : 0,
            });
            repairEventsText = readFileSync(repairEventsFile, 'utf8');
            const repairMetrics = metricsFromJsonl(repairEventsText);
            repairPhase = { ...repairMetrics, wallMs: repairRun.wallMs, exitCode: repairRun.code };
          }

          const reviewPhase = { ...reviewMetrics, wallMs: reviewRun.wallMs, exitCode: reviewRun.code };
          const buildPhase = { ...buildMetrics, wallMs: piRun.wallMs, exitCode: piRun.code };
          phases = { build: buildPhase, review: reviewPhase, ...(repairPhase ? { repair: repairPhase } : {}) };
          combinedMetrics = mergePhaseMetrics([buildPhase, reviewPhase, repairPhase]);

          // Append phase JSONL streams into events.jsonl so visualize-ab renders the complete build+review+repair trace.
          const mergedLog = [buildEventsText.trimEnd(), reviewEventsText.trimEnd(), repairEventsText.trimEnd()]
            .filter(Boolean)
            .join('\n') + '\n';
          writeFileSync(eventsFile, mergedLog, 'utf8');
        }

        // Capture candidate.patch before check runs or work/ is deleted.
        captureCandidatePatch(work, join(dir, 'candidate.patch'), baseSha);

        const metrics = combinedMetrics;
        const infra = detectInfraError(metrics, piRun);
        const resultFile = join(dir, 'result.json');
        const checkReportFile = join(dir, 'check-report.json');
        const baseResult = {
          task: task.name,
          role: task.role,
          arm,
          repeat: n,
          model: opts.model,
          profile: arm === 'vanilla' ? null : opts.profile,
          thinking: opts.thinking,
          piExitCode: piRun.code,
          piSignal: piRun.signal,
          ...metrics,
          infraError: infra.infraError,
          infraErrorMessage: infra.infraErrorMessage,
          ...(phases ? { phases } : {}),
        };
        // Write preliminary result.json before check so review check scripts can read AB_RESULT_FILE.
        writeFileSync(resultFile, `${JSON.stringify(baseResult, null, 2)}\n`);

        const grade = gradeRun({
          task,
          workDir: work,
          tasksDir,
          runDir: dir,
          resultFile,
          checkReportFile,
          metrics,
        });
        const finalResult = {
          ...baseResult,
          pass: infra.infraError ? false : grade.pass,
          gradedBy: grade.gradedBy,
          ...(grade.checkReport
            ? {
                checksPassed: grade.checkReport.passed,
                checksTotal: grade.checkReport.total,
                checks: grade.checkReport.checks,
              }
            : {}),
        };
        writeFileSync(resultFile, `${JSON.stringify(finalResult, null, 2)}\n`);
        writeFileSync(join(dir, 'check.log'), grade.checkLog);
        if (piRun.code !== 0) writeFileSync(join(dir, 'pi-stderr.log'), piRun.stderr);
        if (!opts.keep) rmSync(isolatedParent, { recursive: true, force: true });

        const verdictTag = task.role === 'review' ? `, verdict=${finalResult.reviewVerdict ?? 'none'}` : '';
        const checksTag = finalResult.checksTotal > 0 ? ` (${finalResult.checksPassed}/${finalResult.checksTotal} checks)` : '';
        const statusLabel = finalResult.infraError
          ? `INFRA (${finalResult.infraErrorMessage})`
          : finalResult.pass ? 'pass' : 'FAIL';
        console.log(
          `${statusLabel}${checksTag} in ${(finalResult.wallMs / 1000).toFixed(0)}s, ${finalResult.turns} turns${verdictTag}, $${finalResult.costUsd.toFixed(4)}`,
        );
      }
    }
  }

  printSummary(opts.outDir);
}

async function main() {
  let parsed;
  try {
    parsed = parseAbArgs();
  } catch (err) {
    fail(`${err.message}\n\n${USAGE}`);
  }
  const { values, positionals } = parsed;
  const [command, dir] = positionals;
  if (values.help || command === 'help') {
    console.log(USAGE);
    process.exit(0);
  }
  if (command === 'run') {
    await runAb(values);
  } else if (command === 'summary') {
    printSummary(resolve(dir ?? values.out ?? 'modulator-ab'));
  } else if (command === 'visualize') {
    const abDir = resolve(dir ?? 'modulator-ab');
    const reportPath = values.out ? resolve(values.out) : join(abDir, 'report.html');
    try {
      const { outPath, data } = generateAbHtmlReport(abDir, reportPath);
      console.log(`Wrote A/B HTML report (${data.runs.length} runs) to ${outPath}`);
    } catch (err) {
      fail(err.message);
    }
  } else if (command === 'bundle') {
    const abDir = resolve(dir ?? 'modulator-ab');
    const zipPath = values.out ? resolve(values.out) : join(abDir, 'proof-bundle.zip');
    try {
      const result = createProofBundle(abDir, zipPath);
      console.log(`Wrote proof bundle (${result.fileCount} files via ${result.engine}) to ${result.zipPath}`);
    } catch (err) {
      fail(err.message);
    }
  } else {
    fail(USAGE);
  }
}

if (process.argv[1] && fileURLToPath(import.meta.url) === realpathSync(process.argv[1])) {
  await main();
}
