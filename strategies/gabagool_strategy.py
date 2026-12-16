#!/usr/bin/env python3
"""
Gabagool Bot - Core Arbitrage Strategy

Purpose:
    The gabagool arbitrage strategy. In accumulate mode (strategies/
    accumulate.py) both sides are bought in small clips against a
    spot-price fair value and completed pairs are merged into pUSD.
    In maker mode leg 1 rests as a post-only GTD maker, only when it is
    under fair value. When it fills, leg 2 rests as a limit until that
    position is cancelled, the filled side is up 50%, or the model
    gives it 85%.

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
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Dict, Any, List, Optional, Tuple
from dataclasses import dataclass, field

from src.gamma_client import GammaClient, Market
from src.nex import discover_markets, enabled
from src.position_tracker import format_resolve
from src.signer import lot_amounts
from strategies.accumulate import AccumulateConfig, Accumulator

# One pair (YES + NO) spends at most this fraction of spendable collateral.
PAIR_BALANCE_FRACTION = 0.30
MIN_ORDER_SHARES = 5.0
# Asks under this are leftover dust. Live history filled one side of those books and never the other.
MIN_LEG_PRICE = 0.30
# A combined ask under this is a broken book, not a crypto up/down spread.
MIN_COMBINED_COST = 0.75
# A lone filled leg this far above its buy price cancels the resting opposite order.
WINNER_GAIN = 0.50
TICK = Decimal("0.01")
# Many 15m/1h books now quote in $0.001; 5m is still usually $0.01.
FINE_TICK = Decimal("0.001")
# A GTD stops matching one minute before the timestamp on the order.
GTD_SECURITY_SECONDS = 60
# The CLOB rejects an expiration that is under three minutes away.
GTD_MIN_AHEAD_SECONDS = 180
# Cancel an unfilled maker and quote again. The scan is 5s, so this lands in 10–15s.
QUOTE_SECONDS = 10
# fee = shares * rate * price * (1 - price). Makers pay nothing.
BTC_SHORT_FEE_RATE = 0.05
CRYPTO_FEE_RATE = 0.01
# Both legs as taker only when the book is this far under a dollar, fees included.
BOTH_TAKER_RAW_MAX = 0.85
BOTH_TAKER_NET_MAX = 0.90
# A lone fill is sold once, walking every bid down to this price.
FLATTEN_FLOOR = 0.25
# The other ask has to survive this much of a move or the maker is not posted.
# One tick was not enough: the $0.45 quotes were filled and the hedge was gone.
HEDGE_SLACK = Decimal("0.03")


def side_budget(available: float, fraction: float = PAIR_BALANCE_FRACTION) -> float:
    """Dollars for one leg. The two legs together stay within `fraction` of available."""
    if available <= 0 or fraction <= 0:
        return 0.0
    return available * fraction / 2.0


def _level(level: Any) -> Tuple[float, float]:
    if isinstance(level, dict):
        return float(level.get("price") or 0), float(level.get("size") or 0)
    return float(level[0]), float(level[1])


def ask_depth(book: Dict[str, Any], limit_price: float) -> float:
    """Shares offered at or below the price we are willing to pay."""
    total = 0.0
    for level in book.get("asks") or []:
        price, size = _level(level)
        if 0 < price <= limit_price + 1e-9:
            total += size
    return total


def bid_depth(book: Dict[str, Any], floor: float) -> float:
    """Shares bid at or above `floor`. That is the size a sell at `floor` can hit."""
    total = 0.0
    for level in book.get("bids") or []:
        price, size = _level(level)
        if price + 1e-9 >= floor > 0:
            total += size
    return total


def simulated_order_id(order_id: str) -> bool:
    """True for an id the dry-run path invented. The CLOB rejects it as invalid."""
    return str(order_id).startswith("dry_run_")


def winner_ran(entry: float, current: float, gain: float = WINNER_GAIN) -> bool:
    """True when the filled side is up at least `gain` from its buy price."""
    if entry <= 0 or current <= 0:
        return False
    return current >= entry * (1.0 + gain)


def _levels(book: Dict[str, Any], name: str) -> List[float]:
    prices = []
    for level in book.get(name) or []:
        price = float(level.get("price") if isinstance(level, dict) else level[0])
        if price > 0:
            prices.append(price)
    return prices


def best_ask(book: Dict[str, Any]) -> float:
    """Lowest ask on a book. 0 when the book has no asks."""
    prices = _levels(book, "asks")
    return min(prices) if prices else 0.0


def best_bid(book: Dict[str, Any]) -> float:
    """Highest bid on a book. 0 when the book has no bids."""
    prices = _levels(book, "bids")
    return max(prices) if prices else 0.0


def book_spread(book: Dict[str, Any]) -> float:
    """Ask minus bid. 0 when either side of the book is empty."""
    ask = best_ask(book)
    bid = best_bid(book)
    if ask <= 0 or bid <= 0 or ask <= bid:
        return 0.0
    return ask - bid


def fee_rate_for_slug(slug: str) -> float:
    """BTC 5m and 15m pay 0.05. Every other crypto book pays 0.01."""
    parts = (slug or "").lower().split("-")
    asset = parts[0] if parts else ""
    timeframe = ""
    if "updown" in parts:
        index = parts.index("updown")
        if index + 1 < len(parts):
            timeframe = parts[index + 1]
    if asset == "btc" and timeframe in ("5m", "15m"):
        return BTC_SHORT_FEE_RATE
    return CRYPTO_FEE_RATE


def taker_fee_per_share(price: float, rate: float) -> float:
    """USDC fee for one share bought as a taker. A maker share is zero."""
    if rate <= 0 or not 0 < price < 1:
        return 0.0
    return rate * price * (1.0 - price)


def net_pair_cost(yes_price: float, no_price: float, rate: float, taker_sides: set) -> float:
    """What one YES share plus one NO share costs after the taker fees on `taker_sides`."""
    cost = yes_price + no_price
    if "YES" in taker_sides:
        cost += taker_fee_per_share(yes_price, rate)
    if "NO" in taker_sides:
        cost += taker_fee_per_share(no_price, rate)
    return cost


def price_tick_of(market_or_tick: Any = None) -> Decimal:
    """CLOB price grid for a market, or the legacy one-cent default."""
    if market_or_tick is None:
        return TICK
    if isinstance(market_or_tick, (int, float, Decimal, str)):
        try:
            tick = Decimal(str(market_or_tick))
        except Exception:
            return TICK
        return tick if tick > 0 else TICK
    tick = getattr(market_or_tick, "price_tick", None)
    if tick in (None, "", 0):
        return TICK
    try:
        value = Decimal(str(tick))
    except Exception:
        return TICK
    return value if value > 0 else TICK


def maker_limit(
    ask: float, ceiling: float, floor: float = MIN_LEG_PRICE, tick: Any = None
) -> float:
    """One tick under the ask and under the ceiling, so a buy rests as maker."""
    if ask <= 0 or ceiling <= 0:
        return 0.0
    step = price_tick_of(tick)
    cap = min(Decimal(str(ask)) - step, Decimal(str(ceiling)) - step)
    cap = cap.quantize(step, rounding=ROUND_DOWN)
    if cap < Decimal(str(floor)):
        return 0.0
    return float(cap)


def gtd_expiration(now: float, die_at: float) -> int:
    """Unix seconds for a GTD that stops being live at `die_at`.

    The book expires the order a minute early, and it rejects a timestamp
    that is less than three minutes ahead. Returns 0 when no legal timestamp
    can die at `die_at`.
    """
    if die_at <= now:
        return 0
    wire = int(die_at) + GTD_SECURITY_SECONDS
    if wire < int(now) + GTD_MIN_AHEAD_SECONDS:
        return 0
    return wire


def pair_shares(budget: float, maker_price: float, taker_price: float) -> float:
    """Equal shares that fit in the dollar budget on both legs."""
    if budget <= 0 or maker_price <= 0 or taker_price <= 0:
        return 0.0
    raw = min(budget / maker_price, budget / taker_price)
    try:
        size, _, _ = lot_amounts(maker_price, raw, "BUY")
    except ValueError:
        return 0.0
    return float(size)


def pair_prices_ok(
    yes_price: float,
    no_price: float,
    yes_ceiling: float,
    no_ceiling: float,
    max_combined: float,
    min_margin: float,
    net: Optional[float] = None,
) -> bool:
    """True when both legs are inside the price band and the pair still pays.

    `net` is the combined cost after taker fees. The raw sum still has to clear
    the broken-book floor.
    """
    if yes_price < MIN_LEG_PRICE or no_price < MIN_LEG_PRICE:
        return False
    if yes_price >= yes_ceiling or no_price >= no_ceiling:
        return False
    raw = yes_price + no_price
    if raw < MIN_COMBINED_COST:
        return False
    priced = raw if net is None else net
    if priced >= max_combined:
        return False
    return (1.0 - priced) >= min_margin


def both_taker_ok(
    yes_ask: float,
    no_ask: float,
    yes_depth: float,
    no_depth: float,
    shares: float,
    rate: float,
) -> bool:
    """True when both asks can fill the whole order and the fee-adjusted sum is under $0.90."""
    if shares < MIN_ORDER_SHARES:
        return False
    if yes_ask < MIN_LEG_PRICE or no_ask < MIN_LEG_PRICE:
        return False
    if yes_ask + no_ask > BOTH_TAKER_RAW_MAX + 1e-9:
        return False
    if yes_depth + 1e-9 < shares or no_depth + 1e-9 < shares:
        return False
    net = net_pair_cost(yes_ask, no_ask, rate, {"YES", "NO"})
    return net < BOTH_TAKER_NET_MAX - 1e-12


def choose_maker(
    yes_ask: float,
    no_ask: float,
    yes_depth: float,
    no_depth: float,
    yes_ceiling: float,
    no_ceiling: float,
    max_combined: float,
    min_margin: float,
    yes_spread: float = 0.0,
    no_spread: float = 0.0,
    rate: float = 0.0,
    tick: Any = None,
) -> Optional[Tuple[str, float, float]]:
    """Rest the cheaper ask. A wider spread wins a tie. Returns (side, maker price, other ask)."""
    step = price_tick_of(tick)
    candidates = []
    for side, ask, other, ceiling, other_depth, spread, rank in (
        ("YES", yes_ask, no_ask, yes_ceiling, no_depth, yes_spread, 0),
        ("NO", no_ask, yes_ask, no_ceiling, yes_depth, no_spread, 1),
    ):
        limit = maker_limit(ask, ceiling, tick=step)
        if limit <= 0:
            continue
        # Three cents against the hedge must still clear the cap. A $0.45
        # maker with the other ask at $0.43 was filled, and one tick later
        # the hedge no longer fitted.
        slacked = float((Decimal(str(other)) + HEDGE_SLACK).quantize(step))
        yes_price, no_price = (limit, slacked) if side == "YES" else (slacked, limit)
        taker_side = "NO" if side == "YES" else "YES"
        net = net_pair_cost(yes_price, no_price, rate, {taker_side})
        if not pair_prices_ok(
            yes_price, no_price, yes_ceiling, no_ceiling, max_combined, min_margin, net=net
        ):
            continue
        candidates.append((ask, -spread, -other_depth, rank, side, limit, other))
    if not candidates:
        return None
    _ask, _spread, _depth, _rank, side, limit, other = min(candidates)
    return side, limit, other


def hedge_limit(
    maker_price: float,
    maker_side: str,
    yes_ceiling: float,
    no_ceiling: float,
    max_combined: float,
    min_margin: float,
    rate: float,
    tick: Any = None,
) -> float:
    """Highest complement bid that still clears the cap against a filled maker."""
    step = price_tick_of(tick)
    price = (Decimal(str(no_ceiling if maker_side == "YES" else yes_ceiling)) - step)
    price = price.quantize(step, rounding=ROUND_DOWN)
    floor = Decimal(str(MIN_LEG_PRICE))
    taker_side = "NO" if maker_side == "YES" else "YES"
    while price >= floor:
        other = float(price)
        yes_price, no_price = (
            (maker_price, other) if maker_side == "YES" else (other, maker_price)
        )
        net = net_pair_cost(yes_price, no_price, rate, {taker_side})
        if pair_prices_ok(
            yes_price, no_price, yes_ceiling, no_ceiling, max_combined, min_margin, net=net
        ):
            return other
        price -= step
    return 0.0


def matched_shares(order: Dict[str, Any]) -> float:
    """Shares already filled on an order payload."""
    for key in ("size_matched", "sizeMatched", "matched_amount"):
        value = order.get(key)
        if value not in (None, ""):
            return float(value)
    return 0.0


def order_is_open(order: Dict[str, Any]) -> bool:
    """True while the order can still match more shares."""
    status = str(order.get("status") or "").lower()
    if status in {"live", "open", "delayed", "unmatched"}:
        return True
    if status in {"matched", "canceled", "cancelled", "filled", "expired"}:
        return False
    original = float(
        order.get("original_size") or order.get("originalSize") or order.get("size") or 0
    )
    return original > matched_shares(order) + 1e-6


def _resting_buy(orders: List[Dict[str, Any]], token_id: str) -> Optional[Dict[str, Any]]:
    """An open BUY on this token, including one that has already started to fill."""
    for order in orders:
        asset = str(order.get("asset_id") or order.get("assetId") or "")
        if asset != token_id:
            continue
        if str(order.get("side") or "").upper() != "BUY":
            continue
        original = float(order.get("original_size") or order.get("size") or 0)
        matched = matched_shares(order)
        if original - matched > 0.01 or matched > 0:
            return order
    return None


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
    timeframes: List[str] = field(default_factory=lambda: ["5m", "15m", "1h"])
    min_time_to_resolution: int = 120

    # "accumulate" buys both sides in clips against fair value; "maker" rests one leg.
    entry_mode: str = "maker"
    # Maker mode: skip a quote when no fair value is available.
    require_fair_value: bool = False
    value_edge: float = 0.04
    imbalance_cap: float = 10.0
    window_budget_fraction: float = 0.30
    late_favorite: bool = True
    late_budget_fraction: float = 0.05
    merge_pairs: bool = True
    hedge_mode: str = "duration_adaptive"
    adaptive_hedge: Optional[Dict[str, Any]] = None
    shadow: Optional[Dict[str, Any]] = None


# A maker bid has to sit this far under the side's fair value.
MAKER_FAIR_EDGE = 0.03
# The hedge on a filled maker is pulled once the model gives that side this much.
HEDGE_CANCEL_FAIR = 0.85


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
        db: Any,
        spot_feed: Any = None,
        recorder: Any = None,
        merger: Any = None,
        book_feed: Any = None,
        shadow: Any = None,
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
        self._hedge_lock: Optional[asyncio.Lock] = None
        self._fill_feed = None
        self._fill_feed_warned = False

        # Parse config
        self.config = StrategyConfig(
            yes_threshold=config.get("yes_threshold", 0.46),
            no_threshold=config.get("no_threshold", 0.46),
            max_combined_cost=config.get("max_combined_cost", 0.96),
            min_profit_margin=config.get("min_profit_margin", 0.03),
            trade_size=config.get("trade_size", 5.0),
            assets=config.get("assets", ["BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE"]),
            timeframes=[
                frame for frame in config.get("timeframes", ["5m", "15m", "1h"])
                if frame in ("5m", "15m", "1h")
            ] or ["5m", "15m", "1h"],
            min_time_to_resolution=config.get("min_time_to_resolution", 120),
            entry_mode=str(config.get("entry_mode", "maker") or "maker").lower(),
            require_fair_value=bool(config.get("require_fair_value", False)),
            value_edge=float(config.get("value_edge", 0.04)),
            imbalance_cap=float(config.get("imbalance_cap", 10.0)),
            window_budget_fraction=float(config.get("window_budget_fraction", 0.30)),
            late_favorite=bool(config.get("late_favorite", True)),
            late_budget_fraction=float(config.get("late_budget_fraction", 0.05)),
            merge_pairs=bool(config.get("merge_pairs", True)),
            hedge_mode=str(config.get("hedge_mode", "duration_adaptive") or "duration_adaptive").lower(),
            adaptive_hedge=config.get("adaptive_hedge"),
            shadow=config.get("shadow"),
        )
        self.spot_feed = spot_feed
        self.recorder = recorder
        self.merger = merger if self.config.merge_pairs else None
        self.book_feed = book_feed
        self.shadow = shadow
        self._markets: Dict[str, Market] = {}
        from strategies.adaptive_hedge import AdaptiveHedgeConfig
        ah = self.config.adaptive_hedge or {}
        adaptive_cfg = AdaptiveHedgeConfig(
            initial_pair=float(ah.get("initial_pair", 0.95)),
            max_pair=float(ah.get("max_pair", 1.05)),
            max_quote_age_ms=float(ah.get("max_quote_age_ms", 500)),
            block_add_while_unhedged=bool(ah.get("block_add_while_unhedged", True)),
            no_reentry_after_exit=bool(ah.get("no_reentry_after_exit", True)),
            emergency_timeout_5m=float(ah.get("emergency_timeout_5m", 60)),
            emergency_timeout_15m=float(ah.get("emergency_timeout_15m", 120)),
            emergency_timeout_1h=float(ah.get("emergency_timeout_1h", 180)),
        )
        self.accumulator = Accumulator(
            self,
            AccumulateConfig(
                max_combined_cost=self.config.max_combined_cost,
                value_edge=self.config.value_edge,
                imbalance_cap=self.config.imbalance_cap,
                min_time_to_resolution=self.config.min_time_to_resolution,
                late_favorite=self.config.late_favorite,
            ),
            self.config.window_budget_fraction,
            self.config.late_budget_fraction,
            hedge_mode=self.config.hedge_mode,
            adaptive=adaptive_cfg,
            book_feed=book_feed,
            shadow=shadow,
        )

        self.logger.info(
            "Entry mode %s | hedge %s | fair value %s | merge %s | shadow %s",
            self.config.entry_mode,
            self.config.hedge_mode,
            "on" if spot_feed is not None else "off",
            "on" if self.merger is not None and not self._dry() else "off",
            "on" if shadow is not None else "off",
        )
        self.logger.info(
            "GabagoolStrategy initialized | %s | windows %s | YES=%.2f NO=%.2f | pair cap %.0f%% of balance",
            ",".join(self.config.assets),
            ",".join(self.config.timeframes),
            self.config.yes_threshold,
            self.config.no_threshold,
            PAIR_BALANCE_FRACTION * 100,
        )

    async def scan_opportunities(self, allow_new: bool = True) -> int:
        """
        Scan for arbitrage opportunities in target markets.

        A resting maker is hedged even while new entries are paused.
        `allow_new` only blocks posting another maker.

        Returns:
            Number of pairs completed this pass
        """
        executed = 0
        if self._open_makers() and not self._dry():
            self._heartbeat()
            self._ensure_fill_feed()
        for row in self._open_makers():
            try:
                if await self._advance_maker(row):
                    executed += 1
            except Exception as e:
                self.logger.error(
                    "Maker advance failed for %s: %s",
                    str(row.get("market_id", ""))[:16], e,
                )

        markets = await self._discover_markets()
        for market in markets:
            self._markets[market.id] = market
        if not markets:
            self.logger.debug("No target markets found")
            await self._housekeeping()
            return executed

        self.logger.debug("Scanning %d markets for arbitrage", len(markets))
        await self._cancel_loser_if_winner_ran(markets)
        open_ids = {row["market_id"] for row in self._open_makers()}
        open_orders: List[Dict[str, Any]] = []
        if not self._dry():
            open_orders = await asyncio.to_thread(self.bot.get_open_orders)

        for market in markets:
            try:
                if market.id in open_ids:
                    continue
                if self.config.entry_mode == "accumulate" and not enabled():
                    if await self.accumulator.step(market, allow_new):
                        executed += 1
                    continue
                adopted = self._adopt_resting(market, open_orders)
                if adopted is not None:
                    open_ids.add(market.id)
                    if await self._advance_maker(adopted):
                        executed += 1
                    continue
                if not allow_new or self._window_already_taken(market.id):
                    continue

                yes_price = await asyncio.to_thread(
                    self.bot.get_price, market.yes_token_id, "BUY"
                )
                no_price = await asyncio.to_thread(
                    self.bot.get_price, market.no_token_id, "BUY"
                )
                if yes_price <= 0 or no_price <= 0 or not self._has_time(market):
                    continue

                if enabled():
                    if self._is_opportunity(yes_price, no_price):
                        self.logger.info(
                            "Found opportunity: %s | YES: $%.4f, NO: $%.4f | Combined: $%.4f",
                            market.id[:16], yes_price, no_price, yes_price + no_price,
                        )
                        if await self.execute_arbitrage(market, yes_price, no_price):
                            executed += 1
                    continue

                entered = await self._enter(market, yes_price, no_price)
                if entered == "taken":
                    executed += 1
                elif entered == "maker":
                    open_ids.add(market.id)

            except Exception as e:
                self.logger.error(
                    "Error scanning market %s: %s",
                    getattr(market, 'id', 'unknown')[:16], e
                )

        await self._housekeeping()
        return executed

    async def _housekeeping(self) -> None:
        """Ledger markouts and pair merges. Neither may stop the scan."""
        try:
            await self.accumulator.sweep_hedges()
        except Exception as e:
            self.logger.error("Hedge sweep failed: %s", e)
        try:
            if self.shadow is not None:
                await asyncio.to_thread(self.shadow.tick)
        except Exception as e:
            self.logger.debug("Shadow tick failed: %s", e)
        try:
            await self.accumulator.markouts()
        except Exception as e:
            self.logger.debug("Markouts failed: %s", e)
        try:
            await self.accumulator.merge_pairs()
        except Exception as e:
            self.logger.error("Pair merge failed: %s", e)
        if len(self._markets) > 200:
            live = set(self.position_tracker.active_positions)
            for market_id in list(self._markets)[:100]:
                if market_id not in live:
                    self._markets.pop(market_id, None)
                    self.accumulator.markets.pop(market_id, None)

    @staticmethod
    def fee_rate(slug: str) -> float:
        return fee_rate_for_slug(slug)

    def window_in_stats(self, market_id: str) -> bool:
        trades = getattr(self.stats_tracker, "trades", None) or []
        return any(getattr(trade, "market_id", None) == market_id for trade in trades)

    def _tick_for_slug(self, slug: str) -> Decimal:
        """Price tick for a known window. Unknown slugs stay on one cent."""
        for market in self._markets.values():
            if (getattr(market, "slug", "") or "") == slug:
                return price_tick_of(market)
        return TICK

    def fair_for(self, market_id: str, side: str) -> Optional[float]:
        """Model probability for YES or NO of a known window. None without a feed."""
        if self.spot_feed is None:
            return None
        market = self._markets.get(market_id)
        if market is None:
            return None
        try:
            fair_up = self.spot_feed.fair_up(market)
        except Exception:
            return None
        if fair_up is None:
            return None
        return fair_up if side == "YES" else 1.0 - fair_up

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
        if self._dry():
            return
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
        """True when these YES and NO prices are still a pair worth holding."""
        return pair_prices_ok(
            yes_price,
            no_price,
            self.config.yes_threshold,
            self.config.no_threshold,
            self.config.max_combined_cost,
            self.config.min_profit_margin,
        )

    def _has_time(self, market: Market) -> bool:
        """Skip a book that expires inside min_time_to_resolution."""
        if market.end_date is None:
            return True
        end = market.end_date
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        left = (end - datetime.now(timezone.utc)).total_seconds()
        return left >= self.config.min_time_to_resolution

    def _dry(self) -> bool:
        return bool(getattr(getattr(self.bot, "config", None), "dry_run", False))

    def _lock(self) -> asyncio.Lock:
        if self._hedge_lock is None:
            self._hedge_lock = asyncio.Lock()
        return self._hedge_lock

    def _net_ok(self, yes_price: float, no_price: float, taker_sides: set, slug: str) -> bool:
        net = net_pair_cost(yes_price, no_price, fee_rate_for_slug(slug), taker_sides)
        return pair_prices_ok(
            yes_price,
            no_price,
            self.config.yes_threshold,
            self.config.no_threshold,
            self.config.max_combined_cost,
            self.config.min_profit_margin,
            net=net,
        )

    def _ensure_fill_feed(self) -> None:
        """Start the user stream once, so a maker fill hedges without waiting for the scan."""
        if self._fill_feed is not None or self._dry():
            return
        clob = getattr(self.bot, "clob", None)
        creds = getattr(clob, "api_creds", None) if clob else None
        if creds is None or not getattr(creds, "api_key", ""):
            if not self._fill_feed_warned:
                self.logger.warning("User fill feed not started; hedges wait for the next scan")
                self._fill_feed_warned = True
            return
        from src.user_feed import UserFillFeed

        loop = asyncio.get_running_loop()

        def on_fill(fill: Any) -> None:
            asyncio.run_coroutine_threadsafe(self._on_fill(fill), loop)

        self._fill_feed = UserFillFeed(creds, on_fill)
        self._fill_feed.start()
        self.logger.info("User fill feed started")

    async def _on_fill(self, fill: Any) -> None:
        """Hedge the shares the user stream just reported on a resting maker."""
        async with self._lock():
            row = None
            for item in self._open_makers():
                if item.get("order_id") == fill.order_id:
                    row = item
                    break
            if row is None:
                return
            if fill.price > 0:
                row["price"] = min(float(row["price"]), fill.price)
            matched = float(fill.size_matched)
            order = {
                "status": "matched" if matched + 1e-9 >= float(row["shares"]) else "live",
                "size_matched": matched,
            }
            await self._hedge_fill(row, order)

    def _heartbeat(self) -> None:
        """Arm the cancel-on-silence loop once a maker is resting."""
        if self._dry():
            return
        start = getattr(self.bot, "ensure_order_heartbeat", None)
        if start:
            start()

    def _open_makers(self) -> List[dict]:
        getter = getattr(self.db, "maker_legs_open", None)
        if getter is None:
            return []
        return [dict(row) for row in getter()]

    def _maker_row(self, market_id: str) -> Optional[dict]:
        for row in self._open_makers():
            if row["market_id"] == market_id:
                return row
        return None

    async def _enter(self, market: Market, yes_price: float, no_price: float) -> str:
        """Take both asks when the book is badly mispriced. Otherwise rest the cheaper side."""
        yes_book = await asyncio.to_thread(self.bot.get_order_book, market.yes_token_id)
        no_book = await asyncio.to_thread(self.bot.get_order_book, market.no_token_id)
        yes_ask = best_ask(yes_book) or yes_price
        no_ask = best_ask(no_book) or no_price
        rate = fee_rate_for_slug(market.slug or "")
        if self.recorder is not None:
            fair_up = self.fair_for(market.id, "YES")
            asset = getattr(market, "asset", "")
            spot = self.spot_feed.price(asset) if self.spot_feed is not None and asset else None
            self.recorder.record(market, yes_book, no_book, spot, fair_up)
        available = await asyncio.to_thread(self.bot.available_collateral)
        shares = pair_shares(side_budget(available), yes_ask, no_ask)
        if both_taker_ok(
            yes_ask, no_ask,
            ask_depth(yes_book, yes_ask), ask_depth(no_book, no_ask),
            shares, rate,
        ):
            return await self._take_both(market, yes_ask, no_ask, shares, rate)
        if await self._rest_maker(market, yes_book, no_book, yes_ask, no_ask, rate):
            return "maker"
        return ""

    async def _take_both(
        self,
        market: Market,
        yes_ask: float,
        no_ask: float,
        shares: float,
        rate: float,
    ) -> str:
        """FOK both asks. One fill without the other is sold immediately."""
        market_id = market.id
        net = net_pair_cost(yes_ask, no_ask, rate, {"YES", "NO"})
        _, yes_units, _ = lot_amounts(yes_ask, shares, "BUY")
        _, no_units, _ = lot_amounts(no_ask, shares, "BUY")
        yes_cost = int(yes_units) / 1_000_000
        no_cost = int(no_units) / 1_000_000
        is_valid, reason = self.risk_manager.validate_arbitrage(
            market_id, yes_ask, no_ask, (yes_cost + no_cost) / 2,
            self.position_tracker.active_positions,
        )
        if not is_valid:
            self.logger.warning("Risk validation failed for %s: %s", market_id[:16], reason)
            return ""
        self.logger.info(
            "Both taker FOK %.2f | YES $%.4f + NO $%.4f | net $%.4f | %s",
            shares, yes_ask, no_ask, net, market.slug or market_id[:16],
        )
        yes_order, no_order = await asyncio.gather(
            asyncio.to_thread(
                self.bot.place_order, market.yes_token_id, yes_ask, shares, "BUY", "FOK",
            ),
            asyncio.to_thread(
                self.bot.place_order, market.no_token_id, no_ask, shares, "BUY", "FOK",
            ),
        )
        if yes_order and no_order:
            self._book_pair(
                market_id, shares, yes_ask, yes_cost, shares, no_ask, no_cost,
                str(yes_order.get("orderID") or ""), str(no_order.get("orderID") or ""),
                market.end_date, market.slug or "",
                market.yes_token_id, market.no_token_id,
                1.0 - net,
            )
            return "taken"
        if not yes_order and not no_order:
            self.logger.info("Both FOK missed %s", market_id[:16])
            return ""
        if yes_order:
            token, side = market.yes_token_id, "YES"
        else:
            token, side = market.no_token_id, "NO"
        self.logger.error("One FOK missed %s, selling the filled leg", market_id[:16])
        self._record_failed(market_id, yes_ask, no_ask, yes_cost, no_cost, "one taker leg missed")
        await self._flatten(token, shares, self.fair_for(market_id, side))
        return ""

    async def _rest_maker(
        self,
        market: Market,
        yes_book: Dict[str, Any],
        no_book: Dict[str, Any],
        yes_ask: float,
        no_ask: float,
        rate: float,
    ) -> bool:
        """Post the cheaper side as a post-only buy. It is cancelled after QUOTE_SECONDS."""
        market_id = market.id
        plan = choose_maker(
            yes_ask,
            no_ask,
            ask_depth(yes_book, yes_ask),
            ask_depth(no_book, no_ask),
            self.config.yes_threshold,
            self.config.no_threshold,
            self.config.max_combined_cost,
            self.config.min_profit_margin,
            book_spread(yes_book),
            book_spread(no_book),
            rate,
            tick=getattr(market, "price_tick", TICK),
        )
        if plan is None:
            return False
        side, limit, other = plan
        fair = self.fair_for(market_id, side)
        if fair is None and self.config.require_fair_value:
            self.logger.info("Skipping %s: no fair value", market_id[:16])
            return False
        if fair is not None and limit > fair - MAKER_FAIR_EDGE + 1e-9:
            self.logger.info(
                "Skipping %s: %s bid $%.2f is not under fair $%.4f by %.2f",
                market_id[:16], side, limit, fair, MAKER_FAIR_EDGE,
            )
            return False
        if side == "YES":
            maker_token, taker_token = market.yes_token_id, market.no_token_id
            taker_book = no_book
            yes_px, no_px = limit, other
            taker_sides = {"NO"}
        else:
            maker_token, taker_token = market.no_token_id, market.yes_token_id
            taker_book = yes_book
            yes_px, no_px = other, limit
            taker_sides = {"YES"}

        available = await asyncio.to_thread(self.bot.available_collateral)
        shares = pair_shares(side_budget(available), limit, other)
        if shares < MIN_ORDER_SHARES:
            self.logger.info(
                "Skipping %s: lot below the %s-share minimum",
                market_id[:16], MIN_ORDER_SHARES,
            )
            return False
        if ask_depth(taker_book, other) < shares:
            self.logger.info("Skipping %s: taker ask is thinner than the order", market_id[:16])
            return False
        maker_book = yes_book if side == "YES" else no_book
        if bid_depth(maker_book, FLATTEN_FLOOR) + 1e-9 < shares:
            self.logger.info(
                "Skipping %s: bid at or above $%.2f is thinner than the order",
                market_id[:16], FLATTEN_FLOOR,
            )
            return False

        _, maker_units, _ = lot_amounts(limit, shares, "BUY")
        _, taker_units, _ = lot_amounts(other, shares, "BUY")
        maker_cost = int(maker_units) / 1_000_000
        taker_cost = int(taker_units) / 1_000_000
        is_valid, reason = self.risk_manager.validate_arbitrage(
            market_id,
            yes_px,
            no_px,
            (maker_cost + taker_cost) / 2,
            self.position_tracker.active_positions,
        )
        if not is_valid:
            self.logger.warning("Risk validation failed for %s: %s", market_id[:16], reason)
            return False

        now = time.time()
        quote_until = now + QUOTE_SECONDS
        resolves_at = 0.0
        backstop = 0
        if market.end_date is not None:
            end = market.end_date
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            resolves_at = end.timestamp()
            backstop = gtd_expiration(
                now, resolves_at - self.config.min_time_to_resolution
            )
        order_type = "GTD" if backstop else "GTC"
        expiration = str(backstop) if backstop else "0"
        net = net_pair_cost(yes_px, no_px, rate, taker_sides)
        self.logger.info(
            "Maker %s %s %.2f @ $%.4f for %ds | other ask $%.4f | net $%.4f | %s",
            side, order_type, shares, limit, QUOTE_SECONDS, other, net,
            market.slug or market_id[:16],
        )
        result = await asyncio.to_thread(
            self.bot.place_order,
            maker_token,
            limit,
            shares,
            "BUY",
            order_type,
            expiration,
            True,
        )
        if not result:
            self.logger.info("Maker rejected %s", market_id[:16])
            return False
        order_id = str(result.get("orderID") or result.get("id") or "")
        if not order_id:
            self.logger.error("Maker accepted without an order id on %s", market_id[:16])
            return False
        self.db.maker_leg_save(
            market_id,
            order_id,
            side,
            maker_token,
            taker_token,
            limit,
            shares,
            quote_until,
            resolves_at,
            market.slug or "",
        )
        self._heartbeat()
        self._ensure_fill_feed()
        self.logger.info("Maker resting: %s", order_id)
        return True

    async def _advance_maker(self, row: dict) -> bool:
        """One maker at a time, so a websocket fill and the scan cannot hedge twice."""
        async with self._lock():
            return await self._advance_maker_body(row)

    async def _advance_maker_body(self, row: dict) -> bool:
        """Hedge a fill, or cancel the maker once its deadline or the edge is gone."""
        if self._dry():
            if time.time() >= float(row["die_at"]):
                self.logger.info("Maker expired %s", str(row["market_id"])[:16])
                self.db.maker_leg_finish(row["market_id"])
            return False

        if simulated_order_id(row["order_id"]):
            self.logger.info(
                "Dropping simulated maker %s left over from dry run",
                str(row["market_id"])[:16],
            )
            self.db.maker_leg_finish(row["market_id"])
            return False

        order = await asyncio.to_thread(self.bot.get_order, row["order_id"])
        if not order:
            resolves_at = float(row.get("resolves_at") or 0)
            stale = time.time() > max(resolves_at, float(row["die_at"]) + 600)
            if stale:
                self.logger.info(
                    "Dropping maker %s: order gone and the window is over",
                    str(row["order_id"])[:10],
                )
                await self._cancel_hedge(row)
                self.db.maker_leg_finish(row["market_id"])
            else:
                self.logger.warning("Maker order %s not readable", str(row["order_id"])[:10])
            return False
        if order_is_open(order) and (
            time.time() >= float(row["die_at"]) or not await self._maker_still_edge(row)
        ):
            self.logger.info("Cancelling maker %s", str(row["order_id"])[:10])
            await asyncio.to_thread(self.bot.cancel_order, row["order_id"])
            fresh = await asyncio.to_thread(self.bot.get_order, row["order_id"])
            order = dict(fresh or order)
            order["status"] = "canceled"
        return await self._hedge_fill(row, order)

    async def _maker_still_edge(self, row: dict) -> bool:
        other = await asyncio.to_thread(self.bot.get_price, row["complement_token_id"], "BUY")
        if other <= 0:
            return True
        slug = row.get("slug") or ""
        if row["side"] == "YES":
            return self._net_ok(float(row["price"]), other, {"NO"}, slug)
        return self._net_ok(other, float(row["price"]), {"YES"}, slug)

    async def _hedge_fill(self, row: dict, order: Dict[str, Any]) -> bool:
        """Rest the complement as a limit. It stays until the maker is cancelled or up 50%."""
        await self._book_hedge_fills(row)
        matched = matched_shares(order)
        hedged = float(row.get("hedged_shares") or 0)
        unhedged = matched - hedged
        if matched >= MIN_ORDER_SHARES - 1e-9 and await self._maker_up_half(row):
            await self._cancel_hedge(row)
            if order_is_open(order):
                await asyncio.to_thread(self.bot.cancel_order, row["order_id"])
            self._note_kept(row, "maker up 50%, hedge cancelled")
            self.db.maker_leg_finish(row["market_id"])
            return False
        if await self._resting_hedge(row):
            return False
        if unhedged < MIN_ORDER_SHARES - 1e-9:
            if not order_is_open(order):
                await self._cancel_hedge(row)
                if unhedged > 0.01:
                    self.logger.error(
                        "Maker left %.2f unhedged shares, below the sell minimum",
                        unhedged,
                    )
                self.db.maker_leg_finish(row["market_id"])
            return False

        limit = hedge_limit(
            float(row["price"]),
            row["side"],
            self.config.yes_threshold,
            self.config.no_threshold,
            self.config.max_combined_cost,
            self.config.min_profit_margin,
            fee_rate_for_slug(row.get("slug") or ""),
            tick=self._tick_for_slug(row.get("slug") or ""),
        )
        if limit <= 0:
            return await self._give_up_fill(row, order, unhedged, hedged)
        try:
            lot_s, _, _ = lot_amounts(limit, unhedged, "BUY")
        except ValueError:
            return False
        lot = float(lot_s)
        if lot < MIN_ORDER_SHARES:
            if not order_is_open(order):
                self.db.maker_leg_finish(row["market_id"])
            return False

        other_side = "NO" if row["side"] == "YES" else "YES"
        self.logger.info(
            "Hedge limit %s %.2f @ $%.4f until the maker is cancelled or up 50%%",
            other_side, lot, limit,
        )
        placed = await asyncio.to_thread(
            self.bot.place_order,
            row["complement_token_id"],
            limit,
            lot,
            "BUY",
            "GTC",
        )
        if not placed:
            self.logger.error("Hedge limit rejected for %s", str(row["market_id"])[:16])
            return False
        order_id = str(placed.get("orderID") or placed.get("id") or "")
        if order_id:
            self.db.maker_leg_set_hedge(row["market_id"], order_id)
            row["hedge_order_id"] = order_id
            row["hedge_booked"] = 0
        placed.setdefault("price", limit)
        placed.setdefault("size", lot)
        await self._book_hedge_fills(row, known=placed)
        if order_is_open(placed):
            return False
        dealt = float(row.get("hedged_shares") or 0)
        if not order_is_open(order) and matched - dealt < 0.01:
            self.db.maker_leg_finish(row["market_id"])
        self.logger.info(
            "Hedge filled %s %.2f @ $%.4f against maker %s",
            other_side, lot, limit, str(row["order_id"])[:10],
        )
        return dealt > hedged

    async def _book_hedge_fills(self, row: dict, known: Optional[Dict[str, Any]] = None) -> None:
        """Count shares the resting complement just bought."""
        order_id = str(row.get("hedge_order_id") or "")
        if not order_id:
            return
        hedge = known
        if hedge is None:
            hedge = await asyncio.to_thread(self.bot.get_order, order_id)
        if not hedge:
            return
        matched = matched_shares(hedge)
        if matched <= 0 and str(hedge.get("status") or "").lower() in {"matched", "filled"}:
            matched = float(hedge.get("original_size") or hedge.get("size") or 0)
        booked = float(row.get("hedge_booked") or 0)
        if matched - booked < 0.01:
            return
        price = float(hedge.get("price") or 0)
        if price <= 0:
            price = hedge_limit(
                float(row["price"]),
                row["side"],
                self.config.yes_threshold,
                self.config.no_threshold,
                self.config.max_combined_cost,
                self.config.min_profit_margin,
                fee_rate_for_slug(row.get("slug") or ""),
                tick=self._tick_for_slug(row.get("slug") or ""),
            )
        try:
            lot_s, _, _ = lot_amounts(price, matched - booked, "BUY")
        except ValueError:
            return
        delta = float(lot_s)
        if delta < 0.01:
            return
        self._book_hedge(row, delta, price, order_id)
        hedged = float(row.get("hedged_shares") or 0) + delta
        row["hedged_shares"] = hedged
        row["hedge_booked"] = matched
        self.db.maker_leg_hedge_progress(row["market_id"], hedged, matched)

    async def _resting_hedge(self, row: dict) -> Optional[Dict[str, Any]]:
        """The complement limit, when it is still on the book."""
        order_id = str(row.get("hedge_order_id") or "")
        if not order_id:
            return None
        hedge = await asyncio.to_thread(self.bot.get_order, order_id)
        if hedge and order_is_open(hedge):
            return hedge
        return None

    async def _maker_up_half(self, row: dict) -> bool:
        """True when the filled side is up 50% from the maker price."""
        if float(row.get("hedged_shares") or 0) + 0.01 >= float(row.get("shares") or 0):
            return False
        fair = self.fair_for(row["market_id"], row["side"])
        if fair is not None and fair >= HEDGE_CANCEL_FAIR:
            self.logger.info("Maker side fair $%.4f, cancelling the hedge", fair)
            return True
        current = await asyncio.to_thread(self.bot.get_price, row["token_id"], "BUY")
        if not winner_ran(float(row["price"]), current):
            return False
        self.logger.info(
            "Maker up %.0f%% ($%.4f -> $%.4f), cancelling the hedge",
            (current / float(row["price"]) - 1.0) * 100,
            float(row["price"]),
            current,
        )
        return True

    async def _cancel_hedge(self, row: dict) -> None:
        order_id = str(row.get("hedge_order_id") or "")
        if order_id:
            await asyncio.to_thread(self.bot.cancel_order, order_id)

    def _note_kept(self, row: dict, note: str) -> None:
        """Remember a one-sided keep so the window is not bought again."""
        if float(row.get("hedged_shares") or 0) >= 0.01:
            return
        price = float(row["price"])
        shares = float(row.get("shares") or 0)
        cost = shares * price
        yes_px, no_px = (price, price) if row["side"] == "YES" else (price, price)
        self._record_failed(row["market_id"], yes_px, no_px, cost, cost, note)

    async def _give_up_fill(self, row: dict, order: Dict[str, Any], lot: float, hedged: float) -> bool:
        """No complement price still clears the cap. Sell the fill, and retry while the tokens are unsettled."""
        await self._cancel_hedge(row)
        if order_is_open(order):
            await asyncio.to_thread(self.bot.cancel_order, row["order_id"])
            fresh = await asyncio.to_thread(self.bot.get_order, row["order_id"])
            if fresh:
                latest = matched_shares(fresh) - hedged
                if latest >= MIN_ORDER_SHARES:
                    try:
                        lot_s, _, _ = lot_amounts(float(row["price"]), latest, "BUY")
                        lot = float(lot_s)
                    except ValueError:
                        pass
        outcome = await self._flatten(
            row["token_id"], lot, self.fair_for(row["market_id"], row["side"])
        )
        if outcome == "retry":
            return False
        sold = outcome == "sold"
        dealt = hedged + (lot if sold else 0)
        if dealt > hedged:
            self.db.maker_leg_hedged(row["market_id"], dealt)
        if hedged < 0.01:
            maker_price = float(row["price"])
            yes_px, no_px = (
                (maker_price, maker_price) if row["side"] == "YES" else (maker_price, maker_price)
            )
            cost = lot * maker_price
            note = "taker missed, maker sold" if sold else "taker missed, flatten missed"
            self._record_failed(row["market_id"], yes_px, no_px, cost, cost, note)
        self.db.maker_leg_finish(row["market_id"])
        return False

    def _book_hedge(self, row: dict, shares: float, other_ask: float, taker_order_id: str) -> None:
        """Record a completed pair from a maker fill and the taker that followed it."""
        maker_price = float(row["price"])
        _, maker_units, _ = lot_amounts(maker_price, shares, "BUY")
        _, taker_units, _ = lot_amounts(other_ask, shares, "BUY")
        maker_cost = int(maker_units) / 1_000_000
        taker_cost = int(taker_units) / 1_000_000
        if row["side"] == "YES":
            yes_shares, yes_price, yes_cost = shares, maker_price, maker_cost
            no_shares, no_price, no_cost = shares, other_ask, taker_cost
            yes_order, no_order = row["order_id"], taker_order_id
            yes_token, no_token = row["token_id"], row["complement_token_id"]
        else:
            yes_shares, yes_price, yes_cost = shares, other_ask, taker_cost
            no_shares, no_price, no_cost = shares, maker_price, maker_cost
            yes_order, no_order = taker_order_id, row["order_id"]
            yes_token, no_token = row["complement_token_id"], row["token_id"]

        resolves_at = None
        if row.get("resolves_at"):
            resolves_at = datetime.fromtimestamp(float(row["resolves_at"]), timezone.utc)
        slug = row.get("slug") or ""
        market_id = row["market_id"]
        taker_side = "NO" if row["side"] == "YES" else "YES"
        margin = 1.0 - net_pair_cost(
            yes_price, no_price, fee_rate_for_slug(slug), {taker_side}
        )
        self._book_pair(
            market_id, yes_shares, yes_price, yes_cost, no_shares, no_price, no_cost,
            yes_order, no_order, resolves_at, slug, yes_token, no_token, margin,
        )

    def _book_pair(
        self,
        market_id: str,
        yes_shares: float,
        yes_price: float,
        yes_cost: float,
        no_shares: float,
        no_price: float,
        no_cost: float,
        yes_order: str,
        no_order: str,
        resolves_at: Any,
        slug: str,
        yes_token: str,
        no_token: str,
        margin: float,
    ) -> None:
        self.position_tracker.add_yes_position(
            market_id=market_id,
            shares=yes_shares,
            cost=yes_cost,
            yes_token_id=yes_token,
            no_token_id=no_token,
            resolves_at=resolves_at,
            slug=slug,
        )
        self.position_tracker.add_no_position(
            market_id=market_id,
            shares=no_shares,
            cost=no_cost,
            yes_token_id=yes_token,
            no_token_id=no_token,
            resolves_at=resolves_at,
            slug=slug,
        )
        self.stats_tracker.record_trade(
            market_id=market_id,
            yes_price=yes_price,
            no_price=no_price,
            profit_margin=margin,
            trade_size=(yes_cost + no_cost) / 2,
        )
        self.db.save_trade(market_id, "YES", yes_shares, yes_price, yes_cost, yes_order)
        self.db.save_trade(market_id, "NO", no_shares, no_price, no_cost, no_order)
        position = self.position_tracker.get_position(market_id)
        if position:
            self.db.save_position(position)

    def _adopt_resting(self, market: Market, orders: List[Dict[str, Any]]) -> Optional[dict]:
        """Track a maker this process did not save, so a restart still hedges it."""
        found = None
        side = ""
        for token, label in ((market.yes_token_id, "YES"), (market.no_token_id, "NO")):
            found = _resting_buy(orders, token)
            if found:
                side = label
                break
        if not found or not side:
            return None
        order_id = str(found.get("id") or found.get("orderID") or "")
        price = float(found.get("price") or 0)
        shares = float(found.get("original_size") or found.get("size") or 0)
        if not order_id or price <= 0 or shares <= 0:
            return None
        maker_token = market.yes_token_id if side == "YES" else market.no_token_id
        taker_token = market.no_token_id if side == "YES" else market.yes_token_id
        opened = _timestamp(found.get("created_at"))
        die_at = (opened if opened > 0 else time.time()) + QUOTE_SECONDS
        end = market.end_date
        resolves_at = 0.0
        if end is not None:
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            resolves_at = end.timestamp()
        self.logger.info("Adopting resting %s maker %s", side, order_id[:10])
        self.db.maker_leg_save(
            market.id,
            order_id,
            side,
            maker_token,
            taker_token,
            price,
            shares,
            die_at,
            resolves_at,
            market.slug or "",
        )
        self._heartbeat()
        self._ensure_fill_feed()
        return self._maker_row(market.id)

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
                # CLOB entries rest one maker, then take the other side on a fill.
                self.logger.error("CLOB pairs rest a maker first; this path is NEX only")
                return False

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

    async def _flatten(self, token_id: str, shares: float, fair: Optional[float] = None) -> str:
        """Sell a lone fill down to the floor. 'retry' while the token balance is still 0.

        With a fair value the floor is a cent over it: a bid under what the
        side is worth is a reason to hold, not to sell.
        """
        if shares < MIN_ORDER_SHARES:
            self.logger.error("Lone fill %.2f shares is below the sell minimum", shares)
            return "stop"
        floor = FLATTEN_FLOOR
        if fair is not None:
            floor = max(
                FLATTEN_FLOOR,
                float(Decimal(str(round(fair + 0.01, 6))).quantize(TICK, rounding=ROUND_UP)),
            )
        book = await asyncio.to_thread(self.bot.get_order_book, token_id)
        bid = best_bid(book)
        if bid + 1e-9 < floor:
            self.logger.error(
                "Bid $%.4f is under the $%.2f floor, leaving %s",
                bid, floor, token_id[:16],
            )
            return "stop"
        self.logger.info(
            "Flattening lone fill: SELL %.2f down to $%.2f (best bid $%.4f)",
            shares, floor, bid,
        )
        for attempt in (1, 2):
            sold = await asyncio.to_thread(
                self.bot.place_order, token_id, floor, shares, "SELL", "FAK"
            )
            if sold:
                return "sold"
            error = str(getattr(self.bot, "last_order_error", "") or "").lower()
            if "balance" not in error and "allowance" not in error:
                self.logger.error("Flatten FAK missed for %s", token_id[:16])
                return "stop"
            refresh = getattr(self.bot, "refresh_conditional_balance", None)
            if refresh:
                await asyncio.to_thread(refresh, token_id)
            self.logger.error("Flatten waiting for token balance on %s", token_id[:16])
            if attempt == 2:
                return "retry"
        return "stop"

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
