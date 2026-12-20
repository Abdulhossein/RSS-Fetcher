"""Offline tests for antibot_bypass per-host state: winning-method
memory, circuit breaker, 429 backoff/Retry-After, session cookie reuse,
referer passing. No network: methods and sessions are mocked.

Run: python -m unittest tests.test_antibot_bypass
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import antibot_bypass as ab

HTML = "<html><body>" + ("real content " * 100) + "</body></html>"


class FakeResponse:
    def __init__(self, status=200, text=HTML, headers=None):
        self.status_code = status
        self.text = text
        self.headers = headers or {}


class AntibotTestCase(unittest.TestCase):
    def setUp(self):
        ab.reset_state()
        self._tmp = tempfile.TemporaryDirectory()
        self._cache_patch = mock.patch.object(
            ab, "CACHE_DIR", self._tmp.name)
        self._cache_patch.start()
        # No polite-delay sleeps unless a test opts in.
        self._delay_patch = mock.patch.object(ab, "MIN_HOST_DELAY", 0.0)
        self._delay_patch.start()

    def tearDown(self):
        self._delay_patch.stop()
        self._cache_patch.stop()
        self._tmp.cleanup()
        ab.reset_state()


class WinningMethodTests(AntibotTestCase):
    def test_winning_method_tried_first_next_time(self):
        calls = []

        def method_a(url, referer=None, headers=None):
            calls.append("a")
            ab._record_status(url, 403)
            return None

        def method_b(url, referer=None, headers=None):
            calls.append("b")
            ab._record_status(url, 200)
            return HTML

        with mock.patch.object(ab, "METHODS", [method_a, method_b]):
            self.assertEqual(
                ab.get_html("https://example.com/one"), HTML)
            self.assertEqual(calls, ["a", "b"])
            calls.clear()
            # Different URL, same host: winner b goes first, a untouched.
            self.assertEqual(
                ab.get_html("https://example.com/two"), HTML)
            self.assertEqual(calls, ["b"])

    def test_falls_through_when_winner_stops_working(self):
        state = {"b_ok": True}
        calls = []

        def method_a(url, referer=None, headers=None):
            calls.append("a")
            return HTML

        def method_b(url, referer=None, headers=None):
            calls.append("b")
            return HTML if state["b_ok"] else None

        with mock.patch.object(ab, "METHODS", [method_a, method_b]):
            ab.get_html("https://example.com/one")  # a wins first
            # Force b as winner to simulate a previous run segment.
            ab._state_for("https://example.com/").winning_method = "method_b"
            state["b_ok"] = False
            calls.clear()
            self.assertEqual(
                ab.get_html("https://example.com/two"), HTML)
            self.assertEqual(calls, ["b", "a"])


class CircuitBreakerTests(AntibotTestCase):
    def test_breaker_trips_after_threshold_and_short_circuits(self):
        calls = []

        def blocked(url, referer=None, headers=None):
            calls.append(url)
            ab._record_status(url, 403)
            return None

        with mock.patch.object(ab, "METHODS", [blocked]), \
                mock.patch.object(ab, "BREAKER_THRESHOLD", 3):
            for i in range(3):
                self.assertIsNone(
                    ab.get_html(f"https://blocked.example/{i}"))
            self.assertEqual(len(calls), 3)
            # 4th+ calls return fast with NO network attempt.
            for i in range(3, 8):
                self.assertIsNone(
                    ab.get_html(f"https://blocked.example/{i}"))
            self.assertEqual(len(calls), 3)
            # A different host is unaffected.
            self.assertIsNone(ab.get_html("https://other.example/x"))
            self.assertEqual(len(calls), 4)

    def test_success_resets_consecutive_blocked(self):
        outcomes = iter([403, 403, 200, 403, 403, 200])

        def flaky(url, referer=None, headers=None):
            status = next(outcomes)
            ab._record_status(url, status)
            return HTML if status == 200 else None

        with mock.patch.object(ab, "METHODS", [flaky]), \
                mock.patch.object(ab, "BREAKER_THRESHOLD", 3):
            for i in range(6):
                ab.get_html(f"https://flaky.example/{i}")
            state = ab._state_for("https://flaky.example/")
            self.assertFalse(state.circuit_open)


class BackoffTests(AntibotTestCase):
    def test_parse_retry_after_seconds_and_date(self):
        self.assertEqual(ab._parse_retry_after("7"), 7.0)
        self.assertIsNone(ab._parse_retry_after("soon"))
        self.assertIsNone(ab._parse_retry_after(None))
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        when = format_datetime(now + timedelta(seconds=42))
        self.assertAlmostEqual(
            ab._parse_retry_after(when, now=now), 42.0, delta=1.0)

    def test_429_retry_after_is_slept_before_next_method(self):
        sleeps = []

        def limited(url, referer=None, headers=None):
            ab._record_status(url, 429, {"Retry-After": "5"})
            return None

        def ok(url, referer=None, headers=None):
            return HTML

        with mock.patch.object(ab, "METHODS", [limited, ok]), \
                mock.patch.object(ab.time, "sleep",
                                  side_effect=sleeps.append):
            self.assertEqual(ab.get_html("https://rl.example/a"), HTML)
        self.assertTrue(any(4.0 <= s <= 5.0 for s in sleeps), sleeps)

    def test_429_backoff_capped(self):
        def limited(url, referer=None, headers=None):
            ab._record_status(url, 429, {"Retry-After": "9999"})
            return None

        with mock.patch.object(ab, "METHODS", [limited]):
            self.assertIsNone(ab.get_html("https://rl.example/b"))
        state = ab._state_for("https://rl.example/")
        remaining = state.backoff_until - ab.time.monotonic()
        self.assertLessEqual(remaining, ab.MAX_BACKOFF_SECONDS + 1)


class SessionReuseTests(AntibotTestCase):
    def test_requests_session_reused_per_host_with_cookies(self):
        sessions = []

        class FakeSession:
            def __init__(self):
                self.cookies = {}
                self.seen = []
                sessions.append(self)

            def get(self, url, headers=None, timeout=None):
                self.seen.append((url, dict(headers or {}),
                                  dict(self.cookies)))
                # Server sets a cookie on the listing page.
                self.cookies["cf_clearance"] = "earned"
                return FakeResponse(200)

        with mock.patch.object(ab.requests, "Session", FakeSession):
            html1 = ab.method_requests("https://site.example/archive")
            html2 = ab.method_requests(
                "https://site.example/article",
                referer="https://site.example/archive")
            ab.method_requests("https://other.example/")
        self.assertEqual(html1, HTML)
        self.assertEqual(html2, HTML)
        # One session for site.example (reused), one for other.example.
        self.assertEqual(len(sessions), 2)
        site = sessions[0]
        self.assertEqual(len(site.seen), 2)
        # Second request carried the cookie earned on the first...
        self.assertEqual(site.seen[1][2].get("cf_clearance"), "earned")
        # ...and the referer was passed through.
        self.assertEqual(
            site.seen[1][1].get("Referer"),
            "https://site.example/archive")

    def test_referer_and_headers_reach_method(self):
        seen = {}

        def capture(url, referer=None, headers=None):
            seen.update(referer=referer, headers=headers)
            return HTML

        with mock.patch.object(ab, "METHODS", [capture]):
            ab.get_html(
                "https://ref.example/article",
                referer="https://ref.example/archive",
                headers={"Accept-Language": "ar"},
            )
        self.assertEqual(seen["referer"], "https://ref.example/archive")
        self.assertEqual(seen["headers"], {"Accept-Language": "ar"})


class ChallengeTests(AntibotTestCase):
    def test_challenge_page_is_not_success(self):
        challenge = ("<html><title>Just a moment...</title>"
                     + "x" * 600 + "</html>")
        resp = FakeResponse(200, challenge)
        self.assertIsNone(ab._accept("https://cf.example/a", resp))
        self.assertEqual(ab.last_status("https://cf.example/a"), 403)


if __name__ == "__main__":
    unittest.main()
