import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

import { ALLOWED_PRIMITIVES, SCHEMA_VERSION, validateProfile } from '../src/schema-validator.mjs';
import { bundledProfilePath, loadProfile, matchesModel, sha256Hex } from '../src/profile-loader.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '..');

async function loadReferenceRaw(id = 'deepseek-official-v2') {
  const path = bundledProfilePath(id);
  const text = await readFile(path, 'utf8');
  return { path, text, obj: JSON.parse(text) };
}

describe('schema/profile.schema.json & validateProfile()', () => {
  it('schema file parses and lists all 18 closed primitives', async () => {
    const schemaText = await readFile(join(ROOT, 'schema', 'profile.schema.json'), 'utf8');
    const schema = JSON.parse(schemaText);
    assert.equal(schema.properties.schema_version.const, SCHEMA_VERSION);
    assert.equal(schema.additionalProperties, false);
    assert.deepEqual(schema.$defs.primitive.enum, [...ALLOWED_PRIMITIVES]);
    assert.equal(ALLOWED_PRIMITIVES.length, 18);
  });

  it('validates the bundled DeepSeek Official v2 reference profile cleanly', async () => {
    const { obj } = await loadReferenceRaw();
    const res = validateProfile(obj);
    assert.equal(res.ok, true, `Expected valid profile, got errors: ${res.errors.join('; ')}`);
    assert.deepEqual(res.errors, []);

    const buildIds = obj.rules.filter((r) => r.role === 'build').map((r) => r.id);
    const reviewIds = obj.rules.filter((r) => r.role === 'review').map((r) => r.id);

    assert.deepEqual(
      new Set(buildIds),
      new Set([
        'core_build_contract',
        'recover_partial_write',
        'env_fact_sheet',
        'pre_commit_hygiene_check',
        'keep_best_green_checkpoint',
        'structured_junior_protocol',
        'fix_edit_anchor',
        'fix_missing_path',
        'stop_shell_patching',
        'parallelize_midrun_tools',
        'stop_serial_lookups',
      ]),
    );

    assert.deepEqual(
      new Set(reviewIds),
      new Set([
        'review_env_fact_sheet',
        'escalate_demoted_finding',
        'triage_blocking_findings',
        'trace_prod_from_test_flaw',
        'audit_caller_and_producer_seams',
        'verify_review_with_live_probe',
        'parallelize_review_tools',
      ]),
    );
  });

  it('validates the bundled DeepSeek Isoquant v2 (US ZDR) profile cleanly', async () => {
    const { obj } = await loadReferenceRaw('deepseek-isoquant-v2');
    const res = validateProfile(obj);
    assert.equal(res.ok, true, `Expected valid profile, got errors: ${res.errors.join('; ')}`);
    assert.deepEqual(res.errors, []);

    assert.equal(obj.profile_id, 'deepseek-isoquant-v2');
    assert.deepEqual(obj.match, {
      selector: 'isoquant/deepseek-v4.1-flash',
      provider: 'isoquant',
      model_id: 'deepseek-v4.1-flash',
      wire_api: 'openai-completions',
      aliases: [],
    });
    assert.deepEqual(obj.compute_bounds, {
      ambient_thinking: null,
      build_thinking: null,
      review_thinking: null,
      context_ceiling_tokens: null,
    });
    assert.match(obj.provenance.notes, /Zero Data Retention|ZDR/);

    const buildIds = obj.rules.filter((r) => r.role === 'build').map((r) => r.id);
    const reviewIds = obj.rules.filter((r) => r.role === 'review').map((r) => r.id);

    assert.deepEqual(
      new Set(buildIds),
      new Set([
        'core_build_contract',
        'recover_partial_write',
        'env_fact_sheet',
        'pre_commit_hygiene_check',
        'keep_best_green_checkpoint',
        'structured_junior_protocol',
        'fix_edit_anchor',
        'fix_missing_path',
        'stop_shell_patching',
        'parallelize_midrun_tools',
        'stop_serial_lookups',
      ]),
    );

    assert.deepEqual(
      new Set(reviewIds),
      new Set([
        'review_env_fact_sheet',
        'escalate_demoted_finding',
        'triage_blocking_findings',
        'trace_prod_from_test_flaw',
        'audit_caller_and_producer_seams',
        'verify_review_with_live_probe',
        'parallelize_review_tools',
      ]),
    );

    const shellGuard = obj.rules.find((r) => r.id === 'stop_shell_patching');
    assert.equal(shellGuard.pathway, 'tool_result_nudge');
    assert.equal(shellGuard.fallback_pathway, null);
    assert.equal(shellGuard.params.tool_mode, 'chat_ro_rich');

    const serialGuard = obj.rules.find((r) => r.id === 'stop_serial_lookups');
    assert.equal(serialGuard.pathway, 'tool_result_nudge');
    assert.equal(serialGuard.fallback_pathway, null);
    assert.equal(Object.hasOwn(serialGuard.templates, 'prefill'), false);
  });

  it('rejects unknown top-level and nested properties fail-closed', async () => {
    const { obj } = await loadReferenceRaw();

    const withTopExtra = structuredClone(obj);
    withTopExtra.exec_hook = 'echo pwned';
    assert.equal(validateProfile(withTopExtra).ok, false);

    const withMatchExtra = structuredClone(obj);
    withMatchExtra.match.extra = true;
    assert.equal(validateProfile(withMatchExtra).ok, false);

    const withWhenExtra = structuredClone(obj);
    withWhenExtra.rules[0].when.regex = '.*';
    assert.equal(validateProfile(withWhenExtra).ok, false);
  });

  it('rejects unknown primitives and unknown rule params (zero code/command/regex surface)', async () => {
    const { obj } = await loadReferenceRaw();

    const badPrimitive = structuredClone(obj);
    badPrimitive.rules[0].primitive = 'shell_exec';
    const r1 = validateProfile(badPrimitive);
    assert.equal(r1.ok, false);
    assert.match(r1.errors.join('\n'), /unknown primitive/);

    const badParam = structuredClone(obj);
    badParam.rules[0].params.command = 'rm -rf /';
    const r2 = validateProfile(badParam);
    assert.equal(r2.ok, false);
    assert.match(r2.errors.join('\n'), /unknown parameter "command"/);
  });

  it('rejects non-string templates and non-identifier placeholders', async () => {
    const { obj } = await loadReferenceRaw();

    const nonStringTpl = structuredClone(obj);
    nonStringTpl.rules[0].templates.text = ['not', 'a', 'string'];
    assert.equal(validateProfile(nonStringTpl).ok, false);

    const badPlaceholder = structuredClone(obj);
    badPlaceholder.rules[0].templates.text = 'Hello {{process.exit(1)}}';
    const r2 = validateProfile(badPlaceholder);
    assert.equal(r2.ok, false);
    assert.match(r2.errors.join('\n'), /invalid template placeholder/);
  });

  it('rejects duplicate rule IDs and invalid provenance URLs', async () => {
    const { obj } = await loadReferenceRaw();

    const dupRule = structuredClone(obj);
    dupRule.rules.push(structuredClone(obj.rules[0]));
    const r1 = validateProfile(dupRule);
    assert.equal(r1.ok, false);
    assert.match(r1.errors.join('\n'), /duplicate rule id/);

    const badUrl = structuredClone(obj);
    badUrl.provenance.source_url = 'http://insecure.example.com/profile.json';
    const r2 = validateProfile(badUrl);
    assert.equal(r2.ok, false);
    assert.match(r2.errors.join('\n'), /https:\/\//);

    const goodUrl = structuredClone(obj);
    goodUrl.provenance.source_url = 'https://pathguided.ai/profiles/deepseek-official-v2.profile.json';
    assert.equal(validateProfile(goodUrl).ok, true);
  });

  it('rejects non-object roots', () => {
    assert.equal(validateProfile(null).ok, false);
    assert.equal(validateProfile([]).ok, false);
    assert.equal(validateProfile('string').ok, false);
  });
});

describe('matchesModel()', () => {
  it('matches exact provider/model, ignores :thinking suffixes, and respects aliases', async () => {
    const { obj } = await loadReferenceRaw();
    const withAliases = structuredClone(obj);
    withAliases.match.aliases = ['deepseek/deepseek-v4.1-flash', 'custom/ds-flash'];

    assert.equal(matchesModel(withAliases, 'deepseek', 'deepseek-flash'), true);
    assert.equal(matchesModel(withAliases, 'DeepSeek', 'DeepSeek-Flash'), true);
    assert.equal(matchesModel(withAliases, 'deepseek', 'deepseek-flash:thinking'), true);
    assert.equal(matchesModel(withAliases, 'deepseek', 'deepseek-flash:max'), true);
    assert.equal(matchesModel(withAliases, 'deepseek', 'deepseek-flash:high'), true);
    assert.equal(matchesModel(withAliases, 'deepseek', 'deepseek-v4.1-flash:thinking'), true);
    assert.equal(matchesModel(withAliases, 'custom', 'ds-flash'), true);
    assert.equal(matchesModel(withAliases, '', 'deepseek/deepseek-flash:max'), true);

    assert.equal(matchesModel(withAliases, 'isoquant', 'deepseek-flash'), false);
    assert.equal(matchesModel(withAliases, 'deepseek', 'deepseek-chat'), false);
    assert.equal(matchesModel(withAliases, 'deepseek', 'deepseek-flash:8b'), false);
    assert.equal(matchesModel(null, 'deepseek', 'deepseek-flash'), false);
  });

  it('matches the bundled DeepSeek Isoquant v2 selector and thinking suffixes', async () => {
    const { obj } = await loadReferenceRaw('deepseek-isoquant-v2');

    assert.equal(matchesModel(obj, 'isoquant', 'deepseek-v4.1-flash'), true);
    assert.equal(matchesModel(obj, 'Isoquant', 'DeepSeek-V4.1-Flash:max'), true);
    assert.equal(matchesModel(obj, 'isoquant', 'deepseek-v4.1-flash:thinking'), true);
    assert.equal(matchesModel(obj, '', 'isoquant/deepseek-v4.1-flash:high'), true);

    assert.equal(matchesModel(obj, 'deepseek', 'deepseek-flash'), false);
    assert.equal(matchesModel(obj, 'deepseek', 'deepseek-v4.1-flash'), false);
  });
});

describe('loadProfile()', () => {
  it('loads the bundled profile by ID and verifies SHA-256', async () => {
    const { text } = await loadReferenceRaw();
    const expected = sha256Hex(text);

    const loaded = await loadProfile({ source: 'deepseek-official-v2', expectedSha256: `sha256:${expected}` });
    assert.equal(loaded.profile.profile_id, 'deepseek-official-v2');
    assert.equal(loaded.sha256, expected);
    assert.equal(loaded.fromCache, false);

    await assert.rejects(
      () => loadProfile({ source: 'deepseek-official-v2', expectedSha256: '0'.repeat(64) }),
      /SHA-256 mismatch/,
    );
    await assert.rejects(
      () => loadProfile({ source: 'deepseek-official-v2', expectedSha256: 'not-a-hash' }),
      /Invalid expectedSha256/,
    );
  });

  it('loads the bundled deepseek-isoquant-v2 profile by ID and verifies SHA-256', async () => {
    const { text } = await loadReferenceRaw('deepseek-isoquant-v2');
    const expected = sha256Hex(text);

    const loaded = await loadProfile({ source: 'deepseek-isoquant-v2', expectedSha256: `sha256:${expected}` });
    assert.equal(loaded.profile.profile_id, 'deepseek-isoquant-v2');
    assert.equal(loaded.profile.match.selector, 'isoquant/deepseek-v4.1-flash');
    assert.equal(loaded.sha256, expected);
    assert.equal(loaded.fromCache, false);
  });

  it('rejects unknown bundled profile IDs and path traversal', async () => {
    await assert.rejects(() => loadProfile({ source: 'nonexistent-model-v9' }), /Unknown bundled profile/);
    assert.throws(() => bundledProfilePath('../secret'), /Invalid bundled profile id/);
  });

  it('loads from a local file path and rejects invalid local JSON fail-closed', async () => {
    const tmp = await mkdtemp(join(tmpdir(), 'pi-modulator-local-'));
    try {
      const { text } = await loadReferenceRaw();
      const validPath = join(tmp, 'custom.profile.json');
      await writeFile(validPath, text, 'utf8');

      const loaded = await loadProfile({ source: validPath });
      assert.equal(loaded.profile.profile_id, 'deepseek-official-v2');
      assert.equal(loaded.fromCache, false);

      const badPath = join(tmp, 'bad.profile.json');
      await writeFile(badPath, JSON.stringify({ schema_version: 'wrong' }), 'utf8');
      await assert.rejects(() => loadProfile({ source: badPath }), /Profile validation failed/);
    } finally {
      await rm(tmp, { recursive: true, force: true });
    }
  });

  it('rejects non-localhost http:// URLs and non-http protocols', async () => {
    await assert.rejects(
      () => loadProfile({ source: 'http://example.com/profile.json' }),
      /Refused insecure HTTP/,
    );
    await assert.rejects(
      () => loadProfile({ source: 'ftp://example.com/profile.json' }),
      /Unsupported profile URL protocol/,
    );
  });

  it('fetches https:// URLs, verifies SHA-256, caches on disk, and serves offline from cache', async () => {
    const tmp = await mkdtemp(join(tmpdir(), 'pi-modulator-cache-'));
    try {
      const { text } = await loadReferenceRaw();
      const hash = sha256Hex(text);
      const url = 'https://profiles.pathguided.ai/deepseek-official-v2.profile.json';

      let fetchCalls = 0;
      const mockFetch = async (requestedUrl) => {
        fetchCalls += 1;
        assert.equal(requestedUrl, url);
        return { ok: true, status: 200, statusText: 'OK', text: async () => text };
      };

      // 1. Online fetch populates cache
      const first = await loadProfile({
        source: url,
        expectedSha256: hash,
        cacheDir: tmp,
        offline: false,
        fetchImpl: mockFetch,
      });
      assert.equal(fetchCalls, 1);
      assert.equal(first.fromCache, false);
      assert.equal(first.sha256, hash);

      // 2. Second call with same expectedSha256 hits content-addressed cache without fetching
      const second = await loadProfile({
        source: url,
        expectedSha256: hash,
        cacheDir: tmp,
        offline: false,
        fetchImpl: mockFetch,
      });
      assert.equal(fetchCalls, 1);
      assert.equal(second.fromCache, true);
      assert.equal(second.sha256, hash);

      // 3. Offline mode serves from cache without calling fetchImpl
      const third = await loadProfile({
        source: url,
        cacheDir: tmp,
        offline: true,
        fetchImpl: async () => {
          throw new Error('fetch should not be called offline');
        },
      });
      assert.equal(third.fromCache, true);
      assert.equal(third.profile.profile_id, 'deepseek-official-v2');

      // 4. PI_OFFLINE=1 env var also serves from cache without calling fetchImpl
      const prevOffline = process.env.PI_OFFLINE;
      process.env.PI_OFFLINE = '1';
      try {
        const envOffline = await loadProfile({
          source: url,
          cacheDir: tmp,
          fetchImpl: async () => {
            throw new Error('fetch should not be called when PI_OFFLINE=1');
          },
        });
        assert.equal(envOffline.fromCache, true);
      } finally {
        if (prevOffline === undefined) delete process.env.PI_OFFLINE;
        else process.env.PI_OFFLINE = prevOffline;
      }

      // 5. Offline mode fails on cache miss
      await assert.rejects(
        () => loadProfile({ source: 'https://profiles.pathguided.ai/uncached.json', cacheDir: tmp, offline: true }),
        /Offline mode is active/,
      );
    } finally {
      await rm(tmp, { recursive: true, force: true });
    }
  });

  it('does not poison cache when remote payload fails SHA-256 or schema validation', async () => {
    const tmp = await mkdtemp(join(tmpdir(), 'pi-modulator-nopoison-'));
    try {
      const { text } = await loadReferenceRaw();
      const url = 'https://profiles.pathguided.ai/tampered.profile.json';

      await assert.rejects(
        () =>
          loadProfile({
            source: url,
            expectedSha256: 'a'.repeat(64),
            cacheDir: tmp,
            offline: false,
            fetchImpl: async () => ({ ok: true, status: 200, text: async () => text }),
          }),
        /SHA-256 mismatch/,
      );

      await assert.rejects(
        () =>
          loadProfile({
            source: url,
            cacheDir: tmp,
            offline: false,
            fetchImpl: async () => ({
              ok: true,
              status: 200,
              text: async () => JSON.stringify({ schema_version: 'bad' }),
            }),
          }),
        /Profile validation failed/,
      );

      const files = await readdir(tmp);
      assert.deepEqual(files, []);
    } finally {
      await rm(tmp, { recursive: true, force: true });
    }
  });

  it('allows http://127.0.0.1 for local integration tests', async () => {
    const tmp = await mkdtemp(join(tmpdir(), 'pi-modulator-http-'));
    const { text } = await loadReferenceRaw();
    const server = createServer((req, res) => {
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(text);
    });

    await new Promise((resolveListen) => server.listen(0, '127.0.0.1', resolveListen));
    try {
      const { port } = server.address();
      const url = `http://127.0.0.1:${port}/deepseek-official-v2.profile.json`;
      const loaded = await loadProfile({ source: url, cacheDir: tmp, offline: false });
      assert.equal(loaded.profile.profile_id, 'deepseek-official-v2');
      assert.equal(loaded.fromCache, false);
    } finally {
      await new Promise((resolveClose) => server.close(resolveClose));
      await rm(tmp, { recursive: true, force: true });
    }
  });
});
