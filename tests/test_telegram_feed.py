"""Offline tests for plugins/telegram_feed.py: HTML parsing and the
batch per-channel/total caps. Fetching is stubbed; no network.
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plugins import telegram_feed as tg

FIXTURE_HTML = """
<html><body>
<div class="tgme_channel_info"><div class="tgme_channel_info_header_title">
<span dir="auto">Test Channel</span></div></div>
<div class="tgme_widget_message" data-post="testchan/102">
  <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example.com/p.jpg')"></a>
  <div class="tgme_widget_message_text">Second post<br>with two lines</div>
  <a class="tgme_widget_message_date" href="https://t.me/testchan/102">
    <time datetime="2026-12-20T10:00:00+00:00">10:00</time></a>
</div>
<div class="tgme_widget_message" data-post="testchan/101">
  <div class="tgme_widget_message_text">First post</div>
  <a class="tgme_widget_message_date" href="https://t.me/testchan/101">
    <time datetime="2026-12-20T09:00:00+00:00">09:00</time></a>
</div>
</body></html>
"""

NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)


class ParseMessagesTest(unittest.TestCase):
    def test_parses_text_date_link_image(self):
        items = tg._parse_messages(FIXTURE_HTML)
        self.assertEqual(len(items), 2)
        by_id = {i["_msg_id"]: i for i in items}
        self.assertEqual(by_id[101]["link"], "https://t.me/testchan/101")
        self.assertEqual(by_id[101]["title"], "First post")
        self.assertEqual(by_id[102]["description"],
                         "Second post\nwith two lines")
        self.assertEqual(by_id[102]["image"],
                         "https://cdn.example.com/p.jpg")
        self.assertEqual(by_id[102]["pubDate"].hour, 10)

    def test_extract_username_rejects_invite_links(self):
        self.assertEqual(tg._extract_username("https://t.me/khabarha_daily"),
                         "khabarha_daily")
        self.assertEqual(tg._extract_username("@enDailyNews"), "enDailyNews")
        self.assertIsNone(tg._extract_username("https://t.me/+AbCdEf123"))
        self.assertIsNone(tg._extract_username("https://t.me/joinchat/xyz"))


class BatchCapTest(unittest.TestCase):
    def test_both_channels_survive_total_cap(self):
        seen_caps = []

        def fake_fetch(self, username):
            seen_caps.append(self.max_items)
            # 50 posts per channel, interleaved in time.
            offset = 0 if username == "chan_a" else 1
            return [{
                "title": f"{username}-{i}",
                "link": f"https://t.me/{username}/{i}",
                "description": "x",
                "pubDate": NOW - timedelta(minutes=2 * i + offset),
                "categories": ["news", username],
                "feed_categories": ["news"],
            } for i in range(50)]

        sources = [("chan_a", ["news"]), ("chan_b", ["news"])]
        with mock.patch.object(tg, "_parse_telegram_txt",
                               return_value=sources), \
                mock.patch.object(tg.TelegramPlugin, "_fetch_channel",
                                  fake_fetch):
            items = tg.TelegramPlugin().get_items()

        self.assertEqual(seen_caps, [50, 50])  # per-channel cap
        self.assertEqual(len(items), 100)      # total cap
        titles = [i["title"] for i in items]
        self.assertTrue(any(t.startswith("chan_a") for t in titles))
        self.assertTrue(any(t.startswith("chan_b") for t in titles))
        dates = [i["pubDate"] for i in items]
        self.assertEqual(dates, sorted(dates, reverse=True))

    def test_aggregate_categories_from_txt(self):
        sources = [("chan_a", ["news"]), ("chan_b", ["news", "fa"])]
        with mock.patch.object(tg, "_parse_telegram_txt",
                               return_value=sources):
            self.assertEqual(tg.TelegramPlugin().aggregate_categories,
                             ["news", "fa"])


if __name__ == "__main__":
    unittest.main()
