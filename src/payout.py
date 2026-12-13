#!/usr/bin/env python3
"""
Auto payout.

When spendable pUSD reaches a new rung on 150, 200, 250, ... the bot
sends 20% of that spendable balance once. A jump from $100 to $320
closes every rung through 300 in that single payment, so a deposit
does not fire 150, 200, 250, and 300 as four separate 20% sends.
The rung is stored in sqlite. A failed send can be tried again; a
confirmed one cannot.

Live trading skips new entries while a rung is due, while that payout
is still on the relayer, and for one more check after it confirms, so
the next pair is sized off the post-payout balance. Dry-run only logs
the would-be payment. It does not pause and it does not record a rung.

pUSD sits in the deposit wallet. The EOA signs a DepositWallet batch
and the Polymarket relayer submits the pUSD transfer. That needs the
builder API key, secret, and passphrase plus POLY_PAYOUT_ADDRESS.
"""

import base64
import hashlib
import hmac
import json
import logging
import time
from decimal import Decimal, ROUND_DOWN
from typing import Any, Dict, Optional

import requests
from eth_abi import encode as abi_encode
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address

from .config import get_env


PAYOUT_START = 150
PAYOUT_STEP = 50
PAYOUT_RATE = Decimal("0.20")
USDC_DECIMALS = Decimal(10**6)

RELAYER_URL = "https://relayer-v2.polymarket.com"
FACTORY = to_checksum_address("0x00000000000Fb5C9ADea0298D729A0CB3823Cc07")
PUSD = to_checksum_address("0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB")
TRANSFER_SELECTOR = keccak(text="transfer(address,uint256)")[:4]

CONFIRMED = {"STATE_CONFIRMED", "CONFIRMED"}
FAILED = {"STATE_FAILED", "STATE_INVALID", "FAILED", "INVALID"}

_BATCH_TYPES = {
    "Call": [
        {"name": "target", "type": "address"},
        {"name": "value", "type": "uint256"},
        {"name": "data", "type": "bytes"},
    ],
    "Batch": [
        {"name": "wallet", "type": "address"},
        {"name": "nonce", "type": "uint256"},
        {"name": "deadline", "type": "uint256"},
        {"name": "calls", "type": "Call[]"},
    ],
}


def highest_reached(balance: float) -> int:
    """Greatest rung at or below the balance. 0 when still under $150."""
    whole = int(Decimal(str(balance)).to_integral_value(rounding=ROUND_DOWN))
    if whole < PAYOUT_START:
        return 0
    steps = (whole - PAYOUT_START) // PAYOUT_STEP
    return PAYOUT_START + steps * PAYOUT_STEP


def due_tier(balance: float, high_water: int) -> int:
    """Rung a payout would close, or 0 when nothing new is due."""
    reached = highest_reached(balance)
    if reached > high_water:
        return reached
    return 0


def payout_units(balance: float) -> int:
    """20% of the balance, in pUSD base units (6 decimals), rounded down."""
    units = (Decimal(str(balance)) * PAYOUT_RATE * USDC_DECIMALS)
    return int(units.to_integral_value(rounding=ROUND_DOWN))


def balance_units(balance: float) -> int:
    units = Decimal(str(balance)) * USDC_DECIMALS
    return int(units.to_integral_value(rounding=ROUND_DOWN))


def transfer_calldata(to: str, units: int) -> str:
    """ABI encoding of pUSD.transfer(to, units)."""
    raw = TRANSFER_SELECTOR + abi_encode(
        ["address", "uint256"],
        [to_checksum_address(to), int(units)],
    )
    return "0x" + raw.hex()


def sign_batch(wallet, chain_id: int, deposit_wallet: str, nonce: int, deadline: int, calldata: str) -> str:
    """Plain EIP-712 Batch signature. The deposit wallet does not use the order wrap."""
    deposit_wallet = to_checksum_address(deposit_wallet)
    signable = encode_typed_data(
        domain_data={
            "name": "DepositWallet",
            "version": "1",
            "chainId": int(chain_id),
            "verifyingContract": deposit_wallet,
        },
        message_types=_BATCH_TYPES,
        message_data={
            "wallet": deposit_wallet,
            "nonce": int(nonce),
            "deadline": int(deadline),
            "calls": [{
                "target": PUSD,
                "value": 0,
                "data": bytes.fromhex(calldata[2:]),
            }],
        },
    )
    signature = wallet.sign_message(signable).signature.hex()
    if not signature.startswith("0x"):
        signature = "0x" + signature
    return signature


def _tx_view(payload: Any) -> Dict[str, Any]:
    if isinstance(payload, list):
        payload = payload[0] if payload else {}
    if not isinstance(payload, dict):
        return {}
    nested = payload.get("data")
    if isinstance(nested, dict):
        return nested
    return payload


def _state(tx: Dict[str, Any]) -> str:
    return str(tx.get("state") or tx.get("status") or "").upper()


def _tx_id(tx: Dict[str, Any]) -> str:
    return str(
        tx.get("transactionID")
        or tx.get("transactionId")
        or tx.get("transaction_id")
        or ""
    )


def _tx_hash(tx: Dict[str, Any]) -> str:
    return str(tx.get("transactionHash") or tx.get("transaction_hash") or "")


class PayoutError(Exception):
    """The payout could not be sent. The rung stays unpaid."""


class PayoutService:
    """Checks the ladder once per trading loop."""

    def __init__(self, bot, db, dry_run: bool = False):
        self.bot = bot
        self.db = db
        self.dry_run = dry_run
        self.logger = logging.getLogger("payout")
        self._notes = set()
        # One extra entry skip after a live payout confirms.
        self._settle_scans = 0

    def blocks_entries(self) -> bool:
        """
        True when this loop must not open new pairs.

        Live mode pauses while a rung is due, while the relayer payout
        is pending, and for one check after it confirms. An unset
        payout address leaves trading alone. Dry-run does not pause.
        """
        if self._entry_pause_reason():
            self._once(
                "pause",
                "info",
                "Trading paused for payout; skipping new entries",
            )
            return True
        self._notes.discard("pause")
        return False

    def _entry_pause_reason(self) -> str:
        if self.dry_run:
            return ""
        raw = get_env("PAYOUT_ADDRESS").strip()
        if not raw:
            return ""
        try:
            to_checksum_address(raw)
        except Exception:
            return ""
        if self.db.payout_pending() is not None:
            return "pending"
        if self._settle_scans > 0:
            self._settle_scans -= 1
            return "settling"
        balance = float(self.bot.available_collateral())
        if due_tier(balance, self.db.payout_high_water()):
            return "due"
        return ""

    def tick(self) -> None:
        try:
            self._tick()
        except Exception as exc:
            self.logger.error("Auto payout failed: %s", exc)

    def _tick(self) -> None:
        address = get_env("PAYOUT_ADDRESS").strip()
        if not address:
            self._once("off", "info", "Auto payout off (POLY_PAYOUT_ADDRESS unset)")
            return
        try:
            address = to_checksum_address(address)
        except Exception:
            self._once("bad-address", "error", "POLY_PAYOUT_ADDRESS is not a valid address")
            return

        pending = self.db.payout_pending()
        if pending is not None:
            self._poll(pending)
            return

        balance = float(self.bot.available_collateral())
        tier = due_tier(balance, self.db.payout_high_water())
        if not tier:
            return
        units = payout_units(balance)
        if units <= 0 or units >= balance_units(balance):
            return

        if self.dry_run:
            self._once(
                f"dry-{tier}",
                "info",
                "Dry run: would pay $%.2f (20%% of $%.2f) and close tiers through %d",
                units / 1e6,
                balance,
                tier,
            )
            return

        if not self._builder_ready():
            self._once(
                "builder",
                "warning",
                "Auto payout needs POLY_BUILDER_API_KEY, POLY_BUILDER_API_SECRET, "
                "and POLY_BUILDER_API_PASSPHRASE to send pUSD from the deposit wallet",
            )
            return

        self._send(address, tier, units, balance)

    def _send(self, address: str, tier: int, units: int, balance: float) -> None:
        signer = self.bot.signer
        deposit_wallet = to_checksum_address(self.bot.config.safe_address)
        nonce_payload = _tx_view(self._request(
            "GET",
            "/v1/account/transactions/params",
            params={"address": signer.address, "type": "WALLET"},
        ))
        nonce = nonce_payload.get("nonce")
        if nonce is None or str(nonce) == "":
            raise PayoutError("relayer returned no wallet nonce")

        deadline = int(time.time()) + 240
        calldata = transfer_calldata(address, units)
        signature = sign_batch(
            signer.wallet,
            signer.chain_id,
            deposit_wallet,
            int(nonce),
            deadline,
            calldata,
        )
        payload = {
            "type": "WALLET",
            "from": signer.address,
            "to": FACTORY,
            "nonce": str(nonce),
            "signature": signature,
            "metadata": f"payout tier {tier}",
            "depositWalletParams": {
                "depositWallet": deposit_wallet,
                "deadline": str(deadline),
                "calls": [{
                    "target": PUSD,
                    "value": "0",
                    "data": calldata,
                }],
            },
        }
        body = json.dumps(payload, separators=(",", ":"))
        submitted = _tx_view(self._request("POST", "/submit", body=body))
        tx_id = _tx_id(submitted)
        if not tx_id:
            raise PayoutError("relayer accepted no transaction id")

        row_id = self.db.payout_insert(
            tier, units, balance_units(balance), address, tx_id
        )
        self.logger.info(
            "Payout submitted: $%.2f (20%% of $%.2f), tiers through %d, tx %s",
            units / 1e6,
            balance,
            tier,
            tx_id,
        )
        self._apply_state(row_id, tier, submitted)

    def _poll(self, row) -> None:
        if self.dry_run or not self._builder_ready():
            return
        tx_id = row["tx_id"]
        if not tx_id:
            self.db.payout_finish(row["id"], "failed")
            return
        tx = _tx_view(self._request("GET", f"/v1/account/transactions/{tx_id}"))
        self._apply_state(row["id"], row["tier"], tx)

    def _apply_state(self, row_id: int, tier: int, tx: Dict[str, Any]) -> None:
        state = _state(tx)
        if state in CONFIRMED:
            tx_hash = _tx_hash(tx)
            self.db.payout_finish(row_id, "confirmed", tx_hash or None)
            self._settle_scans = 1
            self.logger.info(
                "Payout confirmed: tiers through %s %s",
                tier,
                tx_hash or _tx_id(tx),
            )
        elif state in FAILED:
            self.db.payout_finish(row_id, "failed")
            detail = str(tx.get("error_msg") or tx.get("error") or state)[:200]
            self.logger.error("Payout rejected: tier %s %s", tier, detail)

    def _builder_ready(self) -> bool:
        return bool(
            get_env("BUILDER_API_KEY").strip()
            and get_env("BUILDER_API_SECRET").strip()
            and get_env("BUILDER_API_PASSPHRASE").strip()
        )

    def _builder_headers(self, method: str, path: str, body: str) -> Dict[str, str]:
        secret = get_env("BUILDER_API_SECRET").strip()
        timestamp = str(int(time.time()))
        message = f"{timestamp}{method}{path}"
        if body:
            message += body
        padded = secret + "=" * (-len(secret) % 4)
        try:
            key = base64.b64decode(padded)
        except Exception:
            key = base64.urlsafe_b64decode(padded)
        digest = hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()
        signature = base64.urlsafe_b64encode(digest).decode("utf-8")
        return {
            "POLY_BUILDER_API_KEY": get_env("BUILDER_API_KEY").strip(),
            "POLY_BUILDER_TIMESTAMP": timestamp,
            "POLY_BUILDER_PASSPHRASE": get_env("BUILDER_API_PASSPHRASE").strip(),
            "POLY_BUILDER_SIGNATURE": signature,
        }

    def _request(self, method: str, path: str, params: Optional[dict] = None, body: str = "") -> Any:
        headers = self._builder_headers(method, path, body)
        if method != "GET":
            headers["Content-Type"] = "application/json"
        response = requests.request(
            method,
            RELAYER_URL + path,
            headers=headers,
            params=params,
            data=body if method != "GET" else None,
            timeout=20,
        )
        if response.status_code >= 400:
            raise PayoutError(
                f"relayer {method} {path} {response.status_code}: {response.text[:200]}"
            )
        if not response.content:
            return {}
        return response.json()

    def _once(self, key: str, level: str, message: str, *args) -> None:
        if key in self._notes:
            return
        self._notes.add(key)
        getattr(self.logger, level)(message, *args)
