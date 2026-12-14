"""
Fair value of an Up/Down window from the underlying price.

A window resolves Up when the 60-second Chainlink TWAP at the end is at or
above the 60-second TWAP at the start (the "price to beat"). With the spot
price, the start price, the seconds left, and realized volatility this
gives P(Up) under a driftless random walk in log price.
"""

import math
from typing import Iterable, Optional, Sequence, Tuple

# Per-second log volatility bounds. BTC at 2.5% a day is about 8.5e-5.
SIGMA_FLOOR = 5e-5
SIGMA_CAP = 1e-3
PROB_FLOOR = 0.001
PROB_CAP = 0.999


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def twap_up_probability(
    spot: float,
    start_price: float,
    sigma: float,
    seconds_left: float,
    lookback: float = 60.0,
    observed_avg: Optional[float] = None,
) -> float:
    """P(final TWAP >= start_price).

    `observed_avg` is the average price over the part of the closing TWAP
    window that has already passed. It only matters once fewer than
    `lookback` seconds are left.
    """
    if spot <= 0 or start_price <= 0:
        return 0.5
    sigma = min(max(sigma, SIGMA_FLOOR), SIGMA_CAP)
    lookback = max(lookback, 1.0)
    left = max(seconds_left, 0.0)
    if left >= lookback:
        expected = spot
        variance = sigma * sigma * (left - 2.0 * lookback / 3.0)
    else:
        seen = observed_avg if observed_avg and observed_avg > 0 else spot
        expected = (seen * (lookback - left) + spot * left) / lookback
        variance = sigma * sigma * left ** 3 / (3.0 * lookback * lookback)
    drift = math.log(expected / start_price)
    if variance <= 1e-18:
        return PROB_CAP if drift >= 0 else PROB_FLOOR
    prob = norm_cdf(drift / math.sqrt(variance))
    return min(max(prob, PROB_FLOOR), PROB_CAP)


def realized_sigma(
    samples: Sequence[Tuple[float, float]],
    horizon: float,
    now: float,
    step: float = 5.0,
) -> Optional[float]:
    """Per-second log volatility over the last `horizon` seconds.

    Samples are (unix seconds, price), oldest first. They are resampled on a
    `step` grid so a burst of identical polls does not dilute the estimate.
    """
    start = now - horizon
    grid = []
    next_t = None
    for ts, price in samples:
        if ts < start or price <= 0:
            continue
        if next_t is None or ts >= next_t:
            grid.append((ts, price))
            next_t = ts + step
    if len(grid) < 6:
        return None
    total = 0.0
    for (t0, p0), (t1, p1) in zip(grid, grid[1:]):
        total += math.log(p1 / p0) ** 2
    span = grid[-1][0] - grid[0][0]
    # A minute of ticks says nothing about the next fifteen.
    if span < horizon / 2:
        return None
    return math.sqrt(total / span)


def average_between(
    samples: Iterable[Tuple[float, float]], t_from: float, t_to: float
) -> Optional[float]:
    """Mean sampled price in [t_from, t_to]. None with fewer than 3 samples."""
    prices = [price for ts, price in samples if t_from <= ts <= t_to and price > 0]
    if len(prices) < 3:
        return None
    return sum(prices) / len(prices)
