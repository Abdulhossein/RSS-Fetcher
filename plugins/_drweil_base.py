#!/usr/bin/env python3
"""
plugins/_drweil_base.py
-----------------------
Uses the multi-method anti-bot bypass module (antibot_bypass.py in project
root) to fetch the HTML listing pages. This bypasses Cloudflare even when
plain requests / curl_cffi / cloudscraper are blocked, because it falls back
to real browser engines (Playwright / Selenium / undetected-chromedriver).

In addition to the listing pages, this now visits each article's own page
to pull the FULL body text, which is used for two things:
    - <content:encoded>  -- the complete article, as simple paragraph HTML
    - <description>      -- a longer extractive summary generated from the
                             full text with a pure-Python (no AI, no network
                             call) summarizer, instead of the site's own
                             short excerpt

If the full-text fetch fails for a given article (bot-blocked, article
removed, etc.) the plugin falls back to the listing page's excerpt exactly
as before, so a single failed article never breaks the whole run.

Prefixed with `_` so rss_fetcher's loader skips it.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from html import escape as _html_escape
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup

# Ensure project root is importable so `import antibot_bypass` works both
# when loaded by rss_fetcher.py and when running plugins/*.py standalone.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

try:
    import antibot_bypass
except ImportError as e:
    raise ImportError(
        f"antibot_bypass.py must be in the project root ({_PROJECT_ROOT}). "
        f"Original error: {e}"
    )

try:
    import requests as _requests
except ImportError:  # pragma: no cover - requests is a project-wide dependency
    _requests = None


# ---- Session state: cache which bypass method actually worked ----
_WORKING_METHOD = None
_WORKING_METHOD_NAME: Optional[str] = None

# ---- Module-level article full-text cache (shared across the 4 plugins) ----
# keyed by article URL; value is (summary, content_html). Persisted to
# cache/drweil_articles.json.gz so repeat runs don't re-fetch every article.
# Gzip-compressed JSON, never pickle: a tampered cache file must not be
# able to execute code when loaded. The old .pkl file is simply ignored.
_ARTICLE_TEXT_CACHE: Dict[str, tuple[Optional[str], Optional[str]]] = {}
_ARTICLE_CACHE_PATH = _PROJECT_ROOT / "cache" / "drweil_articles.json.gz"
_ARTICLE_CACHE_LOCK = threading.Lock()


def _read_json_gz(path: Path) -> Any:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return json.load(fh)


def _write_json_gz(path: Path, data: Any, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    if private:
        # The cf_clearance cookie is a credential; keep the file
        # owner-only where the filesystem supports it.
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    tmp.replace(path)


def _load_article_cache() -> None:
    global _ARTICLE_TEXT_CACHE
    try:
        if not _ARTICLE_CACHE_PATH.exists():
            return
        data = _read_json_gz(_ARTICLE_CACHE_PATH)
        articles = data.get("articles") if isinstance(data, dict) else None
        if not isinstance(articles, dict):
            print("[drweil] article cache has unexpected shape; ignoring")
            return
        cache: Dict[str, tuple[Optional[str], Optional[str]]] = {}
        for url, pair in articles.items():
            if not isinstance(url, str):
                continue
            if not (isinstance(pair, list) and len(pair) == 2):
                continue
            summary, content_html = pair
            if not all(v is None or isinstance(v, str)
                       for v in (summary, content_html)):
                continue
            cache[url] = (summary, content_html)
        _ARTICLE_TEXT_CACHE = cache
    except Exception as e:
        print(f"[drweil] failed to load article cache: {e}")


def _save_article_cache() -> None:
    try:
        _write_json_gz(_ARTICLE_CACHE_PATH, {
            "version": 1,
            "articles": {url: [summary, content_html]
                         for url, (summary, content_html)
                         in _ARTICLE_TEXT_CACHE.items()},
        })
    except Exception as e:
        print(f"[drweil] failed to save article cache: {e}")


def _looks_valid(html: Optional[str]) -> bool:
    """Reject Cloudflare challenge pages and empty responses."""
    if not html or len(html) < 500:
        return False
    low = html.lower()
    if "cf-browser-verification" in low:
        return False
    if "checking your browser" in low:
        return False
    if "just a moment" in low and "challenge" in low:
        return False
    # Persian Cloudflare interstitial ("چند لحظه صبر کنید..." = "wait a
    # moment...") served to some regions instead of the English one.
    if "چند لحظه صبر کنید" in html:
        return False
    return True


# ===========================================================================
# Cloudflare clearance session (headed undetected-chromedriver pass)
# ===========================================================================
# drweil.com serves a Persian Cloudflare interstitial ("چند لحظه صبر کنید...")
# to some regions/IPs. Headless browsers never solve it, but ONE headed
# undetected-chromedriver pass earns a `cf_clearance` cookie (~1 year expiry).
# We cache that cookie + the browser's real User-Agent (the UA MUST match the
# browser that earned the cookie) and reuse them with a plain requests.Session
# for every listing/article page. On 403/challenge we re-earn the cookie.
# ---------------------------------------------------------------------------
_CF_SESSION: Optional["_requests.Session"] = None
_CF_UA: Optional[str] = None
_CF_COOKIE: Optional[str] = None
_CF_LOCK = threading.Lock()
# Serializes the slow-path METHODS sweep so concurrent full-text workers
# don't each launch a browser or duplicate the expensive method loop.
_FETCH_LOCK = threading.Lock()
_CF_EARN_ATTEMPTED = False  # only launch the headed browser once per process
_CF_CACHE_PATH = _PROJECT_ROOT / "cache" / "drweil_cf.json.gz"
# cf_clearance cookies live ~1 year; treat anything older as expired so
# we re-earn instead of replaying a dead cookie forever.
_CF_CACHE_TTL_SECONDS = 365 * 24 * 60 * 60
# Only DEFINITIVE challenge markers. `challenge-platform` / `cf-chl` are NOT
# included: Cloudflare injects the challenge-platform script into every page
# it serves (even after clearance), so those would make valid pages look like
# challenges and the headed pass would never "clear".
_CF_CHALLENGE_MARKERS = (
    "چند لحظه صبر کنید",          # Persian interstitial title
    "cf-browser-verification",
    "checking your browser",
    "just a moment",
)


def _is_challenge(html: Optional[str]) -> bool:
    if not html:
        return True
    low = html.lower()
    return any(m in low for m in _CF_CHALLENGE_MARKERS)


def _load_cf_session() -> bool:
    """Restore a previously-earned cf_clearance cookie + UA from cache/."""
    global _CF_SESSION, _CF_UA, _CF_COOKIE
    try:
        if not _CF_CACHE_PATH.exists():
            return False
        data = _read_json_gz(_CF_CACHE_PATH)
        if not isinstance(data, dict):
            return False
        cookie = data.get("cf_clearance")
        ua = data.get("ua")
        saved_at = data.get("saved_at")
        if not isinstance(cookie, str) or not cookie:
            return False
        if not isinstance(ua, str) or not ua:
            return False
        if not isinstance(saved_at, (int, float)):
            return False
        if time.time() - saved_at > _CF_CACHE_TTL_SECONDS:
            print("[drweil] cached cf session expired; will re-earn")
            return False
        sess = _requests.Session()
        sess.cookies.set("cf_clearance", cookie, domain=".drweil.com")
        sess.headers.update({
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        _CF_SESSION = sess
        _CF_UA = ua
        _CF_COOKIE = cookie
        return True
    except Exception as e:
        print(f"[drweil] failed to load cached cf session: {e}")
        return False


def _save_cf_session(cookie: str, ua: str) -> None:
    try:
        _write_json_gz(
            _CF_CACHE_PATH,
            {"cf_clearance": cookie, "ua": ua, "saved_at": time.time()},
            private=True,
        )
    except Exception as e:
        print(f"[drweil] failed to cache cf session: {e}")


def _earn_cf_session() -> bool:
    """
    Run ONE headed undetected-chromedriver pass against drweil.com to solve
    the Cloudflare challenge and capture cf_clearance + the real UA. Returns
    True on success and populates the module-level _CF_SESSION/_CF_UA.
    """
    global _CF_SESSION, _CF_UA, _CF_COOKIE, _CF_EARN_ATTEMPTED

    if _CF_EARN_ATTEMPTED:
        return False
    _CF_EARN_ATTEMPTED = True

    try:
        import undetected_chromedriver as uc
    except ImportError:
        print("[drweil] undetected_chromedriver not installed — "
              "cannot earn cf_clearance")
        return False

    for attempt in range(1, 4):
        driver = None
        try:
            # ChromeOptions objects cannot be reused across uc.Chrome() calls.
            options = uc.ChromeOptions()
            options.add_argument("--window-size=1280,900")
            options.add_argument("--disable-blink-features=AutomationControlled")
            options.add_argument("--no-first-run")
            options.add_argument("--no-default-browser-check")
            # Headed (not headless) — headless never solves this challenge.
            driver = uc.Chrome(options=options)
            driver.get("https://www.drweil.com/")

            # Wait until the Persian challenge disappears (up to ~60 s).
            deadline = time.time() + 60
            while time.time() < deadline:
                try:
                    src = driver.page_source
                except Exception:
                    src = ""
                if not _is_challenge(src):
                    break
                time.sleep(2)

            src = driver.page_source
            if _is_challenge(src):
                print(f"[drweil] attempt {attempt}: challenge not cleared")
                continue

            cookie = None
            for c in driver.get_cookies():
                if c.get("name") == "cf_clearance" and c.get("value"):
                    cookie = c["value"]
                    break
            if not cookie:
                print(f"[drweil] attempt {attempt}: no cf_clearance cookie")
                continue

            ua = driver.execute_script("return navigator.userAgent")
            if not ua:
                print(f"[drweil] attempt {attempt}: could not read UA")
                continue

            sess = _requests.Session()
            sess.cookies.set("cf_clearance", cookie, domain=".drweil.com")
            sess.headers.update({
                "User-Agent": ua,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            })
            _CF_SESSION = sess
            _CF_UA = ua
            _CF_COOKIE = cookie
            _save_cf_session(cookie, ua)
            print(f"[drweil] ✓ earned cf_clearance (attempt {attempt})")
            return True
        except Exception as e:
            print(f"[drweil] attempt {attempt} failed: {e}")
        finally:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
            time.sleep(5)

    return False


def _cf_fetch(url: str) -> Optional[str]:
    """Fetch a URL through the cached cf_clearance cookie + UA.

    A fresh Session is built per call because requests.Session is not
    thread-safe and the full-text workers fetch concurrently.
    """
    if _CF_COOKIE is None or _CF_UA is None:
        return None
    try:
        sess = _requests.Session()
        sess.cookies.set("cf_clearance", _CF_COOKIE, domain=".drweil.com")
        sess.headers.update({
            "User-Agent": _CF_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        resp = sess.get(url, timeout=30)
        if resp.status_code == 200 and not _is_challenge(resp.text):
            return resp.text
        return None
    except Exception as e:
        print(f"[drweil] cf session request failed for {url}: {e}")
        return None


def _fetch_html(url: str) -> Optional[str]:
    """
    Fetch HTML, preferring the cached cf_clearance session (fast path),
    then falling back to the antibot METHODS loop, and re-earning the
    cookie on 403/challenge.

    We deliberately do NOT call antibot_bypass.get_html(): we drive METHODS
    ourselves so every response can be validated as real content (not a
    Cloudflare challenge page) before it is accepted.

    The headed cookie-earning pass runs only once per process (guarded by
    _CF_EARN_ATTEMPTED and _CF_LOCK). After the cookie is earned, all
    subsequent fetches use the plain requests.Session with that cookie + UA.
    """
    global _WORKING_METHOD, _WORKING_METHOD_NAME, _CF_SESSION, _CF_COOKIE

    # Fast path 1 — cached cf_clearance cookie (no browser needed)
    if _CF_COOKIE is not None:
        html = _cf_fetch(url)
        if _looks_valid(html):
            return html
        print("[drweil] cf session returned challenge/error — re-earning…")
        _CF_SESSION = None
        _CF_COOKIE = None

    # Fast path 2 — reuse previously successful antibot method
    if _WORKING_METHOD is not None:
        try:
            html = _WORKING_METHOD(url)
            if _looks_valid(html):
                return html
            print(f"[drweil] {_WORKING_METHOD_NAME} returned invalid HTML, "
                  f"retrying all methods…")
        except Exception as e:
            print(f"[drweil] {_WORKING_METHOD_NAME} raised: {e}")
        _WORKING_METHOD = None
        _WORKING_METHOD_NAME = None

    # Slow path — try every antibot method. Serialized so concurrent
    # full-text workers don't each launch a browser or duplicate the
    # expensive method sweep; once one worker finds a working method the
    # others take fast path 2.
    with _FETCH_LOCK:
        for method in antibot_bypass.METHODS:
            name = method.__name__
            try:
                html = method(url)
            except Exception as e:
                print(f"[drweil] {name} raised: {e}")
                continue

            if _looks_valid(html):
                _WORKING_METHOD = method
                _WORKING_METHOD_NAME = name
                print(f"[drweil] OK {name} worked")
                return html

            size = len(html) if html else 0
            print(f"[drweil] FAIL {name} ({size} bytes)")

    # Last resort — earn a fresh cf_clearance cookie with a headed browser
    # and retry through the session. Guarded by a lock so concurrent
    # full-text workers don't all launch browsers at once.
    with _CF_LOCK:
        if _CF_COOKIE is None:
            if not _earn_cf_session():
                return None
        html = _cf_fetch(url)
        if _looks_valid(html):
            return html
        _CF_SESSION = None
        _CF_COOKIE = None

    return None


# ===========================================================================
# Full-article extraction (new)
# ===========================================================================
# Tried in order; the first one that yields a reasonably long block of text
# wins. "[itemprop='articleBody']" is tried first because the listing pages
# already use schema.org BlogPosting microdata, and WordPress sites built on
# the same schema almost always mark the body the same way on the article
# page itself. The rest are generic WordPress/blog fallbacks in case that
# particular page doesn't carry the microdata.
_ARTICLE_BODY_SELECTORS = (
    '[itemprop="articleBody"]',
    "div.entry-content",
    "div.post-content",
    "div.article-content",
    "div.single-post-content",
    "div.article-body",
    "div.content-body",
    "article",
)

# Stripped out of whatever body container we find, before pulling text —
# navigation, share buttons, related-content blocks, ads, comments, etc.
_STRIP_SELECTORS = (
    "script", "style", "noscript", "iframe", "form", "nav", "aside",
    ".share", ".sharing", ".social-share", ".social-icons", ".share-buttons",
    ".related-posts", ".related-articles", ".you-may-also-like",
    ".newsletter-signup", ".newsletter", ".advertisement", ".ad", ".ads",
    ".author-bio", ".comments", "#comments", ".tags", ".post-tags",
)

MIN_BODY_CHARS = 200  # below this, treat the selector match as a false hit


def _clean_article_container(container) -> None:
    for sel in _STRIP_SELECTORS:
        for el in container.select(sel):
            el.decompose()


def _extract_full_article(html: str) -> Optional[Dict[str, str]]:
    """
    Parse an article page and return its full body as both plain text
    (for summarization) and simple paragraph HTML (for <content:encoded>).
    Returns None if no recognizable article body is found.
    """
    soup = BeautifulSoup(html, "lxml")

    container = None
    for sel in _ARTICLE_BODY_SELECTORS:
        found = soup.select_one(sel)
        if found and len(found.get_text(strip=True)) >= MIN_BODY_CHARS:
            container = found
            break

    if container is None:
        return None

    _clean_article_container(container)

    paragraphs: List[str] = []
    for el in container.find_all(["p", "li", "h2", "h3", "blockquote"]):
        text = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        if text:
            paragraphs.append(text)

    if not paragraphs:
        # Container had no <p>/<li>/<h2-3> children at all (unusual markup) —
        # fall back to raw line-split text rather than giving up entirely.
        raw = container.get_text("\n", strip=True)
        paragraphs = [
            re.sub(r"\s+", " ", ln).strip()
            for ln in raw.split("\n") if ln.strip()
        ]
        paragraphs = [p for p in paragraphs if p]

    if not paragraphs:
        return None

    plain_text = "\n\n".join(paragraphs)
    html_content = "".join(f"<p>{_html_escape(p)}</p>" for p in paragraphs)

    return {"text": plain_text, "html": html_content}


# ===========================================================================
# Pure-Python extractive summarizer (English only -- these are
# English-language sites, so no language detection is needed here)
# ===========================================================================
_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "is", "are", "was", "were", "be",
    "been", "being", "to", "of", "in", "on", "for", "with", "that", "this",
    "it", "as", "at", "by", "from", "we", "you", "i", "they", "he", "she",
    "its", "their", "our", "your", "so", "not", "do", "does", "did", "have",
    "has", "had", "will", "would", "can", "could", "just", "about", "if",
    "then", "than", "there", "here", "what", "which", "who", "when", "while",
    "these", "those", "such", "also", "into", "more", "most", "some", "any",
    "all", "each", "other", "over", "under", "after", "before", "between",
}

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_WORD_RE = re.compile(r"[A-Za-z']+")

# Common abbreviations that end in a period but are NOT sentence
# boundaries -- "Dr." shows up constantly on this particular site
# ("Dr. Weil recommends...") and would otherwise get mis-split into an
# orphan "Dr." fragment, silently dropping the honorific from summaries.
_ABBREVIATIONS = (
    "dr", "mr", "mrs", "ms", "prof", "sr", "jr", "st", "vs",
    "etc", "e.g", "i.e", "fig", "no",
)


def _protect_abbreviations(text: str) -> str:
    """Replace the space after a known abbreviation with a sentinel byte
    so the sentence splitter (which only looks for whitespace) skips it."""
    for abbr in _ABBREVIATIONS:
        text = re.sub(
            rf"\b({re.escape(abbr)})\.\s+",
            lambda m: f"{m.group(1)}.\x00",
            text,
            flags=re.IGNORECASE,
        )
    return text


def _split_sentences(text: str) -> List[str]:
    protected = _protect_abbreviations(text.strip())
    parts = _SENTENCE_SPLIT_RE.split(protected)
    return [p.replace("\x00", " ").strip() for p in parts if p.strip()]


def _tokenize_words(text: str) -> List[str]:
    return [
        w.lower() for w in _WORD_RE.findall(text)
        if w.lower() not in _STOPWORDS and len(w) > 2
    ]


def summarize_article(text: str, max_chars: int = 2500) -> str:
    """
    Extractive summary with plain Python: score each sentence by the
    frequency of its (non-stopword) words relative to the whole article,
    with a small bonus for the opening sentences (articles tend to state
    their point up front), then keep the most relevant sentences in original
    order up to the character budget.
    """
    text = (text or "").strip()
    if not text:
        return ""

    sentences = _split_sentences(text)
    if len(text) <= max_chars:
        return " ".join(sentences)

    freq: Dict[str, int] = {}
    for w in _tokenize_words(text):
        freq[w] = freq.get(w, 0) + 1
    if not freq:
        return sentences[0][:max_chars]

    max_freq = max(freq.values())
    for w in freq:
        freq[w] = freq[w] / max_freq

    scored = []
    for idx, sent in enumerate(sentences):
        words = _tokenize_words(sent)
        score = (sum(freq.get(w, 0.0) for w in words) / len(words)) if words else 0.0
        if idx < 2:
            score *= 1.15  # lede bias
        scored.append((idx, score, sent))

    selected = []
    length = 0
    for idx, _, sentence in sorted(
        scored, key=lambda item: item[1], reverse=True
    ):
        separator = 1 if selected else 0
        remaining = max_chars - length - separator
        if len(sentence) <= remaining:
            selected.append((idx, sentence))
            length += len(sentence) + separator
        elif remaining >= 80:
            excerpt = sentence[:remaining].rstrip()
            recent_space = excerpt.rfind(" ", max(0, len(excerpt) - 80))
            if recent_space > 0:
                excerpt = excerpt[:recent_space]
            excerpt = excerpt.rstrip(" ,;:")
            if excerpt:
                selected.append((idx, excerpt + "..."))
            break

    if not selected:
        return sentences[0][:max_chars]
    return " ".join(sentence for _, sentence in sorted(selected))


class DrWeilBasePlugin:
    """Shared HTML-scraping logic for all DrWeil.com blog feeds."""

    name: str = "drweil_base"
    url: str = ""
    title: str = ""
    description: str = ""
    language: str = "en"
    categories: List[str] = []
    max_items: int = 50

    ITEM_SELECTOR = (
        'article[itemtype="http://schema.org/BlogPosting"]'
        ':not(.article-list-small)'
    )
    MAX_PAGES = 6
    PAGE_DELAY = 1.5

    # Full-text extraction settings. Can be overridden per-subclass if a
    # particular feed should skip the extra per-article fetch.
    FETCH_FULL_TEXT = True
    FULLTEXT_DELAY = 0.2
    FULLTEXT_WORKERS = 6
    SUMMARY_CHARS = 2500

    def get_items(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        seen: set = set()

        for page in range(1, self.MAX_PAGES + 1):
            if len(items) >= self.max_items:
                break

            page_url = self.url if page == 1 else urljoin(
                self.url, f"page/{page}/")
            print(f"[{self.name}] page {page}: {page_url}")

            html = _fetch_html(page_url)
            if not html:
                print(f"[{self.name}] all methods failed — stopping")
                break

            soup = BeautifulSoup(html, "lxml")
            elements = soup.select(self.ITEM_SELECTOR)
            if not elements:
                print(f"[{self.name}] no articles on page {page} — stopping")
                break

            new = 0
            for el in elements:
                item = self._parse_article(el)
                if not item or item["link"] in seen:
                    continue
                seen.add(item["link"])
                items.append(item)
                new += 1
                if len(items) >= self.max_items:
                    break

            print(f"[{self.name}] page {page}: +{new} (total {len(items)})")

            if new == 0:
                break
            if page < self.MAX_PAGES:
                time.sleep(self.PAGE_DELAY)

        # Batch-fetch full article text concurrently instead of serially.
        # This is the dominant cost (up to max_items network fetches per
        # plugin), so parallelizing it is the single biggest win.
        if self.FETCH_FULL_TEXT:
            self._fetch_full_text_batch(items)

        return items

    def _fetch_full_text_batch(self, items: List[Dict[str, Any]]) -> None:
        """Fetch full article text for many items concurrently.

        Each item's ``link`` is fetched via ``_fetch_full_article`` (which
        consults the shared article cache first), and the resulting summary
        / content are written back onto the item dicts in place.
        """
        if not items:
            return

        links = [item["link"] for item in items if item.get("link")]
        if not links:
            return

        results: Dict[str, tuple[Optional[str], Optional[str]]] = {}
        workers = max(1, min(self.FULLTEXT_WORKERS, len(links)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(self._fetch_full_article, link): link
                for link in links
            }
            for fut in as_completed(futures):
                link = futures[fut]
                try:
                    results[link] = fut.result()
                except Exception as e:
                    print(f"[{self.name}] full-text worker error on {link}: {e}")
                    results[link] = (None, None)

        for item in items:
            link = item.get("link")
            if not link:
                continue
            summary, content = results.get(link, (None, None))
            if summary:
                item["description"] = summary
            item["content"] = content

    def _parse_article(self, el) -> Optional[Dict[str, Any]]:
        title_a = el.select_one("h2.featured-title a, h4.article-title a")
        if not title_a:
            return None

        title = title_a.get_text(strip=True)
        href = title_a.get("href")
        if not title or not href:
            return None

        link = urljoin(self.url, href)

        image = None
        img = el.select_one("a.image img")
        if img:
            src = img.get("src") or img.get(
                "data-src") or img.get("data-lazy-src")
            if src:
                image = urljoin(self.url, src)

        description = ""
        desc_el = el.select_one(".excerpt")
        if desc_el:
            description = desc_el.get_text(strip=True)

        pub_date = datetime.now(timezone.utc)
        date_meta = el.select_one("meta[itemprop='datePublished']")
        if date_meta and date_meta.get("content"):
            pub_date = self.parse_date(date_meta["content"])

        tags: List[str] = []
        slug = el.select_one("a.slug")
        if slug:
            t = slug.get_text(strip=True)
            if t:
                tags.append(t)
        all_categories = list(dict.fromkeys(self.categories + tags))

        author = "Dr. Weil"
        author_meta = el.select_one(
            "[itemprop='author'] meta[itemprop='name']")
        if author_meta and author_meta.get("content"):
            author = author_meta["content"].strip() or author

        enclosures: List[Dict[str, Any]] = []
        if image:
            enclosures.append({
                "url": image,
                "type": self._image_mime(image),
                "length": 0,
                "title": "Cover image",
            })

        # Full text is fetched in bulk by _fetch_full_text_batch() after all
        # listing pages are parsed, so the per-article network cost is paid
        # concurrently rather than serially inside this loop.
        content: Optional[str] = None

        return {
            "title":       title,
            "link":        link,
            "description": description or title,
            "content":     content,
            "pubDate":     pub_date,
            "author":      author,
            "guid":        link,
            "categories":  all_categories,
            "image":       image,
            "enclosures":  enclosures,
            "extra":       {},
        }

    def _fetch_full_article(self, link: str) -> tuple[Optional[str], Optional[str]]:
        """
        Visit the article's own page, pull the full body, and return
        (summary, content_html). Either element may be None if the fetch
        or extraction failed -- callers should keep their existing
        listing-page excerpt as a fallback in that case.

        Results are cached in the module-level _ARTICLE_TEXT_CACHE so the
        four DrWeil plugins share one fetch per article across runs.
        """
        with _ARTICLE_CACHE_LOCK:
            if link in _ARTICLE_TEXT_CACHE:
                return _ARTICLE_TEXT_CACHE[link]

        summary: Optional[str] = None
        content_html: Optional[str] = None
        try:
            html = _fetch_html(link)
            if html:
                extracted = _extract_full_article(html)
                if extracted:
                    content_html = extracted["html"]
                    summary = summarize_article(
                        extracted["text"], max_chars=self.SUMMARY_CHARS
                    )
                else:
                    print(f"[{self.name}] no article body found on {link}")
            else:
                print(f"[{self.name}] full-text fetch failed for {link}")
        except Exception as e:
            print(f"[{self.name}] full-text extraction error on {link}: {e}")
        finally:
            # Be a polite crawler: one extra request per article on top of
            # the listing-page requests, so pace it the same way.
            time.sleep(self.FULLTEXT_DELAY)

        with _ARTICLE_CACHE_LOCK:
            _ARTICLE_TEXT_CACHE[link] = (summary, content_html)
            _save_article_cache()
        return summary, content_html

    @staticmethod
    def _image_mime(url: str) -> str:
        lowered = url.lower().split("?")[0]
        if lowered.endswith(".png"):
            return "image/png"
        if lowered.endswith(".webp"):
            return "image/webp"
        if lowered.endswith(".gif"):
            return "image/gif"
        return "image/jpeg"

    def parse_date(self, text: str) -> datetime:
        text = text.strip()
        for fmt in (
            "%B %d, %Y",
            "%b %d, %Y",
            "%Y-%m-%dT%H:%M:%S%z",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
        ):
            try:
                dt = datetime.strptime(text, fmt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except ValueError:
                continue
        return datetime.now(timezone.utc)


# ---- Module-load hook: restore cached cf session + article cache ----
_load_article_cache()
_load_cf_session()


def run_interactive_test(plugin: "DrWeilBasePlugin", limit: int = 3) -> None:
    print("=" * 72)
    print(f"Interactive Test – {type(plugin).__name__}")
    print("=" * 72)
    print(f"Plugin         : {plugin.name}")
    print(f"URL            : {plugin.url}")
    print(f"Categories     : {plugin.categories}")
    print(f"Full-text      : {'on' if plugin.FETCH_FULL_TEXT else 'off'}")
    print(f"Methods        : {len(antibot_bypass.METHODS)}")
    print("-" * 72)

    try:
        items = plugin.get_items()
    except Exception as e:
        import traceback
        print(f"\n❌ Error: {e}")
        traceback.print_exc()
        return

    print(f"\n✅ Extracted {len(items)} items\n")
    if not items:
        return

    for idx, item in enumerate(items[:limit], start=1):
        print(
            f"─── Article #{idx} ──────────────────────────────────────────────")
        print(f"Title       : {item.get('title')}")
        print(f"Link        : {item.get('link')}")
        print(f"Date        : {item.get('pubDate')}")
        print(f"Author      : {item.get('author')}")
        print(f"Categories  : {item.get('categories')}")
        print(f"Image       : {item.get('image')}")
        content = item.get("content") or ""
        print(f"Full text   : {len(content)} chars"
              + (" (extracted)" if content else " (not available, used excerpt)"))
        desc = item.get("description") or ""
        if len(desc) > 200:
            desc = desc[:200] + " ..."
        print(f"Description : {desc}\n")

    print("=" * 72)
    print(f"Test finished. (Showing first {min(limit, len(items))} items)")
    print("=" * 72)
