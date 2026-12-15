#!/usr/bin/env node
// Dependency-free validator: checks an index.json against schema.json.
// Supports the keywords schema.json uses: type, required, properties, items,
// minItems, minLength, pattern, enum, minimum, uniqueItems, format (uri,
// date-time), dependentRequired and local $ref. Unknown members are allowed,
// as they are for the media server (it ignores what it does not know).
// format "uri" is checked as an absolute http(s) URL, which is stricter than
// JSON Schema's generic uri: other schemes (ftp:, file:) are refused on purpose.
//
// Usage: node tools/validate-index.mjs [index.json] [schema.json]
import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));

const typeOf = (v) =>
  v === null ? 'null' : Array.isArray(v) ? 'array' : Number.isInteger(v) ? 'integer' : typeof v;

const typeMatches = (want, v) =>
  want === 'number' ? typeof v === 'number' : typeOf(v) === want;

const isUri = (v) => {
  try {
    const u = new URL(v);
    return u.protocol === 'http:' || u.protocol === 'https:';
  } catch {
    return false;
  }
};

const isDateTime = (v) =>
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$/.test(v) &&
  !Number.isNaN(Date.parse(v));

export function validate(doc, schema) {
  const errors = [];

  const resolveRef = (ref) => {
    if (!ref.startsWith('#/')) throw new Error(`Unsupported $ref ${ref}`);
    return ref
      .slice(2)
      .split('/')
      .reduce((node, key) => node[key], schema);
  };

  const walk = (node, value, path) => {
    if (node.$ref) node = resolveRef(node.$ref);
    const fail = (msg) => errors.push(`${path || '$'}: ${msg}`);

    if (node.type && !typeMatches(node.type, value)) {
      fail(`expected ${node.type}, got ${typeOf(value)}`);
      return;
    }
    if (node.enum && !node.enum.includes(value)) fail(`must be one of ${node.enum.join(', ')}`);

    if (typeof value === 'string') {
      if (node.minLength !== undefined && value.length < node.minLength) fail('is empty');
      if (node.pattern && !new RegExp(node.pattern).test(value)) fail(`does not match ${node.pattern}`);
      if (node.format === 'uri' && !isUri(value)) fail('is not an http(s) uri');
      if (node.format === 'date-time' && !isDateTime(value)) fail('is not a date-time');
    }
    if (typeof value === 'number' && node.minimum !== undefined && value < node.minimum) {
      fail(`is below ${node.minimum}`);
    }
    if (Array.isArray(value)) {
      if (node.minItems !== undefined && value.length < node.minItems) {
        fail(`needs at least ${node.minItems} item(s)`);
      }
      if (node.uniqueItems && new Set(value.map((v) => JSON.stringify(v))).size !== value.length) {
        fail('has duplicate items');
      }
      if (node.items) value.forEach((item, i) => walk(node.items, item, `${path}[${i}]`));
    }
    if (typeOf(value) === 'object') {
      for (const key of node.required ?? []) {
        if (!(key in value)) fail(`missing required "${key}"`);
      }
      for (const [key, sub] of Object.entries(node.properties ?? {})) {
        if (key in value) walk(sub, value[key], path ? `${path}.${key}` : key);
      }
      for (const [key, needs] of Object.entries(node.dependentRequired ?? {})) {
        if (key in value) {
          for (const n of needs) if (!(n in value)) fail(`"${key}" needs "${n}"`);
        }
      }
    }
  };

  walk(schema, doc, '');
  return errors;
}

export function validateFiles(indexPath, schemaPath) {
  const doc = JSON.parse(readFileSync(indexPath, 'utf8'));
  const schema = JSON.parse(readFileSync(schemaPath, 'utf8'));
  return validate(doc, schema);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const indexPath = resolve(process.argv[2] ?? resolve(here, '..', 'index.json'));
  const schemaPath = resolve(process.argv[3] ?? resolve(here, '..', 'schema.json'));
  const errors = validateFiles(indexPath, schemaPath);
  if (errors.length) {
    console.error(`${indexPath}: ${errors.length} problem(s)`);
    for (const e of errors) console.error(`  ${e}`);
    process.exit(1);
  }
  console.log(`${indexPath}: valid`);
}
