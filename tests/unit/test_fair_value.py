import math
from datetime import datetime, timezone
from types import SimpleNamespace

from src.fair_value import average_between, realized_sigma, twap_up_probability
from src.spot_feed import SpotFeed


def test_at_the_start_price_it_is_a_coin_flip():
    assert abs(twap_up_probability(100.0, 100.0, 1e-4, 600) - 0.5) < 1e-9


def test_above_the_start_with_little_time_is_near_certain():
    early = twap_up_probability(100.2, 100.0, 1e-4, 600)
    late = twap_up_probability(100.2, 100.0, 1e-4, 90)
    assert 0.5 < early < late < 0.999


def test_inside_the_closing_twap_the_observed_average_counts():
    # 20s left, the last 40s averaged above the start; spot dipped just under.
    prob = twap_up_probability(99.99, 100.0, 1e-4, 20, observed_avg=100.05)
    assert prob > 0.9
    assert twap_up_probability(99.99, 100.0, 1e-4, 20, observed_avg=99.9) < 0.1


def test_no_time_left_is_decided():
    assert twap_up_probability(101.0, 100.0, 1e-4, 0, observed_avg=101.0) == 0.999
    assert twap_up_probability(99.0, 100.0, 1e-4, 0, observed_avg=99.0) == 0.001


def test_realized_sigma_recovers_a_known_walk():
    samples = []
    price = 100.0
    for i in range(400):
        price *= math.exp(1e-4 * math.sqrt(5) * (1 if i % 2 else -1))
        samples.append((i * 5.0, price))
    sigma = realized_sigma(samples, 3600, 2000.0)
    assert abs(sigma - 1e-4) < 1e-6


def test_average_needs_three_samples():
    assert average_between([(0, 1.0), (1, 2.0)], 0, 1) is None
    assert average_between([(0, 1.0), (1, 2.0), (2, 3.0)], 0, 2) == 2.0


def test_feed_fair_value_uses_its_own_opening_average():
    feed = SpotFeed(["BTC"])
    start = 1_000_000.0
    for i in range(-3600, 300, 5):
        wiggle = 1.0 + 0.0002 * (1 if (i // 5) % 2 else -1)
        price = 50_000.0 * wiggle if i < 0 else 50_100.0 * wiggle
        feed.record("BTC", start + i, price)
    market = SimpleNamespace(
        asset="BTC",
        start_date=datetime.fromtimestamp(start, timezone.utc),
        end_date=datetime.fromtimestamp(start + 900, timezone.utc),
        twap_lookback=60,
        price_to_beat=49_990.0,
    )
    fair = feed.fair_up(market, now=start + 296)
    assert fair is not None and fair > 0.6
    assert feed.fair_up(SimpleNamespace(asset="ETH", end_date=market.end_date), now=start + 296) is None
    market.price_to_beat = 99_999.0
    assert feed.fair_up(market, now=start + 296) is None


class _Klines:
    def __init__(self, closes):
        self.closes = closes
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        rows = [[0, 0, 0, 0, str(c), 0, 0] for c in self.closes]
        return SimpleNamespace(status_code=200, json=lambda: rows)


def test_usdt_premium_over_the_price_to_beat_is_not_an_up_move():
    # Binance sits 5 bp over Chainlink. Spot equal to the Binance open is a coin flip.
    session = _Klines([50_025.0] * 61)
    feed = SpotFeed(["BTC"], session=session)
    start = 2_000_000.0
    for i in range(-3600, 120, 5):
        wiggle = 1.0 + 0.0002 * (1 if (i // 5) % 2 else -1)
        feed.record("BTC", start + i if i >= 0 else start + i - 120, 50_025.0 * wiggle)
    feed.record("BTC", start + 120, 50_025.0)
    market = SimpleNamespace(
        asset="BTC",
        start_date=datetime.fromtimestamp(start, timezone.utc),
        end_date=datetime.fromtimestamp(start + 3600, timezone.utc),
        twap_lookback=60,
        price_to_beat=50_000.0,
    )
    fair = feed.fair_up(market, now=start + 121)
    assert abs(fair - 0.5) < 0.01
    feed.fair_up(market, now=start + 122)
    assert session.calls == 1
