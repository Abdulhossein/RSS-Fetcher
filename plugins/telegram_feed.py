#!/usr/bin/env python3
"""
plugins/telegram_feed.py
-------------------------
Telegram public channels -> RSS, via the public "t.me/s/<channel>" preview
page. No login, no bot token, no api_id/api_hash -- this is the same
server-rendered page Telegram itself shows to search-engine crawlers and
to anyone who clicks "Preview channel" in a browser.

This only works for PUBLIC channels (ones with an @username). Private /
invite-only channels (t.me/+... links) cannot be read this way -- that's
a deliberate Telegram restriction, not a limitation of this plugin, and
no amount of scraping trickery gets around it without actually logging in.

How the preview page works:
    https://t.me/s/<username>            latest ~20-30 messages
    https://t.me/s/<username>?before=ID  the page of messages just before
                                          message ID (older) -- used here
                                          to paginate back until max_items
                                          is reached.
Each message is a `<div class="tgme_widget_message" data-post="user/ID">`
containing (among other things) a `.tgme_widget_message_text` with the
caption/body, and a `.tgme_widget_message_date` anchor wrapping a
`<time datetime="...">` that gives both the permalink and the ISO
timestamp in one place.

Batch config: plugins/telegram.txt, the exact same `category { links }`
format as youtube.txt (see _parse_telegram_txt below). rss_fetcher.py
instantiates this plugin with no arguments, so that source-less instance
runs in batch mode: read every channel listed in telegram.txt and fetch
them all into one combined sites/telegram.xml, each post tagged with its
block's categories plus the channel's own username.

Interactive test:
    python plugins/telegram_feed.py <channel_username_or_link>
    python plugins/telegram_feed.py              # batch mode via telegram.txt
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# BasePlugin fallback (so this file can be imported/run standalone, outside
# the full rss_fetcher.py pipeline, the same way every other plugin here does)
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

        def parse_date(self, text: str) -> datetime:
            return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# HTTP backend: curl_cffi > antibot_bypass > requests (same house style as
# the other scraping plugins in this repo, e.g. aibase_daily.py)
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


def _http_get(url: str, headers: Dict[str, str], timeout: int = 20) -> Optional[str]:
    if _HAS_CURL_CFFI:
        try:
            resp = _curl_requests.get(
                url, headers=headers, timeout=timeout, impersonate=_IMPERSONATE,
            )
            if resp.status_code == 200 and len(resp.text) > 300:
                return resp.text
            print(f"[telegram_feed] curl_cffi status={resp.status_code}")
        except Exception as e:
            print(f"[telegram_feed] curl_cffi failed: {e}")

    if _HAS_ANTIBOT:
        try:
            html = _antibot.get_html(url)
            if html and len(html) > 300:
                return html
        except Exception as e:
            print(f"[telegram_feed] antibot_bypass failed: {e}")

    try:
        resp = _requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code == 200 and len(resp.text) > 300:
            return resp.text
        print(f"[telegram_feed] requests status={resp.status_code}")
    except Exception as e:
        print(f"[telegram_feed] requests failed: {e}")
    return None


# ---------------------------------------------------------------------------
# Channel name handling
# ---------------------------------------------------------------------------
# Telegram usernames: 5-32 chars, letters/digits/underscore, can't start
# with a digit -- but we're lenient here (3-64, optional leading digit)
# since this only gates "does this look vaguely like a username", not
# full Telegram validation; a bad value just fails the HTTP fetch later.
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,64}$")


def _extract_username(raw: str) -> Optional[str]:
    """
    Accepts any of: "channelname", "@channelname", "t.me/channelname",
    "https://t.me/channelname", "https://t.me/s/channelname". Returns the
    bare username, or None if it doesn't look like a public-channel
    username -- in particular, invite links (t.me/+AbCdEf... or
    t.me/joinchat/...) always return None, since those are private
    channels this plugin fundamentally cannot read without logging in.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.startswith("http://") or raw.startswith("https://"):
        path = urlparse(raw).path.strip("/")
    else:
        path = raw.lstrip("@")
        if path.startswith("t.me/"):
            path = path[len("t.me/"):]
    path = path.strip("/")
    if path.startswith("s/"):
        path = path[2:]
    username = path.split("/")[0] if path else ""
    if not username or username.startswith("+") or username.lower() == "joinchat":
        return None  # invite link -> private channel, can't read without login
    if not _USERNAME_RE.match(username):
        return None
    return username


# ---------------------------------------------------------------------------
# telegram.txt batch config (beside this plugin) -- identical format to
# youtube.txt, so anyone who's already edited that file knows this one too.
# ---------------------------------------------------------------------------
_TGTXT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "telegram.txt")


def _parse_telegram_txt(path: str = _TGTXT_PATH) -> List[Tuple[str, List[str]]]:
    """Parse `category { links... }` blocks from telegram.txt.

    Returns a list of (username, [categories]) tuples; lines outside any
    block fall back to the ["telegram"] category. Lines that don't look
    like a public channel (invite links, malformed usernames) are skipped
    with a warning rather than silently dropped.
    """
    sources: List[Tuple[str, List[str]]] = []
    if not os.path.exists(path):
        return sources

    current_cats: Optional[List[str]] = None
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"^([\w\- ]+?)\s*\{$", line, re.UNICODE)
            if m:
                current_cats = [m.group(1).strip().lower()]
                continue
            if line == "}":
                current_cats = None
                continue
            username = _extract_username(line)
            if username:
                cats = current_cats or ["telegram"]
                sources.append((username, cats))
            else:
                print(f"[telegram_feed] skipping unreadable line in "
                      f"telegram.txt: {line!r} (private/invite links "
                      f"can't be read without logging in)")
    return sources


# ---------------------------------------------------------------------------
# Message parsing
# ---------------------------------------------------------------------------
_BG_URL_RE = re.compile(r"url\((['\"]?)(.*?)\1\)")
_DATA_POST_RE = re.compile(r'data-post="([\w.]+/(\d+))"')


def _bg_image_url(style: Optional[str]) -> Optional[str]:
    if not style:
        return None
    m = _BG_URL_RE.search(style)
    return m.group(2) if m else None


def _text_with_breaks(el) -> str:
    """get_text() but <br> becomes a newline instead of vanishing, so a
    multi-line caption doesn't get squished into one run-on sentence."""
    if el is None:
        return ""
    for br in el.find_all("br"):
        br.replace_with("\n")
    return el.get_text(separator="", strip=False).strip()


def _parse_messages(html: str) -> List[Dict[str, Any]]:
    soup = BeautifulSoup(html, "lxml")
    wraps = soup.select(".tgme_widget_message")

    items: List[Dict[str, Any]] = []
    for wrap in wraps:
        post_id = wrap.get("data-post", "")  # "username/12345"
        msg_id = None
        if post_id and "/" in post_id:
            tail = post_id.rsplit("/", 1)[-1]
            msg_id = int(tail) if tail.isdigit() else None

        date_el = wrap.select_one(".tgme_widget_message_date time")
        link_el = wrap.select_one(".tgme_widget_message_date")
        link = link_el.get("href") if link_el else None
        if not link and post_id:
            link = f"https://t.me/{post_id}"
        if not link:
            continue  # no stable permalink -> can't build a usable item

        pub_date = None
        if date_el and date_el.get("datetime"):
            try:
                pub_date = datetime.fromisoformat(date_el["datetime"])
            except ValueError:
                pub_date = None

        text_el = (wrap.select_one(".tgme_widget_message_text")
                   or wrap.select_one(".js-message_text"))
        text = _text_with_breaks(text_el)

        image = None
        video_url = None
        photo_el = wrap.select_one(".tgme_widget_message_photo_wrap")
        if photo_el:
            image = _bg_image_url(photo_el.get("style"))
        video_el = wrap.select_one("video.tgme_widget_message_video")
        if video_el and video_el.get("src"):
            video_url = video_el["src"]
        if not image:
            thumb_el = wrap.select_one(
                ".tgme_widget_message_video_thumb, "
                ".tgme_widget_message_roundvideo_thumb"
            )
            if thumb_el:
                image = _bg_image_url(thumb_el.get("style"))

        if text:
            first_line = text.splitlines()[0].strip()
            title = (first_line[:120] + "…") if len(first_line) > 120 else first_line
        else:
            first_line = ""
            title = ""
        if not title:
            if video_url:
                title = "[Video post]"
            elif image:
                title = "[Photo post]"
            else:
                title = f"Post {msg_id}" if msg_id else "Telegram post"

        enclosures: List[Dict[str, Any]] = []
        if video_url:
            enclosures.append(
                {"url": video_url, "type": "video/mp4", "length": 0})
        if image:
            enclosures.append(
                {"url": image, "type": "image/jpeg", "length": 0})

        items.append({
            "title": title,
            "link": link,
            "description": text or title,
            "content": text or None,
            "pubDate": pub_date,
            "guid": link,
            "image": image,
            "enclosures": enclosures,
            "_msg_id": msg_id,
        })

    if not items:
        # Defensive fallback: CSS classes changed under us. Try to at
        # least recover permalinks via a raw regex over data-post, so a
        # markup tweak degrades to "bare links, no text" instead of
        # silently producing zero items run after run.
        seen_ids = set()
        for m in _DATA_POST_RE.finditer(html):
            post_id, msg_id_s = m.group(1), m.group(2)
            if post_id in seen_ids:
                continue
            seen_ids.add(post_id)
            items.append({
                "title": f"Post {msg_id_s}",
                "link": f"https://t.me/{post_id}",
                "description": f"https://t.me/{post_id}",
                "content": None,
                "pubDate": None,
                "guid": f"https://t.me/{post_id}",
                "image": None,
                "enclosures": [],
                "_msg_id": int(msg_id_s),
            })
        if items:
            print("[telegram_feed] primary selectors found nothing -- "
                  "used the data-post fallback (titles/text will be "
                  "missing; Telegram's markup may have changed)")

    return items


# ===========================================================================
# Plugin
# ===========================================================================
class TelegramPlugin(BasePlugin):
    """Public Telegram channel(s) -> RSS, no login required."""

    name = "telegram"
    title = "Telegram Channels"
    description = ("Posts from public Telegram channels, fetched without "
                    "login via the t.me/s/ preview page")
    language = "auto"
    categories = ["telegram"]
    # Total cap across ALL channels in telegram.txt. This used to be
    # 50 with each channel also fetching 50, so the first channel
    # filled the whole feed and later channels never appeared.
    max_items = 100
    # Per-channel cap in batch mode.
    PER_CHANNEL_MAX_ITEMS = 50

    # ~20-30 messages per preview page; this safely covers the
    # per-channel cap with room to spare before the per-plugin time
    # budget in rss_fetcher.py would step in anyway.
    MAX_PAGES = 10

    @property
    def aggregate_categories(self) -> List[str]:
        """Block names from telegram.txt (e.g. ["news"]), so
        rss_fetcher lists those category feeds in the README and
        routes items into them via "feed_categories"."""
        if self.source_categories:
            return list(self.source_categories)
        cats: List[str] = []
        for _username, block_cats in _parse_telegram_txt():
            for cat in block_cats:
                if cat not in cats:
                    cats.append(cat)
        return cats

    def __init__(self, channel: Optional[str] = None,
                 max_items: Optional[int] = None,
                 categories: Optional[List[str]] = None):
        # `channel` is optional so rss_fetcher's plugin loader can
        # instantiate the class with no arguments (it calls `cls()` to
        # discover plugins). A channel-less instance runs batch mode via
        # telegram.txt; the interactive/batch entry points below pass a
        # channel explicitly when testing a single one.
        self.channel = _extract_username(channel) if channel else None
        self.url = f"https://t.me/s/{self.channel}" if self.channel else ""
        if max_items:
            self.max_items = max_items
        # Extra categories (from a telegram.txt block) merged into every
        # item this instance produces.
        self.source_categories = list(categories or [])

    def get_items(self) -> List[Dict[str, Any]]:
        if not self.channel:
            sources = _parse_telegram_txt()
            if not sources:
                print("[telegram_feed] no channel configured and "
                      "telegram.txt has no entries - nothing to fetch.")
                return []
            print(f"[telegram_feed] batch mode: {len(sources)} channel(s) "
                  f"from telegram.txt")
            all_items: List[Dict[str, Any]] = []
            for username, cats in sources:
                print(f"[telegram_feed] -> @{username}  "
                      f"[category: {', '.join(cats)}]")
                sub = self.__class__(
                    username,
                    max_items=min(self.PER_CHANNEL_MAX_ITEMS,
                                  self.max_items),
                    categories=cats)
                try:
                    all_items.extend(sub.get_items() or [])
                except Exception as e:
                    print(f"[telegram_feed] failed on @{username}: {e}")
                    continue
            if not all_items:
                print("[telegram_feed] batch mode produced no items")
            # Newest first across channels, then the total cap, so no
            # single channel can crowd the others out of the feed.
            all_items.sort(
                key=lambda it: it.get("pubDate")
                or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True,
            )
            return all_items[: self.max_items]

        return self._fetch_channel(self.channel)

    def _fetch_channel(self, username: str) -> List[Dict[str, Any]]:
        collected: List[Dict[str, Any]] = []
        seen_ids: set = set()
        before: Optional[int] = None

        for _page in range(self.MAX_PAGES):
            page_url = f"https://t.me/s/{username}"
            if before is not None:
                page_url += f"?before={before}"

            html = _http_get(page_url, self.headers)
            if not html:
                print(f"[telegram_feed] @{username}: fetch failed, stopping")
                break

            if "tgme_channel_info" not in html and "tgme_widget_message" not in html:
                print(f"[telegram_feed] @{username}: no public preview "
                      f"available (channel may be private/invite-only, "
                      f"or the username doesn't exist)")
                break

            page_items = _parse_messages(html)
            if not page_items:
                break

            new_items = [it for it in page_items
                         if it["_msg_id"] not in seen_ids]
            if not new_items:
                break  # Telegram handed back a page we've already seen

            for it in new_items:
                if it["_msg_id"] is not None:
                    seen_ids.add(it["_msg_id"])
            collected.extend(new_items)

            if len(collected) >= self.max_items:
                break

            ids_this_page = [it["_msg_id"] for it in page_items
                              if it["_msg_id"] is not None]
            if not ids_this_page:
                break
            before = min(ids_this_page)

        # Within one page, Telegram lists oldest-first (chat-style); across
        # pages we fetched oldest-looking pages last. Sort the whole batch
        # newest-first so the RSS feed reads like every other feed here.
        collected.sort(
            key=lambda it: it.get("pubDate")
            or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )

        extra_cats = list(self.source_categories) + [username]
        result = collected[: self.max_items]
        for it in result:
            it["categories"] = extra_cats
            # Route into the telegram.txt block's category feed(s)
            # (e.g. news); the username tag alone must not create a
            # feed, so it is deliberately not included here.
            it["feed_categories"] = list(self.source_categories)
            it.pop("_msg_id", None)
        return result


# ===========================================================================
# Interactive test
# ===========================================================================
if __name__ == "__main__":
    import sys

    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if arg:
        plugin = TelegramPlugin(arg, max_items=15)
    else:
        print("No channel given -- running batch mode via telegram.txt\n"
              "(usage: python telegram_feed.py <channel_username_or_link>)\n")
        plugin = TelegramPlugin()

    result_items = plugin.get_items()
    print(f"\n{len(result_items)} item(s):\n")
    for it in result_items[:15]:
        print(f"- {it['title']}  ({it['link']})")
        if it.get("description"):
            preview = it["description"][:100].replace("\n", " ")
            print(f"    {preview!r}")
