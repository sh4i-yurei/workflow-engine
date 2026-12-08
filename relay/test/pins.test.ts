import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { isExactVersion, unpinned } from '../src/pins.ts';

test('isExactVersion accepts three dot-separated runs of digits', () => {
  assert.equal(isExactVersion('10.1.1'), true);
  assert.equal(isExactVersion('6.0.3'), true);
  assert.equal(isExactVersion('22.20.17'), true);
});

test('isExactVersion refuses every other spec', () => {
  const specs = [
    '^10.1.1',
    '~6.0.3',
    '>=22.20.7',
    'latest',
    '6.0',
    'v6.0.3',
    '6.0.3-rc.1',
    '6.0.3 ',
    '',
  ];
  for (const spec of specs) {
    assert.equal(isExactVersion(spec), false, spec);
  }
});

test('unpinned lists runtime entries first, then development ones, in key order', () => {
  const manifest = {
    dependencies: { pg: '^8.11.3', ajv: '8.20.0', typebox: 'latest' },
    devDependencies: { typescript: '6.0.3', '@types/node': '~22.20.7' },
  };
  assert.deepEqual(unpinned(manifest), [
    'pg@^8.11.3',
    'typebox@latest',
    '@types/node@~22.20.7',
  ]);
});

test('unpinned treats a missing list as empty', () => {
  assert.deepEqual(unpinned({}), []);
  assert.deepEqual(unpinned({ devDependencies: { typescript: '^6.0.3' } }), [
    'typescript@^6.0.3',
  ]);
  assert.deepEqual(unpinned({ dependencies: { pg: '^8.11.3' } }), ['pg@^8.11.3']);
});

test("the repository's own package.json pins every package", () => {
  const manifest = JSON.parse(
    readFileSync(new URL('../../package.json', import.meta.url), 'utf8'),
  );
  assert.deepEqual(unpinned(manifest), []);
});
