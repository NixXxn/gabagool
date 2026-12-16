#!/usr/bin/env python3
"""
Gabagool Bot - Core Trading Bot

Purpose:
    High-level trading bot that wraps ClobClient and OrderSigner
    to provide a simple interface for order execution, position queries,
    and wallet management.

Author: AI-Generated (adapted from discountry/polymarket-trading-bot)
Created: 2026-01-26
Modified: 2026-01-26

Source:
    Adapted from: samples/discountry-base/src/bot.py

Dependencies:
    - src.client (ClobClient, GammaClient)
    - src.signer (OrderSigner)
    - src.config (Config)

Usage:
    from src.bot import TradingBot
    from src.config import Config

    config = Config.from_env()
    bot = TradingBot(config)
    bot.connect()

    # Place order
    result = bot.place_order(token_id, price=0.45, size=10, side='BUY')

    # Get positions
    positions = bot.get_open_orders()

Notes:
    - This is the primary interface for trading
    - Wraps lower-level client and signer modules
    - Supports dry_run mode for testing
"""

import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional, Dict, Any, List
from pathlib import Path

from .client import ClobClient, GammaClient, ApiCredentials, ApiError
from .signer import OrderSigner, Order


@dataclass
class BotConfig:
    """
    Configuration for the trading bot.

    Attributes:
        private_key: EOA private key for signing
        safe_address: Polymarket Safe/Proxy wallet address
        clob_api_url: CLOB API endpoint
        gamma_api_url: Gamma API endpoint
        chain_id: Polygon chain ID (137 for mainnet)
        dry_run: If True, simulate trades without executing
        creds_path: Path to store/load API credentials
    """
    private_key: str
    safe_address: str
    clob_api_url: str = "https://clob.polymarket.com"
    gamma_api_url: str = "https://gamma-api.polymarket.com"
    chain_id: int = 137
    signature_type: int = 3
    dry_run: bool = False
    creds_path: str = "data/api_creds.json"
    paper_balance: float = 300.0


class TradingBot:
    """
    High-level trading bot for Polymarket.

    Provides a simple interface for:
    - Order placement and cancellation
    - Position and order queries
    - Price lookups
    - Market discovery

    Example:
        config = BotConfig(
            private_key="0x...",
            safe_address="0x...",
        )
        bot = TradingBot(config)
        bot.connect()

        # Place a buy order
        result = bot.place_order(
            token_id="abc123",
            price=0.45,
            size=10,
            side="BUY"
        )
    """

    def __init__(self, config: BotConfig):
        """
        Initialize the trading bot.

        Args:
            config: BotConfig with wallet and API settings
        """
        self.config = config
        self.logger = logging.getLogger("TradingBot")
        self.last_order_error = ""

        # Initialize components
        self.signer = OrderSigner(config.private_key, chain_id=config.chain_id)
        self.clob = ClobClient(
            host=config.clob_api_url,
            chain_id=config.chain_id,
            signature_type=config.signature_type,
            funder=config.safe_address,
            address=self.signer.address,
        )
        self.gamma = GammaClient(host=config.gamma_api_url)

        self._connected = False
        self._heartbeat_thread: Optional[threading.Thread] = None
        self.logger.info(
            "TradingBot initialized (dry_run=%s, address=%s...)",
            config.dry_run,
            config.safe_address[:10] if config.safe_address else "none"
        )

    def connect(self) -> bool:
        """
        Connect to Polymarket and authenticate.

        A cached key is used only after the CLOB accepts it. A rejected cache
        is replaced by deriving the existing key. Creating a key rotates it,
        so this path never calls create.
        """
        try:
            self.clob.sync_time()
            creds_path = Path(self.config.creds_path)
            cached = None
            if creds_path.exists():
                cached = ApiCredentials.load(str(creds_path))
                if cached.is_valid() and self._accept_creds(cached):
                    self.logger.info("Connected using cached credentials")
                    return True
                self.logger.warning(
                    "Cached API key was rejected for signer %s. Deriving the current key.",
                    self.signer.address[:10],
                )

            self.logger.info("Deriving API credentials for signer %s", self.signer.address[:10])
            creds = self.clob.derive_api_key(self.signer)
            if not creds.is_valid():
                self.logger.error("Derive returned no API key")
                return False
            if cached and cached.is_valid() and creds.api_key == cached.api_key:
                self.logger.error(
                    "Derived key was rejected for signer %s. "
                    "POLY_PRIVATE_KEY is not the owner of that API key.",
                    self.signer.address[:10],
                )
                return False
            if not self._accept_creds(creds):
                self.logger.error(
                    "Derived API key was rejected for signer %s",
                    self.signer.address[:10],
                )
                return False
            creds_path.parent.mkdir(parents=True, exist_ok=True)
            creds.save(str(creds_path))
            self.logger.info("Credentials cached to %s", creds_path)
            self.logger.info("Connected successfully")
            return True

        except Exception as e:
            self.logger.error("Connection failed: %s", e)
            return False

    def _accept_creds(self, creds: ApiCredentials) -> bool:
        """Install creds and confirm the CLOB recognizes the API key."""
        self.clob.set_api_creds(creds)
        try:
            self.clob.get_open_orders()
        except ApiError as exc:
            text = str(exc)
            if "401" in text or "Unauthorized" in text or "Invalid api key" in text:
                self._connected = False
                return False
            self.logger.warning("API key check did not get a clear rejection: %s", exc)
        self._connected = True
        return True

    @property
    def is_connected(self) -> bool:
        """Check if bot is connected."""
        return self._connected

    # =========================================================================
    # Order Operations
    # =========================================================================

    def place_order(
        self,
        token_id: str,
        price: float,
        size: float,
        side: str = "BUY",
        order_type: str = "GTC",
        expiration: str = "0",
        post_only: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Place an order on Polymarket.

        Args:
            token_id: The token ID (YES or NO token)
            price: Order price (0-1)
            size: Number of shares
            side: 'BUY' or 'SELL'
            order_type: 'GTC', 'GTD', 'FOK', or 'FAK'
            expiration: Unix seconds as a string. Required for GTD, "0" otherwise.
            post_only: Rest as maker. The CLOB rejects the order if it would cross.

        Returns:
            Order response dict with order_id and status, or None if failed
        """
        side = side.upper()

        if self.config.dry_run:
            self.logger.info(
                "DRY RUN: Would place %s order: %s @ $%.3f x %.2f",
                side, token_id[:16], price, size
            )
            if order_type == "GTD":
                self.logger.info("DRY RUN: GTD expires at %s post_only=%s", expiration, post_only)
            return {
                "orderID": "dry_run_" + token_id[:8],
                "status": "SIMULATED",
                "price": price,
                "size": size,
                "side": side,
            }

        try:
            # Sign the order
            signed = self.signer.sign_order_dict(
                token_id=token_id,
                price=price,
                size=size,
                side=side,
                maker=self.config.safe_address,
                signature_type=self.clob.signature_type,
                expiration=expiration,
            )

            # Submit to CLOB
            result = self.clob.post_order(signed, order_type=order_type, post_only=post_only)

            self.logger.info(
                "Order placed: %s %s @ $%.3f x %.2f -> %s",
                side, token_id[:16], price, size,
                result.get("orderID", "unknown")
            )

            self.last_order_error = ""
            return result

        except ApiError as e:
            self.last_order_error = str(e)
            self.logger.error("Order failed: %s", e)
            return None
        except Exception as e:
            self.logger.error("Unexpected error placing order: %s", e)
            return None

    def refresh_conditional_balance(self, token_id: str) -> None:
        """Ask the CLOB to re-read outcome tokens before a sell."""
        if self.config.dry_run or not token_id:
            return
        try:
            self.clob.refresh_conditional_balance(token_id)
        except ApiError as e:
            self.logger.warning("Conditional balance refresh failed: %s", e)

    def cancel_order(self, order_id: str) -> bool:
        """
        Cancel an existing order.

        Args:
            order_id: The order ID to cancel

        Returns:
            True if cancelled successfully
        """
        if self.config.dry_run:
            self.logger.info("DRY RUN: Would cancel order %s", order_id)
            return True

        try:
            result = self.clob.cancel_order(order_id)
            self.logger.info("Order cancelled: %s", order_id)
            return True
        except ApiError as e:
            self.logger.error("Cancel failed for %s: %s", order_id, e)
            return False

    def cancel_all_orders(self) -> Dict[str, Any]:
        """
        Cancel all open orders.

        Returns:
            Dict with 'canceled' and 'not_canceled' lists
        """
        if self.config.dry_run:
            self.logger.info("DRY RUN: Would cancel all orders")
            return {"canceled": [], "not_canceled": []}

        try:
            result = self.clob.cancel_all_orders()
            canceled = result.get("canceled", [])
            self.logger.info("Cancelled %d orders", len(canceled))
            return result
        except ApiError as e:
            self.logger.error("Cancel all failed: %s", e)
            return {"canceled": [], "not_canceled": [], "error": str(e)}

    # =========================================================================
    # Query Operations
    # =========================================================================

    def ensure_order_heartbeat(self) -> None:
        """Keep resting orders alive. The first beat arms cancel-on-silence for this key."""
        if self.config.dry_run or self._heartbeat_thread is not None:
            return
        self._heartbeat_thread = threading.Thread(
            target=self._order_heartbeat_loop,
            name="order-heartbeat",
            daemon=True,
        )
        self._heartbeat_thread.start()
        self.logger.info("Order heartbeat started")

    def _order_heartbeat_loop(self) -> None:
        heartbeat_id = ""
        while True:
            try:
                heartbeat_id = self.clob.send_heartbeat(heartbeat_id)
            except Exception as exc:
                self.logger.warning("Order heartbeat failed: %s", exc)
            time.sleep(5)

    def get_order(self, order_id: str) -> Optional[Dict[str, Any]]:
        """One order, including a filled or cancelled one. None when the read fails."""
        if self.config.dry_run:
            return {"status": "live", "size_matched": "0"}
        if str(order_id).startswith("dry_run_"):
            return None
        try:
            return self.clob.get_order(order_id)
        except ApiError as e:
            self.logger.error("Failed to get order %s: %s", order_id[:10], e)
            return None

    def get_open_orders(self, market: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Get all open orders.

        Args:
            market: Filter by market/condition ID (optional)

        Returns:
            List of open order dicts
        """
        if self.config.dry_run:
            return []
        try:
            return self.clob.get_open_orders(market=market)
        except ApiError as e:
            self.logger.error("Failed to get orders: %s", e)
            return []

    def available_collateral(self) -> float:
        """Spendable pUSD, after collateral locked in resting buys."""
        if self.config.dry_run:
            return max(0.0, float(self.config.paper_balance))
        try:
            self.clob.get_collateral_balance(refresh=True)
        except ApiError as e:
            self.logger.warning("Balance refresh failed: %s", e)
        data = self.clob.get_collateral_balance()
        balance = int(data.get("balance") or 0) / 1_000_000
        locked = 0.0
        for row in self.get_open_orders():
            if str(row.get("side") or "BUY").upper() != "BUY":
                continue
            price = float(row.get("price") or 0)
            original = float(row.get("original_size") or row.get("size") or 0)
            matched = float(row.get("size_matched") or 0)
            locked += max(0.0, original - matched) * price
        return max(0.0, balance - locked)

    def get_trades(
        self,
        token_id: Optional[str] = None,
        limit: int = 100
    ) -> List[Dict[str, Any]]:
        """
        Get recent trade history.

        Args:
            token_id: Filter by token (optional)
            limit: Maximum number of trades

        Returns:
            List of trade dicts
        """
        if self.config.dry_run:
            return []
        try:
            return self.clob.get_trades(token_id=token_id, limit=limit)
        except ApiError as e:
            self.logger.error("Failed to get trades: %s", e)
            return []

    def get_order_book(self, token_id: str) -> Dict[str, Any]:
        """
        Get order book for a token.

        Args:
            token_id: Market token ID

        Returns:
            Order book with bids and asks
        """
        try:
            return self.clob.get_order_book(token_id)
        except ApiError as e:
            msg = str(e).lower()
            # Resolved / expired windows: CLOB deletes the book. Empty is expected.
            if "404" in msg or "no orderbook" in msg:
                self.logger.debug(
                    "No orderbook for %s… (resolved or expired)", str(token_id)[:16],
                )
                return {"bids": [], "asks": []}
            self.logger.error("Failed to get orderbook: %s", e)
            return {"bids": [], "asks": []}

    def get_price(self, token_id: str, side: str = "BUY") -> float:
        """
        Get current price for a token.

        Args:
            token_id: The token ID
            side: 'BUY' or 'SELL'

        Returns:
            Current price (0-1), or 0 on error
        """
        try:
            return self.clob.get_price(token_id, side)
        except ApiError as e:
            self.logger.error("Failed to get price: %s", e)
            return 0.0

    def get_spread(self, token_id: str) -> Dict[str, float]:
        """
        Get bid-ask spread for a token.

        Args:
            token_id: Market token ID

        Returns:
            Dict with bid, ask, spread
        """
        try:
            return self.clob.get_spread(token_id)
        except ApiError as e:
            self.logger.error("Failed to get spread: %s", e)
            return {"bid": 0.0, "ask": 0.0, "spread": 0.0}

    # =========================================================================
    # Market Discovery (via Gamma API)
    # =========================================================================

    def get_markets(
        self,
        active: bool = True,
        limit: int = 100
    ) -> List[Dict[str, Any]]:
        """
        Get list of markets from Gamma API.

        Args:
            active: Include only active markets
            limit: Maximum number of markets

        Returns:
            List of market dicts
        """
        try:
            return self.gamma.get_markets(active=active, limit=limit)
        except ApiError as e:
            self.logger.error("Failed to get markets: %s", e)
            return []

    def get_market(self, condition_id: str) -> Optional[Dict[str, Any]]:
        """
        Get market details by condition ID.

        Args:
            condition_id: Market condition ID

        Returns:
            Market details or None
        """
        try:
            return self.gamma.get_market(condition_id)
        except ApiError as e:
            self.logger.error("Failed to get market %s: %s", condition_id, e)
            return None

    def search_markets(self, query: str, limit: int = 20) -> List[Dict[str, Any]]:
        """
        Search markets by text query.

        Args:
            query: Search query (e.g., "BTC", "15 minute")
            limit: Maximum results

        Returns:
            List of matching markets
        """
        try:
            return self.gamma.search_markets(query, limit=limit)
        except ApiError as e:
            self.logger.error("Market search failed: %s", e)
            return []

    # =========================================================================
    # Utility Methods
    # =========================================================================

    def check_prices(
        self,
        yes_token_id: str,
        no_token_id: str
    ) -> Dict[str, float]:
        """
        Get prices for both YES and NO tokens.

        Args:
            yes_token_id: YES token ID
            no_token_id: NO token ID

        Returns:
            Dict with yes_price, no_price, combined_cost, profit_margin
        """
        yes_price = self.get_price(yes_token_id, "BUY")
        no_price = self.get_price(no_token_id, "BUY")
        combined = yes_price + no_price
        profit = 1.0 - combined if combined < 1.0 else 0.0

        return {
            "yes_price": yes_price,
            "no_price": no_price,
            "combined_cost": combined,
            "profit_margin": profit,
            "is_arbitrage": combined < 1.0,
        }

    def __repr__(self) -> str:
        """String representation."""
        status = "connected" if self._connected else "disconnected"
        mode = "DRY RUN" if self.config.dry_run else "LIVE"
        return f"TradingBot({status}, {mode})"


# Convenience function to create bot from Config
def create_bot_from_config(config: "Config") -> TradingBot:
    """
    Create TradingBot from Config object.

    Args:
        config: Config instance

    Returns:
        Configured TradingBot
    """
    from .config import Config

    private_key = config.get_private_key()
    if not private_key:
        raise ValueError("POLY_PRIVATE_KEY not set in environment")

    bot_config = BotConfig(
        private_key=private_key,
        safe_address=config.safe_address,
        clob_api_url=config.clob.host,
        chain_id=config.clob.chain_id,
        signature_type=config.clob.signature_type,
        dry_run=config.dry_run,
        creds_path=str(Path(config.data_dir) / "api_creds.json"),
        paper_balance=float(config.gabagool.max_total_exposure or 300.0),
    )

    bot = TradingBot(bot_config)
    from .nex import enabled, attach
    if enabled():
        attach(bot, config)
    return bot
