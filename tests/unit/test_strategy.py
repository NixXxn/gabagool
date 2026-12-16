#!/usr/bin/env python3
"""
Unit Tests - Gabagool Strategy

Purpose:
    Test arbitrage opportunity detection and execution logic.

Author: AI-Generated
Created: 2026-01-26
"""

import asyncio
import tempfile
import time
import unittest
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from src.config import Config
from src.db import TradingDatabase
from src.gamma_client import Market
from src.position_tracker import PositionTracker
from src.stats_tracker import StatsTracker
from strategies.gabagool_strategy import (
    FLATTEN_FLOOR, GabagoolStrategy, StrategyConfig, ask_depth, bid_depth,
    winner_ran, side_budget, both_taker_ok, choose_maker, fee_rate_for_slug,
    gtd_expiration, hedge_limit, maker_limit, net_pair_cost, order_is_open,
    pair_shares, taker_fee_per_share,
)


class TestStrategyConfig(unittest.TestCase):
    """Tests for StrategyConfig dataclass."""

    def test_default_config(self):
        """Test default configuration values."""
        config = StrategyConfig()
        self.assertEqual(config.yes_threshold, 0.46)
        self.assertEqual(config.no_threshold, 0.46)
        self.assertEqual(config.max_combined_cost, 0.96)
        self.assertEqual(config.min_profit_margin, 0.03)
        self.assertEqual(config.trade_size, 5.0)
        self.assertEqual(side_budget(100), 15.0)
        self.assertEqual(side_budget(0), 0.0)
        self.assertTrue(winner_ran(0.32, 0.48))
        self.assertFalse(winner_ran(0.32, 0.47))
        self.assertEqual(config.assets, ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE"])
        self.assertEqual(config.timeframes, ["5m", "15m", "1h"])

    def test_custom_config(self):
        """Test custom configuration."""
        config = StrategyConfig(
            yes_threshold=0.45,
            no_threshold=0.45,
            trade_size=10.0,
            assets=["BTC"]
        )
        self.assertEqual(config.yes_threshold, 0.45)
        self.assertEqual(config.trade_size, 10.0)
        self.assertEqual(config.assets, ["BTC"])


class TestLoadedProfiles(unittest.TestCase):
    """YAML the default loader and the production profile actually read."""

    def test_thresholds(self):
        root = Path(__file__).parent.parent.parent
        for name in ("config/default.yaml", "config/production.yaml"):
            gabagool = Config.load(str(root / name)).gabagool
            self.assertEqual(gabagool.yes_buy_threshold, 0.46, name)
            self.assertEqual(gabagool.no_buy_threshold, 0.46, name)
            self.assertEqual(gabagool.max_combined_cost, 0.96, name)
            self.assertEqual(gabagool.min_profit_margin, 0.03, name)
            self.assertEqual(gabagool.max_concurrent_arbitrages, 3, name)
            self.assertEqual(gabagool.market_timeframes, ["5m", "15m", "1h"], name)
            self.assertIn(
                gabagool.hedge_mode,
                ("legacy", "adaptive_only", "duration_adaptive", "duration_adaptive_no_stop"),
                name,
            )
            self.assertIsInstance(gabagool.adaptive_hedge, dict, name)
            self.assertIsInstance(gabagool.shadow, dict, name)
        default = Config.load(str(root / "config/default.yaml")).gabagool
        production = Config.load(str(root / "config/production.yaml")).gabagool
        self.assertEqual(default.hedge_mode, "duration_adaptive")
        self.assertTrue(default.shadow.get("enabled"))
        self.assertEqual(production.hedge_mode, "duration_adaptive")
        self.assertTrue(production.shadow.get("enabled"))
        self.assertEqual(production.adaptive_hedge.get("max_pair"), 1.05)
        self.assertEqual(production.adaptive_hedge.get("max_quote_age_ms"), 500)


class TestBuysNear(unittest.TestCase):
    """Pair-trade window matching for lone-winner cancel logic."""

    opened = 1_000_000.0

    def test_keeps_buys_in_window(self):
        trades = [
            {
                "asset_id": "tok-a",
                "side": "BUY",
                "status": "CONFIRMED",
                "match_time": self.opened + 10,
                "size": 5,
                "price": 0.32,
            },
            {
                "asset_id": "tok-a",
                "side": "BUY",
                "status": "MATCHED",
                "match_time": self.opened - 3,
                "size": 1,
                "price": 0.31,
            },
        ]
        fills = GabagoolStrategy._buys_near(trades, "tok-a", self.opened)
        self.assertEqual(len(fills), 2)

    def test_ignores_wrong_token_side_time(self):
        trades = [
            {"asset_id": "other", "side": "BUY", "status": "CONFIRMED", "match_time": self.opened, "size": 1, "price": 0.3},
            {"asset_id": "tok-a", "side": "SELL", "status": "CONFIRMED", "match_time": self.opened, "size": 1, "price": 0.3},
            {"asset_id": "tok-a", "side": "BUY", "status": "FAILED", "match_time": self.opened, "size": 1, "price": 0.3},
            {"asset_id": "tok-a", "side": "BUY", "status": "CONFIRMED", "match_time": self.opened + 200, "size": 1, "price": 0.3},
        ]
        self.assertEqual(GabagoolStrategy._buys_near(trades, "tok-a", self.opened), [])


class TestGabagoolStrategy(unittest.TestCase):
    """Tests for GabagoolStrategy class."""

    def setUp(self):
        """Set up test fixtures with mocks."""
        # Create mock objects
        self.mock_bot = type('MockBot', (), {})()
        self.mock_position_tracker = type('MockTracker', (), {
            'active_positions': {},
            'get_summary': lambda self: {"total_positions": 0}
        })()
        self.mock_risk_manager = type('MockRisk', (), {
            'validate_arbitrage': lambda self, *args, **kwargs: (True, "OK")
        })()
        self.mock_stats_tracker = type('MockStats', (), {
            'record_trade': lambda self, *args, **kwargs: None,
            'get_performance_summary': lambda self: {}
        })()
        self.mock_db = type('MockDB', (), {
            'save_trade': lambda self, *args, **kwargs: True,
            'save_position': lambda self, *args: True
        })()

        # Use thresholds that allow prices below them
        self.config = {
            "yes_threshold": 0.50,  # Prices must be < 0.50
            "no_threshold": 0.50,   # Prices must be < 0.50
            "max_combined_cost": 0.97,
            "min_profit_margin": 0.02,
            "trade_size": 5.0
        }

        self.strategy = GabagoolStrategy(
            bot=self.mock_bot,
            config=self.config,
            position_tracker=self.mock_position_tracker,
            risk_manager=self.mock_risk_manager,
            stats_tracker=self.mock_stats_tracker,
            db=self.mock_db
        )

    def test_rejects_dust_and_thin_asks(self):
        self.assertFalse(self.strategy._is_opportunity(0.09, 0.09))
        self.assertFalse(self.strategy._is_opportunity(0.45, 0.11))
        self.assertFalse(self.strategy._is_opportunity(0.35, 0.35))
        self.assertTrue(self.strategy._is_opportunity(0.40, 0.40))

    def test_one_entry_per_window(self):
        self.assertFalse(self.strategy._window_already_taken("7773066"))
        self.strategy.stats_tracker.trades = [
            type("Row", (), {"market_id": "7773066"})()
        ]
        self.assertTrue(self.strategy._window_already_taken("7773066"))
        self.assertEqual(
            ask_depth({"asks": [{"price": "0.40", "size": "3"}, {"price": "0.45", "size": "8"}]}, 0.40),
            3.0,
        )
        self.assertEqual(
            ask_depth({"asks": [{"price": "0.40", "size": "3"}, {"price": "0.45", "size": "8"}]}, 0.45),
            11.0,
        )

    def test_is_opportunity_valid(self):
        """Test valid opportunity detection."""
        # Good opportunity: both prices < threshold (0.50), combined cost = 0.90
        # Margin = 1.0 - 0.90 = 0.10 > 0.02 (min_profit_margin)
        result = self.strategy._is_opportunity(0.45, 0.45)
        self.assertTrue(result)

    def test_is_opportunity_yes_too_high(self):
        """Test rejection when YES price too high (>= threshold)."""
        result = self.strategy._is_opportunity(0.55, 0.40)  # 0.55 >= 0.50
        self.assertFalse(result)

    def test_is_opportunity_no_too_high(self):
        """Test rejection when NO price too high (>= threshold)."""
        result = self.strategy._is_opportunity(0.40, 0.55)  # 0.55 >= 0.50
        self.assertFalse(result)

    def test_is_opportunity_combined_too_high(self):
        """Test rejection when combined cost too high."""
        # Both below threshold, combined 0.94 < 0.97 - OK
        result = self.strategy._is_opportunity(0.47, 0.47)
        self.assertTrue(result)

        # Both at threshold (0.50), so rejected because >= threshold
        result = self.strategy._is_opportunity(0.50, 0.50)
        self.assertFalse(result)

    def test_is_opportunity_margin_too_low(self):
        """Test rejection when profit margin too low."""
        # Combined 0.94, margin 0.06 > 0.02 - OK
        result = self.strategy._is_opportunity(0.47, 0.47)
        self.assertTrue(result)

        # Combined 0.96, margin 0.04 > 0.02 - still OK
        result = self.strategy._is_opportunity(0.48, 0.48)
        self.assertTrue(result)

        # Combined 0.99 > 0.97, rejected by combined cost check
        result = self.strategy._is_opportunity(0.495, 0.495)
        self.assertFalse(result)

    def test_get_status(self):
        """Test status summary."""
        status = self.strategy.get_status()
        self.assertEqual(status["strategy"], "gabagool")
        self.assertIn("config", status)
        self.assertIn("positions", status)
        self.assertIn("stats", status)


class TestHybridEntry(unittest.TestCase):
    """Leg 1 is a post-only quote. Leg 2 is a limit that stays until cancel or +50%."""

    def test_maker_price_sits_under_the_ask(self):
        self.assertEqual(maker_limit(0.40, 0.46), 0.39)
        self.assertEqual(maker_limit(0.46, 0.46), 0.45)
        self.assertEqual(maker_limit(0.30, 0.46), 0.0)

    def test_gtd_needs_three_minutes_of_runway(self):
        now = 1_000_000
        self.assertEqual(gtd_expiration(now, now + 600), now + 660)
        self.assertEqual(gtd_expiration(now, now + 100), 0)

    def test_pair_is_equal_shares_inside_both_budgets(self):
        self.assertEqual(pair_shares(15, 0.39, 0.42), 35.71)

    def test_rests_the_cheaper_ask(self):
        # YES is cheaper even though its hedge book is only 1 share deep.
        choice = choose_maker(
            0.40, 0.41, 1, 100, 0.46, 0.46, 0.96, 0.03,
            yes_spread=0.01, no_spread=0.08, rate=0.05,
        )
        self.assertEqual(choice, ("YES", 0.39, 0.41))

    def test_sub_penny_maker_limit_uses_the_book_tick(self):
        self.assertAlmostEqual(maker_limit(0.452, 0.46, tick=0.001), 0.451)
        self.assertAlmostEqual(maker_limit(0.452, 0.46, tick=0.01), 0.44)
        self.assertAlmostEqual(
            hedge_limit(0.43, "YES", 0.46, 0.46, 0.96, 0.03, 0.05, tick=0.001), 0.459
        )

    def test_three_cents_of_slack_blocks_a_tight_pair(self):
        self.assertIsNone(choose_maker(
            0.45, 0.45, 100, 100, 0.46, 0.46, 0.96, 0.03, rate=0.01,
        ))
        self.assertIsNone(choose_maker(
            0.44, 0.43, 100, 100, 0.46, 0.46, 0.96, 0.03, rate=0.01,
        ))
        self.assertEqual(
            choose_maker(0.44, 0.42, 100, 100, 0.46, 0.46, 0.96, 0.03, rate=0.05),
            ("YES", 0.43, 0.42),
        )
        self.assertEqual(
            hedge_limit(0.43, "YES", 0.46, 0.46, 0.96, 0.03, 0.05),
            0.45,
        )

    def test_bid_depth_ignores_bids_under_the_floor(self):
        book = {"bids": [
            {"price": "0.40", "size": "4"},
            {"price": "0.25", "size": "6"},
            {"price": "0.20", "size": "50"},
        ]}
        self.assertEqual(bid_depth(book, FLATTEN_FLOOR), 10.0)
        self.assertEqual(FLATTEN_FLOOR, 0.25)

    def test_fee_curve_and_both_taker_gate(self):
        self.assertEqual(fee_rate_for_slug("btc-updown-15m-1"), 0.05)
        self.assertEqual(fee_rate_for_slug("btc-updown-1h-1"), 0.01)
        self.assertEqual(fee_rate_for_slug("eth-updown-15m-1"), 0.01)
        self.assertAlmostEqual(taker_fee_per_share(0.50, 0.05), 0.0125)
        self.assertAlmostEqual(taker_fee_per_share(0.40, 0.05), 0.012)
        # 0.47 + 0.47 as two taker legs on BTC 15m.
        net = net_pair_cost(0.47, 0.47, 0.05, {"YES", "NO"})
        self.assertAlmostEqual(net, 0.94 + 2 * 0.05 * 0.47 * 0.53)
        self.assertGreater(net, 0.96)
        self.assertTrue(both_taker_ok(0.40, 0.40, 100, 100, 10, 0.05))
        self.assertFalse(both_taker_ok(0.47, 0.47, 100, 100, 10, 0.05))
        self.assertFalse(both_taker_ok(0.40, 0.40, 3, 100, 10, 0.05))

    def test_open_order_statuses(self):
        self.assertTrue(order_is_open({"status": "live", "size_matched": "0"}))
        self.assertFalse(order_is_open({"status": "matched", "size_matched": "5"}))
        self.assertFalse(order_is_open({"status": "canceled", "size_matched": "0"}))

    def test_rests_a_gtd_then_takes_the_other_side(self):
        asyncio.run(self._rests_then_takes())

    async def _rests_then_takes(self):
        bot = _BookBot(0.44, 0.42)
        root = tempfile.mkdtemp()
        db = TradingDatabase(str(Path(root) / "t.db"))
        stats = StatsTracker(str(Path(root) / "stats.json"))
        strategy = GabagoolStrategy(
            bot=bot,
            config={
                "yes_threshold": 0.46,
                "no_threshold": 0.46,
                "max_combined_cost": 0.96,
                "min_profit_margin": 0.03,
            },
            position_tracker=PositionTracker(),
            risk_manager=type("Risk", (), {
                "validate_arbitrage": lambda self, *args, **kwargs: (True, "OK"),
            })(),
            stats_tracker=stats,
            db=db,
        )
        end = datetime.now(timezone.utc) + timedelta(hours=1)
        market = Market(
            id="btc-updown-15m-1",
            slug="btc-updown-15m-1",
            question="",
            description="",
            yes_token_id="yes-token-aaaa",
            no_token_id="no-token-bbbb",
            end_date=end,
            active=True,
            closed=False,
            resolved=False,
        )

        async def discover():
            return [market]

        strategy._discover_markets = discover
        await strategy.scan_opportunities()

        self.assertEqual(len(bot.calls), 1)
        first = bot.calls[0]
        self.assertEqual(first["token_id"], "yes-token-aaaa")
        self.assertEqual(first["order_type"], "GTD")
        self.assertTrue(first["post_only"])
        self.assertEqual(first["price"], 0.43)
        self.assertEqual(first["size"], 34.88)
        backstop = end.timestamp() - 120
        self.assertEqual(first["expiration"], str(int(backstop) + 60))
        quote_until = float(db.maker_legs_open()[0]["die_at"])
        self.assertLess(quote_until - time.time(), 11)
        self.assertGreater(quote_until - time.time(), 8)
        self.assertTrue(bot.heartbeat)

        bot.orders["0xmaker"] = {
            "status": "matched",
            "size_matched": "34.88",
            "original_size": "34.88",
        }
        await strategy.scan_opportunities()

        self.assertEqual(len(bot.calls), 2)
        second = bot.calls[1]
        self.assertEqual(second["token_id"], "no-token-bbbb")
        self.assertEqual(second["order_type"], "GTC")
        self.assertFalse(second["post_only"])
        self.assertEqual(second["price"], 0.45)
        self.assertEqual(second["size"], 34.88)
        self.assertIsNone(strategy.position_tracker.get_position(market.id))
        resting = dict(db.maker_legs_open()[0])
        self.assertTrue(resting["hedge_order_id"])

        hedge = bot.orders[resting["hedge_order_id"]]
        hedge["status"] = "matched"
        hedge["size_matched"] = "34.88"
        await strategy.scan_opportunities()
        position = strategy.position_tracker.get_position(market.id)
        self.assertEqual(position.yes_shares, 34.88)
        self.assertEqual(position.no_shares, 34.88)
        self.assertEqual(db.maker_legs_open(), [])
        db.close()

    def test_thin_exit_bid_skips_the_quote(self):
        asyncio.run(self._thin_exit_bid())

    async def _thin_exit_bid(self):
        bot = _BookBot(0.44, 0.42)

        def thin_book(token_id):
            ask = 0.44 if str(token_id).startswith("yes") else 0.42
            return {
                "bids": [{"price": "0.40", "size": "1"}],
                "asks": [{"price": str(ask), "size": "100"}],
            }

        bot.get_order_book = thin_book
        root = tempfile.mkdtemp()
        db = TradingDatabase(str(Path(root) / "t.db"))
        strategy = GabagoolStrategy(
            bot=bot,
            config={
                "yes_threshold": 0.46,
                "no_threshold": 0.46,
                "max_combined_cost": 0.96,
                "min_profit_margin": 0.03,
            },
            position_tracker=PositionTracker(),
            risk_manager=type("Risk", (), {
                "validate_arbitrage": lambda self, *args, **kwargs: (True, "OK"),
            })(),
            stats_tracker=StatsTracker(str(Path(root) / "stats.json")),
            db=db,
        )
        market = Market(
            id="btc-updown-15m-thin",
            slug="btc-updown-15m-thin",
            question="",
            description="",
            yes_token_id="yes-token-aaaa",
            no_token_id="no-token-bbbb",
            end_date=datetime.now(timezone.utc) + timedelta(hours=1),
            active=True,
            closed=False,
            resolved=False,
        )

        async def discover():
            return [market]

        strategy._discover_markets = discover
        await strategy.scan_opportunities()
        self.assertEqual(bot.calls, [])
        db.close()

    def test_hedge_stays_until_the_maker_is_up_half(self):
        asyncio.run(self._hedge_stays_until_up_half())

    async def _hedge_stays_until_up_half(self):
        bot = _BookBot(0.50, 0.70)
        root = tempfile.mkdtemp()
        db = TradingDatabase(str(Path(root) / "t.db"))
        stats = StatsTracker(str(Path(root) / "stats.json"))
        strategy = GabagoolStrategy(
            bot=bot,
            config={
                "yes_threshold": 0.46,
                "no_threshold": 0.46,
                "max_combined_cost": 0.96,
                "min_profit_margin": 0.03,
            },
            position_tracker=PositionTracker(),
            risk_manager=type("Risk", (), {
                "validate_arbitrage": lambda self, *args, **kwargs: (True, "OK"),
            })(),
            stats_tracker=stats,
            db=db,
        )
        db.maker_leg_save(
            "btc-updown-15m-flat", "0xfilled", "YES", "yes-token-aaaa",
            "no-token-bbbb", 0.45, 10, time.time() + 30, time.time() + 600,
            "btc-updown-15m-flat",
        )
        bot.orders["0xfilled"] = {
            "status": "matched",
            "size_matched": "10",
            "original_size": "10",
        }
        row = dict(db.maker_legs_open()[0])
        await strategy._advance_maker_body(row)
        hedges = [call for call in bot.calls if call["side"] == "BUY"]
        self.assertEqual(len(hedges), 1)
        self.assertEqual(hedges[0]["order_type"], "GTC")
        self.assertEqual(hedges[0]["price"], 0.45)
        self.assertEqual(hedges[0]["token_id"], "no-token-bbbb")
        self.assertEqual(db.maker_legs_open()[0]["hedge_order_id"], "0xord1")
        sells = [call for call in bot.calls if call["side"] == "SELL"]
        self.assertEqual(sells, [])

        await strategy._advance_maker_body(dict(db.maker_legs_open()[0]))
        self.assertEqual(len([call for call in bot.calls if call["side"] == "BUY"]), 1)

        bot.prices["yes-token-aaaa"] = 0.70
        await strategy._advance_maker_body(dict(db.maker_legs_open()[0]))
        self.assertIn("0xord1", bot.cancelled)
        self.assertEqual(db.maker_legs_open(), [])
        self.assertEqual([call for call in bot.calls if call["side"] == "SELL"], [])
        self.assertEqual(stats.trades[-1].notes, "maker up 50%, hedge cancelled")

        def under_floor(_token_id):
            return {
                "bids": [{"price": "0.10", "size": "100"}],
                "asks": [{"price": "0.70", "size": "1"}],
            }

        bot.get_order_book = under_floor
        self.assertEqual(await strategy._flatten("yes-token-aaaa", 10), "stop")
        self.assertEqual(len([call for call in bot.calls if call["side"] == "SELL"]), 0)

        bot.fail_balance = True
        bot.get_order_book = lambda _token: {
            "bids": [{"price": "0.40", "size": "100"}],
            "asks": [{"price": "0.50", "size": "1"}],
        }
        self.assertEqual(await strategy._flatten("yes-token-aaaa", 10), "retry")
        self.assertEqual(bot.refreshed, ["yes-token-aaaa", "yes-token-aaaa"])
        self.assertEqual(len([call for call in bot.calls if call["side"] == "SELL"]), 2)
        db.close()

    def test_short_window_quotes_gtc_for_ten_seconds(self):
        asyncio.run(self._short_window_quotes())

    async def _short_window_quotes(self):
        bot = _BookBot(0.44, 0.42)
        root = tempfile.mkdtemp()
        db = TradingDatabase(str(Path(root) / "t.db"))
        strategy = GabagoolStrategy(
            bot=bot,
            config={
                "yes_threshold": 0.46,
                "no_threshold": 0.46,
                "max_combined_cost": 0.96,
                "min_profit_margin": 0.03,
            },
            position_tracker=PositionTracker(),
            risk_manager=type("Risk", (), {
                "validate_arbitrage": lambda self, *args, **kwargs: (True, "OK"),
            })(),
            stats_tracker=StatsTracker(str(Path(root) / "stats.json")),
            db=db,
        )
        market = Market(
            id="short",
            slug="short",
            question="",
            description="",
            yes_token_id="yes-token-aaaa",
            no_token_id="no-token-bbbb",
            end_date=datetime.now(timezone.utc) + timedelta(seconds=200),
            active=True,
            closed=False,
            resolved=False,
        )

        async def discover():
            return [market]

        strategy._discover_markets = discover
        await strategy.scan_opportunities()
        self.assertEqual(len(bot.calls), 1)
        self.assertEqual(bot.calls[0]["order_type"], "GTC")
        self.assertEqual(bot.calls[0]["expiration"], "0")
        self.assertTrue(bot.calls[0]["post_only"])
        db.close()

    def test_mispriced_book_takes_both_legs(self):
        asyncio.run(self._takes_both())

    async def _takes_both(self):
        bot = _BookBot(0.40, 0.40)
        root = tempfile.mkdtemp()
        db = TradingDatabase(str(Path(root) / "t.db"))
        strategy = GabagoolStrategy(
            bot=bot,
            config={
                "yes_threshold": 0.46,
                "no_threshold": 0.46,
                "max_combined_cost": 0.96,
                "min_profit_margin": 0.03,
            },
            position_tracker=PositionTracker(),
            risk_manager=type("Risk", (), {
                "validate_arbitrage": lambda self, *args, **kwargs: (True, "OK"),
            })(),
            stats_tracker=StatsTracker(str(Path(root) / "stats.json")),
            db=db,
        )
        market = Market(
            id="btc-updown-15m-cheap",
            slug="btc-updown-15m-cheap",
            question="",
            description="",
            yes_token_id="yes-token-aaaa",
            no_token_id="no-token-bbbb",
            end_date=datetime.now(timezone.utc) + timedelta(hours=1),
            active=True,
            closed=False,
            resolved=False,
        )

        async def discover():
            return [market]

        strategy._discover_markets = discover
        await strategy.scan_opportunities()
        self.assertEqual(len(bot.calls), 2)
        self.assertTrue(all(call["order_type"] == "FOK" and not call["post_only"] for call in bot.calls))
        self.assertEqual(
            {call["token_id"] for call in bot.calls},
            {"yes-token-aaaa", "no-token-bbbb"},
        )
        position = strategy.position_tracker.get_position(market.id)
        self.assertEqual(position.yes_shares, 37.5)
        self.assertEqual(position.no_shares, 37.5)
        self.assertEqual(db.maker_legs_open(), [])
        db.close()


class _BookBot:
    """A two-sided book and a place_order recorder."""

    def __init__(self, yes_ask, no_ask):
        self.yes_ask = yes_ask
        self.no_ask = no_ask
        self.calls = []
        self.orders = {}
        self.cancelled = []
        self.refreshed = []
        self.prices = {}
        self.fail_balance = False
        self.seq = 0
        self.last_order_error = ""
        self.heartbeat = False
        self.config = type("Cfg", (), {"dry_run": False})()

    def get_price(self, token_id, side="BUY"):
        if token_id in self.prices:
            return self.prices[token_id]
        if side == "SELL":
            return 0.30
        return self.yes_ask if token_id.startswith("yes") else self.no_ask

    def get_order_book(self, token_id):
        ask = self.yes_ask if token_id.startswith("yes") else self.no_ask
        bid = round(ask - 0.02, 2)
        return {
            "bids": [{"price": str(bid), "size": "100"}],
            "asks": [{"price": str(ask), "size": "100"}],
        }

    def available_collateral(self):
        return 100.0

    def get_open_orders(self, market=None):
        return []

    def get_trades(self, token_id=None, limit=100):
        return []

    def get_order(self, order_id):
        return self.orders.get(order_id)

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return True

    def refresh_conditional_balance(self, token_id):
        self.refreshed.append(token_id)

    def ensure_order_heartbeat(self):
        self.heartbeat = True

    def place_order(
        self, token_id, price, size, side="BUY", order_type="GTC",
        expiration="0", post_only=False,
    ):
        self.calls.append({
            "token_id": token_id,
            "price": price,
            "size": size,
            "side": side,
            "order_type": order_type,
            "expiration": expiration,
            "post_only": post_only,
        })
        if self.fail_balance and side == "SELL":
            self.last_order_error = "not enough balance / allowance: balance: 0"
            return None
        self.last_order_error = ""
        self.seq += 1
        if post_only or order_type == "GTD":
            order_id = "0xmaker"
            status = "live"
        elif order_type == "GTC" and side == "BUY":
            order_id = f"0xord{self.seq}"
            status = "live"
        else:
            order_id = f"0xord{self.seq}"
            status = "matched"
        self.orders[order_id] = {
            "status": status,
            "size_matched": "0" if status == "live" else str(size),
            "original_size": str(size),
            "price": price,
        }
        return {"orderID": order_id, "status": status, "price": price, "size": size}


if __name__ == "__main__":
    unittest.main()
