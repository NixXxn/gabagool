#!/usr/bin/env python3
"""
Gabagool Bot - Database (SQLite Persistence)

Purpose:
    SQLite persistence for positions, trades, and settlements.
    Enables bot restart recovery and historical analysis.

Author: AI-Generated
Created: 2026-01-26
Modified: 2026-01-26

Dependencies:
    - sqlite3
    - logging
    - datetime

Usage:
    from src.db import TradingDatabase

    db = TradingDatabase('gabagool.db')
    db.save_position(position)
    db.save_trade(market_id, 'YES', shares, price, cost)

    # On restart
    positions = db.load_active_positions()

Notes:
    - Thread-safe (check_same_thread=False)
    - Creates tables automatically on init
    - Provides recovery on bot restart
"""

import sqlite3
import logging
import time
from datetime import datetime
from typing import List, Tuple, Optional, Any
from pathlib import Path


class TradingDatabase:
    """
    SQLite database for trading persistence.

    Tables:
        - positions: Arbitrage positions (YES/NO pairs)
        - trades: Individual trade records
        - settlements: Resolved position records
    """

    def __init__(self, db_path: str = "gabagool.db"):
        """
        Initialize database connection.

        Args:
            db_path: Path to SQLite database file
        """
        self.db_path = Path(db_path)
        self.logger = logging.getLogger("database")

        # Create connection (thread-safe)
        self.conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False
        )
        self.conn.row_factory = sqlite3.Row  # Enable dict-like access

        # Initialize tables
        self.create_tables()
        self.logger.info("Database initialized: %s", self.db_path)

    def create_tables(self) -> None:
        """Create database schema if not exists."""
        # Positions table
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT UNIQUE NOT NULL,
                yes_token_id TEXT,
                no_token_id TEXT,
                yes_shares REAL DEFAULT 0,
                yes_avg_cost REAL DEFAULT 0,
                yes_total_cost REAL DEFAULT 0,
                no_shares REAL DEFAULT 0,
                no_avg_cost REAL DEFAULT 0,
                no_total_cost REAL DEFAULT 0,
                opened_at TIMESTAMP,
                resolves_at TIMESTAMP,
                slug TEXT,
                resolved INTEGER DEFAULT 0,
                profit REAL DEFAULT 0,
                holding_time_limit INTEGER DEFAULT 1800,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Trades table
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT NOT NULL,
                side TEXT NOT NULL,
                shares REAL NOT NULL,
                price REAL NOT NULL,
                cost REAL NOT NULL,
                order_id TEXT,
                status TEXT DEFAULT 'filled',
                timestamp TIMESTAMP NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Settlements table
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS settlements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT NOT NULL,
                winning_side TEXT,
                pairs_settled REAL,
                profit REAL,
                gas_used INTEGER,
                tx_hash TEXT,
                settled_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create indexes
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_positions_market
            ON positions(market_id)
        """)
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_positions_resolved
            ON positions(resolved)
        """)
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_trades_market
            ON trades(market_id)
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS payouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tier INTEGER NOT NULL,
                amount_units INTEGER NOT NULL,
                balance_units INTEGER NOT NULL,
                address TEXT NOT NULL,
                tx_id TEXT,
                tx_hash TEXT,
                status TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_payouts_status
            ON payouts(status)
        """)

        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS maker_legs (
                market_id TEXT PRIMARY KEY,
                order_id TEXT,
                side TEXT NOT NULL,
                token_id TEXT NOT NULL,
                complement_token_id TEXT NOT NULL,
                price REAL NOT NULL,
                shares REAL NOT NULL,
                hedged_shares REAL DEFAULT 0,
                die_at REAL NOT NULL,
                resolves_at REAL DEFAULT 0,
                slug TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open'
            )
        """)

        self._ensure_column("positions", "resolves_at", "TIMESTAMP")
        self._ensure_column("positions", "slug", "TEXT")
        self._ensure_column("maker_legs", "hedge_order_id", "TEXT")
        self._ensure_column("maker_legs", "hedge_booked", "REAL DEFAULT 0")
        self._ensure_column("positions", "realized", "REAL DEFAULT 0")

        # Accumulate mode: the resting limit on the lighter side of a window.
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS acc_hedges (
                market_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                side TEXT NOT NULL,
                token_id TEXT NOT NULL,
                price REAL NOT NULL,
                size REAL NOT NULL,
                booked REAL DEFAULT 0,
                resolves_at REAL DEFAULT 0,
                placed_at REAL DEFAULT 0
            )
        """)
        self._ensure_column("acc_hedges", "placed_at", "REAL DEFAULT 0")

        # Losing tokens of resolved windows that still have to be redeemed for nothing.
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS redeems (
                token_id TEXT PRIMARY KEY,
                slug TEXT DEFAULT '',
                condition_id TEXT NOT NULL,
                outcome_index INTEGER NOT NULL,
                due REAL DEFAULT 0,
                tries INTEGER DEFAULT 0
            )
        """)

        # Every fill with the fair value at that moment and the mid after it.
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                market_id TEXT NOT NULL,
                slug TEXT DEFAULT '',
                timeframe TEXT DEFAULT '',
                side TEXT NOT NULL,
                token_id TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT DEFAULT '',
                price REAL NOT NULL,
                shares REAL NOT NULL,
                fair REAL,
                mid REAL,
                mid_10 REAL,
                mid_60 REAL,
                mid_300 REAL
            )
        """)
        self.conn.commit()
        self.logger.debug("Database tables created/verified")

    def _ensure_column(self, table: str, name: str, decl: str) -> None:
        cols = {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}
        if name not in cols:
            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    def save_position(self, position: Any) -> bool:
        """
        Save or update an arbitrage position.

        Args:
            position: ArbitragePosition object

        Returns:
            True if saved successfully
        """
        try:
            self.conn.execute("""
                INSERT OR REPLACE INTO positions (
                    market_id, yes_token_id, no_token_id,
                    yes_shares, yes_avg_cost, yes_total_cost,
                    no_shares, no_avg_cost, no_total_cost,
                    opened_at, resolves_at, slug, resolved, profit, holding_time_limit,
                    updated_at, realized
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                position.market_id,
                position.yes_token_id,
                position.no_token_id,
                position.yes_shares,
                position.yes_avg_cost,
                position.yes_total_cost,
                position.no_shares,
                position.no_avg_cost,
                position.no_total_cost,
                position.opened_at,
                getattr(position, "resolves_at", None),
                getattr(position, "slug", "") or "",
                1 if position.resolved else 0,
                getattr(position, 'profit', 0),
                position.holding_time_limit,
                datetime.now(),
                getattr(position, "realized", 0.0) or 0.0,
            ))
            self.conn.commit()
            return True
        except Exception as e:
            self.logger.error("Failed to save position: %s", e)
            return False

    def save_trade(
        self,
        market_id: str,
        side: str,
        shares: float,
        price: float,
        cost: float,
        order_id: str = None,
        status: str = "filled"
    ) -> bool:
        """
        Save individual trade record.

        Args:
            market_id: Market identifier
            side: 'YES' or 'NO'
            shares: Number of shares
            price: Price per share
            cost: Total cost
            order_id: Exchange order ID (optional)
            status: Trade status

        Returns:
            True if saved successfully
        """
        try:
            self.conn.execute("""
                INSERT INTO trades (
                    market_id, side, shares, price, cost,
                    order_id, status, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                market_id, side, shares, price, cost,
                order_id, status, datetime.now()
            ))
            self.conn.commit()
            return True
        except Exception as e:
            self.logger.error("Failed to save trade: %s", e)
            return False

    def save_settlement(
        self,
        market_id: str,
        winning_side: str,
        pairs_settled: float,
        profit: float,
        gas_used: int = 0,
        tx_hash: str = None
    ) -> bool:
        """
        Save settlement record.

        Args:
            market_id: Market identifier
            winning_side: 'YES' or 'NO'
            pairs_settled: Number of pairs settled
            profit: Realized profit
            gas_used: Gas used for transaction
            tx_hash: Transaction hash

        Returns:
            True if saved successfully
        """
        try:
            self.conn.execute("""
                INSERT INTO settlements (
                    market_id, winning_side, pairs_settled, profit,
                    gas_used, tx_hash, settled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                market_id, winning_side, pairs_settled, profit,
                gas_used, tx_hash, datetime.now()
            ))
            self.conn.commit()
            return True
        except Exception as e:
            self.logger.error("Failed to save settlement: %s", e)
            return False

    def load_active_positions(self) -> List[sqlite3.Row]:
        """
        Load all unresolved positions.

        Returns:
            List of position rows
        """
        cursor = self.conn.execute("""
            SELECT * FROM positions WHERE resolved = 0
        """)
        return cursor.fetchall()

    def get_position(self, market_id: str) -> Optional[sqlite3.Row]:
        """
        Get position by market ID.

        Args:
            market_id: Market identifier

        Returns:
            Position row or None
        """
        cursor = self.conn.execute("""
            SELECT * FROM positions WHERE market_id = ?
        """, (market_id,))
        return cursor.fetchone()

    def get_trade_history(self, limit: int = 100) -> List[sqlite3.Row]:
        """
        Get recent trade history.

        Args:
            limit: Max records to return

        Returns:
            List of trade rows
        """
        cursor = self.conn.execute("""
            SELECT * FROM trades ORDER BY timestamp DESC LIMIT ?
        """, (limit,))
        return cursor.fetchall()

    def get_settlement_history(self, limit: int = 100) -> List[sqlite3.Row]:
        """
        Get recent settlement history.

        Args:
            limit: Max records to return

        Returns:
            List of settlement rows
        """
        cursor = self.conn.execute("""
            SELECT * FROM settlements ORDER BY settled_at DESC LIMIT ?
        """, (limit,))
        return cursor.fetchall()

    def get_performance_stats(self) -> dict:
        """
        Calculate performance statistics from database.

        Returns:
            Dict with performance metrics
        """
        # Position stats
        pos_cursor = self.conn.execute("""
            SELECT
                COUNT(*) as total_positions,
                SUM(CASE WHEN resolved = 1 THEN 1 ELSE 0 END) as resolved_positions,
                SUM(profit) as total_profit,
                AVG(CASE WHEN profit > 0 THEN profit ELSE NULL END) as avg_profit
            FROM positions
        """)
        pos_stats = pos_cursor.fetchone()

        # Trade stats
        trade_cursor = self.conn.execute("""
            SELECT
                COUNT(*) as total_trades,
                SUM(cost) as total_volume
            FROM trades
        """)
        trade_stats = trade_cursor.fetchone()

        return {
            "total_positions": pos_stats["total_positions"] or 0,
            "resolved_positions": pos_stats["resolved_positions"] or 0,
            "total_profit": pos_stats["total_profit"] or 0,
            "avg_profit": pos_stats["avg_profit"] or 0,
            "total_trades": trade_stats["total_trades"] or 0,
            "total_volume": trade_stats["total_volume"] or 0
        }

    def payout_high_water(self) -> int:
        """Highest ladder rung already sent or waiting on the relayer."""
        row = self.conn.execute(
            """
            SELECT COALESCE(MAX(tier), 0) AS tier
            FROM payouts
            WHERE status IN ('pending', 'confirmed')
            """
        ).fetchone()
        return int(row["tier"] or 0)

    def payout_pending(self) -> Optional[sqlite3.Row]:
        """In-flight payout, if one is waiting on the relayer."""
        return self.conn.execute(
            """
            SELECT * FROM payouts
            WHERE status = 'pending'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()

    def payout_insert(
        self,
        tier: int,
        amount_units: int,
        balance_units: int,
        address: str,
        tx_id: str,
    ) -> int:
        """Record a payout that the relayer has accepted."""
        cur = self.conn.execute(
            """
            INSERT INTO payouts (
                tier, amount_units, balance_units, address, tx_id, status
            ) VALUES (?, ?, ?, ?, ?, 'pending')
            """,
            (tier, amount_units, balance_units, address, tx_id),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def payout_finish(
        self,
        row_id: int,
        status: str,
        tx_hash: Optional[str] = None,
    ) -> None:
        """Mark a payout confirmed or failed."""
        self.conn.execute(
            """
            UPDATE payouts
            SET status = ?,
                tx_hash = COALESCE(?, tx_hash),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (status, tx_hash, row_id),
        )
        self.conn.commit()

    def maker_legs_open(self) -> list:
        """Makers that still need a hedge or a cancel."""
        return self.conn.execute(
            "SELECT * FROM maker_legs WHERE status = 'open'"
        ).fetchall()

    def maker_leg_save(
        self,
        market_id: str,
        order_id: str,
        side: str,
        token_id: str,
        complement_token_id: str,
        price: float,
        shares: float,
        die_at: float,
        resolves_at: float,
        slug: str,
    ) -> None:
        """Remember a resting maker so a restart still hedges the fill.

        A finished quote for this market is replaced. An open one stays, so a
        second save cannot wipe shares that are already hedged.
        """
        self.conn.execute(
            """
            INSERT INTO maker_legs (
                market_id, order_id, side, token_id, complement_token_id,
                price, shares, hedged_shares, die_at, resolves_at, slug, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 'open')
            ON CONFLICT(market_id) DO UPDATE SET
                order_id = excluded.order_id,
                side = excluded.side,
                token_id = excluded.token_id,
                complement_token_id = excluded.complement_token_id,
                price = excluded.price,
                shares = excluded.shares,
                hedged_shares = 0,
                die_at = excluded.die_at,
                resolves_at = excluded.resolves_at,
                slug = excluded.slug,
                status = 'open'
            WHERE maker_legs.status != 'open'
            """,
            (
                market_id, order_id, side, token_id, complement_token_id,
                price, shares, die_at, resolves_at, slug,
            ),
        )
        self.conn.commit()

    def maker_leg_hedged(self, market_id: str, hedged_shares: float) -> None:
        """Shares of this maker that are already paired or sold."""
        self.conn.execute(
            "UPDATE maker_legs SET hedged_shares = ? WHERE market_id = ?",
            (hedged_shares, market_id),
        )
        self.conn.commit()

    def acc_hedge_save(self, row: dict) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO acc_hedges
                (market_id, order_id, side, token_id, price, size, booked, resolves_at, placed_at)
            VALUES (
                :market_id, :order_id, :side, :token_id, :price, :size, :booked, :resolves_at,
                :placed_at
            )
            """,
            {**row, "placed_at": float(row.get("placed_at") or 0)},
        )
        self.conn.commit()

    def acc_hedge_clear(self, market_id: str) -> None:
        self.conn.execute("DELETE FROM acc_hedges WHERE market_id = ?", (market_id,))
        self.conn.commit()

    def acc_hedges_open(self) -> list:
        return [dict(row) for row in self.conn.execute("SELECT * FROM acc_hedges").fetchall()]

    def redeem_save(self, row: dict) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO redeems
                (token_id, slug, condition_id, outcome_index, due, tries)
            VALUES (:token_id, :slug, :condition_id, :outcome_index, :due, :tries)
            """,
            row,
        )
        self.conn.commit()

    def redeem_clear(self, token_id: str) -> None:
        self.conn.execute("DELETE FROM redeems WHERE token_id = ?", (token_id,))
        self.conn.commit()

    def redeems_open(self) -> list:
        return [dict(row) for row in self.conn.execute("SELECT * FROM redeems").fetchall()]

    def ledger_add(
        self,
        market_id: str,
        slug: str,
        timeframe: str,
        side: str,
        token_id: str,
        action: str,
        reason: str,
        price: float,
        shares: float,
        fair: Optional[float],
        mid: Optional[float],
        ts: Optional[float] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO ledger (
                ts, market_id, slug, timeframe, side, token_id, action, reason,
                price, shares, fair, mid
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time() if ts is None else ts, market_id, slug, timeframe, side,
                token_id, action, reason, price, shares, fair, mid,
            ),
        )
        self.conn.commit()

    def ledger_due_markouts(self, now: float, limit: int = 6) -> list:
        """Rows whose 10s, 60s or 300s mid is due and still empty. Older than 15 minutes are skipped."""
        return self.conn.execute(
            """
            SELECT * FROM ledger
            WHERE ts > ? AND (
                (mid_10 IS NULL AND ts + 10 <= ?)
                OR (mid_60 IS NULL AND ts + 60 <= ?)
                OR (mid_300 IS NULL AND ts + 300 <= ?)
            )
            ORDER BY ts LIMIT ?
            """,
            (now - 900, now, now, now, limit),
        ).fetchall()

    def ledger_set_markout(self, row_id: int, column: str, mid: float) -> None:
        if column not in ("mid_10", "mid_60", "mid_300"):
            raise ValueError(column)
        self.conn.execute(f"UPDATE ledger SET {column} = ? WHERE id = ?", (mid, row_id))
        self.conn.commit()

    def maker_leg_set_hedge(self, market_id: str, order_id: str) -> None:
        """The resting complement bid. Replacing it starts its fill count over."""
        self.conn.execute(
            """
            UPDATE maker_legs
            SET hedge_order_id = ?, hedge_booked = 0
            WHERE market_id = ?
            """,
            (order_id, market_id),
        )
        self.conn.commit()

    def maker_leg_hedge_progress(
        self, market_id: str, hedged_shares: float, hedge_booked: float
    ) -> None:
        """Paired shares, and how much of the current hedge order is already booked."""
        self.conn.execute(
            """
            UPDATE maker_legs
            SET hedged_shares = ?, hedge_booked = ?
            WHERE market_id = ?
            """,
            (hedged_shares, hedge_booked, market_id),
        )
        self.conn.commit()

    def maker_leg_finish(self, market_id: str) -> None:
        """The maker is filled, cancelled, or expired and is no longer resting."""
        self.conn.execute(
            "UPDATE maker_legs SET status = 'done' WHERE market_id = ?",
            (market_id,),
        )
        self.conn.commit()

    def close(self) -> None:
        """Close database connection."""
        self.conn.close()
        self.logger.info("Database connection closed")
