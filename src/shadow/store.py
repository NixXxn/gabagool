"""SQLite persistence for shadow inventories and fills."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class ShadowStore:
    def __init__(self, path: str):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init()

    def _init(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS shadow_positions (
                    strategy TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    slug TEXT DEFAULT '',
                    timeframe TEXT DEFAULT '',
                    yes_shares REAL DEFAULT 0,
                    yes_cost REAL DEFAULT 0,
                    no_shares REAL DEFAULT 0,
                    no_cost REAL DEFAULT 0,
                    opened_at REAL DEFAULT 0,
                    exited INTEGER DEFAULT 0,
                    settled INTEGER DEFAULT 0,
                    winner TEXT DEFAULT '',
                    pnl REAL,
                    rest_side TEXT DEFAULT '',
                    rest_price REAL DEFAULT 0,
                    rest_shares REAL DEFAULT 0,
                    rest_placed_at REAL DEFAULT 0,
                    updated_at REAL DEFAULT 0,
                    PRIMARY KEY (strategy, market_id)
                );
                CREATE TABLE IF NOT EXISTS shadow_fills (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    strategy TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    side TEXT NOT NULL,
                    action TEXT NOT NULL,
                    price REAL NOT NULL,
                    shares REAL NOT NULL,
                    reason TEXT DEFAULT '',
                    pair_cap REAL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS shadow_settlements (
                    strategy TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    winner TEXT NOT NULL,
                    pnl REAL NOT NULL,
                    PRIMARY KEY (strategy, market_id)
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def upsert_position(self, row: Dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO shadow_positions (
                    strategy, market_id, slug, timeframe, yes_shares, yes_cost,
                    no_shares, no_cost, opened_at, exited, settled, winner, pnl,
                    rest_side, rest_price, rest_shares, rest_placed_at, updated_at
                ) VALUES (
                    :strategy, :market_id, :slug, :timeframe, :yes_shares, :yes_cost,
                    :no_shares, :no_cost, :opened_at, :exited, :settled, :winner, :pnl,
                    :rest_side, :rest_price, :rest_shares, :rest_placed_at, :updated_at
                )
                ON CONFLICT(strategy, market_id) DO UPDATE SET
                    slug=excluded.slug,
                    timeframe=excluded.timeframe,
                    yes_shares=excluded.yes_shares,
                    yes_cost=excluded.yes_cost,
                    no_shares=excluded.no_shares,
                    no_cost=excluded.no_cost,
                    opened_at=excluded.opened_at,
                    exited=excluded.exited,
                    settled=excluded.settled,
                    winner=excluded.winner,
                    pnl=excluded.pnl,
                    rest_side=excluded.rest_side,
                    rest_price=excluded.rest_price,
                    rest_shares=excluded.rest_shares,
                    rest_placed_at=excluded.rest_placed_at,
                    updated_at=excluded.updated_at
                """,
                {
                    **row,
                    "updated_at": now,
                    "winner": row.get("winner") or "",
                    "pnl": row.get("pnl"),
                    "rest_side": row.get("rest_side") or "",
                    "rest_price": float(row.get("rest_price") or 0),
                    "rest_shares": float(row.get("rest_shares") or 0),
                    "rest_placed_at": float(row.get("rest_placed_at") or 0),
                    "exited": 1 if row.get("exited") else 0,
                    "settled": 1 if row.get("settled") else 0,
                },
            )
            self._conn.commit()

    def load_open(self) -> List[Dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT * FROM shadow_positions WHERE settled = 0"
            )
            return [dict(r) for r in cur.fetchall()]

    def load_all(self) -> List[Dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute("SELECT * FROM shadow_positions")
            return [dict(r) for r in cur.fetchall()]

    def add_fill(
        self,
        strategy: str,
        market_id: str,
        side: str,
        action: str,
        price: float,
        shares: float,
        reason: str = "",
        pair_cap: float = 0.0,
        ts: Optional[float] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO shadow_fills (
                    strategy, market_id, ts, side, action, price, shares, reason, pair_cap
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    strategy,
                    market_id,
                    time.time() if ts is None else ts,
                    side,
                    action,
                    price,
                    shares,
                    reason,
                    pair_cap,
                ),
            )
            self._conn.commit()

    def record_settlement(
        self, strategy: str, market_id: str, winner: str, pnl: float, ts: Optional[float] = None
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO shadow_settlements (strategy, market_id, ts, winner, pnl)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(strategy, market_id) DO UPDATE SET
                    ts=excluded.ts, winner=excluded.winner, pnl=excluded.pnl
                """,
                (strategy, market_id, time.time() if ts is None else ts, winner, pnl),
            )
            self._conn.commit()

    def strategy_pnls(self) -> Dict[str, float]:
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT strategy, COALESCE(SUM(pnl), 0) AS total
                FROM shadow_settlements
                GROUP BY strategy
                """
            )
            return {str(r["strategy"]): float(r["total"]) for r in cur.fetchall()}

    def fill_counts(self) -> Dict[str, int]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT strategy, COUNT(*) AS n FROM shadow_fills GROUP BY strategy"
            )
            return {str(r["strategy"]): int(r["n"]) for r in cur.fetchall()}
