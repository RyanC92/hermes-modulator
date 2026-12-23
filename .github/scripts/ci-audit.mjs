#!/usr/bin/env node
// Free-tier CI enforcement audit.
//
// GitHub only allows branch protection / rulesets on PUBLIC repos or paid
// private repos, so this script is the enforcement layer for private repos:
//   - Red/missing-concluded "CI Gate" on an open, non-draft PR -> label
//     `ci-red`, explanatory comment, auto-close (reopen after fixing).
//   - Pending CI -> left alone (never close a PR whose checks are running).
//   - Green gate -> `ci-red` label removed.
//   - Weekly/manual run -> upserts a single `[ci-health]` issue summarizing
//     open red/pending PRs and any direct pushes to the default branch
//     (commits on the default branch that are not a merged-PR squash commit,
//     counted only after the baseline SHA stored in the health issue).
//
// Uses only the gh CLI + GITHUB_TOKEN (no extra secrets, no cost).
// Safe to re-run: comments are deduped by a per-SHA marker.

import { execFileSync } from 'node:child_process';

const MARKER_PREFIX = '<!-- ci-enforcement:';
const HEALTH_TITLE = '[ci-health] Weekly CI enforcement audit';
const RED_LABEL = 'ci-red';
const HEALTH_LABEL = 'ci-health';

function gh(args, { json = true } = {}) {
  const out = execFileSync('gh', args, {
    encoding: 'utf8',
    env: { ...process.env, GH_TOKEN: process.env.GH_TOKEN || process.env.GITHUB_TOKEN || '' },
    stdio: ['ignore', 'pipe', 'pipe'],
  }).trim();
  if (!json) return out;
  return out ? JSON.parse(out) : null;
}

function ghTry(args, opts = {}) {
  try {
    return gh(args, opts);
  } catch (err) {
    console.log(`warn: gh ${args.slice(0, 3).join(' ')} failed: ${String(err.stderr || err.message).slice(0, 300)}`);
    return opts.json === false ? '' : null;
  }
}

const repo = process.env.GITHUB_REPOSITORY || ghTry(['repo', 'view', '--json', 'nameWithOwner', '-q', '.nameWithOwner'], { json: false }).trim();
if (!repo) throw new Error('Could not determine repository (set GITHUB_REPOSITORY or run in a repo with gh auth).');
const defaultBranch = ghTry(['api', `repos/${repo}`, '--jq', '.default_branch'], { json: false }).trim() || 'main';
const eventName = process.env.EVENT_NAME || process.env.GITHUB_EVENT_NAME || 'manual';
const runUrl = process.env.GITHUB_SERVER_URL && process.env.GITHUB_RUN_ID
  ? `${process.env.GITHUB_SERVER_URL}/${repo}/actions/runs/${process.env.GITHUB_RUN_ID}`
  : '';

console.log(`ci-audit repo=${repo} default=${defaultBranch} event=${eventName}`);

// Labels (idempotent).
ghTry(['label', 'create', RED_LABEL, '--repo', repo, '--color', 'B60205', '--description', 'CI Gate is red — PR auto-closed by ci-enforcement', '--force']);
ghTry(['label', 'create', HEALTH_LABEL, '--repo', repo, '--color', '0366D6', '--description', 'Weekly CI enforcement health audit', '--force']);

function gateState(sha) {
  const data = ghTry(['api', `repos/${repo}/commits/${sha}/check-runs?per_page=100`]);
  const runs = data?.check_runs || [];
  const gate = runs.find((r) => r.name === 'CI Gate');
  if (!gate) return { state: 'missing' };
  if (gate.status !== 'completed') return { state: 'pending', url: gate.html_url };
  return { state: gate.conclusion === 'success' ? 'green' : 'red', url: gate.html_url, conclusion: gate.conclusion };
}

function hasEnforcementComment(number, sha) {
  const comments = ghTry(['api', `repos/${repo}/issues/${number}/comments?per_page=100`, '--jq', '[.[].body]']) || [];
  return comments.some((b) => typeof b === 'string' && b.includes(`${MARKER_PREFIX}${sha} -->`));
}

const openPrs = ghTry(['pr', 'list', '--repo', repo, '--state', 'open', '--limit', '200', '--json', 'number,title,headRefOid,author,labels,isDraft,url']) || [];
const summary = { audited: 0, green: 0, pending: [], red: [], missing: [], draftsSkipped: 0 };

for (const pr of openPrs) {
  if (pr.isDraft) { summary.draftsSkipped++; continue; }
  summary.audited++;
  const gate = gateState(pr.headRefOid);
  const labels = (pr.labels || []).map((l) => l.name);
  const author = pr.author?.login || '';

  if (gate.state === 'green') {
    summary.green++;
    if (labels.includes(RED_LABEL)) ghTry(['pr', 'edit', String(pr.number), '--repo', repo, '--remove-label', RED_LABEL]);
    continue;
  }
  if (gate.state === 'pending') { summary.pending.push(`#${pr.number}`); continue; }
  if (gate.state === 'missing') { summary.missing.push(`#${pr.number}`); continue; }

  // Red gate: label + comment + close (except Dependabot, which self-updates).
  summary.red.push(`#${pr.number}`);
  console.log(`RED #${pr.number} by ${author} gate=${gate.conclusion}`);
  if (!labels.includes(RED_LABEL)) ghTry(['pr', 'edit', String(pr.number), '--repo', repo, '--add-label', RED_LABEL]);
  if (!hasEnforcementComment(pr.number, pr.headRefOid)) {
    const body = [
      `${MARKER_PREFIX}${pr.headRefOid} -->`,
      '## CI Gate is red — auto-closed by ci-enforcement',
      '',
      `The **CI Gate** check concluded \`${gate.conclusion || 'failure'}\` for \`${pr.headRefOid.slice(0, 7)}\` (${gate.url || 'see checks tab'}).`,
      '',
      'This repo is private on the free GitHub plan, so branch protection cannot block merges server-side; this audit closes red PRs instead.',
      'Fix the failure and push the fix' + (author === 'dependabot[bot]' ? ' — Dependabot will rebase automatically.' : ', then **reopen this PR** — reopening re-runs the audit and it stays open once CI is green.'),
      ...(runUrl ? ['', `Audit run: ${runUrl}`] : []),
    ].join('\n');
    ghTry(['pr', 'comment', String(pr.number), '--repo', repo, '--body', body], { json: false });
  }
  if (author !== 'dependabot[bot]') {
    ghTry(['pr', 'close', String(pr.number), '--repo', repo], { json: false });
    console.log(`closed #${pr.number}`);
  }
}

console.log(`audit done: ${JSON.stringify(summary)}`);

// Weekly / manual health issue (single rolling issue, baseline = first run head).
if (eventName === 'schedule' || eventName === 'workflow_dispatch' || eventName === 'manual') {
  const issues = ghTry(['issue', 'list', '--repo', repo, '--state', 'open', '--label', HEALTH_LABEL, '--limit', '5', '--json', 'number,title,body']) || [];
  const health = issues.find((i) => i.title === HEALTH_TITLE) || issues[0];
  const headSha = (ghTry(['api', `repos/${repo}/commits/${defaultBranch}`, '--jq', '.sha'], { json: false }) || '').trim();

  let baseline = health?.body?.match(/ci-baseline:([0-9a-f]{40})/)?.[1] || '';
  let directPushes = [];
  let baselineNote = '';
  if (!baseline && headSha) {
    baseline = headSha;
    baselineNote = `Baseline established this run at \`${baseline.slice(0, 7)}\`; direct pushes are detected from the next audit onward.`;
  } else if (baseline) {
    const merged = ghTry(['api', `repos/${repo}/pulls?state=closed&per_page=100&sort=updated&direction=desc`, '--jq', '[.[].merge_commit_sha | select(. != null)]']) || [];
    const mergedSet = new Set(merged);
    const commits = ghTry(['api', `repos/${repo}/commits?sha=${defaultBranch}&per_page=100`, '--jq', '[.[] | {sha, parents: [.parents[].sha]}]']) || [];
    const afterBaseline = [];
    for (const c of commits) {
      if (c.sha === baseline) break;
      afterBaseline.push(c);
    }
    directPushes = afterBaseline.filter((c) => !mergedSet.has(c.sha) && (c.parents || []).length > 0);
    if (commits.length && !commits.some((c) => c.sha === baseline)) baselineNote = 'Baseline commit fell out of the last 100 commits; direct-push list may be truncated.';
  }

  const lines = [
    `<!-- ci-baseline:${baseline} ${MARKER_PREFIX}health -->`,
    `Weekly CI enforcement audit (${new Date().toISOString()})${runUrl ? ` — ${runUrl}` : ''}`,
    '',
    `- Open PRs audited: ${summary.audited} (drafts skipped: ${summary.draftsSkipped})`,
    `- Green: ${summary.green}`,
    `- Pending/missing CI Gate: ${[...summary.pending, ...summary.missing.map((n) => `${n} (missing)` )].join(', ') || 'none'}`,
    `- Red CI Gate (labelled${summary.red.length ? '; non-Dependabot PRs auto-closed' : ''}): ${summary.red.join(', ') || 'none'}`,
    '',
    '### Direct pushes to default branch since baseline',
    baselineNote || (directPushes.length
      ? directPushes.map((c) => `- \`${c.sha.slice(0, 7)}\` — not a merged PR squash; use a branch + PR (see scripts/pre-push-guard.sh)`).join('\n')
      : '- none detected'),
    '',
    'Free-plan note: branch protection/rulesets require GitHub Pro (private) or a public repo. Enforcement here = local pre-push guard + this audit auto-closing red PRs.',
  ];
  const body = lines.join('\n');

  if (health) {
    ghTry(['issue', 'comment', String(health.number), '--repo', repo, '--body', body], { json: false });
    console.log(`health comment on #${health.number}`);
  } else {
    const created = ghTry(['issue', 'create', '--repo', repo, '--title', HEALTH_TITLE, '--label', HEALTH_LABEL, '--body', body], { json: false });
    console.log(`health issue created: ${created}`);
  }
}
