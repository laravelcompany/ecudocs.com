import { test } from 'node:test';
import assert from 'node:assert/strict';
import { filterExpiredRecommendations, recommendations, SECTION } from '../src/lib/article-affiliate.js';

const now = Date.parse('2026-12-26T14:00:00Z');
const campaign = '1234567890';
const date = '2026-12-26T13:00:00Z';
const key = 'blog/9998-gases-from-car-batteries';
const pid = (i) => String(123456789000 + i);
const item = (i, title) => ({ title, url: `https://www.ebay.co.uk/itm/${pid(i)}?campid=${campaign}&customid=ecudocs-article-products` });
const role = (...ids) => ({ checked_at: date, ids: ids.map(pid), reason: 'Relevant because…', benefit: 'A useful check.' });
function fixture() {
  return { version: 1, campaign, articles: { [key]: ['detector', 'goggles', 'brush', 'brush', 'backup', 'hydrometer', 'hose', 'other'] },
    groups: { detector: role(1), goggles: role(2), brush: role(3), backup: role(3, 4, 5), hydrometer: role(6), hose: role(7), other: role(8) },
    products: { [pid(1)]: item(1, 'Hydrogen Gas Leak Detector'), [pid(2)]: item(2, 'Splash Goggles'),
      [pid(3)]: { ...item(3, 'Battery Terminal Cleaning Brush Red Handle'), catalogue_id: '22' },
      [pid(4)]: { ...item(4, 'Replacement Terminal Brush Black Handle'), catalogue_id: '22' },
      [pid(5)]: item(5, 'Battery Terminal Cleaning Brush Red Handle Kit'),
      [pid(6)]: { ...item(6, 'Lead Acid Battery Hydrometer'), gbp: '9.50' },
      [pid(7)]: item(7, 'Battery Vent Hose'), [pid(8)]: item(8, 'Other Item') } };
}

test('uses 5 different product types, skips same item, catalogue and near-title duplicates', () => {
  const result = recommendations(fixture(), key, now);
  assert.deepEqual(result.cards.map((card) => card.id), [1, 2, 3, 6, 7].map(pid));
  assert.equal(result.cards[3].price, '£9.50');
  assert.equal(result.verifiedDate, '2026-12-26');
  assert.equal(result.expiresAt, '2026-12-27T17:00:00Z');
});

test('unmatched, stale, ended and future-dated inventory cannot render', () => {
  const feed = fixture();
  assert.equal(recommendations(feed, 'blog/not-mapped', now), null);
  assert.equal(recommendations(feed, key, now + 28 * 3600_000), null);
  assert.equal(recommendations(feed, key, now - 2 * 3600_000), null);
  feed.products[pid(1)].ends_at = '2026-12-26T14:00:00Z';
  assert.ok(!recommendations(feed, key, now).cards.some((card) => card.id === pid(1)));
});

test('URLs are exact eBay listing/account URLs and media/prices are optional', () => {
  const feed = fixture();
  feed.products[pid(1)].url = 'https://www.ebay.co.uk@evil.test/itm/123456789001';
  feed.products[pid(2)].url += '&campid=';
  feed.products[pid(3)].url = 'javascript:alert(1)';
  feed.products[pid(6)].image = 'https://evil.test/pixel.png';
  feed.products[pid(6)].gbp = '<script>';
  const cards = recommendations(feed, key, now).cards;
  for (const i of [1, 2, 3]) assert.ok(!cards.some((card) => card.id === pid(i)));
  const hydrometer = cards.find((card) => card.id === pid(6));
  assert.equal(hydrometer.image, undefined);
  assert.equal(hydrometer.price, undefined);
});

test('Worker removes only an expired affiliate section, and does not rewrite non-HTML', () => {
  let removed = 0;
  let expiry = '2026-12-26T15:00:00Z';
  globalThis.HTMLRewriter = class {
    on(selector, { element }) {
      assert.equal(selector, SECTION);
      element({ getAttribute: (attr) => { assert.equal(attr, 'data-expires-at'); return expiry; }, remove: () => { removed++; } });
      return this;
    }
    transform(response) { return response; }
  };
  try {
    const html = new Response('<article><p>Existing text</p></article>', { headers: { 'content-type': 'text/html; charset=utf-8' } });
    const plain = new Response('error', { status: 404 });
    assert.equal(filterExpiredRecommendations(html, now), html);
    assert.equal(removed, 0);
    expiry = '2026-12-26T14:00:00Z';
    assert.equal(filterExpiredRecommendations(html, now), html);
    assert.equal(removed, 1);
    assert.equal(filterExpiredRecommendations(plain, now), plain);
    assert.equal(removed, 1);
  } finally { delete globalThis.HTMLRewriter; }
});
