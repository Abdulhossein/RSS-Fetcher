import sys
sys.path.insert(0, ".")
sys.path.insert(0, "plugins")
from _drweil_base import _fetch_html, _extract_full_article, summarize_article

# Test a specific article URL
url = "https://www.drweil.com/blog/2024/05/15/what-is-spontaneous-happiness/"

print(f"Fetching {url}...")
html = _fetch_html(url)
print(f"Fetched {len(html) if html else 0} bytes")

if html:
    article_content = _extract_full_article(html)
    print(f"Extracted article content length: {len(article_content) if article_content else 0}")
    
    # Test summarization
    summary = summarize_article(article_content)
    print(f"Summary length: {len(summary)} characters")
    print(f"Summary preview: {summary[:200]}...")
    
    # Verify content is not empty
    if article_content and len(article_content) > 100:
        print("✓ Article extraction successful")
    else:
        print("✗ Article extraction failed or returned empty content")