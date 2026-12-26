const MAX_AGE_MS = 28 * 60 * 60 * 1000;
const DATE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/;
const LISTING_ID = /^\d{9,15}$/;
const GBP = new Intl.NumberFormat('en-GB', { style: 'currency', currency: 'GBP' });
export const SECTION = 'section[data-article-affiliate]';

function asTime(value) {
  return typeof value === 'string' && DATE.test(value) ? Date.parse(value) : NaN;
}

function url(value) {
  if (typeof value !== 'string' || value.length > 2048 || /[\s\\\x00-\x1f\x7f]/.test(value)) return null;
  try {
    const parsed = new URL(value);
    if (parsed.protocol === 'https:' && !parsed.username && !parsed.password && !parsed.port && !parsed.hash) return parsed;
  } catch { /* An unusable listing or optional image is skipped. */ }
  return null;
}

function listingUrl(value, id, campaign) {
  const link = url(value);
  return LISTING_ID.test(id) && link && ['www.ebay.co.uk', 'ebay.co.uk'].includes(link.hostname)
    && new RegExp(`^/itm/(?:[^/]+/)?${id}/?$`).test(link.pathname)
    && link.searchParams.getAll('campid').join(',') === campaign
    && link.searchParams.getAll('customid').join(',') === 'ecudocs-article-products';
}

function words(title) {
  return new Set(title.normalize('NFKC').toLowerCase().match(/[a-z0-9]+/g) ?? []);
}

function nearDuplicate(a, b) {
  if (a.catalogueId && a.catalogueId === b.catalogueId) return true;
  const common = [...a.words].filter((w) => b.words.has(w)).length;
  const union = a.words.size + b.words.size - common;
  return union > 0 && common / union >= 0.8;
}

export function recommendations(feed, key, now = Date.now()) {
  if (feed?.version !== 1 || !/^\d{10}$/.test(feed.campaign ?? '')) return null;
  const slots = feed.articles?.[key];
  if (!Array.isArray(slots)) return null;
  const cards = [];
  const used = new Set();
  let expires = Infinity;
  let verified = Infinity;
  for (const slot of new Set(slots)) {
    const group = Object.hasOwn(feed.groups ?? {}, slot) ? feed.groups[slot] : null;
    const checked = asTime(group?.checked_at);
    if (!(checked <= now && checked + MAX_AGE_MS > now) || !Array.isArray(group.ids)
        || typeof group.reason !== 'string' || typeof group.benefit !== 'string') continue;
    for (const id of group.ids) {
      const product = Object.hasOwn(feed.products ?? {}, id) ? feed.products[id] : null;
      if (used.has(id) || !product || typeof product.title !== 'string' || !product.title.trim()
          || !listingUrl(product.url, id, feed.campaign)) continue;
      const ends = product.ends_at ? asTime(product.ends_at) : Infinity;
      if (!(ends > now)) continue;
      const card = { id, title: product.title, url: product.url, words: words(product.title),
        catalogueId: product.catalogue_id, reason: group.reason, benefit: group.benefit };
      if (cards.some((prior) => nearDuplicate(prior, card))) continue;
      const image = url(product.image);
      if (image && (image.hostname.endsWith('.ebayimg.com') || image.hostname === 'ebayimg.com')) card.image = product.image;
      if (typeof product.gbp === 'string' && /^\d{1,6}\.\d{2}$/.test(product.gbp)) card.price = GBP.format(Number(product.gbp));
      cards.push(card);
      used.add(id);
      expires = Math.min(expires, checked + MAX_AGE_MS, ends);
      verified = Math.min(verified, checked);
      break;
    }
    if (cards.length >= 5) break;
  }
  return cards.length ? { cards, expiresAt: new Date(expires).toISOString().replace('.000Z', 'Z'),
    verifiedDate: new Date(verified).toISOString().slice(0, 10) } : null;
}

// Do not issue any additional KV or marketplace calls. The HTML may outlast a
// missed refresh or a republish, so apply the listing cutoff when serving it.
export function filterExpiredRecommendations(response, now = Date.now()) {
  if (!response.ok || !response.body || !response.headers.get('content-type')?.startsWith('text/html')) return response;
  return new HTMLRewriter().on(SECTION, { element(section) {
    if (!(asTime(section.getAttribute('data-expires-at')) > now)) section.remove();
  } }).transform(response);
}
