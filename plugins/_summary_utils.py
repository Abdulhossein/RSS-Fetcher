"""Shared helpers for extracting article summaries from page HTML."""

from __future__ import annotations

import re
from typing import Callable, Optional, Sequence

from bs4 import BeautifulSoup

SUMMARY_MAX_CHARS = 2500
SUMMARY_MIN_CHARS = 2000

_ARTICLE_BODY_SELECTORS = (
    '[data-widget_type="theme-post-content.default"] '
    ".elementor-widget-container",
    ".elementor-widget-theme-post-content .elementor-widget-container",
    '[itemprop="articleBody"]',
    '[data-testid="article-body"]',
    '[class*="article-body"]',
    '[class*="articleBody"]',
    '[class*="article-content"]',
    '[class*="articleContent"]',
    '[class*="post-content"]',
    '[class*="postContent"]',
    ".markdown-body",
    ".entry-content",
    ".rte",
    "article",
)

_BOILERPLATE_SELECTOR = (
    "script, style, nav, header, footer, aside, form, "
    "[class*='share'], [class*='related'], [class*='recommend'], "
    "[class*='comment'], [class*='pagination']"
)


def fit_summary(text: str, max_chars: int = SUMMARY_MAX_CHARS) -> str:
    """Normalize text and trim it to the configured character budget."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= max_chars:
        return text

    summary = text[:max_chars].rstrip()
    recent_space = summary.rfind(" ", max(0, len(summary) - 100))
    if recent_space > 0:
        summary = summary[:recent_space]
    return summary.rstrip(" ,;:") + "..."


def extract_article_summary(
    html: str,
    selectors: Sequence[str] = _ARTICLE_BODY_SELECTORS,
    max_chars: int = SUMMARY_MAX_CHARS,
) -> str:
    """Extract a readable article excerpt, trimmed to `max_chars`."""
    soup = BeautifulSoup(html, "lxml")
    container = None
    for selector in selectors:
        candidate = soup.select_one(selector)
        if candidate and len(candidate.get_text(" ", strip=True)) >= 300:
            container = candidate
            break
    if container is None:
        return ""

    for element in container.select(_BOILERPLATE_SELECTOR):
        element.decompose()

    paragraphs = [
        element.get_text(" ", strip=True)
        for element in container.find_all(
            ["p", "li", "h2", "h3", "blockquote"]
        )
    ]
    text = " ".join(part for part in paragraphs if part)
    if not text:
        text = container.get_text(" ", strip=True)
    return fit_summary(text, max_chars)


def expand_summary(
    description: str,
    link: str,
    fetch_html: Callable[[str], Optional[str]],
    plugin_name: str,
    max_chars: int = SUMMARY_MAX_CHARS,
) -> str:
    """Use article-page text when existing feed metadata is too short."""
    description = fit_summary(description, max_chars)
    if len(description) >= SUMMARY_MIN_CHARS:
        return description

    try:
        html = fetch_html(link)
        if html:
            summary = extract_article_summary(html, max_chars=max_chars)
            if summary:
                return summary
            print(f"[{plugin_name}] no article body found on {link}")
    except Exception as exc:
        print(
            f"[{plugin_name}] article summary fetch failed for {link}: {exc}"
        )
    return description
