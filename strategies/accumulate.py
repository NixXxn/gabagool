"""
Accumulate mode: buy both sides in small clips against a fair value.

Every scan looks at one window at most once and takes at most one action:

1. Stop: sell the unpaired shares of the heavier side once their mid is
   STOP_DROP under what was paid and the hedge has had STOP_MIN_AGE to
   fill. The resting hedge is cancelled and confirmed dead before the
   sell; a fill that sneaks in leaves the pair alone. The window takes
   no new buys after a stop.
2. Sell the excess of the heavier side when its bid is well above fair value.
3. Pair buy: top up the lighter side while the pair (average cost of the
   other side plus this ask and fee) still costs under max_combined_cost.
4. Value buy: buy a side whose ask plus fee is at least `value_edge` under
   its fair value, as long as the window stays within `imbalance_cap`
   shares of one-sidedness.
5. Late favorite: in the last two minutes, a side the model prices at 97%+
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
from strategies.adaptive_hedge import (
    AdaptiveHedgeConfig,
    emergency_timeout,
    plan_emergency_best,
    plan_rest_or_take,
    quote_fresh,
)

MIN_SHARES = 5.0
# Marketable BUY orders (FOK/FAK) need at least $1 of maker USDC.
MIN_BUY_USDC = Decimal("1")
CLIP_SHARES = 5.0
BIG_CLIP_SHARES = 10.0
BIG_EDGE = 0.08
# A move this large over the last 30s marks a value buy as a feed-lag take.
LAG_MOVE = 0.0015
# Value buys only open on the favorite. The underdog is the resting hedge.
FAVORITE_MIN = 0.55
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
# The resting hedge is pulled this close to the end; it cannot pair after resolution.
HEDGE_MIN_LEFT = 20.0
# The filled side this far up, or this likely by the model, keeps the window one-sided.
HEDGE_CANCEL_GAIN = 0.50
HEDGE_CANCEL_FAIR = 0.85
# An unfilled hedge almost always means the held side is losing: the hedge only
# fills when the price moves our way. Unpaired shares are sold once their mid
# is this far under the average cost. A fair-value flip alone is not enough:
# the model jumped 20 cents in nine seconds on sol-1h and dumped a fresh entry.
STOP_DROP = 0.08
# The stop sells down to this far under the best bid.
STOP_SLIP = 0.03
# Cheaper shares are underdog lots the $1 minimum forced on a pair buy; they
# were never the favorite and have little left to lose.
STOP_MIN_AVG = 0.20
# Give the resting hedge time to fill (median fill ~17s, p90 ~97s today) before
# any stop. Inside the last STOP_LATE_LEFT the age gate is skipped.
STOP_MIN_AGE = 90.0
STOP_LATE_LEFT = 45.0
# After cancel, wait this long for a racing fill before selling the favorite.
STOP_CANCEL_WAIT = 0.5
STOP_CANCEL_POLLS = 3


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


def _tick(tick: Any = None) -> Decimal:
    if tick is None:
        return TICK
    try:
        value = Decimal(str(tick))
    except Exception:
        return TICK
    return value if value > 0 else TICK


def _down_price(value: float, tick: Any = None) -> float:
    step = _tick(tick)
    return float(Decimal(str(round(value, 8))).quantize(step, rounding=ROUND_DOWN))


def _up_price(value: float, tick: Any = None) -> float:
    # round first: float noise (0.40 + 0.01) must not bump an extra tick.
    step = _tick(tick)
    return float(Decimal(str(round(value, 8))).quantize(step, rounding=ROUND_UP))


def _down_shares(value: float) -> float:
    """Share lots stay at 0.01 even when the price tick is $0.001."""
    return float(Decimal(str(round(value, 6))).quantize(TICK, rounding=ROUND_DOWN))


def min_buy_shares(price: float) -> float:
    """Fewest shares a marketable BUY may send. 5 shares and at least $1."""
    if price <= 0:
        return float("inf")
    # Share lots stay at 0.01 even when the price tick is $0.001.
    dollars = float((MIN_BUY_USDC / Decimal(str(price))).quantize(TICK, rounding=ROUND_UP))
    return max(MIN_SHARES, dollars)


def market_tick(market: Any) -> Decimal:
    """Use Gamma's orderPriceMinTickSize when present; otherwise one cent."""
    tick = getattr(market, "price_tick", None)
    if tick not in (None, "", 0):
        return _tick(tick)
    return TICK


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
    move: Optional[float] = None,
) -> Optional[Plan]:
    """The one buy worth doing now, or None.

    Value/lag opens only on the favorite (fair >= FAVORITE_MIN). Pair buys
    and the resting hedge still take the underdog.
    """
    fair = {"YES": fair_up, "NO": 1.0 - fair_up}

    def affordable(side: str, price: float, shares: float, budget: float) -> float:
        """Shares we can take. Never under the CLOB's $1 / 5-share marketable floor."""
        if price <= 0:
            return 0.0
        need = min_buy_shares(price)
        shares = max(shares, need)
        shares = min(shares, depths.get(side, 0.0), budget / price)
        shares = _down_shares(shares)
        return shares if shares + 1e-9 >= need else 0.0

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
        need = min_buy_shares(ask)
        want = max(need, deficit)
        if want - deficit > cfg.imbalance_cap:
            continue
        shares = affordable(side, ask, want, budget_left)
        if shares:
            return Plan("BUY", side, ask, shares, "pair", 1.0 - pair_cost)

    # Value buy: only the favorite, and only when its ask is cheap vs the model.
    # Buying the dog first left windows one-sided on the side most likely to lose;
    # the resting hedge belongs on the underdog.
    if seconds_left >= cfg.min_time_to_resolution:
        best = None
        for side in ("YES", "NO"):
            if fair[side] + 1e-9 < FAVORITE_MIN:
                continue
            ask = asks.get(side, 0.0)
            if not MIN_ASK <= ask <= MAX_ASK:
                continue
            # Lag: the spot move must point at this favorite.
            if lag and move is not None:
                if side == "YES" and move < LAG_MOVE:
                    continue
                if side == "NO" and move > -LAG_MOVE:
                    continue
            edge = fair[side] - ask - fee_per_share(ask, rate)
            if edge < cfg.value_edge:
                continue
            need = min_buy_shares(ask)
            clip = max(need, BIG_CLIP_SHARES if edge >= BIG_EDGE else CLIP_SHARES)
            mine, theirs = holding.shares(side), holding.shares(_other(side))
            # The $1 floor can force a clip bigger than the imbalance cap at
            # cheap asks; that is still a legal order, so it is allowed once.
            room = cfg.imbalance_cap - (mine - theirs)
            if mine - theirs + need > max(cfg.imbalance_cap, need) + 1e-9:
                continue
            if room + 1e-9 < need and mine - theirs > 0:
                continue
            shares = affordable(side, ask, clip, budget_left)
            # Prefer the stronger favorite, then the larger edge.
            rank = (fair[side], edge)
            if shares and (best is None or rank > (fair[best.side], best.edge)):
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
            shares = affordable(side, ask, max(CLIP_SHARES * 2, min_buy_shares(ask)), late_budget_left)
            if shares:
                return Plan("BUY", side, ask, shares, "late", fair[side] - ask - fee)
    return None


def hedge_target(
    holding: Holding, max_combined: float, tick: Any = None
) -> Optional[Tuple[str, float, float]]:
    """(lighter side, limit, shares) that pairs every unpaired share at max_combined or less.

    A resting limit fills as maker, so there is no fee in the price. The limit
    uses the book's price tick ($0.001 on many 15m/1h books) so we are not a
    full cent behind top of book.
    """
    step = _tick(tick)
    for heavy in ("YES", "NO"):
        excess = holding.shares(heavy) - holding.shares(_other(heavy))
        if excess + 1e-9 < MIN_SHARES:
            continue
        price = min(_down_price(max_combined - holding.avg(heavy), step), 0.999)
        if price < float(step):
            return None
        return _other(heavy), price, _down_shares(excess)
    return None


def plan_sell(
    fair_up: float,
    bids: Dict[str, float],
    bid_depths: Dict[str, float],
    holding: Holding,
    tick: Any = None,
) -> Optional[Plan]:
    """Sell the unpaired shares of the heavier side when the bid pays well over fair value."""
    step = _tick(tick)
    fair = {"YES": fair_up, "NO": 1.0 - fair_up}
    for side in ("YES", "NO"):
        excess = holding.shares(side) - holding.shares(_other(side))
        if excess + 1e-9 < MIN_SHARES:
            continue
        bid = bids.get(side, 0.0)
        if bid - fair[side] < SELL_EDGE:
            continue
        limit = min(_up_price(fair[side] + float(step), step), bid)
        shares = _down_shares(min(excess, bid_depths.get(side, 0.0)))
        if shares + 1e-9 < MIN_SHARES:
            continue
        return Plan("SELL", side, limit, shares, "excess", bid - fair[side])
    return None


def stop_limit(bid: float, tick: Any = None) -> float:
    """Lowest price a stop sells at: STOP_SLIP under the best bid, never under one tick."""
    step = _tick(tick)
    return max(_up_price(bid - STOP_SLIP, step), float(step))


def plan_stop(
    bids: Dict[str, float],
    marks: Dict[str, float],
    bid_depths: Dict[str, float],
    holding: Holding,
    tick: Any = None,
) -> Optional[Plan]:
    """Sell the unpaired shares of the heavier side once the mid has dropped.

    `marks` is the mid of each side (the bid when there is no ask) and
    `bid_depths` the size bid at stop_limit() or better. The model is not
    consulted: a fair-value flip without a book move dumped a live hedge.
    """
    for side in ("YES", "NO"):
        excess = holding.shares(side) - holding.shares(_other(side))
        if excess + 1e-9 < MIN_SHARES:
            continue
        bid = bids.get(side, 0.0)
        if bid <= 0:
            continue
        avg = holding.avg(side)
        if avg < STOP_MIN_AVG:
            continue
        mark = marks.get(side) or bid
        if mark > avg - STOP_DROP + 1e-9:
            continue
        shares = _down_shares(min(excess, bid_depths.get(side, 0.0)))
        if shares + 1e-9 < MIN_SHARES:
            continue
        return Plan("SELL", side, stop_limit(bid, tick), shares, "stop", bid - avg)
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


def sell_fill_price(book: Dict[str, Any], shares: float, limit: float) -> float:
    """Average price a marketable sell of `shares` gets from the bids at `limit` or better."""
    left, proceeds = shares, 0.0
    for price, size in sorted(_levels(book, "bids"), reverse=True):
        if price + 1e-9 < limit or left <= 1e-9:
            break
        take = min(left, size)
        proceeds += take * price
        left -= take
    filled = shares - left
    return proceeds / filled if filled > 1e-9 else limit


class Accumulator:
    """Runs accumulate mode for GabagoolStrategy, sharing its bot, tracker, and db."""

    def __init__(
        self,
        strategy: Any,
        cfg: AccumulateConfig,
        window_fraction: float,
        late_fraction: float,
        hedge_mode: str = "legacy",
        adaptive: Optional[AdaptiveHedgeConfig] = None,
        book_feed: Any = None,
        shadow: Any = None,
    ):
        self.s = strategy
        self.cfg = cfg
        self.window_fraction = window_fraction
        self.late_fraction = late_fraction
        self.hedge_mode = str(hedge_mode or "legacy").lower()
        self.adaptive = adaptive or AdaptiveHedgeConfig()
        self.book_feed = book_feed
        self.shadow = shadow
        self.logger = logging.getLogger("accumulate")
        self.markets: Dict[str, Any] = {}
        self._caps: Dict[str, Tuple[float, float]] = {}
        self._merge_checked: Dict[str, float] = {}
        self._late_spent: Dict[str, float] = {}
        self.hedges: Dict[str, dict] = {}
        self._hedge_done: set = set()
        # Windows that were stopped out: no hedge and no new buys there.
        self._stopped: set = set()
        # First fill time per window; used when there is no resting hedge yet.
        self._opened_at: Dict[str, float] = {}
        # Last adaptive rest price per market (stale quotes must not relax).
        self._adaptive_rest_price: Dict[str, float] = {}
        # Receive timestamps for books fetched this scan (REST = fresh at fetch).
        self._book_recv: Dict[str, float] = {}
        loader = getattr(self.s.db, "acc_hedges_open", None)
        try:
            for row in loader() if callable(loader) else []:
                self.hedges[str(row["market_id"])] = dict(row)
                self._adaptive_rest_price[str(row["market_id"])] = float(row.get("price") or 0)
        except Exception:
            self.hedges = {}
        self._no_fair_noted = False

    @property
    def adaptive_hedge_live(self) -> bool:
        """True when live uses an adaptive ladder (no fixed mid-drop stop)."""
        return self.hedge_mode in {
            "adaptive_only",
            "duration_adaptive",
            "duration_adaptive_no_stop",
        }

    @property
    def policy_mode(self) -> str:
        """Canonical policy id for pair_cap / emergency helpers."""
        if self.hedge_mode in ("duration_adaptive", "duration_adaptive_no_stop"):
            return "duration_adaptive_no_stop"
        if self.hedge_mode == "adaptive_only":
            return "adaptive_only"
        return "legacy"

    # Back-compat alias used by older tests / call sites.
    @property
    def adaptive_only(self) -> bool:
        return self.adaptive_hedge_live

    def _is_unhedged(self, holding: Holding) -> bool:
        for heavy in ("YES", "NO"):
            if holding.shares(heavy) - holding.shares(_other(heavy)) + 1e-9 >= MIN_SHARES:
                return True
        return False

    def _unhedged_age(self, market_id: str) -> float:
        """Seconds since first fill. Not reset when the resting hedge is replaced."""
        opened = float(self._opened_at.get(market_id) or 0)
        return max(0.0, time.time() - opened) if opened > 0 else 0.0

    def _hedge_age(self, market_id: str) -> float:
        return self._unhedged_age(market_id)

    def _subscribe_books(self, market: Any) -> None:
        feed = self.book_feed
        if feed is None:
            return
        feed.subscribe([market.yes_token_id, market.no_token_id])

    def _unsubscribe_books(self, market: Any) -> None:
        feed = self.book_feed
        if feed is None or not hasattr(feed, "unsubscribe"):
            return
        try:
            feed.unsubscribe([market.yes_token_id, market.no_token_id])
        except Exception:
            pass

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
        if left < HEDGE_MIN_LEFT and market.id in self.hedges:
            await self._drop_hedge(market.id, "window ending")
        if left < LATE_MIN_LEFT:
            # Stop asking the CLOB / WS for books that are about to disappear.
            self._unsubscribe_books(market)
            return False
        feed = self.s.spot_feed
        fair_up = feed.fair_up(market, now) if feed is not None else None
        yes_book = await asyncio.to_thread(self.s.bot.get_order_book, market.yes_token_id)
        no_book = await asyncio.to_thread(self.s.bot.get_order_book, market.no_token_id)
        # REST books fetched this scan are fresh at `now` (≤500ms gate).
        self._book_recv = {
            str(market.yes_token_id): now,
            str(market.no_token_id): now,
        }
        if self.s.recorder is not None:
            spot = feed.price(market.asset, now) if feed is not None and market.asset else None
            self.s.recorder.record(market, yes_book, no_book, spot, fair_up, now)
        books = {"YES": yes_book, "NO": no_book}
        tokens = {"YES": market.yes_token_id, "NO": market.no_token_id}
        tick = market_tick(market)
        self._subscribe_books(market)
        hedged = await self._sync_hedge(market, books, fair_up, left)

        yes_mid = mid_of(yes_book)
        trusted = fair_up is not None and (yes_mid is None or abs(fair_up - yes_mid) <= MAX_DISAGREE)
        # Fixed mid-drop stop is legacy only. Duration-adaptive uses emergency best-exit.
        if not self.adaptive_hedge_live:
            stopped = await self._stop_out(market, books, tokens, tick, left)
            if stopped is not None:
                return stopped or hedged

        if fair_up is None:
            if not self._no_fair_noted:
                self.logger.info("No fair value yet (spot feed warming up); accumulate waits")
                self._no_fair_noted = True
            return hedged
        self._no_fair_noted = False

        if not trusted:
            self.logger.debug(
                "Fair $%.3f vs mid $%.3f on %s: model not trusted here",
                fair_up, yes_mid, market.slug or market.id[:16],
            )
            return hedged

        tops = {side: top_of_book(book) for side, book in books.items()}
        holding = self.holding(market.id)
        fair = {"YES": fair_up, "NO": 1.0 - fair_up}

        sell = plan_sell(
            fair_up,
            {side: tops[side][0] for side in books},
            {side: depth_at(books[side], "bids", fair[side] + float(tick)) for side in books},
            holding,
            tick=tick,
        )
        if sell is not None:
            sold = await self._sell(market, sell, tokens[sell.side], fair[sell.side], books[sell.side])
            if sold:
                await self._sync_hedge(market, books, fair_up, left)
            return sold or hedged

        if not allow_new or market.id in self._stopped or not self._room_for_new_window(market.id):
            return hedged
        if (
            self.adaptive_hedge_live
            and self.adaptive.block_add_while_unhedged
            and self._is_unhedged(holding)
        ):
            return hedged
        rate = self.s.fee_rate(market.slug or "")
        asks = {side: tops[side][2] for side in books}
        depths = {side: depth_at(books[side], "asks", asks[side]) for side in books}
        budget_left, late_left = await self._budgets(market.id, holding)
        move = feed.move(market.asset, 30, now) if market.asset else None
        plan = plan_buy(
            fair_up, asks, depths, holding, rate, left, budget_left, late_left, self.cfg,
            lag=move is not None and abs(move) >= LAG_MOVE,
            move=move,
        )
        if plan is None:
            return hedged
        bought = await self._buy(market, plan, tokens[plan.side], fair[plan.side], books[plan.side], rate)
        if bought:
            await self._sync_hedge(market, books, fair_up, left)
        return bought or hedged

    def _stop_plan(self, market: Any, books: Dict[str, Any], tick: Any) -> Optional[Plan]:
        bids = {side: top_of_book(book)[0] for side, book in books.items()}
        marks = {side: mid_of(book) or bids[side] for side, book in books.items()}
        depths = {
            side: depth_at(books[side], "bids", stop_limit(bids[side], tick)) if bids[side] > 0 else 0.0
            for side in books
        }
        return plan_stop(bids, marks, depths, self.holding(market.id), tick=tick)

    def _stop_age_ok(self, market_id: str, left: float) -> bool:
        """False while the hedge (or the first fill) is still younger than STOP_MIN_AGE."""
        if left <= STOP_LATE_LEFT:
            return True
        now = time.time()
        row = self.hedges.get(market_id)
        if row is not None:
            placed = float(row.get("placed_at") or 0)
            return placed > 0 and now - placed >= STOP_MIN_AGE
        opened = float(self._opened_at.get(market_id) or 0)
        # No fill yet, or the clock was lost across a restart: do not dump.
        return opened > 0 and now - opened >= STOP_MIN_AGE

    async def _stop_out(
        self, market: Any, books: Dict[str, Any], tokens: Dict[str, str],
        tick: Any, left: float,
    ) -> Optional[bool]:
        """Sell unpaired shares that have gone wrong. None when no stop applies."""
        plan = self._stop_plan(market, books, tick)
        if plan is None:
            return None
        if market.id not in self._stopped and not self._stop_age_ok(market.id, left):
            return None
        if market.id not in self._stopped:
            self._stopped.add(market.id)
            # Pull the hedge first and wait out a racing fill before selling.
            await self._drop_hedge(market.id, "stop", confirm=True, books=books)
            holding = self.holding(market.id)
            # The cancel raced a fill: the window is paired, keep it.
            if hedge_target(holding, self.cfg.max_combined_cost, tick=tick) is None:
                if holding.shares("YES") > 0 and holding.shares("NO") > 0:
                    self._stopped.discard(market.id)
                    self.logger.info(
                        "Stop aborted: hedge filled during cancel on %s",
                        market.slug or market.id[:16],
                    )
                    return True
            plan = self._stop_plan(market, books, tick)
            if plan is None:
                return False
        return await self._sell(market, plan, tokens[plan.side], None, books[plan.side])

    async def _sync_hedge(self, market: Any, books: Dict[str, Any], fair_up: Optional[float], left: float) -> bool:
        """Keep one resting limit on the lighter side sized to the unpaired shares.

        Returns True when the limit bought something since the last scan.
        """
        if self.adaptive_hedge_live:
            return await self._sync_hedge_adaptive(market, books, fair_up, left)
        row = self.hedges.get(market.id)
        filled = False
        if row is not None:
            filled = await self._book_hedge_fills(row, books)
            row = self.hedges.get(market.id)
        holding = self.holding(market.id)
        tick = market_tick(market)
        target = hedge_target(holding, self.cfg.max_combined_cost, tick=tick)
        if market.id in self._stopped:
            if row is not None:
                await self._drop_hedge(market.id, "stop")
            return filled
        if market.id in self._hedge_done:
            if row is not None:
                await self._drop_hedge(market.id, "kept one-sided")
            return filled
        # Cancel an existing hedge once the held side has run. Do not use this
        # to skip the first place: a value buy is often on a side the model
        # already prices above 85%, and that left every window one-legged.
        if row is not None and target is not None:
            heavy = _other(target[0])
            if self._heavy_ran(holding, heavy, books.get(heavy) or {}, fair_up):
                self._hedge_done.add(market.id)
                await self._drop_hedge(
                    market.id, f"{heavy} up 50% or fair >= {HEDGE_CANCEL_FAIR:.2f}"
                )
                return filled
        if row is not None:
            remaining = float(row["size"]) - float(row["booked"] or 0)
            same = (
                target is not None
                and target[0] == row["side"]
                and abs(target[1] - float(row["price"])) < 0.005
                and abs(target[2] - remaining) < 1.0
            )
            if same:
                return filled
            await self._drop_hedge(market.id, "size or price changed")
        if target is None or left < HEDGE_MIN_LEFT:
            return filled
        side, price, shares = target
        # Books move fast under NEX; refresh the complement before resting or taking.
        token = market.yes_token_id if side == "YES" else market.no_token_id
        fresh = await asyncio.to_thread(self.s.bot.get_order_book, token) or {}
        books = dict(books)
        books[side] = fresh
        ask = top_of_book(fresh)[2]
        bid = top_of_book(fresh)[0]
        if 0 < ask <= price:
            # Crossing: take the ask now instead of resting (post-only would reject).
            return await self._take_hedge(market, side, token, ask, shares, books) or filled
        # Sit at the front of the bid queue when the cap allows, using the book's tick.
        if bid > 0:
            join = _down_price(min(price, bid + float(tick)), tick)
            if join >= float(tick) and (ask <= 0 or join < ask):
                price = join
            else:
                price = _down_price(price, tick)
        else:
            price = _down_price(price, tick)
        try:
            size_s, _, _ = lot_amounts(price, shares, "BUY")
        except ValueError:
            return filled
        size = float(size_s)
        if size + 1e-9 < MIN_SHARES:
            return filled
        # Resting maker buys are not "marketable"; the $1 floor does not apply.
        # Still keep the 5-share lot the CLOB requires.
        placed = await asyncio.to_thread(
            self.s.bot.place_order, token, price, size, "BUY", "GTC", "0", True,
        )
        if not placed:
            error = str(getattr(self.s.bot, "last_order_error", "") or "")
            self.logger.info(
                "Hedge limit rejected on %s%s",
                market.slug or market.id[:16],
                f": {error[:120]}" if error else "",
            )
            return filled
        order_id = str(placed.get("orderID") or placed.get("id") or "")
        if not order_id:
            return filled
        end = market.end_date
        if end is not None and end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        row = {
            "market_id": market.id, "order_id": order_id, "side": side, "token_id": token,
            "price": price, "size": size, "booked": 0.0,
            "resolves_at": end.timestamp() if end is not None else 0.0,
            "placed_at": time.time(),
        }
        self.hedges[market.id] = row
        self._db("acc_hedge_save", row)
        self.logger.info(
            "Hedge limit %s %.2f @ $%.2f (pair <= $%.2f) | %s",
            side, size, price, self.cfg.max_combined_cost, market.slug or market.id[:16],
        )
        return filled

    async def _sync_hedge_adaptive(
        self, market: Any, books: Dict[str, Any], fair_up: Optional[float], left: float
    ) -> bool:
        """Duration-adaptive ladder + emergency best-exit. No fixed mid-drop stop."""
        row = self.hedges.get(market.id)
        filled = False
        if row is not None:
            filled = await self._book_hedge_fills(row, books)
            row = self.hedges.get(market.id)
        holding = self.holding(market.id)
        tick = market_tick(market)
        # Emergency / stop exit: no new hedges and cancel any resting limit.
        if market.id in self._stopped or market.id in self._hedge_done:
            if row is not None:
                await self._drop_hedge(
                    market.id,
                    "emergency exit" if market.id in self._stopped else "kept one-sided",
                )
            return filled

        unpaired = None
        for heavy in ("YES", "NO"):
            excess = holding.shares(heavy) - holding.shares(_other(heavy))
            if excess + 1e-9 >= MIN_SHARES:
                unpaired = (heavy, excess, holding.avg(heavy))
                break
        if row is not None and unpaired is not None:
            heavy = unpaired[0]
            if self._heavy_ran(holding, heavy, books.get(heavy) or {}, fair_up):
                self._hedge_done.add(market.id)
                await self._drop_hedge(
                    market.id, f"{heavy} up 50% or fair >= {HEDGE_CANCEL_FAIR:.2f}"
                )
                return filled
        if unpaired is None or left < HEDGE_MIN_LEFT:
            if row is not None and unpaired is None:
                await self._drop_hedge(market.id, "paired")
            return filled

        heavy, shares, avg = unpaired
        light = _other(heavy)
        age = self._unhedged_age(market.id)
        timeframe = getattr(market, "timeframe", "") or "15m"
        mode = self.policy_mode
        self.adaptive.fee_rate = float(self.s.fee_rate(market.slug or "") or 0)
        light_token = market.yes_token_id if light == "YES" else market.no_token_id
        heavy_token = market.yes_token_id if heavy == "YES" else market.no_token_id

        underdog, light_ts = self._fresh_book(light, light_token, books)
        heavy_book, heavy_ts = self._fresh_book(heavy, heavy_token, books)
        books = dict(books)
        books[light] = underdog
        books[heavy] = heavy_book
        now = time.time()
        light_fresh = quote_fresh(light_ts, now, self.adaptive.max_quote_age_ms)
        heavy_fresh = quote_fresh(heavy_ts, now, self.adaptive.max_quote_age_ms)

        # Emergency: sell first leg vs buy complement (fees + depth). Cancel limits first.
        timeout = emergency_timeout(mode, timeframe, self.adaptive)
        if (
            timeout is not None
            and age + 1e-9 >= timeout
            and light_fresh
            and heavy_fresh
        ):
            exited = await self._emergency_exit(
                market, books, heavy, light, shares, avg, light_token, tick,
            )
            return exited or filled

        plan = plan_rest_or_take(
            heavy, shares, avg, age, timeframe, mode, underdog, self.adaptive,
            tick=float(tick),
        )
        if plan is None:
            return filled

        prior = float(self._adaptive_rest_price.get(market.id) or (row or {}).get("price") or 0)
        if plan.action == "take":
            if not light_fresh:
                return filled
            if row is not None:
                await self._drop_hedge(market.id, "adaptive take")
            took = await self._take_hedge(market, light, light_token, plan.price, plan.shares, books)
            if took:
                self._adaptive_rest_price.pop(market.id, None)
            return took or filled

        price = plan.price
        if prior > 0 and price + 1e-9 > prior and not light_fresh:
            return filled
        remaining = float(row["size"]) - float(row["booked"] or 0) if row else 0.0
        same = (
            row is not None
            and row["side"] == light
            and abs(float(row["price"]) - price) < 0.005
            and abs(plan.shares - remaining) < 1.0
        )
        if same:
            return filled
        if row is not None:
            await self._drop_hedge(market.id, "adaptive size or price changed")

        ask = top_of_book(underdog)[2]
        bid = top_of_book(underdog)[0]
        if 0 < ask <= price and light_fresh:
            took = await self._take_hedge(market, light, light_token, ask, plan.shares, books)
            if took:
                self._adaptive_rest_price.pop(market.id, None)
            return took or filled
        if bid > 0:
            join = _down_price(min(price, bid + float(tick)), tick)
            if join >= float(tick) and (ask <= 0 or join < ask):
                price = join
            else:
                price = _down_price(price, tick)
        else:
            price = _down_price(price, tick)
        try:
            size_s, _, _ = lot_amounts(price, plan.shares, "BUY")
        except ValueError:
            return filled
        size = float(size_s)
        if size + 1e-9 < MIN_SHARES:
            return filled
        placed = await asyncio.to_thread(
            self.s.bot.place_order, light_token, price, size, "BUY", "GTC", "0", True,
        )
        if not placed:
            error = str(getattr(self.s.bot, "last_order_error", "") or "")
            self.logger.info(
                "Adaptive hedge rejected on %s%s",
                market.slug or market.id[:16],
                f": {error[:120]}" if error else "",
            )
            return filled
        order_id = str(placed.get("orderID") or placed.get("id") or "")
        if not order_id:
            return filled
        end = market.end_date
        if end is not None and end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        row = {
            "market_id": market.id, "order_id": order_id, "side": light, "token_id": light_token,
            "price": price, "size": size, "booked": 0.0,
            "resolves_at": end.timestamp() if end is not None else 0.0,
            "placed_at": time.time(),
        }
        self.hedges[market.id] = row
        self._adaptive_rest_price[market.id] = price
        self._db("acc_hedge_save", row)
        self.logger.info(
            "Adaptive hedge %s %.2f @ $%.2f (pair <= $%.2f age %.0fs mode %s) | %s",
            light, size, price, plan.pair_cap, age, mode, market.slug or market.id[:16],
        )
        return filled

    async def _emergency_exit(
        self,
        market: Any,
        books: Dict[str, Any],
        heavy: str,
        light: str,
        shares: float,
        avg: float,
        light_token: str,
        tick: Any,
    ) -> bool:
        """Cancel open limits, then sell heavy or FOK the complement — whichever is better."""
        plan = plan_emergency_best(
            heavy, shares, avg, books.get(heavy) or {}, books.get(light) or {}, self.adaptive,
        )
        if plan is None:
            self.logger.info(
                "Emergency timeout but no executable exit on %s",
                market.slug or market.id[:16],
            )
            return False
        # Always pull resting hedge limits before liquidating the unhedged leg.
        await self._drop_hedge(market.id, "emergency", confirm=True, books=books)
        holding = self.holding(market.id)
        if not self._is_unhedged(holding):
            self.logger.info(
                "Emergency aborted: hedge filled during cancel on %s",
                market.slug or market.id[:16],
            )
            return True
        # Recompute size after cancel race.
        shares = holding.shares(heavy) - holding.shares(light)
        avg = holding.avg(heavy)
        plan = plan_emergency_best(
            heavy, shares, avg, books.get(heavy) or {}, books.get(light) or {}, self.adaptive,
        )
        if plan is None:
            self._stopped.add(market.id)
            return False

        self._stopped.add(market.id)  # no re-entry after emergency exit
        self._adaptive_rest_price.pop(market.id, None)
        tokens = {"YES": market.yes_token_id, "NO": market.no_token_id}
        if plan.action == "sell":
            bid = top_of_book(books.get(heavy) or {})[0]
            limit = stop_limit(bid, tick) if bid > 0 else max(float(tick), float(plan.price))
            sell = Plan("SELL", heavy, limit, min(shares, plan.shares), "emergency", plan.edge)
            self.logger.info(
                "Emergency sell %s %.2f @ $%.2f | %s",
                heavy, sell.shares, sell.price, market.slug or market.id[:16],
            )
            return await self._sell(market, sell, tokens[heavy], None, books.get(heavy) or {})

        ask = float(plan.price)
        self.logger.info(
            "Emergency hedge %s %.2f @ $%.2f | %s",
            light, plan.shares, ask, market.slug or market.id[:16],
        )
        return await self._take_hedge(market, light, light_token, ask, plan.shares, books)

    def _fresh_book(
        self, side: str, token: str, books: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], Optional[float]]:
        """Prefer a fresher WS book; otherwise the REST book from this scan."""
        rest = books.get(side) or {}
        rest_ts = self._book_recv.get(str(token))
        feed = self.book_feed
        if feed is not None:
            snap, ts = feed.book(token)
            if snap is not None and ts is not None:
                if rest_ts is None or float(ts) + 1e-9 >= float(rest_ts):
                    return snap, ts
        return rest, rest_ts

    async def _take_hedge(
        self, market: Any, side: str, token: str, ask: float, shares: float, books: Dict[str, Any]
    ) -> bool:
        """FOK the complement when it already clears the pair cap."""
        need = min_buy_shares(ask)
        want = max(shares, need)
        depth = depth_at(books.get(side) or {}, "asks", ask)
        want = _down_shares(min(want, depth))
        if want + 1e-9 < need:
            self.logger.info(
                "Pair ask $%.2f is under the hedge price but thinner than the $1 lot on %s",
                ask, market.slug or market.id[:16],
            )
            return False
        try:
            size_s, units, _ = lot_amounts(ask, want, "BUY")
        except ValueError:
            return False
        size = float(size_s)
        cost = int(units) / 1_000_000
        self.logger.info(
            "Hedge take %s %.2f @ $%.2f | %s",
            side, size, ask, market.slug or market.id[:16],
        )
        result = await asyncio.to_thread(self.s.bot.place_order, token, ask, size, "BUY", "FOK")
        if not result:
            return False
        adder = (
            self.s.position_tracker.add_yes_position if side == "YES"
            else self.s.position_tracker.add_no_position
        )
        adder(
            market_id=market.id, shares=size, cost=cost,
            yes_token_id=market.yes_token_id, no_token_id=market.no_token_id,
            resolves_at=market.end_date, slug=market.slug or "",
        )
        order_id = str(result.get("orderID") or result.get("id") or "")
        self.s.db.save_trade(market.id, side, size, ask, cost, order_id)
        position = self.s.position_tracker.get_position(market.id)
        if position is not None:
            self.s.db.save_position(position)
        self._ledger(market, side, token, "BUY", "hedge", ask, size, None, mid_of(books.get(side) or {}))
        return True

    def _heavy_ran(self, holding: Holding, heavy: str, book: Dict[str, Any], fair_up: Optional[float]) -> bool:
        avg = holding.avg(heavy)
        bid = top_of_book(book)[0]
        if avg > 0 and bid >= avg * (1.0 + HEDGE_CANCEL_GAIN):
            return True
        if fair_up is not None:
            fair = fair_up if heavy == "YES" else 1.0 - fair_up
            return fair >= HEDGE_CANCEL_FAIR
        return False

    async def _book_hedge_fills(self, row: dict, books: Optional[Dict[str, Any]] = None) -> bool:
        """Add what the resting limit bought to the position. Clears the row once it is done."""
        order_id = str(row["order_id"])
        booked = float(row["booked"] or 0)
        size = float(row["size"])
        price = float(row["price"])
        if order_id.startswith("dry_run_"):
            book = (books or {}).get(row["side"]) if books else None
            ask = top_of_book(book)[2] if book else 0.0
            matched = size if 0 < ask <= price else booked
            still_open = matched < size
        else:
            order = await asyncio.to_thread(self.s.bot.get_order, order_id)
            if not order:
                return False
            matched = booked
            for key in ("size_matched", "sizeMatched"):
                if order.get(key) not in (None, ""):
                    matched = float(order[key])
                    break
            status = str(order.get("status") or "").lower()
            still_open = status in {"live", "open", "delayed", "unmatched"} and matched < size - 1e-6
        delta = matched - booked
        filled = False
        if delta >= 0.01:
            position = self.s.position_tracker.get_position(row["market_id"])
            adder = (
                self.s.position_tracker.add_yes_position if row["side"] == "YES"
                else self.s.position_tracker.add_no_position
            )
            adder(
                market_id=row["market_id"],
                shares=delta,
                cost=delta * price,
                yes_token_id=getattr(position, "yes_token_id", "") if position else "",
                no_token_id=getattr(position, "no_token_id", "") if position else "",
            )
            position = self.s.position_tracker.get_position(row["market_id"])
            if position is not None:
                self.s.db.save_position(position)
            self.s.db.save_trade(row["market_id"], row["side"], delta, price, delta * price, order_id)
            market = self.markets.get(row["market_id"])
            if market is not None:
                self._ledger(market, row["side"], row["token_id"], "BUY", "hedge", price, delta, None, None)
            self.logger.info("Hedge limit filled %s %.2f @ $%.2f", row["side"], delta, price)
            row["booked"] = matched
            filled = True
        if still_open:
            if filled:
                self._db("acc_hedge_save", row)
        else:
            self.hedges.pop(row["market_id"], None)
            self._db("acc_hedge_clear", row["market_id"])
        return filled

    async def _drop_hedge(
        self, market_id: str, reason: str, confirm: bool = False, books: Optional[Dict[str, Any]] = None,
    ) -> None:
        row = self.hedges.get(market_id)
        if row is None:
            return
        order_id = str(row["order_id"])
        if not order_id.startswith("dry_run_"):
            await asyncio.to_thread(self.s.bot.cancel_order, order_id)
        # A cancel can race a fill. Book what matched, and on a stop keep
        # watching the order for a beat so a late match is not orphaned.
        await self._book_hedge_fills(row, books)
        if confirm and not order_id.startswith("dry_run_"):
            for _ in range(STOP_CANCEL_POLLS):
                await asyncio.sleep(STOP_CANCEL_WAIT)
                self.hedges[market_id] = row
                await self._book_hedge_fills(row, books)
        elif confirm and order_id.startswith("dry_run_"):
            # Dry-run has no cancel race; one more book pass is enough for tests.
            self.hedges[market_id] = row
            await self._book_hedge_fills(row, books)
        self.hedges.pop(market_id, None)
        self._db("acc_hedge_clear", market_id)
        self.logger.info("Hedge limit cancelled (%s) on %s", reason, market_id[:16])

    async def sweep_hedges(self) -> None:
        """Cancel resting hedges of windows that are ending or no longer scanned."""
        now = time.time()
        for market_id, row in list(self.hedges.items()):
            end = float(row.get("resolves_at") or 0)
            if end and now > end - HEDGE_MIN_LEFT:
                await self._drop_hedge(market_id, "window ending")
                market = self.markets.get(market_id)
                if market is not None:
                    self._unsubscribe_books(market)

    def _db(self, name: str, *args) -> None:
        method = getattr(self.s.db, name, None)
        if not callable(method):
            return
        try:
            method(*args)
        except Exception as exc:
            self.logger.debug("%s failed: %s", name, exc)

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
        need = min_buy_shares(plan.price)
        want = max(plan.shares, need)
        try:
            size_s, units, _ = lot_amounts(plan.price, want, "BUY")
        except ValueError:
            return False
        shares = float(size_s)
        if shares + 1e-9 < need or shares * plan.price + 1e-9 < float(MIN_BUY_USDC):
            self.logger.info(
                "Skipping %s: $%.2f clip is under the $1 marketable minimum",
                market.id[:16], shares * plan.price,
            )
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
        self._opened_at.setdefault(market.id, time.time())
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
        self._notify_shadow(market, plan.side, shares, plan.price, plan.reason)
        return True

    def _notify_shadow(
        self, market: Any, side: str, shares: float, price: float, reason: str
    ) -> None:
        shadow = self.shadow
        if shadow is None:
            return
        try:
            shadow.on_live_fill(
                market.id,
                side,
                shares,
                price,
                reason,
                slug=market.slug or "",
                timeframe=getattr(market, "timeframe", "") or "15m",
                yes_token=market.yes_token_id,
                no_token=market.no_token_id,
            )
        except Exception as exc:
            self.logger.debug("Shadow fill notify failed: %s", exc)

    async def _sell(
        self, market: Any, plan: Plan, token: str, fair: Optional[float], book: Dict[str, Any]
    ) -> bool:
        stop = plan.reason == "stop"
        self.logger.info(
            "Accumulate %s %s %.2f @ $%.4f | fair %s | %s",
            "stop" if stop else "sell", plan.side, plan.shares, plan.price,
            f"${fair:.4f}" if fair is not None else "n/a", market.slug or market.id[:16],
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
        # A stop's limit sits under the bid; the fills come at the resting bid prices.
        price = sell_fill_price(book, sold, plan.price) if stop else plan.price
        gain = position.take_out(plan.side, sold, sold * price)
        self.s.db.save_position(position)
        self.s.db.save_trade(market.id, plan.side, -sold, price, -sold * price, order_id)
        self.logger.info("Sold %.2f %s, realized $%.4f", sold, plan.side, gain)
        self._ledger(market, plan.side, token, "SELL", plan.reason, price, sold, fair, mid_of(book))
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
        """Turn completed pairs into pUSD. At most one new submit per scan."""
        from src.merger import RelayerQuotaError

        merger = self.s.merger
        if merger is None or not merger.available():
            return
        now = time.time()
        submitted = False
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
                if submitted or not merger.available():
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
                pairs = _down_shares(min(pairs, held.get(market.yes_token_id, 0.0), held.get(market.no_token_id, 0.0)))
                if pairs + 1e-9 < MIN_SHARES:
                    continue
                await asyncio.to_thread(
                    merger.submit, market_id, market.condition_id,
                    market.version, market.neg_risk, pairs,
                )
                submitted = True
            except RelayerQuotaError as exc:
                merger.note_quota(exc.reset_at)
                return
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
