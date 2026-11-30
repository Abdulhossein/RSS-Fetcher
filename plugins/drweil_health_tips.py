#!/usr/bin/env python3
"""
plugins/drweil_health_tips.py
-----------------------------
Dr. Weil's Health Tips — https://www.drweil.com/blog/health-tips/
Feed: feeds/sites/drweil_health_tips.xml
"""
from __future__ import annotations
try:
    from . import _drweil_base
except ImportError:
    import _drweil_base


class DrWeilHealthTipsPlugin(_drweil_base.DrWeilBasePlugin):
    name = "drweil_health_tips"
    url = "https://www.drweil.com/blog/health-tips/"
    title = "Dr. Weil's Health Tips"
    description = "Practical health tips and lifestyle advice from Andrew Weil, M.D."
    language = "en"
    categories = ["English", "health", "fitness"]
    max_items = 100
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }


def interactive_test():
    print("=" * 70)
    print("Interactive Test – DrWeilHealthTipsPlugin")
    print("=" * 70)
    plugin = DrWeilHealthTipsPlugin()
    print(f"Plugin      : {plugin.name}")
    print(f"URL         : {plugin.url}")
    print(f"Max items   : {plugin.max_items}")
    print(f"Categories  : {plugin.categories}")
    print("-" * 70)
    try:
        print("Fetching articles from Dr. Weil's Health Tips...")
        items = plugin.get_items()
    except Exception as e:
        print(f"\n❌ Error: {e}")
        import traceback
        traceback.print_exc()
        return
    print(f"\n✅ Extracted {len(items)} articles\n")
    if not items:
        print("No articles found.")
        return
    for idx, item in enumerate(items[:3], start=1):
        print(
            f"─── Article #{idx} ──────────────────────────────────────────────")
        print(f"Title       : {item.get('title')}")
        print(f"Link        : {item.get('link')}")
        print(f"Author      : {item.get('author')}")
        print(f"Date        : {item.get('pubDate')}")
        print(f"Categories  : {item.get('categories')}")
        print(f"Image       : {item.get('image')}")
        content = item.get("content") or ""
        print(f"Full text   : {len(content)} chars"
              + (" (extracted)" if content else " (not available, used excerpt)"))
        desc = item.get("description") or ""
        if len(desc) > 200:
            desc = desc[:200] + " ..."
        print(f"Description : {desc}")
        print()
    print("=" * 70)
    print("Test finished. (Showing first 3 articles)")
    print("=" * 70)


if __name__ == "__main__":
    interactive_test()
