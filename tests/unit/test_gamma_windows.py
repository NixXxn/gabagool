"""Slug floors for the crypto up/down books."""

import unittest
from datetime import datetime, timezone

from src.gamma_client import window_slug, window_start


class WindowSlugTest(unittest.TestCase):
    def test_utc_floor(self):
        now = datetime(2026, 12, 12, 9, 1, 49, tzinfo=timezone.utc)
        start = window_start(now, 3600)
        self.assertEqual(window_slug("BTC", "1h", start), f"btc-updown-1h-{start}")
        self.assertEqual(start % 3600, 0)
        self.assertEqual(window_start(now, 300) % 300, 0)
        self.assertEqual(window_slug("HYPE", "5m", window_start(now, 300)).split("-")[2], "5m")
