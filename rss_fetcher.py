#!/usr/bin/env python3
"""
rss_fetcher.py
--------------
A complete, self-contained, plugin-based RSS feed generator.

Features:
- Automatic discovery of plugins in the ./plugins/ folder
- Individual feed per site
- Aggregated feeds per category
- Master aggregate feed (all.xml)
- Rich item support (title, link, description, content, author, categories,
  image, enclosures, extra, ...)
- Standards-compliant RSS 2.0 output (dc:creator, multiple categories, guid, etc.)
- Overwrite strategy (keeps latest ~100 items per site)

Usage:
    python rss_fetcher.py
    python rss_fetcher.py --readme-only   # rewrite README tables without fetching

Requirements:
    pip install feedgen requests beautifulsoup4 lxml
"""

from __future__ import annotations

import importlib
import inspect
import os
import pkgutil
import re
import signal
import sys
import time
import traceback
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from collections import defaultdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlparse

import requests
from feedgen.feed import FeedGenerator

# ---------------------------------------------------------------------------
# Paths & limits
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).parent.resolve()
PLUGINS_DIR = BASE_DIR / "plugins"
FEEDS_DIR = BASE_DIR / "feeds"
SITES_DIR = FEEDS_DIR / "sites"
CATEGORIES_DIR = FEEDS_DIR / "categories"

CATEGORY_ITEM_CAP = 400
MASTER_ITEM_CAP = 800
DEFAULT_MAX_ITEMS = 100
FETCH_TIMEOUT = (10, 25)
MAX_FETCH_BYTES = 5 * 1024 * 1024

# Global wall-clock budget for the plugin loop. The workflow runs with
# timeout-minutes: 20; we stop fetching new plugins once this budget is
# spent so the run can still write partial feeds and commit before the
# workflow is killed. 15 minutes leaves ~5 minutes for category/master
# feed building, README update, and the git commit step.
TIME_BUDGET_SECONDS = 15 * 60

# A single plugin (e.g. one that drives a headless browser) must not be able
# to consume the *entire* remaining time budget by itself -- that would starve
# every plugin after it. Cap any one plugin's get_items() call to this many
# seconds (or whatever's left of the overall budget, whichever is smaller).
# SIGALRM only exists on Unix (the GitHub Actions runner is ubuntu-24.04), so
# this degrades to "no per-plugin timeout" rather than crashing on Windows.
PLUGIN_TIMEOUT_SECONDS = int(
    os.environ.get("RSS_FETCHER_PLUGIN_TIMEOUT_SECONDS", str(4 * 60))
)
_HAS_SIGALRM = hasattr(signal, "SIGALRM")


class _PluginTimeoutError(BaseException):
    """
    Deliberately NOT a subclass of Exception (unlike TimeoutError).

    Plugins and their fetch helpers are full of "except Exception as e:
    print(...)" around individual HTTP attempts (by design -- one failed
    request shouldn't kill the whole plugin). If this fired as a normal
    Exception, the SIGALRM could land mid-request and get silently
    swallowed by exactly one of those handlers, logged as if it were a
    network error, and the plugin would then carry on running with no
    timeout left armed -- which is exactly what happened to aibase_daily
    in production ("curl_cffi failed: plugin exceeded its per-plugin time
    budget" followed by the plugin finishing normally, uninterrupted).
    Deriving from BaseException -- the same trick Python itself uses for
    KeyboardInterrupt/SystemExit -- means "except Exception" cannot catch
    it, so it reliably reaches the except _PluginTimeoutError handler in
    run() no matter where inside a plugin the alarm happens to land.
    """
    pass


def _alarm_handler(signum: int, frame: Any) -> None:
    raise _PluginTimeoutError("plugin exceeded its per-plugin time budget")


_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_SAFE_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")
_SAFE_REF = re.compile(r"^[\w./-]+$")

# ---------------------------------------------------------------------------
# Base Plugin
# ---------------------------------------------------------------------------


class BasePlugin(ABC):
    """
    Base class that every plugin should inherit from.

    Required class attributes:
        name, url, title

    Recommended:
        description, language, categories, max_items, headers
    """

    name: str = "unnamed"
    url: str = ""
    title: str = ""
    description: str = ""
    language: str = "en"
    categories: List[str] = []
    # Extra aggregate category feeds this plugin's items may be routed
    # into per-item via the internal "feed_categories" item key (e.g.
    # the block names in telegram.txt / youtube.txt). Declaring them
    # here (or via a property) makes them appear in the README table
    # even before the first item lands in them. Plain RSS category
    # tags do NOT create aggregate feeds.
    aggregate_categories: List[str] = []
    max_items: int = DEFAULT_MAX_ITEMS
    headers: Dict[str, str] = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
    }

    def fetch_html(self) -> str:
        """Download the listing page (HTTP/HTTPS only)."""
        url = (self.url or "").strip()
        if not _is_http_url(url):
            raise ValueError(f"Refusing to fetch non-HTTP URL: {url!r}")
        with requests.get(
            url,
            headers=self.headers,
            timeout=FETCH_TIMEOUT,
            allow_redirects=True,
            stream=True,
        ) as resp:
            resp.raise_for_status()
            # Bound body size so a huge/malicious response cannot exhaust the Action runner.
            raw = resp.raw.read(MAX_FETCH_BYTES + 1, decode_content=True)
            if len(raw) > MAX_FETCH_BYTES:
                raise ValueError(f"Response too large for {url}")
            encoding = resp.encoding or "utf-8"
            return raw.decode(encoding, errors="replace")

    @abstractmethod
    def get_items(self) -> List[Dict[str, Any]]:
        """
        Must return a list of item dictionaries.

        See the full item schema in the design document.
        Minimum required keys: title, link
        """
        ...

    def parse_date(self, text: str) -> datetime:
        """Override this method for site-specific date parsing."""
        return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _is_http_url(value: Any) -> bool:
    try:
        parsed = urlparse(str(value).strip())
    except Exception:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def safe_feed_name(name: str) -> Optional[str]:
    """Return a filename-safe token, or None if it cannot be used as a feed id.

    The result is lowercased so that names differing only by case (e.g.
    "Chinese" vs "chinese") map to the same feed file on case-insensitive
    filesystems instead of colliding.
    """
    text = (name or "").strip().lower()
    if not text or ".." in text or "/" in text or "\\" in text:
        return None
    if _SAFE_NAME.fullmatch(text):
        return text
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip(".-")[:80]
    if slug and _SAFE_NAME.fullmatch(slug) and ".." not in slug:
        return slug
    return None


def _as_str_list(value: Any) -> List[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    try:
        return [str(v) for v in value if v]
    except TypeError:
        return []


def _item_cap(plugin: Any) -> int:
    try:
        cap = int(getattr(plugin, "max_items", DEFAULT_MAX_ITEMS))
    except (TypeError, ValueError):
        cap = DEFAULT_MAX_ITEMS
    return cap if cap > 0 else DEFAULT_MAX_ITEMS


def _aware_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, (int, float)) and value > 0:
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    return None


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _safe_feed_path(directory: Path, name: str) -> Optional[Path]:
    safe = safe_feed_name(name)
    if not safe:
        return None
    directory = directory.resolve()
    path = (directory / f"{safe}.xml").resolve()
    try:
        path.relative_to(directory)
    except ValueError:
        return None
    return path


def _take(items: Iterable[Any], limit: int) -> List[Any]:
    out: List[Any] = []
    for item in items:
        out.append(item)
        if len(out) >= limit:
            break
    return out


def _dedupe_by_link(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    unique: List[Dict[str, Any]] = []
    for item in items:
        link = item.get("link")
        if not link or link in seen:
            continue
        seen.add(link)
        unique.append(item)
    return unique


def _sort_newest_first(
    items: Iterable[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Newest pubDate first; undated items last; stable for equal dates."""
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(
        items,
        key=lambda it: _aware_datetime(it.get("pubDate")) or epoch,
        reverse=True,
    )


def _aggregate_items(
    items: Iterable[Dict[str, Any]], cap: int
) -> List[Dict[str, Any]]:
    """Sort newest-first BEFORE dedupe/cap so the cap keeps the newest
    items instead of whichever plugin happened to run first."""
    return _dedupe_by_link(_sort_newest_first(items))[:cap]


def _item_feed_categories(item: Dict[str, Any]) -> List[str]:
    """Safe aggregate-feed names from the internal "feed_categories" key.

    This is routing metadata only: it is never written to the RSS
    output as-is (the same names normally also appear in the item's
    regular "categories" tags)."""
    out: List[str] = []
    for cat in _as_str_list(item.get("feed_categories")):
        safe = safe_feed_name(cat)
        if safe and safe not in out:
            out.append(safe)
    return out


def _normalize_item(item: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    title = str(item.get("title") or "").strip()
    link = str(item.get("link") or "").strip()
    if not title or not _is_http_url(link):
        return None
    normalized = dict(item)
    normalized["title"] = title
    normalized["link"] = link
    if normalized.get("guid"):
        normalized["guid"] = str(normalized["guid"]).strip()
    normalized["feed_categories"] = _item_feed_categories(normalized)
    return normalized


_RSS_NS = {
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc": "http://purl.org/dc/elements/1.1/",
}


def _load_previous_items(path: Optional[Path]) -> List[Dict[str, Any]]:
    """Read the items back out of a previously-written site feed (sites/*.xml).

    Used so that a plugin which fails or times out on a given run doesn't
    wipe its previous articles out of the category/master feeds -- without
    this, a single transient site outage would make every one of that site's
    past items vanish from all.xml and its categories on that run, even
    though sites/<name>.xml itself is left untouched and still correct.
    """
    if path is None or not path.exists():
        return []
    try:
        tree = ET.parse(path)
    except ET.ParseError:
        return []

    items: List[Dict[str, Any]] = []
    for item_el in tree.getroot().findall("./channel/item"):
        title = (item_el.findtext("title") or "").strip()
        link = (item_el.findtext("link") or "").strip()
        if not title or not _is_http_url(link):
            continue

        pub_date = None
        pub_text = item_el.findtext("pubDate")
        if pub_text:
            try:
                pub_date = parsedate_to_datetime(pub_text)
            except (TypeError, ValueError):
                pub_date = None

        content = item_el.findtext("content:encoded", namespaces=_RSS_NS)
        author = item_el.findtext("author") or item_el.findtext(
            "dc:creator", namespaces=_RSS_NS
        )
        categories = [
            c.text.strip() for c in item_el.findall("category")
            if c.text and c.text.strip()
        ]

        image = None
        enclosures: List[Dict[str, Any]] = []
        for enc_el in item_el.findall("enclosure"):
            url = enc_el.get("url")
            if not url or not _is_http_url(url):
                continue
            etype = enc_el.get("type") or ""
            try:
                length = int(enc_el.get("length") or 0)
            except (TypeError, ValueError):
                length = 0
            enclosures.append({"url": url, "type": etype, "length": length})
            if image is None and etype.startswith("image/"):
                image = url

        guid = item_el.findtext("guid")

        item = _normalize_item({
            "title": title,
            "link": link,
            "description": item_el.findtext("description"),
            "content": content,
            "pubDate": pub_date,
            "author": author,
            "guid": guid,
            "categories": categories,
            "image": image,
            "enclosures": enclosures,
        })
        if item:
            items.append(item)
    return items


def _default_feed_link() -> str:
    repo = os.environ.get("GITHUB_REPOSITORY", "Abdulhossein/RSS-Fetcher")
    if not _SAFE_REPO.fullmatch(repo):
        repo = "Abdulhossein/RSS-Fetcher"
    return f"https://github.com/{repo}"


# ---------------------------------------------------------------------------
# Feed builder
# ---------------------------------------------------------------------------
def build_rss(
    title: str,
    link: str,
    description: str,
    items: List[Dict[str, Any]],
    language: str = "en",
) -> str:
    """Build a standards-compliant RSS 2.0 feed and return it as a string."""
    fg = FeedGenerator()
    fg.title(title)
    fg.link(href=link if _is_http_url(link)
            else _default_feed_link(), rel="alternate")
    fg.description(description or title)
    fg.language(language or "en")
    fg.lastBuildDate(datetime.now(timezone.utc))
    fg.generator("Custom RSS Fetcher")

    dc_ok = False
    try:
        fg.load_extension("dc")
        dc_ok = True
    except Exception:
        pass

    # Newest first in the XML. _add_entry uses order="append" because
    # feedgen prepends by default, which silently reversed every feed
    # to oldest-first (verified live in categories/telegram.xml).
    for item in _sort_newest_first(items):
        try:
            _add_entry(fg, item, dc_ok=dc_ok)
        except Exception as exc:
            print(f"  ⚠ skipped item: {exc}")

    return fg.rss_str(pretty=True).decode("utf-8")


_IMAGE_EXT_MIME = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


def _guess_mime(url: str) -> str:
    """Best-effort MIME type from a URL's extension. Defaults to the most
    common case (JPEG) rather than a wrong/generic type when unknown."""
    path = urlparse(url).path.lower()
    for ext, mime in _IMAGE_EXT_MIME.items():
        if path.endswith(ext):
            return mime
    return "image/jpeg"


def _add_entry(fg: FeedGenerator, item: Dict[str, Any], dc_ok: bool) -> None:
    fe = fg.add_entry(order="append")
    fe.title(item["title"])
    fe.link(href=item["link"])

    guid = item.get("guid") or item["link"]
    fe.guid(guid, permalink=(guid == item["link"]))

    if item.get("description"):
        fe.description(str(item["description"]))

    if item.get("content"):
        fe.content(str(item["content"]), type="CDATA")

    pub = _aware_datetime(item.get("pubDate"))
    if pub is not None:
        fe.pubDate(pub)

    author = item.get("author")
    if author:
        author = str(author)
        fe.author(name=author)
        if dc_ok:
            try:
                fe.dc.dc_creator(author)
            except Exception:
                pass

    for cat in _as_str_list(item.get("categories")):
        fe.category(term=cat)

    enclosure_urls: set = set()
    for enc in item.get("enclosures") or []:
        if not isinstance(enc, dict):
            continue
        url = enc.get("url")
        if not _is_http_url(url):
            continue
        try:
            length = int(enc.get("length") or 0)
        except (TypeError, ValueError):
            length = 0
        fe.enclosure(
            str(url),
            max(length, 0),
            str(enc.get("type") or _guess_mime(str(url))),
        )
        enclosure_urls.add(str(url))

    # Only add a separate enclosure for "image" if it wasn't already covered
    # by the loop above -- plugins that put the cover image in BOTH "image"
    # and "enclosures" (with its correct type) would otherwise get it twice,
    # once correctly typed and once mislabeled as image/jpeg.
    image = item.get("image")
    if image and _is_http_url(image) and str(image) not in enclosure_urls:
        fe.enclosure(str(image), 0, _guess_mime(str(image)))


# ---------------------------------------------------------------------------
# Plugin discovery
# ---------------------------------------------------------------------------
def discover_plugins() -> List[BasePlugin]:
    """Automatically find and instantiate all plugins in the plugins/ folder."""
    plugins: List[BasePlugin] = []

    if not PLUGINS_DIR.exists():
        print(f"⚠ Plugins directory not found: {PLUGINS_DIR}")
        return plugins

    if str(BASE_DIR) not in sys.path:
        sys.path.insert(0, str(BASE_DIR))

    # When this script is run directly it is loaded as "__main__", while plugins
    # import "rss_fetcher" as a separate module copy. That makes issubclass()
    # fail on identity grounds, so accept any concrete class that quacks like
    # a plugin instead of relying on strict inheritance from this BasePlugin.
    def _is_plugin_class(attr: Any, module_name: str) -> bool:
        return (
            isinstance(attr, type)
            and getattr(attr, "__module__", None) == module_name
            and hasattr(attr, "get_items")
            and callable(getattr(attr, "get_items", None))
            and not inspect.isabstract(attr)
            and not attr.__name__.startswith("_")
        )

    seen_names = set()

    for finder, module_name, ispkg in pkgutil.iter_modules([str(PLUGINS_DIR)]):
        if module_name.startswith("_"):
            continue

        try:
            module = importlib.import_module(f"plugins.{module_name}")
            for attr_name in dir(module):
                attr = getattr(module, attr_name)
                if not _is_plugin_class(attr, module.__name__):
                    continue
                instance = attr()
                raw_name = getattr(instance, "name", "") or ""
                name = safe_feed_name(raw_name)
                if not name or name == "unnamed":
                    print(
                        f"⚠ Plugin in {module_name} has no valid name – skipped")
                    continue
                instance.name = name
                if name in seen_names:
                    print(
                        f"⚠ Duplicate plugin name '{name}' in {module_name} – skipped")
                    continue
                seen_names.add(name)
                plugins.append(instance)
        except Exception as e:
            print(f"⚠ Failed to load plugin '{module_name}': {e}")
            traceback.print_exc()

    return plugins


# ---------------------------------------------------------------------------
# README auto-update (master + category tables)
# ---------------------------------------------------------------------------
README_PATH = BASE_DIR / "README.md"
README_FEEDS_START = "<!-- AUTO:FEEDS:START -->"
README_FEEDS_END = "<!-- AUTO:FEEDS:END -->"
README_LINKS_START = "<!-- AUTO:FEED-LINKS:START -->"
README_LINKS_END = "<!-- AUTO:FEED-LINKS:END -->"


def _md_ref(prefix: str, name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()
                  ).strip("-") or "unnamed"
    return f"{prefix}-{slug}"


def _md_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ").replace("[", "").replace("]", "")


def _raw_feed_base() -> str:
    """GitHub raw URL prefix; rewritten on forks by env or the Actions step."""
    repo = os.environ.get("GITHUB_REPOSITORY", "Abdulhossein/RSS-Fetcher")
    if not _SAFE_REPO.fullmatch(repo):
        repo = "Abdulhossein/RSS-Fetcher"
    ref = os.environ.get("GITHUB_REF_NAME") or os.environ.get(
        "GITHUB_REF", "main")
    if ref.startswith("refs/heads/"):
        ref = ref[len("refs/heads/"):]
    if not _SAFE_REF.fullmatch(ref) or ".." in ref:
        ref = "main"
    return f"https://raw.githubusercontent.com/{repo}/refs/heads/{ref}"


def _replace_marked(text: str, start: str, end: str, inner: str) -> str:
    start_idx = text.find(start)
    end_idx = text.find(end)
    if start_idx == -1 or end_idx == -1 or end_idx < start_idx:
        raise ValueError(f"README.md is missing markers {start} … {end}")
    return (
        text[: start_idx + len(start)]
        + "\n"
        + inner.rstrip()
        + "\n"
        + text[end_idx:]
    )


def update_readme(
    category_sources: Dict[str, List[str]],
    category_counts: Dict[str, int],
    master_count: int,
) -> None:
    """Rewrite README with the master feed and one row per category."""
    if not README_PATH.exists():
        print("⚠ README.md not found – skipped table update")
        return

    base = _raw_feed_base()
    links: List[str] = [
        "<!-- Feed link targets. GitHub Action rewrites owner/repo/branch. -->",
        f"[feed-all]: {base}/feeds/all.xml",
    ]

    rows: List[str] = [
        "| Feed | Items |",
        "|------|-------|",
        f"| [all.xml][feed-all] | {master_count} |",
    ]
    for cat in sorted(category_sources):
        safe = safe_feed_name(cat)
        if not safe:
            continue
        ref = _md_ref("feed-cat", safe)
        items = category_counts.get(cat, 0)
        rows.append(
            f"| [categories/{_md_cell(safe)}.xml][{ref}] | {items} |"
        )
        links.append(f"[{ref}]: {base}/feeds/categories/{safe}.xml")

    feeds_block = "\n".join(rows)

    text = README_PATH.read_text(encoding="utf-8")
    text = _replace_marked(text, README_FEEDS_START,
                           README_FEEDS_END, feeds_block)
    text = _replace_marked(
        text, README_LINKS_START, README_LINKS_END, "\n".join(links)
    )
    README_PATH.write_text(text, encoding="utf-8", newline="\n")
    print(f"  ✓ README.md  (all + {len(category_sources)} categories)")


def _xml_item_count(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        return path.read_text(encoding="utf-8").count("<item>")
    except OSError:
        return 0


def _plugin_aggregate_categories(plugin: Any) -> List[str]:
    """Safe names of the aggregate feeds a plugin may route items into
    per-item (its declared `aggregate_categories`, which may be a
    property reading a config file such as telegram.txt)."""
    out: List[str] = []
    try:
        declared = getattr(plugin, "aggregate_categories", None)
    except Exception:
        declared = None
    for cat in _as_str_list(declared):
        safe = safe_feed_name(cat)
        if safe and safe not in out:
            out.append(safe)
    return out


def _category_sources(plugins: List[Any]) -> Dict[str, List[str]]:
    sources: Dict[str, List[str]] = defaultdict(list)
    for plugin in plugins:
        cats = _as_str_list(getattr(plugin, "categories", None))
        cats.extend(_plugin_aggregate_categories(plugin))
        for cat in cats:
            safe = safe_feed_name(cat)
            if safe and plugin.name not in sources[safe]:
                sources[safe].append(plugin.name)
    return sources


def update_readme_from_plugins(plugins: List[Any]) -> None:
    """Fill README tables from plugin metadata and existing XML item counts."""
    category_sources = _category_sources(plugins)
    category_counts = {
        cat: _xml_item_count(CATEGORIES_DIR / f"{cat}.xml") for cat in category_sources
    }
    update_readme(
        category_sources,
        category_counts,
        _xml_item_count(FEEDS_DIR / "all.xml"),
    )


# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------
def run() -> None:
    SITES_DIR.mkdir(parents=True, exist_ok=True)
    CATEGORIES_DIR.mkdir(parents=True, exist_ok=True)

    plugins = discover_plugins()
    print(f"Found {len(plugins)} plugin(s)\n")

    if not plugins:
        print("No plugins found. Add some files inside the plugins/ folder.")
        return

    all_items: List[Dict[str, Any]] = []
    category_map: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    category_sources = _category_sources(plugins)

    run_started = time.monotonic()
    skipped_plugins: List[str] = []

    for plugin in plugins:
        out_path = _safe_feed_path(SITES_DIR, plugin.name)
        plugin_cats = [
            c for c in (_as_str_list(plugin.categories)) if safe_feed_name(c)
        ]
        plugin_agg_cats = _plugin_aggregate_categories(plugin)

        def _merge_into_aggregates(merged_items: List[Dict[str, Any]]) -> None:
            all_items.extend(merged_items)
            for cat in plugin_cats:
                safe = safe_feed_name(cat)
                if safe:
                    category_map[safe].extend(merged_items)
            # Per-item routing: an item's internal "feed_categories"
            # additionally place it in those aggregate feeds. Regular
            # RSS tags (usernames, topics, ...) never create feeds.
            for item in merged_items:
                for safe in _item_feed_categories(item):
                    category_map[safe].append(item)

        def _fall_back_to_previous(reason: str) -> None:
            prev_items = _load_previous_items(out_path)
            if not prev_items:
                return
            for item in prev_items:
                cats = _as_str_list(item.get("categories"))
                # The internal feed_categories routing is not stored
                # in the XML, but the same names were written as
                # regular category tags, so recover the routing by
                # intersecting the saved tags with the aggregate
                # categories this plugin declares.
                item["feed_categories"] = [
                    c for c in plugin_agg_cats
                    if c in {safe_feed_name(t) for t in cats}
                ]
                cats.extend(plugin_cats)
                cats.append(plugin.name)
                seen = set()
                item["categories"] = [
                    c for c in cats if c and not (c in seen or seen.add(c))]
            print(f"  ↺ {reason} — reusing {len(prev_items)} item(s) from "
                  f"the previous sites/{plugin.name}.xml for category/master "
                  f"feeds (site feed itself left unchanged)")
            _merge_into_aggregates(prev_items)

        elapsed = time.monotonic() - run_started
        if elapsed > TIME_BUDGET_SECONDS:
            print(f"→ Skipping: {plugin.name} "
                  f"(time budget {TIME_BUDGET_SECONDS // 60}m exceeded after "
                  f"{elapsed / 60:.1f}m)")
            skipped_plugins.append(plugin.name)
            # Same previous-items fallback as errored/timed-out
            # plugins: being late in the queue must not wipe this
            # plugin's items out of the category/master feeds.
            _fall_back_to_previous("Skipped (time budget)")
            continue

        print(f"→ Processing: {plugin.name}")

        remaining_budget = TIME_BUDGET_SECONDS - \
            (time.monotonic() - run_started)
        plugin_deadline = max(1, int(min(PLUGIN_TIMEOUT_SECONDS, remaining_budget)))
        old_handler = None
        if _HAS_SIGALRM:
            old_handler = signal.signal(signal.SIGALRM, _alarm_handler)
            signal.alarm(plugin_deadline)

        try:
            try:
                raw_items = plugin.get_items()
            finally:
                if _HAS_SIGALRM:
                    signal.alarm(0)
                    signal.signal(signal.SIGALRM, old_handler)

            if raw_items is None:
                print("  ⚠ No items returned")
                _fall_back_to_previous("No items returned")
                continue

            cap = _item_cap(plugin)
            items = []
            for raw in _take(raw_items, cap):
                item = _normalize_item(raw)
                if item:
                    items.append(item)

            if not items:
                print("  ⚠ No items returned")
                _fall_back_to_previous("No items returned")
                continue

            for item in items:
                cats = _as_str_list(item.get("categories"))
                # Keep routing names as visible tags too, so the
                # previous-items fallback can recover feed_categories
                # from the saved site feed (see _fall_back_to_previous).
                cats.extend(_item_feed_categories(item))
                cats.extend(plugin_cats)
                cats.append(plugin.name)
                seen = set()
                item["categories"] = [
                    c for c in cats if c and not (c in seen or seen.add(c))]

            rss_content = build_rss(
                title=plugin.title or plugin.name,
                link=plugin.url,
                description=plugin.description or plugin.title or plugin.name,
                items=items,
                language=plugin.language or "en",
            )
            if out_path is None:
                print(
                    f"  ⚠ Unsafe plugin name '{plugin.name}' – skipped write")
                continue
            _write_text(out_path, rss_content)
            print(f"  ✓ sites/{plugin.name}.xml  ({len(items)} items)")

            _merge_into_aggregates(items)

        except _PluginTimeoutError:
            print(f"  ⏱ Timed out after {plugin_deadline}s – skipped "
                  f"(per-plugin budget; see RSS_FETCHER_PLUGIN_TIMEOUT_SECONDS)")
            skipped_plugins.append(plugin.name)
            _fall_back_to_previous("Timed out")
        except Exception as e:
            print(f"  ✗ Error while processing {plugin.name}: {e}")
            traceback.print_exc()
            _fall_back_to_previous("Errored")

    if skipped_plugins:
        print(f"\n⚠ Time budget reached — skipped {len(skipped_plugins)} "
              f"plugin(s): {', '.join(skipped_plugins)}")

    # ------------------------------------------------------------------
    # Category feeds
    # ------------------------------------------------------------------
    print("\nBuilding category feeds...")
    category_counts: Dict[str, int] = {}
    for cat, items in category_map.items():
        unique_items = _aggregate_items(items, CATEGORY_ITEM_CAP)

        rss_content = build_rss(
            title=f"Category: {cat}",
            link="",
            description=f"Aggregated feed for category '{cat}'",
            items=unique_items,
        )
        out_path = _safe_feed_path(CATEGORIES_DIR, cat)
        if out_path is None:
            print(f"  ⚠ Unsafe category name '{cat}' – skipped")
            continue
        _write_text(out_path, rss_content)
        category_counts[cat] = len(unique_items)
        print(f"  ✓ categories/{cat}.xml  ({len(unique_items)} items)")

    # ------------------------------------------------------------------
    # Master feed
    # ------------------------------------------------------------------
    print("\nBuilding master feed...")
    unique_all = _aggregate_items(all_items, MASTER_ITEM_CAP)

    rss_all = build_rss(
        title="All Feeds",
        link="",
        description="Master aggregate of all sources",
        items=unique_all,
    )
    _write_text(FEEDS_DIR / "all.xml", rss_all)
    print(f"  ✓ all.xml  ({len(unique_all)} items)")

    # Declared categories that got no items this run (e.g. a new
    # telegram.txt block) still get a README row; count whatever feed
    # file already exists for them instead of reporting 0.
    for cat in category_sources:
        if cat not in category_counts:
            category_counts[cat] = _xml_item_count(
                CATEGORIES_DIR / f"{cat}.xml")

    print("\nUpdating README feed tables...")
    try:
        update_readme(category_sources, category_counts, len(unique_all))
    except Exception as e:
        print(f"  ⚠ README update failed: {e}")
        traceback.print_exc()

    print("\nDone.")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    # Windows consoles often use a legacy code page (e.g. cp1256) that cannot
    # encode the symbols used in the log output; force UTF-8 when possible.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    if len(sys.argv) > 1 and sys.argv[1] in ("--help", "-h"):
        print(__doc__)
        sys.exit(0)

    if len(sys.argv) > 1 and sys.argv[1] == "--readme-only":
        plugins = discover_plugins()
        print(f"Found {len(plugins)} plugin(s)\n")
        print("Updating README feed tables...")
        update_readme_from_plugins(plugins)
        print("\nDone.")
        sys.exit(0)

    run()
