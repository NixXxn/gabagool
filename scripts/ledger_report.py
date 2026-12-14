#!/usr/bin/env python3
"""
Daily ledger report.

    python scripts/ledger_report.py [db_path] [--days 1]

Per entry reason (pair, value, lag, late, excess) and timeframe: fills,
dollars, average edge against fair value at the fill, and the markout,
which is how far the mid moved in our favour 10s, 60s, and 5 minutes
later. A reason whose markouts are negative is being picked off. Also
prints settled profit per timeframe from the positions table.
"""

import argparse
import os
import sqlite3
import sys
import time
from collections import defaultdict


def default_db() -> str:
    data_dir = os.environ.get("POLY_DATA_DIR") or os.environ.get("DATA_DIR") or "data"
    for name in ("gabagool.db", "gabagool_prod.db"):
        path = os.path.join(data_dir, name)
        if os.path.exists(path):
            return path
    return os.path.join(data_dir, "gabagool.db")


def timeframe_of(slug: str) -> str:
    parts = (slug or "").split("-")
    return parts[2] if len(parts) > 2 else "?"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("db", nargs="?", default=default_db())
    parser.add_argument("--days", type=float, default=1.0)
    args = parser.parse_args()
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    since = time.time() - args.days * 86400

    rows = conn.execute("SELECT * FROM ledger WHERE ts >= ? ORDER BY ts", (since,)).fetchall()
    groups = defaultdict(list)
    for row in rows:
        groups[(row["action"], row["reason"], row["timeframe"] or timeframe_of(row["slug"]))].append(row)

    print(f"Ledger {args.db}, last {args.days:g} day(s): {len(rows)} rows")
    print(f"{'action':6} {'reason':7} {'tf':4} {'n':>4} {'$':>8} {'edge':>7} {'mk10':>7} {'mk60':>7} {'mk300':>7}")
    for (action, reason, tf), items in sorted(groups.items()):
        sign = 1.0 if action == "BUY" else -1.0
        dollars = sum(r["price"] * r["shares"] for r in items)
        edges = [r["fair"] - r["price"] for r in items if r["fair"] is not None]
        if action == "SELL":
            edges = [-e for e in edges]

        def markout(column: str) -> str:
            moves = [
                sign * (r[column] - r["price"]) for r in items
                if r[column] is not None and r[column] >= 0 and r["price"] > 0
            ]
            return f"{sum(moves) / len(moves):+.3f}" if moves else "   -"

        edge = f"{sum(edges) / len(edges):+.3f}" if edges else "   -"
        print(
            f"{action:6} {reason:7} {tf:4} {len(items):>4} {dollars:>8.2f} {edge:>7} "
            f"{markout('mid_10'):>7} {markout('mid_60'):>7} {markout('mid_300'):>7}"
        )

    settled = conn.execute(
        "SELECT market_id, profit FROM settlements WHERE settled_at >= datetime(?, 'unixepoch')",
        (since,),
    ).fetchall() if _has_table(conn, "settlements") else []
    slugs = {
        row["market_id"]: row["slug"]
        for row in conn.execute("SELECT market_id, slug FROM positions").fetchall()
    }
    per_tf = defaultdict(lambda: [0, 0, 0.0])
    for row in settled:
        tf = timeframe_of(slugs.get(row["market_id"], ""))
        profit = float(row["profit"] or 0)
        per_tf[tf][0] += 1
        per_tf[tf][1] += 1 if profit > 0 else 0
        per_tf[tf][2] += profit
    if per_tf:
        print("\nSettled windows")
        for tf, (count, wins, profit) in sorted(per_tf.items()):
            print(f"  {tf:4} {count:>4} windows, {wins:>4} won, P&L ${profit:+.2f}")
    return 0


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    found = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    if not found:
        return False
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({name})")}
    return {"market_id", "profit", "settled_at"} <= columns


if __name__ == "__main__":
    sys.exit(main())
