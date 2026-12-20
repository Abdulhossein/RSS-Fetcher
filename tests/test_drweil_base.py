"""Offline tests for plugins/_drweil_base.py cache persistence.

Both caches (article full text and the cf_clearance session) are
gzip-compressed JSON. These tests pin the round-trip behavior and
that corrupt, wrongly-shaped, expired, or pickle payloads are
rejected rather than loaded. No network: cache paths are redirected
to a temp directory and only the load/save helpers run.
"""

import gzip
import json
import os
import pickle
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plugins import _drweil_base as dw


class CacheTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self._saved = (
            dw._ARTICLE_CACHE_PATH,
            dw._CF_CACHE_PATH,
            dw._ARTICLE_TEXT_CACHE,
            dw._CF_SESSION,
            dw._CF_UA,
            dw._CF_COOKIE,
        )
        dw._ARTICLE_CACHE_PATH = tmp / "drweil_articles.json.gz"
        dw._CF_CACHE_PATH = tmp / "drweil_cf.json.gz"
        dw._ARTICLE_TEXT_CACHE = {}
        dw._CF_SESSION = None
        dw._CF_UA = None
        dw._CF_COOKIE = None

    def tearDown(self):
        (dw._ARTICLE_CACHE_PATH, dw._CF_CACHE_PATH,
         dw._ARTICLE_TEXT_CACHE, dw._CF_SESSION,
         dw._CF_UA, dw._CF_COOKIE) = self._saved
        self._tmp.cleanup()


class ArticleCacheTest(CacheTestBase):
    def test_round_trip_preserves_tuples_and_none(self):
        dw._ARTICLE_TEXT_CACHE = {
            "https://www.drweil.com/a/": ("summary", "<p>body</p>"),
            "https://www.drweil.com/b/": (None, None),
        }
        dw._save_article_cache()
        dw._ARTICLE_TEXT_CACHE = {}
        dw._load_article_cache()
        self.assertEqual(dw._ARTICLE_TEXT_CACHE, {
            "https://www.drweil.com/a/": ("summary", "<p>body</p>"),
            "https://www.drweil.com/b/": (None, None),
        })

    def test_missing_cache_is_noop(self):
        dw._load_article_cache()
        self.assertEqual(dw._ARTICLE_TEXT_CACHE, {})

    def test_corrupt_and_pickle_payloads_rejected(self):
        for payload in (
            b"not gzip at all",
            gzip.compress(b"not json"),
            # A pickle payload must never be unpickled, even renamed.
            pickle.dumps({"https://x/": ("s", "c")}),
            gzip.compress(pickle.dumps({"https://x/": ("s", "c")})),
        ):
            dw._ARTICLE_CACHE_PATH.write_bytes(payload)
            dw._ARTICLE_TEXT_CACHE = {}
            dw._load_article_cache()
            self.assertEqual(dw._ARTICLE_TEXT_CACHE, {})

    def test_wrong_shape_entries_filtered(self):
        with gzip.open(dw._ARTICLE_CACHE_PATH, "wt", encoding="utf-8") as fh:
            json.dump({"version": 1, "articles": {
                "https://ok/": ["s", "c"],
                "https://bad-pair/": ["only-one"],
                "https://bad-type/": [123, "c"],
                "https://bad-value/": "nope",
            }}, fh)
        dw._load_article_cache()
        self.assertEqual(dw._ARTICLE_TEXT_CACHE,
                         {"https://ok/": ("s", "c")})

    def test_top_level_wrong_shape_ignored(self):
        with gzip.open(dw._ARTICLE_CACHE_PATH, "wt", encoding="utf-8") as fh:
            json.dump(["not", "a", "dict"], fh)
        dw._load_article_cache()
        self.assertEqual(dw._ARTICLE_TEXT_CACHE, {})


class CfSessionCacheTest(CacheTestBase):
    def test_round_trip_restores_session(self):
        dw._save_cf_session("fake-cookie-value", "FakeUA/1.0")
        self.assertTrue(dw._load_cf_session())
        self.assertEqual(dw._CF_COOKIE, "fake-cookie-value")
        self.assertEqual(dw._CF_UA, "FakeUA/1.0")
        self.assertIsNotNone(dw._CF_SESSION)

    def test_missing_cache_returns_false(self):
        self.assertFalse(dw._load_cf_session())

    def test_corrupt_and_pickle_payloads_rejected(self):
        for payload in (
            b"not gzip at all",
            gzip.compress(b"not json"),
            pickle.dumps({"cf_clearance": "x", "ua": "y",
                          "saved_at": time.time()}),
            gzip.compress(pickle.dumps(
                {"cf_clearance": "x", "ua": "y",
                 "saved_at": time.time()})),
        ):
            dw._CF_CACHE_PATH.write_bytes(payload)
            self.assertFalse(dw._load_cf_session())
            self.assertIsNone(dw._CF_COOKIE)

    def test_wrong_types_rejected(self):
        for data in (
            {"cf_clearance": 123, "ua": "y", "saved_at": time.time()},
            {"cf_clearance": "x", "ua": "", "saved_at": time.time()},
            {"cf_clearance": "x", "ua": "y"},  # no saved_at
            {"cf_clearance": "x", "ua": "y", "saved_at": "recently"},
            ["not", "a", "dict"],
        ):
            with gzip.open(dw._CF_CACHE_PATH, "wt",
                           encoding="utf-8") as fh:
                json.dump(data, fh)
            self.assertFalse(dw._load_cf_session())
            self.assertIsNone(dw._CF_COOKIE)

    def test_expired_session_rejected(self):
        with gzip.open(dw._CF_CACHE_PATH, "wt", encoding="utf-8") as fh:
            json.dump({
                "cf_clearance": "fake-cookie-value",
                "ua": "FakeUA/1.0",
                "saved_at": time.time() - dw._CF_CACHE_TTL_SECONDS - 1,
            }, fh)
        self.assertFalse(dw._load_cf_session())
        self.assertIsNone(dw._CF_COOKIE)


if __name__ == "__main__":
    unittest.main()
