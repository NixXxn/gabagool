#!/usr/bin/env python3
"""
Gabagool Bot - Core Arbitrage Strategy

Purpose:
    The gabagool arbitrage strategy - buy YES and NO when both
    are temporarily cheap. If combined cost < $1.00, profit is
    guaranteed regardless of outcome.

Author: AI-Generated
Created: 2026-01-26
Modified: 2026-01-26

Dependencies:
    - src.bot
    - src.position_tracker
    - src.risk_manager
    - src.stats_tracker

Usage:
    from strategies.gabagool_strategy import GabagoolStrategy

    strategy = GabagoolStrategy(
        bot, config, position_tracker, risk_manager, stats_tracker, db
    )
    await strategy.scan_opportunities()

Notes:
    - Scans 15-minute BTC/ETH/SOL markets
    - Executes when YES + NO combined cost < threshold
    - Manages position pairing automatically
    - Bot methods are synchronous, wrapped with asyncio.to_thread()
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field

from src.gamma_client import GammaClient, Market
from src.nex import discover_markets, enabled
from src.position_tracker import format_resolve
from src.signer import lot_amounts

# One pair (YES + NO) spends at most this fraction of spendable collateral.
PAIR_BALANCE_FRACTION = 0.30
MIN_ORDER_SHARES = 5.0
# Asks under this are leftover dust. Live history filled one side of those books and never the other.
MIN_LEG_PRICE = 0.30
# A combined ask under this is a broken book, not a crypto up/down spread.
MIN_COMBINED_COST = 0.75
# A lone filled leg this far above its buy price cancels the resting opposite order.
WINNER_GAIN = 0.50


def side_budget(available: float, fraction: float = PAIR_BALANCE_FRACTION) -> float:
    """Dollars for one leg. The two legs together stay within `fraction` of available."""
    if available <= 0 or fraction <= 0:
        return 0.0
    return available * fraction / 2.0


def ask_depth(book: Dict[str, Any], limit_price: float) -> float:
    """Shares offered at or below the price we are willing to pay."""
    total = 0.0
    for level in book.get("asks") or []:
        if isinstance(level, dict):
            price = float(level.get("price") or 0)
            size = float(level.get("size") or 0)
        else:
            price = float(level[0])
            size = float(level[1])
        if 0 < price <= limit_price + 1e-9:
            total += size
    return total


def winner_ran(entry: float, current: float, gain: float = WINNER_GAIN) -> bool:
    """True when the filled side is up at least `gain` from its buy price."""
    if entry <= 0 or current <= 0:
        return False
    return current >= entry * (1.0 + gain)


def _timestamp(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        try:
            number = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return 0.0
            return parsed.timestamp()
    if number > 1_000_000_000_000:
        number /= 1000.0
    return number


@dataclass
class StrategyConfig:
    """Configuration for gabagool strategy."""
    # Entry thresholds
    yes_threshold: float = 0.46      # Buy YES if below this
    no_threshold: float = 0.46       # Buy NO if below this
    max_combined_cost: float = 0.96  # Max total cost for pair
    min_profit_margin: float = 0.03  # Min profit to enter

    # Trade sizing
    trade_size: float = 5.0          # USD per side

    # Target assets and windows
    assets: List[str] = field(default_factory=lambda: [
        "BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE"
    ])
    timeframes: List[str] = field(default_factory=lambda: ["15m", "1h"])
    min_time_to_resolution: int = 120


class GabagoolStrategy:
    """
    Gabagool arbitrage strategy.

    Monitors 15-minute markets for arbitrage opportunities.
    Executes when both YES and NO can be bought cheaply enough
    that combined cost < $1.00, guaranteeing profit.

    The TradingBot uses synchronous methods, so this strategy
    wraps them with asyncio.to_thread() for async compatibility.
    """

    def __init__(
        self,
        bot: Any,
        config: Dict[str, Any],
        position_tracker: Any,
        risk_manager: Any,
        stats_tracker: Any,
        db: Any
    ):
        """
        Initialize gabagool strategy.

        Args:
            bot: TradingBot instance (synchronous methods)
            config: Strategy configuration dict
            position_tracker: PositionTracker instance
            risk_manager: RiskManager instance
            stats_tracker: StatsTracker instance
            db: TradingDatabase instance
        """
        self.bot = bot
        self.position_tracker = position_tracker
        self.risk_manager = risk_manager
        self.stats_tracker = stats_tracker
        self.db = db
        self.logger = logging.getLogger("gabagool_strategy")

        # Parse config
        self.config = StrategyConfig(
            yes_threshold=config.get("yes_threshold", 0.46),
            no_threshold=config.get("no_threshold", 0.46),
            max_combined_cost=config.get("max_combined_cost", 0.96),
            min_profit_margin=config.get("min_profit_margin", 0.03),
            trade_size=config.get("trade_size", 5.0),
            assets=config.get("assets", ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE"]),
            timeframes=config.get("timeframes", ["15m", "1h"]),
            min_time_to_resolution=config.get("min_time_to_resolution", 120),
        )

        self.logger.info(
            "GabagoolStrategy initialized | %s | windows %s | YES=%.2f NO=%.2f | pair cap %.0f%% of balance",
            ",".join(self.config.assets),
            ",".join(self.config.timeframes),
            self.config.yes_threshold,
            self.config.no_threshold,
            PAIR_BALANCE_FRACTION * 100,
        )

    async def scan_opportunities(self) -> int:
        """
        Scan for arbitrage opportunities in target markets.

        Returns:
            Number of arbitrages executed
        """
        executed = 0

        # Get 15-minute markets from Gamma API via TradingBot
        markets = await self._discover_markets()

        if not markets:
            self.logger.debug("No target markets found")
            return 0

        self.logger.debug("Scanning %d markets for arbitrage", len(markets))
        await self._cancel_loser_if_winner_ran(markets)

        for market in markets:
            try:
                # Get current prices (wrap sync calls in to_thread)
                yes_price = await asyncio.to_thread(
                    self.bot.get_price, market.yes_token_id, "BUY"
                )
                no_price = await asyncio.to_thread(
                    self.bot.get_price, market.no_token_id, "BUY"
                )

                # Skip if prices unavailable
                if yes_price <= 0 or no_price <= 0:
                    continue
                if not self._has_time(market):
                    continue

                # Check for arbitrage opportunity
                if self._is_opportunity(yes_price, no_price):
                    self.logger.info(
                        "Found opportunity: %s | YES: $%.4f, NO: $%.4f | Combined: $%.4f",
                        market.id[:16], yes_price, no_price, yes_price + no_price
                    )
                    success = await self.execute_arbitrage(
                        market, yes_price, no_price
                    )
                    if success:
                        executed += 1

            except Exception as e:
                self.logger.error(
                    "Error scanning market %s: %s",
                    getattr(market, 'id', 'unknown')[:16], e
                )

        return executed

    async def _discover_markets(self) -> List[Market]:
        """
        Discover target 15-minute markets via Gamma API.

        Returns:
            List of Market objects for scanning
        """
        try:
            # Use GammaClient to discover active 15-minute markets
            if enabled():
                markets = await asyncio.to_thread(
                    discover_markets, self.config.assets, self.config.timeframes
                )
            else:
                gamma_client = GammaClient()
                markets = await asyncio.to_thread(
                    gamma_client.get_all_active_markets,
                    self.config.assets,
                    self.config.timeframes,
                )
            self.logger.debug("Discovered %d active markets", len(markets))
            return markets

        except Exception as e:
            self.logger.warning("Market discovery failed: %s", e)
            return []

    async def _cancel_loser_if_winner_ran(self, markets: List[Market]) -> None:
        """Cancel the resting leg when only the other side filled and ran up 50%."""
        complement = {}
        for market in markets:
            yes_token = getattr(market, "yes_token_id", "") or ""
            no_token = getattr(market, "no_token_id", "") or ""
            if yes_token and no_token:
                complement[yes_token] = no_token
                complement[no_token] = yes_token
        for pos in self.position_tracker.active_positions.values():
            if pos.yes_token_id and pos.no_token_id:
                complement[pos.yes_token_id] = pos.no_token_id
                complement[pos.no_token_id] = pos.yes_token_id
        if not complement:
            return

        orders = await asyncio.to_thread(self.bot.get_open_orders)
        trades = await asyncio.to_thread(self.bot.get_trades, None, 200)
        for order in orders:
            if str(order.get("side") or "").upper() != "BUY":
                continue
            if float(order.get("size_matched") or 0) > 0:
                continue
            asset = str(order.get("asset_id") or "")
            other = complement.get(asset)
            opened = _timestamp(order.get("created_at"))
            if not other or opened <= 0:
                continue
            fills = self._buys_near(trades, other, opened)
            if not fills or self._buys_near(trades, asset, opened):
                continue
            shares = sum(float(trade.get("size") or 0) for trade in fills)
            spent = sum(
                float(trade.get("size") or 0) * float(trade.get("price") or 0)
                for trade in fills
            )
            if shares <= 0:
                continue
            entry = spent / shares
            current = await asyncio.to_thread(self.bot.get_price, other, "BUY")
            if not winner_ran(entry, current):
                continue
            order_id = str(order.get("id") or order.get("orderID") or "")
            if not order_id:
                continue
            self.logger.info(
                "Lone winner up %.0f%% ($%.4f -> $%.4f), cancelling opposite %s",
                (current / entry - 1.0) * 100,
                entry,
                current,
                order_id[:10],
            )
            await asyncio.to_thread(self.bot.cancel_order, order_id)

    @staticmethod
    def _buys_near(trades: List[Dict[str, Any]], token_id: str, opened: float) -> List[Dict[str, Any]]:
        """BUY fills of one token in the few seconds around when the other leg was posted."""
        found = []
        for trade in trades:
            if str(trade.get("asset_id") or "") != token_id:
                continue
            if str(trade.get("side") or "").upper() != "BUY":
                continue
            status = str(trade.get("status") or "").upper()
            if status and status not in ("CONFIRMED", "MATCHED"):
                continue
            when = _timestamp(trade.get("match_time") or trade.get("created_at"))
            if opened - 5 <= when <= opened + 120:
                found.append(trade)
        return found

    def _is_opportunity(self, yes_price: float, no_price: float) -> bool:
        """
        Check if prices represent an arbitrage opportunity.

        Args:
            yes_price: Current YES price
            no_price: Current NO price

        Returns:
            True if opportunity exists
        """
        # Both prices must be below thresholds
        if yes_price < MIN_LEG_PRICE or no_price < MIN_LEG_PRICE:
            return False
        if yes_price >= self.config.yes_threshold:
            return False
        if no_price >= self.config.no_threshold:
            return False

        # Combined cost must leave profit margin
        combined_cost = yes_price + no_price
        if combined_cost < MIN_COMBINED_COST:
            return False
        if combined_cost >= self.config.max_combined_cost:
            return False

        # Profit margin check
        profit_margin = 1.0 - combined_cost
        if profit_margin < self.config.min_profit_margin:
            return False

        return True

    def _has_time(self, market: Market) -> bool:
        """Skip a book that expires inside min_time_to_resolution."""
        if market.end_date is None:
            return True
        end = market.end_date
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        left = (end - datetime.now(timezone.utc)).total_seconds()
        return left >= self.config.min_time_to_resolution

    async def execute_arbitrage(
        self,
        market: Market,
        yes_price: float,
        no_price: float
    ) -> bool:
        """
        Execute arbitrage trade on both sides.

        Args:
            market: MarketInfo with token IDs
            yes_price: Current YES price
            no_price: Current NO price

        Returns:
            True if arbitrage executed successfully
        """
        market_id = market.id
        if self._window_already_taken(market_id):
            self.logger.info("Skipping %s: already traded this window", market_id[:16])
            return False

        available = await asyncio.to_thread(self.bot.available_collateral)
        budget = side_budget(available)
        self.logger.info(
            "Balance available $%.2f | pair cap %.0f%% = $%.2f | $%.2f per side",
            available, PAIR_BALANCE_FRACTION * 100, available * PAIR_BALANCE_FRACTION, budget,
        )
        if budget <= 0:
            self.logger.info("Skipping %s: no spendable balance", market_id[:16])
            return False

        # 0.01 share lots. 50/0.46 is 108.69565 and the CLOB rejects it.
        yes_size, yes_maker, _yes_taker = lot_amounts(yes_price, budget / yes_price, "BUY")
        no_size, no_maker, _no_taker = lot_amounts(no_price, budget / no_price, "BUY")
        yes_shares = float(yes_size)
        no_shares = float(no_size)
        yes_cost = int(yes_maker) / 1_000_000
        no_cost = int(no_maker) / 1_000_000
        if yes_shares < MIN_ORDER_SHARES or no_shares < MIN_ORDER_SHARES:
            self.logger.info(
                "Skipping %s: lot below the %s-share minimum",
                market_id[:16], MIN_ORDER_SHARES,
            )
            return False

        yes_book = await asyncio.to_thread(self.bot.get_order_book, market.yes_token_id)
        no_book = await asyncio.to_thread(self.bot.get_order_book, market.no_token_id)
        if (
            ask_depth(yes_book, yes_price) < yes_shares
            or ask_depth(no_book, no_price) < no_shares
        ):
            self.logger.info(
                "Skipping %s: one ask is thinner than the order",
                market_id[:16],
            )
            return False

        # Risk validation uses the sized pair, not a fixed dollar amount.
        is_valid, reason = self.risk_manager.validate_arbitrage(
            market_id,
            yes_price,
            no_price,
            (yes_cost + no_cost) / 2,
            self.position_tracker.active_positions
        )

        if not is_valid:
            self.logger.warning(
                "Risk validation failed for %s: %s",
                market_id[:16], reason
            )
            return False

        self.logger.info(
            "Executing arbitrage: %s | YES: %.2f @ $%.4f | NO: %.2f @ $%.4f",
            market_id[:16], yes_shares, yes_price, no_shares, no_price
        )

        try:
            if enabled():
                # One post_orders call. The old 500ms gap is slower than NEX's hold.
                results = await asyncio.to_thread(
                    self.bot.place_orders,
                    [
                        {
                            "token_id": market.yes_token_id,
                            "price": yes_price,
                            "size": yes_shares,
                            "side": "BUY",
                        },
                        {
                            "token_id": market.no_token_id,
                            "price": no_price,
                            "size": no_shares,
                            "side": "BUY",
                        },
                    ],
                )
                yes_order, no_order = results
                if not yes_order or not no_order:
                    self.logger.error("NEX batch failed")
                    self._record_failed(market_id, yes_price, no_price, yes_cost, no_cost, "batch missed a leg")
                    return False
                self.logger.info(
                    "NEX batch accepted off-chain; shares unsellable until CONFIRMED"
                )
            else:
                yes_order = await asyncio.to_thread(
                    self.bot.place_order,
                    market.yes_token_id,
                    yes_price,
                    yes_shares,
                    "BUY",
                    "FOK",
                )
                if not yes_order:
                    self.logger.info("YES FOK missed %s", market_id[:16])
                    return False
                self.logger.info("YES order placed: %s", yes_order.get("orderID", ""))
                no_order = await asyncio.to_thread(
                    self.bot.place_order,
                    market.no_token_id,
                    no_price,
                    no_shares,
                    "BUY",
                    "FOK",
                )
                if not no_order:
                    self.logger.error(
                        "NO FOK missed %s after YES filled, selling the YES leg",
                        market_id[:16],
                    )
                    self._record_failed(market_id, yes_price, no_price, yes_cost, no_cost, "NO leg missed")
                    await self._flatten(market.yes_token_id, yes_shares)
                    return False
                self.logger.info("NO order placed: %s", no_order.get("orderID", ""))

            # Update position tracker
            self.position_tracker.add_yes_position(
                market_id=market_id,
                shares=yes_shares,
                cost=yes_cost,
                yes_token_id=market.yes_token_id,
                no_token_id=market.no_token_id,
                resolves_at=market.end_date,
                slug=market.slug,
            )

            self.position_tracker.add_no_position(
                market_id=market_id,
                shares=no_shares,
                cost=no_cost
            )

            # Record in stats
            profit_margin = 1.0 - (yes_price + no_price)
            self.stats_tracker.record_trade(
                market_id=market_id,
                yes_price=yes_price,
                no_price=no_price,
                profit_margin=profit_margin,
                trade_size=(yes_cost + no_cost) / 2
            )

            # Save to database
            self.db.save_trade(
                market_id, "YES", yes_shares, yes_price,
                yes_cost, yes_order.get("orderID")
            )
            self.db.save_trade(
                market_id, "NO", no_shares, no_price,
                no_cost, no_order.get("orderID")
            )

            # Save position
            position = self.position_tracker.get_position(market_id)
            if position:
                self.db.save_position(position)

            self.logger.info(
                "Arbitrage executed: %s | Combined: $%.4f | Margin: %.2f%% | resolves %s",
                market.slug or market_id[:16],
                yes_price + no_price,
                profit_margin * 100,
                format_resolve(market.end_date),
            )

            return True

        except Exception as e:
            self.logger.error("Arbitrage execution failed: %s", e)
            return False

    def _window_already_taken(self, market_id: str) -> bool:
        """One entry per market window. Restarts still see the stats file."""
        if market_id in self.position_tracker.active_positions:
            return True
        trades = getattr(self.stats_tracker, "trades", None) or []
        return any(getattr(trade, "market_id", None) == market_id for trade in trades)

    def _record_failed(
        self,
        market_id: str,
        yes_price: float,
        no_price: float,
        yes_cost: float,
        no_cost: float,
        notes: str,
    ) -> None:
        """A pair that did not complete is a failed trade, not a missing row."""
        self.stats_tracker.record_trade(
            market_id=market_id,
            yes_price=yes_price,
            no_price=no_price,
            profit_margin=1.0 - (yes_price + no_price),
            trade_size=(yes_cost + no_cost) / 2,
            notes=notes,
        )
        self.stats_tracker.update_trade_result(market_id, "failed", 0.0, notes)

    async def _flatten(self, token_id: str, shares: float) -> None:
        """Sell a leg that filled while its pair did not."""
        if shares < MIN_ORDER_SHARES:
            self.logger.error("Lone fill %.2f shares is below the sell minimum", shares)
            return
        bid = await asyncio.to_thread(self.bot.get_price, token_id, "SELL")
        if bid <= 0:
            self.logger.error("No bid to flatten token %s", token_id[:16])
            return
        self.logger.info("Flattening lone fill: SELL %.2f @ $%.4f", shares, bid)
        sold = await asyncio.to_thread(
            self.bot.place_order, token_id, bid, shares, "SELL", "FOK"
        )
        if not sold:
            self.logger.error("Flatten FOK missed for %s", token_id[:16])

    def get_status(self) -> Dict[str, Any]:
        """Get strategy status summary."""
        position_summary = self.position_tracker.get_summary()

        return {
            "strategy": "gabagool",
            "config": {
                "yes_threshold": self.config.yes_threshold,
                "no_threshold": self.config.no_threshold,
                "max_combined_cost": self.config.max_combined_cost,
                "trade_size": self.config.trade_size,
                "assets": self.config.assets
            },
            "positions": position_summary,
            "stats": self.stats_tracker.get_performance_summary()
        }
