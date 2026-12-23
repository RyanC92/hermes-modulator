import { describe, it } from 'node:test';
import assert from 'node:assert/strict';

import { parseSpecMarkdown } from '../src/spec-parser.mjs';

const SAMPLE_MEDIUM_SPEC = `# Session Rate Limiter

## Overview & Scope

Implement a deterministic token-bucket rate limiter for API routes without adding third-party packages.

### Target files
- \`src/rate-limiter.mjs\` (new)
- \`src/http-server.mjs\` (wire middleware)
- test/rate-limiter.test.mjs — unit & concurrency tests

Out of scope: distributed Redis coordination (see https://example.com/rfc-9999 and v1.2.3 notes).

## Shared Contracts

\`\`\`ts
export interface RateLimitResult {
  allowed: boolean;
  remaining: number;
  retryAfterMs: number;
}
\`\`\`

## Requirements

### REQ-1: Fixed-capacity token bucket refill
Refill tokens proportionally to elapsed monotonic milliseconds up to \`capacity\`.
Never exceed \`capacity\` even after long idle intervals.

### REQ-2: Reject requests when empty
Return \`{ allowed: false, remaining: 0, retryAfterMs }\` when fewer than 1 token is available.

### REQ-3: Per-key isolation
Exhausting key A must never throttle key B.

## Acceptance & Verification

Run all verification commands from checkout root:

\`\`\`bash
# Run unit tests
node --test test/rate-limiter.test.mjs
npm test
\`\`\`

Also verify syntax with \`node --check src/rate-limiter.mjs\`.
`;

describe('parseSpecMarkdown()', () => {
  it('parses title, requirements, target files, verify commands, sections, and difficulty', () => {
    const parsed = parseSpecMarkdown(SAMPLE_MEDIUM_SPEC, '.modulator/specs/rate-limiter/spec.md');

    assert.equal(parsed.path, '.modulator/specs/rate-limiter/spec.md');
    assert.equal(parsed.title, 'Session Rate Limiter');
    assert.equal(parsed.charCount, SAMPLE_MEDIUM_SPEC.length);
    assert.equal(parsed.hasContractsSection, true);
    assert.equal(parsed.hasAcceptanceSection, true);
    assert.equal(parsed.requirementCount, 3);
    assert.deepEqual(
      parsed.requirements.map((r) => r.id),
      ['REQ-1', 'REQ-2', 'REQ-3'],
    );
    assert.equal(parsed.requirements[0].title, 'Fixed-capacity token bucket refill');
    assert.match(parsed.requirements[0].body, /Never exceed `capacity`/);
    assert.deepEqual(parsed.targetFiles, [
      'src/rate-limiter.mjs',
      'src/http-server.mjs',
      'test/rate-limiter.test.mjs',
    ]);
    assert.deepEqual(parsed.verifyCommands, [
      'node --test test/rate-limiter.test.mjs',
      'npm test',
      'node --check src/rate-limiter.mjs',
    ]);
    assert.equal(parsed.difficulty, 'medium');
    assert.deepEqual(parsed.warnings, []);
  });

  it('extracts bullet-style REQ-* items and ignores headings inside fenced code blocks', () => {
    const md = `# Bullet Spec

## Overview & Scope
Target files: \`src/alpha.mjs\`, \`src/beta.mjs\`

## Shared Contracts
\`\`\`markdown
# Fake Heading Inside Fence
## Acceptance & Verification
### REQ-999: Fake requirement inside code block
\`\`\`

## Requirements
- **REQ-1:** Validate input payload strictly.
  Must return structured error codes.
- [REQ-2] Emit deterministic JSON output.
1. REQ-3 — Clean up temporary files on failure.
- **REQ-4: Wrapped bold title**

## Acceptance & Verification
\`\`\`sh
node --test \\
  test/alpha.test.mjs
\`\`\`
`;
    const parsed = parseSpecMarkdown(md);
    assert.equal(parsed.title, 'Bullet Spec');
    assert.equal(parsed.requirementCount, 4);
    assert.deepEqual(
      parsed.requirements.map((r) => r.id),
      ['REQ-1', 'REQ-2', 'REQ-3', 'REQ-4'],
    );
    assert.equal(parsed.requirements[0].title, 'Validate input payload strictly.');
    assert.equal(parsed.requirements[3].title, 'Wrapped bold title');
    assert.match(parsed.requirements[0].body, /structured error codes/);
    assert.deepEqual(parsed.targetFiles, ['src/alpha.mjs', 'src/beta.mjs']);
    assert.deepEqual(parsed.verifyCommands, ['node --test test/alpha.test.mjs']);
    assert.equal(parsed.hasAcceptanceSection, true);
    assert.equal(parsed.hasContractsSection, true);
  });

  it('classifies easy vs hard specs accurately for junior_protocol_gate thresholds', () => {
    const easySpec = `# Tiny Fix

## Overview & Scope
- \`src/tiny.mjs\`

## Shared Contracts
Keep \`add(a, b)\` signature unchanged.

## Requirements
### REQ-1: Handle negative numbers
Return exact sum.

## Acceptance & Verification
- \`node --test test/tiny.test.mjs\`
`;
    const easy = parseSpecMarkdown(easySpec);
    assert.equal(easy.difficulty, 'easy');
    assert.equal(easy.requirementCount, 1);

    const filler = 'Detailed contract invariant and boundary specification clause. '.repeat(14);
    const hardReqs = [1, 2, 3, 4, 5, 6]
      .map((n) => `### REQ-${n}: Complex contract requirement ${n}\n${filler}\n`)
      .join('\n');
    const hardSpec = `# Distributed Cache Coordinator

## Overview & Scope
- \`src/cache.mjs\`
- \`src/wal.mjs\`
- \`test/cache.test.mjs\`

## Shared Contracts
Strict atomic write-ahead log protocol.

## Requirements
${hardReqs}

## Acceptance & Verification
\`\`\`bash
npm test
\`\`\`
`;
    const hard = parseSpecMarkdown(hardSpec);
    assert.ok(hard.charCount >= 4000, `Expected >= 4000 chars, got ${hard.charCount}`);
    assert.ok(hard.requirementCount >= 5, `Expected >= 5 requirements, got ${hard.requirementCount}`);
    assert.equal(hard.difficulty, 'hard');
  });

  it('emits warnings for missing sections, missing requirements, and duplicate REQ IDs', () => {
    const sparse = `Just a paragraph with no headings.

- REQ-1: First
- REQ-1: Duplicate
`;
    const parsed = parseSpecMarkdown(sparse);
    assert.equal(parsed.title, '');
    assert.equal(parsed.hasContractsSection, false);
    assert.equal(parsed.hasAcceptanceSection, false);
    assert.equal(parsed.requirementCount, 1);
    assert.ok(parsed.warnings.some((w) => /Title/.test(w)));
    assert.ok(parsed.warnings.some((w) => /Shared Contracts/.test(w)));
    assert.ok(parsed.warnings.some((w) => /Acceptance & Verification/.test(w)));
    assert.ok(parsed.warnings.some((w) => /Duplicate requirement ID: REQ-1/.test(w)));
  });

  it('throws TypeError when given non-string markdown', () => {
    assert.throws(() => parseSpecMarkdown(null), TypeError);
    assert.throws(() => parseSpecMarkdown(42), TypeError);
  });
});
