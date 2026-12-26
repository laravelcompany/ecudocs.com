#!/usr/bin/env python3
"""Fetch 2CarPros articles politely and extract title + guide text.

Resumable: raw JSON lands in data/raw/<slug>.json; reruns skip completed slugs.
Stdlib only.

Usage: python3 fetch_articles.py [--limit N] [--only slug,slug]
"""
import argparse, sys, time
from pathlib import Path
from common import fetch, extract, slug_from_url, load_json, save_json, DATA, DELAY


def fetch_one(url):
    html = fetch(url)
    title, body = extract(html)
    return {"url": url, "slug": slug_from_url(url), "title": title, "body": body,
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "word_count": len(body.split())}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="max articles to fetch this run (0 = all)")
    ap.add_argument("--only", default="", help="comma-separated slugs to fetch")
    a = ap.parse_args(argv)

    listing = load_json(DATA / "articles-list.json", None)
    if not listing:
        print("ERROR: run fetch_list.py first", file=sys.stderr)
        return 2
    urls = listing["urls"]
    if a.only:
        wanted = set(a.only.split(","))
        urls = [u for u in urls if slug_from_url(u) in wanted]

    raw_dir = DATA / "raw"
    done = {p.stem for p in raw_dir.glob("*.json")} if raw_dir.exists() else set()
    todo = [u for u in urls if slug_from_url(u) not in done]
    if a.limit:
        todo = todo[: a.limit]
    print(f"{len(done)} already fetched, {len(todo)} to fetch")

    ok, failed = 0, []
    for i, url in enumerate(todo):
        slug = slug_from_url(url)
        try:
            rec = fetch_one(url)
            save_json(raw_dir / f"{slug}.json", rec)
            ok += 1
            print(f"[{i+1}/{len(todo)}] {slug}: {rec['word_count']} words")
        except Exception as e:
            failed.append((slug, str(e)[:200]))
            print(f"[{i+1}/{len(todo)}] {slug}: FAILED {str(e)[:120]}", file=sys.stderr)
        if i < len(todo) - 1:
            time.sleep(DELAY)

    save_json(DATA / "fetch-report.json", {
        "fetched": ok, "failed": failed,
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
