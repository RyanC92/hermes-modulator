import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { createProofBundle } from '../scripts/ab.mjs';
import {
  escapeHtml,
  extractTurnTimeline,
  generateAbHtmlReport,
  loadAbRunData,
  safeJsonForScript,
} from '../scripts/visualize-ab.mjs';

const AB_SCRIPT = fileURLToPath(new URL('../scripts/ab.mjs', import.meta.url));
const VIS_SCRIPT = fileURLToPath(new URL('../scripts/visualize-ab.mjs', import.meta.url));

function makeSampleEventsJsonl({ profiled = true } = {}) {
  if (!profiled) {
    return [
      JSON.stringify({
        type: 'message_end',
        message: {
          role: 'assistant',
          content: [{ type: 'toolCall', id: 'c1', name: 'edit', arguments: { path: 'src/queue.mjs' } }],
          usage: { input: 900, output: 140, cacheRead: 200, cost: { total: 0.004 } },
        },
      }),
      JSON.stringify({
        type: 'message_end',
        message: {
          role: 'toolResult',
          toolCallId: 'c1',
          toolName: 'edit',
          isError: false,
          content: [{ type: 'text', text: 'Updated src/queue.mjs' }],
          details: {},
        },
      }),
      JSON.stringify({ type: 'turn_end' }),
    ].join('\n');
  }

  return [
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'custom',
        customType: 'modulator-env-facts',
        content: '[env-fact-sheet] Node v24 · npm test · target: src/queue.mjs',
      },
    }),
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'assistant',
        content: [
          { type: 'toolCall', id: 'p1', name: 'edit', arguments: { path: 'src/queue.mjs' } },
          { type: 'toolCall', id: 'p2', name: 'read', arguments: { path: 'spec.md' } },
        ],
        usage: { input: 1200, output: 180, cacheRead: 400, cost: { total: 0.0052 } },
      },
    }),
    // Short-circuited tool_call block (structured_junior_protocol)
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'toolResult',
        toolCallId: 'p1',
        toolName: 'edit',
        isError: true,
        content: [{ type: 'text', text: '[junior-protocol pre-edit matrix] Submit a matrix via modulator_artifact first.' }],
        details: {},
      },
    }),
    // Reactive nudge with adversarial XSS payload inside appended note text
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'toolResult',
        toolCallId: 'p2',
        toolName: 'read',
        isError: false,
        content: [
          { type: 'text', text: '# Spec contents' },
          { type: 'text', text: '[fix_edit_anchor] Anchor hint with </script><script>alert("xss")</script> tag' },
          { type: 'text', text: '[recover_partial_write] Check closing brace in src/queue.mjs' },
        ],
        details: {
          modulator: [
            { ruleId: 'fix_edit_anchor', primitive: 'edit_ergonomics', action: 'nudge' },
            { ruleId: 'recover_partial_write', primitive: 'partial_write_recovery', action: 'nudge' },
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
          { type: 'toolCall', id: 'p3', name: 'modulator_complete_build', arguments: { summary: 'Done' } },
        ],
        usage: { input: 600, output: 90, cacheRead: 300, cost: { total: 0.0021 } },
      },
    }),
    JSON.stringify({
      type: 'message_end',
      message: {
        role: 'toolResult',
        toolCallId: 'p3',
        toolName: 'modulator_complete_build',
        isError: true,
        content: [{ type: 'text', text: '[keep_best_green_checkpoint] Regression detected after last green run.' }],
        details: {
          ok: false,
          modulator: [
            { ruleId: 'keep_best_green_checkpoint', primitive: 'green_checkpoint_guard', action: 'refuse_completion' },
          ],
        },
      },
    }),
    JSON.stringify({
      type: 'entry_appended',
      entry: {
        type: 'custom_message',
        customType: 'modulator-settle',
        content: '[modulator] Call modulator_complete_build after fixing.',
      },
    }),
    JSON.stringify({ type: 'turn_end' }),
  ].join('\n');
}

function createFixtureAbDir() {
  const dir = mkdtempSync(join(tmpdir(), 'pi-mod-vis-'));
  const taskName = 'event-queue-ledger';
  const reqs = ['REQ-1', 'REQ-2', 'REQ-3', 'REQ-4', 'REQ-5', 'REQ-6'];

  const makeChecks = passCount => reqs.map((req, idx) => ({
    id: `${req.toLowerCase()}-behavior`,
    req,
    ok: idx < passCount,
    detail: idx < passCount
      ? `Verified ${req} invariant`
      : `Failed ${req}: got <img src=x onerror=alert(1)> instead of expected`,
  }));

  const runs = [
    {
      folder: 'vanilla-1',
      result: {
        task: taskName,
        role: 'build',
        arm: 'vanilla',
        repeat: 1,
        model: 'deepseek/deepseek-flash',
        profile: null,
        pass: false,
        gradedBy: 'check',
        wallMs: 42_000,
        turns: 11,
        singleCallTurns: 7,
        toolCalls: 14,
        errors: 2,
        inputTokens: 9000,
        outputTokens: 1400,
        cacheReadTokens: 2000,
        cacheWriteTokens: 0,
        costUsd: 0.0412,
        acted: {},
        wouldHaveFired: {},
        checksPassed: 3,
        checksTotal: 6,
        checks: makeChecks(3),
      },
      events: makeSampleEventsJsonl({ profiled: false }),
      patch: [
        'diff --git a/src/queue.mjs b/src/queue.mjs',
        '--- a/src/queue.mjs',
        '+++ b/src/queue.mjs',
        '@@ -1,2 +1,3 @@',
        ' export function enqueue() {',
        '-  return null;',
        '+  return "</script><script>alert(1)</script>";',
        ' }',
      ].join('\n'),
      checkLog: 'FAIL REQ-4: expected STALE_LEASE, saw <script>bad()</script>\n3/6 passed\n',
    },
    {
      folder: 'profiled-1',
      result: {
        task: taskName,
        role: 'build',
        arm: 'profiled',
        repeat: 1,
        model: 'deepseek/deepseek-flash',
        profile: 'deepseek-official-v2',
        pass: true,
        gradedBy: 'check',
        wallMs: 28_000,
        turns: 6,
        singleCallTurns: 1,
        toolCalls: 12,
        errors: 0,
        inputTokens: 7500,
        outputTokens: 1100,
        cacheReadTokens: 4500,
        cacheWriteTokens: 300,
        costUsd: 0.0295,
        acted: {
          env_fact_sheet: 1,
          structured_junior_protocol: 1,
          fix_edit_anchor: 1,
          recover_partial_write: 1,
          keep_best_green_checkpoint: 1,
          before_settle_contract: 1,
        },
        wouldHaveFired: {},
        buildCompleted: true,
        checksPassed: 6,
        checksTotal: 6,
        checks: makeChecks(6),
      },
      events: makeSampleEventsJsonl({ profiled: true }),
      patch: [
        'diff --git a/src/queue.mjs b/src/queue.mjs',
        'new file mode 100644',
        '--- /dev/null',
        '+++ b/src/queue.mjs',
        '@@ -0,0 +1,4 @@',
        '+export function ensureQueueSchema(db) {',
        '+  db.exec("BEGIN IMMEDIATE; COMMIT;");',
        '+}',
      ].join('\n'),
      checkLog: 'PASS REQ-1..REQ-6\n6/6 passed\n',
    },
  ];

  for (const r of runs) {
    const runDir = join(dir, taskName, r.folder);
    mkdirSync(runDir, { recursive: true });
    writeFileSync(join(runDir, 'result.json'), JSON.stringify(r.result, null, 2));
    writeFileSync(
      join(runDir, 'check-report.json'),
      JSON.stringify({ passed: r.result.checksPassed, total: r.result.checksTotal, checks: r.result.checks }, null, 2),
    );
    writeFileSync(join(runDir, 'events.jsonl'), r.events);
    writeFileSync(join(runDir, 'candidate.patch'), r.patch);
    writeFileSync(join(runDir, 'check.log'), r.checkLog);
  }

  // Plant a work/ directory and a secret .env inside vanilla-1 to verify bundle excludes them!
  const fakeWork = join(dir, taskName, 'vanilla-1', 'work');
  mkdirSync(fakeWork, { recursive: true });
  writeFileSync(join(fakeWork, 'index.mjs'), 'console.log("should never be bundled");\n');
  writeFileSync(join(fakeWork, '.env'), 'DEEPSEEK_API_KEY=sk-secret-must-not-leak\n');
  writeFileSync(join(dir, taskName, 'vanilla-1', '.env'), 'SECRET_TOKEN=must-not-leak\n');

  return dir;
}

test('visualize-ab: extractTurnTimeline captures exact interventions, injected bytes, blocks, refusals, and shadow=0 bytes', () => {
  const tl = extractTurnTimeline(makeSampleEventsJsonl({ profiled: true }));
  assert.equal(tl.turns.length, 2);
  assert.equal(tl.totalInterventions, 6);
  assert.equal(tl.totalShadowInterventions, 0);
  assert.ok(tl.totalInjectedBytes > 200);

  const turn1Rules = tl.turns[0].interventions.map(i => i.ruleId);
  assert.deepEqual(turn1Rules, [
    'env_fact_sheet',
    'structured_junior_protocol',
    'fix_edit_anchor',
    'recover_partial_write',
  ]);
  const turn2Rules = tl.turns[1].interventions.map(i => i.ruleId);
  assert.deepEqual(turn2Rules, [
    'keep_best_green_checkpoint',
    'before_settle_contract',
  ]);

  // Verify exact byte calculation matches UTF-8 length of injected texts
  const sumBytes = tl.turns.flatMap(t => t.interventions).reduce((acc, i) => acc + i.bytes, 0);
  assert.equal(sumBytes, tl.totalInjectedBytes);
  assert.equal(tl.turns[0].interventions[2].bytes, Buffer.byteLength(tl.turns[0].interventions[2].text, 'utf8'));

  // Shadow events inject 0 bytes
  const shadowTl = extractTurnTimeline(JSON.stringify({
    type: 'message_end',
    message: {
      role: 'toolResult',
      toolName: 'edit',
      isError: false,
      content: [{ type: 'text', text: 'ok' }],
      details: {
        modulator: [{ ruleId: 'fix_edit_anchor', action: 'would_have_fired' }],
      },
    },
  }));
  assert.equal(shadowTl.totalInterventions, 0);
  assert.equal(shadowTl.totalShadowInterventions, 1);
  assert.equal(shadowTl.totalInjectedBytes, 0);
});

test('visualize-ab: generates self-contained HTML with zero external URLs, strict escaping, KPIs, REQ matrix, and timeline', () => {
  const outDir = createFixtureAbDir();
  try {
    const htmlPath = join(outDir, 'custom-report.html');
    const { html, data } = generateAbHtmlReport(outDir, htmlPath);
    assert.equal(existsSync(htmlPath), true);
    assert.equal(data.runs.length, 2);

    // Zero external JS/CSS/CDN links or http(s) URLs in generated report
    assert.ok(!/https?:\/\//i.test(html), 'Report must contain zero external http/https URLs');
    assert.ok(!/<link\b/i.test(html), 'Report must contain zero external <link> tags');
    assert.ok(!/<script[^>]+src=/i.test(html), 'Report must contain zero external <script src=...> tags');

    // Strict XSS / HTML escaping checks
    assert.ok(!html.includes('</script><script>alert'), 'Raw </script><script> must never appear unescaped');
    assert.ok(!html.includes('<img src=x onerror=alert(1)>'), 'Raw <img> payload must be HTML-escaped');
    assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'), 'Escaped detail text should be present');
    assert.equal(escapeHtml('<script>"&\'"</script>'), '&lt;script&gt;&quot;&amp;&#39;&quot;&lt;/script&gt;');
    assert.ok(!safeJsonForScript({ s: '</script>' }).includes('</script>'));

    // Embedded JSON parses cleanly back to exact run data
    const jsonMatch = /<script id="ab-report-data" type="application\/json">([\s\S]*?)<\/script>/.exec(html);
    assert.ok(jsonMatch, 'Embedded ab-report-data script block missing');
    const embedded = JSON.parse(jsonMatch[1]);
    assert.equal(embedded.runs.length, 2);

    // Inline browser JS compiles with zero syntax errors
    const inlineScripts = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)]
      .filter(m => !m[0].includes('application/json'));
    assert.equal(inlineScripts.length, 1);
    assert.doesNotThrow(() => new vm.Script(inlineScripts[0][1]));

    // Executive summary KPIs present
    assert.ok(html.includes('Pass Rate'));
    assert.ok(html.includes('Avg Check Score'));
    assert.ok(html.includes('Median Wall Time'));
    assert.ok(html.includes('Median Turns'));
    assert.ok(html.includes('Single-Call Turns'));
    assert.ok(html.includes('Median Cost'));
    assert.ok(html.includes('Interventions Acted'));
    assert.ok(html.includes('6/6'));
    assert.ok(html.includes('3/6'));

    // Per-Requirement Check Matrix (REQ-1..REQ-6)
    for (let i = 1; i <= 6; i += 1) {
      assert.ok(html.includes(`REQ-${i}`), `Missing REQ-${i} in check matrix`);
    }

    // Intervention badges & timeline entries present in SSR inspector
    for (const rule of [
      'env_fact_sheet',
      'structured_junior_protocol',
      'fix_edit_anchor',
      'recover_partial_write',
      'keep_best_green_checkpoint',
      'before_settle_contract',
    ]) {
      assert.ok(html.includes(rule), `Missing intervention badge ${rule}`);
    }
    assert.ok(html.includes('B injected'), 'Missing injected byte count badge');
    assert.ok(html.includes('ensureQueueSchema'), 'Missing candidate.patch diff content');

    // CLI invocations via both `ab.mjs visualize` and `visualize-ab.mjs`
    const cliHtml1 = join(outDir, 'via-ab.html');
    const out1 = execFileSync('node', [AB_SCRIPT, 'visualize', outDir, '--out', cliHtml1], { encoding: 'utf8' });
    assert.ok(out1.includes(cliHtml1));
    assert.equal(existsSync(cliHtml1), true);

    const cliHtml2 = join(outDir, 'via-vis.html');
    const out2 = execFileSync('node', [VIS_SCRIPT, outDir, '--out', cliHtml2], { encoding: 'utf8' });
    assert.ok(out2.includes(cliHtml2));
    assert.equal(existsSync(cliHtml2), true);

    // loadAbRunData sanity
    const loaded = loadAbRunData(outDir);
    assert.equal(loaded.summary.length, 2);
    assert.equal(loaded.summary[0].arm, 'vanilla');
    assert.equal(loaded.summary[1].arm, 'profiled');
  } finally {
    rmSync(outDir, { recursive: true, force: true });
  }
});

test('ab.mjs bundle: writes summary.json + report.html and creates clean portable .zip (both system zip & pure-Node fallback) excluding work/ & secrets', () => {
  const outDir = createFixtureAbDir();
  try {
    const cliZip = join(outDir, 'cli-proof.zip');
    const out = execFileSync('node', [AB_SCRIPT, 'bundle', outDir, '--out', cliZip], { encoding: 'utf8' });
    assert.ok(out.includes(cliZip));
    assert.equal(existsSync(join(outDir, 'summary.json')), true);
    assert.equal(existsSync(join(outDir, 'report.html')), true);
    assert.equal(existsSync(cliZip), true);

    // Verify summary.json is valid and contains zero env secrets
    const summaryText = readFileSync(join(outDir, 'summary.json'), 'utf8');
    const summaryObj = JSON.parse(summaryText);
    assert.equal(summaryObj.totalRuns, 2);
    assert.equal(summaryObj.arms.length, 2);
    assert.ok(!summaryText.includes('sk-secret-must-not-leak'));

    // Also test pure-Node ZIP builder directly
    const nodeZip = join(outDir, 'node-proof.zip');
    const nodeBundle = createProofBundle(outDir, nodeZip, { preferNode: true });
    assert.equal(nodeBundle.engine, 'node-zip');
    assert.equal(existsSync(nodeZip), true);

    // Verify BOTH zip archives pass integrity verification (`unzip -t`) and have exact expected allowlisted entries
    for (const zipPath of [cliZip, nodeZip]) {
      const testOut = execFileSync('unzip', ['-t', zipPath], { encoding: 'utf8' });
      assert.ok(testOut.includes('No errors detected'), `unzip -t failed for ${zipPath}`);

      const listOut = execFileSync('unzip', ['-Z1', zipPath], { encoding: 'utf8' });
      const entries = listOut.trim().split('\n').filter(Boolean);

      assert.ok(entries.includes('summary.json'));
      assert.ok(entries.includes('report.html'));
      for (const arm of ['vanilla-1', 'profiled-1']) {
        for (const f of ['result.json', 'check-report.json', 'check.log', 'candidate.patch', 'events.jsonl']) {
          assert.ok(
            entries.includes(`event-queue-ledger/${arm}/${f}`),
            `Missing ${arm}/${f} in ${zipPath}`,
          );
        }
      }

      // Strictly excluded: work/ and any .env secrets
      assert.ok(!entries.some(e => e.includes('/work/')), `work/ leaked into ${zipPath}`);
      assert.ok(!entries.some(e => e.endsWith('.env')), `.env leaked into ${zipPath}`);
    }
  } finally {
    rmSync(outDir, { recursive: true, force: true });
  }
});
