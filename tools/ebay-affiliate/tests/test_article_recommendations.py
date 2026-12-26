import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import article_recommendations as rec
from article_topics import SLOTS, analyze

NOW = datetime(2026, 12, 26, 14, 0, tzinfo=timezone.utc)
CAMPAIGN = '1234567890'  # synthetic test account, never written to a production feed
BATTERY = 'blog/9998-gases-from-car-batteries'
TYRES = 'blog/12036-what-is-a-normal-tire-pressure-loss-over-time'
BRAKES = 'blog/13549-brake-bleed-sequence-for-chevrolet-suburban-2015'
OIL = 'blog/13513-change-engine-oil-before-or-after-engine-tune-up'
VIN = 'blog/10720-my-hyundai-vin-code-is-not-valid'
OBD_FAULT = 'blog/11445-obd2-scanner-can-not-detect-ecu-2002-mitsubishi-la'


def candidate(number, title, image=None):
    base = f'https://www.ebay.co.uk/itm/{number}'
    item = {'itemId': f'v1|{number}|0', 'title': title, 'itemWebUrl': base,
            'itemAffiliateWebUrl': f'{base}?campid={CAMPAIGN}&customid={rec.REFERENCE}',
            'estimatedAvailabilities': [{'estimatedAvailabilityStatus': 'IN_STOCK'}],
            'buyingOptions': ['FIXED_PRICE'], 'conditionId': '1000', 'price': {'currency': 'GBP', 'value': '9.5'}}
    if image:
        item['image'] = {'imageUrl': image}
    return item


class FakeBrowse:
    campaign = CAMPAIGN

    def __init__(self, results):
        self.results = results
        self.searches = []
        self.reads = []

    def search(self, keyword):
        self.searches.append(keyword)
        return self.results.get(keyword, [])

    def detail(self, item_id):
        self.reads.append(item_id)
        return next(item for items in self.results.values() for item in items if item['itemId'] == item_id)


class ArticleRecommendationsTest(unittest.TestCase):
    def test_real_articles_and_negative_examples(self):
        articles = rec.read_articles(rec.REPO, [BATTERY, TYRES, BRAKES, OIL, VIN, OBD_FAULT])
        self.assertEqual(analyze(articles[BATTERY]), ('hydrogen-detector', 'splash-goggles', 'battery-hydrometer', 'terminal-brush', 'battery-vent'))
        self.assertEqual(analyze(articles[TYRES]), ('tyre-gauge', 'tyre-inflator', 'tyre-leak-fluid'))
        self.assertEqual(analyze(articles[BRAKES]), ('bleeder-kit', 'bleed-bottle'))
        self.assertEqual(analyze(articles[OIL]), ('oil-drain-pan', 'oil-filter-wrench', 'oil-funnel'))
        self.assertEqual(analyze(articles[VIN]), ())
        self.assertEqual(analyze(articles[OBD_FAULT]), ())

    def test_heading_requires_body_support_and_both_collections_share_rules(self):
        title = 'Checking your vehicle'
        self.assertEqual(analyze({'title': title, 'content': '<h2>Tyre pressure</h2> 32 PSI.'}), ('tyre-gauge', 'tyre-inflator'))
        self.assertEqual(analyze({'title': title, 'content': 'The sticker says 32 PSI before travel.'}), ())
        self.assertEqual(analyze({'title': 'Was that hydrogen gas?', 'content': 'Gas appears in a chemistry class.'}), ())

    def test_obd_uses_primary_intent_not_late_mentions(self):
        expected = {
            'how-to/1013-mpps-v13-can-i-readreset-dtc-topic_id5725': ('obd-reader',),
            'how-to/1148-ebay-conman-beware-topic_id6616': (),
            'how-to/1039-whats-the-best-tool-to-remap-edc16-bmw535d-topic_i': (),
            'how-to/1163-need-help-with-dtc-code-topic_id5521': (),
        }
        for key, article in rec.read_articles(rec.REPO, list(expected)).items():
            with self.subTest(key=key):
                self.assertEqual(analyze(article), expected[key])

    def test_marketplace_filter_checks_item_availability_id_affiliate_link_and_title(self):
        slot = SLOTS['hydrogen-detector']
        item = candidate(123456789011, 'Hydrogen H2 Gas Leak Detector', 'https://i.ebayimg.com/example.jpg')
        output = rec.verify(item, item, slot, CAMPAIGN, NOW)
        self.assertEqual(output[0], '123456789011')
        self.assertEqual(output[1]['gbp'], '9.50')
        self.assertNotIn('gbp', rec.verify({**item, 'price': {'currency': 'USD', 'value': '9.5'}}, item, slot, CAMPAIGN, NOW)[1])
        tests = [
            {'title': 'Hydrogen Sulfide H2S Detector'}, {'title': 'H2 Hydrogen Generator'},
            {'title': 'Hydrogen H2 Gas Leak Detector mixture 5% H2'}, {'conditionId': '3000'},
            {'title': 'Hydrogen H2 Gas Leak Detector for Parts'},
            {'title': 'Generic OBD2 reader'}, {'itemId': 'v1|123456789012|0'},
            {'estimatedAvailabilities': []}, {'estimatedAvailabilities': [{'estimatedAvailabilityStatus': 'OUT_OF_STOCK'}]},
            {'itemEndDate': '2026-12-25T14:00:00Z'}, {'itemEndDate': 'invalid'}, {'buyingOptions': ['AUCTION']},
            {'itemWebUrl': 'https://www.ebay.co.uk.evil.test/itm/123456789011'},
            {'itemAffiliateWebUrl': item['itemAffiliateWebUrl'].replace(CAMPAIGN, '0000000000')},
            {'itemAffiliateWebUrl': item['itemAffiliateWebUrl'].replace('123456789011', '123456789012')},
            {'itemAffiliateWebUrl': item['itemAffiliateWebUrl'] + '&campid='},
            {'itemAffiliateWebUrl': 'javascript:alert(1)'},
        ]
        for edits in tests:
            with self.subTest(edits=edits):
                self.assertIsNone(rec.verify({**item, **edits}, item, slot, CAMPAIGN, NOW))
        self.assertIsNone(rec.verify({**item, 'itemAffiliateWebUrl': None}, {**item, 'itemAffiliateWebUrl': None}, slot, CAMPAIGN, NOW))
        self.assertNotIn('image', rec.verify({**item, 'image': {'imageUrl': 'https://ev.il/pixel'}}, item, slot, CAMPAIGN, NOW)[1])

    def test_shared_cache_refresh_bounds_inventory_and_dedupes_duplicate_variations(self):
        source = {'title': 'Tyre pressure', 'content': 'Use a gauge to check 30 PSI when cold.'}
        articles = {'blog/1-sample': source, 'how-to/1-sample-topic_id': source}
        first = candidate(123456789011, 'Car Tyre Pressure Gauge'); other = candidate(123456789012, 'Digital Car Tyre Pressure Gauge')
        second = {**first, 'itemId': 'v1|123456789011|12345'}
        browse = FakeBrowse({SLOTS['tyre-gauge'].query: [first, second, other]})
        fresh = rec.build_feed(articles, {}, lambda: browse, CAMPAIGN, NOW)
        self.assertEqual(set(browse.searches), {SLOTS['tyre-gauge'].query, SLOTS['tyre-inflator'].query})
        self.assertEqual(len(browse.reads), 2)
        self.assertEqual(fresh['groups']['tyre-gauge']['ids'], ['123456789011', '123456789012'])
        no_network = lambda: self.fail('A fresh cache must not create a client')
        self.assertEqual(rec.build_feed(articles, fresh, no_network, CAMPAIGN, NOW + timedelta(hours=1)), fresh)
        refreshed = rec.build_feed(articles, fresh, lambda: FakeBrowse({}), CAMPAIGN, NOW + timedelta(hours=21))
        self.assertEqual(refreshed['products'], {})
        self.assertEqual(rec.build_feed({}, fresh, no_network, CAMPAIGN, NOW, none_existing=True)['articles'], {})

    def test_no_feed_change_on_browse_failure_and_no_credentials_needed_for_plan(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'feed.json'; original = '{"version":1,"articles":{}}\n'; path.write_text(original)
            args = ['--feed', str(path), '--article', BATTERY]
            with patch.dict(os.environ, {'EBAY_CLIENT_ID': 'id', 'EBAY_CLIENT_SECRET': 'do-not-echo', 'EPN_CAMPAIGN_ID': CAMPAIGN}), \
                 patch.object(rec, 'Browse', side_effect=RuntimeError('provider body with credential do-not-echo')), \
                 contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(rec.main(args), 1)
                self.assertNotIn('do-not-echo', err.getvalue())
                self.assertEqual(path.read_text(), original)
            with patch.object(rec, 'Browse', side_effect=AssertionError('must not contact API')), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(rec.main(args + ['--plan']), 0)
                self.assertEqual(len(json.loads(out.getvalue())['articles'][BATTERY]), 5)


if __name__ == '__main__':
    unittest.main()
