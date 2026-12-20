"""
antibot_bypass.py
-----------------
Shared multi-method anti-bot HTML fetcher used by the plugins.

Each method is optional — if its dependency isn't installed, the method is
simply not registered in METHODS. This lets the module import cleanly in any
environment (local, GitHub Actions, minimal container) with only the
dependencies that are actually available.

Per-host state (kept for the lifetime of the process, i.e. one run):
  * Session reuse — requests / curl_cffi / cloudscraper / httpx sessions
    are kept per host, so cookies earned on a listing/archive page carry
    over to article pages instead of every request starting cold.
  * Winning-method memory — once a method succeeds for a host, later
    URLs on that host try it first and only fall through the rest of the
    chain if it fails.
  * Circuit breaker — after ANTIBOT_BREAKER_THRESHOLD (default 3)
    consecutive get_html() calls for a host fail with 403/429, no more
    network attempts are made for that host this run; get_html returns
    None immediately. This stops a blocked site from being hammered with
    (articles x methods) doomed requests, which both wastes minutes and
    provokes harder blocking / rate limiting.
  * 429 backoff — Retry-After is honoured when present, otherwise an
    exponential backoff (capped) is applied before the next attempt on
    that host. A polite minimum delay between requests to the same host
    (ANTIBOT_MIN_HOST_DELAY, default 0.5s) applies to network fetches.

Caching: fetched HTML is cached to disk in cache/, keyed by the full URL
(not just the domain) and stamped with a fetch time; entries older than
CACHE_TTL_SECONDS (default 6h, env ANTIBOT_CACHE_TTL_SECONDS) are treated
as a miss and refetched. Entries are gzip-compressed JSON -- never
pickle, so a tampered cache file cannot execute code when loaded.
Cache hits bypass the circuit breaker and delays entirely.

Public API (backward compatible):
  get_html(url, referer=None, headers=None) -> str | None
  METHODS — list of callables method(url, referer=None, headers=None)
            returning HTML or None (some plugins drive these directly
            so they can validate content themselves).
  last_status(url) -> int | None — last HTTP status seen for the host.
  reset_state() — forget per-host state (tests).
"""

import gzip
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import requests

# ---------------------------------------------------------------------------
# Optional dependencies — each wrapped so a missing module doesn't break import
# ---------------------------------------------------------------------------
try:
    import cloudscraper
    _HAS_CLOUDSCRAPER = True
except ImportError:
    _HAS_CLOUDSCRAPER = False

try:
    import httpx
    _HAS_HTTPX = True
except ImportError:
    _HAS_HTTPX = False

try:
    from curl_cffi import requests as curl_requests
    _HAS_CURL_CFFI = True
except ImportError:
    _HAS_CURL_CFFI = False

try:
    from playwright.sync_api import sync_playwright
    _HAS_PLAYWRIGHT = True
except ImportError:
    _HAS_PLAYWRIGHT = False

try:
    from selenium import webdriver
    _HAS_SELENIUM = True
except ImportError:
    _HAS_SELENIUM = False

try:
    import undetected_chromedriver as uc
    _HAS_UC = True
except ImportError:
    _HAS_UC = False


CACHE_DIR = os.path.join(os.path.dirname(__file__), "cache")
os.makedirs(CACHE_DIR, exist_ok=True)

# How long a cached page stays fresh before get_html() fetches it again.
# Overridable via env var for testing / forced refreshes.
CACHE_TTL_SECONDS = int(
    os.environ.get("ANTIBOT_CACHE_TTL_SECONDS", str(6 * 60 * 60))  # 6 hours
)

# Consecutive 403/429-failed get_html() calls per host before the circuit
# breaker opens for the rest of the run.
BREAKER_THRESHOLD = int(os.environ.get("ANTIBOT_BREAKER_THRESHOLD", "3"))

# Polite minimum seconds between network requests to the same host.
MIN_HOST_DELAY = float(os.environ.get("ANTIBOT_MIN_HOST_DELAY", "0.5"))

# Cap for a single 429 backoff sleep.
MAX_BACKOFF_SECONDS = float(os.environ.get("ANTIBOT_MAX_BACKOFF", "30"))

_BLOCKED_STATUSES = (403, 429)

# Cloudflare / bot-check interstitial markers. A 200 page carrying these
# (and little real content) is a challenge, not the article — treating it
# as success would poison the cache and the feed.
_CHALLENGE_MARKERS = (
    "challenges.cloudflare.com",
    "cf-turnstile",
    "just a moment",
    "attention required",
    "verify you are human",
    "checking your browser",
)


def site_name(url):
    return urlparse(url).netloc.replace("www.", "")


def _host(url):
    return urlparse(url).netloc.lower()


# ---------------------------------------------------------------------------
# Disk cache (unchanged format: gzip JSON {"html", "fetched_at", "url"})
# ---------------------------------------------------------------------------
def cache_file(url):
    """
    Cache key is the full URL, not just the domain. Two different pages on
    the same site (a listing page and an article page, say) must not share
    a cache slot -- otherwise the second fetch would silently get back the
    first page's HTML. The domain prefix is kept only so files in cache/
    stay human-browsable; the hash is what actually disambiguates the URL.

    Note: old pickle cache files ("*.pkl") are no longer read -- the
    extension changed, so they are simply ignored and can be deleted
    from cache/ whenever convenient.
    """
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]
    return os.path.join(CACHE_DIR, f"{site_name(url)}__{digest}.json.gz")


def load_cache(url):
    fname = cache_file(url)
    if not os.path.exists(fname):
        return None
    try:
        with gzip.open(fname, "rt", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None

    # Only trust the {"html": str, "fetched_at": number} shape;
    # anything else (corrupt file, foreign format, a pickle payload
    # renamed to .json.gz) is a miss rather than a crash.
    if not isinstance(data, dict):
        return None
    html = data.get("html")
    fetched_at = data.get("fetched_at")
    if not isinstance(html, str) or not isinstance(fetched_at, (int, float)):
        return None

    age = time.time() - fetched_at
    if age > CACHE_TTL_SECONDS:
        return None  # stale -- let the caller refetch

    return html


def save_cache(url, html):
    fname = cache_file(url)
    try:
        with gzip.open(fname, "wt", encoding="utf-8") as f:
            json.dump(
                {"html": html, "fetched_at": time.time(), "url": url},
                f, ensure_ascii=False)
    except OSError:
        pass


def user_agent():
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )


# ---------------------------------------------------------------------------
# Per-host state: sessions, winning method, circuit breaker, backoff
# ---------------------------------------------------------------------------
class _HostState:
    __slots__ = (
        "lock", "sessions", "winning_method", "consecutive_blocked",
        "circuit_open", "last_status", "last_request_at",
        "backoff_until", "rate_limit_hits",
    )

    def __init__(self):
        # Serializes network fetches per host: sessions are not all
        # thread-safe, and parallel bursts are what trip rate limiters.
        self.lock = threading.Lock()
        self.sessions = {}
        self.winning_method = None
        self.consecutive_blocked = 0
        self.circuit_open = False
        self.last_status = None
        self.last_request_at = 0.0
        self.backoff_until = 0.0
        self.rate_limit_hits = 0


_HOSTS = {}
_HOSTS_LOCK = threading.Lock()


def _state_for(url):
    host = _host(url)
    with _HOSTS_LOCK:
        state = _HOSTS.get(host)
        if state is None:
            state = _HOSTS[host] = _HostState()
        return state


def reset_state():
    """Forget all per-host state (sessions, breaker, winning methods)."""
    with _HOSTS_LOCK:
        _HOSTS.clear()


def last_status(url):
    """Last HTTP status observed for url's host, or None."""
    with _HOSTS_LOCK:
        state = _HOSTS.get(_host(url))
    return state.last_status if state else None


def _parse_retry_after(value, now=None):
    """Retry-After header -> seconds to wait, or None if unparsable."""
    if not value:
        return None
    value = str(value).strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(0.0, (when - now).total_seconds())


def _record_status(url, status, headers=None):
    """Note an HTTP status for the host; arm 429 backoff when needed."""
    state = _state_for(url)
    state.last_status = status
    if status == 429:
        state.rate_limit_hits += 1
        retry_after = None
        if headers is not None:
            try:
                retry_after = _parse_retry_after(headers.get("Retry-After"))
            except Exception:
                retry_after = None
        if retry_after is None:
            retry_after = 2.0 * (2 ** min(state.rate_limit_hits - 1, 4))
        delay = min(retry_after, MAX_BACKOFF_SECONDS)
        state.backoff_until = max(
            state.backoff_until, time.monotonic() + delay)
    return state


def _looks_like_challenge(html):
    if not html or len(html) > 60000:
        return False
    low = html[:20000].lower()
    return any(marker in low for marker in _CHALLENGE_MARKERS)


def _merged_headers(referer=None, headers=None, extra=None):
    merged = {"User-Agent": user_agent()}
    if headers:
        merged.update(headers)
    if extra:
        merged.update(extra)
    if referer:
        merged["Referer"] = referer
    return merged


def _accept(url, resp):
    """Validate a response object; record status; return HTML or None."""
    _record_status(url, resp.status_code, getattr(resp, "headers", None))
    if resp.status_code != 200:
        return None
    text = resp.text or ""
    if len(text) <= 500 or _looks_like_challenge(text):
        if _looks_like_challenge(text):
            _record_status(url, 403)
        return None
    return text


def _session(state, key, factory):
    sess = state.sessions.get(key)
    if sess is None:
        sess = state.sessions[key] = factory()
    return sess


# ---------------------------------------------------------------------------
# Methods — each returns HTML or None, records its HTTP status, and
# reuses the per-host session so cookies persist across pages.
# ---------------------------------------------------------------------------
def method_requests(url, referer=None, headers=None):
    try:
        sess = _session(_state_for(url), "requests", requests.Session)
        r = sess.get(
            url,
            headers=_merged_headers(referer, headers),
            timeout=15,
        )
        return _accept(url, r)
    except Exception:
        return None


if _HAS_CURL_CFFI:
    def method_curl_cffi(url, referer=None, headers=None):
        try:
            sess = _session(
                _state_for(url), "curl_cffi",
                lambda: curl_requests.Session(impersonate="chrome124"),
            )
            r = sess.get(
                url,
                headers=_merged_headers(referer, headers),
                timeout=20,
            )
            return _accept(url, r)
        except Exception:
            return None


if _HAS_CLOUDSCRAPER:
    def method_cloudscraper(url, referer=None, headers=None):
        try:
            scraper = _session(
                _state_for(url), "cloudscraper",
                lambda: cloudscraper.create_scraper(
                    browser={"browser": "chrome", "platform": "windows"}),
            )
            r = scraper.get(
                url,
                headers=_merged_headers(referer, headers),
                timeout=20,
            )
            return _accept(url, r)
        except Exception:
            return None


if _HAS_HTTPX:
    def method_httpx(url, referer=None, headers=None):
        try:
            client = _session(
                _state_for(url), "httpx",
                lambda: httpx.Client(follow_redirects=True),
            )
            r = client.get(
                url,
                headers=_merged_headers(referer, headers),
                timeout=20,
            )
            return _accept(url, r)
        except Exception:
            return None


if _HAS_PLAYWRIGHT:
    def method_playwright(url, referer=None, headers=None):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-blink-features=AutomationControlled",
                    ],
                )
                ctx = browser.new_context(
                    user_agent=user_agent(),
                    viewport={"width": 1366, "height": 900},
                )
                page = ctx.new_page()
                page.goto(url, wait_until="networkidle", timeout=60000,
                          referer=referer)
                page.wait_for_timeout(2500)
                html = page.content()
                browser.close()
                if len(html) > 500 and not _looks_like_challenge(html):
                    _record_status(url, 200)
                    return html
                _record_status(url, 403)
        except Exception:
            pass
        return None


if _HAS_UC:
    def method_undetected_chromedriver(url, referer=None, headers=None):
        try:
            options = uc.ChromeOptions()
            options.add_argument("--no-sandbox")
            options.add_argument(
                "--disable-blink-features=AutomationControlled")
            driver = uc.Chrome(options=options, headless=True)
            driver.get(url)
            html = driver.page_source
            driver.quit()
            if len(html) > 500 and not _looks_like_challenge(html):
                _record_status(url, 200)
                return html
            _record_status(url, 403)
        except Exception:
            pass
        return None


if _HAS_SELENIUM:
    def method_selenium(url, referer=None, headers=None):
        try:
            options = webdriver.ChromeOptions()
            options.add_argument("--headless=new")
            options.add_argument("--no-sandbox")
            options.add_argument(
                "--disable-blink-features=AutomationControlled")
            options.add_argument(f"user-agent={user_agent()}")
            driver = webdriver.Chrome(options=options)
            driver.get(url)
            html = driver.page_source
            driver.quit()
            if len(html) > 500 and not _looks_like_challenge(html):
                _record_status(url, 200)
                return html
            _record_status(url, 403)
        except Exception:
            pass
        return None


def _requests_variant(url, referer, headers, extra):
    try:
        sess = _session(_state_for(url), "requests", requests.Session)
        r = sess.get(
            url,
            headers=_merged_headers(referer, headers, extra),
            timeout=15,
        )
        return _accept(url, r)
    except Exception:
        return None


def method_rotating_user_agents(url, referer=None, headers=None):
    agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Safari/605.1.15",
    ]
    for ua in agents:
        html = _requests_variant(url, referer, headers, {"User-Agent": ua})
        if html:
            return html
    return None


def method_rotating_referrers(url, referer=None, headers=None):
    # A caller-supplied referer (the listing page) is more believable
    # than a search engine; only rotate when none was given.
    referrers = [referer] if referer else [
        "https://google.com", "https://duckduckgo.com",
        "https://bing.com",
    ]
    for ref in referrers:
        html = _requests_variant(url, ref, headers, None)
        if html:
            return html
    return None


def method_fake_ip(url, referer=None, headers=None):
    return _requests_variant(url, referer, headers, {
        "X-Forwarded-For": "5.45.16.91",
        "Client-IP": "5.45.16.91",
    })


def method_accept_all(url, referer=None, headers=None):
    return _requests_variant(url, referer, headers, {
        "Accept": "*/*",
        "Accept-Encoding": "gzip, deflate, br",
    })


def method_combined(url, referer=None, headers=None):
    return _requests_variant(url, referer, headers, {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en,en-US;q=0.9",
        "DNT": "1",
        "Upgrade-Insecure-Requests": "1",
    })


# ---------------------------------------------------------------------------
# Registry — only methods whose dependencies are installed.
# Order matters: cheap/fast first, real browsers later, header tricks last.
# ---------------------------------------------------------------------------
def _build_methods():
    # curl_cffi first: real Chrome TLS fingerprint is what most of the
    # plugins relied on before migrating to this shared layer.
    methods = []
    if _HAS_CURL_CFFI:
        methods.append(method_curl_cffi)
    methods.append(method_requests)
    if _HAS_CLOUDSCRAPER:
        methods.append(method_cloudscraper)
    if _HAS_HTTPX:
        methods.append(method_httpx)
    if _HAS_PLAYWRIGHT:
        methods.append(method_playwright)
    if _HAS_UC:
        methods.append(method_undetected_chromedriver)
    if _HAS_SELENIUM:
        methods.append(method_selenium)

    methods.extend([
        method_rotating_user_agents,
        method_rotating_referrers,
        method_fake_ip,
        method_accept_all,
        method_combined,
    ])
    return methods


METHODS = _build_methods()


def _ordered_methods(state):
    """Winning method for this host first, then the rest of the chain."""
    if state.winning_method is None:
        return list(METHODS)
    first = [m for m in METHODS if m.__name__ == state.winning_method]
    rest = [m for m in METHODS if m.__name__ != state.winning_method]
    return first + rest


def _wait_turn(state):
    """Honour 429 backoff and the polite per-host minimum delay."""
    now = time.monotonic()
    wait = max(
        state.backoff_until - now,
        state.last_request_at + MIN_HOST_DELAY - now,
    )
    if wait > 0:
        time.sleep(wait)
    state.last_request_at = time.monotonic()


def get_html(url, referer=None, headers=None):
    """
    Fetch HTML for url, or None if every method fails / the host's
    circuit breaker is open. `referer` should be the listing page the
    link was found on when known; `headers` are merged over defaults.
    """
    cached = load_cache(url)
    if cached:
        return cached

    state = _state_for(url)
    with state.lock:
        # Re-check cache: a concurrent worker may have filled it while
        # we waited for the per-host lock.
        cached = load_cache(url)
        if cached:
            return cached

        if state.circuit_open:
            return None

        saw_blocked = False
        for method in _ordered_methods(state):
            _wait_turn(state)
            try:
                html = method(url, referer=referer, headers=headers)
            except TypeError:
                # A method with the old one-argument signature (e.g.
                # monkeypatched in tests / external callers).
                html = method(url)
            except Exception:
                html = None

            if html:
                state.winning_method = method.__name__
                state.consecutive_blocked = 0
                state.rate_limit_hits = 0
                save_cache(url, html)
                return html

            if state.last_status in _BLOCKED_STATUSES:
                saw_blocked = True
            if state.last_status == 429:
                # _wait_turn at the top of the next iteration sleeps
                # out the Retry-After / exponential backoff.
                pass

        if saw_blocked:
            state.consecutive_blocked += 1
            if state.consecutive_blocked >= BREAKER_THRESHOLD:
                state.circuit_open = True
                print(
                    f"[antibot] circuit breaker open for {_host(url)}: "
                    f"{state.consecutive_blocked} consecutive "
                    f"403/429 failures — skipping this host for the "
                    f"rest of the run"
                )
        return None
