"""Unit tests for adaptive hedge ladder and plans."""

from strategies.adaptive_hedge import (
    AdaptiveHedgeConfig,
    cap,
    emergency_timeout,
    pair_cap,
    plan_emergency_best,
    plan_rest_or_take,
    quote_fresh,
)


CFG = AdaptiveHedgeConfig()


def _book(asks=None, bids=None):
    return {
        "asks": [{"price": str(p), "size": str(s)} for p, s in (asks or [])],
        "bids": [{"price": str(p), "size": str(s)} for p, s in (bids or [])],
    }


def test_cap_ladder_stages():
    assert pair_cap(0, "15m", "adaptive_only", CFG) == 0.95
    assert pair_cap(15, "15m", "adaptive_only", CFG) == 0.97
    assert pair_cap(30, "15m", "adaptive_only", CFG) == 0.99
    assert pair_cap(60, "15m", "adaptive_only", CFG) == 1.00
    assert pair_cap(90, "15m", "adaptive_only", CFG) == 1.03
    assert pair_cap(120, "15m", "adaptive_only", CFG) == 1.05
    assert cap(120, "15m", "adaptive_only", CFG) == 1.05


def test_legacy_cap_fixed():
    assert pair_cap(999, "15m", "legacy", CFG) == 0.96


def test_emergency_timeouts():
    assert emergency_timeout("adaptive_only", "15m", CFG) is None
    assert emergency_timeout("adaptive_best_90s", "15m", CFG) == 90.0
    assert emergency_timeout("adaptive_best_120s", "15m", CFG) == 120.0
    assert emergency_timeout("duration_adaptive_no_stop", "5m", CFG) == 60.0
    assert emergency_timeout("duration_adaptive_no_stop", "15m", CFG) == 120.0
    assert emergency_timeout("duration_adaptive_no_stop", "1h", CFG) == 180.0
    assert emergency_timeout("duration_adaptive", "5m", CFG) == 60.0
    assert emergency_timeout("duration_adaptive", "15m", CFG) == 120.0
    assert emergency_timeout("duration_adaptive", "1h", CFG) == 180.0


def test_duration_ladder_soft_and_breakeven():
    # 15m: soft 20s → 0.97, breakeven 60s → 1.00, then up to max 1.05
    assert pair_cap(0, "15m", "duration_adaptive", CFG) == 0.95
    assert pair_cap(20, "15m", "duration_adaptive", CFG) == 0.97
    assert pair_cap(60, "15m", "duration_adaptive", CFG) == 1.00
    assert pair_cap(90, "15m", "duration_adaptive", CFG) == 1.05
    # 5m: soft 10 / BE 30
    assert pair_cap(10, "5m", "duration_adaptive", CFG) == 0.97
    assert pair_cap(30, "5m", "duration_adaptive", CFG) == 1.00
    # 1h: soft 30 / BE 90
    assert pair_cap(30, "1h", "duration_adaptive", CFG) == 0.97
    assert pair_cap(90, "1h", "duration_adaptive", CFG) == 1.00


def test_quote_fresh_gate():
    now = 1000.0
    assert quote_fresh(now - 0.4, now, 500) is True
    assert quote_fresh(now - 0.6, now, 500) is False
    assert quote_fresh(None, now, 500) is False


def test_plan_rest_or_take_take_when_ask_clears():
    book = _book(asks=[(0.40, 20)], bids=[(0.39, 10)])
    plan = plan_rest_or_take("YES", 10, 0.55, 0, "15m", "adaptive_only", book, CFG)
    assert plan is not None
    assert plan.action == "take"
    assert plan.side == "NO"
    assert plan.price <= 0.40


def test_plan_emergency_best_prefers_better_side():
    heavy = _book(bids=[(0.50, 20)], asks=[(0.51, 20)])
    light = _book(asks=[(0.30, 20)], bids=[(0.29, 10)])
    plan = plan_emergency_best("YES", 10, 0.60, heavy, light, CFG)
    assert plan is not None
    assert plan.action in {"hedge", "sell"}
