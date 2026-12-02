// Run after a build: `npm run build && npm run test:howto`.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { join } from 'node:path';
import { fixText, cleanTitle } from '../src/lib/howto.js';

const root = new URL('../', import.meta.url).pathname;
const out = join(root, 'dist', 'how-to');

test('fixText repairs mojibake and leaves clean text alone', () => {
  assert.equal(fixText('a \u00e2\u0080\u0094 b'), 'a \u2014 b');
  assert.equal(fixText('plain text, caf\u00e9 ok'), 'plain text, caf\u00e9 ok');
});

test('cleanTitle strips the topic marker', () => {
  assert.equal(cleanTitle('Hello world [topic_id:6947]'), 'Hello world');
});

test('how-to index page 1 and pagination exist', () => {
  const p = join(out, 'index.html');
  assert.ok(existsSync(p), 'dist/how-to/index.html missing');
  const html = readFileSync(p, 'utf8');
  assert.match(html, /How-to Guides/);
  assert.match(html, /href="\/how-to\/\d+-/, 'index links no guide pages');
  assert.doesNotMatch(html, />[^<]*\[topic_id:\d+\]/, 'topic marker leaked into visible index text');
  assert.ok(existsSync(join(out, '2', 'index.html')), 'page 2 missing');
});

test('guide pages were generated and are readable', () => {
  const dirs = readdirSync(out).filter((n) => /^\d+-/.test(n));
  assert.ok(dirs.length > 4000, `expected >4000 guides, got ${dirs.length}`);
  const html = readFileSync(join(out, dirs[0], 'index.html'), 'utf8');
  assert.match(html, /<article/);
  assert.doesNotMatch(html, /\u00e2\u0080/, 'mojibake left in guide');
});

test('nav and footer link to how-to on the homepage', () => {
  const home = readFileSync(join(root, 'dist', 'index.html'), 'utf8');
  assert.ok((home.match(/href="\/how-to\/?"/g) ?? []).length >= 2);
});
