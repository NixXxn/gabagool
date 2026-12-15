#!/usr/bin/env python3
"""
Gabagool Bot - Gamma API Client (Market Discovery)

Purpose:
    Client for Polymarket's Gamma API.
    Used for market discovery, metadata, and resolution status.

Author: AI-Generated
Created: 2026-01-26
Modified: 2026-01-26

Source:
    Based on: samples/discountry-base/src/gamma_client.py
    Key patterns:
        - Slug-based 15-minute market discovery
        - Token ID and price parsing

Dependencies:
    - requests (via ThreadLocalSessionMixin)
    - logging

Usage:
    from src.gamma_client import GammaClient

    client = GammaClient()
    market = client.get_current_15m_market("BTC")
    if market:
        info = client.get_market_info("BTC")
        print(f"Token IDs: {info['token_ids']}")
        print(f"Prices: {info['prices']}")

Notes:
    - Gamma API provides market metadata (not trading)
    - 15-minute markets use slug pattern: {coin}-updown-15m-{timestamp}
    - Synchronous client (use asyncio.to_thread for async contexts)
"""

import json
import logging
from typing import List, Dict, Any, Optional
from dataclasses import dataclass
from datetime import datetime, timezone

from .http import ThreadLocalSessionMixin


@dataclass
class Market:
    """
    Represents a Polymarket market.

    Attributes:
        id: Market ID (same as slug for 15-min markets)
        slug: Market slug identifier
        question: Market question/title
        description: Market description
        yes_token_id: YES/Up token ID
        no_token_id: NO/Down token ID
        end_date: When market resolves
        active: Whether market is currently tradeable
        closed: Whether market is closed
        resolved: Whether market has resolved
        volume: Total trading volume
    """
    id: str
    slug: str
    question: str
    description: str
    yes_token_id: str
    no_token_id: str
    end_date: Optional[datetime]
    active: bool
    closed: bool
    resolved: bool
    volume: float = 0.0
    category: str = ""
    condition_id: str = ""
    start_date: Optional[datetime] = None
    price_to_beat: float = 0.0
    twap_lookback: int = 60
    asset: str = ""
    timeframe: str = ""
    version: str = ""
    neg_risk: bool = False
    # CLOB price grid. BTC/SOL 15m and many 1h books are $0.001; 5m is still $0.01.
    price_tick: float = 0.01
    order_min_size: float = 5.0


def _price_tick(data: Dict[str, Any]) -> float:
    """CLOB price increment for this book. Defaults to one cent."""
    try:
        tick = float(data.get("orderPriceMinTickSize") or 0.01)
    except (TypeError, ValueError):
        return 0.01
    if tick <= 0 or tick > 0.1:
        return 0.01
    return tick


class GammaClient(ThreadLocalSessionMixin):
    """
    Client for Polymarket Gamma API.

    Provides market discovery via slug-based lookups.
    Reference: samples/discountry-base/src/gamma_client.py
    """

    DEFAULT_HOST = "https://gamma-api.polymarket.com"

    # Live Polymarket crypto up/down books, checked 2026-12-12.
    CRYPTO = ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "HYPE")
    WINDOWS = {"5m": 300, "15m": 900, "1h": 3600}
    # 15m prefixes kept for the older single-window helpers.
    COIN_SLUGS = {coin: f"{coin.lower()}-updown-15m" for coin in CRYPTO}
    COIN_SLUGS["MSTR"] = "mstr-updown-15m"

    def __init__(self, host: str = None, timeout: int = 10):
        """
        Initialize Gamma API client.

        Args:
            host: API host URL (defaults to production)
            timeout: Request timeout in seconds
        """
        super().__init__()
        self.extra_headers: Dict[str, str] = {}
        if host is None:
            from .nex import enabled, settings
            if enabled():
                cfg = settings()
                host = cfg.gamma_url
                self.extra_headers = cfg.gamma_headers()
        self.host = (host or self.DEFAULT_HOST).rstrip("/")
        self.timeout = timeout
        self.logger = logging.getLogger("gamma_client")

    def get_market_by_slug(self, slug: str) -> Optional[Dict[str, Any]]:
        """
        Get market data by slug.

        Args:
            slug: Market slug (e.g., "btc-updown-15m-1766671200")

        Returns:
            Market data dictionary or None if not found
        """
        url = f"{self.host}/markets/slug/{slug}"

        try:
            response = self.session.get(url, headers=self.extra_headers, timeout=self.timeout)
            if response.status_code == 200:
                return response.json()
            self.logger.debug("Market %s not found (status %d)", slug, response.status_code)
            return None
        except Exception as e:
            self.logger.error("Error fetching market %s: %s", slug, e)
            return None

    def get_market_by_id(self, market_id: str) -> Optional[Dict[str, Any]]:
        """Market payload by numeric id. Used to settle an open book."""
        url = f"{self.host}/markets/{market_id}"
        try:
            response = self.session.get(url, headers=self.extra_headers, timeout=self.timeout)
            if response.status_code != 200:
                return None
            payload = response.json()
            if isinstance(payload, list):
                return payload[0] if payload else None
            return payload if isinstance(payload, dict) else None
        except Exception as e:
            self.logger.error("Error fetching market %s: %s", market_id, e)
            return None

    def settled_yes_no(self, market: Optional[Dict[str, Any]]) -> Optional[tuple]:
        """YES/NO prices once one side has paid out. None while still live."""
        if not market:
            return None
        prices = self.parse_prices(market)
        yes = prices.get("up", prices.get("yes"))
        no = prices.get("down", prices.get("no"))
        if yes is None or no is None:
            return None
        yes_px, no_px = float(yes), float(no)
        if (yes_px >= 0.99 and no_px <= 0.01) or (no_px >= 0.99 and yes_px <= 0.01):
            return yes_px, no_px
        return None

    def get_window_market(self, coin: str, timeframe: str) -> Optional[Dict[str, Any]]:
        """Active up/down book for this coin and window (15m or 1h)."""
        coin = coin.upper()
        seconds = self.WINDOWS.get(timeframe)
        if coin not in self.CRYPTO or seconds is None:
            self.logger.error("Unsupported market %s %s", coin, timeframe)
            return None
        now = datetime.now(timezone.utc)
        start = window_start(now, seconds)
        for ts in (start, start + seconds, start - seconds):
            slug = window_slug(coin, timeframe, ts)
            market = self.get_market_by_slug(slug)
            if market and market.get("acceptingOrders"):
                return market
        self.logger.debug("No active %s market for %s", timeframe, coin)
        return None

    def get_current_15m_market(self, coin: str) -> Optional[Dict[str, Any]]:
        """Current 15-minute book. MSTR stays on the old prefix only."""
        if coin.upper() == "MSTR":
            return self._legacy_mstr_15m()
        return self.get_window_market(coin, "15m")

    def _legacy_mstr_15m(self) -> Optional[Dict[str, Any]]:
        now = datetime.now(timezone.utc)
        start = window_start(now, 900)
        for ts in (start, start + 900, start - 900):
            market = self.get_market_by_slug(f"mstr-updown-15m-{ts}")
            if market and market.get("acceptingOrders"):
                return market
        return None

    def parse_token_ids(self, market: Dict[str, Any]) -> Dict[str, str]:
        """
        Parse token IDs from market data.

        Args:
            market: Market data dictionary

        Returns:
            Dictionary with "up"/"down" (or "yes"/"no") token IDs
        """
        clob_token_ids = market.get("clobTokenIds", "[]")
        token_ids = self._parse_json_field(clob_token_ids)

        outcomes = market.get("outcomes", '["Up", "Down"]')
        outcomes = self._parse_json_field(outcomes)

        return self._map_outcomes(outcomes, token_ids)

    def parse_prices(self, market: Dict[str, Any]) -> Dict[str, float]:
        """
        Parse current prices from market data.

        Args:
            market: Market data dictionary

        Returns:
            Dictionary with "up"/"down" (or "yes"/"no") prices
        """
        outcome_prices = market.get("outcomePrices", '["0.5", "0.5"]')
        prices = self._parse_json_field(outcome_prices)

        outcomes = market.get("outcomes", '["Up", "Down"]')
        outcomes = self._parse_json_field(outcomes)

        return self._map_outcomes(outcomes, prices, cast=float)

    @staticmethod
    def _parse_json_field(value: Any) -> List[Any]:
        """Parse a field that may be a JSON string or a list."""
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return []
        return value if isinstance(value, list) else []

    @staticmethod
    def _map_outcomes(
        outcomes: List[Any],
        values: List[Any],
        cast=lambda v: v
    ) -> Dict[str, Any]:
        """Map outcome labels to values with optional casting."""
        result: Dict[str, Any] = {}
        for i, outcome in enumerate(outcomes):
            if i < len(values):
                try:
                    result[str(outcome).lower()] = cast(values[i])
                except (ValueError, TypeError):
                    pass
        return result

    def get_market_info(self, coin: str) -> Optional[Dict[str, Any]]:
        """
        Get comprehensive market info for current 15-minute market.

        Args:
            coin: Coin symbol (BTC, ETH, SOL, XRP)

        Returns:
            Dictionary with market info including token IDs and prices
        """
        market = self.get_current_15m_market(coin)
        if not market:
            return None

        token_ids = self.parse_token_ids(market)
        prices = self.parse_prices(market)

        return {
            "slug": market.get("slug"),
            "question": market.get("question"),
            "end_date": market.get("endDate"),
            "token_ids": token_ids,
            "prices": prices,
            "accepting_orders": market.get("acceptingOrders", False),
            "best_bid": market.get("bestBid"),
            "best_ask": market.get("bestAsk"),
            "spread": market.get("spread"),
            "volume": market.get("volume"),
            "raw": market,
        }

    def parse_market(self, data: Dict[str, Any]) -> Market:
        """
        Parse market dict into Market object.

        Args:
            data: Raw market dict from API

        Returns:
            Market object
        """
        # Parse end date if present
        end_date = None
        end_date_str = data.get("endDate") or data.get("end_date_iso")
        if end_date_str:
            try:
                end_date = datetime.fromisoformat(
                    end_date_str.replace("Z", "+00:00")
                )
            except (ValueError, TypeError):
                pass

        # Get token IDs
        token_ids = self.parse_token_ids(data)
        # Map up/down to yes/no for consistency
        yes_token_id = token_ids.get("up") or token_ids.get("yes", "")
        no_token_id = token_ids.get("down") or token_ids.get("no", "")

        start_date = None
        start_str = data.get("eventStartTime")
        if start_str:
            try:
                start_date = datetime.fromisoformat(str(start_str).replace("Z", "+00:00"))
            except (ValueError, TypeError):
                pass
        price_to_beat = 0.0
        events = data.get("events") or []
        if events and isinstance(events[0], dict):
            meta = events[0].get("eventMetadata") or {}
            if isinstance(meta, dict):
                try:
                    price_to_beat = float(meta.get("priceToBeat") or 0)
                except (TypeError, ValueError):
                    price_to_beat = 0.0
        crypto = data.get("cryptoMarketConfig") or {}
        if not isinstance(crypto, dict):
            crypto = {}
        slug = data.get("slug", "") or ""
        parts = slug.split("-")
        asset = str(crypto.get("asset") or (parts[0] if parts else "")).upper()
        timeframe = str(crypto.get("duration") or (parts[2] if len(parts) > 2 else ""))

        return Market(
            id=data.get("id", data.get("slug", "")),
            slug=data.get("slug", ""),
            question=data.get("question", ""),
            description=data.get("description", ""),
            yes_token_id=yes_token_id,
            no_token_id=no_token_id,
            end_date=end_date,
            active=data.get("acceptingOrders", False),
            closed=data.get("closed", False),
            resolved=data.get("resolved", False),
            volume=float(data.get("volume", 0) or 0),
            category=data.get("category", ""),
            condition_id=str(data.get("conditionId") or ""),
            start_date=start_date,
            price_to_beat=price_to_beat,
            twap_lookback=int(crypto.get("twapLookbackSeconds") or 60),
            asset=asset,
            timeframe=timeframe,
            version=str(data.get("version") or ""),
            neg_risk=bool(data.get("negRisk")),
            price_tick=_price_tick(data),
            order_min_size=float(data.get("orderMinSize") or 5),
        )

    def get_all_active_markets(
        self,
        coins: List[str] = None,
        timeframes: List[str] = None,
    ) -> List[Market]:
        """Active 15m and 1h crypto books."""
        if coins is None:
            coins = list(self.CRYPTO)
        if timeframes is None:
            timeframes = list(self.WINDOWS)

        markets = []
        for coin in coins:
            for timeframe in timeframes:
                market_data = self.get_window_market(coin, timeframe)
                if market_data:
                    markets.append(self.parse_market(market_data))
        return markets


def window_start(now: datetime, seconds: int) -> int:
    """UTC window open. 15m and 1h books use this unix floor."""
    ts = int(now.timestamp())
    return ts - (ts % seconds)


def window_slug(coin: str, timeframe: str, start: int) -> str:
    return f"{coin.lower()}-updown-{timeframe}-{start}"


def find_15min_markets(coins: List[str] = None) -> List[Market]:
    """
    Find active 15-minute markets for specified coins.

    Convenience function that creates a client and fetches markets.

    Args:
        coins: List of coin symbols (e.g., ['BTC', 'ETH', 'SOL'])

    Returns:
        List of Market objects for 15-minute markets
    """
    client = GammaClient()
    return client.get_all_active_markets(coins, ["15m"])
