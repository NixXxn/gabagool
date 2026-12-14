"""User-channel messages that should wake a maker hedge."""

import unittest

from src.user_feed import maker_fills


class TestMakerFills(unittest.TestCase):
    def test_update_with_a_match_is_a_fill(self):
        fills = maker_fills({
            "event_type": "order",
            "id": "0xmaker",
            "type": "UPDATE",
            "size_matched": "10",
            "price": "0.45",
            "status": "LIVE",
        })
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0].order_id, "0xmaker")
        self.assertEqual(fills[0].size_matched, 10.0)
        self.assertEqual(fills[0].price, 0.45)

    def test_placement_and_zero_match_are_ignored(self):
        self.assertEqual(maker_fills({
            "event_type": "order",
            "id": "0xmaker",
            "type": "PLACEMENT",
            "size_matched": "0",
            "price": "0.45",
        }), [])
        self.assertEqual(maker_fills({
            "event_type": "trade",
            "taker_order_id": "0xother",
            "size": "10",
        }), [])

    def test_a_list_of_events_keeps_only_matches(self):
        fills = maker_fills([
            {"event_type": "order", "id": "0xa", "type": "PLACEMENT", "size_matched": "0"},
            {"event_type": "order", "id": "0xb", "type": "UPDATE", "size_matched": "5.5", "price": "0.4"},
        ])
        self.assertEqual([fill.order_id for fill in fills], ["0xb"])
        self.assertEqual(fills[0].size_matched, 5.5)


if __name__ == "__main__":
    unittest.main()
