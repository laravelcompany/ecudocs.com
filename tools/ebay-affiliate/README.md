# eBay affiliate generator (ecudocs /deals)

Offline batch job. Queries the eBay Browse API (EBAY_GB), uses the affiliate URL returned by the API
(`itemAffiliateWebUrl`, tracked with your EPN campaign id and a per-category sub-id), dedupes in SQLite,
writes `output/ebay_affiliate_products_*.csv` and the site feed `src/data/deals/products.json`.

Products with no affiliate URL are dropped. A plain eBay URL is never used instead.
If a run fails, the existing feed is untouched.

    export EBAY_CLIENT_ID=... EBAY_CLIENT_SECRET=... EPN_CAMPAIGN_ID=...
    python3 tools/ebay-affiliate/generate.py            # edit keywords.json for categories
    python3 tools/ebay-affiliate/generate.py --dry-run  # config check
    python3 -m unittest discover tools/ebay-affiliate/tests

Schedule: `.github/workflows/deals-refresh.yml` (every four hours at minute 17 UTC, edit the cron line to change it; also runnable by hand via workflow_dispatch).
Repo secrets needed: EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, EPN_CAMPAIGN_ID.
The refresh commits the new feed to main, then explicitly dispatches deploy.yml.
GitHub token-authored pushes do not trigger another push workflow.
Prices are shown as "at time of export". Rebuilt daily, so they are at most ~1 day old.

## Article recommendations (`/blog/` and `/how-to/`)

The same production eBay Browse app and EPN campaign can be used to recommend
physical products at the end of supported articles. The generator reads titles,
headings and body text, chooses one corroborated editorial topic, and searches
only product types appropriate to that topic. There is no inference service, new
account, or per-reader marketplace request. No query contains article text.
Unknown topics and unsuccessful matches get no recommendation section; 3–5 is
a target, not a quota. Extend `article_topics.py` with a narrow article cue,
required listing title terms, exclusions, and factual editorial copy to support
more topics. Generic accessories and fitment guesses should stay out.

```sh
# Dry plan for a real article: no eBay access or file writes.
python3 tools/ebay-affiliate/article_recommendations.py --plan \
  --article blog/9998-gases-from-car-batteries

# Refresh just this article, or repeat --article to process a batch.
# Existing credentials come from the normal secret source; never paste them.
python3 tools/ebay-affiliate/article_recommendations.py \
  --article blog/9998-gases-from-car-batteries --force

# Refresh both collections; shares inventory searches across articles.
python3 tools/ebay-affiliate/article_recommendations.py

# Optional output path for an isolated verification run without changing the site feed.
python3 tools/ebay-affiliate/article_recommendations.py --feed /tmp/ecudocs-article-preview.json \
  --article blog/9998-gases-from-car-batteries --force

python3 -m unittest discover tools/ebay-affiliate/tests
npm run test:deals
```

The refresh uses `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET` and `EPN_CAMPAIGN_ID`;
only eBay UK and production listings are eligible. Browse search supplies
candidates; a `getItem` lookup confirms saleability and checks that the listing
and EPN URLs point to the same item, campaign and article-program reference.
The display uses the API title and optional image and GBP price, editorial
relevance guidance, and `rel="sponsored nofollow"`. There is no promise of
endorsement, compatibility, or a current price at click time.

`src/data/article-affiliate.json` is a generated catalogue, indexed by collection
and article slug with shared product groups. It stores only the listing fields
needed for display and freshness, not API credentials. A query cache is reused
for 20 hours; a daily main-branch `deals-refresh` run updates both feeds. A
successful empty search drops expired/unavailable results. If Browse fails,
refresh leaves the previous feed intact; the layout and the site Worker suppress
expired offers after 28 hours or the listing's earlier end. The site's normal
HTTP cache policy still applies to copies fetched before expiry. A failed article
inventory refresh does not block a successful Deals refresh.

The article templates keep their bodies and metadata intact and append a shared
static HTML component. Blog KV extraction and the how-to static assets follow the
existing deployment paths. To disable only article recommendations in a release,
restore the empty catalogue and skip the article refresh step; no article need
be edited and `/deals/` can keep running. No credentials are needed for tests or
rendering an empty catalogue.
