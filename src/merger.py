"""
Merge matched Up/Down shares back into pUSD.

One Up plus one Down share is worth exactly $1 at resolution. Merging them
as soon as both are held takes that dollar right away, frees the capital
for the next window, and removes the pair from settlement.

The deposit wallet signs one relayer batch with two calls: an operator
approval for the position contract, then the merge. Polymarket V2 books
(`version: "v2"`) merge through the Router with a 31-byte condition id;
older CTF books go through the CtfCollateralAdapter with pUSD collateral.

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

    def __init__(self, bot, dry_run: bool = False):
        self.bot = bot
        self.dry_run = dry_run
        self.logger = logging.getLogger("merger")
        self.pending: Dict[str, Dict[str, Any]] = {}
        self._warned = False
        self._quota_until = 0.0
        self._quota_logged = False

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

    def held_shares(self, condition_id: str, token_ids: List[str]) -> Dict[str, float]:
        """Outcome-token balances of the deposit wallet from the data API."""
        response = requests.get(
            f"{DATA_API_URL}/v2/positions",
            params={"user": self.bot.config.safe_address, "condition": condition_id},
            timeout=10,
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
        if market_id in self.pending:
            return None
        units = share_units(shares)
        if units < share_units(MIN_MERGE_SHARES):
            return None
        merge = merge_call(condition_id, units, version, neg_risk)
        calls = [
            {"target": merge["ledger"], "value": "0", "data": approval_calldata(merge["target"])},
            {"target": merge["target"], "value": "0", "data": merge["data"]},
        ]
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
            "metadata": "Merge position",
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
        self.pending[market_id] = {"tx_id": tx_id, "shares": units / 1e6, "since": time.time()}
        self.logger.info("Merge submitted: %.2f pairs on %s, tx %s", units / 1e6, market_id[:16], tx_id)
        return tx_id

    def poll(self, market_id: str) -> str:
        """'confirmed', 'failed', or 'pending'."""
        entry = self.pending.get(market_id)
        if not entry:
            return "failed"
        tx = _tx_view(self._request("GET", f"/v1/account/transactions/{entry['tx_id']}"))
        state = str(tx.get("state") or tx.get("status") or "").upper()
        if state in CONFIRMED:
            self.pending.pop(market_id, None)
            return "confirmed"
        if state in FAILED or time.time() - entry["since"] > 600:
            self.pending.pop(market_id, None)
            self.logger.error(
                "Merge failed on %s: %s",
                market_id[:16], str(tx.get("error_msg") or tx.get("error") or state)[:200],
            )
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
