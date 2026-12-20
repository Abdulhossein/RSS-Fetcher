#!/usr/bin/env python3
"""
plugins/youtube_feed.py
------------------------
YouTube -> RSS plugin (single videos AND whole channels)

Give it any YouTube link:
    - a single video:   https://www.youtube.com/watch?v=XXXXXXXXXXX
    - a channel:        https://www.youtube.com/@maryamsadeghi-ai

and it turns it into "virtual RSS" items:

    1. lists every video on the channel (or just the one video you gave it)
    2. pulls the raw transcript for each video (youtube-transcript-api)
    3. rewrites the raw transcript into clean, well-written prose in the
       SAME language as the video, and writes a short summary for
       <description>
    4. emits proper RSS 2.0, with the full rewritten text in
       <content:encoded>

The rewrite + summary step is pure Python by default (filler/stutter
clean-up + a word-frequency extractive summarizer -- no external AI
call, no API cost). An AI-powered rewrite (via the Anthropic API) is
also built in, but it stays OFF unless you provide an API key: it only
turns on automatically when ANTHROPIC_API_KEY is set in the
environment AND the `anthropic` package is installed. No key -> pure
Python only, always.

Needs:
    pip install yt-dlp youtube-transcript-api
    pip install anthropic          # optional, only used if a key is set

Interactive test:
    python plugins/youtube_feed.py

Batch mode via youtube.txt (beside this plugin):
    ai {
        https://www.youtube.com/@maryamsadeghi-ai
    }
    war {
        https://www.youtube.com/@Golden_Simorgh
    }
Each block name ("ai", "war", ...) becomes the item category, emitted
as an extra <category> tag in the RSS output.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

# ---------------------------------------------------------------------------
# Import BasePlugin (with fallback for standalone testing)
# ---------------------------------------------------------------------------
try:
    from rss_fetcher import BasePlugin
except ImportError:
    from abc import ABC, abstractmethod

    class BasePlugin(ABC):
        name: str = "unnamed"
        url: str = ""
        title: str = ""
        description: str = ""
        language: str = "auto"
        categories: List[str] = []
        max_items: int = 100
        headers: Dict[str, str] = {}

        def fetch_html(self) -> str:
            raise NotImplementedError("This plugin uses yt-dlp, not HTML")

        @abstractmethod
        def get_items(self) -> List[Dict[str, Any]]:
            ...

        def parse_date(self, text: str) -> datetime:
            return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Optional third-party imports
# ---------------------------------------------------------------------------
try:
    import yt_dlp
    _HAS_YTDLP = True
except ImportError:
    yt_dlp = None  # type: ignore
    _HAS_YTDLP = False

try:
    from youtube_transcript_api import YouTubeTranscriptApi, NoTranscriptFound
    _HAS_TRANSCRIPT_API = True
except ImportError:
    YouTubeTranscriptApi = None  # type: ignore
    NoTranscriptFound = Exception  # type: ignore
    _HAS_TRANSCRIPT_API = False

try:
    import anthropic
    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore
    _HAS_ANTHROPIC = False

# antibot_bypass lives in the project root; make it importable both when
# loaded by rss_fetcher.py and when running plugins/youtube_feed.py standalone.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

try:
    import requests
except ImportError:
    requests = None  # type: ignore

try:
    import antibot_bypass as _antibot
    _HAS_ANTIBOT = True
except ImportError:
    _antibot = None  # type: ignore
    _HAS_ANTIBOT = False

# antibot_bypass's browser-based methods emit noisy selenium_manager
# warnings (chromedriver downloads 403 from storage.googleapis.com).
logging.getLogger("selenium.webdriver.common.selenium_manager").setLevel(
    logging.ERROR)


# AI model used for the rewrite + summary step. Override with the
# ANTHROPIC_MODEL environment variable if your account uses a
# different model string.
AI_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5")

# The AI rewrite is OFF by default. It switches on automatically, and
# only then, if both of these are true: the `anthropic` package is
# installed, AND an ANTHROPIC_API_KEY is present in the environment.
# No key -> this stays False -> only the pure-Python path ever runs.
AI_ENABLED = bool(_HAS_ANTHROPIC and os.environ.get("ANTHROPIC_API_KEY"))


# ===========================================================================
# Small helpers: link parsing
# ===========================================================================
_VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|/shorts/)([A-Za-z0-9_-]{6,})")


def _looks_like_video(url: str) -> bool:
    return bool(re.search(r"(watch\?v=|youtu\.be/|/shorts/)", url))


def _extract_video_id(url: str) -> Optional[str]:
    m = _VIDEO_ID_RE.search(url)
    return m.group(1) if m else None


# ===========================================================================
# Fast paths: channel RSS feed + oEmbed (plain HTTP, not bot-gated)
# ===========================================================================
_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/131.0.0.0 Safari/537.36")

_RSS_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "media": "http://search.yahoo.com/mrss/",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}


def _resolve_channel_id(handle_or_url: str) -> Optional[str]:
    """Resolve a @handle / custom URL to a UC... channel id.

    Fetches the channel page once and pulls the id out of the embedded
    player JSON. Plain requests; the channel page is not bot-gated.
    """
    if requests is None:
        return None
    m = re.search(r"(UC[\w-]{22})", handle_or_url)
    if m:
        return m.group(1)

    url = handle_or_url.rstrip("/")
    if not url.startswith("http"):
        handle = url.lstrip("@").split("/")[0]
        url = f"https://www.youtube.com/@{handle}"
    try:
        resp = requests.get(url, headers={"User-Agent": _BROWSER_UA},
                            timeout=15)
        if not resp.ok:
            return None
        html = resp.text
    except Exception:
        return None
    for pattern in (r'"externalId":"(UC[\w-]+)"',
                    r'"browseId":"(UC[\w-]+)"',
                    r'channel/(UC[\w-]{22})',
                    r'<meta itemprop="identifier" content="(UC[\w-]+)"'):
        m = re.search(pattern, html)
        if m:
            return m.group(1)
    return None


def _fetch_channel_rss(channel_url: str,
                       max_items: int) -> Optional[List[Dict[str, Any]]]:
    """List a channel's latest videos via its public RSS feed.

    One request returns up to 15 entries, each already carrying title,
    publish date, author, description and thumbnail -- so per-video
    metadata fetches become unnecessary for channel sources.
    """
    if requests is None:
        return None
    channel_id = _resolve_channel_id(channel_url)
    if not channel_id:
        return None
    try:
        resp = requests.get(
            f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
            headers={"User-Agent": _BROWSER_UA}, timeout=15)
        if not resp.ok:
            return None
        root = ET.fromstring(resp.content)
    except Exception as e:
        print(f"[youtube_feed] channel RSS feed failed: {e}")
        return None

    videos: List[Dict[str, Any]] = []
    for entry in root.findall("atom:entry", _RSS_NS):
        vid_el = entry.find("yt:videoId", _RSS_NS)
        if vid_el is None or not vid_el.text:
            continue
        video_id = vid_el.text
        mg = entry.find("media:group", _RSS_NS)
        desc_el = (mg.find("media:description", _RSS_NS)
                   if mg is not None else None)
        thumb_el = (mg.find("media:thumbnail", _RSS_NS)
                    if mg is not None else None)
        author_el = entry.find("atom:author/atom:name", _RSS_NS)
        pub_el = entry.find("atom:published", _RSS_NS)
        upload_date = None
        if pub_el is not None and pub_el.text:
            try:
                upload_date = datetime.fromisoformat(
                    pub_el.text).strftime("%Y%m%d")
            except ValueError:
                pass
        videos.append({
            "id": video_id,
            "title": (entry.find("atom:title", _RSS_NS).text
                      if entry.find("atom:title", _RSS_NS) is not None
                      else None),
            "description": (desc_el.text or "") if desc_el is not None else "",
            "uploader": (author_el.text if author_el is not None else None),
            "upload_date": upload_date,
            "thumbnail": (thumb_el.get("url") if thumb_el is not None
                          else f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"),
            "duration": None,
            "url": f"https://www.youtube.com/watch?v={video_id}",
        })
        if len(videos) >= max_items:
            break
    return videos or None


def _fetch_oembed_metadata(video_url: str) -> Optional[Dict[str, Any]]:
    """Fast metadata via YouTube's oEmbed endpoint (not bot-gated).

    Lacks upload_date/duration/description, but returns title, author
    and thumbnail in ~1s, which is enough to build an item when yt-dlp
    is bot-blocked.
    """
    if requests is None:
        return None
    video_id = _extract_video_id(video_url)
    if not video_id:
        return None
    try:
        resp = requests.get(
            "https://www.youtube.com/oembed?url="
            f"{quote(video_url, safe='')}&format=json",
            headers={"User-Agent": _BROWSER_UA}, timeout=10)
        if not resp.ok:
            return None
        data = resp.json()
    except Exception:
        return None
    return {
        "id": video_id,
        "title": data.get("title"),
        "description": "",
        "uploader": data.get("author_name"),
        "upload_date": None,
        "thumbnail": data.get("thumbnail_url"),
        "duration": None,
        "url": video_url,
    }


# ===========================================================================
# yt-dlp: channel listing + per-video metadata
# ===========================================================================
# Keep yt-dlp from grinding through its long internal retry ladder when
# YouTube serves the bot check -- fail fast so the fallbacks take over.
_FAST_FAIL_OPTS = {
    "retries": 1,
    "extractor_retries": 1,
    "socket_timeout": 15,
}


def _list_channel_video_urls(channel_url: str, max_items: int) -> List[str]:
    """Return up to `max_items` video URLs from a channel's Videos tab."""
    normalized = channel_url.rstrip("/")
    if not re.search(r"/(videos|streams|shorts)$", normalized):
        normalized += "/videos"

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "playlistend": max_items,
        "skip_download": True,
        **_FAST_FAIL_OPTS,
    }

    urls: List[str] = []
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(normalized, download=False)
    except Exception as e:
        print(f"[youtube_feed] channel listing failed: {e}")
        return urls

    entries = (info or {}).get("entries") or []
    for e in entries:
        if not e:
            continue
        # Some channel pages nest a sub-playlist (e.g. the "Videos" tab
        # shows up as one more level of playlist) -- unwrap it if so.
        if e.get("_type") == "playlist" and e.get("entries"):
            for sub in e["entries"]:
                vid = (sub or {}).get("id")
                if vid:
                    urls.append(f"https://www.youtube.com/watch?v={vid}")
                if len(urls) >= max_items:
                    return urls
            continue

        vid = e.get("id")
        if vid:
            urls.append(f"https://www.youtube.com/watch?v={vid}")
        elif e.get("url") and "watch?v=" in e["url"]:
            urls.append(e["url"])

        if len(urls) >= max_items:
            break

    return urls


def _fetch_video_metadata(video_url: str) -> Optional[Dict[str, Any]]:
    ydl_opts = {"quiet": True, "no_warnings": True, "skip_download": True,
                **_FAST_FAIL_OPTS}
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(video_url, download=False)
    except Exception as e:
        print(f"[youtube_feed] metadata fetch failed for {video_url}: {e}")
        info = None
        if not _looks_bot_blocked(str(e)) or not _HAS_ANTIBOT:
            # Not a bot block (or no scraper available): try the quick
            # oEmbed endpoint before giving up.
            return _fetch_oembed_metadata(video_url)

    if not info:
        # yt-dlp hit the bot check (or returned nothing): scrape the
        # watch page through antibot_bypass instead.
        print(f"[youtube_feed] trying antibot_bypass HTML fallback for "
              f"{video_url}")
        html = _fetch_watch_html(video_url)
        if html:
            meta = _metadata_from_html(html, video_url)
            if meta:
                print(f"[youtube_feed] antibot_bypass fallback succeeded "
                      f"for {video_url}")
                return meta
        print(f"[youtube_feed] antibot_bypass fallback failed for "
              f"{video_url}")
        return _fetch_oembed_metadata(video_url)
    return {
        "id": info.get("id"),
        "title": info.get("title"),
        "description": info.get("description") or "",
        "uploader": info.get("uploader") or info.get("channel"),
        "upload_date": info.get("upload_date"),      # "YYYYMMDD"
        "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"),
        "url": info.get("webpage_url") or video_url,
    }


# ===========================================================================
# youtube-transcript-api: raw transcript
# ===========================================================================
def _segment_text(seg: Any) -> str:
    """Handle both the old dict-based and new object-based API shapes."""
    if isinstance(seg, dict):
        return (seg.get("text") or "").strip()
    return (getattr(seg, "text", "") or "").strip()


def _fetch_transcript(video_id: str, languages: List[str],
                      video_url: str = "") -> Optional[str]:
    if not _HAS_TRANSCRIPT_API or not video_id:
        return None

    try:
        transcript_list = YouTubeTranscriptApi.list_transcripts(video_id)
    except Exception:
        transcript_list = None

    transcript = None
    if transcript_list is not None:
        try:
            transcript = transcript_list.find_transcript(languages)
        except NoTranscriptFound:
            try:
                transcript = transcript_list.find_generated_transcript(
                    languages)
            except Exception:
                try:
                    transcript = next(iter(transcript_list))
                except StopIteration:
                    transcript = None
        except Exception:
            transcript = None

    if transcript is not None:
        try:
            fetched = transcript.fetch()
        except Exception:
            fetched = None

        if fetched is not None:
            text = " ".join(_segment_text(seg)
                            for seg in fetched if _segment_text(seg))
            text = text.strip()
            if text:
                return text

    # transcript-api blocked or no transcript: try yt-dlp's android_vr
    # player client (pure HTTP, no browser, no cookies). Its caption
    # URLs are not pot-token gated, so plain requests can fetch them.
    text = _transcript_from_ytdlp_client(video_id, languages)
    if text:
        return text

    # Still nothing: scrape captionTracks from the watch page via
    # antibot_bypass.
    if _HAS_ANTIBOT and video_url:
        return _transcript_from_html(video_url, languages)
    return None


# ===========================================================================
# yt-dlp android_vr client: terminal-only transcript fallback
# ===========================================================================
def _transcript_from_ytdlp_client(video_id: str,
                                  languages: List[str]) -> Optional[str]:
    """Fetch captions via yt-dlp's android_vr player client.

    The web client's timedtext URLs are pot-token gated (HTTP 429/403),
    but android_vr caption URLs fetch fine with plain requests. No
    browser, no cookies — everything stays in the terminal.
    """
    if not _HAS_YTDLP or not video_id:
        return None

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extractor_args": {"youtube": {"player_client": ["android_vr"]}},
        **_FAST_FAIL_OPTS,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(
                f"https://www.youtube.com/watch?v={video_id}", download=False)
    except Exception as e:
        print(f"[youtube_feed] android_vr caption probe failed for "
              f"{video_id}: {e}")
        return None
    if not info:
        return None

    # Collect candidate tracks: human-made subtitles first, then ASR.
    tracks: List[Dict[str, str]] = []
    for group in ("subtitles", "automatic_captions"):
        for lang, formats in (info.get(group) or {}).items():
            base_lang = lang.split("-")[0].lower()
            if base_lang not in [l.lower() for l in languages]:
                continue
            # json3 parses with the same events/segs/utf8 logic as the
            # HTML fallback; prefer it over srv/vtt.
            fmt = next((f for f in formats
                        if f.get("ext") == "json3" and f.get("url")), None)
            if fmt:
                tracks.append({"baseUrl": fmt["url"],
                               "languageCode": lang,
                               "kind": "asr" if group == "automatic_captions"
                               else ""})

    def _rank(track: Dict[str, str]) -> Tuple[int, int]:
        lang = (track.get("languageCode") or "").lower()
        lang_rank = (languages.index(lang) if lang in languages
                     else len(languages))
        asr_rank = 1 if track.get("kind") == "asr" else 0
        return (lang_rank, asr_rank)

    for track in sorted(tracks, key=_rank):
        text = _fetch_caption_text(track)
        if text:
            return text
    return None


# ===========================================================================
# antibot_bypass fallback: fetch watch-page HTML and scrape
# ytInitialPlayerResponse when yt-dlp / transcript-api are bot-blocked
# ===========================================================================
_BOT_ERROR_MARKERS = (
    "sign in to confirm",
    "confirm you're not a bot",
    "confirm you’re not a bot",
)


def _looks_bot_blocked(message: str) -> bool:
    msg = (message or "").lower()
    return any(m in msg for m in _BOT_ERROR_MARKERS)


# Per-video watch-page HTML cache: "" means a failed fetch (don't retry).
_WATCH_HTML_CACHE: Dict[str, str] = {}


def _looks_valid_watch_html(html: str) -> bool:
    if not html or len(html) < 500:
        return False
    low = html.lower()
    for marker in ("cf-browser-verification", "checking your browser",
                   "just a moment"):
        if marker in low and "ytinitialplayerresponse" not in low:
            return False
    return "ytinitialplayerresponse" in low


def _fetch_watch_html(video_url: str) -> Optional[str]:
    """Fetch a YouTube watch page via antibot_bypass methods.

    Drives antibot_bypass.METHODS directly instead of get_html() because
    get_html caches per-domain, which would return the first video's page
    for every subsequent video URL. Results are cached per video URL so
    the metadata and transcript fallbacks share one fetch.
    """
    if not _HAS_ANTIBOT:
        return None

    cached = _WATCH_HTML_CACHE.get(video_url)
    if cached is not None:
        return cached or None

    methods = list(getattr(_antibot, "METHODS", []))
    # Try the lightest methods first; browser-based ones last.
    light = {"method_curl_cffi", "method_cloudscraper", "method_requests"}
    methods.sort(key=lambda fn: 0 if fn.__name__ in light else 1)
    html = None
    for fn in methods:
        try:
            html = fn(video_url)
        except Exception:
            continue
        if _looks_valid_watch_html(html or ""):
            break
    else:
        html = None

    # Cache both hits (html) and misses ("") so a failed fetch isn't
    # retried for every caption track.
    _WATCH_HTML_CACHE[video_url] = html or ""
    return html


def _extract_json_object(html: str, var_name: str) -> Optional[Dict[str, Any]]:
    """
    Pull out the JSON object assigned to `var_name = {...};` in a page's
    inline <script>. Walks braces while tracking string/escape state
    instead of a non-greedy regex, so it can't be fooled by a literal
    "};" sitting inside a title, description or other string field.
    """
    marker = f"{var_name} ="
    start = html.find(marker)
    if start == -1:
        marker = f"{var_name}="
        start = html.find(marker)
        if start == -1:
            return None
    brace_start = html.find("{", start + len(marker))
    if brace_start == -1:
        return None

    depth = 0
    in_string = False
    escape = False
    i = brace_start
    n = len(html)
    while i < n:
        ch = html[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(html[brace_start:i + 1])
                    except json.JSONDecodeError:
                        return None
        i += 1
    return None


def _extract_player_response(html: str) -> Optional[Dict[str, Any]]:
    return _extract_json_object(html, "ytInitialPlayerResponse")


def _metadata_from_html(html: str, video_url: str) -> Optional[Dict[str, Any]]:
    pr = _extract_player_response(html)
    if not pr:
        return None
    details = pr.get("videoDetails") or {}
    if not details.get("videoId"):
        return None

    thumbs = (details.get("thumbnail") or {}).get("thumbnails") or []
    thumbnail = thumbs[-1]["url"] if thumbs else None

    micro = pr.get("microformat") or {}
    mc = micro.get("playerMicroformatRenderer") or {}
    upload_date = mc.get("publishDate") or mc.get("uploadDate")
    if upload_date:
        upload_date = upload_date.replace("-", "")[:8]  # "YYYYMMDD"

    duration = details.get("lengthSeconds")
    try:
        duration = int(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration = None

    return {
        "id": details.get("videoId"),
        "title": details.get("title"),
        "description": details.get("shortDescription") or "",
        "uploader": details.get("author"),
        "upload_date": upload_date,
        "thumbnail": thumbnail,
        "duration": duration,
        "url": f"https://www.youtube.com/watch?v={details['videoId']}",
    }


def _captions_from_html(html: str) -> List[Dict[str, str]]:
    pr = _extract_player_response(html)
    if not pr:
        return []
    renderer = ((pr.get("captions") or {})
                .get("playerCaptionsTracklistRenderer") or {})
    return renderer.get("captionTracks") or []


def _fetch_caption_text(track: Dict[str, str]) -> Optional[str]:
    base_url = track.get("baseUrl")
    if not base_url:
        return None
    url = base_url + ("&" if "?" in base_url else "?") + "fmt=json3"

    text = None
    if requests is not None:
        try:
            headers = ({"User-Agent": _antibot.user_agent()}
                       if _HAS_ANTIBOT else {})
            # timedtext rate-limits per IP; one short retry absorbs
            # transient 429s without slowing the common path.
            resp = None
            for attempt in range(2):
                resp = requests.get(url, headers=headers, timeout=30)
                if resp.status_code != 429:
                    break
                time.sleep(2 * (attempt + 1))
            if resp is not None and resp.ok:
                data = resp.json()
                text = " ".join(
                    "".join(seg.get("utf8", "") for seg in ev.get("segs", []))
                    for ev in data.get("events", []) if ev.get("segs")
                ).strip()
        except Exception:
            text = None

    # Last resort: retry the caption URL through the light antibot
    # methods only. Browser-based methods are skipped on purpose —
    # they are slow, noisy, and timedtext is pot-token gated anyway.
    if not text and _HAS_ANTIBOT:
        methods = list(getattr(_antibot, "METHODS", []))
        light = {"method_curl_cffi", "method_cloudscraper",
                 "method_requests"}
        for fn in methods:
            if fn.__name__ not in light:
                continue
            try:
                html = fn(url)
            except Exception:
                continue
            if html and html.lstrip().startswith("{"):
                try:
                    data = json.loads(html)
                    text = " ".join(
                        "".join(seg.get("utf8", "")
                                for seg in ev.get("segs", []))
                        for ev in data.get("events", []) if ev.get("segs")
                    ).strip()
                except json.JSONDecodeError:
                    text = None
            if text:
                break
    return text or None


def _transcript_from_html(video_url: str,
                          languages: List[str]) -> Optional[str]:
    # _fetch_watch_html caches per URL, so when the metadata fallback
    # already fetched this page this is a no-op.
    html = _fetch_watch_html(video_url)
    if not html:
        return None
    tracks = _captions_from_html(html)
    if not tracks:
        return None

    def _rank(track: Dict[str, str]) -> Tuple[int, int]:
        lang = (track.get("languageCode") or "").lower()
        lang_rank = (languages.index(lang) if lang in languages
                     else len(languages))
        # Prefer human-made captions over auto-generated (ASR).
        asr_rank = 1 if track.get("kind") == "asr" else 0
        return (lang_rank, asr_rank)

    for track in sorted(tracks, key=_rank):
        text = _fetch_caption_text(track)
        if text:
            return text
    return None


# ===========================================================================
# Pure-Python rewrite + summary (the default path -- no AI, no network
# call, no API cost; runs for every video unless AI_ENABLED is True)
# ===========================================================================
_PERSIAN_RE = re.compile(r"[\u0600-\u06FF]")

# A couple of curated filler-word lists. Conservative on purpose: better
# to leave a filler in than to accidentally delete a meaningful word.
_FILLER_WORDS: Dict[str, List[str]] = {
    "en": ["um", "uh", "uhh", "er", "erm", "you know", "i mean", "sort of", "kind of"],
    "fa": ["ام", "اه", "اوم", "امم", "خب دیگه"],
}

# Small stopword lists used only to score sentences for the summarizer
# (common connector/function words, not meaningful content words).
_STOPWORDS: Dict[str, set] = {
    "en": {
        "the", "a", "an", "and", "or", "but", "is", "are", "was", "were", "be", "been",
        "to", "of", "in", "on", "for", "with", "that", "this", "it", "as", "at", "by",
        "from", "we", "you", "i", "they", "he", "she", "its", "their", "our", "your",
        "so", "not", "do", "does", "did", "have", "has", "had", "will", "would", "can",
        "could", "just", "about", "if", "then", "than", "there", "here", "what", "which",
    },
    "fa": {
        "و", "در", "به", "از", "که", "این", "آن", "را", "با", "برای", "است", "هست",
        "بود", "شد", "می", "های", "ها", "یک", "تا", "یا", "اما", "هم", "نیز", "روی",
        "زیر", "بین", "چون", "اگر", "دیگر", "خود", "وی", "آنها", "ما", "شما", "او", "من", "تو",
    },
}

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?\u061F])\s+")
_WORD_RE = re.compile(r"[\w']+", re.UNICODE)


def _detect_lang(text: str) -> str:
    """Rough language guess: Persian if enough Persian-script characters."""
    if not text:
        return "en"
    persian_chars = len(_PERSIAN_RE.findall(text))
    return "fa" if persian_chars > len(text) * 0.15 else "en"


def _remove_fillers(text: str, lang: str) -> str:
    for word in _FILLER_WORDS.get(lang, []):
        text = re.sub(rf"(?<!\w){re.escape(word)}(?!\w)",
                      "", text, flags=re.IGNORECASE)
    return text


def _collapse_repeats(text: str) -> str:
    """Collapse immediate word stutters, e.g. "و من... من فکر کنم"."""
    return re.sub(r"\b(\w+)(\s+\1\b)+", r"\1", text, flags=re.IGNORECASE | re.UNICODE)


def _clean_stray_punctuation(text: str) -> str:
    """
    Remove leftover punctuation runs created by filler removal, e.g.
    "So, , today" -> "So, today", "things, ," -> "things,".
    Keeps the LAST mark in any run, drops the earlier ones.
    """
    return re.sub(r"[,\u060C]\s*(?=[.,!?\u061F])", "", text)


def _normalize_whitespace(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+([.,!?\u061F])", r"\1", text)
    return text


def _split_sentences(text: str) -> List[str]:
    parts = _SENTENCE_SPLIT_RE.split(text)
    return [p.strip() for p in parts if p.strip()]


def _tokenize_words(text: str, lang: str) -> List[str]:
    words = _WORD_RE.findall(text.lower() if lang == "en" else text)
    stop = _STOPWORDS.get(lang, set())
    return [w for w in words if w not in stop and len(w) > 1]


def _basic_cleanup(text: str) -> str:
    """Whitespace-only clean-up, used as a last-resort fallback."""
    return _normalize_whitespace(text)


def _fallback_summary(text: str, max_chars: int = 2500) -> str:
    """Dumb truncation, used only when there's too little text to score."""
    text = (text or "").strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars].rsplit(" ", 1)[0]
    return cut + " ..."


def pure_python_rewrite(raw_text: str) -> str:
    """
    Clean up a raw transcript with plain Python: strip filler words and
    stutters, fix spacing/punctuation, and group sentences into readable
    paragraphs. No AI involved.
    """
    if not raw_text:
        return ""

    lang = _detect_lang(raw_text)
    text = _normalize_whitespace(raw_text)
    text = _remove_fillers(text, lang)
    text = _clean_stray_punctuation(text)
    text = _collapse_repeats(text)
    text = _normalize_whitespace(text)

    sentences = _split_sentences(text)
    if not sentences:
        return text

    if lang == "en":
        sentences = [s[:1].upper() + s[1:] if s else s for s in sentences]

    paragraph_size = 4
    paragraphs = [
        " ".join(sentences[i:i + paragraph_size])
        for i in range(0, len(sentences), paragraph_size)
    ]
    return "\n\n".join(paragraphs)


SUMMARY_MAX_CHARS = 3000
SUMMARY_MIN_SENTENCES = 6
SUMMARY_MAX_SENTENCES = 40


def pure_python_summarize(
    text: str,
    max_sentences: Optional[int] = None,
    max_chars: int = SUMMARY_MAX_CHARS,
) -> str:
    """
    Extractive summary with plain Python: score each sentence by the
    frequency of its (non-stopword) words relative to the whole text, with
    a small lede bias (the opening of a video tends to state its topic),
    then keep the top-scoring sentences, in their original order, up to
    `max_chars`.

    `max_sentences` scales with the transcript automatically when not given
    explicitly (roughly 1 kept sentence per 8 source sentences, between
    SUMMARY_MIN_SENTENCES and SUMMARY_MAX_SENTENCES). A flat sentence count
    regardless of length meant a 2-hour video's description covered no
    more of the content than a 3-minute one's -- scaling it means a long
    transcript still gets a description that actually speaks to the whole
    video, not just its first couple of minutes.
    """
    text = (text or "").strip()
    if not text:
        return ""

    lang = _detect_lang(text)
    sentences = _split_sentences(text)
    if not sentences:
        return _fallback_summary(text, max_chars)

    if max_sentences is None:
        max_sentences = max(
            SUMMARY_MIN_SENTENCES,
            min(SUMMARY_MAX_SENTENCES, round(len(sentences) / 8) or SUMMARY_MIN_SENTENCES),
        )

    if len(sentences) <= max_sentences:
        return _fallback_summary(" ".join(sentences), max_chars)

    freq: Dict[str, int] = {}
    for w in _tokenize_words(text, lang):
        freq[w] = freq.get(w, 0) + 1
    if not freq:
        return _fallback_summary(text, max_chars)

    max_freq = max(freq.values())
    for w in freq:
        freq[w] = freq[w] / max_freq

    scored = []
    for idx, sent in enumerate(sentences):
        words = _tokenize_words(sent, lang)
        score = (sum(freq.get(w, 0.0)
                 for w in words) / len(words)) if words else 0.0
        if idx < 2:
            score *= 1.15  # lede bias
        scored.append((idx, score, sent))

    top = sorted(scored, key=lambda t: t[1], reverse=True)[:max_sentences]
    top_in_order = sorted(top, key=lambda t: t[0])
    summary = " ".join(s for _, _, s in top_in_order)
    return _fallback_summary(summary, max_chars)


# ===========================================================================
# AI rewrite + summary -- OFF unless AI_ENABLED (see top of file)
# ===========================================================================
def ai_rewrite_and_summarize(raw_text: str, title: str) -> Tuple[str, str]:
    """
    Returns (clean_content, summary) using the Anthropic API.
    Only ever called when AI_ENABLED is True (a key is set); callers
    should still fall back to the pure-Python path on any failure here.
    """
    if not raw_text:
        return "", ""

    if not AI_ENABLED:
        # Should not normally be reached (callers check AI_ENABLED first),
        # but keep this safe if called directly.
        content = pure_python_rewrite(raw_text)
        return content, pure_python_summarize(content)

    try:
        client = anthropic.Anthropic()
        prompt = (
            "You are cleaning up a raw YouTube video transcript.\n"
            f'Video title: "{title}"\n\n'
            "1) Rewrite the transcript into clear, well-written prose "
            "IN THE SAME LANGUAGE as the transcript itself. Keep all "
            "the information -- just remove filler words, stutters, "
            "repeated phrases and spoken-language artifacts, and "
            "organize it into readable paragraphs.\n"
            "2) Write a 2-3 sentence summary, also in the same "
            "language.\n\n"
            "Respond with ONLY a JSON object, nothing else, in this "
            'exact shape: {"content": "...", "summary": "..."}\n\n'
            f"Raw transcript:\n{raw_text[:12000]}"
        )
        resp = client.messages.create(
            model=AI_MODEL,
            max_tokens=4000,
            messages=[{"role": "user", "content": prompt}],
        )
        raw_reply = "".join(
            block.text for block in resp.content if getattr(block, "type", None) == "text"
        ).strip()
        raw_reply = re.sub(r"^```(?:json)?|```$", "",
                           raw_reply, flags=re.MULTILINE).strip()
        data = json.loads(raw_reply)
        content = (data.get("content") or "").strip(
        ) or pure_python_rewrite(raw_text)
        summary = (data.get("summary") or "").strip(
        ) or pure_python_summarize(content)
        return content, summary
    except Exception as e:
        print(
            f"[youtube_feed] AI rewrite failed, falling back to pure Python: {e}")
        content = pure_python_rewrite(raw_text)
        return content, pure_python_summarize(content)


# ===========================================================================
# Item assembly
# ===========================================================================
def _build_item(meta: Dict[str, Any], content: str, summary: str,
                extra_categories: Optional[List[str]] = None
                ) -> Dict[str, Any]:
    pub_date = datetime.now(timezone.utc)
    upload_date = meta.get("upload_date")
    if upload_date:
        try:
            pub_date = datetime.strptime(
                upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
        except ValueError:
            pass

    cats = ["youtube"]
    for c in (extra_categories or []):
        c = (c or "").strip()
        if c and c not in cats:
            cats.append(c)

    return {
        "title": meta.get("title") or "Untitled",
        "link": meta["url"],
        "description": summary or pure_python_summarize(meta.get("description") or ""),
        "content": content,
        "pubDate": pub_date,
        "author": meta.get("uploader"),
        "guid": meta["url"],
        "categories": cats,
        # Route into the youtube.txt block's category feed(s)
        # (e.g. ai, war), not just tag the item with them.
        "feed_categories": [c for c in cats if c != "youtube"],
        "image": meta.get("thumbnail"),
        "enclosures": (
            [{"url": meta["thumbnail"], "type": "image/jpeg",
                "length": 0, "title": "Thumbnail"}]
            if meta.get("thumbnail") else []
        ),
        "extra": {
            "video_id": meta.get("id"),
            "duration": meta.get("duration"),
            "channel": meta.get("uploader"),
        },
    }


# ===========================================================================
#  youtube.txt batch config (beside this plugin)
# ===========================================================================
_YTXT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "youtube.txt")


def _parse_youtube_txt(path: str = _YTXT_PATH
                       ) -> List[Tuple[str, List[str]]]:
    """Parse `category { links... }` blocks from youtube.txt.

    Returns a list of (source_url, [categories]) tuples. Lines outside
    any block are treated as uncategorized sources.
    """
    sources: List[Tuple[str, List[str]]] = []
    if not os.path.exists(path):
        return sources

    current_cats: Optional[List[str]] = None
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = re.match(r"^([\w\- ]+?)\s*\{$", line, re.UNICODE)
            if m:
                current_cats = [m.group(1).strip().lower()]
                continue
            if line == "}":
                current_cats = None
                continue
            if "youtube.com" in line or "youtu.be" in line:
                cats = current_cats or ["youtube"]
                sources.append((line, cats))
    return sources


# ===========================================================================
#  YouTube Plugin
# ===========================================================================
class YouTubePlugin(BasePlugin):
    """
    YouTube -> RSS. Pass a single video link or a channel link as `source`.
    """

    name = "youtube"
    title = "YouTube"
    description = "YouTube videos turned into RSS, with AI-cleaned transcripts"
    language = "auto"
    categories = ["youtube", "video"]
    # Total cap across ALL sources in youtube.txt; each source is
    # fetched up to PER_SOURCE_MAX_ITEMS. (Previously both were 30,
    # so the first source filled the feed and later blocks such as
    # "war" never appeared -- same bug as the Telegram plugin.)
    max_items = 60
    PER_SOURCE_MAX_ITEMS = 30

    @property
    def aggregate_categories(self) -> List[str]:
        """Block names from youtube.txt (e.g. ["ai", "war"]), so
        rss_fetcher lists those category feeds in the README and
        routes items into them via "feed_categories"."""
        if self.source_categories:
            return list(self.source_categories)
        cats: List[str] = []
        for _src, block_cats in _parse_youtube_txt():
            for cat in block_cats:
                if cat not in cats:
                    cats.append(cat)
        return cats

    # Transcript language preference, in order. Persian first since this
    # plugin was built for a Persian-language channel; add/reorder as needed.
    TRANSCRIPT_LANGS = ["fa", "en", "en-US"]

    def __init__(self, source: Optional[str] = None,
                 max_items: Optional[int] = None,
                 use_ai: bool = True,
                 categories: Optional[List[str]] = None):
        # `source` is optional so rss_fetcher's plugin loader can
        # instantiate the class with no arguments (it calls `cls()` to
        # discover plugins). A source-less instance produces no items;
        # the interactive/batch entry points always pass one explicitly.
        self.source = (source or "").strip()
        self.url = self.source
        if max_items:
            self.max_items = max_items
        # Effective AI usage: only True if the caller wants it AND a
        # key is actually configured (AI_ENABLED). Otherwise this is
        # always False, and every video goes through pure Python.
        self.use_ai = bool(use_ai and AI_ENABLED)
        # Extra categories (e.g. from youtube.txt blocks) merged into
        # every item this plugin produces.
        self.source_categories = list(categories or [])

    def get_items(self) -> List[Dict[str, Any]]:
        if not _HAS_YTDLP:
            print("[youtube_feed] yt-dlp is not installed (pip install yt-dlp).")
            return []

        if not self.source:
            # rss_fetcher instantiates the plugin with no arguments, so a
            # source-less instance now runs batch mode: read every source
            # from youtube.txt (category blocks) and fetch them all. This
            # is what makes the daily GitHub Action actually produce
            # sites/youtube.xml and the per-category feeds (ai, war, ...).
            sources = _parse_youtube_txt()
            if not sources:
                print("[youtube_feed] no source configured and youtube.txt "
                      "has no entries - nothing to fetch.")
                return []
            print(f"[youtube_feed] batch mode: {len(sources)} source(s) "
                  f"from youtube.txt")
            all_items: List[Dict[str, Any]] = []
            for src, cats in sources:
                print(f"[youtube_feed] -> {src}  "
                      f"[category: {', '.join(cats)}]")
                sub = self.__class__(
                    src,
                    max_items=min(self.PER_SOURCE_MAX_ITEMS,
                                  self.max_items),
                    use_ai=self.use_ai,
                    categories=cats)
                try:
                    all_items.extend(sub.get_items() or [])
                except Exception as e:
                    print(f"[youtube_feed] failed on {src}: {e}")
                    continue
            if not all_items:
                print("[youtube_feed] batch mode produced no items")
            # Newest first across sources, then the total cap, so no
            # single source can crowd the others out of the feed.
            all_items.sort(
                key=lambda it: it.get("pubDate")
                or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True,
            )
            return all_items[: self.max_items]

        # Fast path: the channel RSS feed returns the latest ~15 videos
        # with title/date/author/description in ONE request, so the
        # slow, bot-gated per-video metadata fetch can be skipped.
        rss_videos = None
        if not _looks_like_video(self.source):
            rss_videos = _fetch_channel_rss(self.source, self.max_items)
            if rss_videos:
                print(f"[youtube_feed] channel RSS feed: {len(rss_videos)} "
                      f"video(s) in one request")

        if rss_videos:
            jobs = [(v["url"], v) for v in rss_videos]
        else:
            links = self._resolve_video_links()
            jobs = [(link, None) for link in links]

        if not jobs:
            return []

        # Transcript + AI rewrite per video run in parallel; results
        # keep the feed order.
        items: List[Dict[str, Any]] = []
        max_workers = min(4, len(jobs))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(self._build_item_for_video, url, meta)
                       for url, meta in jobs]
            for fut, (url, _meta) in zip(futures, jobs):
                try:
                    item = fut.result()
                except Exception as e:
                    print(f"[youtube_feed] failed on {url}: {e}")
                    continue
                if item:
                    items.append(item)
        return items

    def _resolve_video_links(self) -> List[str]:
        if _looks_like_video(self.source):
            return [self.source]
        return _list_channel_video_urls(self.source, self.max_items)

    def _build_item_for_video(self, video_url: str,
                              meta: Optional[Dict[str, Any]] = None
                              ) -> Optional[Dict[str, Any]]:
        if meta is None:
            meta = _fetch_video_metadata(video_url)
        if not meta:
            return None

        video_id = meta.get("id") or _extract_video_id(video_url)
        raw_transcript = _fetch_transcript(
            video_id, self.TRANSCRIPT_LANGS,
            video_url=video_url) if video_id else None

        if raw_transcript:
            if self.use_ai:
                content, summary = ai_rewrite_and_summarize(
                    raw_transcript, meta.get("title") or "")
            else:
                content = pure_python_rewrite(raw_transcript)
                summary = pure_python_summarize(content)
        else:
            content = meta.get("description") or ""
            summary = pure_python_summarize(
                content) if content else "(no transcript available)"

        return _build_item(meta, content, summary,
                           extra_categories=self.source_categories)


# ===========================================================================
# Save helpers
# ===========================================================================
def _save_json(items: List[Dict[str, Any]], path: str) -> None:
    serializable = []
    for it in items:
        copy = dict(it)
        if isinstance(copy.get("pubDate"), datetime):
            copy["pubDate"] = copy["pubDate"].isoformat()
        serializable.append(copy)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(serializable, f, indent=2, ensure_ascii=False)
    print(f"✅ Saved {len(items)} items to {path}")


def _save_rss(
    items: List[Dict[str, Any]],
    path: str,
    feed_title: str = "YouTube Feed",
    feed_link: str = "https://www.youtube.com",
) -> None:
    from xml.sax.saxutils import escape

    lines = ['<?xml version="1.0" encoding="UTF-8"?>']
    lines.append(
        '<rss version="2.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/">'
    )
    lines.append("  <channel>")
    lines.append(f"    <title>{escape(feed_title)}</title>")
    lines.append(f"    <link>{escape(feed_link)}</link>")
    lines.append(
        f"    <description>"
        f"{escape('YouTube videos as RSS, with AI-cleaned transcripts')}"
        f"</description>"
    )
    lines.append(
        f"    <lastBuildDate>"
        f"{datetime.now(timezone.utc).strftime('%a, %d %b %Y %H:%M:%S +0000')}"
        f"</lastBuildDate>"
    )

    for it in items:
        lines.append("    <item>")
        lines.append(f"      <title>{escape(it['title'])}</title>")
        lines.append(f"      <link>{escape(it['link'])}</link>")
        lines.append(
            f'      <guid isPermaLink="true">{escape(it["guid"])}</guid>')
        lines.append(
            f"      <description>"
            f"{escape(it.get('description') or it['title'])}"
            f"</description>"
        )
        if it.get("content"):
            lines.append(
                f"      <content:encoded>{escape(it['content'])}</content:encoded>"
            )
        if isinstance(it.get("pubDate"), datetime):
            lines.append(
                f"      <pubDate>"
                f"{it['pubDate'].strftime('%a, %d %b %Y %H:%M:%S +0000')}"
                f"</pubDate>"
            )
        for cat in it.get("categories", []):
            lines.append(f"      <category>{escape(cat)}</category>")
        if it.get("image"):
            lines.append(
                f'      <enclosure url="{escape(it["image"])}" '
                f'type="image/jpeg" length="0"/>'
            )
        if it.get("author"):
            lines.append(f"      <author>{escape(it['author'])}</author>")
        lines.append("    </item>")

    lines.append("  </channel>")
    lines.append("</rss>")

    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"✅ Saved {len(items)} items to {path}")


# ===========================================================================
# Interactive test mode
# ===========================================================================
def _print_item(idx: int, item: Dict[str, Any]) -> None:
    print(f"─── Item #{idx} " + "─" * 50)
    print(f"Title    : {item.get('title')}")
    print(f"Link     : {item.get('link')}")
    print(f"Author   : {item.get('author')}")
    print(f"Date     : {item.get('pubDate')}")
    print(f"Category : {', '.join(item.get('categories') or [])}")
    summary = item.get("description") or ""
    shown = summary[:200] + (" ..." if len(summary) > 200 else "")
    print(f"Summary  : {shown}")
    content = item.get("content") or ""
    print(f"Content  : {len(content)} chars")
    if content:
        preview = content[:300] + (" ..." if len(content) > 300 else "")
        print(f"           {preview}")
    print()


def interactive_test() -> None:
    print("=" * 72)
    print("YouTube -> RSS — Interactive Menu")
    print("=" * 72)
    print(
        f"yt-dlp                 : {'installed' if _HAS_YTDLP else 'NOT INSTALLED (pip install yt-dlp)'}")
    print(
        "youtube-transcript-api  : "
        + ("installed" if _HAS_TRANSCRIPT_API else "NOT INSTALLED (pip install youtube-transcript-api)")
    )
    if AI_ENABLED:
        ai_status = f"ENABLED (model: {AI_MODEL})"
    elif _HAS_ANTHROPIC:
        ai_status = "disabled — ANTHROPIC_API_KEY not set (pure-Python rewrite/summary will run)"
    else:
        ai_status = "disabled — anthropic not installed (pure-Python rewrite/summary will run)"
    print(f"AI rewrite (optional)   : {ai_status}")
    print(
        "antibot_bypass fallback : "
        + ("available" if _HAS_ANTIBOT else "NOT INSTALLED (antibot_bypass.py missing)"))
    print("-" * 72)

    all_items: List[Dict[str, Any]] = []

    while True:
        print()
        print("Options:")
        print("  [1] Add link(s) — a video, a channel, or several (one per line)")
        print(f"  [2] Load all from youtube.txt ({_YTXT_PATH})")
        print("  [3] Show collected items")
        print("  [4] Clear collected items")
        print("  [5] Save to JSON")
        print("  [6] Save to RSS (XML)")
        print("  [0] Exit")
        try:
            choice = input("Choice: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye.")
            return

        if choice == "1":
            print(
                "Paste one or more links (one per line, commas also work). Empty line to finish:")
            links: List[str] = []
            while True:
                try:
                    line = input("> ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if not line:
                    break
                links.extend(x.strip() for x in line.split(",") if x.strip())

            if not links:
                print("No links entered.")
                continue

            try:
                max_items = int(
                    input("Max videos per channel [10]: ").strip() or "10")
            except ValueError:
                max_items = 10

            if AI_ENABLED:
                use_ai = input(
                    "Use AI rewrite + summary? [Y/n]: ").strip().lower() != "n"
            else:
                use_ai = False
                print(
                    "(AI rewrite is off — no ANTHROPIC_API_KEY set. Using the pure-Python rewrite/summary.)")

            for link in links:
                print(f"\nFetching: {link}")
                plugin = YouTubePlugin(
                    link, max_items=max_items, use_ai=use_ai)
                items = plugin.get_items()
                print(f"  → {len(items)} item(s)")
                all_items.extend(items)

        elif choice == "2":
            sources = _parse_youtube_txt()
            if not sources:
                print(f"No sources found in {_YTXT_PATH}")
                continue
            try:
                max_items = int(
                    input("Max videos per channel [10]: ").strip() or "10")
            except ValueError:
                max_items = 10
            if AI_ENABLED:
                use_ai = input(
                    "Use AI rewrite + summary? [Y/n]: ").strip().lower() != "n"
            else:
                use_ai = False
                print(
                    "(AI rewrite is off — no ANTHROPIC_API_KEY set. Using the pure-Python rewrite/summary.)")

            for src, cats in sources:
                print(f"\nFetching: {src}  [category: {', '.join(cats)}]")
                plugin = YouTubePlugin(
                    src, max_items=max_items, use_ai=use_ai, categories=cats)
                items = plugin.get_items()
                print(f"  → {len(items)} item(s)")
                all_items.extend(items)

        elif choice == "3":
            if not all_items:
                print("No items collected yet.")
                continue
            for i, it in enumerate(all_items, 1):
                _print_item(i, it)

        elif choice == "4":
            all_items.clear()
            print("Cleared.")

        elif choice == "5":
            if not all_items:
                print("No items to save.")
                continue
            path = input(
                f"Filename [{os.getcwd()}/youtube_feed.json]: ").strip() or "youtube_feed.json"
            _save_json(all_items, path)

        elif choice == "6":
            if not all_items:
                print("No items to save.")
                continue
            path = input(
                f"Filename [{os.getcwd()}/youtube_feed.xml]: ").strip() or "youtube_feed.xml"
            _save_rss(all_items, path)

        elif choice == "0":
            print("Bye.")
            return

        else:
            print("Invalid choice.")


if __name__ == "__main__":
    interactive_test()
