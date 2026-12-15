#!/usr/bin/env python3
"""Settlement updates every stats row for a market, once."""

import tempfile
import unittest
from pathlib import Path

from src.stats_tracker import StatsTracker


class TestSettleAllRows(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        self.tmp.close()
        self.stats = StatsTracker(self.tmp.name)

    def tearDown(self):
        Path(self.tmp.name).unlink(missing_ok=True)

    def test_every_row_settles_and_profit_is_counted_once(self):
        for _ in range(3):
            self.stats.record_trade("7773066", 0.40, 0.40, 0.20, trade_size=5.0)
        self.assertTrue(self.stats.update_trade_result("7773066", "success", 12.5))

        rows = [trade for trade in self.stats.trades if trade.market_id == "7773066"]
        self.assertEqual([trade.result for trade in rows], ["success", "success", "success"])
        self.assertEqual([trade.actual_profit for trade in rows], [0.0, 0.0, 12.5])
        summary = self.stats.get_performance_summary()
        self.assertEqual(summary["pending_trades"], 0)
        self.assertEqual(summary["failed_trades"], 0)
        self.assertEqual(summary["total_profit"], 12.5)

    def test_one_sided_pair_counts_as_failed(self):
        self.stats.record_trade("7773066", 0.40, 0.40, 0.20, trade_size=5.0, notes="NO leg missed")
        self.stats.update_trade_result("7773066", "failed", 0.0, "NO leg missed")
        summary = self.stats.get_performance_summary()
        self.assertEqual(summary["failed_trades"], 1)
        self.assertEqual(summary["successful_trades"], 0)

    def test_total_profit_includes_losses(self):
        self.stats.record_trade("win", 0.40, 0.50, 0.10, trade_size=5.0)
        self.stats.update_trade_result("win", "success", 0.50)
        self.stats.record_trade("loss", 0.50, 0.0, 0.0, trade_size=5.0)
        self.stats.update_trade_result("loss", "failed", -2.50)
        summary = self.stats.get_performance_summary()
        self.assertEqual(summary["successful_trades"], 1)
        self.assertEqual(summary["failed_trades"], 1)
        self.assertEqual(summary["total_profit"], -2.0)
        self.assertEqual(summary["total_loss"], -2.50)
        self.assertEqual(summary["net_profit"], -2.0)
        self.assertEqual(summary["avg_profit"], -1.0)
