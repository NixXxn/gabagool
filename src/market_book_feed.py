"""
CLOB market-channel order books with receive timestamps.

Used by live adaptive hedging and the shadow engine. Quotes older than
`max_age_ms` are treated as stale by callers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any, Dict, Iterable, Optional, Set, Tuple

logger = logging.getLogger("market_book_feed")

MARKET_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


def _normalize_book(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Turn a WS book payload into {bids: [{price,size}], asks: [...]}."""
    def levels(key_bids: str, key_asks: str) -> Dict[str, Any]:
        bids, asks = [], []
        for row in payload.get(key_bids) or payload.get("buys") or []:
            if isinstance(row, dict):
                price, size = float(row.get("price") or 0), float(row.get("size") or 0)
            else:
                price, size = float(row[0]), float(row[1])
            if price > 0 and size > 0:
                bids.append({"price": str(price), "size": str(size)})
        for row in payload.get(key_asks) or payload.get("sells") or []:
            if isinstance(row, dict):
                price, size = float(row.get("price") or 0), float(row.get("size") or 0)
            else:
                price, size = float(row[0]), float(row[1])
            if price > 0 and size > 0:
                asks.append({"price": str(price), "size": str(size)})
        return {"bids": bids, "asks": asks}

    if "bids" in payload or "asks" in payload:
        return levels("bids", "asks")
    return levels("buys", "sells")


def _apply_price_change(book: Dict[str, Any], change: Dict[str, Any]) -> Dict[str, Any]:
    """Merge a price_change event into a cached book (best-effort)."""
    side = str(change.get("side") or "").upper()
    price = float(change.get("price") or 0)
    size = float(change.get("size") or change.get("new_size") or 0)
    if price <= 0 or side not in {"BUY", "SELL"}:
        return book
    key = "bids" if side == "BUY" else "asks"
    rows = [
        {"price": str(p), "size": str(s)}
        for p, s in (
            (float(r["price"]), float(r["size"])) for r in book.get(key) or []
        )
        if abs(p - price) > 1e-12
    ]
    if size > 0:
        rows.append({"price": str(price), "size": str(size)})
    book = dict(book)
    book[key] = rows
    return book


class MarketBookFeed:
    """Background market WS. Thread-safe reads of (book, recv_ts)."""

    def __init__(self, url: str = MARKET_WS):
        self.url = url
        self._books: Dict[str, Dict[str, Any]] = {}
        self._recv: Dict[str, float] = {}
        self._want: Set[str] = set()
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._dirty = threading.Event()
        self.connected = False
        self.last_error = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="market-book-feed", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._dirty.set()

    def subscribe(self, token_ids: Iterable[str]) -> None:
        tokens = {str(t) for t in token_ids if t}
        if not tokens:
            return
        with self._lock:
            before = set(self._want)
            self._want |= tokens
            changed = self._want != before
        if changed:
            self._dirty.set()

    def unsubscribe(self, token_ids: Iterable[str]) -> None:
        tokens = {str(t) for t in token_ids if t}
        with self._lock:
            self._want -= tokens
            for token in tokens:
                self._books.pop(token, None)
                self._recv.pop(token, None)
        self._dirty.set()

    def book(self, token_id: str) -> Tuple[Optional[Dict[str, Any]], Optional[float]]:
        with self._lock:
            token = str(token_id)
            snap = self._books.get(token)
            ts = self._recv.get(token)
            if snap is None:
                return None, None
            return {
                "bids": [dict(r) for r in snap.get("bids") or []],
                "asks": [dict(r) for r in snap.get("asks") or []],
            }, ts

    def age_ms(self, token_id: str, now: Optional[float] = None) -> Optional[float]:
        now = time.time() if now is None else now
        with self._lock:
            ts = self._recv.get(str(token_id))
        if ts is None:
            return None
        return (now - ts) * 1000.0

    def _store(self, token_id: str, book: Dict[str, Any]) -> None:
        with self._lock:
            self._books[str(token_id)] = book
            self._recv[str(token_id)] = time.time()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                asyncio.run(self._session())
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)[:200]
                text = str(exc).lower()
                # CLOB closes the market channel when every subscribed token has
                # resolved. Drop those ids so the next scan re-subscribes only
                # live windows instead of reconnecting into the same dead set.
                if "all subscribed assets resolved" in text:
                    with self._lock:
                        dead = list(self._want)
                        self._want.clear()
                        for token in dead:
                            self._books.pop(token, None)
                            self._recv.pop(token, None)
                    logger.info(
                        "Market book feed: subscribed assets resolved (%d); waiting for live resubscribe",
                        len(dead),
                    )
                else:
                    logger.warning("Market book feed restarting: %s", exc)
            if self._stop.wait(2.0):
                break

    async def _session(self) -> None:
        import websockets

        async with websockets.connect(self.url, open_timeout=10, ping_interval=20) as ws:
            self.connected = True
            self.last_error = ""
            logger.info("Market book feed connected")
            subscribed: Set[str] = set()
            while not self._stop.is_set():
                with self._lock:
                    want = set(self._want)
                if want != subscribed:
                    # Resubscribe the full set; the CLOB replaces interest on this channel.
                    msg = {"assets_ids": sorted(want), "type": "market"}
                    await ws.send(json.dumps(msg))
                    subscribed = want
                    self._dirty.clear()
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    if self._dirty.is_set():
                        continue
                    continue
                self._handle(raw)

    def _handle(self, raw: Any) -> None:
        try:
            payload = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return
        if isinstance(payload, list):
            for item in payload:
                self._handle_one(item)
            return
        self._handle_one(payload)

    def _handle_one(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        event = str(payload.get("event_type") or payload.get("type") or "").lower()
        token = str(
            payload.get("asset_id")
            or payload.get("market")
            or payload.get("asset")
            or ""
        )
        if event in {"book", "orderbook", "agg_orderbook"} or (
            "bids" in payload and "asks" in payload and token
        ):
            if not token:
                return
            self._store(token, _normalize_book(payload))
            return
        if event in {"price_change", "price_changes"}:
            changes = payload.get("price_changes") or payload.get("changes") or [payload]
            if not isinstance(changes, list):
                changes = [changes]
            for change in changes:
                if not isinstance(change, dict):
                    continue
                tid = str(change.get("asset_id") or token or "")
                if not tid:
                    continue
                with self._lock:
                    current = self._books.get(tid) or {"bids": [], "asks": []}
                    updated = _apply_price_change(current, change)
                self._store(tid, updated)
