#!/usr/bin/env python3
"""Refresh ECUdocs article recommendations using its existing eBay UK EPN app."""
import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request

from article_topics import SLOTS, analyze, matches, normalize
from generate import HOSTS, REPO, get_token, http_json, search

COLLECTIONS = {'blog': 'questions/json', 'how-to': 'ecuforum/ecuedit_forum_backup/json'}
FEED = REPO / 'src/data/article-affiliate.json'
REFERENCE = 'ecudocs-article-products'
CHECK_INTERVAL = timedelta(hours=20)
LISTING_ID = re.compile(r'v1\|([0-9]{9,15})\|[0-9]+\Z')
EXCLUDED_LISTINGS = r'manual only|empty box|for parts|not working|replacement prob(?:e|es)|replacement sensor only|calibration gas'
ARTICLE_KEY = re.compile(r'(blog|how-to)/[a-z0-9_-]+\Z')


def timestamp(now):
    return now.strftime('%Y-%m-%dT%H:%M:%SZ')


def date(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc) if value.endswith('Z') else None
    except (AttributeError, TypeError, ValueError):
        return None


def safe_url(value):
    if not isinstance(value, str) or len(value) > 2048 or re.search(r'[\s\\\x00-\x1f\x7f]', value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme == 'https' and url.hostname == url.netloc.lower() and not url.fragment:
            return url
    except ValueError:
        pass
    return None


def matches_item_url(value, legacy_id):
    url = safe_url(value)
    return bool(url and url.hostname in ('www.ebay.co.uk', 'ebay.co.uk')
                and re.fullmatch(r'/itm/(?:[^/]+/)?' + legacy_id + '/?', url.path))


def image_url(item):
    value = (item.get('image') or {}).get('imageUrl')
    url = safe_url(value)
    return value if url and (url.hostname == 'ebayimg.com' or url.hostname.endswith('.ebayimg.com')) else None


def eligible_title(item, slot):
    title = normalize(item.get('title') or '')
    return (matches(slot.required, title) and not matches(EXCLUDED_LISTINGS, title)
            and not (slot.exclude and matches(slot.exclude, title)))


def verify(item, summary, slot, campaign, now):
    """Only serialize a specific, currently saleable, API-confirmed EPN listing."""
    item_id = item.get('itemId', '')
    identity = LISTING_ID.fullmatch(item_id)
    if not identity or item_id != summary.get('itemId') or not eligible_title(item, slot):
        return None
    legacy_id = identity[1]
    if slot.new_only and str(item.get('conditionId') or summary.get('conditionId')) != '1000':
        return None
    if (item.get('itemEndDate') and ((end := date(item['itemEndDate'])) is None or end <= now)):
        return None
    availability = item.get('estimatedAvailabilities') or []
    if ('FIXED_PRICE' not in (item.get('buyingOptions') or [])
            or not any(entry.get('estimatedAvailabilityStatus') in ('IN_STOCK', 'LIMITED_STOCK')
                       for entry in availability)):
        return None
    # getItem is the authority for existence and current availability. Some
    # responses omit the EPN URL in detail but supply it in that item's search result.
    affiliate = item.get('itemAffiliateWebUrl') or summary.get('itemAffiliateWebUrl')
    if not matches_item_url(item.get('itemWebUrl'), legacy_id) or not matches_item_url(affiliate, legacy_id):
        return None
    params = parse_qs(urlsplit(affiliate).query, keep_blank_values=True)
    if params.get('campid') != [campaign] or params.get('customid') != [REFERENCE]:
        return None
    product = {'title': ' '.join(item['title'].split())[:200], 'url': affiliate,
               'catalogue_id': str(item.get('epid') or '')[:40]}
    if (image := image_url(item)):
        product['image'] = image
    price = item.get('price') or {}
    raw = price.get('value')
    if price.get('currency') == 'GBP' and isinstance(raw, str) and re.fullmatch(r'[0-9]{1,6}(?:\.[0-9]{1,2})?', raw):
        product['gbp'] = str(Decimal(raw).quantize(Decimal('0.01')))
    if item.get('itemEndDate'):
        product['ends_at'] = timestamp(end)
    return legacy_id, product


def seller_rank(summary):
    seller = summary.get('seller') or {}
    try:
        feedback = Decimal(str(seller.get('feedbackPercentage') or 0))
        count = int(seller.get('feedbackScore') or 0)
        strong = feedback.is_finite() and Decimal(97) <= feedback <= 100 and count >= 30
    except (TypeError, ValueError, InvalidOperation):
        strong = False
    # Keep Browse relevance order within each tier. Condition 1000 is eBay New.
    return (str(summary.get('conditionId')) != '1000', not strong)


class Browse:
    def __init__(self, cid, secret, campaign):
        self.host = HOSTS['production']
        self.token = get_token(self.host, cid, secret)
        self.campaign = campaign
        self.details = {}

    def search(self, keyword):
        return search(self.host, self.token, 'EBAY_GB', self.campaign, REFERENCE, keyword, 20)

    def detail(self, item_id):
        if item_id not in self.details:
            req = Request(self.host + '/buy/browse/v1/item/' + quote(item_id, safe=''), headers={
                'Authorization': f'Bearer {self.token}', 'X-EBAY-C-MARKETPLACE-ID': 'EBAY_GB',
                'X-EBAY-C-ENDUSERCTX': f'affiliateCampaignId={self.campaign},affiliateReferenceId={REFERENCE}',
            })
            try:
                # Common closed/missing item errors are candidate-level failures.
                # Other errors should stop the whole run, leaving the last good feed.
                self.details[item_id] = http_json(req)
            except RuntimeError as error:
                if not (isinstance(error.__context__, HTTPError) and error.__context__.code in (404, 410)):
                    raise
                self.details[item_id] = {}
        return self.details[item_id]


def refresh_slot(slot, browse, now):
    summaries = [i for i in browse.search(slot.query)
                 if LISTING_ID.fullmatch(i.get('itemId') or '') and eligible_title(i, slot)]
    attempted = set()
    products = {}
    # Max 7 detail reads/slot, shared cache across all slots; keep a backup candidate
    # for de-duplication without rereading the marketplace on an article request.
    for summary in sorted(summaries, key=seller_rank):
        if len(attempted) >= 7 or len(products) >= 2:
            break
        item_id = summary['itemId']
        legacy_id = LISTING_ID.fullmatch(item_id)[1]
        if legacy_id in attempted:
            continue
        attempted.add(legacy_id)
        confirmed = verify(browse.detail(item_id), summary, slot, browse.campaign, now)
        if confirmed:
            products[confirmed[0]] = confirmed[1]
    return {'checked_at': timestamp(now), 'ids': list(products)}, products


def build_feed(articles, old, browse_factory, campaign, now, force=False, none_existing=False):
    campaign_matches = old.get('campaign') == campaign and old.get('version') == 1
    old_groups = old.get('groups', {}) if campaign_matches else {}
    old_products = old.get('products', {}) if campaign_matches else {}
    mapping = {} if none_existing else dict(old.get('articles', {}))
    for key, data in articles.items():
        slot_ids = analyze(data)
        if slot_ids:
            mapping[key] = list(slot_ids)
        else:
            mapping.pop(key, None)
    slots_to_verify = {slot for key in articles for slot in mapping.get(key, ())}
    groups, products = {}, {}
    browse = None
    product_times = {}
    for slot_id in sorted({slot for ids in mapping.values() for slot in ids} & SLOTS.keys()):
        cached = old_groups.get(slot_id, {})
        checked = date(cached.get('checked_at'))
        fresh = checked and timedelta() <= now - checked < CHECK_INTERVAL
        if slot_id in slots_to_verify and (force or not fresh):
            if browse is None:
                browse = browse_factory()
            group, selected = refresh_slot(SLOTS[slot_id], browse, now)
        elif checked:
            selected = {pid: old_products[pid] for pid in cached['ids'] if pid in old_products}
            group = {'checked_at': cached['checked_at'], 'ids': list(selected)}
        else:
            continue
        # Relevance text is editorial, never copied from a seller listing.
        rule = SLOTS[slot_id]
        groups[slot_id] = {**group, 'reason': rule.reason, 'benefit': rule.benefit}
        for pid, product in selected.items():
            if group['checked_at'] >= product_times.get(pid, ''):
                products[pid] = product
                product_times[pid] = group['checked_at']
    return {'version': 1, 'campaign': campaign, 'articles': mapping, 'groups': groups, 'products': products}


def read_articles(repo, keys):
    result = {}
    if keys:
        for key in dict.fromkeys(keys):
            if not ARTICLE_KEY.fullmatch(key):
                raise ValueError('Expected an exact blog/<slug> or how-to/<slug> article key.')
            collection, slug = key.split('/')
            path = repo / COLLECTIONS[collection] / (slug + '.json')
            result[key] = json.loads(path.read_text(encoding='utf-8'))
    else:
        for collection, directory in COLLECTIONS.items():
            member_files = sorted((repo / directory).glob('*.json'))
            if not member_files:
                raise ValueError(f'No source articles found for {collection}; existing feed unchanged.')
            for path in member_files:
                slug = path.stem.lower()
                if ARTICLE_KEY.fullmatch(key := f'{collection}/{slug}'):
                    result[key] = json.loads(path.read_text(encoding='utf-8'))
    return result


def write_atomic(path, result):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(result, ensure_ascii=False, separators=(',', ':'), sort_keys=True) + '\n'
    if path.exists() and path.read_text(encoding='utf-8') == data:
        return
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as temporary:
        tmp = Path(temporary.name)
        try:
            temporary.write(data)
            temporary.flush()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--article', action='append', help='Only this article; repeat for a batch. Default: both collections.')
    parser.add_argument('--force', action='store_true', help='Refresh even if the cached inventory is fresh.')
    parser.add_argument('--plan', action='store_true', help='Show topic matches/search terms, no eBay requests or writes.')
    parser.add_argument('--feed', type=Path, default=FEED)
    args = parser.parse_args(argv)
    try:
        articles = read_articles(REPO, args.article)
        if args.plan:
            plans = {key: [SLOTS[slot].query for slot in slots] for key, entry in articles.items() if (slots := analyze(entry))}
            print(json.dumps({'scanned': len(articles), 'matched': len(plans),
                              'articles': {key: plans.get(key, []) for key in articles} if args.article else None}, indent=2))
            return 0
        cid, secret, campaign = (os.environ.get(key, '') for key in ('EBAY_CLIENT_ID', 'EBAY_CLIENT_SECRET', 'EPN_CAMPAIGN_ID'))
        if not cid or not secret or not re.fullmatch(r'[0-9]{10}', campaign):
            raise ValueError('Existing EBAY_CLIENT_ID, EBAY_CLIENT_SECRET and EPN_CAMPAIGN_ID are required.')
        old = json.loads(args.feed.read_text(encoding='utf-8')) if args.feed.exists() else {}
        feed = build_feed(articles, old, lambda: Browse(cid, secret, campaign), campaign,
                          datetime.now(timezone.utc), force=args.force, none_existing=not args.article)
        write_atomic(args.feed, feed)
        print(f"Article recommendations: {len(articles)} scanned, {len(feed['articles'])} mapped, "
              f"{len(feed['products'])} verified listings across {len(feed['groups'])} product types.")
        return 0
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
        # Provider response bodies or credential values are never logged.
        print(f'Article refresh failed ({type(error).__name__}); previous feed unchanged.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
