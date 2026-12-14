"""
Accumulate mode: buy both sides in small clips against a fair value.

Every scan looks at one window at most once and takes at most one action:

1. Sell the excess of the heavier side when its bid is well above fair value.
2. Pair buy: top up the lighter side while the pair (average cost of the
   other side plus this ask and fee) still costs under max_combined_cost.
3. Value buy: buy a side whose ask plus fee is at least `value_edge` under
   its fair value, as long as the window stays within `imbalance_cap`
   shares of one-sidedness.
4. Late favorite: in the last two minutes, a side the model prices at 97%+
   can be bought a few cents under fair value with a small budget.

Without a fresh fair value nothing is bought. Completed pairs are merged
back into pUSD when the relayer is set up.
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any, Dict, List, Optional, Tuple

from src.signer import lot_amounts

MIN_SHARES = 5.0
CLIP_SHARES = 5.0
BIG_CLIP_SHARES = 10.0
BIG_EDGE = 0.08
# A move this large over the last 30s marks a value buy as a feed-lag take.
LAG_MOVE = 0.0015
MIN_ASK = 0.03
MAX_ASK = 0.97
SELL_EDGE = 0.03
# Further than this from the book mid, the model is more likely wrong than the book.
MAX_DISAGREE = 0.25
MERGE_EVERY = 20.0
# Merges need the window to still be trading.
MERGE_MIN_LEFT = 45.0
LATE_MIN_LEFT = 15.0
LATE_MAX_LEFT = 120.0
LATE_MIN_FAIR = 0.97
LATE_MAX_ASK = 0.95
LATE_EDGE = 0.02
TICK = Decimal("0.01")


def fee_per_share(price: float, rate: float) -> float:
    if rate <= 0 or not 0 < price < 1:
        return 0.0
    return rate * price * (1.0 - price)


@dataclass
class Holding:
    yes_shares: float = 0.0
    yes_cost: float = 0.0
    no_shares: float = 0.0
    no_cost: float = 0.0

    def shares(self, side: str) -> float:
        return self.yes_shares if side == "YES" else self.no_shares

    def avg(self, side: str) -> float:
        shares = self.shares(side)
        cost = self.yes_cost if side == "YES" else self.no_cost
        return cost / shares if shares > 0 else 0.0

    @property
    def spent(self) -> float:
        return self.yes_cost + self.no_cost


@dataclass
class AccumulateConfig:
    max_combined_cost: float = 0.96
    value_edge: float = 0.04
    imbalance_cap: float = 10.0
    min_time_to_resolution: float = 120.0
    late_favorite: bool = True


@dataclass
class Plan:
    action: str          # "BUY" or "SELL"
    side: str            # "YES" or "NO"
    price: float
    shares: float
    reason: str          # pair, value, lag, late, excess
    edge: float = 0.0


def _down(value: float) -> float:
    return float(Decimal(str(value)).quantize(TICK, rounding=ROUND_DOWN))


def _up(value: float) -> float:
    # round(…, 6) first: 0.40 + 0.01 is 0.41000000000000003 in floats.
    return float(Decimal(str(round(value, 6))).quantize(TICK, rounding=ROUND_UP))


def _other(side: str) -> str:
    return "NO" if side == "YES" else "YES"


def plan_buy(
    fair_up: float,
    asks: Dict[str, float],
    depths: Dict[str, float],
    holding: Holding,
    rate: float,
    seconds_left: float,
    budget_left: float,
    late_budget_left: float,
    cfg: AccumulateConfig,
    lag: bool = False,
) -> Optional[Plan]:
    """The one buy worth doing now, or None."""
    fair = {"YES": fair_up, "NO": 1.0 - fair_up}

    def affordable(side: str, price: float, shares: float, budget: float) -> float:
        if price <= 0:
            return 0.0
        shares = min(shares, depths.get(side, 0.0), budget / price)
        return _down(shares) if shares + 1e-9 >= MIN_SHARES else 0.0

    # Pair buy: complete pairs at a locked-in profit.
    for side in ("YES", "NO"):
        ask = asks.get(side, 0.0)
        mine, theirs = holding.shares(side), holding.shares(_other(side))
        deficit = theirs - mine
        if deficit < 1.0 or not MIN_ASK <= ask <= MAX_ASK:
            continue
        pair_cost = holding.avg(_other(side)) + ask + fee_per_share(ask, rate)
        if pair_cost > cfg.max_combined_cost + 1e-9:
            continue
        # Overshooting the deficit by up to a clip keeps the lot at the minimum.
        want = max(MIN_SHARES, deficit)
        if want - deficit > cfg.imbalance_cap:
            continue
        shares = affordable(side, ask, want, budget_left)
        if shares:
            return Plan("BUY", side, ask, shares, "pair", 1.0 - pair_cost)

    # Value buy: the ask is cheap against the model.
    if seconds_left >= cfg.min_time_to_resolution:
        best = None
        for side in ("YES", "NO"):
            ask = asks.get(side, 0.0)
            if not MIN_ASK <= ask <= MAX_ASK:
                continue
            edge = fair[side] - ask - fee_per_share(ask, rate)
            if edge < cfg.value_edge:
                continue
            clip = BIG_CLIP_SHARES if edge >= BIG_EDGE else CLIP_SHARES
            mine, theirs = holding.shares(side), holding.shares(_other(side))
            room = cfg.imbalance_cap - (mine - theirs)
            clip = min(clip, room)
            if clip + 1e-9 < MIN_SHARES:
                continue
            shares = affordable(side, ask, clip, budget_left)
            if shares and (best is None or edge > best.edge):
                best = Plan("BUY", side, ask, shares, "lag" if lag else "value", edge)
        if best:
            return best

    # Late favorite: a near-certain side still offered a few cents cheap.
    if cfg.late_favorite and LATE_MIN_LEFT <= seconds_left <= LATE_MAX_LEFT:
        for side in ("YES", "NO"):
            ask = asks.get(side, 0.0)
            if fair[side] < LATE_MIN_FAIR or ask <= 0:
                continue
            fee = fee_per_share(ask, rate)
            if ask > min(LATE_MAX_ASK, fair[side] - LATE_EDGE - fee) + 1e-9:
                continue
            shares = affordable(side, ask, CLIP_SHARES * 2, late_budget_left)
            if shares:
                return Plan("BUY", side, ask, shares, "late", fair[side] - ask - fee)
    return None


def plan_sell(
    fair_up: float,
    bids: Dict[str, float],
    bid_depths: Dict[str, float],
    holding: Holding,
) -> Optional[Plan]:
    """Sell the unpaired shares of the heavier side when the bid pays well over fair value."""
    fair = {"YES": fair_up, "NO": 1.0 - fair_up}
    for side in ("YES", "NO"):
        excess = holding.shares(side) - holding.shares(_other(side))
        if excess + 1e-9 < MIN_SHARES:
            continue
        bid = bids.get(side, 0.0)
        if bid - fair[side] < SELL_EDGE:
            continue
        limit = min(_up(fair[side] + 0.01), bid)
        shares = _down(min(excess, bid_depths.get(side, 0.0)))
        if shares + 1e-9 < MIN_SHARES:
            continue
        return Plan("SELL", side, limit, shares, "excess", bid - fair[side])
    return None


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


def top_of_book(book: Dict[str, Any]) -> Tuple[float, float, float, float]:
    """(best bid, size there, best ask, size there). Zeros for an empty side."""
    bids = _levels(book, "bids")
    asks = _levels(book, "asks")
    bid, bid_size = max(bids) if bids else (0.0, 0.0)
    ask, ask_size = min(asks) if asks else (0.0, 0.0)
    return bid, bid_size, ask, ask_size


def depth_at(book: Dict[str, Any], name: str, limit: float) -> float:
    total = 0.0
    for price, size in _levels(book, name):
        if (name == "asks" and price <= limit + 1e-9) or (name == "bids" and price + 1e-9 >= limit):
            total += size
    return total


def mid_of(book: Dict[str, Any]) -> Optional[float]:
    bid, _, ask, _ = top_of_book(book)
    if bid > 0 and ask > 0:
        return (bid + ask) / 2.0
    return None


class Accumulator:
    """Runs accumulate mode for GabagoolStrategy, sharing its bot, tracker, and db."""

    def __init__(self, strategy: Any, cfg: AccumulateConfig, window_fraction: float, late_fraction: float):
        self.s = strategy
        self.cfg = cfg
        self.window_fraction = window_fraction
        self.late_fraction = late_fraction
        self.logger = logging.getLogger("accumulate")
        self.markets: Dict[str, Any] = {}
        self._caps: Dict[str, Tuple[float, float]] = {}
        self._merge_checked: Dict[str, float] = {}
        self._late_spent: Dict[str, float] = {}
        self._no_fair_noted = False

    def holding(self, market_id: str) -> Holding:
        pos = self.s.position_tracker.get_position(market_id)
        if pos is None:
            return Holding()
        return Holding(pos.yes_shares, pos.yes_total_cost, pos.no_shares, pos.no_total_cost)

    def _room_for_new_window(self, market_id: str) -> bool:
        positions = self.s.position_tracker.active_positions
        if market_id in positions:
            return True
        config = getattr(self.s.risk_manager, "config", None)
        limit = int(getattr(config, "max_concurrent_arbitrages", 0) or 0)
        if limit <= 0:
            return True
        live = sum(1 for pos in positions.values() if not getattr(pos, "resolved", False))
        return live < limit

    def _exposure_room(self) -> float:
        config = getattr(self.s.risk_manager, "config", None)
        cap = float(getattr(config, "max_total_exposure", 0) or 0)
        if cap <= 0:
            return float("inf")
        return max(0.0, cap - self.s.position_tracker.get_total_exposure())

    async def step(self, market: Any, allow_new: bool) -> bool:
        """At most one trade on this window. True when something filled."""
        self.markets[market.id] = market
        end = market.end_date
        if end is None:
            return False
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        now = time.time()
        left = end.timestamp() - now
        if left < LATE_MIN_LEFT:
            return False
        feed = self.s.spot_feed
        fair_up = feed.fair_up(market, now) if feed is not None else None
        yes_book = await asyncio.to_thread(self.s.bot.get_order_book, market.yes_token_id)
        no_book = await asyncio.to_thread(self.s.bot.get_order_book, market.no_token_id)
        if self.s.recorder is not None:
            spot = feed.price(market.asset, now) if feed is not None and market.asset else None
            self.s.recorder.record(market, yes_book, no_book, spot, fair_up, now)
        if fair_up is None:
            if not self._no_fair_noted:
                self.logger.info("No fair value yet (spot feed warming up); accumulate waits")
                self._no_fair_noted = True
            return False
        self._no_fair_noted = False

        yes_mid = mid_of(yes_book)
        if yes_mid is not None and abs(fair_up - yes_mid) > MAX_DISAGREE:
            self.logger.debug(
                "Fair $%.3f vs mid $%.3f on %s: model not trusted here",
                fair_up, yes_mid, market.slug or market.id[:16],
            )
            return False

        books = {"YES": yes_book, "NO": no_book}
        tokens = {"YES": market.yes_token_id, "NO": market.no_token_id}
        tops = {side: top_of_book(book) for side, book in books.items()}
        holding = self.holding(market.id)
        fair = {"YES": fair_up, "NO": 1.0 - fair_up}

        sell = plan_sell(
            fair_up,
            {side: tops[side][0] for side in books},
            {side: depth_at(books[side], "bids", fair[side] + 0.01) for side in books},
            holding,
        )
        if sell is not None:
            return await self._sell(market, sell, tokens[sell.side], fair[sell.side], books[sell.side])

        if not allow_new or not self._room_for_new_window(market.id):
            return False
        rate = self.s.fee_rate(market.slug or "")
        asks = {side: tops[side][2] for side in books}
        depths = {side: depth_at(books[side], "asks", asks[side]) for side in books}
        budget_left, late_left = await self._budgets(market.id, holding)
        move = feed.move(market.asset, 30, now) if market.asset else None
        plan = plan_buy(
            fair_up, asks, depths, holding, rate, left, budget_left, late_left, self.cfg,
            lag=move is not None and abs(move) >= LAG_MOVE,
        )
        if plan is None:
            return False
        return await self._buy(market, plan, tokens[plan.side], fair[plan.side], books[plan.side], rate)

    async def _budgets(self, market_id: str, holding: Holding) -> Tuple[float, float]:
        cap = self._caps.get(market_id)
        if cap is None:
            available = float(await asyncio.to_thread(self.s.bot.available_collateral))
            cap = (available * self.window_fraction, available * self.late_fraction)
            self._caps[market_id] = cap
        room = self._exposure_room()
        window_left = max(0.0, cap[0] - holding.spent)
        late_left = max(0.0, cap[1] - self._late_spent.get(market_id, 0.0))
        return min(window_left, room), min(late_left, room)

    async def _buy(self, market: Any, plan: Plan, token: str, fair: float, book: Dict[str, Any], rate: float) -> bool:
        try:
            size_s, units, _ = lot_amounts(plan.price, plan.shares, "BUY")
        except ValueError:
            return False
        shares = float(size_s)
        if shares + 1e-9 < MIN_SHARES:
            return False
        cost = int(units) / 1_000_000 + shares * fee_per_share(plan.price, rate)
        self.logger.info(
            "Accumulate %s %s %.2f @ $%.4f | fair $%.4f | edge %.3f | %s",
            plan.reason, plan.side, shares, plan.price, fair, plan.edge,
            market.slug or market.id[:16],
        )
        result = await asyncio.to_thread(self.s.bot.place_order, token, plan.price, shares, "BUY", "FOK")
        if not result:
            self.logger.info("Accumulate FOK missed %s", market.id[:16])
            return False
        if plan.reason == "late":
            self._late_spent[market.id] = self._late_spent.get(market.id, 0.0) + cost
        first = market.id not in self.s.position_tracker.active_positions
        adder = (
            self.s.position_tracker.add_yes_position if plan.side == "YES"
            else self.s.position_tracker.add_no_position
        )
        adder(
            market_id=market.id,
            shares=shares,
            cost=cost,
            yes_token_id=market.yes_token_id,
            no_token_id=market.no_token_id,
            resolves_at=market.end_date,
            slug=market.slug or "",
        )
        order_id = str(result.get("orderID") or result.get("id") or "")
        self.s.db.save_trade(market.id, plan.side, shares, plan.price, cost, order_id)
        position = self.s.position_tracker.get_position(market.id)
        if position is not None:
            self.s.db.save_position(position)
        if first and not self.s.window_in_stats(market.id):
            self.s.stats_tracker.record_trade(
                market_id=market.id,
                yes_price=plan.price if plan.side == "YES" else 0.0,
                no_price=plan.price if plan.side == "NO" else 0.0,
                profit_margin=plan.edge,
                trade_size=cost,
                notes=f"accumulate {plan.reason}",
            )
        self._ledger(market, plan.side, token, "BUY", plan.reason, plan.price, shares, fair, mid_of(book))
        return True

    async def _sell(self, market: Any, plan: Plan, token: str, fair: float, book: Dict[str, Any]) -> bool:
        self.logger.info(
            "Accumulate sell %s %.2f @ $%.4f | fair $%.4f | %s",
            plan.side, plan.shares, plan.price, fair, market.slug or market.id[:16],
        )
        result = await asyncio.to_thread(self.s.bot.place_order, token, plan.price, plan.shares, "SELL", "FAK")
        if not result:
            error = str(getattr(self.s.bot, "last_order_error", "") or "").lower()
            if "balance" in error or "allowance" in error:
                refresh = getattr(self.s.bot, "refresh_conditional_balance", None)
                if refresh:
                    await asyncio.to_thread(refresh, token)
            return False
        sold = plan.shares
        order_id = str(result.get("orderID") or result.get("id") or "")
        if order_id and not order_id.startswith("dry_run_"):
            order = await asyncio.to_thread(self.s.bot.get_order, order_id)
            if order:
                for key in ("size_matched", "sizeMatched"):
                    if order.get(key) not in (None, ""):
                        sold = float(order[key])
                        break
        if sold < 0.01:
            return False
        position = self.s.position_tracker.get_position(market.id)
        if position is None:
            return False
        gain = position.take_out(plan.side, sold, sold * plan.price)
        self.s.db.save_position(position)
        self.s.db.save_trade(market.id, plan.side, -sold, plan.price, -sold * plan.price, order_id)
        self.logger.info("Sold %.2f %s, realized $%.4f", sold, plan.side, gain)
        self._ledger(market, plan.side, token, "SELL", plan.reason, plan.price, sold, fair, mid_of(book))
        return True

    def _ledger(self, market, side, token, action, reason, price, shares, fair, mid) -> None:
        adder = getattr(self.s.db, "ledger_add", None)
        if adder is None:
            return
        try:
            adder(
                market.id, market.slug or "", getattr(market, "timeframe", "") or "",
                side, token, action, reason, price, shares, fair, mid,
            )
        except Exception as exc:
            self.logger.debug("Ledger write failed: %s", exc)

    async def markouts(self) -> None:
        """Fill in the 10s, 60s, and 300s mids of recent ledger rows."""
        due = getattr(self.s.db, "ledger_due_markouts", None)
        if due is None:
            return
        now = time.time()
        for row in [dict(item) for item in due(now)]:
            market = self.markets.get(row["market_id"])
            end = getattr(market, "end_date", None) if market is not None else None
            closed = end is not None and now >= end.timestamp() - 5
            mid = None
            if not closed:
                book = await asyncio.to_thread(self.s.bot.get_order_book, row["token_id"]) or {}
                mid = mid_of(book)
                closed = not book.get("bids") and not book.get("asks")
            if mid is None:
                # A closed book never gets a mid again; -1 marks the markout as unavailable.
                if not closed:
                    continue
                mid = -1.0
            age = now - float(row["ts"])
            for column, seconds in (("mid_10", 10), ("mid_60", 60), ("mid_300", 300)):
                if row.get(column) is None and age >= seconds:
                    self.s.db.ledger_set_markout(row["id"], column, mid)

    async def merge_pairs(self) -> None:
        """Turn completed pairs into pUSD. One relayer step per window per call."""
        merger = self.s.merger
        if merger is None or not merger.ready():
            return
        now = time.time()
        for market_id, market in list(self.markets.items()):
            if now - self._merge_checked.get(market_id, 0.0) < MERGE_EVERY:
                continue
            self._merge_checked[market_id] = now
            position = self.s.position_tracker.get_position(market_id)
            if position is None or position.resolved:
                continue
            try:
                if market_id in merger.pending:
                    entry = merger.pending[market_id]
                    state = await asyncio.to_thread(merger.poll, market_id)
                    if state == "confirmed":
                        self._book_merge(market, position, float(entry["shares"]))
                    continue
                end = market.end_date
                if end is None or not market.condition_id:
                    continue
                if end.tzinfo is None:
                    end = end.replace(tzinfo=timezone.utc)
                if end.timestamp() - now < MERGE_MIN_LEFT:
                    continue
                pairs = min(position.yes_shares, position.no_shares)
                if pairs + 1e-9 < MIN_SHARES:
                    continue
                held = await asyncio.to_thread(
                    merger.held_shares, market.condition_id,
                    [market.yes_token_id, market.no_token_id],
                )
                pairs = _down(min(pairs, held.get(market.yes_token_id, 0.0), held.get(market.no_token_id, 0.0)))
                if pairs + 1e-9 < MIN_SHARES:
                    continue
                await asyncio.to_thread(
                    merger.submit, market_id, market.condition_id,
                    market.version, market.neg_risk, pairs,
                )
            except Exception as exc:
                self.logger.error("Merge step failed on %s: %s", market_id[:16], exc)

    def _book_merge(self, market: Any, position: Any, pairs: float) -> None:
        gain = position.take_out("YES", pairs, 0.0) + position.take_out("NO", pairs, pairs)
        self.s.db.save_position(position)
        self.logger.info(
            "Merged %.2f pairs on %s into $%.2f pUSD, realized $%.4f",
            pairs, market.slug or market.id[:16], pairs, gain,
        )
        self._ledger(market, "PAIR", market.condition_id, "MERGE", "merge", 1.0, pairs, None, None)
