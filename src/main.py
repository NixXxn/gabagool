#!/usr/bin/env python3
"""
Gabagool Bot - Main Entry Point

Purpose:
    Main entry point and orchestrator for the Gabagool arbitrage bot.
    Initializes all components and runs the main trading loop.

Author: AI-Generated
Created: 2026-01-26
Modified: 2026-01-26

Dependencies:
    - asyncio
    - logging
    - All src modules

Usage:
    # Dry run mode
    python -m src.main --dry-run

    # Production mode
    python -m src.main

    # With custom config
    python -m src.main --config config/production.yaml

Notes:
    - Components are initialized from multiple source repositories
    - See README.md for architecture overview
    - Run in tmux/screen for production

Data Sources:
    - Config: config/default.yaml, config/production.yaml
    - Environment: config/.env
    - Database: gabagool.db
"""

import asyncio
import argparse
import json
import logging
import os
import signal
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

# Add project root to path
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Core infrastructure (Phase 1 - from discountry)
from src.config import Config
from src.bot import TradingBot, BotConfig, create_bot_from_config

# Strategy components (already implemented)
from src.position_tracker import PositionTracker, ArbitragePosition, format_resolve
from src.risk_manager import RiskManager, RiskConfig
from src.stats_tracker import StatsTracker
from src.db import TradingDatabase
from src.payout import PayoutService
from src.spot_feed import SpotFeed
from src.book_recorder import BookRecorder
from src.merger import PairMerger
from src.market_book_feed import MarketBookFeed
from src.shadow import ShadowEngine, ShadowStore, shadow_status_lines
from strategies.adaptive_hedge import AdaptiveHedgeConfig, SHADOW_MODES

# Strategy
from strategies.gabagool_strategy import GabagoolStrategy


# Constants
VERSION = "1.0.0"
DEFAULT_CONFIG = "config/default.yaml"
LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"


def _parse_dt(value):
    """SQLite gives timestamps back as strings."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _as_utc(when: datetime) -> datetime:
    if when.tzinfo is None:
        return when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)

# Global flag for shutdown
shutdown_event = asyncio.Event()


def health_payload(dry_run: bool) -> dict:
    from src.nex import snapshot
    body = snapshot()
    body["ok"] = True
    body["dry_run"] = dry_run
    return body


def start_health(dry_run: bool) -> None:
    """Coolify hits PORT/health. The trading loop stays the main thread."""
    port = int(os.environ.get("PORT", "3000"))
    state = {"dry_run": dry_run}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?", 1)[0] != "/health":
                self.send_error(404)
                return
            raw = json.dumps(health_payload(state["dry_run"])).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, fmt, *args):
            return

    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    except OSError as exc:
        logging.getLogger("main").error("health bind :%s failed: %s", port, exc)
        sys.exit(1)
    threading.Thread(target=server.serve_forever, name="health", daemon=True).start()
    logging.getLogger("main").info("health listening on :%s/health", port)


def setup_logging(level: str = "INFO", log_dir: str = "logs") -> None:
    """
    Configure logging for the bot.

    Args:
        level: Logging level (DEBUG, INFO, WARNING, ERROR)
        log_dir: Directory for log files
    """
    # Create handlers
    handlers = [logging.StreamHandler()]

    data_dir = os.environ.get("POLY_DATA_DIR") or os.environ.get("DATA_DIR")
    if data_dir:
        log_dir = str(Path(data_dir) / "logs")

    # File handler
    log_path = Path(log_dir)
    if not log_path.is_absolute():
        log_path = PROJECT_ROOT / log_path
    log_path = log_path / "gabagool.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handlers.append(logging.FileHandler(log_path))

    # Configure
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format=LOG_FORMAT,
        handlers=handlers
    )
    logging.getLogger("main").info("logging to %s", log_path)

    # Reduce noise from third-party libraries
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)


def parse_args() -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Gabagool - Polymarket Arbitrage Bot"
    )
    parser.add_argument(
        "--config",
        type=str,
        default=DEFAULT_CONFIG,
        help="Path to configuration file"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run in simulation mode without executing trades"
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level"
    )
    parser.add_argument(
        "--scan-interval",
        type=int,
        default=5,
        help="Seconds between opportunity scans (default: 5)"
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"Gabagool Bot v{VERSION}"
    )
    return parser.parse_args()


def setup_signal_handlers() -> None:
    """Wake the trading loop on SIGINT/SIGTERM. Coolify stops the container with SIGTERM."""
    loop = asyncio.get_running_loop()

    def handle():
        logging.getLogger("main").info("Shutdown signal received")
        shutdown_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, handle)


class GabagoolBot:
    """
    Main orchestrator for the Gabagool arbitrage bot.

    Wires together all components:
    - TradingBot (from discountry): Order execution
    - PositionTracker (from trust412): Position management
    - RiskManager (from lorine93s): Pre-trade validation
    - StatsTracker (from warproxxx): Performance metrics
    - TradingDatabase: SQLite persistence
    - GabagoolStrategy: Arbitrage logic
    """

    def __init__(self, config: Config, dry_run: bool = False):
        """
        Initialize all components.

        Args:
            config: Config object with all settings
            dry_run: If True, simulate trades without executing
        """
        self.config = config
        self.dry_run = dry_run or config.dry_run
        self.logger = logging.getLogger("GabagoolBot")

        # Override dry_run in config if CLI flag set
        if dry_run:
            self.config.dry_run = True

        # Components (initialized in start())
        self.bot: Optional[TradingBot] = None
        self.position_tracker: Optional[PositionTracker] = None
        self.risk_manager: Optional[RiskManager] = None
        self.stats_tracker: Optional[StatsTracker] = None
        self.db: Optional[TradingDatabase] = None
        self.strategy: Optional[GabagoolStrategy] = None
        self.payout: Optional[PayoutService] = None
        # Redeems the losing shares of resolved windows; shares the merger's relayer.
        self.redeemer: Optional[PairMerger] = None
        self.book_feed: Optional[MarketBookFeed] = None
        self.shadow: Optional[ShadowEngine] = None

        # State
        self.consecutive_failures = 0
        self.starting_balance = 0.0
        self._settle_wait = set()

    def initialize_components(self) -> bool:
        """
        Initialize all components.

        Returns:
            True if all components initialized successfully
        """
        self.logger.info("Initializing components...")

        try:
            # 1. Database (first, for persistence)
            db_path = PROJECT_ROOT / self.config.db_path
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self.db = TradingDatabase(str(db_path))
            self.logger.info("  [OK] Database: %s", db_path)

            # 2. Trading Bot (from discountry base)
            self.bot = create_bot_from_config(self.config)
            self.logger.info("  [OK] TradingBot (discountry)")

            # 3. Position Tracker (from trust412)
            self.position_tracker = PositionTracker(
                max_concurrent=self.config.gabagool.max_concurrent_arbitrages
            )
            self.logger.info("  [OK] PositionTracker (trust412)")

            # 4. Risk Manager (from lorine93s)
            risk_config = RiskConfig(
                max_position_per_market=self.config.gabagool.max_position_per_market,
                max_total_exposure=self.config.gabagool.max_total_exposure,
                max_concurrent_arbitrages=self.config.gabagool.max_concurrent_arbitrages,
                min_profit_margin=self.config.gabagool.min_profit_margin,
                max_combined_cost=self.config.gabagool.max_combined_cost,
            )
            self.risk_manager = RiskManager(risk_config)
            self.logger.info("  [OK] RiskManager (lorine93s)")

            # 5. Stats Tracker (from warproxxx)
            stats_path = PROJECT_ROOT / self.config.data_dir / "performance_stats.json"
            stats_path.parent.mkdir(parents=True, exist_ok=True)
            self.stats_tracker = StatsTracker(str(stats_path))
            self.logger.info("  [OK] StatsTracker (warproxxx)")

            # 6. Load active positions from DB
            self._restore_positions()

            # 7. Strategy
            g = self.config.gabagool
            strategy_config = {
                "yes_threshold": self.config.gabagool.yes_buy_threshold,
                "no_threshold": self.config.gabagool.no_buy_threshold,
                "max_combined_cost": self.config.gabagool.max_combined_cost,
                "min_profit_margin": self.config.gabagool.min_profit_margin,
                "trade_size": (
                    50.0 if self.config.gabagool.max_position_per_market <= 0
                    else self.config.gabagool.max_position_per_market / 2
                ),
                "assets": self.config.gabagool.target_assets,
                "timeframes": self.config.gabagool.market_timeframes,
                "min_time_to_resolution": self.config.gabagool.min_time_to_resolution,
                "entry_mode": g.entry_mode,
                "require_fair_value": g.require_fair_value,
                "value_edge": g.value_edge,
                "imbalance_cap": g.imbalance_cap,
                "window_budget_fraction": g.window_budget_fraction,
                "late_favorite": g.late_favorite,
                "late_budget_fraction": g.late_budget_fraction,
                "merge_pairs": g.merge_pairs,
                "hedge_mode": getattr(g, "hedge_mode", "legacy"),
                "adaptive_hedge": getattr(g, "adaptive_hedge", None) or {},
                "shadow": getattr(g, "shadow", None) or {},
            }
            spot_feed = None
            if g.spot_feed:
                spot_feed = SpotFeed(g.target_assets)
                spot_feed.start()
            recorder = None
            if g.record_books:
                recorder = BookRecorder(str(PROJECT_ROOT / self.config.data_dir))
            merger = None
            if g.merge_pairs or g.redeem_lost:
                merger = PairMerger(self.bot, dry_run=self.dry_run, db=self.db)
            self.redeemer = merger if g.redeem_lost else None

            # Market WS for adaptive hedge freshness + shadow (shared feed).
            hedge_mode = str(getattr(g, "hedge_mode", "legacy") or "legacy").lower()
            need_books = (
                hedge_mode in {
                    "adaptive_only",
                    "duration_adaptive",
                    "duration_adaptive_no_stop",
                }
                or bool((getattr(g, "shadow", None) or {}).get("enabled"))
            )
            if need_books:
                self.book_feed = MarketBookFeed()
                self.book_feed.start()
                self.logger.info("  [OK] MarketBookFeed")

            shadow_cfg = getattr(g, "shadow", None) or {}
            if shadow_cfg.get("enabled"):
                ah = getattr(g, "adaptive_hedge", None) or {}
                adaptive = AdaptiveHedgeConfig(
                    initial_pair=float(ah.get("initial_pair", 0.95)),
                    max_pair=float(ah.get("max_pair", 1.05)),
                    max_quote_age_ms=float(ah.get("max_quote_age_ms", 500)),
                    block_add_while_unhedged=bool(ah.get("block_add_while_unhedged", True)),
                )
                modes = [
                    m for m in (shadow_cfg.get("strategies") or list(SHADOW_MODES))
                    if m in SHADOW_MODES
                ]
                store = ShadowStore(
                    str(PROJECT_ROOT / self.config.data_dir / "shadow.db")
                )
                self.shadow = ShadowEngine(
                    store, self.book_feed, strategies=modes, cfg=adaptive,
                )
                self.logger.info("  [OK] ShadowEngine (%s)", ",".join(modes))

            self.strategy = GabagoolStrategy(
                bot=self.bot,
                config=strategy_config,
                position_tracker=self.position_tracker,
                risk_manager=self.risk_manager,
                stats_tracker=self.stats_tracker,
                db=self.db,
                spot_feed=spot_feed,
                recorder=recorder,
                merger=merger if g.merge_pairs else None,
                book_feed=self.book_feed,
                shadow=self.shadow,
            )
            self.logger.info("  [OK] GabagoolStrategy")

            self.payout = PayoutService(self.bot, self.db, dry_run=self.dry_run)
            self.logger.info("  [OK] Auto payout")

            self.logger.info("All components initialized successfully")
            return True

        except Exception as e:
            self.logger.error("Component initialization failed: %s", e)
            return False

    def _restore_positions(self) -> None:
        """Restore active positions from database on restart."""
        try:
            rows = self.db.load_active_positions()
            restored = 0

            for row in rows:
                opened = _parse_dt(row["opened_at"]) or datetime.now()
                pos = ArbitragePosition(
                    market_id=row["market_id"],
                    yes_token_id=row["yes_token_id"] or "",
                    no_token_id=row["no_token_id"] or "",
                    yes_shares=row["yes_shares"] or 0,
                    yes_avg_cost=row["yes_avg_cost"] or 0,
                    yes_total_cost=row["yes_total_cost"] or 0,
                    no_shares=row["no_shares"] or 0,
                    no_avg_cost=row["no_avg_cost"] or 0,
                    no_total_cost=row["no_total_cost"] or 0,
                    opened_at=opened,
                    resolves_at=_parse_dt(row["resolves_at"]) if "resolves_at" in row.keys() else None,
                    slug=(row["slug"] or "") if "slug" in row.keys() else "",
                    holding_time_limit=row["holding_time_limit"] or 1800,
                    realized=(row["realized"] or 0.0) if "realized" in row.keys() else 0.0,
                )
                self.position_tracker.active_positions[pos.market_id] = pos
                restored += 1

            if restored > 0:
                self.logger.info("  Restored %d active positions from database", restored)

        except Exception as e:
            self.logger.warning("Could not restore positions: %s", e)

    def _settle_due_positions(self) -> int:
        """Close books whose window has ended and whose outcome has paid out."""
        from src.gamma_client import GammaClient

        now = datetime.now(timezone.utc)
        gamma = None
        closed = 0
        for pos in self.position_tracker.open_positions():
            if pos.resolves_at is None:
                gamma = gamma or GammaClient()
                self._attach_resolve_time(gamma, pos)
            if pos.resolves_at is None or _as_utc(pos.resolves_at) > now:
                continue
            gamma = gamma or GammaClient()
            market = gamma.get_market_by_id(pos.market_id)
            if market is None and pos.slug:
                market = gamma.get_market_by_slug(pos.slug)
            prices = gamma.settled_yes_no(market)
            label = pos.slug or pos.market_id[:16]
            if prices is None:
                if pos.market_id not in self._settle_wait:
                    self.logger.info(
                        "Waiting for outcome: %s | window ended %s",
                        label, format_resolve(pos.resolves_at),
                    )
                    self._settle_wait.add(pos.market_id)
                continue
            yes_px, no_px = prices
            profit = pos.profit_at(yes_px, no_px)
            winner = "YES" if yes_px >= no_px else "NO"
            self.position_tracker.mark_resolved(pos.market_id, profit)
            self.db.save_position(pos)
            self.db.save_settlement(pos.market_id, winner, pos.total_pairs, profit)
            self.stats_tracker.update_trade_result(
                pos.market_id,
                "success" if profit >= 0 else "failed",
                profit,
            )
            if self.shadow is not None:
                try:
                    self.shadow.settle(pos.market_id, winner, yes_px, no_px)
                except Exception as exc:
                    self.logger.debug("Shadow settle failed: %s", exc)
            self.logger.info(
                "Closed %s | %s won | profit $%.2f",
                label, winner, profit,
            )
            self._settle_wait.discard(pos.market_id)
            self._queue_lost_shares(gamma, market, winner)
            closed += 1
        return closed

    def _queue_lost_shares(self, gamma, market, winner: str) -> None:
        """Hand the losing token of a resolved Up/Down window to the redeemer."""
        if self.redeemer is None or not market:
            return
        try:
            parsed = gamma.parse_market(market)
            if "-updown-" not in (parsed.slug or ""):
                return
            # Up is outcome 0 and Down outcome 1 on the Router.
            token, index = (parsed.no_token_id, 1) if winner == "YES" else (parsed.yes_token_id, 0)
            self.redeemer.queue_redeem(parsed.slug, parsed.condition_id, parsed.version, token, index)
            self.redeemer.flush_db()
        except Exception as e:
            self.logger.debug("Could not queue lost shares: %s", e)

    async def _close_lost_positions(self) -> None:
        """Send or poll one batch of lost-position redeems. Never stops the loop."""
        if self.redeemer is None:
            return
        try:
            await asyncio.to_thread(self.redeemer.sweep_redeems)
        except Exception as e:
            self.logger.error("Closing lost positions failed: %s", e)
        finally:
            self.redeemer.flush_db()

    def _attach_resolve_time(self, gamma, pos) -> None:
        market = gamma.get_market_by_id(pos.market_id)
        if market is None and pos.slug:
            market = gamma.get_market_by_slug(pos.slug)
        if not market:
            return
        parsed = gamma.parse_market(market)
        if parsed.end_date is not None:
            pos.resolves_at = parsed.end_date
        if parsed.slug and not pos.slug:
            pos.slug = parsed.slug
        if pos.resolves_at is not None or pos.slug:
            self.db.save_position(pos)

    def connect(self) -> bool:
        """
        Connect to Polymarket API.

        Returns:
            True if connected successfully
        """
        self.logger.info("Connecting to Polymarket...")

        if not self.bot:
            self.logger.error("Bot not initialized")
            return False

        if not self.bot.connect():
            self.logger.error("Failed to connect to Polymarket API")
            return False

        self.logger.info("Connected to Polymarket API")
        return True

    async def run_loop(self, scan_interval: int = 5) -> None:
        """
        Main trading loop.

        Args:
            scan_interval: Seconds between opportunity scans
        """
        self.logger.info("-" * 60)
        self.logger.info("Starting main trading loop (scan every %ds)", scan_interval)
        self.logger.info("-" * 60)

        loop_count = 0

        while not shutdown_event.is_set():
            loop_count += 1

            try:
                # Check circuit breakers
                daily_pnl = self.stats_tracker.get_performance_summary().get("total_profit", 0)
                can_continue, reason = self.risk_manager.check_circuit_breakers(
                    daily_pnl=daily_pnl,
                    starting_balance=self.starting_balance,
                    consecutive_failures=self.consecutive_failures,
                    wallet_balance=100.0  # TODO: Get actual balance
                )

                if not can_continue:
                    self.logger.warning("Circuit breaker triggered: %s", reason)
                    # Wait longer before retrying
                    await asyncio.sleep(60)
                    continue

                # A due or in-flight payout must not size a new maker off the
                # pre-payout balance. A maker that already filled is still hedged.
                allow_new = not (self.payout and self.payout.blocks_entries())
                executed = await self.strategy.scan_opportunities(allow_new=allow_new)

                if executed > 0:
                    self.consecutive_failures = 0
                    self.logger.info(
                        "Executed %d arbitrage(s) in loop %d", executed, loop_count
                    )

                closed = self._settle_due_positions()
                if closed:
                    self.logger.info("Settled %d position(s)", closed)
                await self._close_lost_positions()

                # Drop incomplete books that have no resolve time and are past the hold limit
                cleaned = self.position_tracker.cleanup_expired()
                if cleaned > 0:
                    self.logger.info("Cleaned up %d expired positions", cleaned)

                if self.payout:
                    self.payout.tick()

                # Periodic status (every 100 loops)
                if loop_count % 100 == 0:
                    self._log_status()

            except Exception as e:
                self.consecutive_failures += 1
                self.logger.error("Error in trading loop: %s", e)

                # If too many failures, increase backoff
                if self.consecutive_failures >= 5:
                    self.logger.warning("Multiple failures, backing off...")
                    await asyncio.sleep(30)

            # Wait before next scan
            try:
                await asyncio.wait_for(
                    shutdown_event.wait(),
                    timeout=scan_interval
                )
            except asyncio.TimeoutError:
                pass  # Normal timeout, continue loop

        # Shutdown
        self.logger.info("Trading loop stopped")

    def _log_status(self) -> None:
        """Log periodic status update."""
        pos_summary = self.position_tracker.get_summary()
        stats_summary = self.stats_tracker.get_performance_summary()

        self.logger.info("-" * 40)
        self.logger.info("STATUS UPDATE")
        self.logger.info(
            "  Positions: %d active (%d complete, %d incomplete)",
            pos_summary["total_positions"],
            pos_summary["complete_pairs"],
            pos_summary["incomplete_pairs"]
        )
        self.logger.info(
            "  Exposure: $%.2f / $%.2f",
            pos_summary["total_exposure"],
            self.config.gabagool.max_total_exposure
        )
        self.logger.info(
            "  Trades: %d total, %.1f%% win rate",
            stats_summary["total_trades"],
            stats_summary["win_rate"] * 100
        )
        self.logger.info(
            "  Profit: $%.2f",
            stats_summary["total_profit"]
        )
        self.logger.info(
            "  Hedge mode: %s",
            getattr(self.config.gabagool, "hedge_mode", "legacy"),
        )
        if self.shadow is not None:
            for line in shadow_status_lines(self.shadow.summary()):
                self.logger.info(line)
        open_positions = self.position_tracker.open_positions()
        if not open_positions:
            self.logger.info("  open: none")
        for pos in open_positions:
            label = pos.slug or pos.market_id[:16]
            self.logger.info(
                "  open %s | YES %.2f @ $%.4f, NO %.2f @ $%.4f | resolves %s",
                label,
                pos.yes_shares,
                pos.yes_avg_cost,
                pos.no_shares,
                pos.no_avg_cost,
                format_resolve(pos.resolves_at),
            )
        self.logger.info("-" * 40)

    def shutdown(self) -> None:
        """Graceful shutdown."""
        self.logger.info("Shutting down...")

        # Print final stats
        if self.stats_tracker:
            self.stats_tracker.print_summary()

        # Save any pending positions
        if self.position_tracker and self.db:
            for pos in self.position_tracker.active_positions.values():
                self.db.save_position(pos)

        if self.book_feed is not None:
            try:
                self.book_feed.stop()
            except Exception:
                pass
        if self.shadow is not None:
            try:
                self.shadow.store.close()
            except Exception:
                pass

        # Close database
        if self.db:
            self.db.close()

        self.logger.info("Shutdown complete")


async def main():
    """Main entry point for the Gabagool bot."""
    global shutdown_event
    # Python 3.9 binds Event to the loop that exists at creation. The
    # module-level event is the wrong loop once asyncio.run() starts.
    shutdown_event = asyncio.Event()
    args = parse_args()

    # Setup
    setup_logging(level=args.log_level)
    setup_signal_handlers()
    logger = logging.getLogger("main")

    # Banner
    logger.info("=" * 60)
    logger.info("GABAGOOL ARBITRAGE BOT - v%s", VERSION)
    logger.info("Hybrid approach with best-in-class components")
    logger.info("=" * 60)

    if args.dry_run:
        logger.info(">>> DRY RUN MODE - No trades will be executed <<<")

    try:
        from src.nex import enabled as nex_enabled
        nex_on = nex_enabled()
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    # Load configuration
    try:
        config = Config.load_with_env(args.config)
        logger.info("Configuration loaded: %s", config)
    except Exception as e:
        logger.error("Failed to load configuration: %s", e)
        sys.exit(1)

    # Validate configuration
    errors = config.validate()
    if errors:
        logger.error("Configuration validation failed:")
        for error in errors:
            logger.error("  - %s", error)
        sys.exit(1)

    start_health(dry_run=args.dry_run or config.dry_run)
    if nex_on:
        logger.info("NEX switch is ON")
    else:
        logger.info("NEX switch is OFF (legacy CLOB)")

    # Create and initialize bot
    gabagool = GabagoolBot(config, dry_run=args.dry_run)

    if not gabagool.initialize_components():
        logger.error("Failed to initialize components")
        sys.exit(1)

    # POLY_DRY_RUN and --dry-run both skip auth. Coolify stays up until you arm it.
    if not gabagool.dry_run:
        if not gabagool.connect():
            logger.error("Failed to connect to Polymarket")
            sys.exit(1)
    else:
        logger.info("Skipping API connection in dry-run mode")

    # Run main loop
    try:
        await gabagool.run_loop(scan_interval=args.scan_interval)
    finally:
        gabagool.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
