import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from src.position_tracker import ArbitragePosition, PositionTracker
from strategies.accumulate import (
    AccumulateConfig, Holding, hedge_target, min_buy_shares, plan_buy, plan_sell,
)
from strategies.gabagool_strategy import GabagoolStrategy

CFG = AccumulateConfig()
DEEP = {"YES": 100.0, "NO": 100.0}


def test_value_buy_needs_the_edge():
    plan = plan_buy(0.60, {"YES": 0.55, "NO": 0.47}, DEEP, Holding(), 0.01, 600, 50, 5, CFG)
    assert plan is not None and plan.side == "YES" and plan.reason == "value"
    assert plan.shares == 5.0
    assert plan_buy(0.58, {"YES": 0.55, "NO": 0.47}, DEEP, Holding(), 0.01, 600, 50, 5, CFG) is None


def test_marketable_buys_meet_the_dollar_floor():
    assert min_buy_shares(0.50) == 5.0
    assert min_buy_shares(0.06) == 16.67
    assert min_buy_shares(0.03) == 33.34
    # Favorite YES cheap at $0.06: 5 shares is $0.30, so the clip grows to $1.
    plan = plan_buy(0.80, {"YES": 0.06, "NO": 0.90}, DEEP, Holding(), 0.01, 600, 50, 5, CFG)
    assert plan is not None and plan.side == "YES"
    assert plan.shares == 16.67 and plan.shares * plan.price >= 1.0 - 1e-9
    # Budget under $1 cannot place the order at all.
    assert plan_buy(0.80, {"YES": 0.06, "NO": 0.90}, DEEP, Holding(), 0.01, 600, 0.5, 5, CFG) is None


def test_big_edge_buys_a_bigger_clip_and_lag_is_labelled():
    plan = plan_buy(0.70, {"YES": 0.60, "NO": 0.42}, DEEP, Holding(), 0.01, 600, 50, 5, CFG, lag=True)
    assert plan.shares == 10.0 and plan.reason == "lag"


def test_the_falling_side_is_never_bought_for_value():
    # Model says Down is worth 0.20; its ask at 0.30 is no value at all.
    assert plan_buy(0.80, {"YES": 0.81, "NO": 0.30}, DEEP, Holding(), 0.01, 600, 50, 5, CFG) is None


def test_value_buys_only_open_on_the_favorite():
    # Big edge on the dog is ignored; the favorite is bought when cheap.
    assert plan_buy(0.70, {"YES": 0.71, "NO": 0.20}, DEEP, Holding(), 0.01, 600, 50, 5, CFG) is None
    plan = plan_buy(0.70, {"YES": 0.60, "NO": 0.20}, DEEP, Holding(), 0.01, 600, 50, 5, CFG)
    assert plan is not None and plan.side == "YES" and plan.reason == "value"
    plan = plan_buy(0.30, {"YES": 0.80, "NO": 0.20}, DEEP, Holding(), 0.01, 600, 50, 5, CFG)
    assert plan is not None and plan.side == "NO"


def test_imbalance_cap_stops_more_of_one_side():
    held = Holding(yes_shares=10, yes_cost=5.0)
    assert plan_buy(0.70, {"YES": 0.55, "NO": 0.60}, DEEP, held, 0.01, 600, 50, 5, CFG) is None


def test_pair_buy_tops_up_while_the_pair_stays_under_the_cap():
    held = Holding(yes_shares=10, yes_cost=4.5)
    plan = plan_buy(0.50, {"YES": 0.50, "NO": 0.48}, DEEP, held, 0.01, 600, 50, 5, CFG)
    assert plan.side == "NO" and plan.reason == "pair" and plan.shares == 10.0
    assert plan_buy(0.50, {"YES": 0.50, "NO": 0.52}, DEEP, held, 0.01, 600, 50, 5, CFG) is None


def test_no_value_buys_inside_the_last_minutes_but_late_favorite_works():
    assert plan_buy(0.60, {"YES": 0.55, "NO": 0.47}, DEEP, Holding(), 0.01, 100, 50, 5, CFG) is None
    plan = plan_buy(0.995, {"YES": 0.95, "NO": 0.04}, DEEP, Holding(), 0.01, 60, 50, 5, CFG)
    assert plan.reason == "late" and plan.side == "YES" and plan.shares == 5.26


def test_budget_and_depth_limit_the_clip():
    assert plan_buy(0.60, {"YES": 0.55, "NO": 0.47}, DEEP, Holding(), 0.01, 600, 2.0, 5, CFG) is None
    thin = {"YES": 3.0, "NO": 100.0}
    assert plan_buy(0.60, {"YES": 0.55, "NO": 0.47}, thin, Holding(), 0.01, 600, 50, 5, CFG) is None


def test_excess_is_sold_only_well_over_fair():
    held = Holding(yes_shares=10, yes_cost=5.0)
    plan = plan_sell(0.40, {"YES": 0.45, "NO": 0.5}, {"YES": 50, "NO": 50}, held)
    assert plan.action == "SELL" and plan.side == "YES" and plan.price == 0.41 and plan.shares == 10.0
    assert plan_sell(0.43, {"YES": 0.45, "NO": 0.5}, {"YES": 50, "NO": 50}, held) is None
    paired = Holding(yes_shares=10, yes_cost=5.0, no_shares=10, no_cost=4.5)
    assert plan_sell(0.40, {"YES": 0.45, "NO": 0.5}, {"YES": 50, "NO": 50}, paired) is None


def test_take_out_books_realized_profit():
    pos = ArbitragePosition(market_id="m", yes_shares=10, yes_avg_cost=0.45, yes_total_cost=4.5,
                            no_shares=10, no_avg_cost=0.48, no_total_cost=4.8)
    gain = pos.take_out("YES", 10, 0.0) + pos.take_out("NO", 10, 10.0)
    assert abs(gain - 0.7) < 1e-9
    assert pos.yes_shares == 0 and pos.no_shares == 0
    assert abs(pos.profit_at(1.0, 0.0) - 0.7) < 1e-9


class _Feed:
    def __init__(self, fair):
        self.fair = fair

    def fair_up(self, market, now=None):
        return self.fair

    def price(self, asset, now=None):
        return 100.0

    def move(self, asset, seconds, now=None):
        return 0.0


class _Bot:
    def __init__(self):
        self.config = SimpleNamespace(dry_run=True)
        self.orders = []
        self.books = {
            "yes": {"bids": [{"price": "0.53", "size": "100"}], "asks": [{"price": "0.55", "size": "100"}]},
            "no": {"bids": [{"price": "0.44", "size": "100"}], "asks": [{"price": "0.47", "size": "100"}]},
        }

    def get_order_book(self, token):
        return self.books[token]

    def available_collateral(self):
        return 100.0

    def place_order(self, token, price, size, side, order_type="GTC", *rest):
        self.orders.append((token, price, size, side, order_type))
        return {"orderID": f"dry_run_{len(self.orders)}"}


class _Db:
    def __init__(self):
        self.ledger = []
        self.trades = []

    def save_trade(self, *args):
        self.trades.append(args)

    def save_position(self, position):
        pass

    def ledger_add(self, *args):
        self.ledger.append(args)


def _strategy(fair):
    bot = _Bot()
    tracker = PositionTracker(max_concurrent=3)
    risk = SimpleNamespace(config=SimpleNamespace(max_concurrent_arbitrages=3, max_total_exposure=100.0))
    stats = SimpleNamespace(trades=[], record_trade=lambda **kw: None)
    strategy = GabagoolStrategy(
        bot, {"entry_mode": "accumulate"}, tracker, risk, stats, _Db(), spot_feed=_Feed(fair),
    )
    return strategy, bot, tracker


def _market():
    now = datetime.now(timezone.utc).timestamp()
    return SimpleNamespace(
        id="0xm", slug="eth-updown-15m-1", yes_token_id="yes", no_token_id="no",
        end_date=datetime.fromtimestamp(now + 600, timezone.utc), asset="ETH", timeframe="15m",
        condition_id="", version="v2", neg_risk=False,
    )


def test_accumulator_buys_value_and_books_it():
    strategy, bot, tracker = _strategy(0.62)
    assert asyncio.run(strategy.accumulator.step(_market(), True)) is True
    assert bot.orders[0] == ("yes", 0.55, 5.0, "BUY", "FOK")
    # The other side rests right away at the price that keeps the pair under $0.96.
    assert bot.orders[1] == ("no", 0.40, 5.0, "BUY", "GTC")
    pos = tracker.get_position("0xm")
    assert pos.yes_shares == 5.0 and pos.no_shares == 0
    assert strategy.db.ledger[0][5] == "BUY" and strategy.db.ledger[0][6] == "value"
    assert strategy.accumulator.hedges["0xm"]["side"] == "NO"


def test_hedge_limit_fills_and_pairs_the_window():
    strategy, bot, tracker = _strategy(0.62)
    asyncio.run(strategy.accumulator.step(_market(), True))
    bot.books["no"]["asks"] = [{"price": "0.40", "size": "100"}]
    strategy.accumulator.cfg.value_edge = 0.50
    asyncio.run(strategy.accumulator.step(_market(), True))
    pos = tracker.get_position("0xm")
    assert pos.no_shares == 5.0 and abs(pos.no_total_cost - 2.0) < 1e-9
    assert "0xm" not in strategy.accumulator.hedges
    assert pos.yes_total_cost + pos.no_total_cost <= 0.96 * 5 + 1e-9


def test_hedge_is_pulled_when_the_held_side_runs():
    strategy, bot, tracker = _strategy(0.62)
    asyncio.run(strategy.accumulator.step(_market(), True))
    assert "0xm" in strategy.accumulator.hedges
    strategy.spot_feed.fair = 0.90
    asyncio.run(strategy.accumulator.step(_market(), True))
    assert "0xm" not in strategy.accumulator.hedges
    assert "0xm" in strategy.accumulator._hedge_done


def test_value_buy_on_a_strong_favorite_still_rests_the_hedge():
    # Fair already above the cancel threshold must not skip the first place.
    strategy, bot, tracker = _strategy(0.90)
    bot.books = {
        "yes": {"bids": [{"price": "0.84", "size": "100"}], "asks": [{"price": "0.85", "size": "100"}]},
        "no": {"bids": [{"price": "0.14", "size": "100"}], "asks": [{"price": "0.16", "size": "100"}]},
    }
    assert asyncio.run(strategy.accumulator.step(_market(), True)) is True
    assert bot.orders[0][:4] == ("yes", 0.85, 5.0, "BUY")
    assert bot.orders[1][0] == "no" and bot.orders[1][3:] == ("BUY", "GTC")
    assert strategy.accumulator.hedges["0xm"]["side"] == "NO"
    assert "0xm" not in strategy.accumulator._hedge_done


def test_hedge_target_prices_the_pair_at_the_cap():
    assert hedge_target(Holding(yes_shares=10, yes_cost=4.2), 0.96) == ("NO", 0.54, 10.0)
    assert hedge_target(Holding(yes_shares=10, yes_cost=4.2, no_shares=6, no_cost=3.0), 0.96) is None
    assert hedge_target(Holding(no_shares=5, no_cost=4.9), 0.96) is None
    # Sub-penny books: do not round the hedge back to a full cent.
    assert hedge_target(Holding(yes_shares=10, yes_cost=4.37), 0.96, tick=0.001) == ("NO", 0.523, 10.0)


def test_accumulator_waits_without_fair_value():
    strategy, bot, _ = _strategy(None)
    assert asyncio.run(strategy.accumulator.step(_market(), True)) is False
    assert bot.orders == []
