"""
Adaptive underdog hedge policies shared by live accumulate and shadow.

Ladder and emergency rules match backtest/gabagool_backtest_v2.py (cap / best exit).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

# Non-duration adaptive stages: (age_seconds, max pair cost).
ADAPTIVE_STAGES = (
    (0, 0.95),
    (15, 0.97),
    (30, 0.99),
    (60, 1.00),
    (90, 1.03),
    (120, 1.05),
)

# Duration-adaptive soft / breakeven ages and emergency timeouts (seconds).
DURATION_SOFT = {300: 10, 900: 20, 3600: 30}
DURATION_BREAKEVEN = {300: 30, 900: 60, 3600: 90}
DURATION_EMERGENCY = {300: 60, 900: 120, 3600: 180}

# duration_adaptive is the live name; duration_adaptive_no_stop is the shadow/backtest alias.
LIVE_MODES = ("legacy", "adaptive_only", "duration_adaptive", "duration_adaptive_no_stop")
SHADOW_MODES = (
    "legacy",
    "adaptive_best_90s",
    "adaptive_best_120s",
    "duration_adaptive_no_stop",
)
DURATION_MODES = frozenset({"duration_adaptive", "duration_adaptive_no_stop"})


@dataclass
class AdaptiveHedgeConfig:
    initial_pair: float = 0.95
    max_pair: float = 1.05
    max_quote_age_ms: float = 500.0
    block_add_while_unhedged: bool = True
    no_reentry_after_exit: bool = True
    emergency_timeout_5m: float = 60.0
    emergency_timeout_15m: float = 120.0
    emergency_timeout_1h: float = 180.0
    legacy_pair: float = 0.96
    fee_rate: float = 0.0


@dataclass
class HedgePlan:
    """Rest, take, sell the heavy side, or buy the complement."""

    action: str  # rest | take | sell | hedge
    side: str
    price: float
    shares: float
    pair_cap: float
    reason: str
    edge: float = 0.0


def duration_seconds(timeframe: str) -> int:
    return {"5m": 300, "15m": 900, "1h": 3600}.get(str(timeframe or ""), 900)


def emergency_timeout(mode: str, timeframe: str, cfg: AdaptiveHedgeConfig) -> Optional[float]:
    if mode == "adaptive_best_90s":
        return 90.0
    if mode == "adaptive_best_120s":
        return 120.0
    if mode in DURATION_MODES:
        dur = duration_seconds(timeframe)
        if dur == 300:
            return float(cfg.emergency_timeout_5m)
        if dur == 3600:
            return float(cfg.emergency_timeout_1h)
        return float(cfg.emergency_timeout_15m)
    return None


def uses_duration_ladder(mode: str) -> bool:
    return mode in DURATION_MODES


def soft_age(timeframe: str) -> float:
    return float(DURATION_SOFT.get(duration_seconds(timeframe), 20))


def breakeven_age(timeframe: str) -> float:
    return float(DURATION_BREAKEVEN.get(duration_seconds(timeframe), 60))


def pair_cap(age: float, timeframe: str, mode: str, cfg: AdaptiveHedgeConfig) -> float:
    """Highest all-in pair cost allowed after `age` seconds unhedged."""
    if mode == "legacy":
        return float(cfg.legacy_pair)
    dynamic = uses_duration_ladder(mode)
    if not dynamic:
        stages = list(ADAPTIVE_STAGES)
    else:
        dur = duration_seconds(timeframe)
        soft = DURATION_SOFT.get(dur, 20)
        zero = DURATION_BREAKEVEN.get(dur, 60)
        stages = [
            (0, cfg.initial_pair),
            (soft, 0.97),
            ((soft + zero) / 2, 0.99),
            (zero, 1.0),
            (zero + 15, 1.03),
            (zero + 30, cfg.max_pair),
        ]
    allowed = stages[0][1]
    for threshold, value in stages:
        if age + 1e-12 >= threshold:
            allowed = value
    return min(float(cfg.max_pair), float(allowed))


# Backtest / plan alias.
cap = pair_cap


def fee_per_share(price: float, rate: float) -> float:
    if rate <= 0 or not 0 < price < 1:
        return 0.0
    return rate * price * (1.0 - price)


def _levels(book: Dict[str, Any], name: str) -> List[Tuple[float, float]]:
    rows = []
    for level in book.get(name) or []:
        if isinstance(level, dict):
            price, size = float(level.get("price") or 0), float(level.get("size") or 0)
        else:
            price, size = float(level[0]), float(level[1])
        if price > 0 and size > 0:
            rows.append((price, size))
    return rows


def walk_asks(
    book: Dict[str, Any], shares: float, limit: float, rate: float = 0.0
) -> Optional[Tuple[float, float]]:
    """Average ask (incl. fee) to buy `shares` at prices ≤ limit. None if too thin."""
    left, cost = shares, 0.0
    for price, size in sorted(_levels(book, "asks")):
        if price > limit + 1e-9 or left <= 1e-9:
            break
        take = min(left, size)
        cost += take * (price + fee_per_share(price, rate))
        left -= take
    filled = shares - left
    if filled + 1e-9 < shares:
        return None
    return cost / filled, filled


def walk_bids(
    book: Dict[str, Any], shares: float, floor: float = 0.0, rate: float = 0.0
) -> Optional[Tuple[float, float]]:
    """Average bid (after fee) to sell `shares` at prices ≥ floor. None if too thin."""
    left, proceeds = shares, 0.0
    for price, size in sorted(_levels(book, "bids"), reverse=True):
        if price + 1e-9 < floor or left <= 1e-9:
            break
        take = min(left, size)
        proceeds += take * max(0.0, price - fee_per_share(price, rate))
        left -= take
    filled = shares - left
    if filled + 1e-9 < min(shares, 0.01):
        return None
    if filled + 1e-9 < shares:
        # Partial is allowed for emergency exits; caller sizes to filled.
        return proceeds / filled, filled
    return proceeds / filled, filled


def best_bid_ask(book: Dict[str, Any]) -> Tuple[float, float, float, float]:
    bids = _levels(book, "bids")
    asks = _levels(book, "asks")
    bid, bid_size = max(bids) if bids else (0.0, 0.0)
    ask, ask_size = min(asks) if asks else (0.0, 0.0)
    return bid, bid_size, ask, ask_size


def quote_fresh(recv_ts: Optional[float], now: float, max_age_ms: float) -> bool:
    if recv_ts is None:
        return False
    return (now - float(recv_ts)) * 1000.0 <= float(max_age_ms) + 1e-9


def plan_rest_or_take(
    heavy: str,
    shares: float,
    avg_cost: float,
    age: float,
    timeframe: str,
    mode: str,
    underdog_book: Dict[str, Any],
    cfg: AdaptiveHedgeConfig,
    tick: float = 0.01,
) -> Optional[HedgePlan]:
    """Rest or take the underdog to pair `shares` of the heavy side."""
    if shares < 5.0 - 1e-9 or avg_cost <= 0:
        return None
    light = "NO" if heavy == "YES" else "YES"
    cap = pair_cap(age, timeframe, mode, cfg)
    limit = min(cap - avg_cost, 0.999)
    if limit < tick:
        return None
    # Snap down to tick (epsilon so 0.95-0.55 does not become 0.39).
    steps = int((limit + 1e-9) / tick)
    limit = round(steps * tick, 10)
    if limit < tick:
        return None
    bid, _, ask, ask_size = best_bid_ask(underdog_book)
    if 0 < ask <= limit + 1e-9:
        walked = walk_asks(underdog_book, shares, limit, cfg.fee_rate)
        if walked is not None:
            avg_px, filled = walked
            # Take at the ask we can clear; price is the limit for FOK.
            return HedgePlan("take", light, min(limit, ask), filled, cap, "adaptive_take", 1.0 - (avg_cost + avg_px))
    join = limit
    if bid > 0:
        join = min(limit, round((int(bid / tick) + 1) * tick, 10))
        if ask > 0 and join >= ask:
            join = limit
    return HedgePlan("rest", light, join, shares, cap, "adaptive_rest", 1.0 - (avg_cost + join))


def plan_emergency_best(
    heavy: str,
    shares: float,
    avg_cost: float,
    heavy_book: Dict[str, Any],
    light_book: Dict[str, Any],
    cfg: AdaptiveHedgeConfig,
) -> Optional[HedgePlan]:
    """Sell the heavy leg or buy the complement; pick the better net value."""
    if shares < 5.0 - 1e-9:
        return None
    light = "NO" if heavy == "YES" else "YES"
    sell = walk_bids(heavy_book, shares, 0.01, cfg.fee_rate)
    # Complement: any ask; cap at max_pair for sizing the limit.
    ask_cap = min(cfg.max_pair - avg_cost + 0.05, 0.99)
    hedge = walk_asks(light_book, shares, ask_cap, cfg.fee_rate) if ask_cap >= 0.01 else None

    sell_value = sell[0] if sell and sell[0] > 0 else None
    hedge_value = (1.0 - hedge[0]) if hedge else None

    if hedge_value is not None and (sell_value is None or hedge_value > sell_value + 1e-12):
        return HedgePlan(
            "hedge", light, hedge[0], hedge[1], avg_cost + hedge[0], "emergency_hedge", hedge_value,
        )
    if sell_value is not None:
        return HedgePlan(
            "sell", heavy, sell[0], sell[1], avg_cost, "emergency_sell", sell_value - avg_cost,
        )
    return None


def plan_legacy_stop(
    heavy: str,
    shares: float,
    avg_cost: float,
    mark: float,
    bid: float,
    bid_depth: float,
    age: float,
    stop_drop: float = 0.08,
    stop_min_age: float = 90.0,
    stop_slip: float = 0.03,
    tick: float = 0.01,
) -> Optional[HedgePlan]:
    """Shadow control: mid-drop stop after stop_min_age (mirrors live legacy stop)."""
    if shares < 5.0 - 1e-9 or avg_cost < 0.20:
        return None
    if age + 1e-9 < stop_min_age:
        return None
    if mark > avg_cost - stop_drop + 1e-9:
        return None
    if bid <= 0:
        return None
    size = min(shares, bid_depth)
    if size + 1e-9 < 5.0:
        return None
    limit = max(round((int((bid - stop_slip) / tick) + (1 if (bid - stop_slip) % tick else 0)) * tick, 10), tick)
    # Simpler: bid - slip snapped up to tick.
    raw = bid - stop_slip
    limit = max(tick, round((int(raw / tick + 0.999999)) * tick, 10))
    return HedgePlan("sell", heavy, limit, size, avg_cost, "legacy_stop", bid - avg_cost)
