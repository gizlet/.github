import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

const SCRIPT = new URL('../../actions/version/version.sh', import.meta.url).pathname;

const MANIFEST = [
  'id = "io.gizlet.example"',
  'name = "Example"',
  'version = "0.2.1"   # bumped after each stable release',
  'runtime = 1',
  '',
  '[[packages]]',
  'target = "aarch64-unknown-linux-gnu"',
  'version = "not this one"',
  '',
].join('\n');

const run = (manifest, env = {}) => {
  const dir = mkdtempSync(join(tmpdir(), 'gizlet-version-'));
  const output = join(dir, 'output');
  writeFileSync(output, '');
  if (manifest !== undefined) writeFileSync(join(dir, 'gizlet.toml'), manifest);
  const result = spawnSync('bash', [SCRIPT], {
    cwd: dir,
    encoding: 'utf8',
    env: {
      PATH: process.env.PATH,
      RUNNER_TEMP: dir,
      GITHUB_OUTPUT: output,
      GITHUB_REF_TYPE: 'branch',
      GITHUB_REF_NAME: 'main',
      GITHUB_RUN_NUMBER: '52',
      ...env,
    },
  });
  const outputs = Object.fromEntries(
    readFileSync(output, 'utf8').split('\n').filter(Boolean).map((line) => line.split(/=(.*)/s).slice(0, 2)),
  );
  const toml = manifest === undefined ? undefined : readFileSync(join(dir, 'gizlet.toml'), 'utf8');
  return { status: result.status, stdout: result.stdout, outputs, toml };
};

test('builds on main are development versions written into gizlet.toml', () => {
  const result = run(MANIFEST);
  assert.equal(result.status, 0, result.stdout);
  assert.deepEqual(result.outputs, { version: '0.2.1-dev.52', tag: 'v0.2.1-dev.52', channel: 'dev' });
  assert.equal(result.toml, MANIFEST.replace('"0.2.1"', '"0.2.1-dev.52"'));
});

test('pull requests and other branches build development versions too', () => {
  const result = run(MANIFEST, { GITHUB_REF_NAME: '7/merge', GITHUB_RUN_NUMBER: '3' });
  assert.equal(result.status, 0, result.stdout);
  assert.equal(result.outputs.version, '0.2.1-dev.3');
});

test('a v<version> tag is the stable release and leaves gizlet.toml alone', () => {
  const result = run(MANIFEST, { GITHUB_REF_TYPE: 'tag', GITHUB_REF_NAME: 'v0.2.1' });
  assert.equal(result.status, 0, result.stdout);
  assert.deepEqual(result.outputs, { version: '0.2.1', tag: 'v0.2.1', channel: 'stable' });
  assert.equal(result.toml, MANIFEST);
});

test('an existing development tag keeps its own version', () => {
  const result = run(MANIFEST, { GITHUB_REF_TYPE: 'tag', GITHUB_REF_NAME: 'v0.2.1-dev.40' });
  assert.equal(result.status, 0, result.stdout);
  assert.deepEqual(result.outputs, { version: '0.2.1-dev.40', tag: 'v0.2.1-dev.40', channel: 'dev' });
  assert.match(result.toml, /^version = "0\.2\.1-dev\.40"   # bumped/m);
});

test('a tag that does not match the version fails', () => {
  for (const tag of ['v0.2.0', 'v0.2.1-rc.1', 'v0.2.1-dev.', 'v0.2.1-dev.4x', 'v0.2.10', 'v0x2x1']) {
    const result = run(MANIFEST, { GITHUB_REF_TYPE: 'tag', GITHUB_REF_NAME: tag });
    assert.equal(result.status, 1, tag);
    assert.match(result.stdout, /::error file=gizlet\.toml::Tag .* does not match version 0\.2\.1/);
    assert.deepEqual(result.outputs, {});
    assert.equal(result.toml, MANIFEST);
  }
});

test('versions with a suffix or an unusual format fail', () => {
  for (const version of ['0.2.1-dev.4', '0.2.1+build', '1.0.0-rc.1', 'v0.2.1', '', '0.2 1', '0.2.1"x']) {
    const manifest = MANIFEST.replace('0.2.1', version);
    const result = run(manifest);
    assert.equal(result.status, 1, version);
    assert.match(result.stdout, /::error file=gizlet\.toml::/);
    assert.deepEqual(result.outputs, {});
  }
});

test('keeps CRLF line endings, single quotes, and a file without a final newline', () => {
  const crlf = MANIFEST.replaceAll('\n', '\r\n');
  assert.equal(run(crlf).toml, crlf.replace('"0.2.1"', '"0.2.1-dev.52"'));

  const literal = "version='1.20.4.5'\nid = 'io.gizlet.port'";
  assert.equal(run(literal).toml, "version='1.20.4.5-dev.52'\nid = 'io.gizlet.port'");

  const last = 'id = "io.gizlet.example"\n  version = "0.1.0"';
  assert.equal(run(last).toml, 'id = "io.gizlet.example"\n  version = "0.1.0-dev.52"');
});

test('reads only the top-level version', () => {
  const nested = 'id = "io.gizlet.example"\n\n[[packages]]\nversion = "0.2.1"\n';
  const result = run(nested);
  assert.equal(result.status, 1);
  assert.match(result.stdout, /has no top-level version/);
  assert.equal(run(undefined).status, 1);
});
