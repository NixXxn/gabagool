#!/usr/bin/env python3
"""
Replay recorded books through the accumulate rules.

    python scripts/replay_books.py data/books/2026-12-15.jsonl.gz [--edge 0.04 --cap 10]

Every snapshot runs plan_sell/plan_buy as the live bot would and fills at
the recorded best price. The winner of a window is read from its last
snapshot: the side the model or the book prices at 90% or more. Windows
without a clear last snapshot are skipped. Prints P&L per timeframe and
reason, so a threshold can be tried on a day of data before it goes live.
"""

import argparse
import gzip
import json
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from strategies.accumulate import (  # noqa: E402
    AccumulateConfig, Holding, fee_per_share, plan_buy, plan_sell,
)
from strategies.gabagool_strategy import fee_rate_for_slug  # noqa: E402


def best(levels, lowest: bool):
    if not levels:
        return 0.0, 0.0
    price, size = (min if lowest else max)(levels, key=lambda row: row[0])
    return price, size


def winner_of(last: dict) -> str:
    fair = last.get("fair_up")
    yes_bid, _ = best(last["yes"]["bids"], False)
    no_bid, _ = best(last["no"]["bids"], False)
    if (fair is not None and fair >= 0.9) or yes_bid >= 0.9:
        return "YES"
    if (fair is not None and fair <= 0.1) or no_bid >= 0.9:
        return "NO"
    return ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("files", nargs="+")
    parser.add_argument("--edge", type=float, default=0.04)
    parser.add_argument("--cap", type=float, default=10.0)
    parser.add_argument("--budget", type=float, default=10.0, help="dollars per window")
    parser.add_argument("--max-combined", type=float, default=0.96)
    args = parser.parse_args()
    cfg = AccumulateConfig(
        max_combined_cost=args.max_combined, value_edge=args.edge, imbalance_cap=args.cap,
    )

    windows = defaultdict(list)
    for path in args.files:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                windows[row["market_id"]].append(row)

    totals = defaultdict(lambda: [0, 0.0])
    reasons = defaultdict(lambda: [0, 0.0])
    skipped = 0
    for market_id, snaps in windows.items():
        snaps.sort(key=lambda row: row["ts"])
        winner = winner_of(snaps[-1])
        if not winner:
            skipped += 1
            continue
        slug = snaps[0].get("slug") or ""
        tf = snaps[0].get("timeframe") or "?"
        rate = fee_rate_for_slug(slug)
        holding = Holding()
        cash = 0.0
        fills = []
        for snap in snaps:
            fair = snap.get("fair_up")
            end = snap.get("end")
            if fair is None or not end:
                continue
            left = end - snap["ts"]
            tops = {side: snap["yes" if side == "YES" else "no"] for side in ("YES", "NO")}
            bids = {side: best(tops[side]["bids"], False) for side in tops}
            asks = {side: best(tops[side]["asks"], True) for side in tops}
            sell = plan_sell(fair, {s: b[0] for s, b in bids.items()}, {s: b[1] for s, b in bids.items()}, holding)
            if sell:
                if sell.side == "YES":
                    avg = holding.avg("YES")
                    holding.yes_shares -= sell.shares
                    holding.yes_cost -= avg * sell.shares
                else:
                    avg = holding.avg("NO")
                    holding.no_shares -= sell.shares
                    holding.no_cost -= avg * sell.shares
                cash += sell.price * sell.shares
                fills.append((sell.reason, sell.price * sell.shares - avg * sell.shares))
                continue
            plan = plan_buy(
                fair, {s: a[0] for s, a in asks.items()}, {s: a[1] for s, a in asks.items()},
                holding, rate, left, max(0.0, args.budget - holding.spent), args.budget * 0.5, cfg,
            )
            if not plan:
                continue
            cost = plan.shares * (plan.price + fee_per_share(plan.price, rate))
            if plan.side == "YES":
                holding.yes_shares += plan.shares
                holding.yes_cost += cost
            else:
                holding.no_shares += plan.shares
                holding.no_cost += cost
            cash -= cost
            value = 1.0 if plan.side == winner else 0.0
            fills.append((plan.reason, plan.shares * value - cost))
        payout = holding.yes_shares if winner == "YES" else holding.no_shares
        pnl = cash + payout
        if fills:
            totals[tf][0] += 1
            totals[tf][1] += pnl
            for reason, value in fills:
                reasons[reason][0] += 1
                reasons[reason][1] += value

    print(f"{len(windows)} windows, {skipped} without a clear winner")
    for tf, (count, pnl) in sorted(totals.items()):
        print(f"  {tf:4} {count:>4} traded windows  P&L ${pnl:+.2f}")
    print("By reason (fill value at settlement minus cost)")
    for reason, (count, value) in sorted(reasons.items()):
        print(f"  {reason:7} {count:>5} fills  ${value:+.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
