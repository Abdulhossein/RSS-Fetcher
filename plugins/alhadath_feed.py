#!/usr/bin/env python3
"""
plugins/alhadath_feed.py
------------------------
Al Hadath (الحدث) -- latest news with full-text 3-paragraph summaries.
https://www.alhadath.net/archive

hdth.tv is only Al Hadath's link shortener (the short links in their
Telegram posts); the articles themselves live on alhadath.net, which
has no official RSS feed. This plugin reads the chronological
/archive listing (10 items/page, ?pageNo=N), opens each article page,
extracts the FULL body text, and condenses it extractively into
exactly three paragraphs that cover the beginning, middle and end of
the article -- not just the first three paragraphs, which are usually
only the introduction. The same 3-paragraph summary goes into both
``description`` (plain text) and ``content`` (HTML <p> paragraphs),
so downstream consumers (e.g. a news bot) get a usable text either
way. Short articles are passed through whole.

Summarization is extractive and offline (sentence scoring by word
frequency / position / numbers / quotes, with per-third coverage):
no AI API, no cost, deterministic, and the Arabic wording stays the
site's own.

Note on access: alhadath.net sits behind Cloudflare (Turnstile on
first hit in a browser). Fetching therefore goes through the same
curl_cffi -> antibot_bypass -> requests chain as the other plugins,
and challenge pages are detected and treated as failures. If an
article page cannot be fetched, the item falls back to the archive
card's title + lead line instead of being dropped.

Interactive test:
    python plugins/alhadath_feed.py           # latest items
    python plugins/alhadath_feed.py 5         # only 5 items
"""

from __future__ import annotations

import html as _html
import math
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# BasePlugin fallback (standalone import, same as every other plugin here)
# ---------------------------------------------------------------------------
try:
    from rss_fetcher import BasePlugin
except ImportError:
    from abc import ABC, abstractmethod

    class BasePlugin(ABC):
        name: str = "unnamed"
        url: str = ""
        title: str = ""
        description: str = ""
        language: str = "en"
        categories: List[str] = []
        aggregate_categories: List[str] = []
        max_items: int = 100
        headers: Dict[str, str] = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        }

        def fetch_html(self) -> str:
            raise NotImplementedError("This plugin uses _http_get()")

        @abstractmethod
        def get_items(self) -> List[Dict[str, Any]]:
            ...


# ---------------------------------------------------------------------------
# HTTP backend: curl_cffi > antibot_bypass > requests (same as aibase_news)
# ---------------------------------------------------------------------------
import requests as _requests

try:
    from curl_cffi import requests as _curl_requests
    _HAS_CURL_CFFI = True
except ImportError:
    _HAS_CURL_CFFI = False

try:
    import antibot_bypass as _antibot
    _HAS_ANTIBOT = True
except ImportError:
    _HAS_ANTIBOT = False

_IMPERSONATE = "chrome124"

_CHALLENGE_MARKERS = (
    "challenges.cloudflare.com",
    "cf-turnstile",
    "just a moment",
    "attention required",
    "verify you are human",
)


def _looks_like_challenge(html: str) -> bool:
    low = (html or "")[:20000].lower()
    if any(marker in low for marker in _CHALLENGE_MARKERS):
        # A real article page can embed third-party scripts, but it
        # always carries substantial Arabic body text; a challenge
        # interstitial does not.
        arabic = sum(1 for ch in html if "\u0600" <= ch <= "\u06ff")
        return arabic < 500
    return False


def _http_get(url: str, headers: Dict[str, str], timeout: int = 25) -> str:
    if _HAS_CURL_CFFI:
        try:
            resp = _curl_requests.get(
                url, headers=headers, timeout=timeout,
                impersonate=_IMPERSONATE,
            )
            if (resp.status_code == 200 and len(resp.text) > 500
                    and not _looks_like_challenge(resp.text)):
                return resp.text
            print(f"[alhadath] curl_cffi status={resp.status_code} "
                  f"challenge={_looks_like_challenge(resp.text)}")
        except Exception as e:
            print(f"[alhadath] curl_cffi failed: {e}")

    if _HAS_ANTIBOT:
        try:
            html = _antibot.get_html(url)
            if html and len(html) > 500 and not _looks_like_challenge(html):
                return html
            if html:
                print("[alhadath] antibot_bypass returned a challenge page")
        except Exception as e:
            print(f"[alhadath] antibot_bypass failed: {e}")

    resp = _requests.get(url, headers=headers, timeout=timeout)
    resp.raise_for_status()
    if _looks_like_challenge(resp.text):
        raise RuntimeError(f"Cloudflare challenge page for {url}")
    return resp.text


# ---------------------------------------------------------------------------
# Arabic date parsing: نشر في: 20 ديسمبر ,2026: 11:02 ص GST  (GST = UTC+4)
# ---------------------------------------------------------------------------
_AR_MONTHS = {
    "يناير": 1, "فبراير": 2, "مارس": 3, "أبريل": 4, "ابريل": 4,
    "مايو": 5, "يونيو": 6, "يوليو": 7, "أغسطس": 8, "اغسطس": 8,
    "سبتمبر": 9, "أكتوبر": 10, "اكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12,
    # Levantine month names, just in case the format changes
    "كانون الثاني": 1, "شباط": 2, "آذار": 3, "نيسان": 4, "أيار": 5,
    "حزيران": 6, "تموز": 7, "آب": 8, "أيلول": 9, "تشرين الأول": 10,
    "تشرين الثاني": 11, "كانون الأول": 12,
}
_GST = timezone(timedelta(hours=4))
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def parse_arabic_date(text: str) -> Optional[datetime]:
    """Parse '20 ديسمبر ,2026: 11:02 ص GST' style dates to aware UTC."""
    if not text:
        return None
    text = text.translate(_AR_DIGITS)
    month_alt = "|".join(sorted(_AR_MONTHS, key=len, reverse=True))
    m = re.search(
        r"(\d{1,2})\s+(" + month_alt + r")\s*,?\s*(\d{4})"
        r"(?:\s*[:،,]?\s*(\d{1,2}):(\d{2})\s*(ص|م|صباحا|صباحاً|مساء|مساءً)?)?",
        text,
    )
    if not m:
        return None
    day, month_name, year = int(m.group(1)), m.group(2), int(m.group(3))
    hour = int(m.group(4)) if m.group(4) else 0
    minute = int(m.group(5)) if m.group(5) else 0
    ampm = m.group(6) or ""
    if ampm.startswith("م") and hour < 12:      # م = PM
        hour += 12
    elif ampm.startswith("ص") and hour == 12:   # ص = AM
        hour = 0
    try:
        return datetime(year, _AR_MONTHS[month_name], day, hour, minute,
                        tzinfo=_GST).astimezone(timezone.utc)
    except ValueError:
        return None


def _date_from_url(url: str) -> Optional[datetime]:
    m = re.search(r"/(\d{4})/(\d{2})/(\d{2})/", url or "")
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                        tzinfo=_GST).astimezone(timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Extractive summarizer: full text -> exactly 3 paragraphs
# ---------------------------------------------------------------------------
_AR_STOPWORDS = {
    "في", "من", "إلى", "الى", "على", "أن", "ان", "إن", "ما", "لا", "لم",
    "لن", "هو", "هي", "كان", "كانت", "يكون", "تكون", "مع", "عن", "بعد",
    "قبل", "عند", "لدى", "بين", "غير", "أي", "كل", "هذا", "هذه", "ذلك",
    "تلك", "التي", "الذي", "الذين", "وقد", "قد", "لقد", "أو", "ثم", "بل",
    "لكن", "حتى", "إذا", "اذا", "لو", "كي", "ذو", "ذات", "نحو", "لدى",
    "أمام", "خلف", "دون", "عبر", "ضمن", "وفق", "لدى", "أيضا", "أيضاً",
    "كما", "مما", "فيما", "بينما", "حيث", "إذ", "اذ", "لما", "عما",
    "له", "لها", "لهم", "به", "بها", "بهم", "فيه", "فيها", "منه", "منها",
    "عليه", "عليها", "إليه", "إليها", "معه", "معها", "نفسه", "نفسها",
    "يتم", "تم", "جرى", "أصبح", "بات", "ظل", "ما زال", "لا يزال",
    "وقال", "قالت", "وأضاف", "أضافت", "وأوضح", "وأشارت", "وأشار",
    "يوم", "أمس", "اليوم", "غدا", "غداً",
}
_DIACRITICS = re.compile(r"[\u064b-\u0652\u0670]")
_WORD_RE = re.compile(r"[\u0600-\u06ffA-Za-z0-9]+")
_SENTENCE_SPLIT = re.compile(r"(?<=[.؟!؛…])\s+|\n+")


def _normalize_word(word: str) -> str:
    word = _DIACRITICS.sub("", word)
    word = (word.replace("إ", "ا").replace("أ", "ا").replace("آ", "ا")
            .replace("ى", "ي").replace("ة", "ه").replace("ؤ", "و")
            .replace("ئ", "ي"))
    if word.startswith("ال") and len(word) > 4:
        word = word[2:]
    return word


def split_sentences(text: str) -> List[str]:
    parts = _SENTENCE_SPLIT.split(text or "")
    return [re.sub(r"\s+", " ", p).strip() for p in parts
            if len(p.strip()) >= 25]


def _sentence_scores(sentences: List[str]) -> List[float]:
    freq: Counter = Counter()
    sent_words: List[List[str]] = []
    for sent in sentences:
        words = [_normalize_word(w) for w in _WORD_RE.findall(sent)]
        words = [w for w in words if len(w) > 2 and w not in _AR_STOPWORDS]
        sent_words.append(words)
        freq.update(set(words))  # document frequency within the article
    if not freq:
        return [0.0] * len(sentences)
    top = max(freq.values())

    scores = []
    n = len(sentences)
    for i, (sent, words) in enumerate(zip(sentences, sent_words)):
        if not words:
            scores.append(0.0)
            continue
        score = sum(freq[w] / top for w in words) / math.sqrt(len(words))
        # Position: lead sentences matter, closing sentences often carry
        # the outcome/next step -- mild U-shape, middle relies on content.
        rel = i / max(n - 1, 1)
        score *= 1.0 + 0.45 * max(0.0, 1.0 - rel * 3) \
            + 0.2 * max(0.0, rel * 3 - 2)
        if re.search(r"\d", sent):                    # numbers = facts
            score *= 1.25
        if any(q in sent for q in ("«", "»", '"', "قال", "أكد", "أعلن")):
            score *= 1.15
        if len(sent) > 420:                           # unwieldy sentence
            score *= 0.8
        scores.append(score)
    return scores


def _group_three(sentences: List[str]) -> List[str]:
    """Group ordered sentences into exactly 3 paragraphs (when possible)."""
    if len(sentences) <= 3:
        return [" ".join(sentences)] if sentences else []
    # Split by cumulative length into thirds so paragraphs stay balanced.
    total = sum(len(s) for s in sentences)
    paras: List[List[str]] = [[], [], []]
    acc = 0
    for sent in sentences:
        idx = min(2, int(acc / max(total, 1) * 3))
        # never leave a later paragraph empty if sentences remain
        paras[idx].append(sent)
        acc += len(sent)
    # Repair empty middle/last paragraph by moving boundary sentences.
    for i in (1, 2):
        if not paras[i] and len(paras[i - 1]) > 1:
            paras[i].insert(0, paras[i - 1].pop())
    return [" ".join(p) for p in paras if p]


def summarize_three_paragraphs(
    paragraphs: List[str],
    target_chars: int = 1250,
    short_chars: int = 900,
) -> List[str]:
    """Condense full article paragraphs into exactly 3 summary paragraphs.

    Sentences are scored over the WHOLE text and selected with coverage
    of the beginning/middle/end thirds, then restored to original order.
    Short articles (<= short_chars or <= 6 sentences) pass through whole,
    regrouped into up to three paragraphs.
    """
    clean = [re.sub(r"\s+", " ", p).strip() for p in paragraphs if p.strip()]
    if not clean:
        return []
    full = "\n".join(clean)
    sentences = split_sentences(full)
    if len(full) <= short_chars or len(sentences) <= 6:
        if len(clean) == 3:
            return clean
        return _group_three(sentences) or clean

    scores = _sentence_scores(sentences)
    n = len(sentences)
    thirds = [(0, n // 3), (n // 3, 2 * n // 3), (2 * n // 3, n)]
    selected: set = set()
    # Guarantee coverage: best 2 sentences of each third first.
    for lo, hi in thirds:
        ranked = sorted(range(lo, hi), key=lambda i: -scores[i])
        for i in ranked[:2]:
            selected.add(i)
    # Then fill by global score until the character budget is reached.
    used = sum(len(sentences[i]) for i in selected)
    for i in sorted(range(n), key=lambda i: -scores[i]):
        if used >= target_chars:
            break
        if i not in selected and used + len(sentences[i]) <= target_chars + 250:
            selected.add(i)
            used += len(sentences[i])

    ordered = [sentences[i] for i in sorted(selected)]
    return _group_three(ordered)


# ---------------------------------------------------------------------------
# Archive + article parsing
# ---------------------------------------------------------------------------
BASE_URL = "https://www.alhadath.net"
ARCHIVE_URL = BASE_URL + "/archive"
_ARTICLE_LINK_RE = re.compile(r"/\d{4}/\d{2}/\d{2}/[^/?#]+")
_STRIP_SELECTORS = (
    "script, style, nav, header, footer, aside, form, figure, video, "
    "iframe, blockquote.twitter-tweet, "
    "[class*='related'], [class*='share'], [class*='social'], "
    "[class*='embed'], [class*='video'], [class*='recommend'], "
    "[class*='newsletter'], [class*='tags'], [id*='related']"
)
_BOILERPLATE_MARKERS = (
    "موضوع يهمك", "اقرأ أيضا", "اقرأ أيضاً", "المصدر:", "نشر في:",
    "تابعونا", "اشترك", "حمّل التطبيق", "حمل التطبيق",
)


def parse_archive(html: str, base: str = BASE_URL) -> List[Dict[str, str]]:
    """Article cards from an /archive page, newest first, deduped."""
    soup = BeautifulSoup(html, "lxml")
    items: List[Dict[str, str]] = []
    seen: set = set()
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"].strip())
        parsed = urlparse(href)
        if "alhadath.net" not in parsed.netloc:
            continue
        if not _ARTICLE_LINK_RE.search(parsed.path):
            continue
        link = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        if link in seen:
            continue
        seen.add(link)
        title = ""
        img = a.find("img")
        if img is not None:
            title = (img.get("alt") or "").strip()
        if not title:
            title = a.get_text(" ", strip=True)
        # Lead line usually sits in a sibling/parent card element.
        lead = ""
        card = a.parent
        for _ in range(3):
            if card is None:
                break
            for el in card.find_all(["p", "span"], recursive=True):
                text = el.get_text(" ", strip=True)
                if len(text) > 30 and text != title:
                    lead = text
                    break
            if lead:
                break
            card = card.parent
        items.append({"link": link, "title": title, "lead": lead})
    return items


def parse_article(html: str, url: str) -> Dict[str, Any]:
    """Title, lead, body paragraphs, date, image, tags from an article page."""
    soup = BeautifulSoup(html, "lxml")

    def _meta(prop: str) -> str:
        tag = soup.find("meta", attrs={"property": prop}) or soup.find(
            "meta", attrs={"name": prop})
        return (tag.get("content") or "").strip() if tag else ""

    h1 = soup.find("h1")
    title = (h1.get_text(" ", strip=True) if h1 else "") or _meta("og:title")
    image = _meta("og:image")

    article = soup.find("article") or soup.find("main") or soup.body
    lead = ""
    paragraphs: List[str] = []
    if article is not None:
        for el in article.select(_STRIP_SELECTORS):
            el.decompose()
        h2 = article.find("h2")
        if h2 is not None:
            lead = h2.get_text(" ", strip=True)
        for p in article.find_all("p"):
            text = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
            if len(text) < 40:
                continue
            if any(marker in text for marker in _BOILERPLATE_MARKERS):
                continue
            # Link-heavy paragraphs are navigation/related inserts.
            link_text = "".join(a.get_text(" ", strip=True)
                                for a in p.find_all("a"))
            if len(link_text) > 0.6 * len(text):
                continue
            if text == lead or text == title:
                continue
            paragraphs.append(text)
        if not image:
            img = article.find("img")
            if img is not None:
                image = urljoin(url, img.get("src") or "")

    page_text = soup.get_text(" ", strip=True)
    pub = parse_arabic_date(page_text) or _date_from_url(url)

    tags: List[str] = []
    for a in soup.find_all("a", href=True):
        if "/tags/" in a["href"] or "tag" in " ".join(a.get("class") or []):
            tag = a.get_text(" ", strip=True)
            if tag and len(tag) <= 40 and tag not in tags:
                tags.append(tag)

    return {
        "title": title,
        "lead": lead or _meta("og:description"),
        "paragraphs": paragraphs,
        "pubDate": pub,
        "image": image or None,
        "tags": tags[:8],
    }


# ---------------------------------------------------------------------------
# Plugin
# ---------------------------------------------------------------------------
class AlHadathPlugin(BasePlugin):
    """Al Hadath latest news, full text summarized into 3 paragraphs."""

    name = "alhadath"
    url = ARCHIVE_URL
    title = "الحدث — آخر الأخبار"
    description = (
        "آخر أخبار قناة الحدث مع ملخص من ثلاث فقرات يغطي متن الخبر كاملاً"
    )
    language = "ar"
    categories = ["news"]
    aggregate_categories = ["news"]
    max_items = 30
    # Pipeline gives each plugin ~4 minutes; leave headroom.
    _time_budget = 200
    _delay = 0.7

    def get_items(self) -> List[Dict[str, Any]]:
        started = time.monotonic()
        cards: List[Dict[str, str]] = []
        seen: set = set()
        page = 1
        while len(cards) < self.max_items and page <= 4:
            url = ARCHIVE_URL if page == 1 else f"{ARCHIVE_URL}?pageNo={page}"
            html = _http_get(url, self.headers)
            found = parse_archive(html)
            if not found:
                break
            for card in found:
                if card["link"] not in seen:
                    seen.add(card["link"])
                    cards.append(card)
            page += 1
            if page <= 4 and len(cards) < self.max_items:
                time.sleep(self._delay)
        cards = cards[: self.max_items]
        print(f"[alhadath] {len(cards)} article links from archive")

        items: List[Dict[str, Any]] = []
        for card in cards:
            item = self._build_item(card, started)
            if item:
                items.append(item)
        print(f"[alhadath] built {len(items)} items")
        return items

    def _build_item(self, card: Dict[str, str],
                    started: float) -> Optional[Dict[str, Any]]:
        link = card["link"]
        title = card.get("title") or ""
        lead = card.get("lead") or ""
        summary_paras: List[str] = []
        pub = _date_from_url(link)
        image = None
        tags: List[str] = []

        if time.monotonic() - started < self._time_budget:
            try:
                time.sleep(self._delay)
                html = _http_get(link, self.headers)
                art = parse_article(html, link)
                title = art["title"] or title
                lead = art["lead"] or lead
                pub = art["pubDate"] or pub
                image = art["image"]
                tags = art["tags"]
                body = list(art["paragraphs"])
                # The H2 lead is the article's own summary line; let it
                # compete in scoring so its facts are not lost.
                if lead and not any(lead[:60] in p for p in body):
                    body.insert(0, lead)
                summary_paras = summarize_three_paragraphs(body)
            except Exception as e:
                print(f"[alhadath] article fetch failed {link}: {e}")

        if not summary_paras:
            # Graceful fallback: archive lead (better than dropping).
            summary_paras = [lead] if lead else []
        if not title:
            return None

        description = "\n\n".join(summary_paras)
        content = "".join(f"<p>{_html.escape(p)}</p>" for p in summary_paras)
        return {
            "title": title,
            "link": link,
            "description": description or None,
            "content": content or None,
            "pubDate": pub,
            "categories": ["news"] + tags,
            "feed_categories": ["news"],
            "image": image,
            "guid": link,
        }


if __name__ == "__main__":
    import sys

    plugin = AlHadathPlugin()
    if len(sys.argv) > 1 and sys.argv[1].isdigit():
        plugin.max_items = int(sys.argv[1])
    for it in plugin.get_items():
        print("=" * 70)
        print(it["title"])
        print(it["link"], "|", it["pubDate"])
        print(it["description"] or "(no summary)")
