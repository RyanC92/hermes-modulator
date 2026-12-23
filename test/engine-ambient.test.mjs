import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { createModulatorSession } from '../src/engine.mjs';
import { checkAbruptSourceEnd } from '../src/partial-write.mjs';

const DEEPSEEK_PROFILE = JSON.parse(
  readFileSync(new URL('../profiles/deepseek-official-v2.profile.json', import.meta.url), 'utf8'),
);

function makeTempDir(prefix = 'pi-mod-amb-') {
  return mkdtempSync(join(tmpdir(), prefix));
}

function initGitRepo(dir) {
  execFileSync('git', ['init', '-q'], { cwd: dir });
  execFileSync('git', ['config', 'user.email', 'test@example.com'], { cwd: dir });
  execFileSync('git', ['config', 'user.name', 'Test User'], { cwd: dir });
}

function commitAll(dir, msg = 'init') {
  execFileSync('git', ['add', '-A'], { cwd: dir });
  execFileSync('git', ['commit', '-q', '-m', msg], { cwd: dir });
}

test('ambient vs off role: thinking, turn0 isolation, frozen turn1 env fact sheet', () => {
  const dir = makeTempDir();
  try {
    writeFileSync(join(dir, 'package.json'), JSON.stringify({ name: 'sample' }));

    const offSession = createModulatorSession({ cwd: dir, role: 'off', profile: DEEPSEEK_PROFILE });
    assert.equal(offSession.targetThinking(), null);
    assert.deepEqual(offSession.systemSections(), {});
    assert.equal(offSession.turn1Message(), null);
    assert.deepEqual(offSession.toolResult({ toolName: 'bash', input: { command: 'sed -i s/a/b/ x.js' } }), {
      notes: [],
      events: [],
    });

    const amb = createModulatorSession({ cwd: dir, role: 'ambient', profile: DEEPSEEK_PROFILE });
    assert.equal(amb.targetThinking(), 'max');
    // core_build_contract is mode: "task_contract", so ambient must NOT inject it
    assert.deepEqual(amb.systemSections(), {});

    const t0 = Date.now();
    const turn1a = amb.turn1Message();
    const elapsed = Date.now() - t0;
    const turn1b = amb.turn1Message();
    assert.ok(typeof turn1a === 'string' && turn1a.includes('[env-fact-sheet]'));
    assert.ok(turn1a.length <= 480, `expected <=480 chars, got ${turn1a.length}`);
    assert.ok(elapsed <= 450, `env_fact_sheet took ${elapsed}ms`);
    assert.equal(turn1a, turn1b, 'turn1Message must be frozen across calls');

    // Ambient mode never blocks production edits via task-contract junior_protocol_gate
    const editCall = amb.toolCall('edit', { path: 'src/app.mjs', edits: [{ oldText: 'a', newText: 'b' }] });
    assert.equal(editCall.block, undefined);

    // Zero-byte-when-silent invariant on clean tool results
    amb.startTurn();
    const clean = amb.toolResult({ toolName: 'read', input: { path: 'package.json' }, content: '{"name":"sample"}', isError: false });
    assert.deepEqual(clean.notes, []);
    assert.deepEqual(clean.events, []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('edit_ergonomics: folds overlapping edits in toolCall and emits excerpt on 2nd consecutive error', () => {
  const dir = makeTempDir();
  try {
    mkdirSync(join(dir, 'src'), { recursive: true });
    const lines = Array.from({ length: 50 }, (_, i) => `export const v${i + 1} = ${i + 1};`);
    writeFileSync(join(dir, 'src/math.mjs'), `${lines.join('\n')}\n`);

    const session = createModulatorSession({ cwd: dir, role: 'ambient', profile: DEEPSEEK_PROFILE });
    session.startTurn();

    // Overlapping edits in one connected region get folded in place
    const input = {
      path: 'src/math.mjs',
      edits: [
        { oldText: 'export const v10 = 10;\nexport const v11 = 11;', newText: 'export const v10 = 100;\nexport const v11 = 11;' },
        { oldText: 'export const v11 = 11;\nexport const v12 = 12;', newText: 'export const v11 = 110;\nexport const v12 = 120;' },
      ],
    };
    const callRes = session.toolCall('edit', input);
    assert.equal(input.edits.length, 1);
    assert.ok(input.edits[0].newText.includes('v10 = 100'));
    assert.ok(input.edits[0].newText.includes('v12 = 120'));
    assert.ok(callRes.events.some(e => e.action === 'normalize_overlapping_edits'));

    // 1st failed edit -> anchor mismatch nudge (no excerpt yet)
    const err1 = session.toolResult({
      toolName: 'edit',
      input: { path: 'src/math.mjs', oldText: 'export const v25 = 999;' },
      content: 'Could not find exact text in src/math.mjs',
      isError: true,
    });
    assert.equal(err1.notes.length, 1);
    assert.ok(!err1.notes[0].includes('current file excerpt'));

    // 2nd consecutive failed edit -> includes numbered +-20 line excerpt around anchor
    session.startTurn();
    const err2 = session.toolResult({
      toolName: 'edit',
      input: { path: 'src/math.mjs', oldText: 'export const v25 = 25;\nwrong line' },
      content: 'Could not find exact text in src/math.mjs',
      isError: true,
    });
    assert.equal(err2.notes.length, 1);
    assert.ok(err2.notes[0].includes('current file excerpt around line 25'));
    assert.ok(err2.notes[0].includes('25: export const v25 = 25;'));

    // Successful edit resets failure streak and emits 0 notes
    const okRes = session.toolResult({
      toolName: 'edit',
      input: { path: 'src/math.mjs', oldText: 'export const v25 = 25;', newText: 'export const v25 = 250;' },
      content: 'Updated src/math.mjs',
      isError: false,
    });
    assert.deepEqual(okRes.notes, []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('partial_write_recovery: detects truncated source writes once per file and ignores valid files', () => {
  const dir = makeTempDir();
  try {
    mkdirSync(join(dir, 'src'), { recursive: true });
    const session = createModulatorSession({ cwd: dir, role: 'ambient', profile: DEEPSEEK_PROFILE });
    session.startTurn();

    // Valid JS write -> 0 notes
    const goodCode = 'export function add(a, b) {\n  return a + b;\n}\n';
    writeFileSync(join(dir, 'src/good.mjs'), goodCode);
    const goodRes = session.toolResult({
      toolName: 'write',
      input: { path: 'src/good.mjs', content: goodCode },
      content: 'Wrote src/good.mjs',
      isError: false,
    });
    assert.deepEqual(goodRes.notes, []);

    // Truncated JS write -> recovery note
    const cutCode = 'export function computeTotal(items) {\n  let sum = 0;\n  for (const item of items) {\n    sum += item.price';
    writeFileSync(join(dir, 'src/cut.mjs'), cutCode);
    const cutRes = session.toolResult({
      toolName: 'write',
      input: { path: 'src/cut.mjs', content: cutCode },
      content: 'Wrote src/cut.mjs',
      isError: false,
    });
    assert.equal(cutRes.notes.length, 1);
    assert.ok(cutRes.notes[0].includes('partial-write'));
    assert.ok(cutRes.notes[0].includes('oldText'));

    // Second check on same file stays silent (once per file)
    const cutRes2 = session.toolResult({
      toolName: 'write',
      input: { path: 'src/cut.mjs', content: cutCode },
      content: 'Wrote src/cut.mjs',
      isError: false,
    });
    assert.deepEqual(cutRes2.notes, []);

    // Direct language checks for Rust, Elixir, TypeScript
    assert.equal(checkAbruptSourceEnd('.rs', 'fn main() {\n  let x = vec![1, 2').truncated, true);
    assert.equal(checkAbruptSourceEnd('.rs', 'fn main() {\n  let x = vec![1, 2];\n}\n').truncated, false);
    assert.equal(checkAbruptSourceEnd('.ex', 'defmodule Foo do\n  def bar do\n    :ok').truncated, true);
    assert.equal(checkAbruptSourceEnd('.ex', 'defmodule Foo do\n  def bar do\n    :ok\n  end\nend\n').truncated, false);
    assert.equal(checkAbruptSourceEnd('.ts', 'export function greet(name: string): string {\n  return name').truncated, true);
    assert.equal(checkAbruptSourceEnd('.ts', 'export function greet(name: string): string {\n  return name;\n}\n').truncated, false);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('missing_path_inventory, shell_patch_guard, and serial_lookup_stop', () => {
  const dir = makeTempDir();
  try {
    mkdirSync(join(dir, 'src'), { recursive: true });
    mkdirSync(join(dir, 'test'), { recursive: true });
    writeFileSync(join(dir, 'src/server.mjs'), 'export const port = 3000;\n');
    writeFileSync(join(dir, 'test/server.test.mjs'), 'import assert from "node:assert";\n');

    const session = createModulatorSession({ cwd: dir, role: 'ambient', profile: DEEPSEEK_PROFILE });

    // 1. missing_path_inventory on ENOENT
    session.startTurn();
    const missing = session.toolResult({
      toolName: 'read',
      input: { path: 'src/servr.mjs' },
      content: 'Error: ENOENT: no such file or directory, open src/servr.mjs',
      isError: true,
    });
    assert.equal(missing.notes.length, 1);
    assert.ok(missing.notes[0].includes('src/server.mjs'));
    assert.ok(missing.notes[0].includes('test/server.test.mjs'));
    assert.ok(!missing.notes[0].includes(dir), 'must never leak absolute host path');

    // 2. shell_patch_guard on bash heredoc / sed -i
    session.startTurn();
    const patch = session.toolResult({
      toolName: 'bash',
      input: { command: "cat << 'EOF' > src/server.mjs\nexport const port = 4000;\nEOF" },
      content: '',
      isError: false,
    });
    assert.equal(patch.notes.length, 1);
    assert.ok(/edit\/write|shell/i.test(patch.notes[0]));

    // Normal bash command does NOT trigger shell_patch_guard
    const normalBash = session.toolResult({
      toolName: 'bash',
      input: { command: 'node --test test/server.test.mjs' },
      content: 'ok 1 - passes',
      isError: false,
    });
    assert.deepEqual(normalBash.notes, []);

    // 3. serial_lookup_stop after 3 consecutive 1-call lookup turns
    for (let i = 0; i < 3; i += 1) {
      session.startTurn();
      session.toolResult({ toolName: 'read', input: { path: 'src/server.mjs' }, content: 'ok', isError: false });
      session.endTurn([{ name: 'read', input: { path: 'src/server.mjs' } }]);
    }
    session.startTurn();
    const serial = session.toolResult({
      toolName: 'grep',
      input: { pattern: 'port' },
      content: 'src/server.mjs:1',
      isError: false,
    });
    assert.equal(serial.notes.length, 1);
    assert.ok(serial.notes[0].includes('serial'));

    // Multi-call parallel turn resets streak
    session.endTurn([
      { name: 'read', input: { path: 'src/server.mjs' } },
      { name: 'read', input: { path: 'test/server.test.mjs' } },
    ]);
    session.startTurn();
    const afterParallel = session.toolResult({
      toolName: 'read',
      input: { path: 'src/server.mjs' },
      content: 'ok',
      isError: false,
    });
    assert.deepEqual(afterParallel.notes, []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('pre_commit_hygiene and green_checkpoint_guard in a real git repo (non-mutating snapshot)', () => {
  const dir = makeTempDir('pi-mod-git-');
  try {
    initGitRepo(dir);
    mkdirSync(join(dir, 'src'), { recursive: true });
    writeFileSync(join(dir, 'src/calc.mjs'), 'export const add = (a, b) => a + b;\n');
    commitAll(dir, 'initial');

    const session = createModulatorSession({ cwd: dir, role: 'ambient', profile: DEEPSEEK_PROFILE });

    // 1. Passing test captures green tree snapshot without mutating git index/status
    session.startTurn();
    writeFileSync(join(dir, 'src/untracked_ok.mjs'), 'export const x = 1;\n');
    const statusBefore = execFileSync('git', ['status', '--porcelain'], { cwd: dir, encoding: 'utf8' });
    const passRes = session.toolResult({
      toolName: 'bash',
      input: { command: 'node --test' },
      content: 'pass 1\nfail 0',
      isError: false,
    });
    assert.deepEqual(passRes.notes, []);
    const statusAfter = execFileSync('git', ['status', '--porcelain'], { cwd: dir, encoding: 'utf8' });
    assert.equal(statusAfter, statusBefore, 'green tree snapshot must never mutate live git index or status');
    rmSync(join(dir, 'src/untracked_ok.mjs'));

    // 2. Edit + 2 consecutive failing test runs -> green_checkpoint_guard nudge
    session.startTurn();
    session.toolResult({ toolName: 'edit', input: { path: 'src/calc.mjs' }, content: 'ok', isError: false });
    const reg1 = session.toolResult({
      toolName: 'bash',
      input: { command: 'node --test' },
      content: 'AssertionError: expected 3 got 4',
      isError: true,
    });
    assert.deepEqual(reg1.notes, [], '1st regression should not nudge yet (min_regressed_cycles=2)');

    session.startTurn();
    session.toolResult({ toolName: 'edit', input: { path: 'src/calc.mjs' }, content: 'ok', isError: false });
    const reg2 = session.toolResult({
      toolName: 'bash',
      input: { command: 'node --test' },
      content: 'AssertionError: expected 3 got 5',
      isError: true,
    });
    assert.equal(reg2.notes.length, 1);
    assert.ok(reg2.notes[0].includes('green checkpoint'));

    // 3. Post-commit hygiene catches newly added eslint-disable and dirty tree
    writeFileSync(join(dir, 'src/calc.mjs'), '// eslint-disable-next-line\nexport const add = (a, b) => a + b;\n');
    commitAll(dir, 'add suppression');
    writeFileSync(join(dir, 'tmp_scratch.py'), 'print(1)\n');

    session.startTurn();
    const hygiene = session.toolResult({
      toolName: 'bash',
      input: { command: 'git commit -m "add suppression"' },
      content: '[main abc1234] add suppression',
      isError: false,
    });
    assert.equal(hygiene.notes.length, 1);
    assert.ok(hygiene.notes[0].includes('hygiene check'));
    assert.ok(hygiene.notes[0].includes('eslint-disable') || hygiene.notes[0].includes('tmp_scratch.py'));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('widen_small_reads, broad traversal refusal, stuck_repair_pivot, parallelize_serial_tools, per-turn cap & shadowMode', () => {
  const dir = makeTempDir();
  try {
    mkdirSync(join(dir, 'src'), { recursive: true });
    const shortFile = Array.from({ length: 80 }, (_, i) => `const x${i} = ${i};`).join('\n') + '\n';
    writeFileSync(join(dir, 'src/short.mjs'), shortFile);

    const customProfile = {
      schema_version: 'pathguided-modulator-profile/v1',
      profile_id: 'custom-test',
      version: '1.0.0',
      compute_bounds: { ambient_thinking: 'medium', build_thinking: 'high', review_thinking: 'high', context_ceiling_tokens: null },
      composition: { max_turn0_tokens: 350, max_nudges_per_turn: 1, shared_completion_refusals: 1 },
      rules: [
        {
          id: 'widen_small_reads',
          primitive: 'runtime_plumbing',
          role: 'ambient',
          mode: 'ambient',
          priority: 80,
          max_doses: 10,
          cooldown_turns: 0,
          params: { widen_small_reads: true, max_file_lines: 400, narrow_limit: 120, min_narrow_reads: 2 },
          templates: {},
        },
        {
          id: 'stuck_pivot',
          primitive: 'stuck_repair_pivot',
          role: 'ambient',
          mode: 'ambient',
          priority: 75,
          max_doses: 1,
          cooldown_turns: 0,
          params: { min_identical_cycles: 3 },
          templates: { nudge: '[pivot] Stuck {{cycles}} times on {{error_signature}} in {{edited_files}}.' },
        },
        {
          id: 'parallel_midrun',
          primitive: 'parallelize_serial_tools',
          role: 'ambient',
          mode: 'ambient',
          priority: 60,
          max_doses: 2,
          cooldown_turns: 2,
          params: { min_streak: 4 },
          templates: { nudge: '[parallel] {{streak_count}} single-call turns in a row.' },
        },
        {
          id: 'shell_guard',
          primitive: 'shell_patch_guard',
          role: 'ambient',
          mode: 'ambient',
          priority: 70,
          max_doses: 2,
          cooldown_turns: 0,
          params: {},
          templates: { nudge: '[shell] Avoid {{command_preview}}' },
        },
      ],
    };

    const session = createModulatorSession({ cwd: dir, role: 'ambient', profile: customProfile });
    assert.equal(session.targetThinking(), 'medium');

    // Broad traversal refusal
    const blocked = session.toolCall('bash', { command: 'find / -name "*.mjs"' });
    assert.ok(blocked.block?.reason.includes('Refused broad recursive traversal'));

    // widen_small_reads triggers on 2nd narrow read
    const read1 = { path: 'src/short.mjs', offset: 1, limit: 40 };
    session.toolCall('read', read1);
    assert.equal(read1.limit, 40);
    const read2 = { path: 'src/short.mjs', offset: 41, limit: 40 };
    session.toolCall('read', read2);
    assert.equal(read2.offset, 1);
    assert.equal(read2.limit, 400);

    // stuck_repair_pivot triggers on 3rd identical edit-fail cycle
    for (let i = 1; i <= 3; i += 1) {
      session.startTurn();
      session.toolResult({ toolName: 'edit', input: { path: 'src/short.mjs' }, content: 'ok', isError: false });
      const res = session.toolResult({
        toolName: 'bash',
        input: { command: 'npm test' },
        content: `TypeError: cannot read properties of undefined at /abs/file.mjs:${10 + i}:5`,
        isError: true,
      });
      if (i < 3) assert.deepEqual(res.notes, []);
      else {
        assert.equal(res.notes.length, 1);
        assert.ok(res.notes[0].includes('[pivot] Stuck 3 times'));
      }
    }

    // max_nudges_per_turn = 1 suppresses a 2nd nudge in the same turn
    session.startTurn();
    const first = session.toolResult({ toolName: 'bash', input: { command: 'sed -i s/a/b/ src/short.mjs' }, content: '', isError: false });
    assert.equal(first.notes.length, 1);
    const secondSameTurn = session.toolResult({ toolName: 'bash', input: { command: 'sed -i s/c/d/ src/short.mjs' }, content: '', isError: false });
    assert.deepEqual(secondSameTurn.notes, [], 'max_nudges_per_turn=1 must suppress 2nd nudge in same turn');

    // parallelize_serial_tools triggers after 4 single-call turns
    for (let i = 0; i < 4; i += 1) {
      session.endTurn([{ name: 'bash', input: { command: 'git status' } }]);
    }
    session.startTurn();
    const par = session.toolResult({ toolName: 'read', input: { path: 'src/short.mjs' }, content: 'ok', isError: false });
    assert.equal(par.notes.length, 1);
    assert.ok(par.notes[0].includes('[parallel] 4 single-call turns'));

    // shadowMode: tracks wouldHaveFired with 0 notes injected and 0 blocks
    const shadow = createModulatorSession({ cwd: dir, role: 'ambient', profile: DEEPSEEK_PROFILE, shadowMode: true });
    assert.equal(shadow.turn1Message(), null);
    assert.equal(shadow.toolCall('bash', { command: 'find / -name foo' }).block, undefined);
    shadow.startTurn();
    const shadowPatch = shadow.toolResult({
      toolName: 'bash',
      input: { command: 'sed -i s/a/b/ src/short.mjs' },
      content: '',
      isError: false,
    });
    assert.deepEqual(shadowPatch.notes, []);
    const sum = shadow.summary();
    assert.deepEqual(sum.acted, {});
    assert.equal(sum.wouldHaveFired.env_fact_sheet, 1);
    assert.equal(sum.wouldHaveFired.broad_traversal_guard, 1);
    assert.equal(sum.wouldHaveFired.stop_shell_patching, 1);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
