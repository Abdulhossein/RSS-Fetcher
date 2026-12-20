"""Offline tests for plugins/alhadath_feed.py (no network)."""

import os
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(
    0, os.path.join(os.path.dirname(__file__), "..", "plugins"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from alhadath_feed import (  # noqa: E402
    parse_archive,
    parse_arabic_date,
    parse_article,
    summarize_three_paragraphs,
)


def _para(marker, topic, n=4):
    return " ".join(
        f"{marker} جملة رقم {i} تتحدث عن {topic} وتفاصيل {topic} المهمة "
        f"في سياق {topic} العام والمستمر منذ فترة طويلة."
        for i in range(n)
    )


class SummarizerTests(unittest.TestCase):
    def test_three_paragraphs_cover_all_thirds(self):
        # Long article: distinct markers in beginning/middle/end thirds.
        paragraphs = (
            [_para("بدايةالخبر", "الاقتصاد")] * 3
            + [_para("وسطالخبر", "الطاقة")] * 3
            + [_para("نهايةالخبر", "السياسة")] * 3
        )
        summary = summarize_three_paragraphs(paragraphs)
        self.assertEqual(len(summary), 3)
        joined = "\n".join(summary)
        # Coverage: not just the first paragraphs.
        self.assertIn("بدايةالخبر", joined)
        self.assertIn("وسطالخبر", joined)
        self.assertIn("نهايةالخبر", joined)
        # Original order preserved across paragraphs.
        self.assertLess(joined.index("بدايةالخبر"),
                        joined.index("وسطالخبر"))
        self.assertLess(joined.index("وسطالخبر"),
                        joined.index("نهايةالخبر"))
        # Summary is much shorter than the full text.
        self.assertLess(len(joined), len("\n".join(paragraphs)) // 2)

    def test_short_text_passes_through_whole(self):
        paragraphs = [
            "أعلنت الحكومة اليوم عن خطة جديدة لدعم الاقتصاد الوطني.",
            "وقال الوزير إن الخطة ستبدأ مطلع العام المقبل رسميا.",
        ]
        summary = summarize_three_paragraphs(paragraphs)
        joined = " ".join(summary)
        self.assertIn("خطة جديدة", joined)
        self.assertIn("مطلع العام", joined)

    def test_empty_input(self):
        self.assertEqual(summarize_three_paragraphs([]), [])
        self.assertEqual(summarize_three_paragraphs(["", "  "]), [])


class ArabicDateTests(unittest.TestCase):
    def test_am_gst(self):
        # 20 ديسمبر 2026, 11:02 ص GST (UTC+4) = 07:02 UTC
        dt = parse_arabic_date("نشر في: 20 ديسمبر ,2026: 11:02 ص GST")
        self.assertEqual(dt, datetime(2026, 12, 20, 7, 2,
                                      tzinfo=timezone.utc))

    def test_pm(self):
        dt = parse_arabic_date("نشر في: 5 يناير ,2026: 03:30 م GST")
        self.assertEqual(dt, datetime(2026, 1, 5, 11, 30,
                                      tzinfo=timezone.utc))

    def test_noon_and_midnight(self):
        noon = parse_arabic_date("1 مارس ,2026: 12:15 م")
        self.assertEqual(noon.hour, 8)   # 12:15 GST -> 08:15 UTC
        midnight = parse_arabic_date("1 مارس ,2026: 12:15 ص")
        self.assertEqual(midnight.hour, 20)  # previous day UTC
        self.assertEqual(midnight.day, 28)

    def test_garbage(self):
        self.assertIsNone(parse_arabic_date("لا يوجد تاريخ هنا"))
        self.assertIsNone(parse_arabic_date(""))


ARCHIVE_HTML = """
<html><body>
<div class="card">
  <a href="/2026/12/20/خبر-أول"><img alt="عنوان الخبر الأول"></a>
  <p>هذا هو السطر التعريفي للخبر الأول وهو طويل بما يكفي للالتقاط</p>
</div>
<div class="card">
  <a href="https://www.alhadath.net/egypt/2026/12/20/خبر-ثان">عنوان ثان</a>
  <p>سطر تعريفي آخر للخبر الثاني من قسم مصر في الموقع</p>
</div>
<a href="/2026/12/20/خبر-أول">تكرار</a>
<a href="/about">من نحن</a>
<a href="https://example.com/2026/12/20/x">خارجي</a>
</body></html>
"""


class ArchiveParseTests(unittest.TestCase):
    def test_extracts_dedupes_and_keeps_order(self):
        cards = parse_archive(ARCHIVE_HTML)
        self.assertEqual(len(cards), 2)
        self.assertTrue(cards[0]["link"].endswith("/2026/12/20/خبر-أول"))
        self.assertEqual(cards[0]["title"], "عنوان الخبر الأول")
        self.assertIn("السطر التعريفي", cards[0]["lead"])
        self.assertIn("/egypt/2026/12/20/", cards[1]["link"])


ARTICLE_HTML = """
<html><head>
<meta property="og:image" content="https://vid.alarabiya.net/img.jpg">
</head><body>
<article>
  <h1>عنوان المقال الرئيسي</h1>
  <h2>السطر التعريفي للمقال يلخص أهم ما جاء فيه من تفاصيل</h2>
  <p>نشر في: 20 ديسمبر ,2026: 11:02 ص GST</p>
  <p>المصدر: وكالات</p>
  <p>هذه هي الفقرة الأولى من متن الخبر وتحتوي على معلومات مهمة
     حول الحدث الرئيسي الذي وقع اليوم في العاصمة.</p>
  <blockquote class="twitter-tweet"><p>تغريدة مضمنة يجب حذفها
     من متن الخبر نهائيا لأنها ليست جزءا منه</p></blockquote>
  <div class="related-articles"><p>موضوع يهمك: خبر آخر ذو صلة
     يجب ألا يظهر في المتن المستخرج أبدا</p></div>
  <figure><img src="/inline.jpg"><figcaption>تعليق صورة</figcaption></figure>
  <p>وهذه فقرة ثانية تضيف تفاصيل إضافية عن ردود الفعل الرسمية
     والشعبية على الحدث وتداعياته المحتملة مستقبلا.</p>
  <p><a href="/x">رابط داخلي طويل يهيمن على هذه الفقرة بالكامل تقريبا</a></p>
</article>
<a href="/tags/مصر">مصر</a>
</body></html>
"""


class ArticleParseTests(unittest.TestCase):
    def test_extracts_body_and_strips_inserts(self):
        art = parse_article(
            ARTICLE_HTML, "https://www.alhadath.net/2026/12/20/مقال")
        self.assertEqual(art["title"], "عنوان المقال الرئيسي")
        self.assertIn("السطر التعريفي", art["lead"])
        body = "\n".join(art["paragraphs"])
        self.assertIn("الفقرة الأولى", body)
        self.assertIn("فقرة ثانية", body)
        self.assertNotIn("تغريدة مضمنة", body)
        self.assertNotIn("موضوع يهمك", body)
        self.assertNotIn("المصدر", body)
        self.assertNotIn("رابط داخلي", body)
        self.assertEqual(art["image"], "https://vid.alarabiya.net/img.jpg")
        self.assertEqual(
            art["pubDate"],
            datetime(2026, 12, 20, 7, 2, tzinfo=timezone.utc))
        self.assertIn("مصر", art["tags"])


if __name__ == "__main__":
    unittest.main()
