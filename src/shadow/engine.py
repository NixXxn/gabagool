"""
Counterfactual hedge shadow: mirrors live entry fills into four virtual policies.

Never calls place_order. Virtual resting orders only fill when the ask crosses
the resting bid (no lookahead maker fills).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from strategies.adaptive_hedge import (
    SHADOW_MODES,
    AdaptiveHedgeConfig,
    best_bid_ask,
    emergency_timeout,
    plan_emergency_best,
    plan_legacy_stop,
    plan_rest_or_take,
    quote_fresh,
    walk_asks,
    walk_bids,
)

from src.shadow.store import ShadowStore

logger = logging.getLogger("shadow")

MIN_SHARES = 5.0
ENTRY_REASONS = frozenset({"value", "lag", "late"})


def _other(side: str) -> str:
    return "NO" if side == "YES" else "YES"


def _mid(book: Dict[str, Any]) -> float:
    bid, _, ask, _ = best_bid_ask(book)
    if bid > 0 and ask > 0:
        return (bid + ask) / 2.0
    return bid or ask or 0.0


class ShadowEngine:
    def __init__(
        self,
        store: ShadowStore,
        book_feed: Any,
        strategies: Optional[Iterable[str]] = None,
        cfg: Optional[AdaptiveHedgeConfig] = None,
        place_order=None,
    ):
        self.store = store
        self.book_feed = book_feed
        self.cfg = cfg or AdaptiveHedgeConfig()
        modes = list(strategies) if strategies else list(SHADOW_MODES)
        self.strategies = [m for m in modes if m in SHADOW_MODES]
        # Injected only so tests can assert shadow never calls it.
        self.place_order = place_order
        self._pos: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._tokens: Dict[str, Tuple[str, str]] = {}  # market_id -> (yes, no)
        for row in store.load_open():
            key = (str(row["strategy"]), str(row["market_id"]))
            self._pos[key] = self._from_row(row)

    @staticmethod
    def _from_row(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "strategy": str(row["strategy"]),
            "market_id": str(row["market_id"]),
            "slug": str(row.get("slug") or ""),
            "timeframe": str(row.get("timeframe") or "15m"),
            "yes_shares": float(row.get("yes_shares") or 0),
            "yes_cost": float(row.get("yes_cost") or 0),
            "no_shares": float(row.get("no_shares") or 0),
            "no_cost": float(row.get("no_cost") or 0),
            "opened_at": float(row.get("opened_at") or 0),
            "exited": bool(row.get("exited")),
            "settled": bool(row.get("settled")),
            "winner": str(row.get("winner") or ""),
            "pnl": row.get("pnl"),
            "rest_side": str(row.get("rest_side") or ""),
            "rest_price": float(row.get("rest_price") or 0),
            "rest_shares": float(row.get("rest_shares") or 0),
            "rest_placed_at": float(row.get("rest_placed_at") or 0),
        }

    def register_tokens(self, market_id: str, yes_token: str, no_token: str) -> None:
        self._tokens[str(market_id)] = (str(yes_token), str(no_token))
        if self.book_feed is not None:
            self.book_feed.subscribe([yes_token, no_token])

    def on_live_fill(
        self,
        market_id: str,
        side: str,
        shares: float,
        price: float,
        reason: str,
        *,
        slug: str = "",
        timeframe: str = "15m",
        yes_token: str = "",
        no_token: str = "",
        ts: Optional[float] = None,
    ) -> None:
        """Mirror a live accumulate entry fill into every shadow strategy."""
        if reason not in ENTRY_REASONS or shares < 1e-9 or price <= 0:
            return
        if self.cfg.no_reentry_after_exit:
            # Still open/update strategies that have not emergency-exited.
            pass
        now = time.time() if ts is None else ts
        if yes_token or no_token:
            self.register_tokens(market_id, yes_token, no_token)
        for strategy in self.strategies:
            key = (strategy, str(market_id))
            pos = self._pos.get(key)
            if pos is None:
                pos = {
                    "strategy": strategy,
                    "market_id": str(market_id),
                    "slug": slug,
                    "timeframe": timeframe or "15m",
                    "yes_shares": 0.0,
                    "yes_cost": 0.0,
                    "no_shares": 0.0,
                    "no_cost": 0.0,
                    "opened_at": now,
                    "exited": False,
                    "settled": False,
                    "winner": "",
                    "pnl": None,
                    "rest_side": "",
                    "rest_price": 0.0,
                    "rest_shares": 0.0,
                    "rest_placed_at": 0.0,
                }
                self._pos[key] = pos
            if pos["exited"] or pos["settled"]:
                continue
            cost = shares * price
            if side == "YES":
                pos["yes_shares"] += shares
                pos["yes_cost"] += cost
            else:
                pos["no_shares"] += shares
                pos["no_cost"] += cost
            if not pos["opened_at"]:
                pos["opened_at"] = now
            self.store.add_fill(strategy, market_id, side, "BUY", price, shares, reason, ts=now)
            self._persist(pos)

    def tick(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        for key, pos in list(self._pos.items()):
            if pos["settled"] or pos["exited"]:
                continue
            self._advance(pos, now)

    def settle(self, market_id: str, winner: str, yes_px: float = 1.0, no_px: float = 0.0) -> None:
        """Apply the same Gamma outcome as live to every shadow inventory."""
        mid = str(market_id)
        yes_pay = float(yes_px)
        no_pay = float(no_px)
        if winner.upper() == "YES":
            yes_pay, no_pay = 1.0, 0.0
        elif winner.upper() == "NO":
            yes_pay, no_pay = 0.0, 1.0
        for strategy in self.strategies:
            key = (strategy, mid)
            pos = self._pos.get(key)
            if pos is None or pos["settled"]:
                continue
            pnl = (
                pos["yes_shares"] * yes_pay
                + pos["no_shares"] * no_pay
                - pos["yes_cost"]
                - pos["no_cost"]
            )
            pos["settled"] = True
            pos["winner"] = winner.upper()
            pos["pnl"] = pnl
            pos["rest_side"] = ""
            pos["rest_price"] = 0.0
            pos["rest_shares"] = 0.0
            self.store.record_settlement(strategy, mid, winner.upper(), pnl)
            self._persist(pos)

    def summary(self) -> Dict[str, Any]:
        pnls = self.store.strategy_pnls()
        fills = self.store.fill_counts()
        open_n = sum(1 for p in self._pos.values() if not p["settled"])
        return {
            "enabled": True,
            "strategies": list(self.strategies),
            "open_positions": open_n,
            "pnl_by_strategy": pnls,
            "fills_by_strategy": fills,
        }

    def _persist(self, pos: Dict[str, Any]) -> None:
        self.store.upsert_position(pos)

    def _books(self, market_id: str) -> Tuple[Optional[Dict], Optional[float], Optional[Dict], Optional[float]]:
        tokens = self._tokens.get(str(market_id))
        if not tokens or self.book_feed is None:
            return None, None, None, None
        yes_book, yes_ts = self.book_feed.book(tokens[0])
        no_book, no_ts = self.book_feed.book(tokens[1])
        return yes_book, yes_ts, no_book, no_ts

    def _unpaired(self, pos: Dict[str, Any]) -> Optional[Tuple[str, float, float]]:
        for heavy in ("YES", "NO"):
            excess = pos[f"{heavy.lower()}_shares"] - pos[f"{_other(heavy).lower()}_shares"]
            if excess + 1e-9 >= MIN_SHARES:
                avg = (
                    pos[f"{heavy.lower()}_cost"] / pos[f"{heavy.lower()}_shares"]
                    if pos[f"{heavy.lower()}_shares"] > 0
                    else 0.0
                )
                return heavy, excess, avg
        return None

    def _advance(self, pos: Dict[str, Any], now: float) -> None:
        yes_book, yes_ts, no_book, no_ts = self._books(pos["market_id"])
        if yes_book is None or no_book is None:
            return
        books = {"YES": yes_book, "NO": no_book}
        ts = {"YES": yes_ts, "NO": no_ts}
        # First try to fill any resting maker bid (ask crosses).
        self._try_rest_fill(pos, books, now)
        unpaired = self._unpaired(pos)
        if unpaired is None:
            self._clear_rest(pos)
            return
        heavy, shares, avg = unpaired
        light = _other(heavy)
        age = max(0.0, now - float(pos["opened_at"] or now))
        light_fresh = quote_fresh(ts[light], now, self.cfg.max_quote_age_ms)
        heavy_fresh = quote_fresh(ts[heavy], now, self.cfg.max_quote_age_ms)

        # Legacy mid-drop stop (control only).
        if pos["strategy"] == "legacy" and heavy_fresh:
            bid, bid_size, _, _ = best_bid_ask(books[heavy])
            mark = _mid(books[heavy])
            stop = plan_legacy_stop(heavy, shares, avg, mark, bid, bid_size, age)
            if stop is not None:
                self._exec_sell(pos, stop.side, stop.shares, books[heavy], stop.reason)
                return

        timeout = emergency_timeout(pos["strategy"], pos["timeframe"], self.cfg)
        if timeout is not None and age + 1e-9 >= timeout and heavy_fresh and light_fresh:
            plan = plan_emergency_best(heavy, shares, avg, books[heavy], books[light], self.cfg)
            if plan is not None:
                if plan.action == "sell":
                    self._exec_sell(pos, plan.side, plan.shares, books[heavy], plan.reason)
                else:
                    self._exec_buy(pos, plan.side, plan.shares, plan.price, books[light], plan.reason, plan.pair_cap)
                pos["exited"] = True
                self._clear_rest(pos)
                self._persist(pos)
                return

        if not light_fresh:
            # Stale: keep prior resting order; do not relax.
            return

        plan = plan_rest_or_take(
            heavy, shares, avg, age, pos["timeframe"], pos["strategy"], books[light], self.cfg,
        )
        if plan is None:
            return
        if plan.action == "take":
            self._exec_buy(pos, plan.side, plan.shares, plan.price, books[light], plan.reason, plan.pair_cap)
            self._clear_rest(pos)
            return
        # Rest: only raise (relax) the limit when fresh — already gated.
        prior = float(pos["rest_price"] or 0)
        if prior > 0 and plan.price + 1e-9 < prior and pos["rest_side"] == plan.side:
            # Tightening is always ok; raising is the "relax".
            pass
        pos["rest_side"] = plan.side
        pos["rest_price"] = plan.price
        pos["rest_shares"] = plan.shares
        if not pos["rest_placed_at"] or abs(prior - plan.price) > 1e-9:
            pos["rest_placed_at"] = now
        self._persist(pos)

    def _try_rest_fill(self, pos: Dict[str, Any], books: Dict[str, Dict], now: float) -> None:
        side = pos.get("rest_side") or ""
        price = float(pos.get("rest_price") or 0)
        shares = float(pos.get("rest_shares") or 0)
        if not side or price <= 0 or shares + 1e-9 < MIN_SHARES:
            return
        book = books.get(side) or {}
        _, _, ask, _ = best_bid_ask(book)
        if ask <= 0 or ask > price + 1e-9:
            return
        walked = walk_asks(book, shares, price, self.cfg.fee_rate)
        if walked is None:
            return
        avg_px, filled = walked
        self._apply_buy(pos, side, filled, avg_px)
        self.store.add_fill(
            pos["strategy"], pos["market_id"], side, "BUY", avg_px, filled, "shadow_rest_fill", price,
        )
        self._clear_rest(pos)
        self._persist(pos)

    def _exec_buy(
        self,
        pos: Dict[str, Any],
        side: str,
        shares: float,
        limit: float,
        book: Dict[str, Any],
        reason: str,
        pair_cap: float,
    ) -> None:
        walked = walk_asks(book, shares, limit + 1e-6, self.cfg.fee_rate)
        if walked is None:
            # Fall back to limit print if thin but ask exists.
            _, _, ask, ask_size = best_bid_ask(book)
            if ask <= 0 or ask > limit + 1e-9:
                return
            filled = min(shares, ask_size)
            if filled + 1e-9 < MIN_SHARES:
                return
            avg_px = ask
        else:
            avg_px, filled = walked
        self._apply_buy(pos, side, filled, avg_px)
        self.store.add_fill(
            pos["strategy"], pos["market_id"], side, "BUY", avg_px, filled, reason, pair_cap,
        )
        self._persist(pos)

    def _exec_sell(
        self, pos: Dict[str, Any], side: str, shares: float, book: Dict[str, Any], reason: str
    ) -> None:
        walked = walk_bids(book, shares, 0.01, self.cfg.fee_rate)
        if walked is None:
            return
        avg_px, filled = walked
        self._apply_sell(pos, side, filled, avg_px)
        self.store.add_fill(
            pos["strategy"], pos["market_id"], side, "SELL", avg_px, filled, reason, 0.0,
        )
        # After a full stop/emergency sell of the unpaired heavy, mark exited for no-reentry.
        if self._unpaired(pos) is None or reason.startswith("emergency") or reason == "legacy_stop":
            pos["exited"] = True
            self._clear_rest(pos)
        self._persist(pos)

    def _apply_buy(self, pos: Dict[str, Any], side: str, shares: float, price: float) -> None:
        cost = shares * price
        if side == "YES":
            pos["yes_shares"] += shares
            pos["yes_cost"] += cost
        else:
            pos["no_shares"] += shares
            pos["no_cost"] += cost

    def _apply_sell(self, pos: Dict[str, Any], side: str, shares: float, price: float) -> None:
        key_s = f"{side.lower()}_shares"
        key_c = f"{side.lower()}_cost"
        held = float(pos[key_s])
        if held <= 1e-9:
            return
        take = min(shares, held)
        avg = float(pos[key_c]) / held
        pos[key_s] = held - take
        # Remaining inventory cost, then credit sale proceeds so settle PnL
        # (shares*pay - cost) includes realized (proceeds - avg*take).
        pos[key_c] = float(pos[key_c]) - avg * take - take * price

    def _clear_rest(self, pos: Dict[str, Any]) -> None:
        pos["rest_side"] = ""
        pos["rest_price"] = 0.0
        pos["rest_shares"] = 0.0
        pos["rest_placed_at"] = 0.0
