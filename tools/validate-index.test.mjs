import { test } from 'node:test';
import assert from 'node:assert/strict';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { validateFiles } from './validate-index.mjs';

const here = dirname(fileURLToPath(import.meta.url));
const schema = resolve(here, '..', 'schema.json');

test('good fixture validates, including an entry with no marketplace fields', () => {
  assert.deepEqual(validateFiles(resolve(here, 'fixtures/good-index.json'), schema), []);
});

test('bad fixture reports every broken field', () => {
  const errors = validateFiles(resolve(here, 'fixtures/bad-index.json'), schema).join('\n');
  for (const needle of [
    'plugins[0].id',
    'plugins[0].price.amount',
    'plugins[0].price.currency',
    'plugins[0].homepage',
    'plugins[0].screenshots[1]',
    'plugins[0].categories: has duplicate items',
    'plugins[0].tier: must be one of free, paid',
    'plugins[0].supportUrl: is not an http(s) uri',
    'plugins[0].versions[0].version',
    'plugins[0].versions[0].minServerVersion',
    '"signature" needs "kid"',
  ]) {
    assert.ok(errors.includes(needle), `expected an error containing: ${needle}\n${errors}`);
  }
});

test('the real index.json validates', () => {
  assert.deepEqual(validateFiles(resolve(here, '..', 'index.json'), schema), []);
});
