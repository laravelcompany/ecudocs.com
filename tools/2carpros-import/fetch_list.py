#!/usr/bin/env python3
"""Build the article URL list from the 2CarPros sitemap. Stdlib only."""
import gzip, re, sys, urllib.request
from common import fetch, save_json, DATA, UA

SITEMAP_INDEX = "https://2carpros.com/sitemap.xml"


def article_urls(xml_text):
    return re.findall(r"<loc>(https://2carpros\.com/articles/[^<]+)</loc>", xml_text)


def fetch_gz(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return gzip.decompress(r.read()).decode("utf-8", errors="ignore")


def main():
    index = fetch(SITEMAP_INDEX)
    maps = re.findall(r"<loc>(https://2carpros\.com/[^<]+\.xml\.gz)</loc>", index)
    urls = []
    for m in maps:
        found = article_urls(fetch_gz(m))
        if found:
            print(f"{m}: {len(found)} article urls")
            urls.extend(found)
    urls = sorted(set(urls))
    save_json(DATA / "articles-list.json", {"count": len(urls), "urls": urls})
    print(f"total: {len(urls)} article urls")
    return 0


if __name__ == "__main__":
    sys.exit(main())
