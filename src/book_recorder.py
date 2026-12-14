"""
Order book snapshots for replay.

One gzip JSON line per market at most every `interval` seconds: the top
five levels of both books, the spot price, and the fair value. Files roll
over daily under <data_dir>/books/. `scripts/replay_books.py` reads them.
"""

import gzip
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

LEVELS = 5


def _top(levels: Any, reverse: bool) -> List[List[float]]:
    rows = []
    for level in levels or []:
        if isinstance(level, dict):
            price, size = float(level.get("price") or 0), float(level.get("size") or 0)
        else:
            price, size = float(level[0]), float(level[1])
        if price > 0 and size > 0:
            rows.append([price, size])
    rows.sort(key=lambda row: row[0], reverse=reverse)
    return rows[:LEVELS]


class BookRecorder:
    def __init__(self, data_dir: str, interval: float = 10.0):
        self.root = Path(data_dir) / "books"
        self.interval = interval
        self.logger = logging.getLogger("book_recorder")
        self._last: Dict[str, float] = {}
        self._failed = False

    def record(
        self,
        market: Any,
        yes_book: Dict[str, Any],
        no_book: Dict[str, Any],
        spot: Optional[float],
        fair_up: Optional[float],
        now: Optional[float] = None,
    ) -> bool:
        now = time.time() if now is None else now
        key = str(getattr(market, "id", ""))
        if now - self._last.get(key, 0.0) < self.interval:
            return False
        self._last[key] = now
        end = getattr(market, "end_date", None)
        row = {
            "ts": round(now, 3),
            "market_id": key,
            "slug": getattr(market, "slug", ""),
            "asset": getattr(market, "asset", ""),
            "timeframe": getattr(market, "timeframe", ""),
            "end": end.timestamp() if end is not None else None,
            "price_to_beat": getattr(market, "price_to_beat", 0) or None,
            "spot": spot,
            "fair_up": fair_up,
            "yes": {"bids": _top(yes_book.get("bids"), True), "asks": _top(yes_book.get("asks"), False)},
            "no": {"bids": _top(no_book.get("bids"), True), "asks": _top(no_book.get("asks"), False)},
        }
        day = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with gzip.open(self.root / f"{day}.jsonl.gz", "at", encoding="utf-8") as handle:
                handle.write(json.dumps(row, separators=(",", ":")) + "\n")
        except OSError as exc:
            if not self._failed:
                self.logger.warning("Book recording failed: %s", exc)
                self._failed = True
            return False
        return True
