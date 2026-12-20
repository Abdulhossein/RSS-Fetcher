# Contributing

RSS Fetcher is a plugin-based RSS 2.0 generator: each `.py` file in
`plugins/` is discovered by `rss_fetcher.py`, pulls items from a source, and
writes feeds under `feeds/`. A GitHub Action regenerates the feeds daily.

## Adding a new source

- **Telegram or YouTube source:** add the channel to `plugins/telegram.txt`
  or `plugins/youtube.txt`, inside the `category { ... }` block it belongs
  to. Public Telegram channels only; private or invite links cannot work.
- **New website:** add a plugin in `plugins/` — a class with `name`, `url`,
  `title`, `categories`, and a `get_items()` method. Files whose names start
  with `_` are shared libraries and are skipped by discovery.
- A failing plugin is skipped and the rest still run, so a new plugin must
  fail soft: return an empty list instead of raising when its site is down.

## Before opening a pull request

```bash
pip install -r requirements.txt
python -m unittest discover -s tests
```

- The offline tests must pass; add a test for new parsing or summarization
  logic using saved fixtures, not live network calls.
- Do not edit generated files by hand: everything under `feeds/` and the
  feed tables in `README.md` are rewritten on every run. To refresh the
  README tables without fetching, run `python rss_fetcher.py --readme-only`.
- Keep caches out of Git; they live in the Actions cache.
