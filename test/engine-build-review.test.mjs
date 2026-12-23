import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { createModulatorSession } from '../src/engine.mjs';

const DEEPSEEK_PROFILE = JSON.parse(
  readFileSync(new URL('../profiles/deepseek-official-v2.profile.json', import.meta.url), 'utf8'),
);

function makeTempDir(prefix = 'pi-mod-br-') {
  return mkdtempSync(join(tmpdir(), prefix));
}

function makeComplexSpec() {
  return {
    path: '.modulator/specs/cache/spec.md',
    title: 'TTL Cache Engine',
    charCount: 5200,
    requirementCount: 6,
    requirements: Array.from({ length: 6 }, (_, i) => ({
      id: `REQ-${i + 1}`,
      title: `Requirement ${i + 1}`,
      body: `Detailed behavioral clause ${i + 1}`,
    })),
    targetFiles: ['src/cache.mjs', 'test/cache.test.mjs'],
    verifyCommands: ['node --test test/cache.test.mjs'],
    difficulty: 'hard',
  };
}

function makeValidMatrixPayload() {
  return JSON.stringify({
    requirements: [
      { id: 'REQ-1', clause: 'Store entries with explicit TTL expiry', edge_or_fault_cases: ['ttl <= 0 rejects'], planned_test_file: 'test/cache.test.mjs' },
      { id: 'REQ-2', clause: 'Evict expired entries before returning', edge_or_fault_cases: ['exact boundary expiry'], planned_test_file: 'test/cache.test.mjs' },
      { id: 'REQ-3', clause: 'Enforce maxEntries LRU eviction cap', edge_or_fault_cases: ['exact N vs N+1 eviction'], planned_test_file: 'test/cache.test.mjs' },
    ],
  });
}

function makeValidCertificationPayload() {
  return JSON.stringify({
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
}

test('build task-contract mode: Turn-0 contract, junior_protocol pre-edit matrix block, artifact isolation, Done-Done gate & refusal cap', () => {
  const cwd = makeTempDir('pi-mod-build-cwd-');
  const scratchDir = makeTempDir('pi-mod-build-scratch-');
  try {
    mkdirSync(join(cwd, 'src'), { recursive: true });
    mkdirSync(join(cwd, 'test'), { recursive: true });
    writeFileSync(join(cwd, 'src/cache.mjs'), 'export class Cache {}\n');

    // Small spec does NOT trigger junior_protocol_gate pre-edit block
    const smallSession = createModulatorSession({
      cwd,
      scratchDir,
      role: 'build',
      profile: DEEPSEEK_PROFILE,
      spec: { path: 'spec.md', title: 'Small fix', charCount: 900, requirementCount: 2, difficulty: 'easy', targetFiles: ['src/cache.mjs'], verifyCommands: [] },
    });
    assert.ok(smallSession.systemSections().modulator_build_contract);
    const smallCall = smallSession.toolCall('edit', { path: 'src/cache.mjs', edits: [{ oldText: 'Cache', newText: 'FastCache' }] });
    assert.equal(smallCall.block, undefined);

    // Complex spec DOES trigger junior_protocol_gate pre-edit block on production edits
    const session = createModulatorSession({
      cwd,
      scratchDir,
      role: 'build',
      profile: DEEPSEEK_PROFILE,
      spec: makeComplexSpec(),
    });

    assert.ok(session.systemSections().modulator_build_contract.includes('modulator_complete_build'));
    const turn1 = session.turn1Message();
    assert.ok(turn1 && turn1.length <= 480);

    // 1. Production file edit before matrix -> BLOCKED
    session.startTurn();
    const blockedEdit = session.toolCall('edit', { path: 'src/cache.mjs', edits: [{ oldText: 'Cache', newText: 'TtlCache' }] });
    assert.ok(blockedEdit.block?.reason.includes('Requirements-to-Test Matrix'));

    // Test file edit is allowed even before matrix
    const testEdit = session.toolCall('write', { path: 'test/cache.test.mjs', content: '// test\n' });
    assert.equal(testEdit.block, undefined);

    // 2. Record valid matrix artifact strictly outside cwd in scratchDir
    const matRes = session.recordArtifact({ kind: 'matrix', payload: makeValidMatrixPayload() });
    assert.equal(matRes.ok, true);
    assert.ok(matRes.path.startsWith(scratchDir), 'artifact must live inside scratchDir, outside git checkout');
    assert.ok(existsSync(matRes.path));
    assert.equal(existsSync(join(cwd, 'junior-protocol')), false);

    // Now production edit succeeds!
    const allowedEdit = session.toolCall('edit', { path: 'src/cache.mjs', edits: [{ oldText: 'Cache', newText: 'TtlCache' }] });
    assert.equal(allowedEdit.block, undefined);
    session.toolResult({ toolName: 'edit', input: { path: 'src/cache.mjs' }, content: 'ok', isError: false });

    // 3. Premature completion without certification/tests -> refused ONCE
    const refuse1 = session.evaluateBuildCompletion({ summary: 'done', tests_run: [] });
    assert.equal(refuse1.ok, false);
    assert.ok(refuse1.refusal.includes('done-done') || refuse1.refusal.includes('Done-Done') || refuse1.refusal.includes('certification'));

    // 4. Shared completion refusals cap (1) guarantees 2nd call never deadlocks
    const accept2 = session.evaluateBuildCompletion({ summary: 'done', tests_run: ['node --test'] });
    assert.equal(accept2.ok, true);
    assert.equal(session.summary().completed, true);

    // beforeSettle stays silent after completion
    assert.equal(session.beforeSettle().nudge, undefined);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
    rmSync(scratchDir, { recursive: true, force: true });
  }
});

test('build task-contract mode: happy path with Markdown matrix, certification, test file, and green run passes on 1st attempt', () => {
  const cwd = makeTempDir('pi-mod-happy-cwd-');
  const scratchDir = makeTempDir('pi-mod-happy-scratch-');
  try {
    const session = createModulatorSession({
      cwd,
      scratchDir,
      role: 'build',
      profile: DEEPSEEK_PROFILE,
      spec: makeComplexSpec(),
    });

    // Markdown table payload works seamlessly for modulator_artifact({ kind: 'matrix', ... })
    const mdMatrix = [
      '| ID | Clause | Edge Cases | Test File |',
      '| --- | --- | --- | --- |',
      '| REQ-1 | Store entries with explicit TTL expiry | ttl <= 0 rejects | test/cache.test.mjs |',
      '| REQ-2 | Evict expired entries before returning | exact boundary expiry | test/cache.test.mjs |',
      '| REQ-3 | Enforce maxEntries LRU eviction cap | exact N vs N+1 | test/cache.test.mjs |',
    ].join('\n');
    const matRes = session.recordArtifact({ kind: 'matrix', payload: mdMatrix });
    assert.equal(matRes.ok, true);

    session.startTurn();
    assert.equal(session.toolCall('write', { path: 'src/cache.mjs', content: 'export const ok = true;\n' }).block, undefined);
    session.toolResult({ toolName: 'write', input: { path: 'src/cache.mjs', content: 'export const ok = true;\n' }, content: 'ok', isError: false });
    session.toolResult({ toolName: 'write', input: { path: 'test/cache.test.mjs', content: 'export {};\n' }, content: 'ok', isError: false });
    session.toolResult({ toolName: 'bash', input: { command: 'node --test test/cache.test.mjs' }, content: 'pass 3\nfail 0', isError: false });

    const certRes = session.recordArtifact({ kind: 'certification', payload: makeValidCertificationPayload() });
    assert.equal(certRes.ok, true);

    // beforeSettle nudges at most once before completion
    const settle1 = session.beforeSettle();
    assert.ok(settle1.nudge?.includes('modulator_complete_build'));
    const settle2 = session.beforeSettle();
    assert.equal(settle2.nudge, undefined);

    const complete = session.evaluateBuildCompletion({
      summary: 'Implemented TTL cache with full tests',
      tests_run: ['node --test test/cache.test.mjs'],
    });
    assert.equal(complete.ok, true);
    assert.equal(session.summary().completed, true);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
    rmSync(scratchDir, { recursive: true, force: true });
  }
});

test('build completion gates: green_checkpoint_guard regression, cold_diff_audit, and verification_gate (blackbox/mutant)', () => {
  const cwd = makeTempDir('pi-mod-gates-');
  try {
    execFileSync('git', ['init', '-q'], { cwd });
    execFileSync('git', ['config', 'user.email', 'test@example.com'], { cwd });
    execFileSync('git', ['config', 'user.name', 'Test User'], { cwd });
    mkdirSync(join(cwd, 'src'), { recursive: true });
    writeFileSync(join(cwd, 'src/a.mjs'), 'export const a = 1;\n');
    execFileSync('git', ['add', '-A'], { cwd });
    execFileSync('git', ['commit', '-q', '-m', 'init'], { cwd });

    // 1. Green checkpoint completion refusal when currently regressed
    const greenProfile = {
      schema_version: 'pathguided-modulator-profile/v1',
      profile_id: 'green-only',
      version: '1.0.0',
      composition: { max_turn0_tokens: 350, max_nudges_per_turn: 2, shared_completion_refusals: 1 },
      rules: [
        {
          id: 'keep_best_green_checkpoint',
          primitive: 'green_checkpoint_guard',
          role: 'build',
          mode: 'ambient',
          priority: 87,
          max_doses: 2,
          cooldown_turns: 0,
          params: { min_regressed_cycles: 2 },
          templates: {
            completion_reason: 'Regressed from green {{green_tree_sha}}.',
            completion_remedy: 'Restore or fix before completing.',
          },
        },
      ],
    };
    const gs = createModulatorSession({ cwd, role: 'build', profile: greenProfile });
    gs.startTurn();
    gs.toolResult({ toolName: 'bash', input: { command: 'node --test' }, content: 'ok 1', isError: false });
    gs.toolResult({ toolName: 'edit', input: { path: 'src/a.mjs' }, content: 'ok', isError: false });
    gs.toolResult({ toolName: 'bash', input: { command: 'node --test' }, content: 'AssertionError: failed', isError: true });
    const gRefuse = gs.evaluateBuildCompletion({ summary: 'done' });
    assert.equal(gRefuse.ok, false);
    assert.ok(gRefuse.refusal.includes('Regressed from green'));

    // 2. cold_diff_audit + verification_gate (blackbox_contract)
    const verifyProfile = {
      schema_version: 'pathguided-modulator-profile/v1',
      profile_id: 'verify-only',
      version: '1.0.0',
      composition: { max_turn0_tokens: 350, max_nudges_per_turn: 2, shared_completion_refusals: 1 },
      rules: [
        {
          id: 'audit_own_diff_cold',
          primitive: 'cold_diff_audit',
          role: 'build',
          mode: 'task_contract',
          priority: 85,
          max_doses: 1,
          cooldown_turns: 0,
          params: { min_changed_lines: 5 },
          templates: {
            nudge: '[cold-diff] Inspect {{changed_lines}} changed lines.',
            completion_refusal: 'Audit {{changed_lines}} lines via git diff first.',
          },
        },
        {
          id: 'verify_blackbox_contract',
          primitive: 'verification_gate',
          role: 'build',
          mode: 'task_contract',
          priority: 80,
          max_doses: 1,
          cooldown_turns: 0,
          params: { kind: 'blackbox_contract' },
          templates: { completion_refusal: 'Run an external black-box probe first.' },
        },
      ],
    };
    writeFileSync(join(cwd, 'src/a.mjs'), Array.from({ length: 12 }, (_, i) => `export const x${i} = ${i};`).join('\n') + '\n');
    const vs = createModulatorSession({ cwd, role: 'build', profile: verifyProfile });
    vs.startTurn();
    vs.toolResult({ toolName: 'edit', input: { path: 'src/a.mjs' }, content: 'ok', isError: false });
    const firstGreen = vs.toolResult({ toolName: 'bash', input: { command: 'node --test' }, content: 'ok 1', isError: false });
    assert.equal(firstGreen.notes.length, 1);
    assert.ok(firstGreen.notes[0].includes('[cold-diff] Inspect'));

    // After running git diff, cold_diff_audit passes and blackbox_contract refuses
    vs.toolResult({ toolName: 'bash', input: { command: 'git diff' }, content: '+export const x0 = 0;', isError: false });
    const bbRefuse = vs.evaluateBuildCompletion({ summary: 'done' });
    assert.equal(bbRefuse.ok, false);
    assert.ok(bbRefuse.refusal.includes('black-box probe'));
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test('review task-contract mode with deepseek-official-v2: review_env_fact_sheet, inspection nudges, and verdict gates', () => {
  const cwd = makeTempDir('pi-mod-rev-');
  try {
    writeFileSync(join(cwd, 'package.json'), JSON.stringify({ name: 'demo' }));

    // 1. review_env_fact_sheet (<= 640c, includes review_fs & allowlisted env, redacts secrets)
    const rev = createModulatorSession({
      cwd,
      role: 'review',
      profile: DEEPSEEK_PROFILE,
      env: { ...process.env, CARGO_NET_OFFLINE: 'true', MIX_HOME: 'my-secret-token-value' },
    });
    assert.equal(rev.targetThinking(), 'max');
    const turn1 = rev.turn1Message();
    assert.ok(turn1 && turn1.length <= 640);
    assert.ok(turn1.includes('review_fs: checkout=read-only'));
    assert.ok(turn1.includes('CARGO_NET_OFFLINE=true'));
    assert.ok(!turn1.includes('my-secret-token-value'), 'secret-like env values must be redacted');

    // 2. review_inspection_nudges: seam audit at 2 tool calls, live probe at 4 tool calls (0 exec)
    rev.startTurn();
    const r1 = rev.toolResult({ toolName: 'read', input: { path: 'package.json' }, content: '{}', isError: false });
    assert.deepEqual(r1.notes, []);

    const r2 = rev.toolResult({ toolName: 'bash', input: { command: 'git diff HEAD~1' }, content: 'diff', isError: false });
    assert.equal(r2.notes.length, 1);
    assert.ok(r2.notes[0].includes('Review seam audit'));

    rev.startTurn();
    rev.toolResult({ toolName: 'grep', input: { pattern: 'foo' }, content: 'src/a.mjs:1', isError: false });
    const r4 = rev.toolResult({ toolName: 'read', input: { path: 'src/a.mjs' }, content: 'export const a = 1;', isError: false });
    assert.equal(r4.notes.length, 1);
    assert.ok(r4.notes[0].includes('Review live probe'));

    // 3. escalate_demoted_finding: refuses pass when limitations bury a spec mismatch
    const demotedRefusal = rev.evaluateReviewCompletion({
      verdict: 'pass',
      findings: [],
      limitations: ['Noted a minor spec mismatch on empty input, treated as advisory since no current caller is affected.'],
    });
    assert.equal(demotedRefusal.ok, false);
    assert.ok(demotedRefusal.refusal.includes('non-actionable/advisory'));

    // Shared completion refusal cap (1): 2nd call accepted cleanly
    const afterCap = rev.evaluateReviewCompletion({
      verdict: 'pass',
      findings: [],
      limitations: ['Environment lacks browser binary'],
    });
    assert.equal(afterCap.ok, true);
    assert.equal(rev.summary().completed, true);

    // 4. Live probe stays SILENT if an execution command ran before call #4
    const revWithProbe = createModulatorSession({ cwd, role: 'review', profile: DEEPSEEK_PROFILE });
    revWithProbe.startTurn();
    revWithProbe.toolResult({ toolName: 'read', input: { path: 'package.json' }, content: '{}', isError: false });
    revWithProbe.toolResult({ toolName: 'bash', input: { command: 'node -e "console.log(1)"' }, content: '1', isError: false });
    revWithProbe.startTurn();
    revWithProbe.toolResult({ toolName: 'read', input: { path: 'package.json' }, content: '{}', isError: false });
    const r4WithExec = revWithProbe.toolResult({ toolName: 'read', input: { path: 'package.json' }, content: '{}', isError: false });
    assert.deepEqual(r4WithExec.notes, [], 'live probe nudge must stay silent once an exec command ran');

    // 5. triage_blocking_findings: refuses needs-fix with > 3 actionable blockers
    const revTriage = createModulatorSession({ cwd, role: 'review', profile: DEEPSEEK_PROFILE });
    const triageRefusal = revTriage.evaluateReviewCompletion({
      verdict: 'needs-fix',
      findings: [
        { id: 'F1', severity: 'HIGH', file: 'src/a.mjs', actionable: true, title: 'Bug 1' },
        { id: 'F2', severity: 'MED', file: 'src/b.mjs', actionable: true, title: 'Bug 2' },
        { id: 'F3', severity: 'MED', file: 'src/c.mjs', actionable: true, title: 'Bug 3' },
        { id: 'F4', severity: 'LOW', file: 'src/d.mjs', actionable: true, title: 'Nit 4' },
      ],
    });
    assert.equal(triageRefusal.ok, false);
    assert.ok(triageRefusal.refusal.includes('4 actionable blocking findings'));

    // 6. trace_prod_from_test_flaw: refuses needs-fix citing only test files
    const revTestOnly = createModulatorSession({ cwd, role: 'review', profile: DEEPSEEK_PROFILE });
    const testOnlyRefusal = revTestOnly.evaluateReviewCompletion({
      verdict: 'needs-fix',
      findings: [
        { id: 'F1', severity: 'MED', file: 'test/cache.test.mjs', actionable: true, title: 'Weak assertion in test' },
      ],
    });
    assert.equal(testOnlyRefusal.ok, false);
    assert.ok(testOnlyRefusal.refusal.includes('tests or evidence'));

    // Clean pass with benign limitations succeeds immediately
    const revClean = createModulatorSession({ cwd, role: 'review', profile: DEEPSEEK_PROFILE });
    assert.equal(
      revClean.evaluateReviewCompletion({
        verdict: 'pass',
        findings: [],
        limitations: ['Did not execute external network integration tests in offline sandbox.'],
      }).ok,
      true,
    );
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test('cross-model review gates: verify_runtime_claim, require_reachable_witness, calibration_over_pass_or_reject, and beforeSettle', () => {
  const cwd = makeTempDir('pi-mod-xrev-');
  try {
    const profile = {
      schema_version: 'pathguided-modulator-profile/v1',
      profile_id: 'frontier-review-test',
      version: '1.0.0',
      composition: { max_turn0_tokens: 350, max_nudges_per_turn: 2, shared_completion_refusals: 1 },
      calibration: {
        review_dev_record: 'Dev record: missed 3 subtle production regressions.',
        review_tendency: 'rubber-stamping green tests',
      },
      rules: [
        {
          id: 'verify_runtime_claim',
          primitive: 'review_verdict_gates',
          role: 'review',
          mode: 'task_contract',
          priority: 90,
          max_doses: 1,
          cooldown_turns: 0,
          params: { kind: 'verify_runtime_claim' },
          templates: {
            reason: 'Unverified runtime claim ({{claim_summary}}).',
            remedy: 'Run a live command to verify.',
          },
        },
        {
          id: 'require_reachable_witness',
          primitive: 'review_verdict_gates',
          role: 'review',
          mode: 'task_contract',
          priority: 87,
          max_doses: 1,
          cooldown_turns: 0,
          params: { kind: 'require_reachable_witness' },
          templates: {
            reason: 'Missing reachable witness for {{finding_summary}}.',
            remedy: 'Cite a concrete caller file:line.',
          },
        },
        {
          id: 'counter_over_pass',
          primitive: 'review_verdict_gates',
          role: 'review',
          mode: 'task_contract',
          priority: 60,
          max_doses: 1,
          cooldown_turns: 0,
          params: { kind: 'calibration_over_pass_or_reject', direction: 'over-pass' },
          templates: {
            reason: 'Calibration check: {{dev_record}} ({{tendency}}).',
            remedy: 'Re-check changed production paths.',
          },
        },
      ],
    };

    // 1. verify_runtime_claim refuses needs-fix on .mjs with 0 exec commands
    const s1 = createModulatorSession({ cwd, role: 'review', profile });
    const r1 = s1.evaluateReviewCompletion({
      verdict: 'needs-fix',
      findings: [{ id: 'F1', severity: 'HIGH', file: 'src/app.mjs', actionable: true, title: 'Throws TypeError at runtime' }],
    });
    assert.equal(r1.ok, false);
    assert.ok(r1.refusal.includes('Unverified runtime claim'));

    // 2. After running an exec probe, verify_runtime_claim passes and require_reachable_witness catches unwitnessed null claim
    const s2 = createModulatorSession({ cwd, role: 'review', profile });
    s2.startTurn();
    s2.toolResult({ toolName: 'bash', input: { command: 'node -e "console.log(1)"' }, content: '1', isError: false });
    const r2 = s2.evaluateReviewCompletion({
      verdict: 'needs-fix',
      findings: [{ id: 'F1', severity: 'MED', file: 'src/app.mjs', actionable: true, title: 'Crashes if caller passes null input' }],
    });
    assert.equal(r2.ok, false);
    assert.ok(r2.refusal.includes('Missing reachable witness'));

    // With a concrete caller witness, needs-fix is accepted
    const s3 = createModulatorSession({ cwd, role: 'review', profile });
    s3.startTurn();
    s3.toolResult({ toolName: 'bash', input: { command: 'node -e "console.log(1)"' }, content: '1', isError: false });
    const r3 = s3.evaluateReviewCompletion({
      verdict: 'needs-fix',
      findings: [{ id: 'F1', severity: 'HIGH', file: 'src/app.mjs', actionable: true, title: 'Null crash', evidence: 'Reproduced via src/cli.mjs:42 called from main()' }],
    });
    assert.equal(r3.ok, true);

    // 3. calibration_over_pass_or_reject refuses pass once with dev_record
    const s4 = createModulatorSession({ cwd, role: 'review', profile });
    const settle = s4.beforeSettle();
    assert.ok(settle.nudge?.includes('modulator_complete_review'));
    assert.equal(s4.beforeSettle().nudge, undefined);

    const r4 = s4.evaluateReviewCompletion({ verdict: 'pass', findings: [] });
    assert.equal(r4.ok, false);
    assert.ok(r4.refusal.includes('Dev record: missed 3 subtle production regressions.'));
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});
