# RSS Fetcher

Plugin-based RSS 2.0 generator. Drop a `.py` file in `plugins/`; `rss_fetcher.py` discovers it, pulls items, and writes feeds.

---

## RSS Feeds

Subscribe to the master feed or a category. Tables below are rewritten on every run from plugin `categories`.

<!-- AUTO:FEEDS:START -->
| Feed | Items |
|------|-------|
| [all.xml][feed-all] | 800 |
| [categories/ai.xml][feed-cat-ai] | 15 |
| [categories/chinese.xml][feed-cat-chinese] | 300 |
| [categories/english.xml][feed-cat-english] | 400 |
| [categories/fitness.xml][feed-cat-fitness] | 321 |
| [categories/happiness.xml][feed-cat-happiness] | 60 |
| [categories/health.xml][feed-cat-health] | 380 |
| [categories/lifestyle.xml][feed-cat-lifestyle] | 100 |
| [categories/news.xml][feed-cat-news] | 200 |
| [categories/tech.xml][feed-cat-tech] | 300 |
| [categories/telegram.xml][feed-cat-telegram] | 100 |
| [categories/video.xml][feed-cat-video] | 30 |
| [categories/war.xml][feed-cat-war] | 15 |
| [categories/youtube.xml][feed-cat-youtube] | 30 |
<!-- AUTO:FEEDS:END -->

---

## Usage

```bash
pip install -r requirements.txt
python rss_fetcher.py
```

Refresh these tables without fetching:

```bash
python rss_fetcher.py --readme-only
```

Add a site by adding a plugin (class with `name`, `url`, `title`, `categories`, and `get_items()`). Files starting with `_` are shared libraries and are skipped. A failing plugin is skipped; the rest still run.

A GitHub Action regenerates feeds daily at 05:00 UTC.

---

## Batch sources: Telegram and YouTube

Two plugins read a list of sources from a text file beside them, in
`category { links }` blocks. The block name becomes an aggregate
category feed (`feeds/categories/<name>.xml`) containing that block's
items, in addition to the plugin's own feed.

`plugins/telegram.txt` — public Telegram channels only (read via the
`t.me/s/` preview page, no login; private/invite links cannot work).
One channel per line, as `name`, `@name`, or a `t.me` link. Up to 50
posts per channel, 100 in total:

```
news {
    https://t.me/khabarha_daily
    https://t.me/enDailyNews
}
```

`plugins/youtube.txt` — YouTube channel or video links, same block
format. Up to 30 videos per source, 60 in total:

```
ai {
    https://www.youtube.com/@maryamsadeghi-ai
}

war {
    https://www.youtube.com/@Golden_Simorgh
}
```

---

## Per-site feeds

Each plugin also writes its own feed under `feeds/sites/`:

- [aibase_daily.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/aibase_daily.xml)
- [aibase_news.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/aibase_news.xml)
- [bengreenfield_articles.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/bengreenfield_articles.xml)
- [drhyman_content.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/drhyman_content.xml)
- [drweil_blog.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/drweil_blog.xml)
- [drweil_bulletins.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/drweil_bulletins.xml)
- [drweil_health_tips.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/drweil_health_tips.xml)
- [drweil_spontaneous_happiness.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/drweil_spontaneous_happiness.xml)
- [goalcast_blog.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/goalcast_blog.xml)
- [juejin.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/juejin.xml)
- [msn_feed.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/msn_feed.xml)
- [telegram.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/telegram.xml)
- [youtube.xml](https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/sites/youtube.xml)

---

## Tests

Offline unit tests (no network) cover aggregate sorting/caps,
category routing, the Telegram parser and batch caps, and the
anti-bot cache:

```bash
python -m unittest discover -s tests -v
```

<!-- AUTO:FEED-LINKS:START -->
<!-- Feed link targets. GitHub Action rewrites owner/repo/branch. -->
[feed-all]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/all.xml
[feed-cat-ai]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/ai.xml
[feed-cat-chinese]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/chinese.xml
[feed-cat-english]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/english.xml
[feed-cat-fitness]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/fitness.xml
[feed-cat-happiness]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/happiness.xml
[feed-cat-health]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/health.xml
[feed-cat-lifestyle]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/lifestyle.xml
[feed-cat-news]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/news.xml
[feed-cat-tech]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/tech.xml
[feed-cat-telegram]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/telegram.xml
[feed-cat-video]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/video.xml
[feed-cat-war]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/war.xml
[feed-cat-youtube]: https://raw.githubusercontent.com/Abdulhossein/RSS-Fetcher/refs/heads/main/feeds/categories/youtube.xml
<!-- AUTO:FEED-LINKS:END -->
