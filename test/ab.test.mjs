import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { chmodSync, existsSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  buildArmPiInvocation,
  captureCandidatePatch,
  collectResults,
  detectInfraError,
  extractReviewFindingsForRepair,
  gradeRun,
  mergePhaseMetrics,
  parseAbArgs,
  readCheckReport,
  summarizeResults,
  validateRunOptions,
} from '../scripts/ab.mjs';
import { metricsFromEvents, metricsFromJsonl } from '../src/run-metrics.mjs';

const AB_SCRIPT = fileURLToPath(new URL('../scripts/ab.mjs', import.meta.url));

test('run-metrics: parses JSONL turns, tool calls, usage/cost, modulator acted/shadow, and build/review completions', () => {
  const lines = [
    'not valid json diagnostic line',
    JSON.stringify({
      type: 'message_end',
      message: { role: 'custom', customType: 'modulator-env-facts', content: '[env-fact-sheet]' },
    }),
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'assistant',
        content: [{ type: 'toolCall', name: 'bash', arguments: { command: 'cat > a.mjs <<EOF\nEOF' } }],
        usage: { input: 1000, output: 120, cacheRead: 400, cacheWrite: 50, cost: { total: 0.0012345 } },
      },
    }),
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'toolResult',
        toolName: 'bash',
        isError: false,
        content: [{ type: 'text', text: 'ok' }],
        details: {
          modulator: [
            { ruleId: 'stop_shell_patching', primitive: 'shell_patch_guard', action: 'nudge' },
            { ruleId: 'fix_edit_anchor', primitive: 'edit_ergonomics', action: 'would_have_fired' },
          ],
        },
      },
    }),
    JSON.stringify({ type: 'turn_end' }),
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'assistant',
        content: [
          { type: 'toolCall', name: 'edit', arguments: {} },
          { type: 'toolCall', name: 'read', arguments: {} },
        ],
        stopReason: 'toolUse',
        usage: { input: 500, output: 80, cacheRead: 200, cost: { total: 0.002 } },
      },
    }),
    // Blocked tool_call (short-circuited without details.modulator)
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'toolResult',
        toolName: 'edit',
        isError: true,
        content: [{ type: 'text', text: '[junior-protocol pre-edit matrix] Submit a matrix first.' }],
        details: {},
      },
    }),
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'toolResult',
        toolName: 'bash',
        isError: true,
        content: [{ type: 'text', text: '[safety] Refused broad recursive traversal of "..".' }],
        details: {},
      },
    }),
    JSON.stringify({ type: 'turn_end' }),
    JSON.stringify({
      type: 'entry_appended',
      entry: { type: 'custom_message', customType: 'modulator-settle', content: '[modulator] finalize' },
    }),
    // Refused completion does NOT set buildCompleted
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'toolResult',
        toolName: 'modulator_complete_build',
        isError: true,
        content: [{ type: 'text', text: 'refused' }],
        details: { ok: false, modulator: [{ ruleId: 'structured_junior_protocol', action: 'refuse_completion' }] },
      },
    }),
    // Accepted build completion
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'toolResult',
        toolName: 'modulator_complete_build',
        isError: false,
        content: [{ type: 'text', text: 'Build completion accepted.' }],
        details: { ok: true, modulator: [] },
      },
    }),
    JSON.stringify({ type: 'turn_end' }),
  ];

  const m = metricsFromJsonl(lines.join('\n'));
  assert.equal(m.turns, 3);
  assert.equal(m.singleCallTurns, 1);
  assert.equal(m.toolCalls, 3);
  assert.equal(m.errors, 0);
  assert.equal(m.inputTokens, 1500);
  assert.equal(m.outputTokens, 200);
  assert.equal(m.cacheReadTokens, 600);
  assert.equal(m.cacheWriteTokens, 50);
  assert.equal(m.costUsd, 0.003235);
  assert.equal(m.buildCompleted, true);
  assert.equal(m.reviewVerdict, null);
  assert.deepEqual(m.acted, {
    env_fact_sheet: 1,
    stop_shell_patching: 1,
    structured_junior_protocol: 2,
    broad_traversal_guard: 1,
    before_settle_contract: 1,
  });
  assert.deepEqual(m.wouldHaveFired, { fix_edit_anchor: 1 });
});

test('run-metrics: captures reviewVerdict only from accepted modulator_complete_review', () => {
  const m = metricsFromEvents([
    {
      type: 'message_end',
      message: {
        role: 'toolResult',
        toolName: 'modulator_complete_review',
        isError: true,
        content: [{ type: 'text', text: 'refused' }],
        details: {
          ok: false,
          verdict: 'pass',
          modulator: [{ ruleId: 'escalate_demoted_finding', action: 'refuse_completion' }],
        },
      },
    },
    {
      type: 'message_end',
      message: {
        role: 'toolResult',
        toolName: 'modulator_complete_review',
        isError: false,
        content: [{ type: 'text', text: 'Review completion accepted (verdict: needs-fix, findings: 2).' }],
        details: {
          ok: true,
          verdict: 'needs-fix',
          findings: [{ id: 'F1' }, { id: 'F2' }],
          modulator: [],
        },
      },
    },
  ]);

  assert.equal(m.buildCompleted, false);
  assert.equal(m.reviewVerdict, 'needs-fix');
  assert.equal(m.reviewFindingsCount, 2);
  assert.equal(m.acted.escalate_demoted_finding, 1);
});

test('ab.mjs: CLI arg parsing and option validation', () => {
  const parsed = parseAbArgs([
    'run',
    '--tasks', 'tasks.json',
    '--model', 'deepseek/deepseek-flash',
    '--profile', 'https://example.com/p.json',
    '--sha256', 'deadbeef',
    '--arms', 'vanilla,shadow,modulated',
    '--repeats', '3',
    '--thinking', 'high',
    '--timeout-min', '15',
    '--keep',
  ]);
  assert.deepEqual(parsed.positionals, ['run']);
  const opts = validateRunOptions(parsed.values);
  assert.deepEqual(opts.arms, ['vanilla', 'shadow', 'profiled']);
  assert.equal(opts.profile, 'https://example.com/p.json');
  assert.equal(opts.sha256, 'deadbeef');
  assert.equal(opts.repeats, 3);
  assert.equal(opts.thinking, 'high');
  assert.equal(opts.timeoutMs, 15 * 60_000);
  assert.equal(opts.keep, true);

  assert.throws(() => validateRunOptions({ model: 'deepseek/deepseek-flash' }), /Missing required flags/);
  assert.throws(() => validateRunOptions({ tasks: 't.json', model: 'm', arms: 'bogus' }), /Unknown arm/);
  assert.throws(() => validateRunOptions({ tasks: 't.json', model: 'm', repeats: '0' }), /Invalid --repeats/);
});

test('ab.mjs: buildArmPiInvocation generates exact flags & env for vanilla, profiled, and shadow across build & review', () => {
  const vanilla = buildArmPiInvocation({
    arm: 'vanilla',
    model: 'deepseek/deepseek-flash',
    role: 'build',
    specPath: 'spec.md',
    prompt: 'Implement feature',
  });
  assert.deepEqual(vanilla.args, [
    '--mode', 'json', '--no-session', '--no-extensions', '--no-skills',
    '--model', 'deepseek/deepseek-flash',
    'Implement feature',
  ]);
  assert.ok(!vanilla.args.includes('-e'));
  assert.ok(!vanilla.args.includes('--skill'));
  assert.ok(!vanilla.args.includes('--modulator-profile'));
  assert.deepEqual(vanilla.env, {});

  const profiledBuild = buildArmPiInvocation({
    arm: 'profiled',
    model: 'deepseek/deepseek-flash',
    profile: 'deepseek-official-v2',
    sha256: 'abc123',
    thinking: 'max',
    role: 'build',
    specPath: '/abs/spec.md',
    prompt: 'Implement feature',
    extensionPath: '/ext/modulator.ts',
    skillsPath: '/pkg/skills',
  });
  assert.deepEqual(profiledBuild.args, [
    '--mode', 'json', '--no-session', '--no-extensions',
    '-e', '/ext/modulator.ts',
    '--no-skills',
    '--skill', '/pkg/skills',
    '--modulator-profile', 'deepseek-official-v2',
    '--modulator-sha256', 'abc123',
    '--modulator-role', 'build',
    '--modulator-spec', '/abs/spec.md',
    '--model', 'deepseek/deepseek-flash',
    '--thinking', 'max',
    'Implement feature',
  ]);
  assert.deepEqual(profiledBuild.env, {});

  const shadowReview = buildArmPiInvocation({
    arm: 'shadow',
    model: 'deepseek/deepseek-flash',
    profile: 'deepseek-official-v2',
    role: 'review',
    specPath: '/abs/spec.md',
    prompt: 'Review changes',
    extensionPath: '/ext/modulator.ts',
    skillsPath: '/pkg/skills',
  });
  assert.ok(shadowReview.args.includes('--no-skills'));
  assert.ok(shadowReview.args.includes('--skill'));
  assert.equal(shadowReview.args[shadowReview.args.indexOf('--skill') + 1], '/pkg/skills');
  assert.ok(shadowReview.args.includes('--modulator-role'));
  assert.equal(shadowReview.args[shadowReview.args.indexOf('--modulator-role') + 1], 'review');
  assert.equal(shadowReview.env.MODULATOR_SHADOW, '1');
});

test('ab.mjs: gradeRun passes AB_RUN_DIR & AB_CHECK_REPORT, ingests check-report.json, and handles review verdicts', () => {
  const tmp = mkdtempSync(join(tmpdir(), 'pi-mod-ab-grade-'));
  try {
    const runDir = join(tmp, 'run-1');
    mkdirSync(runDir, { recursive: true });
    const resultFile = join(runDir, 'result.json');
    const checkReportFile = join(runDir, 'check-report.json');
    writeFileSync(resultFile, JSON.stringify({ reviewVerdict: 'needs-fix' }));

    // Build check writes check-report.json using AB_CHECK_REPORT and sees AB_RUN_DIR
    const buildOk = gradeRun({
      task: {
        name: 'b1',
        role: 'build',
        check: `node -e "
          const fs = require('fs');
          if (!process.env.AB_TASK_DIR || !process.env.AB_RESULT_FILE || !process.env.AB_RUN_DIR || !process.env.AB_CHECK_REPORT) process.exit(2);
          fs.writeFileSync(process.env.AB_CHECK_REPORT, JSON.stringify({
            passed: 2,
            total: 2,
            checks: [
              { id: 'c1', req: 'REQ-1', ok: true, detail: 'migration ok' },
              { id: 'c2', req: 'REQ-2', ok: true, detail: 'idempotency ok' }
            ]
          }));
        "`,
      },
      workDir: tmp,
      tasksDir: tmp,
      runDir,
      resultFile,
      checkReportFile,
      metrics: {},
    });
    assert.equal(buildOk.pass, true);
    assert.equal(buildOk.gradedBy, 'check');
    assert.deepEqual(buildOk.checkReport, {
      passed: 2,
      total: 2,
      checks: [
        { id: 'c1', req: 'REQ-1', ok: true, detail: 'migration ok' },
        { id: 'c2', req: 'REQ-2', ok: true, detail: 'idempotency ok' },
      ],
    });
    assert.deepEqual(readCheckReport(checkReportFile), buildOk.checkReport);

    // Review expected_verdict match & mismatch
    const revMatch = gradeRun({
      task: { name: 'r1', role: 'review', expected_verdict: 'needs-fix' },
      workDir: tmp,
      tasksDir: tmp,
      runDir,
      resultFile,
      metrics: { reviewVerdict: 'needs-fix' },
    });
    assert.equal(revMatch.pass, true);
    assert.equal(revMatch.gradedBy, 'expected_verdict');

    const revMismatch = gradeRun({
      task: { name: 'r2', role: 'review', expected_verdict: 'pass' },
      workDir: tmp,
      tasksDir: tmp,
      runDir,
      resultFile,
      metrics: { reviewVerdict: 'needs-fix' },
    });
    assert.equal(revMismatch.pass, false);

    // Review custom check script reading AB_RESULT_FILE
    const revCheck = gradeRun({
      task: {
        name: 'r3',
        role: 'review',
        check: 'node -e "const r = JSON.parse(require(\'fs\').readFileSync(process.env.AB_RESULT_FILE, \'utf8\')); process.exit(r.reviewVerdict === \'needs-fix\' ? 0 : 1)"',
      },
      workDir: tmp,
      tasksDir: tmp,
      runDir,
      resultFile,
      metrics: { reviewVerdict: 'needs-fix' },
    });
    assert.equal(revCheck.pass, true);
    assert.equal(revCheck.gradedBy, 'check');
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('ab.mjs: captureCandidatePatch captures tracked + untracked source files while excluding node_modules & sqlite', () => {
  const tmp = mkdtempSync(join(tmpdir(), 'pi-mod-ab-patch-'));
  try {
    const repo = join(tmp, 'repo');
    mkdirSync(join(repo, 'src'), { recursive: true });
    writeFileSync(join(repo, 'src/existing.mjs'), 'export const v = 1;\n');
    execFileSync('git', ['init', '-q'], { cwd: repo });
    execFileSync('git', ['config', 'user.email', 'test@example.invalid'], { cwd: repo });
    execFileSync('git', ['config', 'user.name', 'Test'], { cwd: repo });
    execFileSync('git', ['add', '.'], { cwd: repo });
    execFileSync('git', ['commit', '-q', '-m', 'init'], { cwd: repo });

    // Modify tracked file, add new untracked source file, and create excluded node_modules + sqlite files
    writeFileSync(join(repo, 'src/existing.mjs'), 'export const v = 2;\n');
    writeFileSync(join(repo, 'src/new-feature.mjs'), 'export function hello() { return "world"; }\n');
    mkdirSync(join(repo, 'node_modules/pkg'), { recursive: true });
    writeFileSync(join(repo, 'node_modules/pkg/index.js'), 'module.exports = 1;\n');
    writeFileSync(join(repo, 'scratch.sqlite'), 'binary-ish\n');

    const patchFile = join(tmp, 'candidate.patch');
    const patch = captureCandidatePatch(repo, patchFile);
    assert.equal(readFileSync(patchFile, 'utf8'), patch);
    assert.ok(patch.includes('src/existing.mjs'));
    assert.ok(patch.includes('+export const v = 2;'));
    assert.ok(patch.includes('src/new-feature.mjs'));
    assert.ok(patch.includes('+export function hello()'));
    assert.ok(!patch.includes('node_modules'));
    assert.ok(!patch.includes('scratch.sqlite'));

    // Ensure intent-to-add was cleanly reset
    const status = execFileSync('git', ['status', '--porcelain'], { cwd: repo, encoding: 'utf8' });
    assert.ok(status.includes('?? src/new-feature.mjs'));
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('ab.mjs: end-to-end run captures candidate.patch before deleting work/ and persists check-report into result.json', () => {
  const tmp = mkdtempSync(join(tmpdir(), 'pi-mod-ab-e2e-'));
  try {
    const repo = join(tmp, 'starter');
    mkdirSync(join(repo, 'src'), { recursive: true });
    writeFileSync(join(repo, 'src/index.mjs'), 'export const ok = false;\n');
    writeFileSync(join(repo, 'spec.md'), '# Demo Spec\n\n### REQ-1: Set ok true\n');

    // Fake pi executable that verifies flags, edits repo, creates untracked file, and emits JSONL
    const fakePi = join(tmp, 'fake-pi.mjs');
    writeFileSync(
      fakePi,
      `#!/usr/bin/env node
import { writeFileSync } from 'node:fs';
const args = process.argv.slice(2);
const isProfiled = args.includes('--modulator-profile');
if (!args.includes('--no-skills')) {
  console.error('missing --no-skills');
  process.exit(9);
}
if (isProfiled && !args.includes('--skill')) {
  console.error('missing --skill on profiled arm');
  process.exit(10);
}
writeFileSync('src/index.mjs', 'export const ok = ' + (isProfiled ? 'true' : 'false') + ';\\n');
if (isProfiled) {
  writeFileSync('src/added.mjs', 'export const extra = 42;\\n');
}
console.log(JSON.stringify({
  type: 'message_end',
  message: {
    role: 'assistant',
    content: [{ type: 'toolCall', name: 'edit', arguments: { path: 'src/index.mjs' } }],
    usage: { input: 100, output: 20, cost: { total: 0.001 } }
  }
}));
console.log(JSON.stringify({ type: 'turn_end' }));
`,
    );
    chmodSync(fakePi, 0o755);

    const checkScript = join(tmp, 'check.mjs');
    writeFileSync(
      checkScript,
      `import { readFileSync, writeFileSync } from 'node:fs';
const src = readFileSync('src/index.mjs', 'utf8');
const c1 = src.includes('ok = true');
const checks = [
  { id: 'c1', req: 'REQ-1', ok: c1, detail: c1 ? 'ok=true' : 'expected ok=true' },
  { id: 'c2', req: 'REQ-2', ok: true, detail: 'baseline intact' }
];
const passed = checks.filter(c => c.ok).length;
writeFileSync(process.env.AB_CHECK_REPORT, JSON.stringify({ passed, total: checks.length, checks }, null, 2));
console.log('checks: ' + passed + '/' + checks.length);
process.exit(passed === checks.length ? 0 : 1);
`,
    );

    const tasksFile = join(tmp, 'tasks.json');
    writeFileSync(
      tasksFile,
      JSON.stringify({
        tasks: [
          {
            name: 'mini-task',
            role: 'build',
            repo: './starter',
            spec: 'spec.md',
            prompt: 'Fix src/index.mjs',
            check: 'node "$AB_TASK_DIR/check.mjs"',
          },
        ],
      }),
    );

    const outDir = join(tmp, 'out');
    const stdout = execFileSync(
      'node',
      [AB_SCRIPT, 'run', '--tasks', tasksFile, '--model', 'deepseek/deepseek-flash', '--pi', fakePi, '--out', outDir],
      { encoding: 'utf8' },
    );
    assert.ok(stdout.includes('2/2'));
    assert.ok(stdout.includes('1/2'));

    // work/ deleted because --keep was false, yet candidate.patch & check-report.json preserved
    const profiledDir = join(outDir, 'mini-task', 'profiled-1');
    const vanillaDir = join(outDir, 'mini-task', 'vanilla-1');
    assert.equal(existsSync(join(profiledDir, 'work')), false);
    assert.equal(existsSync(join(vanillaDir, 'work')), false);

    const patch = readFileSync(join(profiledDir, 'candidate.patch'), 'utf8');
    assert.ok(patch.includes('+export const ok = true;'));
    assert.ok(patch.includes('src/added.mjs'));

    const profiledRes = JSON.parse(readFileSync(join(profiledDir, 'result.json'), 'utf8'));
    assert.equal(profiledRes.pass, true);
    assert.equal(profiledRes.checksPassed, 2);
    assert.equal(profiledRes.checksTotal, 2);
    assert.equal(profiledRes.checks.length, 2);

    const vanillaRes = JSON.parse(readFileSync(join(vanillaDir, 'result.json'), 'utf8'));
    assert.equal(vanillaRes.pass, false);
    assert.equal(vanillaRes.checksPassed, 1);
    assert.equal(vanillaRes.checksTotal, 2);
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
});

test('ab.mjs: collectResults, summarizeResults, and CLI --help / summary commands', () => {
  const helpOut = execFileSync('node', [AB_SCRIPT, '--help'], { encoding: 'utf8' });
  assert.ok(helpOut.includes('node scripts/ab.mjs run'));
  assert.ok(helpOut.includes('node scripts/ab.mjs visualize'));
  assert.ok(helpOut.includes('node scripts/ab.mjs bundle'));
  assert.ok(helpOut.includes('--profile'));

  const outDir = mkdtempSync(join(tmpdir(), 'pi-mod-ab-sum-'));
  try {
    const fixtures = [
      ['task-a/vanilla-1', { task: 'task-a', arm: 'vanilla', pass: false, checksPassed: 7, checksTotal: 12, wallMs: 20_000, turns: 10, singleCallTurns: 8, costUsd: 0.05, acted: {}, wouldHaveFired: {} }],
      ['task-a/shadow-1', { task: 'task-a', arm: 'shadow', pass: false, checksPassed: 8, checksTotal: 12, wallMs: 22_000, turns: 10, singleCallTurns: 7, costUsd: 0.05, acted: {}, wouldHaveFired: { fix_edit_anchor: 2 } }],
      ['task-a/profiled-1', { task: 'task-a', arm: 'profiled', pass: true, checksPassed: 12, checksTotal: 12, wallMs: 12_000, turns: 6, singleCallTurns: 1, costUsd: 0.03, acted: { fix_edit_anchor: 2, env_fact_sheet: 1 }, wouldHaveFired: {} }],
      ['task-b/profiled-1', { task: 'task-b', arm: 'profiled', pass: true, checksPassed: 12, checksTotal: 12, wallMs: 16_000, turns: 8, singleCallTurns: 2, costUsd: 0.04, acted: { env_fact_sheet: 1 }, wouldHaveFired: {} }],
    ];
    for (const [sub, data] of fixtures) {
      const dir = join(outDir, sub);
      mkdirSync(dir, { recursive: true });
      writeFileSync(join(dir, 'result.json'), JSON.stringify(data));
    }

    const collected = collectResults(outDir);
    assert.equal(collected.length, 4);
    const rows = summarizeResults(collected);
    assert.deepEqual(rows.map(r => r.arm), ['vanilla', 'shadow', 'profiled']);
    assert.equal(rows[0].passed, '0/1');
    assert.equal(rows[0].checks, '7/12');
    assert.equal(rows[1]['would have fired'], 'fix_edit_anchor×2');
    assert.equal(rows[2].passed, '2/2');
    assert.equal(rows[2].checks, '24/24');
    assert.equal(rows[2]['median turns'], 7);
    assert.equal(rows[2].acted, 'env_fact_sheet×2 fix_edit_anchor×2');

    const cliSummary = execFileSync('node', [AB_SCRIPT, 'summary', outDir], { encoding: 'utf8' });
    assert.ok(cliSummary.includes('4 runs in'));
    assert.ok(cliSummary.includes('profiled'));
    assert.ok(cliSummary.includes('2/2'));
    assert.ok(cliSummary.includes('24/24'));
  } finally {
    rmSync(outDir, { recursive: true, force: true });
  }
});

test('ab.mjs: --review-repair option, mergePhaseMetrics, and extractReviewFindingsForRepair', () => {
  const { values } = parseAbArgs([
    'run',
    '--tasks', 'tasks.json',
    '--model', 'deepseek/deepseek-flash',
    '--review-repair',
  ]);
  const opts = validateRunOptions(values);
  assert.equal(opts.reviewRepair, true);

  const merged = mergePhaseMetrics([
    { wallMs: 1000, turns: 10, singleCallTurns: 5, toolCalls: 20, errors: 1, inputTokens: 100, outputTokens: 200, cacheReadTokens: 300, cacheWriteTokens: 0, costUsd: 0.05, acted: { env_fact_sheet: 1, fix_edit_anchor: 2 }, wouldHaveFired: {}, buildCompleted: true },
    { wallMs: 400, turns: 4, singleCallTurns: 1, toolCalls: 8, errors: 0, inputTokens: 40, outputTokens: 80, cacheReadTokens: 100, cacheWriteTokens: 0, costUsd: 0.015, acted: { env_fact_sheet: 1, verify_review_with_live_probe: 1 }, wouldHaveFired: {}, reviewVerdict: 'needs-fix', reviewFindingsCount: 1 },
    { wallMs: 600, turns: 5, singleCallTurns: 2, toolCalls: 9, errors: 0, inputTokens: 50, outputTokens: 90, cacheReadTokens: 120, cacheWriteTokens: 0, costUsd: 0.02, acted: { env_fact_sheet: 1 }, wouldHaveFired: {}, buildCompleted: true },
  ]);
  assert.equal(merged.wallMs, 2000);
  assert.equal(merged.turns, 19);
  assert.equal(merged.costUsd, 0.085);
  assert.equal(merged.acted.env_fact_sheet, 3);
  assert.equal(merged.acted.verify_review_with_live_probe, 1);
  assert.equal(merged.reviewVerdict, 'needs-fix');
  assert.equal(merged.reviewFindingsCount, 1);
  assert.equal(merged.buildCompleted, true);

  const reviewJsonl = [
    JSON.stringify({ type: 'tool_execution_end', toolName: 'modulator_complete_review', isError: true, result: { details: { verdict: 'pass' } } }),
    JSON.stringify({ type: 'tool_execution_end', toolName: 'modulator_complete_review', isError: false, result: { details: { verdict: 'needs-fix', summary: 'Missed seam', findings: [{ file: 'src/a.rs', severity: 'high' }] } } }),
  ].join('\n');
  const extracted = extractReviewFindingsForRepair(reviewJsonl);
  assert.equal(extracted.verdict, 'needs-fix');
  assert.equal(extracted.findings.length, 1);
  assert.equal(extracted.findings[0].file, 'src/a.rs');
});

test('ab.mjs: detectInfraError flags transport errors and summarizeResults excludes them from pass denominator', () => {
  const m = metricsFromJsonl(JSON.stringify({
    type: 'message_end',
    message: { role: 'assistant', stopReason: 'error', errorMessage: 'terminated: read ECONNRESET', content: [] },
  }));
  assert.equal(m.lastStopReason, 'error');
  assert.equal(m.lastErrorMessage, 'terminated: read ECONNRESET');
  assert.equal(detectInfraError(m, { code: 0, signal: null }).infraError, true);
  assert.equal(detectInfraError({ lastStopReason: 'stop', lastErrorMessage: null }, { code: 0, signal: null }).infraError, false);
  assert.equal(detectInfraError({ lastStopReason: 'stop', lastErrorMessage: null }, { code: null, signal: 'SIGTERM' }).infraError, true);

  const rows = summarizeResults([
    { arm: 'vanilla', pass: true, turns: 10, singleCallTurns: 2, wallMs: 5000, costUsd: 0.1, checksPassed: 10, checksTotal: 10 },
    { arm: 'vanilla', pass: false, infraError: true, turns: 2, singleCallTurns: 0, wallMs: 1000, costUsd: 0.01, checksPassed: 0, checksTotal: 10 },
  ]);
  assert.equal(rows[0].runs, 1);
  assert.equal(rows[0].passed, '1/1 (+1 infra)');
  assert.equal(rows[0].checks, '10/10');
});
