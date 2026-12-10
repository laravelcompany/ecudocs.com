"""Shared helpers for the 2CarPros import pipeline.

Legal posture (agreed with the site owner): articles are used as a *topic map*
and factual basis only. The rewrite stage produces fully original guides in
EcuDocs' own words for non-technical readers; no text or images are copied.
Each published guide carries a plain-text "Source: 2CarPros" credit (no link).
Source URLs are kept in the internal provenance file for verification.
"""
import json, re, time, urllib.request, urllib.error
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
DATA = HERE / "data"
UA = "EcuDocsContentBot/1.0 (content import; contact: info@ecudocs.com)"
DELAY = 2.5  # seconds between requests - polite fetching


def slug_from_url(url):
    return url.rstrip("/").rsplit("/", 1)[-1]


def fetch(url, retries=3):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(2 ** attempt * 5)
                continue
            raise
        except urllib.error.URLError:
            if attempt < retries - 1:
                time.sleep(2 ** attempt * 5)
                continue
            raise


class GuideExtractor(HTMLParser):
    """Pulls <title> and the <article class='guide-body'> text from a 2CarPros page."""

    def __init__(self):
        super().__init__()
        self.in_title = False
        self.title = ""
        self.depth = 0          # >0 while inside <article class='guide-body'>
        self.skip = 0           # >0 while inside script/style
        self.parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag in ("script", "style"):
            self.skip += 1
        if tag == "article" and "guide-body" in attrs.get("class", ""):
            self.depth = 1
        elif self.depth:
            self.depth += 1
            if tag in ("p", "br", "div", "li", "h2", "h3", "h4", "tr"):
                self.parts.append("\n")
            if tag in ("h2", "h3"):
                self.parts.append("\n## ")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag in ("script", "style") and self.skip:
            self.skip -= 1
        if self.depth:
            self.depth -= 1
            if tag in ("p", "li", "h2", "h3", "h4", "tr"):
                self.parts.append("\n")

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif self.depth and not self.skip:
            self.parts.append(data)

    def result(self):
        text = unescape("".join(self.parts))
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
        body = "\n".join(ln for ln in lines if ln)
        title = re.sub(r"\s*\|\s*2CarPros\s*$", "", unescape(self.title)).strip()
        return title, body


def extract(html_text):
    """Return (title, body_text). Raises ValueError when the guide body is absent."""
    p = GuideExtractor()
    p.feed(html_text)
    title, body = p.result()
    if len(body.split()) < 50:
        raise ValueError("guide body missing or too short")
    return title, body


def load_json(path, default):
    p = Path(path)
    return json.loads(p.read_text()) if p.exists() else default


def save_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    tmp.replace(p)
