"""
Spot prices for the crypto Up/Down books.

A background thread polls Binance once a second for every asset in one
request and falls back to Hyperliquid mids when Binance does not answer
(for example from a blocked region). About two hours of samples per asset
are kept, enough to see the start of a 1h window and to estimate
volatility.
"""

import json
import logging
import math
import threading
import time
from collections import deque
from typing import Deque, Dict, Iterable, List, Optional, Tuple

import requests

from .fair_value import average_between, realized_sigma, twap_up_probability

BINANCE_URL = "https://api.binance.com/api/v3/ticker/price"
BINANCE_KLINES_URL = "https://api.binance.com/api/v3/klines"
HYPERLIQUID_URL = "https://api.hyperliquid.xyz/info"
HISTORY_SECONDS = 7200
STALE_SECONDS = 10.0
# Crypto moves have fatter tails than the normal curve; the book prices that in.
SIGMA_CUSHION = 1.25
# Feed opening average vs Chainlink price to beat. More than this is a wrong window or a broken feed.
MAX_BASIS = 0.003


class SpotFeed:
    def __init__(
        self,
        assets: Iterable[str],
        interval: float = 1.0,
        session: Optional[requests.Session] = None,
    ):
        self.assets = [asset.upper() for asset in assets]
        self.interval = interval
        self.session = session or requests.Session()
        self.logger = logging.getLogger("spot_feed")
        self._history: Dict[str, Deque[Tuple[float, float]]] = {
            asset: deque(maxlen=int(HISTORY_SECONDS / max(interval, 0.2)) + 10)
            for asset in self.assets
        }
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.source = ""
        self._failures = 0
        self._openings: Dict[Tuple[str, int], float] = {}

    def seed(self, minutes: int = 120) -> None:
        """Load the last two hours of 1-minute closes, so volatility is known right after a restart."""
        loaded = 0
        for asset in self.assets:
            try:
                response = self.session.get(
                    BINANCE_KLINES_URL,
                    params={"symbol": f"{asset}USDT", "interval": "1m", "limit": minutes},
                    timeout=5,
                )
            except requests.RequestException:
                continue
            if response.status_code != 200:
                continue
            rows = []
            for kline in response.json():
                close_ts = float(kline[6]) / 1000.0
                if close_ts > time.time():
                    continue
                rows.append((close_ts, float(kline[4])))
            with self._lock:
                history = self._history.setdefault(asset, deque(maxlen=8000))
                existing = list(history)
                history.clear()
                history.extend(rows + [row for row in existing if not rows or row[0] > rows[-1][0]])
            loaded += 1
        self.logger.info("Spot feed seeded %d/%d assets from 1m candles", loaded, len(self.assets))

    def start(self) -> None:
        if self._thread is not None:
            return
        try:
            self.seed()
        except Exception as exc:
            self.logger.warning("Spot feed seed failed: %s", exc)
        self._thread = threading.Thread(target=self._run, name="spot-feed", daemon=True)
        self._thread.start()
        self.logger.info("Spot feed started for %s", ",".join(self.assets))

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.time()
            try:
                self.poll()
            except Exception as exc:
                self._failures += 1
                if self._failures in (1, 10) or self._failures % 300 == 0:
                    self.logger.warning("Spot feed poll failed (%d): %s", self._failures, exc)
            self._stop.wait(max(0.0, self.interval - (time.time() - started)))

    def poll(self) -> None:
        prices = self._binance()
        source = "binance"
        if not prices:
            prices = self._hyperliquid()
            source = "hyperliquid"
        if not prices:
            raise RuntimeError("no spot source answered")
        if source != self.source:
            self.logger.info("Spot feed source: %s", source)
            self.source = source
        self._failures = 0
        now = time.time()
        for asset, price in prices.items():
            self.record(asset, now, price)

    def _binance(self) -> Dict[str, float]:
        symbols = json.dumps([f"{asset}USDT" for asset in self.assets], separators=(",", ":"))
        try:
            response = self.session.get(BINANCE_URL, params={"symbols": symbols}, timeout=3)
        except requests.RequestException:
            return {}
        if response.status_code != 200:
            # An unknown symbol fails the whole batch; ask one by one.
            return self._binance_each() if response.status_code == 400 else {}
        out = {}
        for row in response.json():
            symbol = str(row.get("symbol") or "")
            if symbol.endswith("USDT"):
                out[symbol[:-4]] = float(row.get("price") or 0)
        return {k: v for k, v in out.items() if v > 0}

    def _binance_each(self) -> Dict[str, float]:
        out = {}
        for asset in self.assets:
            try:
                response = self.session.get(
                    BINANCE_URL, params={"symbol": f"{asset}USDT"}, timeout=3
                )
            except requests.RequestException:
                continue
            if response.status_code == 200:
                price = float(response.json().get("price") or 0)
                if price > 0:
                    out[asset] = price
        return out

    def _hyperliquid(self) -> Dict[str, float]:
        try:
            response = self.session.post(
                HYPERLIQUID_URL, json={"type": "allMids"}, timeout=3
            )
        except requests.RequestException:
            return {}
        if response.status_code != 200:
            return {}
        mids = response.json()
        out = {}
        for asset in self.assets:
            value = mids.get(asset)
            if value:
                out[asset] = float(value)
        return out

    def record(self, asset: str, ts: float, price: float) -> None:
        asset = asset.upper()
        with self._lock:
            history = self._history.setdefault(asset, deque(maxlen=8000))
            history.append((ts, price))

    def samples(self, asset: str) -> List[Tuple[float, float]]:
        with self._lock:
            return list(self._history.get(asset.upper(), ()))

    def price(self, asset: str, now: Optional[float] = None) -> Optional[float]:
        """Latest price, or None when the last sample is older than STALE_SECONDS."""
        now = time.time() if now is None else now
        with self._lock:
            history = self._history.get(asset.upper())
            if not history:
                return None
            ts, price = history[-1]
        if now - ts > STALE_SECONDS:
            return None
        return price

    def sigma(self, asset: str, now: Optional[float] = None) -> Optional[float]:
        """Blend of 15-minute and 60-minute realized volatility, per second."""
        now = time.time() if now is None else now
        samples = self.samples(asset)
        short = realized_sigma(samples, 900, now)
        long = realized_sigma(samples, 3600, now)
        if short is None and long is None:
            return None
        if short is None:
            blended = long
        elif long is None:
            blended = short
        else:
            blended = ((short * short + long * long) / 2.0) ** 0.5
        return blended * SIGMA_CUSHION

    def average(self, asset: str, t_from: float, t_to: float) -> Optional[float]:
        return average_between(self.samples(asset), t_from, t_to)

    def opening_average(self, asset: str, start_ts: float, lookback: float) -> Optional[float]:
        """This feed's own average over the opening TWAP window.

        Binance quotes USDT, which trades 4-7 bp over the Chainlink USD
        price to beat. Comparing Binance spot with the price to beat read
        every window as already up. Both ends have to come from the same
        feed. Live samples first, then Binance 1s candles.
        """
        live = self.average(asset, start_ts - lookback, start_ts)
        if live is not None:
            return live
        key = (asset, int(start_ts))
        if key in self._openings:
            return self._openings[key]
        if self.source == "hyperliquid":
            return None
        value = None
        try:
            response = self.session.get(
                BINANCE_KLINES_URL,
                params={
                    "symbol": f"{asset}USDT",
                    "interval": "1s",
                    "startTime": int((start_ts - lookback) * 1000),
                    "endTime": int(start_ts * 1000),
                    "limit": int(lookback) + 1,
                },
                timeout=5,
            )
            if response.status_code == 200:
                closes = [float(row[4]) for row in response.json()]
                if len(closes) >= max(3, int(lookback * 0.5)):
                    value = sum(closes) / len(closes)
        except (requests.RequestException, ValueError, TypeError, IndexError):
            return None
        if value is not None:
            if len(self._openings) > 500:
                self._openings.clear()
            self._openings[key] = value
        return value

    def fair_up(self, market, now: Optional[float] = None) -> Optional[float]:
        """P(Up) for a Gamma market, or None without a fresh price and a start price.

        Spot and start come from the same feed (see opening_average). The
        price to beat is only a sanity check on that start.
        """
        now = time.time() if now is None else now
        asset = (getattr(market, "asset", "") or "").upper()
        end = getattr(market, "end_date", None)
        if not asset or end is None:
            return None
        spot = self.price(asset, now)
        sigma = self.sigma(asset, now)
        if spot is None or sigma is None:
            return None
        lookback = float(getattr(market, "twap_lookback", 60) or 60)
        end_ts = end.timestamp()
        left = end_ts - now
        start = getattr(market, "start_date", None)
        if start is None or start.timestamp() > now:
            return None
        start_price = self.opening_average(asset, start.timestamp(), lookback)
        if start_price is None or start_price <= 0:
            return None
        beat = float(getattr(market, "price_to_beat", 0) or 0)
        if beat > 0 and abs(math.log(start_price / beat)) > MAX_BASIS:
            return None
        observed = None
        if left < lookback:
            observed = self.average(asset, end_ts - lookback, now)
        return twap_up_probability(spot, start_price, sigma, left, lookback, observed)

    def move(self, asset: str, seconds: float, now: Optional[float] = None) -> Optional[float]:
        """Log return over the last `seconds`."""
        now = time.time() if now is None else now
        samples = self.samples(asset)
        if not samples:
            return None
        latest = samples[-1][1]
        past = None
        for ts, price in samples:
            if ts >= now - seconds:
                past = price
                break
        if not past or past <= 0:
            return None
        return math.log(latest / past)
