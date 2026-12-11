"""Polymarket NEX sandbox, off unless NEX_ENABLED is on.

Same CLOB routes as production, different host (Amoy, chain 80002).
Legacy signing and https://clob.polymarket.com are left alone when this is off.

Traps this module refuses to ignore:
- WS PLACEMENT is the ack. REST is the fallback after a short grace.
- post_orders is one flat HTTP call. EIP-712 signing is parallel, and a
  batch that cannot finish inside the taker hold is not sent.
- External price venues that miss the hold are refused.
- MATCHED shares are not sellable until CONFIRMED, and SELL also needs
  the conditional-token spender approval flag.
"""

import json
import logging
import os
import queue
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger("nex")

NEX_CLOB = "https://nex.preprod.defi.euw2.polymarket.sh"
NEX_WS = "wss://nex-ws.preprod.defi.euw2.polymarket.sh"
NEX_GAMMA = "https://gamma-api-preprod.polymarket.dev"
NEX_CHAIN = 80002
NEX_EXCHANGE = "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"
ZERO32 = "0x" + "00" * 32

# Dublin p50 feed age plus 15.4ms warm cancel (Dec 2026 race).
# NEX-L2, Deribit, and Binance Tokyo are the combined figures from that run.
VENUE_MS = {
    "nex-l2": 22.3,
    "deribit": 28.0,
    "kraken": 36.9,
    "bitstamp": 51.2,
    "coinbase": 68.7,
    "binance-tokyo": 128.5,
    "okx": 142.3,
}

# post_orders stayed ~19.5ms for 1..15 orders. Serial EIP-712 was ~4ms each.
WIRE_MS = 19.5
SIGN_MS = 4.0
POOL_SIZE = 30

_ON = {"1", "true", "yes", "on"}
_SIGN_POOL: Optional[ThreadPoolExecutor] = None

ORDER_TYPES = {
    "Order": [
        {"name": "salt", "type": "uint256"},
        {"name": "maker", "type": "address"},
        {"name": "signer", "type": "address"},
        {"name": "tokenId", "type": "uint256"},
        {"name": "makerAmount", "type": "uint256"},
        {"name": "takerAmount", "type": "uint256"},
        {"name": "side", "type": "uint8"},
        {"name": "signatureType", "type": "uint8"},
        {"name": "timestamp", "type": "uint256"},
        {"name": "metadata", "type": "bytes32"},
        {"name": "builder", "type": "bytes32"},
    ]
}


class SignBudgetError(Exception):
    """Signing plus the flat NEX post would miss the taker hold."""


class NexError(Exception):
    pass


def enabled() -> bool:
    raw = os.environ.get("NEX_ENABLED", "off").strip().lower()
    if raw in _ON:
        return True
    if raw in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"NEX_ENABLED must be on or off, got {raw!r}")


def _flag(name: str) -> bool:
    return os.environ.get(name, "off").strip().lower() in _ON


@dataclass(frozen=True)
class Settings:
    clob_url: str
    ws_url: str
    gamma_url: str
    chain_id: int
    exchange: str
    hold_ms: int
    spender_approved: bool
    gamma_id: str
    gamma_secret: str
    price_venue: str
    ack_grace_s: float
    ack_timeout_s: float

    def gamma_headers(self) -> Dict[str, str]:
        if not self.gamma_id or not self.gamma_secret:
            return {}
        return {
            "x-client-id": self.gamma_id,
            "x-client-secret": self.gamma_secret,
        }


def settings() -> Settings:
    hold = int(os.environ.get("NEX_TAKER_HOLD_MS", "100"))
    return Settings(
        clob_url=os.environ.get("NEX_CLOB_URL", NEX_CLOB).rstrip("/"),
        ws_url=os.environ.get("NEX_WS_URL", NEX_WS).rstrip("/"),
        gamma_url=os.environ.get("NEX_GAMMA_URL", NEX_GAMMA).rstrip("/"),
        chain_id=int(os.environ.get("NEX_CHAIN_ID", str(NEX_CHAIN))),
        exchange=os.environ.get("NEX_EXCHANGE", NEX_EXCHANGE),
        hold_ms=hold,
        spender_approved=_flag("NEX_CTF_SPENDER_APPROVED"),
        gamma_id=os.environ.get("GAMMA_CLIENT_ID", ""),
        gamma_secret=os.environ.get("GAMMA_CLIENT_SECRET", ""),
        price_venue=os.environ.get("NEX_PRICE_VENUE", "").strip().lower(),
        ack_grace_s=float(os.environ.get("NEX_WS_GRACE_MS", "5")) / 1000.0,
        ack_timeout_s=float(os.environ.get("NEX_ACK_TIMEOUT_MS", "1000")) / 1000.0,
    )


def taker_allowed(venue: str, hold_ms: int) -> tuple:
    key = venue.strip().lower()
    ms = VENUE_MS.get(key)
    if ms is None:
        return False, f"unknown price venue {venue!r}"
    if ms > hold_ms:
        return False, f"{key} {ms:.1f}ms exceeds NEX taker hold {hold_ms}ms"
    return True, ""


def gate_report(hold_ms: int) -> str:
    parts = []
    for name, ms in VENUE_MS.items():
        mark = "ok" if ms <= hold_ms else "BLOCKED"
        parts.append(f"{name} {ms:.1f}ms {mark}")
    return ", ".join(parts)


def snapshot() -> Dict[str, Any]:
    try:
        on = enabled()
    except ValueError as exc:
        return {"nex": "invalid", "error": str(exc)}
    if not on:
        return {"nex": "off"}
    cfg = settings()
    return {
        "nex": "on",
        "hold_ms": cfg.hold_ms,
        "chain_id": cfg.chain_id,
        "clob": cfg.clob_url,
        "sell_locked": not cfg.spender_approved,
        "blocked_venues": [n for n, ms in VENUE_MS.items() if ms > cfg.hold_ms],
    }


def _hex(value: Any) -> str:
    raw = value.hex()
    return raw[2:] if raw.startswith("0x") else raw


def shares_of(value: Any) -> float:
    # shortcut: digit strings longer than 6 are 6-decimal fixed math.
    if value is None or value == "":
        return 0.0
    if isinstance(value, str) and value.isdigit() and len(value) > 6:
        return int(value) / 1_000_000
    return float(value)


class Inventory:
    """Off-chain MATCHED is not inventory you can sell."""

    def __init__(self, spender_approved: bool):
        self.spender_approved = spender_approved
        self.lots: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def apply(self, msg: Dict[str, Any]) -> None:
        status = str(msg.get("status") or "").upper()
        if status not in {"MATCHED", "CONFIRMED", "FAILED"}:
            return
        tid = str(msg.get("id") or msg.get("trade_id") or msg.get("tradeID") or "")
        if not tid:
            return
        with self._lock:
            prev = self.lots.get(tid)
            if prev and prev["status"] in {"CONFIRMED", "FAILED"} and status == "MATCHED":
                return
            token = str(
                msg.get("asset_id")
                or msg.get("assetId")
                or msg.get("token_id")
                or (prev["token_id"] if prev else "")
            )
            size = shares_of(msg.get("size")) if "size" in msg else (prev["size"] if prev else 0.0)
            tx = str(
                msg.get("transaction_hash")
                or msg.get("transactionHash")
                or (prev["tx"] if prev else "")
            )
            self.lots[tid] = {
                "token_id": token,
                "size": size,
                "status": status,
                "tx": tx,
            }

    def confirmed(self, token_id: str) -> float:
        with self._lock:
            return sum(
                lot["size"]
                for lot in self.lots.values()
                if lot["token_id"] == token_id and lot["status"] == "CONFIRMED"
            )

    def sellable(self, token_id: str, size: float) -> tuple:
        if not self.spender_approved:
            return False, (
                "SELL blocked: set NEX_CTF_SPENDER_APPROVED=on only after the "
                "conditional-token spender approval is on-chain"
            )
        have = self.confirmed(token_id)
        if have + 1e-9 < size:
            return False, (
                f"SELL blocked: {have:.4f} CONFIRMED {token_id[:12]}, need {size:.4f}. "
                "MATCHED shares stay unsellable until the settlement receipt"
            )
        return True, ""


class OrderLatch:
    """WS push wins. A REST body does not count as the ack."""

    def __init__(self):
        self.by_key: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def push_ws(self, msg: Dict[str, Any]) -> None:
        keys = []
        for field in ("id", "order_id", "orderID", "salt"):
            value = msg.get(field)
            if value not in (None, ""):
                keys.append(str(value))
        if not keys:
            return
        with self._lock:
            for key in keys:
                self.by_key[key] = msg

    def ready(self, key_groups: Sequence[Sequence[str]]) -> bool:
        with self._lock:
            return all(any(k in self.by_key for k in group) for group in key_groups)

    def get(self, keys: Sequence[str]) -> Optional[Dict[str, Any]]:
        with self._lock:
            for key in keys:
                if key in self.by_key:
                    return self.by_key[key]
        return None


def _sign_pool() -> ThreadPoolExecutor:
    global _SIGN_POOL
    if _SIGN_POOL is None:
        # shortcut: thread pool, not a Rust signer. Upgrade when a 15-order
        # sign p50 exceeds hold_ms - 19.5ms (serial Python is ~4ms/order).
        _SIGN_POOL = ThreadPoolExecutor(max_workers=15, thread_name_prefix="nex-sign")
    return _SIGN_POOL


def warm_signer() -> None:
    list(_sign_pool().map(lambda n: n, range(4)))


def sign_batch(
    orders: Sequence[Any],
    sign_one: Callable[[Any], Dict[str, Any]],
    hold_ms: int,
    wire_ms: float = WIRE_MS,
) -> List[Dict[str, Any]]:
    if not orders:
        return []
    if len(orders) > 15:
        raise NexError("NEX post_orders accepts at most 15 orders")
    started = time.perf_counter()
    if len(orders) == 1:
        signed = [sign_one(orders[0])]
    else:
        signed = list(_sign_pool().map(sign_one, orders))
    elapsed_ms = (time.perf_counter() - started) * 1000
    if elapsed_ms + wire_ms > hold_ms:
        raise SignBudgetError(
            f"signing {elapsed_ms:.1f}ms + wire {wire_ms:.1f}ms exceeds {hold_ms}ms taker hold"
        )
    return signed


def sign_v2(signer: Any, order: Dict[str, Any], cfg: Settings) -> Dict[str, Any]:
    """EOA V2 order. Deposit-wallet TypedDataSign is not implemented."""
    from eth_account.messages import encode_typed_data
    from eth_utils import to_checksum_address

    side = order["side"].upper()
    if side not in {"BUY", "SELL"}:
        raise NexError(f"invalid side {side}")
    price = float(order["price"])
    size = float(order["size"])
    if not 0 < price <= 1 or size <= 0:
        raise NexError(f"invalid price/size {price} {size}")
    collateral = int(round(size * price * 1_000_000))
    share_units = int(round(size * 1_000_000))
    if side == "BUY":
        maker_amount, taker_amount = collateral, share_units
    else:
        maker_amount, taker_amount = share_units, collateral
    # JSON numbers above 2^53 round-trip and break the signature.
    salt = secrets.randbits(48)
    ts_ms = int(time.time() * 1000)
    maker = to_checksum_address(signer.address)
    message = {
        "salt": salt,
        "maker": maker,
        "signer": maker,
        "tokenId": int(order["token_id"]),
        "makerAmount": maker_amount,
        "takerAmount": taker_amount,
        "side": 0 if side == "BUY" else 1,
        "signatureType": 0,
        "timestamp": ts_ms,
        "metadata": ZERO32,
        "builder": ZERO32,
    }
    signable = encode_typed_data(
        domain_data={
            "name": "Polymarket CTF Exchange",
            "version": "3",
            "chainId": cfg.chain_id,
            "verifyingContract": to_checksum_address(cfg.exchange),
        },
        message_types=ORDER_TYPES,
        message_data=message,
    )
    signed = signer.wallet.sign_message(signable)
    order_id = "0x" + _hex(signed.message_hash)
    wire = {
        "deferExec": False,
        "order": {
            "builder": ZERO32,
            "expiration": "0",
            "maker": maker,
            "makerAmount": str(maker_amount),
            "metadata": ZERO32,
            "salt": salt,
            "side": side,
            "signature": "0x" + _hex(signed.signature),
            "signatureType": 0,
            "signer": maker,
            "takerAmount": str(taker_amount),
            "timestamp": str(ts_ms),
            "tokenId": str(order["token_id"]),
        },
        "orderType": order.get("order_type") or "GTC",
        "owner": order.get("owner") or "",
    }
    return {"orderID": order_id, "salt": str(salt), "wire": wire}


class HotPoster(threading.Thread):
    """One thread, one keep-alive session. Orders never hop threads."""

    def __init__(self, clob: Any, warm: bool = True):
        super().__init__(daemon=True, name="nex-http")
        self.clob = clob
        self.do_warm = warm
        self.q: "queue.Queue" = queue.Queue()
        self._start_lock = threading.Lock()
        self._running = False

    def ensure(self) -> None:
        with self._start_lock:
            if not self._running:
                self.start()
                self._running = True

    def run(self) -> None:
        if self.do_warm:
            try:
                self.clob._request("GET", "/health", retry_count=1)
            except Exception as exc:
                logger.warning("NEX keepalive warm-up failed: %s", exc)
        while True:
            item = self.q.get()
            if item is None:
                return
            fn, slot = item
            try:
                slot["result"] = fn()
            except Exception as exc:
                slot["error"] = exc
            finally:
                slot["done"].set()

    def call(self, fn: Callable[[], Any]) -> Dict[str, Any]:
        self.ensure()
        slot: Dict[str, Any] = {"done": threading.Event()}
        self.q.put((fn, slot))
        return slot


class UserFeed(threading.Thread):
    def __init__(self, url: str, creds: Any, latch: OrderLatch, inventory: Inventory):
        super().__init__(daemon=True, name="nex-user")
        self.url = url if url.endswith("/ws/user") else url + "/ws/user"
        self.creds = creds
        self.latch = latch
        self.inventory = inventory
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        try:
            import asyncio
            asyncio.run(self._loop())
        except Exception as exc:
            logger.warning("NEX user feed stopped: %s", exc)

    async def _loop(self) -> None:
        import asyncio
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
                logger.warning("NEX user feed reconnect in %ss: %s", delay, exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _ping(self, ws: Any) -> None:
        import asyncio
        while True:
            await asyncio.sleep(10)
            await ws.send("PING")

    def _ingest(self, msg: Any) -> None:
        if isinstance(msg, list):
            for item in msg:
                self._ingest(item)
            return
        if not isinstance(msg, dict):
            return
        self.latch.push_ws(msg)
        self.inventory.apply(msg)


class Engine:
    def __init__(self, bot: Any, cfg: Settings, warm: bool = True):
        self.bot = bot
        self.cfg = cfg
        self.latch = OrderLatch()
        self.inventory = Inventory(cfg.spender_approved)
        self.poster = HotPoster(bot.clob, warm=warm)
        self.feed: Optional[UserFeed] = None

    def precheck(self, orders: Sequence[Dict[str, Any]], venue: Optional[str]) -> Optional[List[None]]:
        venue = venue or self.cfg.price_venue
        if venue:
            ok, reason = taker_allowed(venue, self.cfg.hold_ms)
            if not ok:
                logger.warning(reason)
                return [None] * len(orders)
        for order in orders:
            if str(order.get("side", "BUY")).upper() != "SELL":
                continue
            ok, reason = self.inventory.sellable(str(order["token_id"]), float(order["size"]))
            if not ok:
                logger.warning(reason)
                return [None] * len(orders)
        return None

    def dispatch(
        self,
        orders: Sequence[Dict[str, Any]],
        venue: Optional[str] = None,
        dry_run: bool = False,
    ) -> List[Optional[Dict[str, Any]]]:
        blocked = self.precheck(orders, venue)
        if blocked is not None:
            return blocked
        if dry_run:
            return [
                {
                    "orderID": "dry_run_" + str(order["token_id"])[:8],
                    "status": "SIMULATED",
                    "source": "dry_run",
                    "sellable": False,
                }
                for order in orders
            ]
        return self.submit(orders)

    def submit(
        self,
        orders: Sequence[Dict[str, Any]],
        sign_one: Optional[Callable] = None,
        post: Optional[Callable] = None,
    ) -> List[Optional[Dict[str, Any]]]:
        owner = ""
        creds = getattr(self.bot.clob, "api_creds", None)
        if creds is not None and creds.is_valid():
            owner = creds.api_key
        prepared = []
        for order in orders:
            item = dict(order)
            item.setdefault("owner", owner)
            prepared.append(item)
        if not owner:
            raise NexError("NEX post needs API credentials; connect() first")
        signer = sign_one or (lambda order: sign_v2(self.bot.signer, order, self.cfg))
        signed = sign_batch(prepared, signer, self.cfg.hold_ms)
        wires = [row["wire"] for row in signed]
        send = (lambda: post(wires)) if post is not None else (lambda: self._post(wires))
        slot = self.poster.call(send)
        return self._wait(signed, slot)

    def _post(self, entries: List[Dict[str, Any]]) -> Any:
        raw = json.dumps(entries, separators=(",", ":"))
        headers = self.bot.clob._build_headers("POST", "/orders", raw)
        headers["Content-Type"] = "application/json"
        response = self.bot.clob.session.post(
            f"{self.bot.clob.base_url}/orders",
            data=raw.encode(),
            headers=headers,
            timeout=self.bot.clob.timeout,
        )
        response.raise_for_status()
        return response.json() if response.text else []

    def _wait(self, signed: List[Dict[str, Any]], slot: Dict[str, Any]) -> List[Optional[Dict[str, Any]]]:
        groups = [(row["salt"], row["orderID"]) for row in signed]
        deadline = time.monotonic() + self.cfg.ack_timeout_s
        while time.monotonic() < deadline:
            if self.latch.ready(groups):
                logger.info("NEX ack from user-feed push")
                return self._from_ws(signed)
            if slot["done"].is_set():
                grace_end = time.monotonic() + self.cfg.ack_grace_s
                while time.monotonic() < grace_end:
                    if self.latch.ready(groups):
                        logger.info("NEX ack from user-feed push")
                        return self._from_ws(signed)
                    time.sleep(0.0005)
                if slot.get("error"):
                    raise slot["error"]
                logger.info("NEX ack from REST; user feed had no matching push")
                return self._from_rest(signed, slot.get("result"))
            time.sleep(0.0005)
        if slot["done"].is_set() and not slot.get("error"):
            return self._from_rest(signed, slot.get("result"))
        raise TimeoutError("NEX ack timed out with no WS push and no REST ack")

    def _from_ws(self, signed: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        rows = []
        for row in signed:
            msg = self.latch.get((row["salt"], row["orderID"])) or {}
            rows.append({
                "orderID": str(msg.get("id") or msg.get("orderID") or row["orderID"]),
                "status": str(msg.get("status") or "live"),
                "source": "ws",
                "sellable": False,
                "success": True,
            })
        return rows

    def _from_rest(self, signed: List[Dict[str, Any]], payload: Any) -> List[Optional[Dict[str, Any]]]:
        rows = payload if isinstance(payload, list) else [payload or {}]
        out: List[Optional[Dict[str, Any]]] = []
        for i, row in enumerate(signed):
            body = rows[i] if i < len(rows) and isinstance(rows[i], dict) else {}
            if body.get("success") is False or body.get("errorMsg"):
                logger.error("NEX order rejected: %s", body.get("errorMsg") or body)
                out.append(None)
                continue
            out.append({
                "orderID": body.get("orderID") or row["orderID"],
                "status": body.get("status") or "",
                "source": "rest",
                "sellable": False,
                "success": True,
                "errorMsg": "",
            })
        return out

    def start_feed(self) -> None:
        if self.feed is not None:
            return
        creds = getattr(self.bot.clob, "api_creds", None)
        if creds is None or not creds.is_valid():
            logger.warning(
                "NEX user feed not started (no API credentials); "
                "acks will fall back to REST"
            )
            return
        self.feed = UserFeed(self.cfg.ws_url, creds, self.latch, self.inventory)
        self.feed.start()


def discover_markets(assets: Sequence[str]) -> list:
    """Sandbox Gamma only. Never falls back to production token ids."""
    if not enabled():
        return []
    cfg = settings()
    if not cfg.gamma_id or not cfg.gamma_secret:
        logger.warning(
            "NEX discovery needs GAMMA_CLIENT_ID and GAMMA_CLIENT_SECRET; "
            "not using production Gamma"
        )
        return []
    from .gamma_client import GammaClient

    client = GammaClient()
    response = client.session.get(
        f"{client.host}/markets",
        params={"closed": "false", "limit": 50},
        headers=client.extra_headers,
        timeout=client.timeout,
    )
    response.raise_for_status()
    payload = response.json()
    raw_markets = payload.get("markets") if isinstance(payload, dict) else payload
    if isinstance(payload, dict) and raw_markets is None:
        raw_markets = payload.get("data") or []
    wanted = {asset.lower() for asset in assets}
    found = []
    for item in raw_markets or []:
        if not isinstance(item, dict):
            continue
        blob = " ".join(
            str(item.get(key) or "") for key in ("question", "slug", "description")
        ).lower()
        if wanted and not any(asset in blob for asset in wanted):
            continue
        item = _normalize_outcomes(item)
        market = client.parse_market(item)
        if market.yes_token_id and market.no_token_id:
            found.append(market)
    logger.info("NEX gamma returned %d markets", len(found))
    return found


def _normalize_outcomes(item: Dict[str, Any]) -> Dict[str, Any]:
    outcomes = item.get("outcomes")
    if not isinstance(outcomes, dict):
        return item
    def position(side: str) -> str:
        node = outcomes.get(side) or {}
        return str(node.get("positionId") or node.get("position_id") or "")
    yes, no = position("yes"), position("no")
    if not yes or not no:
        return item
    copied = dict(item)
    copied["clobTokenIds"] = json.dumps([yes, no])
    copied["outcomes"] = ["Yes", "No"]
    return copied


def attach(bot: Any, config: Any) -> Engine:
    sig = os.environ.get("NEX_SIGNATURE_TYPE", "0").strip()
    if sig != "0":
        raise NexError(
            "NEX sandbox signs EOA orders only (signature type 0). "
            "Safe, proxy, and deposit-wallet TypedDataSign are not in this build."
        )
    cfg = settings()
    amoy_rpc = os.environ.get("AMOY_RPC_URL", "")
    if amoy_rpc:
        config.rpc_url = amoy_rpc
    elif "amoy" not in config.rpc_url.lower():
        logger.warning(
            "NEX settles on Polygon Amoy (80002). Set AMOY_RPC_URL; %s will not see sandbox receipts",
            config.rpc_url,
        )
    bot.clob.base_url = cfg.clob_url
    bot.clob.host = cfg.clob_url
    bot.clob.chain_id = cfg.chain_id
    bot.clob.signature_type = 0
    bot.clob.pool_size = POOL_SIZE
    bot.signer.auth_domain = {**bot.signer.DOMAIN, "chainId": cfg.chain_id}
    if getattr(bot, "gamma", None) is not None:
        bot.gamma.base_url = cfg.gamma_url
    bot.config.clob_api_url = cfg.clob_url
    bot.config.chain_id = cfg.chain_id
    engine = Engine(bot, cfg)
    bot.nex = engine

    def place_orders(orders, venue=None):
        try:
            return engine.dispatch(orders, venue=venue, dry_run=bot.config.dry_run)
        except (SignBudgetError, NexError, TimeoutError) as exc:
            logger.error("NEX batch not sent: %s", exc)
            return [None] * len(orders)

    def place_order(token_id, price, size, side="BUY", order_type="GTC", venue=None):
        rows = place_orders(
            [{
                "token_id": token_id,
                "price": price,
                "size": size,
                "side": side,
                "order_type": order_type,
            }],
            venue=venue,
        )
        return rows[0] if rows else None

    bot.place_orders = place_orders
    bot.place_order = place_order

    original_connect = bot.connect

    def connect() -> bool:
        engine.poster.ensure()
        ok = original_connect()
        if ok and not bot.config.dry_run:
            engine.start_feed()
        return ok

    bot.connect = connect
    warm_signer()
    logger.info(
        "NEX on: %s chain=%s hold=%sms pool=%s signer=EOA",
        cfg.clob_url, cfg.chain_id, cfg.hold_ms, POOL_SIZE,
    )
    logger.info("NEX venue gate @ %sms: %s", cfg.hold_ms, gate_report(cfg.hold_ms))
    logger.info(
        "NEX box is eu-west-2 (London). A Coolify region outside that zone pays the geography tax"
    )
    if cfg.spender_approved:
        logger.info("NEX SELL allowed only for CONFIRMED shares")
    else:
        logger.info("NEX SELL locked until CONFIRMED and NEX_CTF_SPENDER_APPROVED=on")
    logger.info(
        "NEX maker is EOA %s; Safe/Proxy wallets are not the sandbox maker",
        bot.signer.address,
    )
    return engine
