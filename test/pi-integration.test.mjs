import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { loadHostPi } from '../demo/run-demo.mjs';
import { metricsFromEvents } from '../src/run-metrics.mjs';

const EXTENSION = fileURLToPath(new URL('../extensions/modulator.ts', import.meta.url));
const SKILLS_DIR = fileURLToPath(new URL('../skills', import.meta.url));

const { piAgent, piAi } = await loadHostPi();

function makeComplexSpecMarkdown() {
  const reqs = Array.from({ length: 6 }, (_, i) => [
    `### REQ-${i + 1}: Invariant ${i + 1}`,
    `The module MUST uphold deterministic behavior for requirement ${i + 1} across empty, boundary, `
      + `and fault inputs while preserving caller-owned state and reporting structured errors. `.repeat(8),
  ].join('\n'));
  return [
    '# Cache Module Spec',
    '',
    '## Overview & Scope',
    'Implement `src/cache.mjs` and tests in `test/cache.test.mjs`.',
    '',
    '## Shared Contracts',
    '- Export `createCache()`.',
    '',
    '## Requirements',
    ...reqs,
    '',
    '## Acceptance & Verification',
    '- `node --test test/cache.test.mjs`',
  ].join('\n');
}

function makeWorkspace() {
  const outer = mkdtempSync(join(tmpdir(), 'pi-mod-int-'));
  const dir = join(outer, 'repo');
  mkdirSync(dir, { recursive: true });
  const files = {
    'package.json': '{ "name": "int-test", "type": "module" }\n',
    'README.md': '# Integration Fixture\n',
    'spec.md': makeComplexSpecMarkdown(),
    'src/routes.mjs': "export const routes = [\n  '/',\n  '/login',\n];\n",
    'src/cache.mjs': 'export function createCache() {\n  return { get: () => undefined, set: () => {} };\n}\n',
    'test/routes.test.mjs': "import test from 'node:test';\nimport assert from 'node:assert/strict';\ntest('ok', () => assert.ok(true));\n",
  };
  for (const [rel, content] of Object.entries(files)) {
    mkdirSync(join(dir, rel, '..'), { recursive: true });
    writeFileSync(join(dir, rel), content);
  }
  execFileSync('git', ['init', '-q'], { cwd: dir });
  execFileSync('git', ['config', 'user.email', 'test@example.invalid'], { cwd: dir });
  execFileSync('git', ['config', 'user.name', 'Test'], { cwd: dir });
  execFileSync('git', ['add', '.'], { cwd: dir });
  execFileSync('git', ['commit', '-q', '-m', 'init'], { cwd: dir });
  return { outer, dir };
}

async function runInProcessPi({
  provider = 'deepseek',
  modelId = 'deepseek-flash',
  prompt,
  responses,
  env = {},
}) {
  const { outer, dir } = makeWorkspace();
  const agentDir = mkdtempSync(join(tmpdir(), 'pi-mod-int-agent-'));
  const envPatch = {
    MODULATOR_SHADOW: '',
    PI_MODULATOR_PROFILE: 'deepseek-official-v2',
    PI_MODULATOR_ROLE: 'ambient',
    PI_MODULATOR_SPEC: '',
    PI_MODULATOR_OFF: '',
    ...env,
  };
  const prevEnv = {};
  for (const [k, v] of Object.entries(envPatch)) {
    prevEnv[k] = process.env[k];
    if (v === '') delete process.env[k];
    else process.env[k] = v;
  }

  try {
    const faux = piAi.fauxProvider({
      provider,
      models: [{ id: modelId, reasoning: true }],
    });
    const contexts = [];
    faux.setResponses(responses.map(fn => ctx => {
      contexts.push(ctx);
      return fn(ctx);
    }));

    const modelRuntime = await piAgent.ModelRuntime.create({
      authPath: join(agentDir, 'auth.json'),
      modelsPath: null,
      allowModelNetwork: false,
    });
    modelRuntime.registerNativeProvider(faux.provider);
    const model = modelRuntime.getModel(provider, modelId);

    const resourceLoader = new piAgent.DefaultResourceLoader({
      cwd: dir,
      agentDir,
      noExtensions: true,
      noSkills: true,
      additionalExtensionPaths: [EXTENSION],
      additionalSkillPaths: [SKILLS_DIR],
    });
    await resourceLoader.reload();
    assert.deepEqual(resourceLoader.getExtensions().errors, []);

    const { session } = await piAgent.createAgentSession({
      cwd: dir,
      agentDir,
      modelRuntime,
      resourceLoader,
      model,
      sessionManager: piAgent.SessionManager.inMemory(),
    });
    await session.bindExtensions({});

    const events = [];
    const toolResults = [];
    session.subscribe(event => {
      events.push(event);
      if (event.type === 'message_end' && event.message.role === 'toolResult') {
        const texts = (event.message.content ?? []).filter(b => b?.type === 'text').map(b => String(b.text ?? ''));
        toolResults.push({
          toolName: event.message.toolName,
          isError: Boolean(event.message.isError),
          firstText: texts[0] ?? '',
          appendedTexts: texts.slice(1),
          details: event.message.details ?? {},
        });
      }
    });

    await session.prompt(prompt);

    return {
      cwd: dir,
      agentDir,
      contexts,
      events,
      toolResults,
      metrics: metricsFromEvents(events),
      activeTools: session.getActiveToolNames(),
      gitStatus: execFileSync('git', ['status', '--porcelain'], { cwd: dir, encoding: 'utf8' }),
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

test('Pi integration: ambient hooks fire on habits, stay zero-byte when silent, and respect shadow & model match', async () => {
  const steps = [
    () => piAi.fauxAssistantMessage([piAi.fauxToolCall('read', { path: 'README.md' })], { stopReason: 'toolUse' }),
    () => piAi.fauxAssistantMessage([piAi.fauxToolCall('bash', { command: "cat > src/tmp.mjs <<'EOF'\nexport const x = 1;\nEOF" })], { stopReason: 'toolUse' }),
    () => piAi.fauxAssistantMessage([piAi.fauxToolCall('read', { path: 'test/missing.test.mjs' })], { stopReason: 'toolUse' }),
    () => piAi.fauxAssistantMessage([piAi.fauxToolCall('edit', {
      path: 'src/routes.mjs',
      edits: [
        { oldText: 'export const routes = [', newText: '// Routes\nexport const routes = [' },
        { oldText: "export const routes = [\n  '/',", newText: "export const routes = [\n  '/',\n  '/health'," },
      ],
    })], { stopReason: 'toolUse' }),
    () => piAi.fauxAssistantMessage([piAi.fauxToolCall('write', { path: 'src/trunc.mjs', content: 'export function broken() {\n  return 1;\n' })], { stopReason: 'toolUse' }),
    () => piAi.fauxAssistantMessage([piAi.fauxToolCall('bash', { command: 'grep -rn routes ..' })], { stopReason: 'toolUse' }),
    () => piAi.fauxAssistantMessage('Done.'),
  ];

  const profiled = await runInProcessPi({ prompt: 'Inspect and edit routes.', responses: steps });
  assert.ok(profiled.activeTools.includes('grep'));
  assert.ok(profiled.activeTools.includes('find'));
  assert.ok(profiled.activeTools.includes('ls'));
  assert.ok(JSON.stringify(profiled.contexts[0]).includes('[env-fact-sheet]'));

  // Clean read injects 0 notes
  assert.deepEqual(profiled.toolResults[0].appendedTexts, []);
  // Shell heredoc guard fires
  assert.ok(profiled.toolResults[1].appendedTexts.some(t => t.includes('[edit-tool notice]')));
  // Missing path inventory fires
  assert.ok(profiled.toolResults[2].appendedTexts.some(t => t.includes('[path inventory]')));
  // Overlapping multi-hunk edit folded in place and succeeded
  assert.equal(profiled.toolResults[3].isError, false);
  // Partial write truncation detected
  assert.ok(profiled.toolResults[4].appendedTexts.some(t => t.includes('[partial-write check]')));
  // Broad traversal blocked
  assert.equal(profiled.toolResults[5].isError, true);
  assert.ok(profiled.toolResults[5].firstText.includes('Refused broad recursive traversal'));

  for (const id of ['env_fact_sheet', 'stop_shell_patching', 'fix_missing_path', 'fix_edit_anchor', 'recover_partial_write', 'broad_traversal_guard']) {
    assert.ok((profiled.metrics.acted[id] ?? 0) >= 1, `expected ${id} in acted metrics`);
  }

  // Shadow mode: 0 bytes injected on every tool result, no blocks, telemetry recorded in wouldHaveFired
  const shadow = await runInProcessPi({
    prompt: 'Inspect and edit routes.',
    responses: steps,
    env: { MODULATOR_SHADOW: '1' },
  });
  assert.equal(JSON.stringify(shadow.contexts[0]).includes('[env-fact-sheet]'), false);
  assert.ok(shadow.toolResults.every(r => r.appendedTexts.length === 0));
  assert.equal(shadow.toolResults[5].isError, false, 'shadow mode must not block traversal');
  for (const id of ['stop_shell_patching', 'fix_missing_path', 'fix_edit_anchor', 'recover_partial_write', 'broad_traversal_guard']) {
    assert.ok((shadow.metrics.wouldHaveFired[id] ?? 0) >= 1, `expected ${id} in wouldHaveFired`);
  }

  // Unmatched model: profile stays inactive
  const unmatched = await runInProcessPi({
    provider: 'anthropic',
    modelId: 'claude-opus-4-6',
    prompt: 'Read README.',
    responses: [
      () => piAi.fauxAssistantMessage([piAi.fauxToolCall('bash', { command: "cat > src/tmp.mjs <<'EOF'\nexport const x = 1;\nEOF" })], { stopReason: 'toolUse' }),
      () => piAi.fauxAssistantMessage('Done.'),
    ],
  });
  assert.equal(JSON.stringify(unmatched.contexts[0]).includes('[env-fact-sheet]'), false);
  assert.deepEqual(unmatched.toolResults[0].appendedTexts, []);
  assert.deepEqual(unmatched.metrics.acted, {});
});

test('Pi integration: /skill:modulator-build blocks pre-edit without matrix, records artifact outside repo, and completes build cleanly', async () => {
  const matrix = JSON.stringify({
    requirements: [
      { id: 'REQ-1', clause: 'Enforce invariant 1 across boundary inputs', edge_or_fault_cases: ['empty key'], planned_test_file: 'test/cache.test.mjs' },
      { id: 'REQ-2', clause: 'Enforce invariant 2 across fault inputs', edge_or_fault_cases: ['negative ttl'], planned_test_file: 'test/cache.test.mjs' },
      { id: 'REQ-3', clause: 'Preserve caller-owned state without mutation', edge_or_fault_cases: ['frozen input'], planned_test_file: 'test/cache.test.mjs' },
    ],
  });
  const cert = JSON.stringify({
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

  const run = await runInProcessPi({
    prompt: '/skill:modulator-build spec.md',
    responses: [
      // Attempt production edit before matrix -> BLOCKED
      () => piAi.fauxAssistantMessage([piAi.fauxToolCall('edit', { path: 'src/cache.mjs', edits: [{ oldText: 'undefined', newText: 'null' }] })], { stopReason: 'toolUse' }),
      // Submit matrix via modulator_artifact
      () => piAi.fauxAssistantMessage([piAi.fauxToolCall('modulator_artifact', { kind: 'matrix', payload: matrix })], { stopReason: 'toolUse' }),
      // Now edit production file & add test file
      () => piAi.fauxAssistantMessage([
        piAi.fauxToolCall('write', { path: 'src/cache.mjs', content: 'export function createCache() {\n  const m = new Map();\n  return { get: k => m.get(k), set: (k, v) => m.set(k, v) };\n}\n' }),
        piAi.fauxToolCall('write', { path: 'test/cache.test.mjs', content: "import test from 'node:test';\nimport assert from 'node:assert/strict';\nimport { createCache } from '../src/cache.mjs';\ntest('cache', () => { const c = createCache(); c.set('k', 42); assert.equal(c.get('k'), 42); });\n" }),
      ], { stopReason: 'toolUse' }),
      // Run tests & commit cleanly
      () => piAi.fauxAssistantMessage([piAi.fauxToolCall('bash', { command: 'node --test test/cache.test.mjs && git add src/cache.mjs test/cache.test.mjs && git commit -q -m "feat: cache"' })], { stopReason: 'toolUse' }),
      // Record certification & complete build
      () => piAi.fauxAssistantMessage([
        piAi.fauxToolCall('modulator_artifact', { kind: 'certification', payload: cert }),
        piAi.fauxToolCall('modulator_complete_build', { summary: 'Implemented cache and verified all requirements.', tests_run: ['node --test test/cache.test.mjs'] }),
      ], { stopReason: 'toolUse' }),
    ],
  });

  assert.ok(run.activeTools.includes('modulator_artifact'));
  assert.ok(run.activeTools.includes('modulator_complete_build'));
  assert.ok(!run.activeTools.includes('modulator_complete_review'));
  assert.ok(JSON.stringify(run.contexts[0]).includes('Read the specification and target source files in parallel batches.'));

  // Step 1 blocked
  assert.equal(run.toolResults[0].isError, true);
  assert.ok(run.toolResults[0].firstText.includes('[junior-protocol pre-edit matrix]'));

  // Artifact recorded outside git checkout
  assert.equal(run.toolResults[1].isError, false);
  assert.ok(String(run.toolResults[1].details.path).includes('modulator-scratch'));
  assert.equal(run.gitStatus.trim(), '', 'git checkout must remain clean (no artifacts written inside repo)');

  // Production edit succeeded after matrix
  assert.equal(run.toolResults[2].isError, false);

  // Build completed cleanly via terminate: true
  assert.equal(run.metrics.buildCompleted, true);
  assert.ok((run.metrics.acted.structured_junior_protocol ?? 0) >= 1);
});

test('Pi integration: /skill:modulator-review enforces verdict refusal and accepts grounded resubmission', async () => {
  const run = await runInProcessPi({
    prompt: '/skill:modulator-review spec.md',
    responses: [
      () => piAi.fauxAssistantMessage([
        piAi.fauxToolCall('read', { path: 'src/cache.mjs' }),
        piAi.fauxToolCall('read', { path: 'test/routes.test.mjs' }),
      ], { stopReason: 'toolUse' }),
      () => piAi.fauxAssistantMessage([
        piAi.fauxToolCall('modulator_complete_review', {
          verdict: 'needs-fix',
          summary: 'Test-only flaw.',
          findings: [{ id: 'F1', severity: 'MED', category: 'evidence', file: 'test/routes.test.mjs', actionable: true, title: 'Vacuous test' }],
        }),
      ], { stopReason: 'toolUse' }),
      () => piAi.fauxAssistantMessage([
        piAi.fauxToolCall('modulator_complete_review', {
          verdict: 'needs-fix',
          summary: 'Production bug traced from test flaw.',
          findings: [{ id: 'F1', severity: 'HIGH', category: 'correctness', file: 'src/cache.mjs', symbol: 'createCache', actionable: true, title: 'get() always returns undefined' }],
        }),
      ], { stopReason: 'toolUse' }),
    ],
  });

  assert.ok(run.activeTools.includes('modulator_complete_review'));
  assert.ok(!run.activeTools.includes('modulator_complete_build'));
  assert.ok(JSON.stringify(run.contexts[0]).includes('review_fs: checkout=read-only'));

  // Seam audit nudge fired on the 2nd completed parallel read
  assert.ok(
    run.toolResults.slice(0, 2).some(r => r.appendedTexts.some(t => t.includes('[Review seam audit]'))),
    'expected [Review seam audit] nudge on one of the two parallel read results',
  );

  // First completion refused by trace_prod_from_test_flaw
  const firstComplete = run.toolResults[2];
  assert.equal(firstComplete.toolName, 'modulator_complete_review');
  assert.equal(firstComplete.isError, true);
  assert.ok(firstComplete.firstText.includes('tests or evidence'));
  assert.ok(firstComplete.details.modulator.some(e => e.ruleId === 'trace_prod_from_test_flaw' && e.action === 'refuse_completion'));

  // Resubmission accepted cleanly
  const secondComplete = run.toolResults[3];
  assert.equal(secondComplete.toolName, 'modulator_complete_review');
  assert.equal(secondComplete.isError, false);
  assert.equal(run.metrics.reviewVerdict, 'needs-fix');
  assert.equal(run.metrics.reviewFindingsCount, 1);
  assert.equal(run.metrics.acted.trace_prod_from_test_flaw, 1);
});

test('Pi integration: agent_before_settle forces one continuation turn when model stops without calling completion tool', async () => {
  const run = await runInProcessPi({
    prompt: '/skill:modulator-review',
    responses: [
      // Turn 1: model tries to stop with prose only
      () => piAi.fauxAssistantMessage('Looks good to me!'),
      // Turn 2 (forced by agent_before_settle): model calls modulator_complete_review
      () => piAi.fauxAssistantMessage([
        piAi.fauxToolCall('modulator_complete_review', {
          verdict: 'pass',
          summary: 'Audited files; no defects found.',
          findings: [],
          limitations: [],
        }),
      ], { stopReason: 'toolUse' }),
    ],
  });

  assert.equal(run.contexts.length, 2, 'agent_before_settle must force a second turn');
  assert.ok(JSON.stringify(run.contexts[1]).includes('modulator_complete_review'));
  assert.equal(run.metrics.acted.before_settle_contract, 1);
  assert.equal(run.metrics.reviewVerdict, 'pass');
});
