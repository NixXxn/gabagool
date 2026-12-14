"""User-channel feed. A maker fill arrives here and the strategy hedges at once."""

import asyncio
import json
import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, List

logger = logging.getLogger("user_feed")

USER_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/user"


@dataclass
class MakerFill:
    """Cumulative shares matched on one of our resting orders."""

    order_id: str
    size_matched: float
    price: float


def maker_fills(message: Any) -> List[MakerFill]:
    """Order events whose size_matched moved above zero.

    A PLACEMENT with nothing matched is ignored. UPDATE and a cancel that
    already matched some shares both count, because size_matched is cumulative.
    """
    if isinstance(message, list):
        found: List[MakerFill] = []
        for item in message:
            found.extend(maker_fills(item))
        return found
    if not isinstance(message, dict):
        return []
    if str(message.get("event_type") or "") != "order":
        return []
    if str(message.get("type") or "").upper() == "PLACEMENT":
        return []
    matched = message.get("size_matched")
    if matched in (None, ""):
        return []
    size = float(matched)
    if size <= 0:
        return []
    order_id = str(message.get("id") or "")
    if not order_id:
        return []
    price = float(message.get("price") or 0)
    return [MakerFill(order_id, size, price)]


class UserFillFeed(threading.Thread):
    """Authenticated user stream. Calls `on_fill` from this thread."""

    def __init__(self, creds: Any, on_fill: Callable[[MakerFill], None], url: str = USER_WS):
        super().__init__(daemon=True, name="user-fills")
        self.creds = creds
        self.on_fill = on_fill
        self.url = url
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        try:
            asyncio.run(self._loop())
        except Exception as exc:
            logger.warning("User fill feed stopped: %s", exc)

    async def _loop(self) -> None:
        import websockets

        delay = 1
        while not self._stop.is_set():
            try:
                async with websockets.connect(self.url, open_timeout=5) as ws:
                    delay = 1
                    await ws.send(json.dumps({
                        "type": "user",
                        "auth": {
                            "apiKey": self.creds.api_key,
                            "secret": self.creds.secret,
                            "passphrase": self.creds.passphrase,
                        },
                    }))
                    pinger = asyncio.create_task(self._ping(ws))
                    try:
                        while not self._stop.is_set():
                            raw = await asyncio.wait_for(ws.recv(), timeout=30)
                            if raw == "PONG":
                                continue
                            self._ingest(json.loads(raw))
                    finally:
                        pinger.cancel()
            except Exception as exc:
                if self._stop.is_set():
                    return
                logger.warning("User fill feed reconnect in %ss: %s", delay, exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _ping(self, ws: Any) -> None:
        while True:
            await asyncio.sleep(10)
            await ws.send("PING")

    def _ingest(self, message: Any) -> None:
        for fill in maker_fills(message):
            try:
                self.on_fill(fill)
            except Exception as exc:
                logger.warning("Fill handler failed for %s: %s", fill.order_id[:10], exc)
