"""Slug floors for the crypto up/down books."""

import unittest
from datetime import datetime, timezone

from src.gamma_client import GammaClient, window_slug, window_start


class WindowSlugTest(unittest.TestCase):
    def test_utc_floor(self):
        now = datetime(2026, 12, 12, 9, 1, 49, tzinfo=timezone.utc)
        start = window_start(now, 3600)
        self.assertEqual(window_slug("BTC", "1h", start), f"btc-updown-1h-{start}")
        self.assertEqual(start % 3600, 0)
        self.assertEqual(window_start(now, 300) % 300, 0)
        self.assertEqual(window_slug("HYPE", "5m", window_start(now, 300)).split("-")[2], "5m")

    def test_settled_outcome(self):
        client = GammaClient()
        paid = {"outcomes": '["Up", "Down"]', "outcomePrices": '["1", "0"]'}
        live = {"outcomes": '["Up", "Down"]', "outcomePrices": '["0.46", "0.47"]'}
        self.assertEqual(client.settled_yes_no(paid), (1.0, 0.0))
        self.assertIsNone(client.settled_yes_no(live))
        self.assertIsNone(client.settled_yes_no(None))
