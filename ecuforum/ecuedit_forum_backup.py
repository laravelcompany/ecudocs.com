
#!/usr/bin/env python3
"""
ECUEdit phpBB Forum Archiver

Archives topics and posts from configured ECUEdit forum sections.

Features:
- ECUEdit friendly pagination (/page10, /page25).
- Standard phpBB pagination (?start=10, ?start=25).
- Automatic forum pagination discovery.
- Automatic topic pagination discovery.
- Incremental JSONL storage.
- Resume support.
- Duplicate post prevention.
- CSV export.
- Failure logging.
- HTTP retries and request throttling.
- Interactive curses terminal interface.

The scraper does not bypass authentication, CAPTCHAs,
access controls, or rate limits.
"""

from __future__ import annotations

import argparse
import csv
import curses
import hashlib
import json
import logging
import queue
import re
import sys
import threading
import time

from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import (
    parse_qsl,
    urlencode,
    urljoin,
    urlparse,
    urlunparse,
)

import requests

from bs4 import BeautifulSoup, Tag
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# =========================================================
# CONFIGURATION
# =========================================================

BASE_DOMAIN = "www.ecuedit.com"

ALLOWED_HOSTS = {
    "www.ecuedit.com",
    "ecuedit.com",
}

DEFAULT_FORUMS = [
    "https://www.ecuedit.com/general-tuning",
    "https://www.ecuedit.com/map-location-addresses",
]

DEFAULT_OUTPUT_DIR = Path("ecuedit_forum_backup")

DEFAULT_DELAY = 2.0
REQUEST_TIMEOUT = 30
MAX_RETRIES = 3

LOG = logging.getLogger("ecuedit_archiver")


# =========================================================
# URL HELPERS
# =========================================================

def normalise_url(
    url: str,
    base_url: str = DEFAULT_FORUMS[0],
) -> str:
    """Normalise URLs while preserving pagination parameters."""

    absolute = urljoin(base_url, url)
    parsed = urlparse(absolute)

    query = [
        (key, value)
        for key, value in parse_qsl(
            parsed.query,
            keep_blank_values=True,
        )
        if key.lower() not in {"sid", "amp"}
    ]

    query.sort()

    return urlunparse((
        parsed.scheme or "https",
        parsed.netloc.lower(),
        parsed.path or "/",
        "",
        urlencode(query),
        "",
    ))


def query_value(url: str, key: str) -> str | None:
    return dict(
        parse_qsl(
            urlparse(url).query,
            keep_blank_values=True,
        )
    ).get(key)


def is_allowed_host(url: str) -> bool:
    hostname = urlparse(url).hostname or ""
    return hostname.lower() in ALLOWED_HOSTS


def topic_id_from_url(url: str) -> str | None:
    """
    Extract topic ID from ECUEdit friendly URLs
    and standard phpBB URLs.

    Examples:
        /topic-title-t29746
        /topic-title-t29746/page10
        /viewtopic.php?t=29746
    """

    parsed = urlparse(url)

    # Remove ECUEdit pagination suffix before extracting ID.
    path = re.sub(
        r"/page\d+/?$",
        "",
        parsed.path,
        flags=re.I,
    )

    match = re.search(
        r"(?:^|[-/])t(\d+)(?:/)?$",
        path,
        re.I,
    )

    if match:
        return match.group(1)

    return query_value(url, "t")


def text_of(node: Tag | None) -> str:
    if not node:
        return ""

    return " ".join(
        node.get_text(" ", strip=True).split()
    )


# =========================================================
# SCRAPER
# =========================================================

class ECUEditForumScraper:

    def __init__(
        self,
        output_dir: Path,
        delay: float = DEFAULT_DELAY,
        timeout: int = REQUEST_TIMEOUT,
        progress=None,
    ) -> None:

        self.output_dir = output_dir
        self.output_dir.mkdir(
            parents=True,
            exist_ok=True,
        )

        self.delay = max(1.0, delay)
        self.timeout = timeout

        self.progress = progress or (
            lambda message: None
        )

        # Output files.
        self.posts_path = output_dir / "posts.jsonl"
        self.topics_path = output_dir / "topics.json"
        self.csv_path = output_dir / "posts.csv"
        self.failures_path = output_dir / "failed_pages.jsonl"
        self.report_path = output_dir / "run_report.json"

        self.last_request_at = 0.0

        # Resume existing archive.
        self.posts = self.load_posts()

        self.failures: list[dict[str, Any]] = []

        self.stats = {
            "forum_pages_visited": 0,
            "topic_pages_visited": 0,
            "topics_discovered": 0,
            "topics_processed": 0,
            "new_posts_extracted": 0,
            "duplicate_posts_skipped": 0,
            "topic_pagination_links_discovered": 0,
            "forum_pagination_links_discovered": 0,
        }

        # HTTP configuration.
        retry = Retry(
            total=MAX_RETRIES,
            connect=MAX_RETRIES,
            read=MAX_RETRIES,
            status=MAX_RETRIES,
            backoff_factor=1,
            status_forcelist=(
                500,
                502,
                503,
                504,
            ),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True,
        )

        adapter = HTTPAdapter(
            max_retries=retry,
        )

        self.session = requests.Session()

        self.session.mount(
            "https://",
            adapter,
        )

        self.session.mount(
            "http://",
            adapter,
        )

        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 "
                "(compatible; ECUEditForumArchive/1.0)"
            ),
            "Accept": (
                "text/html,"
                "application/xhtml+xml"
            ),
            "Accept-Language": "en-GB,en;q=0.9",
        })

    # =====================================================
    # STORAGE
    # =====================================================

    def load_posts(self) -> dict[str, dict[str, Any]]:
        """Load existing JSONL posts for resume support."""

        records: dict[str, dict[str, Any]] = {}

        if not self.posts_path.exists():
            return records

        with self.posts_path.open(
            encoding="utf-8",
        ) as fh:

            for line in fh:

                try:
                    item = json.loads(line)

                    key = item.get("post_key")

                    if key:
                        records[key] = item

                except json.JSONDecodeError:
                    continue

        return records

    def append_jsonl(
        self,
        path: Path,
        record: dict[str, Any],
    ) -> None:
        """Append a record immediately to JSONL."""

        with path.open(
            "a",
            encoding="utf-8",
        ) as fh:

            fh.write(
                json.dumps(
                    record,
                    ensure_ascii=False,
                ) + "\n"
            )

            fh.flush()

    def save_topics(
        self,
        topics: dict[str, dict[str, Any]],
    ) -> None:
        """Atomically save discovered topics."""

        temp = self.topics_path.with_suffix(
            ".json.tmp"
        )

        temp.write_text(
            json.dumps(
                list(topics.values()),
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        temp.replace(self.topics_path)

    # =====================================================
    # HTTP
    # =====================================================

    def fetch(
        self,
        url: str,
    ) -> tuple[BeautifulSoup, str]:
        """Fetch and validate an HTML page."""

        if not is_allowed_host(url):
            raise RuntimeError(
                f"Refusing external URL: {url}"
            )

        wait = self.delay - (
            time.monotonic() - self.last_request_at
        )

        if self.last_request_at and wait > 0:
            time.sleep(wait)

        self.progress(f"GET {url}")

        response = self.session.get(
            url,
            timeout=self.timeout,
        )

        self.last_request_at = time.monotonic()

        if response.status_code in (401, 403):
            raise RuntimeError(
                f"HTTP {response.status_code}: "
                "access denied; stopping rather than bypassing it"
            )

        if response.status_code == 429:
            raise RuntimeError(
                "HTTP 429: rate limited; stopping this request"
            )

        response.raise_for_status()

        content_type = response.headers.get(
            "Content-Type",
            "",
        )

        if "html" not in content_type.lower():
            raise RuntimeError(
                "Expected HTML, received "
                f"{content_type or 'unknown content type'}"
            )

        soup = BeautifulSoup(
            response.text,
            "html.parser",
        )

        page_text = soup.get_text(
            " ",
            strip=True,
        ).lower()

        if (
            "captcha" in page_text
            or "checking your browser" in page_text
        ):
            raise RuntimeError(
                "CAPTCHA or browser verification page returned"
            )

        return soup, normalise_url(response.url)

    # =====================================================
    # FAILURE LOGGING
    # =====================================================

    def record_failure(
        self,
        url: str,
        stage: str,
        exc: Exception,
    ) -> None:

        record = {
            "url": url,
            "stage": stage,
            "error": str(exc),
            "timestamp_utc": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ",
                time.gmtime(),
            ),
        }

        self.failures.append(record)

        self.append_jsonl(
            self.failures_path,
            record,
        )

        self.progress(
            f"WARNING [{stage}] {exc}"
        )

    # =====================================================
    # FORUM PAGINATION
    # =====================================================

    @classmethod
    def is_forum_page(
        cls,
        candidate: str,
        forum_url: str,
        forum_ids: set[str],
    ) -> bool:
        """
        Identify forum pagination URLs.

        ECUEdit:
            /general-tuning
            /general-tuning/page25

        Standard phpBB:
            /viewforum.php?f=24&start=25
        """

        parsed = urlparse(candidate)
        original = urlparse(forum_url)

        if parsed.netloc.lower() != original.netloc.lower():
            return False

        candidate_path = parsed.path.rstrip("/")
        original_path = original.path.rstrip("/")

        params = dict(
            parse_qsl(
                parsed.query,
                keep_blank_values=True,
            )
        )

        # Exclude topic routes.
        if "t" in params or topic_id_from_url(candidate):
            return False

        # Original forum route.
        if candidate_path == original_path:

            if "start" in params:
                try:
                    return int(params["start"]) > 0
                except ValueError:
                    return False

            return not params or "f" in params

        # ECUEdit friendly pagination.
        # /general-tuning/page25
        friendly_page = re.fullmatch(
            re.escape(original_path) + r"/page(\d+)",
            candidate_path,
            re.I,
        )

        if friendly_page:

            try:
                return int(friendly_page.group(1)) > 0
            except ValueError:
                return False

        # Standard phpBB viewforum pagination.
        if (
            candidate_path.endswith("/viewforum.php")
            and "f" in params
            and "start" in params
        ):

            try:
                if int(params["start"]) <= 0:
                    return False
            except ValueError:
                return False

            forum_id = params["f"]

            if forum_ids and forum_id not in forum_ids:
                return False

            forum_ids.add(forum_id)

            return True

        return False

    def discover_topics(
        self,
        forum_url: str,
        forum_name: str,
        max_pages: int | None = None,
    ) -> dict[str, dict[str, Any]]:

        pending = deque([
            normalise_url(forum_url)
        ])

        visited: set[str] = set()

        topics: dict[str, dict[str, Any]] = {}

        initial_params = dict(
            parse_qsl(
                urlparse(forum_url).query,
                keep_blank_values=True,
            )
        )

        forum_ids: set[str] = set()

        if initial_params.get("f"):
            forum_ids.add(initial_params["f"])

        while pending:

            url = pending.popleft()

            if url in visited:
                continue

            if (
                max_pages is not None
                and len(visited) >= max_pages
            ):
                break

            visited.add(url)

            try:

                soup, final_url = self.fetch(url)

            except Exception as exc:

                self.record_failure(
                    url,
                    f"forum listing: {forum_name}",
                    exc,
                )

                if "access denied" in str(exc).lower():
                    break

                continue

            self.stats["forum_pages_visited"] += 1

            # ---------------------------------------------
            # Discover topics
            # ---------------------------------------------

            for anchor in soup.select("a[href]"):

                href = anchor.get("href", "").strip()

                if not href:
                    continue

                topic_url = normalise_url(
                    href,
                    final_url,
                )

                tid = topic_id_from_url(
                    topic_url
                )

                title = (
                    text_of(anchor)
                    or anchor.get("title", "").strip()
                )

                if not tid or not title or title.isdigit():
                    continue

                if not is_allowed_host(topic_url):
                    continue

                row = (
                    anchor.find_parent("li")
                    or anchor.find_parent("tr")
                    or anchor.parent
                )

                row_text = text_of(row)

                replies_match = re.search(
                    r"(\d+)\s+repl(?:y|ies)",
                    row_text,
                    re.I,
                )

                key = f"{forum_name}:{tid}"

                if key not in topics:

                    topics[key] = {
                        "topic_id": tid,
                        "forum_name": forum_name,
                        "forum_url": forum_url,
                        "title": title,
                        "url": topic_url,
                        "reply_count": (
                            int(replies_match.group(1))
                            if replies_match
                            else None
                        ),
                    }

            # ---------------------------------------------
            # Discover forum pagination
            # ---------------------------------------------

            for anchor in soup.select("a[href]"):

                href = anchor.get("href", "").strip()

                if not href:
                    continue

                candidate = normalise_url(
                    href,
                    final_url,
                )

                if not self.is_forum_page(
                    candidate,
                    forum_url,
                    forum_ids,
                ):
                    continue

                if (
                    candidate in visited
                    or candidate in pending
                ):
                    continue

                pending.append(candidate)

                self.stats[
                    "forum_pagination_links_discovered"
                ] += 1

                self.progress(
                    f"FORUM PAGINATION FOUND: {candidate}"
                )

            self.progress(
                f"{forum_name}: "
                f"listing pages {len(visited)} | "
                f"topics found {len(topics)} | "
                f"pending pages {len(pending)}"
            )

        return topics

    # =====================================================
    # TOPIC PAGINATION
    # =====================================================

    @staticmethod
    def topic_pages(
        soup: BeautifulSoup,
        current_url: str,
        tid: str,
    ) -> set[str]:
        """
        Discover ECUEdit and standard phpBB pagination.

        Supports:
            /topic-title-t123/page10
            ?t=123&start=10
            ?t=123&page=2
            rel="next"
            rel="last"

        Does not rely on specific CSS classes.
        """

        result: set[str] = set()

        current_url = normalise_url(
            current_url
        )

        # Inspect every anchor and link element.
        for anchor in soup.select(
            "a[href], link[href]"
        ):

            href = anchor.get("href", "").strip()

            if not href:
                continue

            candidate = normalise_url(
                href,
                current_url,
            )

            if not is_allowed_host(candidate):
                continue

            if topic_id_from_url(candidate) != str(tid):
                continue

            if candidate == current_url:
                continue

            parsed = urlparse(candidate)

            params = dict(
                parse_qsl(
                    parsed.query,
                    keep_blank_values=True,
                )
            )

            # ECUEdit friendly pagination.
            friendly_page = re.search(
                r"/page(\d+)/?$",
                parsed.path,
                re.I,
            )

            if friendly_page:

                if int(friendly_page.group(1)) <= 0:
                    continue

                result.add(candidate)
                continue

            # Standard phpBB pagination.
            start_value = params.get("start")
            page_value = params.get("page")

            if start_value is not None:

                try:
                    if int(start_value) <= 0:
                        continue
                except ValueError:
                    continue

                result.add(candidate)

            elif page_value is not None:

                try:
                    if int(page_value) <= 0:
                        continue
                except ValueError:
                    continue

                result.add(candidate)

        return result

    # =====================================================
    # POST CONTAINERS
    # =====================================================

    @staticmethod
    def post_nodes(
        soup: BeautifulSoup,
    ) -> list[Tag]:

        nodes = soup.select(
            "div.post, article.post, .post-container"
        )

        if not nodes:

            nodes = soup.select(
                "div[id^='p'].post, "
                "div[id^='post']"
            )

        unique: list[Tag] = []

        seen: set[str] = set()

        for node in nodes:

            ident = (
                node.get("id")
                or str(id(node))
            )

            if ident not in seen:

                seen.add(ident)
                unique.append(node)

        return unique

    # =====================================================
    # POST ID
    # =====================================================

    @staticmethod
    def extract_post_id(
        card: Tag,
    ) -> str | None:

        ident = card.get("id", "")

        match = re.search(
            r"(?:p|post)(\d+)",
            ident,
            re.I,
        )

        if match:
            return match.group(1)

        for anchor in card.select(
            "a[name], a[id], a[href*='#p']"
        ):

            value = " ".join([
                anchor.get("name", ""),
                anchor.get("id", ""),
                anchor.get("href", ""),
            ])

            match = re.search(
                r"(?:#?p)(\d+)",
                value,
                re.I,
            )

            if match:
                return match.group(1)

        return None

    # =====================================================
    # BUILD POST
    # =====================================================

    def build_post(
        self,
        card: Tag,
        topic: dict[str, Any],
        page_url: str,
    ) -> dict[str, Any] | None:

        # Author.
        author_node = card.select_one(
            ".author a.username, "
            ".author a[href*='memberlist'], "
            ".username, "
            ".postauthor a, "
            "a.username"
        )

        author = text_of(author_node) or None

        author_url = (
            normalise_url(
                author_node.get("href"),
                page_url,
            )
            if author_node and author_node.get("href")
            else None
        )

        # Date.
        date_node = card.select_one(
            ".postdate time, "
            ".post-date time, "
            ".author time, "
            "time[datetime], "
            ".postprofile .author"
        )

        posted_at = (
            date_node.get("datetime")
            or text_of(date_node)
            if date_node
            else None
        )

        # Content.
        body = card.select_one(
            ".postbody .content, "
            ".postbody .post-text, "
            ".content, "
            ".postbody"
        )

        if body is None:
            return None

        clean = BeautifulSoup(
            str(body),
            "html.parser",
        )

        for node in clean.select(
            "script, style, "
            ".signature, "
            ".post-buttons, "
            ".back2top, "
            ".responsive-show, "
            ".notice, "
            ".attachment a.thumbnail"
        ):
            node.decompose()

        content = clean.get_text(
            "\n",
            strip=True,
        )

        if not content:
            return None

        # Stable post identity.
        post_id = self.extract_post_id(card)

        digest = hashlib.sha256(
            (
                f"{topic['topic_id']}|"
                f"{author}|"
                f"{posted_at}|"
                f"{content}"
            ).encode("utf-8")
        ).hexdigest()

        post_id = post_id or digest

        post_key = (
            f"{topic['forum_name']}:"
            f"{topic['topic_id']}:"
            f"{post_id}"
        )

        # Links.
        links = [
            {
                "url": urljoin(
                    page_url,
                    anchor["href"],
                ),
                "text": text_of(anchor),
            }
            for anchor in body.select("a[href]")
        ]

        # Images.
        images = [
            {
                "url": urljoin(
                    page_url,
                    image.get("src")
                    or image.get("data-src"),
                ),
                "alt": image.get("alt", ""),
            }
            for image in body.select(
                "img[src], img[data-src]"
            )
            if image.get("src") or image.get("data-src")
        ]

        return {
            "post_key": post_key,
            "post_id": post_id,
            "topic_id": topic["topic_id"],
            "forum_name": topic["forum_name"],
            "forum_url": topic["forum_url"],
            "topic_title": topic["title"],
            "topic_url": topic["url"],
            "post_url": (
                f"{topic['url']}#p{post_id}"
            ),
            "source_page_url": page_url,
            "author": author,
            "author_url": author_url,
            "posted_at": posted_at,
            "content": content,
            "content_html": body.decode_contents(),
            "links": links,
            "images": images,
            "raw_post_html": str(card),
        }

    # =====================================================
    # SCRAPE TOPIC
    # =====================================================

    def scrape_topic(
        self,
        topic: dict[str, Any],
    ) -> int:

        """
        Scrape all discovered pages belonging to a topic.

        Uses breadth-first pagination discovery.

        Every discovered page is queued once and processed
        until no additional pages remain.
        """

        pending = deque([
            normalise_url(topic["url"])
        ])

        visited: set[str] = set()

        added = 0

        while pending:

            url = pending.popleft()

            if url in visited:
                continue

            visited.add(url)

            self.progress(
                f"TOPIC {topic['topic_id']}: "
                f"Fetching page {len(visited)}: {url}"
            )

            try:

                soup, final_url = self.fetch(url)

            except Exception as exc:

                self.record_failure(
                    url,
                    f"topic {topic['topic_id']}",
                    exc,
                )

                if "access denied" in str(exc).lower():
                    break

                continue

            self.stats[
                "topic_pages_visited"
            ] += 1

            # ---------------------------------------------
            # Extract posts
            # ---------------------------------------------

            cards = self.post_nodes(soup)

            if not cards:

                self.record_failure(
                    final_url,
                    f"topic {topic['topic_id']}",
                    RuntimeError(
                        "No phpBB post containers detected"
                    ),
                )

            page_added = 0

            for card in cards:

                record = self.build_post(
                    card,
                    topic,
                    final_url,
                )

                if not record:
                    continue

                post_key = record["post_key"]

                if post_key in self.posts:

                    self.stats[
                        "duplicate_posts_skipped"
                    ] += 1

                    continue

                # Persist immediately.
                self.posts[post_key] = record

                self.append_jsonl(
                    self.posts_path,
                    record,
                )

                added += 1
                page_added += 1

                self.stats[
                    "new_posts_extracted"
                ] += 1

            # ---------------------------------------------
            # Discover pagination
            # ---------------------------------------------

            next_pages = self.topic_pages(
                soup,
                final_url,
                str(topic["topic_id"]),
            )

            discovered = 0

            for next_url in sorted(next_pages):

                if (
                    next_url in visited
                    or next_url in pending
                ):
                    continue

                pending.append(next_url)

                discovered += 1

                self.stats[
                    "topic_pagination_links_discovered"
                ] += 1

                self.progress(
                    f"TOPIC PAGINATION FOUND: {next_url}"
                )

            self.progress(
                f"Topic {topic['topic_id']}: "
                f"Page {len(visited)} | "
                f"{len(cards)} posts found | "
                f"{page_added} new posts | "
                f"{discovered} additional pages discovered"
            )

        self.progress(
            f"Topic {topic['topic_id']} completed: "
            f"{len(visited)} pages visited | "
            f"{added} new posts extracted"
        )

        return added

    # =====================================================
    # CSV EXPORT
    # =====================================================

    def export_csv(self) -> None:

        if not self.posts:
            return

        fields = [
            "post_key",
            "post_id",
            "forum_name",
            "forum_url",
            "topic_id",
            "topic_title",
            "topic_url",
            "post_url",
            "source_page_url",
            "author",
            "author_url",
            "posted_at",
            "content",
            "content_html",
            "links",
            "images",
        ]

        with self.csv_path.open(
            "w",
            encoding="utf-8-sig",
            newline="",
        ) as fh:

            writer = csv.DictWriter(
                fh,
                fieldnames=fields,
                extrasaction="ignore",
            )

            writer.writeheader()

            for post in self.posts.values():

                row = dict(post)

                row["links"] = json.dumps(
                    row.get("links", []),
                    ensure_ascii=False,
                )

                row["images"] = json.dumps(
                    row.get("images", []),
                    ensure_ascii=False,
                )

                writer.writerow(row)

    # =====================================================
    # MAIN RUN
    # =====================================================

    def run(
        self,
        forum_urls: list[str],
        topic_limit: int | None = None,
        max_forum_pages: int | None = None,
        list_only: bool = False,
    ) -> None:

        all_topics: dict[
            str,
            dict[str, Any],
        ] = {}

        # Discover all configured forums.
        for forum_url in forum_urls:

            forum_name = (
                urlparse(forum_url)
                .path.strip("/")
                .split("/")[-1]
            )

            self.progress(
                f"Discovering section: {forum_name}"
            )

            found = self.discover_topics(
                forum_url,
                forum_name,
                max_forum_pages,
            )

            all_topics.update(found)

        self.stats[
            "topics_discovered"
        ] = len(all_topics)

        # Save topic discovery results.
        self.save_topics(all_topics)

        items = list(
            all_topics.values()
        )

        if topic_limit is not None:
            items = items[:topic_limit]

        # Scrape topics.
        if not list_only:

            for index, topic in enumerate(
                items,
                1,
            ):

                self.stats[
                    "topics_processed"
                ] += 1

                self.progress(
                    f"[{index}/{len(items)}] "
                    f"[{topic['forum_name']}] "
                    f"{topic['title']}"
                )

                self.scrape_topic(topic)

        # Export collected posts.
        self.export_csv()

        # Run report.
        report = {
            "generated_utc": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ",
                time.gmtime(),
            ),
            "forum_urls": forum_urls,
            "topics_discovered": len(all_topics),
            "topics_processed": self.stats[
                "topics_processed"
            ],
            "total_posts_stored": len(self.posts),
            "failed_pages_this_run": len(self.failures),
            **self.stats,
        }

        self.report_path.write_text(
            json.dumps(
                report,
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        self.progress(
            f"Finished: {len(all_topics)} topics, "
            f"{len(self.posts)} posts stored"
        )


# =========================================================
# CURSES TUI
# =========================================================

def run_tui(
    args: argparse.Namespace,
    forum_urls: list[str],
) -> None:

    """Interactive terminal interface."""

    messages: queue.Queue[str] = queue.Queue()

    state: dict[str, Any] = {
        "running": False,
        "done": False,
        "error": None,
    }

    def worker() -> None:

        scraper = None

        try:

            scraper = ECUEditForumScraper(
                args.output_dir,
                args.delay,
                progress=messages.put,
            )

            scraper.run(
                forum_urls,
                args.topic_limit,
                args.max_forum_pages,
                args.list_only,
            )

            messages.put(
                "Backup completed successfully."
            )

        except Exception as exc:

            state["error"] = str(exc)

            messages.put(
                f"ERROR: {exc}"
            )

        finally:

            if scraper is not None:

                try:
                    scraper.session.close()
                except Exception:
                    pass

            state["running"] = False
            state["done"] = True

    def safe_addstr(
        stdscr,
        y: int,
        x: int,
        value: str,
        attr: int = 0,
    ) -> None:

        height, width = stdscr.getmaxyx()

        if (
            0 <= y < height
            and 0 <= x < width
        ):

            try:

                stdscr.addstr(
                    y,
                    x,
                    value[:max(0, width - x - 1)],
                    attr,
                )

            except curses.error:
                pass

    def draw(stdscr) -> None:

        try:
            curses.curs_set(0)
        except curses.error:
            pass

        stdscr.nodelay(True)
        stdscr.keypad(True)

        log_lines: list[str] = []

        started = False

        while True:

            height, _ = stdscr.getmaxyx()

            stdscr.erase()

            safe_addstr(
                stdscr,
                0,
                0,
                " ECUEdit FORUM ARCHIVER ",
                curses.A_BOLD,
            )

            safe_addstr(
                stdscr,
                1,
                0,
                "Sections:",
            )

            for index, forum_url in enumerate(
                forum_urls[:3]
            ):

                safe_addstr(
                    stdscr,
                    2 + index,
                    2,
                    forum_url,
                )

            if len(forum_urls) > 3:

                safe_addstr(
                    stdscr,
                    5,
                    2,
                    f"... and {len(forum_urls) - 3} more",
                )

            safe_addstr(
                stdscr,
                6,
                0,
                f"Output: {args.output_dir} | "
                f"Delay: {args.delay:.1f}s",
            )

            if not started:

                status = (
                    "Enter: start backup   Q: quit"
                )

            elif not state["done"]:

                status = (
                    "Backup running... "
                    "Q: quit UI (process will stop)"
                )

            else:

                status = (
                    "Backup complete.   Q: quit"
                )

            safe_addstr(
                stdscr,
                8,
                0,
                status,
                curses.A_BOLD,
            )

            while True:

                try:
                    log_lines.append(
                        messages.get_nowait()
                    )

                except queue.Empty:
                    break

            visible = max(
                0,
                height - 11,
            )

            for index, line in enumerate(
                log_lines[-visible:] if visible else []
            ):

                safe_addstr(
                    stdscr,
                    10 + index,
                    0,
                    line,
                )

            if state["error"]:

                safe_addstr(
                    stdscr,
                    height - 1,
                    0,
                    f"Error: {state['error']}",
                    curses.A_BOLD,
                )

            stdscr.refresh()

            key = stdscr.getch()

            if key in (
                ord("q"),
                ord("Q"),
            ):
                break

            if (
                key in (
                    10,
                    13,
                    curses.KEY_ENTER,
                )
                and not started
            ):

                started = True

                state["running"] = True

                threading.Thread(
                    target=worker,
                    daemon=True,
                ).start()

            time.sleep(0.1)

    curses.wrapper(draw)


# =========================================================
# ARGUMENTS
# =========================================================

def parse_args() -> argparse.Namespace:

    parser = argparse.ArgumentParser(
        description=(
            "Archive ECUEdit phpBB forum sections "
            "to JSONL and CSV."
        )
    )

    parser.add_argument(
        "--forum-url",
        action="append",
        dest="forum_urls",
        help=(
            "Forum section URL; may be supplied "
            "more than once."
        ),
    )

    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
    )

    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
    )

    parser.add_argument(
        "--topic-limit",
        type=int,
    )

    parser.add_argument(
        "--max-forum-pages",
        type=int,
    )

    parser.add_argument(
        "--list-only",
        action="store_true",
    )

    parser.add_argument(
        "--no-tui",
        action="store_true",
        help="Disable interactive terminal interface.",
    )

    return parser.parse_args()


# =========================================================
# ENTRY POINT
# =========================================================

def main() -> int:

    args = parse_args()

    forum_urls = (
        args.forum_urls
        or DEFAULT_FORUMS
    )

    if args.delay < 1:

        print(
            "Error: --delay must be at least 1 second.",
            file=sys.stderr,
        )

        return 2

    if (
        args.topic_limit is not None
        and args.topic_limit < 1
    ):

        print(
            "Error: --topic-limit must be positive.",
            file=sys.stderr,
        )

        return 2

    if (
        args.max_forum_pages is not None
        and args.max_forum_pages < 1
    ):

        print(
            "Error: --max-forum-pages must be positive.",
            file=sys.stderr,
        )

        return 2

    # Validate URLs.
    for forum_url in forum_urls:

        parsed = urlparse(forum_url)

        if (
            parsed.scheme not in {"http", "https"}
            or (parsed.hostname or "").lower()
            not in ALLOWED_HOSTS
        ):

            print(
                "Error: forum URL must belong "
                f"to ecuedit.com: {forum_url}",
                file=sys.stderr,
            )

            return 2

    # Non-interactive execution.
    if (
        args.no_tui
        or not sys.stdin.isatty()
        or not sys.stdout.isatty()
    ):

        scraper = ECUEditForumScraper(
            args.output_dir,
            args.delay,
            progress=lambda message: print(
                message,
                flush=True,
            ),
        )

        try:

            scraper.run(
                forum_urls,
                args.topic_limit,
                args.max_forum_pages,
                args.list_only,
            )

        except KeyboardInterrupt:

            print(
                "\nInterrupted. Posts already "
                "collected remain saved in JSONL."
            )

            scraper.export_csv()

            return 130

        finally:

            scraper.session.close()

    else:

        try:

            run_tui(
                args,
                forum_urls,
            )

        except KeyboardInterrupt:

            print(
                "\nInterrupted. Posts already "
                "collected remain saved in JSONL."
            )

            return 130

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
