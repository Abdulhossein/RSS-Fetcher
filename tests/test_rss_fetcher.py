"""Offline tests for rss_fetcher.py aggregate behaviour and the
antibot_bypass JSON cache. No network, no pytest: run with
    python -m unittest discover -s tests -v
"""

import gzip
import json
import os
import pickle
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import antibot_bypass
import rss_fetcher as rf

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)


def make_item(title, hours_ago=None, **extra):
    item = {
        "title": title,
        "link": f"https://example.com/{title}",
        "description": title,
        "pubDate": (NOW - timedelta(hours=hours_ago)
                    if hours_ago is not None else None),
    }
    item.update(extra)
    return item


class AggregateSortCapTest(unittest.TestCase):
    def test_cap_keeps_newest_not_first_plugin(self):
        items = [make_item(f"old{i}", hours_ago=100 - i) for i in range(5)]
        items.append(make_item("newest", hours_ago=1))
        result = rf._aggregate_items(items, cap=3)
        self.assertEqual([i["title"] for i in result],
                         ["newest", "old4", "old3"])

    def test_undated_items_go_last(self):
        items = [make_item("undated"), make_item("dated", hours_ago=50)]
        result = rf._aggregate_items(items, cap=10)
        self.assertEqual([i["title"] for i in result], ["dated", "undated"])

    def test_dedupe_keeps_newest_copy(self):
        older = make_item("same", hours_ago=10)
        newer = make_item("same", hours_ago=1)
        newer["description"] = "newer copy"
        result = rf._aggregate_items([older, newer], cap=10)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["description"], "newer copy")


class BuildRssOrderTest(unittest.TestCase):
    def test_xml_is_newest_first(self):
        items = [make_item("oldest", hours_ago=30),
                 make_item("newest", hours_ago=1),
                 make_item("middle", hours_ago=10)]
        xml = rf.build_rss("T", "https://example.com", "d", items)
        self.assertLess(xml.index("newest"), xml.index("middle"))
        self.assertLess(xml.index("middle"), xml.index("oldest"))

    def test_feed_categories_key_not_leaked(self):
        item = make_item("x", hours_ago=1, categories=["news"],
                         feed_categories=["news"])
        xml = rf.build_rss("T", "https://example.com", "d", [item])
        self.assertNotIn("feed_categories", xml)
        self.assertIn("<category>news</category>", xml)


class FakePlugin:
    language = "en"
    url = "https://example.com"
    description = "fake"
    aggregate_categories = []

    def __init__(self, name, categories, items, aggregate_categories=None):
        self.name = name
        self.title = name
        self.categories = categories
        self._items = items
        if aggregate_categories is not None:
            self.aggregate_categories = aggregate_categories

    def get_items(self):
        return list(self._items)


class RunIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.feeds = root / "feeds"
        self.sites = self.feeds / "sites"
        self.cats = self.feeds / "categories"
        self.readme = root / "README.md"
        self.readme.write_text(
            "# T\n<!-- AUTO:FEEDS:START -->\nold\n<!-- AUTO:FEEDS:END -->\n"
            "<!-- AUTO:FEED-LINKS:START -->\nold\n"
            "<!-- AUTO:FEED-LINKS:END -->\n",
            encoding="utf-8")
        patchers = [
            mock.patch.object(rf, "FEEDS_DIR", self.feeds),
            mock.patch.object(rf, "SITES_DIR", self.sites),
            mock.patch.object(rf, "CATEGORIES_DIR", self.cats),
            mock.patch.object(rf, "README_PATH", self.readme),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_with(self, plugins):
        with mock.patch.object(rf, "discover_plugins", return_value=plugins):
            rf.run()

    def test_feed_categories_routing_without_tag_feeds(self):
        item = make_item("ai-post", hours_ago=2,
                         categories=["ai", "someuser", "sometopic"],
                         feed_categories=["ai"])
        plugin = FakePlugin("youtube", ["youtube", "video"], [item],
                            aggregate_categories=["ai", "war"])
        self.run_with([plugin])
        self.assertTrue((self.cats / "ai.xml").exists())
        self.assertIn("ai-post", (self.cats / "ai.xml").read_text())
        # Plain tags must not become aggregate feeds.
        self.assertFalse((self.cats / "someuser.xml").exists())
        self.assertFalse((self.cats / "sometopic.xml").exists())
        # Declared-but-empty aggregate category still gets a README row.
        readme = self.readme.read_text()
        self.assertIn("categories/ai.xml", readme)
        self.assertIn("categories/war.xml", readme)

    def test_budget_skipped_plugin_falls_back_to_previous(self):
        previous = make_item(
            "prev-post", hours_ago=5,
            categories=["news", "khabarha_daily", "telegram"])
        self.sites.mkdir(parents=True)
        (self.sites / "telegram.xml").write_text(
            rf.build_rss("Telegram", "https://t.me/s/khabarha_daily",
                         "d", [previous]),
            encoding="utf-8")
        plugin = FakePlugin("telegram", ["telegram"],
                            [make_item("never-fetched", hours_ago=1)],
                            aggregate_categories=["news"])
        with mock.patch.object(rf, "TIME_BUDGET_SECONDS", -1):
            self.run_with([plugin])
        # Previous item survives in master + telegram + news feeds,
        # with feed_categories recovered from the saved tags.
        self.assertIn("prev-post", (self.feeds / "all.xml").read_text())
        self.assertIn("prev-post", (self.cats / "telegram.xml").read_text())
        self.assertIn("prev-post", (self.cats / "news.xml").read_text())
        self.assertNotIn("never-fetched",
                         (self.feeds / "all.xml").read_text())


class AntibotCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(antibot_bypass, "CACHE_DIR",
                                    self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.url = "https://example.com/article"

    def test_json_gzip_round_trip(self):
        antibot_bypass.save_cache(self.url, "<html>hello</html>")
        fname = antibot_bypass.cache_file(self.url)
        self.assertTrue(fname.endswith(".json.gz"))
        self.assertEqual(antibot_bypass.load_cache(self.url),
                         "<html>hello</html>")

    def test_corrupt_and_pickle_payloads_rejected(self):
        fname = antibot_bypass.cache_file(self.url)
        with open(fname, "wb") as f:
            f.write(b"not gzip at all")
        self.assertIsNone(antibot_bypass.load_cache(self.url))

        # A pickle payload must never be unpickled, even renamed.
        with open(fname, "wb") as f:
            f.write(pickle.dumps({"html": "pwned", "fetched_at": 0}))
        self.assertIsNone(antibot_bypass.load_cache(self.url))

    def test_wrong_shape_and_expired_rejected(self):
        fname = antibot_bypass.cache_file(self.url)
        with gzip.open(fname, "wt", encoding="utf-8") as f:
            json.dump({"html": 42, "fetched_at": "now"}, f)
        self.assertIsNone(antibot_bypass.load_cache(self.url))

        antibot_bypass.save_cache(self.url, "<html>old</html>")
        with mock.patch.object(antibot_bypass, "CACHE_TTL_SECONDS", -1):
            self.assertIsNone(antibot_bypass.load_cache(self.url))


if __name__ == "__main__":
    unittest.main()
