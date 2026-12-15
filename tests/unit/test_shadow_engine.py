"""Shadow engine: four policies, stale gate, never place_order."""

import time
from pathlib import Path

from strategies.adaptive_hedge import AdaptiveHedgeConfig
from src.shadow.engine import ShadowEngine
from src.shadow.store import ShadowStore
from src.shadow.report import shadow_status_lines


class FakeFeed:
    def __init__(self):
        self._books = {}
        self._recv = {}
        self.subscribed = []

    def subscribe(self, tokens):
        self.subscribed.extend(tokens)

    def book(self, token_id):
        return self._books.get(str(token_id)), self._recv.get(str(token_id))

    def set(self, token_id, book, age_ms=0.0):
        self._books[str(token_id)] = book
        self._recv[str(token_id)] = time.time() - age_ms / 1000.0


def _book(asks=None, bids=None):
    return {
        "asks": [{"price": str(p), "size": str(s)} for p, s in (asks or [])],
        "bids": [{"price": str(p), "size": str(s)} for p, s in (bids or [])],
    }


def _engine(tmp_path, strategies=None):
    store = ShadowStore(str(Path(tmp_path) / "shadow.db"))
    feed = FakeFeed()
    placed = []

    def place_order(*args, **kwargs):
        placed.append((args, kwargs))
        raise AssertionError("shadow must never place live orders")

    eng = ShadowEngine(
        store,
        feed,
        strategies=strategies or ["legacy", "adaptive_best_90s", "adaptive_best_120s", "duration_adaptive_no_stop"],
        cfg=AdaptiveHedgeConfig(max_quote_age_ms=500),
        place_order=place_order,
    )
    return eng, feed, placed


def test_live_fill_fans_out_to_four(tmp_path):
    eng, feed, placed = _engine(tmp_path)
    eng.on_live_fill(
        "m1", "YES", 10, 0.55, "value",
        timeframe="15m", yes_token="y1", no_token="n1",
    )
    assert placed == []
    assert len(eng._pos) == 4
    for strategy in eng.strategies:
        pos = eng._pos[(strategy, "m1")]
        assert pos["yes_shares"] == 10
        assert abs(pos["yes_cost"] - 5.5) < 1e-9


def test_skips_hedge_and_pair_reasons(tmp_path):
    eng, feed, _ = _engine(tmp_path)
    eng.on_live_fill("m1", "NO", 10, 0.40, "hedge", yes_token="y", no_token="n")
    eng.on_live_fill("m1", "NO", 10, 0.40, "pair", yes_token="y", no_token="n")
    assert eng._pos == {}


def test_adaptive_take_on_fresh_book(tmp_path):
    eng, feed, _ = _engine(tmp_path, strategies=["adaptive_best_90s"])
    eng.on_live_fill(
        "m1", "YES", 10, 0.55, "value",
        timeframe="15m", yes_token="y1", no_token="n1", ts=time.time() - 5,
    )
    feed.set("y1", _book(bids=[(0.54, 20)], asks=[(0.56, 20)]), age_ms=50)
    feed.set("n1", _book(asks=[(0.39, 20)], bids=[(0.38, 10)]), age_ms=50)
    eng.tick()
    pos = eng._pos[("adaptive_best_90s", "m1")]
    assert pos["no_shares"] >= 5
    assert abs(pos["yes_shares"] - pos["no_shares"]) < 1e-6 or pos["no_shares"] >= 9


def test_stale_quote_skips_relax(tmp_path):
    eng, feed, _ = _engine(tmp_path, strategies=["adaptive_best_90s"])
    now = time.time()
    eng.on_live_fill(
        "m1", "YES", 10, 0.55, "value",
        timeframe="15m", yes_token="y1", no_token="n1", ts=now - 20,
    )
    # Cheap ask far above current cap at age 0 would not take; at age 20 cap is 0.97
    # so limit ~0.42. Put ask at 0.41 — would take if fresh.
    feed.set("y1", _book(bids=[(0.54, 20)], asks=[(0.56, 20)]), age_ms=50)
    feed.set("n1", _book(asks=[(0.41, 20)], bids=[(0.40, 10)]), age_ms=800)
    eng.tick(now=now)
    pos = eng._pos[("adaptive_best_90s", "m1")]
    assert pos["no_shares"] == 0
    assert pos["rest_shares"] == 0 or pos["rest_price"] == 0


def test_emergency_best_at_90s(tmp_path):
    eng, feed, _ = _engine(tmp_path, strategies=["adaptive_best_90s"])
    now = time.time()
    eng.on_live_fill(
        "m1", "YES", 10, 0.60, "value",
        timeframe="15m", yes_token="y1", no_token="n1", ts=now - 95,
    )
    # Asks too expensive to pair under ladder; emergency sells or hedges.
    feed.set("y1", _book(bids=[(0.40, 20)], asks=[(0.41, 20)]), age_ms=50)
    feed.set("n1", _book(asks=[(0.55, 20)], bids=[(0.54, 10)]), age_ms=50)
    eng.tick(now=now)
    pos = eng._pos[("adaptive_best_90s", "m1")]
    assert pos["exited"] is True


def test_no_reentry_after_exit(tmp_path):
    eng, feed, _ = _engine(tmp_path, strategies=["adaptive_best_90s"])
    now = time.time()
    eng.on_live_fill(
        "m1", "YES", 10, 0.60, "value",
        timeframe="15m", yes_token="y1", no_token="n1", ts=now - 95,
    )
    feed.set("y1", _book(bids=[(0.40, 20)], asks=[(0.41, 20)]), age_ms=50)
    feed.set("n1", _book(asks=[(0.55, 20)], bids=[(0.54, 10)]), age_ms=50)
    eng.tick(now=now)
    before = eng._pos[("adaptive_best_90s", "m1")]["yes_shares"]
    eng.on_live_fill(
        "m1", "YES", 5, 0.50, "value",
        timeframe="15m", yes_token="y1", no_token="n1", ts=now,
    )
    assert eng._pos[("adaptive_best_90s", "m1")]["yes_shares"] == before


def test_settle_uses_gamma_winner(tmp_path):
    eng, feed, _ = _engine(tmp_path, strategies=["legacy"])
    eng.on_live_fill(
        "m1", "YES", 10, 0.40, "value",
        timeframe="15m", yes_token="y1", no_token="n1",
    )
    # Pair virtually
    feed.set("y1", _book(bids=[(0.40, 20)], asks=[(0.41, 20)]), age_ms=50)
    feed.set("n1", _book(asks=[(0.50, 20)], bids=[(0.49, 10)]), age_ms=50)
    eng.tick()
    eng.settle("m1", "YES", 1.0, 0.0)
    pos = eng._pos[("legacy", "m1")]
    assert pos["settled"] is True
    assert pos["pnl"] is not None


def test_status_lines():
    lines = shadow_status_lines({
        "enabled": True,
        "open_positions": 2,
        "strategies": ["legacy", "adaptive_best_90s"],
        "pnl_by_strategy": {"legacy": 1.5, "adaptive_best_90s": -0.25},
    })
    assert any("Shadow:" in line for line in lines)
    assert any("Shadow PnL:" in line for line in lines)
