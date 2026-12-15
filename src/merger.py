"""
Merge matched Up/Down shares back into pUSD.

One Up plus one Down share is worth exactly $1 at resolution. Merging them
as soon as both are held takes that dollar right away, frees the capital
for the next window, and removes the pair from settlement.

The deposit wallet signs one relayer batch with two calls: an operator
approval for the position contract, then the merge. Polymarket V2 books
(`version: "v2"`) merge through the Router with a 31-byte condition id;
older CTF books go through the CtfCollateralAdapter with pUSD collateral.

Losing shares of a resolved window stay in the wallet as "Lost" positions
until they are redeemed for nothing. Polymarket pays winners out by itself;
the losers are queued here and burned in batches of ten through the same
relayer, the way the Polymarket UI does it: Router.redeem(condition,
outcome index, amount), Up being outcome 0 and Down outcome 1.

The relayer needs either POLY_RELAYER_API_KEY (and optionally
POLY_RELAYER_API_KEY_ADDRESS, default the signer) or the builder key,
secret, and passphrase. Without them merging is off and pairs settle.
"""

import base64
import hashlib
import hmac
import json
import logging
import re
import time
from decimal import Decimal, ROUND_DOWN
from typing import Any, Dict, List, Optional

import requests
from eth_abi import encode as abi_encode
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address

from .config import get_env

RELAYER_URL = "https://relayer-v2.polymarket.com"
DATA_API_URL = "https://data-api.polymarket.com"
FACTORY = to_checksum_address("0x00000000000Fb5C9ADea0298D729A0CB3823Cc07")
PUSD = to_checksum_address("0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB")
ROUTER = to_checksum_address("0x12121212006e4CD160D18e3f00711DA5c3372600")
POSITION_MANAGER = to_checksum_address("0x006F54F7f9A22e0000CC2AB60031000000ae9fEF")
CONDITIONAL_TOKENS = to_checksum_address("0x4D97DCd97eC945f40cF65F87097ACe5EA0476045")
CTF_ADAPTER = to_checksum_address("0xAdA100Db00Ca00073811820692005400218FcE1f")
NEG_RISK_CTF_ADAPTER = to_checksum_address("0xadA2005600Dec949baf300f4C6120000bDB6eAab")
SHARE_UNITS = Decimal(10**6)
MIN_MERGE_SHARES = 5.0
# Lost positions go out ten per relayer transaction, like the Polymarket UI.
REDEEM_BATCH = 10
# The condition has to be resolved on-chain before its shares can be redeemed.
REDEEM_SETTLE_WAIT = 120.0
# A queue shorter than one batch still goes out after this long.
REDEEM_MAX_WAIT = 1800.0
REDEEM_TRIES = 3
REDEEM_POLL_EVERY = 15.0
# The balance lookups of one batch may hold the scan loop this long at most.
REDEEM_LOOKUP_BUDGET = 8.0

CONFIRMED = {"STATE_CONFIRMED", "CONFIRMED"}
FAILED = {"STATE_FAILED", "STATE_INVALID", "FAILED", "INVALID"}
_RESETS_IN = re.compile(r"resets in (\d+)\s*seconds?", re.I)


class RelayerQuotaError(RuntimeError):
    """Builder/relayer daily quota is empty. Wait until `reset_at`."""

    def __init__(self, message: str, reset_at: float):
        super().__init__(message)
        self.reset_at = reset_at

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


def share_units(shares: float) -> int:
    return int((Decimal(str(shares)) * SHARE_UNITS).to_integral_value(rounding=ROUND_DOWN))


def _hex(raw: bytes) -> str:
    return "0x" + raw.hex()


def condition_bytes31(condition_id: str) -> bytes:
    """V2 condition ids are 31 bytes. Gamma prints them padded to 32."""
    raw = bytes.fromhex(condition_id[2:] if condition_id.startswith("0x") else condition_id)
    if len(raw) == 32 and raw[-1] == 0:
        raw = raw[:31]
    if len(raw) != 31:
        raise ValueError(f"condition id is {len(raw)} bytes, expected 31")
    return raw


def approval_calldata(operator: str) -> str:
    selector = keccak(text="setApprovalForAll(address,bool)")[:4]
    return _hex(selector + abi_encode(["address", "bool"], [to_checksum_address(operator), True]))


def merge_call(condition_id: str, units: int, version: str, neg_risk: bool = False) -> Dict[str, str]:
    """(target, token ledger, calldata) for merging `units` pairs."""
    if version == "v2":
        selector = keccak(text="merge(bytes31,uint256)")[:4]
        data = selector + abi_encode(["bytes31", "uint256"], [condition_bytes31(condition_id), units])
        return {"target": ROUTER, "ledger": POSITION_MANAGER, "data": _hex(data)}
    raw = bytes.fromhex(condition_id[2:] if condition_id.startswith("0x") else condition_id)
    selector = keccak(text="mergePositions(address,bytes32,bytes32,uint256[],uint256)")[:4]
    data = selector + abi_encode(
        ["address", "bytes32", "bytes32", "uint256[]", "uint256"],
        [PUSD, b"\x00" * 32, raw.rjust(32, b"\x00"), [1, 2], units],
    )
    target = NEG_RISK_CTF_ADAPTER if neg_risk else CTF_ADAPTER
    return {"target": target, "ledger": CONDITIONAL_TOKENS, "data": _hex(data)}


def redeem_call(condition_id: str, outcome_index: int, units: int) -> Dict[str, str]:
    """Router call that burns `units` of one outcome of a resolved V2 condition."""
    selector = keccak(text="redeem(bytes31,uint256,uint256)")[:4]
    data = selector + abi_encode(
        ["bytes31", "uint256", "uint256"],
        [condition_bytes31(condition_id), int(outcome_index), int(units)],
    )
    return {"target": ROUTER, "value": "0", "data": _hex(data)}


def sign_wallet_batch(
    wallet, chain_id: int, deposit_wallet: str, nonce: int, deadline: int, calls: List[Dict[str, str]]
) -> str:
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
            "calls": [
                {
                    "target": to_checksum_address(call["target"]),
                    "value": 0,
                    "data": bytes.fromhex(call["data"][2:]),
                }
                for call in calls
            ],
        },
    )
    signature = wallet.sign_message(signable).signature.hex()
    return signature if signature.startswith("0x") else "0x" + signature


def _tx_view(payload: Any) -> Dict[str, Any]:
    if isinstance(payload, list):
        payload = payload[0] if payload else {}
    if not isinstance(payload, dict):
        return {}
    nested = payload.get("data")
    return nested if isinstance(nested, dict) else payload


class PairMerger:
    """Submits merges and tracks them until the relayer confirms."""

    def __init__(self, bot, dry_run: bool = False, db=None):
        self.bot = bot
        self.dry_run = dry_run
        self.db = db
        self.logger = logging.getLogger("merger")
        self.pending: Dict[str, Dict[str, Any]] = {}
        self._warned = False
        self._quota_until = 0.0
        self._quota_logged = False
        # Losing tokens waiting to be redeemed, by token id, and the batch in flight.
        self.redeems: Dict[str, Dict[str, Any]] = {}
        self.redeem_pending: Optional[Dict[str, Any]] = None
        self._redeem_polled = 0.0
        self._redeem_retry_at = 0.0
        self._journal: List[tuple] = []
        loader = getattr(db, "redeems_open", None)
        try:
            for row in loader() if callable(loader) else []:
                self.redeems[str(row["token_id"])] = dict(row)
        except Exception as exc:
            self.logger.debug("Could not load the redeem queue: %s", exc)

    def ready(self) -> bool:
        if self.dry_run:
            return False
        if get_env("RELAYER_API_KEY").strip():
            return True
        ok = bool(
            get_env("BUILDER_API_KEY").strip()
            and get_env("BUILDER_API_SECRET").strip()
            and get_env("BUILDER_API_PASSPHRASE").strip()
        )
        if not ok and not self._warned:
            self.logger.info(
                "Pair merging off: set POLY_RELAYER_API_KEY or the POLY_BUILDER_* keys"
            )
            self._warned = True
        return ok

    def available(self) -> bool:
        """False while dry-run, unconfigured, or the relayer quota is empty."""
        if not self.ready():
            return False
        if time.time() < self._quota_until:
            if not self._quota_logged:
                wait = int(self._quota_until - time.time())
                self.logger.warning(
                    "Pair merging paused: relayer quota empty, retry in ~%ds "
                    "(pairs still settle at resolution)",
                    wait,
                )
                self._quota_logged = True
            return False
        self._quota_logged = False
        return True

    def note_quota(self, reset_at: float, detail: str = "") -> None:
        self._quota_until = max(self._quota_until, reset_at)
        self._quota_logged = False
        wait = max(0, int(self._quota_until - time.time()))
        self.logger.warning(
            "Relayer quota exceeded; merging paused for ~%ds%s",
            wait,
            f" ({detail})" if detail else "",
        )
        self._quota_logged = True

    def held_shares(self, condition_id: str, token_ids: List[str], timeout: float = 10) -> Dict[str, float]:
        """Outcome-token balances of the deposit wallet from the data API."""
        response = requests.get(
            f"{DATA_API_URL}/v2/positions",
            params={"user": self.bot.config.safe_address, "condition": condition_id},
            timeout=timeout,
        )
        response.raise_for_status()
        sizes = {token: 0.0 for token in token_ids}
        payload = response.json() or {}
        rows = payload.get("data") if isinstance(payload, dict) else payload
        for row in rows or []:
            token = str(row.get("token_id") or row.get("asset") or "")
            if token in sizes:
                size = row.get("current_size", row.get("size"))
                sizes[token] = float(size or 0)
        return sizes

    def submit(self, market_id: str, condition_id: str, version: str, neg_risk: bool, shares: float) -> Optional[str]:
        """Start one merge. Returns the relayer transaction id."""
        if market_id in self.pending or self.redeem_pending is not None:
            return None
        units = share_units(shares)
        if units < share_units(MIN_MERGE_SHARES):
            return None
        merge = merge_call(condition_id, units, version, neg_risk)
        calls = [
            {"target": merge["ledger"], "value": "0", "data": approval_calldata(merge["target"])},
            {"target": merge["target"], "value": "0", "data": merge["data"]},
        ]
        tx_id = self._submit_batch(calls, "Merge position")
        self.pending[market_id] = {"tx_id": tx_id, "shares": units / 1e6, "since": time.time()}
        self.logger.info("Merge submitted: %.2f pairs on %s, tx %s", units / 1e6, market_id[:16], tx_id)
        return tx_id

    def _submit_batch(self, calls: List[Dict[str, str]], metadata: str) -> str:
        """Sign `calls` as one deposit-wallet batch and hand it to the relayer."""
        signer = self.bot.signer
        deposit_wallet = to_checksum_address(self.bot.config.safe_address)
        params = _tx_view(self._request(
            "GET", "/v1/account/transactions/params",
            params={"address": signer.address, "type": "WALLET"},
        ))
        nonce = params.get("nonce")
        if nonce is None or str(nonce) == "":
            raise RuntimeError("relayer returned no wallet nonce")
        deadline = int(time.time()) + 240
        signature = sign_wallet_batch(
            signer.wallet, signer.chain_id, deposit_wallet, int(nonce), deadline, calls
        )
        body = json.dumps({
            "type": "WALLET",
            "from": signer.address,
            "to": FACTORY,
            "nonce": str(nonce),
            "signature": signature,
            "metadata": metadata,
            "depositWalletParams": {
                "depositWallet": deposit_wallet,
                "deadline": str(deadline),
                "calls": calls,
            },
        }, separators=(",", ":"))
        submitted = _tx_view(self._request("POST", "/submit", body=body))
        tx_id = str(submitted.get("transactionID") or submitted.get("transactionId") or "")
        if not tx_id:
            raise RuntimeError("relayer accepted no transaction id")
        return tx_id

    def _tx_state(self, tx_id: str) -> Dict[str, Any]:
        tx = _tx_view(self._request("GET", f"/v1/account/transactions/{tx_id}"))
        return {
            "state": str(tx.get("state") or tx.get("status") or "").upper(),
            "error": str(tx.get("error_msg") or tx.get("error") or "")[:200],
        }

    def queue_redeem(
        self, slug: str, condition_id: str, version: str, token_id: str, outcome_index: int,
        now: Optional[float] = None,
    ) -> bool:
        """Remember the losing token of a resolved window. Only V2 books are known to redeem this way."""
        if self.dry_run or version != "v2" or not condition_id or not token_id:
            return False
        if not self.ready():
            # Without relayer keys nothing could ever be sent; do not pile up a queue.
            return False
        token_id = str(token_id)
        if token_id in self.redeems:
            return False
        row = {
            "token_id": token_id, "slug": slug or "", "condition_id": condition_id,
            "outcome_index": int(outcome_index),
            "due": (now if now is not None else time.time()) + REDEEM_SETTLE_WAIT,
            "tries": 0,
        }
        self.redeems[token_id] = row
        self._db("redeem_save", row)
        return True

    def sweep_redeems(self, now: Optional[float] = None) -> int:
        """Poll the batch in flight, or send the next one. Returns positions closed."""
        now = now if now is not None else time.time()
        if self.redeem_pending is not None:
            return self._poll_redeems(now)
        if not self.redeems or now < self._redeem_retry_at:
            return 0
        due = sorted(
            (row for row in self.redeems.values() if now >= float(row["due"])),
            key=lambda row: float(row["due"]),
        )
        if not due:
            return 0
        if len(due) < REDEEM_BATCH and now - float(due[0]["due"]) < REDEEM_MAX_WAIT:
            return 0
        # One wallet nonce at a time: merges in flight go first.
        if self.pending or not self.available():
            return 0
        calls, tokens = [], []
        started = time.monotonic()
        try:
            for row in due[:REDEEM_BATCH]:
                if calls and time.monotonic() - started > REDEEM_LOOKUP_BUDGET:
                    break
                token = str(row["token_id"])
                held = self.held_shares(row["condition_id"], [token], timeout=4).get(token, 0.0)
                units = share_units(held)
                if units <= 0:
                    # Merged, sold, or already redeemed: nothing left to close.
                    self.logger.info("Nothing left to close on %s", row.get("slug") or token[:16])
                    self._forget_redeem(token)
                    continue
                calls.append(redeem_call(row["condition_id"], int(row["outcome_index"]), units))
                tokens.append(token)
            if not calls:
                return 0
            tx_id = self._submit_batch(calls, "Redeem positions")
        except RelayerQuotaError as exc:
            self.note_quota(exc.reset_at)
            return 0
        except Exception as exc:
            self._redeem_retry_at = now + 60.0
            self.logger.error("Closing lost positions failed: %s", exc)
            return 0
        self.redeem_pending = {"tx_id": tx_id, "tokens": tokens, "since": now}
        self._redeem_polled = now
        self.logger.info("Closing %d lost position(s), tx %s", len(tokens), tx_id)
        return 0

    def _poll_redeems(self, now: float) -> int:
        entry = self.redeem_pending
        if entry is None or now - self._redeem_polled < REDEEM_POLL_EVERY:
            return 0
        self._redeem_polled = now
        try:
            tx = self._tx_state(entry["tx_id"])
        except RelayerQuotaError as exc:
            self.note_quota(exc.reset_at)
            return 0
        except Exception as exc:
            self.logger.debug("Redeem poll failed: %s", exc)
            if now - float(entry["since"]) <= 600:
                return 0
            tx = {"state": "FAILED", "error": "no answer from the relayer"}
        if tx["state"] in CONFIRMED:
            self.redeem_pending = None
            for token in entry["tokens"]:
                self._forget_redeem(token)
            self.logger.info("Closed %d lost position(s)", len(entry["tokens"]))
            return len(entry["tokens"])
        if tx["state"] in FAILED or now - float(entry["since"]) > 600:
            self.redeem_pending = None
            dropped = 0
            for token in entry["tokens"]:
                row = self.redeems.get(token)
                if row is None:
                    continue
                row["tries"] = int(row.get("tries") or 0) + 1
                if row["tries"] >= REDEEM_TRIES:
                    self._forget_redeem(token)
                    dropped += 1
                else:
                    row["due"] = now + REDEEM_SETTLE_WAIT
                    self._db("redeem_save", row)
            self.logger.error(
                "Closing %d lost position(s) failed: %s%s",
                len(entry["tokens"]), tx["error"] or tx["state"] or "timed out",
                f" ({dropped} given up after {REDEEM_TRIES} tries)" if dropped else "",
            )
        return 0

    def _forget_redeem(self, token_id: str) -> None:
        self.redeems.pop(token_id, None)
        self._db("redeem_clear", token_id)

    def _db(self, name: str, *args) -> None:
        # The sweep runs in a worker thread; the queue is written back on the loop's thread.
        if self.db is not None:
            self._journal.append((name, tuple(dict(a) if isinstance(a, dict) else a for a in args)))

    def flush_db(self) -> None:
        """Write queue changes to the database. Call from the thread that owns it."""
        journal, self._journal = self._journal, []
        for name, args in journal:
            method = getattr(self.db, name, None)
            if not callable(method):
                continue
            try:
                method(*args)
            except Exception as exc:
                self.logger.debug("%s failed: %s", name, exc)

    def poll(self, market_id: str) -> str:
        """'confirmed', 'failed', or 'pending'."""
        entry = self.pending.get(market_id)
        if not entry:
            return "failed"
        tx = self._tx_state(entry["tx_id"])
        state = tx["state"]
        if state in CONFIRMED:
            self.pending.pop(market_id, None)
            return "confirmed"
        if state in FAILED or time.time() - entry["since"] > 600:
            self.pending.pop(market_id, None)
            self.logger.error("Merge failed on %s: %s", market_id[:16], tx["error"] or state)
            return "failed"
        return "pending"

    def _headers(self, method: str, path: str, body: str) -> Dict[str, str]:
        key = get_env("RELAYER_API_KEY").strip()
        if key:
            return {
                "RELAYER_API_KEY": key,
                "RELAYER_API_KEY_ADDRESS": (
                    get_env("RELAYER_API_KEY_ADDRESS").strip() or self.bot.signer.address
                ),
            }
        secret = get_env("BUILDER_API_SECRET").strip()
        timestamp = str(int(time.time()))
        message = f"{timestamp}{method}{path}{body or ''}"
        padded = secret + "=" * (-len(secret) % 4)
        try:
            key_bytes = base64.b64decode(padded)
        except Exception:
            key_bytes = base64.urlsafe_b64decode(padded)
        digest = hmac.new(key_bytes, message.encode("utf-8"), hashlib.sha256).digest()
        return {
            "POLY_BUILDER_API_KEY": get_env("BUILDER_API_KEY").strip(),
            "POLY_BUILDER_TIMESTAMP": timestamp,
            "POLY_BUILDER_PASSPHRASE": get_env("BUILDER_API_PASSPHRASE").strip(),
            "POLY_BUILDER_SIGNATURE": base64.urlsafe_b64encode(digest).decode("utf-8"),
        }

    def _request(self, method: str, path: str, params: Optional[dict] = None, body: str = "") -> Any:
        headers = self._headers(method, path, body)
        if method != "GET":
            headers["Content-Type"] = "application/json"
        response = requests.request(
            method, RELAYER_URL + path, headers=headers, params=params,
            data=body if method != "GET" else None, timeout=20,
        )
        if response.status_code == 429:
            text = response.text[:300]
            match = _RESETS_IN.search(text)
            wait = int(match.group(1)) if match else 3600
            reset_at = time.time() + wait + 30
            raise RelayerQuotaError(
                f"relayer {method} {path} 429: {text}", reset_at
            )
        if response.status_code >= 400:
            raise RuntimeError(f"relayer {method} {path} {response.status_code}: {response.text[:200]}")
        return response.json() if response.content else {}
