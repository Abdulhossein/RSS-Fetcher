import sys
sys.path.insert(0, ".")
sys.path.insert(0, "plugins")
from _drweil_base import _fetch_html
html = _fetch_html("https://www.drweil.com/blog/")
print("len:", len(html) if html else 0)
if html:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    articles = soup.select('article[itemtype="http://schema.org/BlogPosting"]:not(.article-list-small)')
    print("articles found:", len(articles))
