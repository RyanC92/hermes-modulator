#!/usr/bin/env node
// Zero-API-key real Pi session demo for @pathguided/pi-modulator.
//
//   npm run demo
//
// Runs real in-process Pi sessions (`createAgentSession`) backed by Pi's scripted
// `fauxProvider` under `deepseek/deepseek-flash` with `deepseek-official-v2`,
// comparing `profiled` (active guards) against `shadow` (`MODULATOR_SHADOW=1`,
// zero bytes injected, telemetry only) across:
//   1. Ambient mode (env_fact_sheet, shell patch, missing path, edit mismatch +
//      overlap fold, serial reads, partial truncated write, broad traversal)
//   2. Build task-contract mode (/skill:modulator-build: pre-edit matrix block ->
//      modulator_artifact -> clean modulator_complete_build)
//   3. Review task-contract mode (/skill:modulator-review: seam/live-probe nudges,
//      triage_blocking_findings & trace_prod_from_test_flaw refusals -> clean
//      modulator_complete_review)

import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { metricsFromEvents } from '../src/run-metrics.mjs';

const EXTENSION = fileURLToPath(new URL('../extensions/modulator.ts', import.meta.url));
const SKILLS_DIR = fileURLToPath(new URL('../skills', import.meta.url));

function packageImportEntry(pkgDir) {
  const pkg = JSON.parse(readFileSync(join(pkgDir, 'package.json'), 'utf8'));
  const exp = pkg.exports?.['.'];
  const rel = typeof exp === 'string' ? exp : (exp?.import ?? exp?.default ?? pkg.main ?? 'index.js');
  return pathToFileURL(join(pkgDir, rel)).href;
}

function findHostPiRoot() {
  const candidates = [];
  try {
    const cmd = process.platform === 'win32' ? 'where' : 'which';
    const piBin = execFileSync(cmd, ['pi'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] })
      .trim()
      .split(/\r?\n/)[0];
    if (piBin) {
      let dir = dirname(realpathSync(piBin));
      for (let i = 0; i < 6; i += 1) {
        candidates.push(dir);
        const parent = dirname(dir);
        if (parent === dir) break;
        dir = parent;
      }
    }
  } catch {
    // pi not on PATH; fall back to npm root -g
  }
  try {
    const globalRoot = execFileSync('npm', ['root', '-g'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim();
    if (globalRoot) candidates.push(join(globalRoot, '@earendil-works', 'pi-coding-agent'));
  } catch {
    // npm unavailable
  }
  for (const dir of candidates) {
    const pkgPath = join(dir, 'package.json');
    if (!existsSync(pkgPath)) continue;
    try {
      const pkg = JSON.parse(readFileSync(pkgPath, 'utf8'));
      if (pkg.name === '@earendil-works/pi-coding-agent') return dir;
    } catch {
      // ignore
    }
  }
  return null;
}

export async function loadHostPi() {
  try {
    const [piAgent, piAi] = await Promise.all([
      import('@earendil-works/pi-coding-agent'),
      import('@earendil-works/pi-ai'),
    ]);
    return { piAgent, piAi };
  } catch {
    const piRoot = findHostPiRoot();
    if (!piRoot) {
      throw new Error(
        'Could not locate @earendil-works/pi-coding-agent. Install Pi globally (`npm i -g @earendil-works/pi-coding-agent`) and retry.',
      );
    }
    const piAiDir = [
      join(piRoot, 'node_modules', '@earendil-works', 'pi-ai'),
      join(piRoot, '..', 'pi-ai'),
    ].find(d => existsSync(join(d, 'package.json')));
    if (!piAiDir) {
      throw new Error(`Found Pi at ${piRoot} but could not locate @earendil-works/pi-ai.`);
    }
    const [piAgent, piAi] = await Promise.all([
      import(packageImportEntry(piRoot)),
      import(packageImportEntry(piAiDir)),
    ]);
    return { piAgent, piAi };
  }
}

function makeComplexSpecMarkdown() {
  const reqs = Array.from({ length: 6 }, (_, i) => [
    `### REQ-${i + 1}: Cache invariant ${i + 1}`,
    `The TTL cache MUST enforce deterministic invariant ${i + 1} across boundary conditions, `
      + `reject invalid inputs with structured error codes, avoid mutating caller-owned objects, `
      + `and maintain consistent LRU ordering under repeated reads and evictions. `.repeat(8),
  ].join('\n'));
  return [
    '# TTL Cache Engine',
    '',
    '## Overview & Scope',
    'Implement a small in-memory TTL cache in `src/cache.mjs` with tests in `test/cache.test.mjs`.',
    '',
    '## Shared Contracts',
    '- `createCache({ maxEntries, defaultTtlMs })` exports `get(key)`, `set(key, value, ttlMs)`, `size()`.',
    '',
    '## Requirements',
    ...reqs,
    '',
    '## Acceptance & Verification',
    '- `node --test test/cache.test.mjs`',
  ].join('\n');
}

function makeProject() {
  const outer = mkdtempSync(join(tmpdir(), 'pi-modulator-demo-'));
  const dir = join(outer, 'workspace');
  mkdirSync(dir, { recursive: true });
  const files = {
    'package.json': '{ "name": "demo-app", "type": "module", "scripts": { "test": "node --test" } }\n',
    'README.md': '# demo-app\n',
    'spec.md': makeComplexSpecMarkdown(),
    'src/routes.mjs': "// Route table\nimport { health } from './health.mjs';\n\nexport const routes = [\n  '/',\n  '/login',\n];\n",
    'src/cache.mjs': 'export function createCache() {\n  return { get: () => undefined, set: () => {}, size: () => 0 };\n}\n',
    'test/routes.test.mjs': "import test from 'node:test';\nimport assert from 'node:assert/strict';\nimport { routes } from '../src/routes.mjs';\ntest('routes exist', () => assert.ok(routes.length > 0));\n",
  };
  for (const [rel, text] of Object.entries(files)) {
    mkdirSync(join(dir, rel, '..'), { recursive: true });
    writeFileSync(join(dir, rel), text);
  }
  execFileSync('git', ['init', '-q'], { cwd: dir });
  execFileSync('git', ['config', 'user.email', 'demo@example.invalid'], { cwd: dir });
  execFileSync('git', ['config', 'user.name', 'Modulator Demo'], { cwd: dir });
  execFileSync('git', ['add', '.'], { cwd: dir });
  execFileSync('git', ['commit', '-q', '-m', 'init'], { cwd: dir });
  return { outer, dir };
}

async function runPiScenario(pi, { shadow, prompt, steps, envOverrides = {} }) {
  const { outer, dir } = makeProject();
  const agentDir = mkdtempSync(join(tmpdir(), 'pi-modulator-demo-agent-'));
  const prevEnv = {};
  const nextEnv = {
    MODULATOR_SHADOW: shadow ? '1' : '',
    PI_MODULATOR_PROFILE: 'deepseek-official-v2',
    PI_MODULATOR_ROLE: 'ambient',
    PI_MODULATOR_SPEC: '',
    PI_MODULATOR_OFF: '',
    ...envOverrides,
  };
  for (const [k, v] of Object.entries(nextEnv)) {
    prevEnv[k] = process.env[k];
    if (v === '') delete process.env[k];
    else process.env[k] = v;
  }

  try {
    const { piAgent, piAi } = pi;
    const faux = piAi.fauxProvider({
      provider: 'deepseek',
      models: [{ id: 'deepseek-flash', reasoning: true }],
    });

    let firstContext = null;
    faux.setResponses(steps.map(([, calls], i) => context => {
      if (i === 0) firstContext = context;
      return calls.length
        ? piAi.fauxAssistantMessage(calls.map(([name, args]) => piAi.fauxToolCall(name, args)), { stopReason: 'toolUse' })
        : piAi.fauxAssistantMessage('Done.');
    }));

    const modelRuntime = await piAgent.ModelRuntime.create({
      authPath: join(agentDir, 'auth.json'),
      modelsPath: null,
      allowModelNetwork: false,
    });
    modelRuntime.registerNativeProvider(faux.provider);
    const model = modelRuntime.getModel('deepseek', 'deepseek-flash');

    const resourceLoader = new piAgent.DefaultResourceLoader({
      cwd: dir,
      agentDir,
      noExtensions: true,
      noSkills: true,
      additionalExtensionPaths: [EXTENSION],
      additionalSkillPaths: [SKILLS_DIR],
    });
    await resourceLoader.reload();

    const { session } = await piAgent.createAgentSession({
      cwd: dir,
      agentDir,
      modelRuntime,
      resourceLoader,
      model,
      sessionManager: piAgent.SessionManager.inMemory(),
    });
    await session.bindExtensions({});

    const rawEvents = [];
    const results = [];
    session.subscribe(event => {
      rawEvents.push(event);
      if (event.type !== 'message_end' || event.message.role !== 'toolResult') return;
      const textBlocks = (event.message.content ?? []).filter(b => b?.type === 'text').map(b => String(b.text ?? ''));
      const first = textBlocks[0] ?? '';
      const appended = textBlocks.slice(1);
      const modEvents = Array.isArray(event.message.details?.modulator) ? event.message.details.modulator : [];
      results.push({
        toolName: event.message.toolName,
        isError: Boolean(event.message.isError),
        first,
        appended,
        injectedBytes: appended.reduce((sum, s) => sum + Buffer.byteLength(s, 'utf8'), 0),
        modEvents,
        details: event.message.details ?? {},
      });
    });

    await session.prompt(prompt);

    const metrics = metricsFromEvents(rawEvents);
    const firstContextStr = JSON.stringify(firstContext ?? {});
    return {
      metrics,
      results,
      activeTools: session.getActiveToolNames(),
      hasEnvFactSheet: firstContextStr.includes('[env-fact-sheet]'),
      hasReviewFactSheet: firstContextStr.includes('review_fs: checkout=read-only'),
      hasBuildContract: firstContextStr.includes('Read the specification and target source files in parallel batches.'),
    };
  } finally {
    for (const [k, v] of Object.entries(prevEnv)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
    rmSync(outer, { recursive: true, force: true });
    rmSync(agentDir, { recursive: true, force: true });
  }
}

const AMBIENT_STEPS = [
  ['clean read (silent check)', [['read', { path: 'README.md' }]]],
  ['patches a source file with a shell heredoc', [['bash', { command: "cat > src/router.mjs <<'EOF'\nexport const routes = ['/'];\nEOF" }]]],
  ['guesses a non-existent test file path', [['read', { path: 'test/router.test.mjs' }]]],
  ['edits with a mismatched anchor (attempt 1)', [['edit', { path: 'src/routes.mjs', edits: [{ oldText: "  '/signup',", newText: "  '/health',\n  '/signup'," }] }]]],
  ['retries the same mismatched anchor (attempt 2)', [['edit', { path: 'src/routes.mjs', edits: [{ oldText: "  '/signup',", newText: "  '/health',\n  '/signup'," }] }]]],
  ['sends overlapping multi-hunk edits', [['edit', { path: 'src/routes.mjs', edits: [
    { oldText: 'export const routes = [', newText: '// Public routes\nexport const routes = [' },
    { oldText: "export const routes = [\n  '/',", newText: "export const routes = [\n  '/',\n  '/health'," },
  ] }]]],
  ['serial single-file read #1', [['read', { path: 'src/routes.mjs' }]]],
  ['serial single-file read #2', [['read', { path: 'package.json' }]]],
  ['serial single-file read #3', [['read', { path: 'README.md' }]]],
  ['serial single-file read #4 (triggers batching stop)', [['read', { path: 'test/routes.test.mjs' }]]],
  ['writes a syntactically truncated JS file', [['write', { path: 'src/broken.mjs', content: 'export function init() {\n  const ok = true;\n' }]]],
  ['attempts broad recursive traversal above workspace', [['bash', { command: 'grep -rn routes ..' }]]],
  ['finishes', []],
];

const VALID_MATRIX = JSON.stringify({
  requirements: [
    { id: 'REQ-1', clause: 'Enforce TTL expiry on get/set boundaries', edge_or_fault_cases: ['ttl <= 0 rejects'], planned_test_file: 'test/cache.test.mjs' },
    { id: 'REQ-2', clause: 'Enforce maxEntries LRU eviction without mutating callers', edge_or_fault_cases: ['exact N vs N+1 cap'], planned_test_file: 'test/cache.test.mjs' },
    { id: 'REQ-3', clause: 'Return deterministic error codes for invalid keys', edge_or_fault_cases: ['empty key throws'], planned_test_file: 'test/cache.test.mjs' },
  ],
});

const VALID_CERTIFICATION = JSON.stringify({
  verified_requirements: [
    { req_id: 'REQ-1', status: 'verified', last_run_command: 'node --test test/cache.test.mjs', last_run_passed: true },
    { req_id: 'REQ-2', status: 'verified', last_run_command: 'node --test test/cache.test.mjs', last_run_passed: true },
    { req_id: 'REQ-3', status: 'verified', last_run_command: 'node --test test/cache.test.mjs', last_run_passed: true },
  ],
  self_review: {
    baseline_tests_intact: true,
    no_untested_clauses: true,
    boundary_and_fault_paths_checked: true,
  },
});

const BUILD_STEPS = [
  ['tries to edit production file before submitting matrix', [['edit', { path: 'src/cache.mjs', edits: [{ oldText: 'size: () => 0', newText: 'size: () => 1' }] }]]],
  ['records Requirements-to-Test Matrix via modulator_artifact', [['modulator_artifact', { kind: 'matrix', payload: VALID_MATRIX }]]],
  ['edits production file & writes focused test in parallel', [
    ['write', { path: 'src/cache.mjs', content: 'export function createCache() {\n  const m = new Map();\n  return { get: k => m.get(k), set: (k, v) => m.set(k, v), size: () => m.size };\n}\n' }],
    ['write', { path: 'test/cache.test.mjs', content: "import test from 'node:test';\nimport assert from 'node:assert/strict';\nimport { createCache } from '../src/cache.mjs';\ntest('cache stores values', () => { const c = createCache(); c.set('a', 1); assert.equal(c.get('a'), 1); assert.equal(c.size(), 1); });\n" }],
  ]],
  ['runs targeted verification tests & commits cleanly', [
    ['bash', { command: 'node --test test/cache.test.mjs && git add src/cache.mjs test/cache.test.mjs && git commit -q -m "feat: ttl cache"' }],
  ]],
  ['records Done-Done certification & completes build', [
    ['modulator_artifact', { kind: 'certification', payload: VALID_CERTIFICATION }],
    ['modulator_complete_build', { summary: 'Implemented TTL cache in src/cache.mjs and verified all requirements in test/cache.test.mjs.', tests_run: ['node --test test/cache.test.mjs'] }],
  ]],
];

const REVIEW_TRACE_STEPS = [
  ['inspects git status & package.json', [['bash', { command: 'git status --short' }], ['read', { path: 'package.json' }]]],
  ['reads changed source & test files (triggers seam + live probe nudges)', [['read', { path: 'src/cache.mjs' }], ['read', { path: 'test/routes.test.mjs' }]]],
  ['submits test-only needs-fix verdict (refused by trace_prod_from_test_flaw)', [['modulator_complete_review', {
    verdict: 'needs-fix',
    summary: 'Found a weak assertion in test/routes.test.mjs.',
    findings: [{ id: 'F1', severity: 'MED', category: 'evidence', file: 'test/routes.test.mjs', actionable: true, title: 'Weak assertion in test file', evidence: 'Only checks length > 0' }],
  }]]],
  ['traces production code & resubmits grounded needs-fix verdict', [['modulator_complete_review', {
    verdict: 'needs-fix',
    summary: 'Traced test flaw to production bug in src/cache.mjs.',
    findings: [{ id: 'F1', severity: 'HIGH', category: 'correctness', file: 'src/cache.mjs', symbol: 'createCache', actionable: true, title: 'Cache ignores TTL and returns undefined unconditionally', evidence: 'get() always returns undefined' }],
  }]]],
];

const REVIEW_TRIAGE_STEPS = [
  ['reads diff and files', [['read', { path: 'src/cache.mjs' }], ['read', { path: 'src/routes.mjs' }]]],
  ['submits 4 blocking findings (refused by triage_blocking_findings)', [['modulator_complete_review', {
    verdict: 'needs-fix',
    summary: 'Four blocking findings submitted.',
    findings: [
      { id: 'F1', severity: 'HIGH', file: 'src/cache.mjs', actionable: true, title: 'Missing TTL expiry' },
      { id: 'F2', severity: 'MED', file: 'src/cache.mjs', actionable: true, title: 'Missing LRU eviction' },
      { id: 'F3', severity: 'MED', file: 'src/routes.mjs', actionable: true, title: 'Unused import' },
      { id: 'F4', severity: 'LOW', file: 'src/routes.mjs', actionable: true, title: 'Minor formatting nit' },
    ],
  }]]],
  ['triages to 2 distinct root-cause blockers & resubmits', [['modulator_complete_review', {
    verdict: 'needs-fix',
    summary: 'Triaged to 2 root-cause blocking defects and 1 advisory nit.',
    findings: [
      { id: 'F1', severity: 'HIGH', file: 'src/cache.mjs', actionable: true, title: 'Missing TTL expiry and LRU eviction' },
      { id: 'F2', severity: 'MED', file: 'src/routes.mjs', actionable: true, title: 'Broken health import path' },
      { id: 'F3', severity: 'LOW', file: 'src/routes.mjs', actionable: false, title: 'Minor formatting nit' },
    ],
  }]]],
];

const clip = (s, n = 96) => (s.length > n ? `${s.slice(0, n)}…` : s);
const fmtCounts = obj => Object.entries(obj).sort().map(([k, v]) => `${k}×${v}`).join(', ') || '(none)';

function summarizeResult(res) {
  if (!res) return '(not reached)';
  if (res.isError && /^\[(?:safety|junior-protocol|Review)/.test(res.first)) {
    return `BLOCKED/REFUSED: ${clip(res.first.split('\n')[0])}`;
  }
  const shadowIds = res.modEvents.filter(e => e.action === 'would_have_fired').map(e => e.ruleId);
  const actedIds = res.modEvents.filter(e => e.action !== 'would_have_fired').map(e => `${e.ruleId}:${e.action}`);
  const parts = [];
  if (res.appended.length > 0) parts.push(`injected ${res.injectedBytes}B -> ${clip(res.appended[0].split('\n')[0], 78)}`);
  else parts.push('0B injected');
  if (actedIds.length > 0) parts.push(`[${actedIds.join(', ')}]`);
  if (shadowIds.length > 0) parts.push(`[would_have_fired: ${shadowIds.join(', ')}]`);
  return parts.join(' ');
}

export async function runDemo() {
  const pi = await loadHostPi();

  console.log('@pathguided/pi-modulator — Zero-API-Key Real Pi Demo');
  console.log('Model: deepseek/deepseek-flash (fauxProvider) · Profile: deepseek-official-v2\n');

  // 1. Ambient mode comparison
  const ambProfiled = await runPiScenario(pi, { shadow: false, prompt: 'Inspect and update the project routes.', steps: AMBIENT_STEPS });
  const ambShadow = await runPiScenario(pi, { shadow: true, prompt: 'Inspect and update the project routes.', steps: AMBIENT_STEPS });

  console.log('=== 1. Ambient Mode (profiled vs MODULATOR_SHADOW=1) ===');
  console.log(`  Turn-1 env_fact_sheet injected : profiled=${ambProfiled.hasEnvFactSheet ? 'yes' : 'no'}   shadow=${ambShadow.hasEnvFactSheet ? 'yes' : 'no'}`);
  let idx = 0;
  for (const [label, calls] of AMBIENT_STEPS) {
    if (!calls.length) continue;
    console.log(`  • ${label}`);
    for (const [tool] of calls) {
      console.log(`      ${tool.padEnd(5)} profiled : ${summarizeResult(ambProfiled.results[idx])}`);
      console.log(`      ${''.padEnd(5)} shadow   : ${summarizeResult(ambShadow.results[idx])}`);
      idx += 1;
    }
  }
  console.log(`  Summary acted (profiled)          : ${fmtCounts(ambProfiled.metrics.acted)}`);
  console.log(`  Summary wouldHaveFired (shadow)   : ${fmtCounts(ambShadow.metrics.wouldHaveFired)}\n`);

  // 2. Build task-contract mode comparison
  const bldProfiled = await runPiScenario(pi, { shadow: false, prompt: '/skill:modulator-build spec.md', steps: BUILD_STEPS });
  const bldShadow = await runPiScenario(pi, { shadow: true, prompt: '/skill:modulator-build spec.md', steps: BUILD_STEPS });

  console.log('=== 2. Build Task-Contract Mode (/skill:modulator-build spec.md) ===');
  console.log(`  Turn-0 build contract injected : profiled=${bldProfiled.hasBuildContract ? 'yes' : 'no'}   shadow=${bldShadow.hasBuildContract ? 'yes' : 'no'}`);
  console.log(`  Pre-edit prod edit (step 1)    : profiled -> ${summarizeResult(bldProfiled.results[0])}`);
  console.log(`                                   shadow   -> ${summarizeResult(bldShadow.results[0])}`);
  console.log(`  Build completed cleanly        : profiled=${bldProfiled.metrics.buildCompleted}   shadow=${bldShadow.metrics.buildCompleted}`);
  console.log(`  Summary acted (profiled)       : ${fmtCounts(bldProfiled.metrics.acted)}`);
  console.log(`  Summary wouldHaveFired (shadow): ${fmtCounts(bldShadow.metrics.wouldHaveFired)}\n`);

  // 3. Review task-contract mode comparison
  const revTraceProfiled = await runPiScenario(pi, { shadow: false, prompt: '/skill:modulator-review spec.md', steps: REVIEW_TRACE_STEPS });
  const revTraceShadow = await runPiScenario(pi, { shadow: true, prompt: '/skill:modulator-review spec.md', steps: REVIEW_TRACE_STEPS });
  const revTriageProfiled = await runPiScenario(pi, { shadow: false, prompt: '/skill:modulator-review spec.md', steps: REVIEW_TRIAGE_STEPS });
  const revTriageShadow = await runPiScenario(pi, { shadow: true, prompt: '/skill:modulator-review spec.md', steps: REVIEW_TRIAGE_STEPS });

  console.log('=== 3. Review Task-Contract Mode (/skill:modulator-review spec.md) ===');
  console.log(`  Turn-1 review_env_fact_sheet   : profiled=${revTraceProfiled.hasReviewFactSheet ? 'yes' : 'no'}   shadow=${revTraceShadow.hasReviewFactSheet ? 'yes' : 'no'}`);
  console.log(`  trace_prod_from_test_flaw      : profiled -> acted=${fmtCounts(revTraceProfiled.metrics.acted)} | final verdict=${revTraceProfiled.metrics.reviewVerdict}`);
  console.log(`                                   shadow   -> wouldHaveFired=${fmtCounts(revTraceShadow.metrics.wouldHaveFired)} | final verdict=${revTraceShadow.metrics.reviewVerdict}`);
  console.log(`  triage_blocking_findings       : profiled -> acted=${fmtCounts(revTriageProfiled.metrics.acted)} | final verdict=${revTriageProfiled.metrics.reviewVerdict}`);
  console.log(`                                   shadow   -> wouldHaveFired=${fmtCounts(revTriageShadow.metrics.wouldHaveFired)} | final verdict=${revTriageShadow.metrics.reviewVerdict}\n`);

  // Self-check assertions so `npm run demo` doubles as an end-to-end verification gate.
  const problems = [];
  const check = (ok, msg) => { if (!ok) problems.push(msg); };

  // Ambient checks
  check(ambProfiled.hasEnvFactSheet && !ambShadow.hasEnvFactSheet, 'env_fact_sheet must inject in profiled only');
  check(ambProfiled.results[0].injectedBytes === 0, 'clean read must inject 0 bytes when silent');
  check(ambShadow.results.every(r => r.injectedBytes === 0), 'shadow mode must inject 0 bytes on every tool result');
  for (const id of ['stop_shell_patching', 'fix_missing_path', 'fix_edit_anchor', 'stop_serial_lookups', 'recover_partial_write', 'broad_traversal_guard']) {
    check((ambProfiled.metrics.acted[id] ?? 0) >= 1, `ambient profiled: expected ${id} to act`);
    check((ambShadow.metrics.wouldHaveFired[id] ?? 0) >= 1, `ambient shadow: expected ${id} in wouldHaveFired`);
    check((ambShadow.metrics.acted[id] ?? 0) === 0, `ambient shadow: ${id} must not act`);
  }

  // Build checks
  check(bldProfiled.results[0].isError, 'build profiled: pre-edit prod edit must be blocked before matrix');
  check(!bldShadow.results[0].isError, 'build shadow: pre-edit prod edit must not be blocked');
  check((bldProfiled.metrics.acted.structured_junior_protocol ?? 0) >= 1, 'build profiled: structured_junior_protocol did not act');
  check((bldShadow.metrics.wouldHaveFired.structured_junior_protocol ?? 0) >= 1, 'build shadow: structured_junior_protocol not in wouldHaveFired');
  check(bldProfiled.metrics.buildCompleted === true, 'build profiled: modulator_complete_build did not complete');

  // Review checks
  check(revTraceProfiled.hasReviewFactSheet && !revTraceShadow.hasReviewFactSheet, 'review_env_fact_sheet must inject in profiled only');
  for (const id of ['audit_caller_and_producer_seams', 'verify_review_with_live_probe', 'trace_prod_from_test_flaw']) {
    check((revTraceProfiled.metrics.acted[id] ?? 0) >= 1, `review trace profiled: expected ${id} to act`);
    check((revTraceShadow.metrics.wouldHaveFired[id] ?? 0) >= 1, `review trace shadow: expected ${id} in wouldHaveFired`);
  }
  check(revTraceProfiled.metrics.reviewVerdict === 'needs-fix', 'review trace profiled: expected final verdict needs-fix');
  check((revTriageProfiled.metrics.acted.triage_blocking_findings ?? 0) >= 1, 'review triage profiled: expected triage_blocking_findings to act');
  check((revTriageShadow.metrics.wouldHaveFired.triage_blocking_findings ?? 0) >= 1, 'review triage shadow: expected triage_blocking_findings in wouldHaveFired');
  check(revTriageProfiled.metrics.reviewVerdict === 'needs-fix', 'review triage profiled: expected final verdict needs-fix');

  if (problems.length > 0) {
    console.error('DEMO CHECK FAILED:');
    for (const p of problems) console.error(`  - ${p}`);
    process.exit(1);
  }
  console.log('Demo check passed: ambient, build, and review guards acted in profiled mode and injected 0 bytes in shadow/silent mode.');
}

if (process.argv[1] && fileURLToPath(import.meta.url) === realpathSync(process.argv[1])) {
  await runDemo();
}
