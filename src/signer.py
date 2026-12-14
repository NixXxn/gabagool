#!/usr/bin/env python3
"""
Gabagool Bot - Order Signer Module

Purpose:
    EIP-712 order signing for Polymarket CLOB API.
    Signs orders and authentication messages using the EOA private key.

Author: AI-Generated (extracted from discountry/polymarket-trading-bot)
Created: 2026-01-26
Modified: 2026-01-26

Source:
    Extracted from: samples/discountry-base/src/signer.py

Dependencies:
    - eth-account
    - eth-utils

Usage:
    from src.signer import OrderSigner, Order

    signer = OrderSigner(private_key)
    signed = signer.sign_order(order)

Notes:
    - L1 auth is ClobAuthDomain, signed by the EOA
    - Live orders are Exchange V3 deposit-wallet signatures (type 3)
    - USDC has 6 decimal places
"""

import secrets
import time
from decimal import Decimal, ROUND_DOWN
from typing import Optional, Dict, Any, Tuple
from dataclasses import dataclass
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address


# USDC has 6 decimal places
USDC_DECIMALS = 6
# These books accept share sizes in 0.01 lots.
SHARE_LOT = Decimal("0.01")


def lot_amounts(price: float, size: float, side: str) -> Tuple[str, str, str]:
    """Snap a buy or sell onto a 0.01 share lot.

    Returns (size, maker_amount, taker_amount) in wire units.
    A raw budget/price such as 50/0.46 is 108.69565 shares, which the
    CLOB rejects. 156.25 is already a lot, so it is left unchanged.
    """
    side = side.upper()
    shares = Decimal(str(size)).quantize(SHARE_LOT, rounding=ROUND_DOWN)
    if shares <= 0:
        raise ValueError(f"size {size} rounds below one lot")
    quote_units = int(
        (Decimal(str(price)) * shares * Decimal(10**USDC_DECIMALS))
        .to_integral_value(rounding=ROUND_DOWN)
    )
    share_units = int(shares * Decimal(10**USDC_DECIMALS))
    if side == "BUY":
        maker_amount, taker_amount = quote_units, share_units
    else:
        maker_amount, taker_amount = share_units, quote_units
    return f"{shares:.2f}", str(maker_amount), str(taker_amount)

# Exchange V3 settles the live crypto books. Domain version "3".
EXCHANGE_V3 = "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"
ZERO32 = "0x" + "00" * 32
# Deposit-wallet orders (signature type 3).
POLY_1271 = 3
ORDER_TYPE_STRING = (
    "Order(uint256 salt,address maker,address signer,uint256 tokenId,"
    "uint256 makerAmount,uint256 takerAmount,uint8 side,uint8 signatureType,"
    "uint256 timestamp,bytes32 metadata,bytes32 builder)"
)
_SOLADY_TYPE_STRING = (
    "TypedDataSign(Order contents,string name,string version,uint256 chainId,"
    "address verifyingContract,bytes32 salt)" + ORDER_TYPE_STRING
)
_DOMAIN_TYPE_STRING = (
    "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
)
_ORDER_TYPE_HASH = keccak(text=ORDER_TYPE_STRING)
_DOMAIN_TYPE_HASH = keccak(text=_DOMAIN_TYPE_STRING)
_SOLADY_TYPE_HASH = keccak(text=_SOLADY_TYPE_STRING)
_DEPOSIT_NAME_HASH = keccak(text="DepositWallet")
_DEPOSIT_VERSION_HASH = keccak(text="1")
_EXCHANGE_NAME_HASH = keccak(text="Polymarket CTF Exchange")


@dataclass
class Order:
    """
    Represents a Polymarket order.

    Attributes:
        token_id: The ERC-1155 token ID for the market outcome
        price: Price per share (0-1, e.g., 0.65 = 65%)
        size: Number of shares
        side: Order side ('BUY' or 'SELL')
        maker: The maker's wallet address (Safe/Proxy)
        nonce: Unused on V3 orders. Kept so older callers still construct.
        fee_rate_bps: Unused on V3 orders. Fees are set at match time.
        signature_type: 3 = deposit wallet (POLY_1271)
        expiration: Unix seconds for a GTD, as a string. "0" on every other order.
            Not part of the V3 signature. The CLOB reads it off the wire body.
    """
    token_id: str
    price: float
    size: float
    side: str
    maker: str
    nonce: Optional[int] = None
    fee_rate_bps: int = 0
    signature_type: int = POLY_1271
    expiration: str = "0"

    def __post_init__(self):
        """Validate and normalize order parameters."""
        self.side = self.side.upper()
        if self.side not in ("BUY", "SELL"):
            raise ValueError(f"Invalid side: {self.side}")

        if not 0 < self.price <= 1:
            raise ValueError(f"Invalid price: {self.price}")

        if self.size <= 0:
            raise ValueError(f"Invalid size: {self.size}")

        if self.nonce is None:
            self.nonce = int(time.time())

        self.size_str, self.maker_amount, self.taker_amount = lot_amounts(
            self.price, self.size, self.side
        )
        self.size = float(self.size_str)
        self.side_value = 0 if self.side == "BUY" else 1


class SignerError(Exception):
    """Base exception for signer operations."""
    pass


class OrderSigner:
    """
    Signs Polymarket orders using EIP-712.

    This signer handles:
    - Authentication messages (L1)
    - Order messages (for CLOB submission)

    Attributes:
        wallet: The Ethereum wallet instance
        address: The signer's address
        domain: EIP-712 domain separator
    """

    # L1 auth domain. Orders use the Exchange V3 domain, not this one.
    DOMAIN = {
        "name": "ClobAuthDomain",
        "version": "1",
        "chainId": 137,  # Polygon mainnet
    }

    def __init__(self, private_key: str, chain_id: int = 137):
        """
        Initialize signer with a private key.

        Args:
            private_key: Private key (with or without 0x prefix)
            chain_id: Chain id baked into the L1 auth domain (137 on Polygon)

        Raises:
            ValueError: If private key is invalid
        """
        if private_key.startswith("0x"):
            private_key = private_key[2:]

        try:
            self.wallet = Account.from_key(f"0x{private_key}")
        except Exception as e:
            raise ValueError(f"Invalid private key: {e}")

        self.address = self.wallet.address
        self.chain_id = chain_id
        self.auth_domain = {**self.DOMAIN, "chainId": chain_id}

    @classmethod
    def from_encrypted(
        cls,
        encrypted_data: dict,
        password: str
    ) -> "OrderSigner":
        """
        Create signer from encrypted private key.

        Args:
            encrypted_data: Encrypted key data
            password: Decryption password

        Returns:
            Configured OrderSigner instance

        Raises:
            InvalidPasswordError: If password is incorrect
        """
        from .crypto import KeyManager, InvalidPasswordError

        manager = KeyManager()
        private_key = manager.decrypt(encrypted_data, password)
        return cls(private_key)

    def sign_auth_message(
        self,
        timestamp: Optional[str] = None,
        nonce: int = 0
    ) -> str:
        """
        Sign an authentication message for L1 authentication.

        This signature is used to create or derive API credentials.

        Args:
            timestamp: Message timestamp (defaults to current time)
            nonce: Message nonce (usually 0)

        Returns:
            Hex-encoded signature
        """
        if timestamp is None:
            timestamp = str(int(time.time()))

        # Auth message types
        auth_types = {
            "ClobAuth": [
                {"name": "address", "type": "address"},
                {"name": "timestamp", "type": "string"},
                {"name": "nonce", "type": "uint256"},
                {"name": "message", "type": "string"},
            ]
        }

        message_data = {
            "address": self.address,
            "timestamp": timestamp,
            "nonce": nonce,
            "message": "This message attests that I control the given wallet",
        }

        signable = encode_typed_data(
            domain_data=self.auth_domain,
            message_types=auth_types,
            message_data=message_data
        )

        signed = self.wallet.sign_message(signable)
        return "0x" + signed.signature.hex()

    def _exchange_separator(self) -> bytes:
        return keccak(abi_encode(
            ["bytes32", "bytes32", "bytes32", "uint256", "address"],
            [
                _DOMAIN_TYPE_HASH,
                _EXCHANGE_NAME_HASH,
                keccak(text="3"),
                self.chain_id,
                to_checksum_address(EXCHANGE_V3),
            ],
        ))

    def _deposit_wallet_signature(self, message: Dict[str, Any], app_sep: bytes) -> str:
        """ERC-7739 TypedDataSign wrapper. The EOA signs; the wallet is the order signer."""
        def b32(hex_str: str) -> bytes:
            return bytes.fromhex(hex_str.replace("0x", "").zfill(64))

        contents_hash = keccak(abi_encode(
            [
                "bytes32", "uint256", "address", "address", "uint256",
                "uint256", "uint256", "uint8", "uint8", "uint256", "bytes32", "bytes32",
            ],
            [
                _ORDER_TYPE_HASH,
                int(message["salt"]),
                message["maker"],
                message["signer"],
                int(message["tokenId"]),
                int(message["makerAmount"]),
                int(message["takerAmount"]),
                int(message["side"]),
                int(message["signatureType"]),
                int(message["timestamp"]),
                b32(message["metadata"]),
                b32(message["builder"]),
            ],
        ))
        struct_hash = keccak(abi_encode(
            ["bytes32", "bytes32", "bytes32", "bytes32", "uint256", "address", "bytes32"],
            [
                _SOLADY_TYPE_HASH,
                contents_hash,
                _DEPOSIT_NAME_HASH,
                _DEPOSIT_VERSION_HASH,
                self.chain_id,
                message["signer"],
                b32(ZERO32),
            ],
        ))
        digest = keccak(b"\x19\x01" + app_sep + struct_hash)
        inner = Account.unsafe_sign_hash(digest, self.wallet.key).signature.hex()
        inner = inner[2:] if inner.startswith("0x") else inner
        contents_type = ORDER_TYPE_STRING.encode("utf-8").hex()
        contents_len = len(ORDER_TYPE_STRING).to_bytes(2, "big").hex()
        return "0x" + inner + app_sep.hex() + contents_hash.hex() + contents_type + contents_len

    def sign_order(self, order: Order) -> Dict[str, Any]:
        """
        Sign a deposit-wallet limit order for Exchange V3.

        The API key belongs to this EOA. The order maker and signer are the
        deposit wallet, and the signature is the ERC-7739 wrapper around an
        EOA signature of that wallet's digest.

        Returns:
            {"order": <wire order including signature>}

        Raises:
            SignerError: If signing fails
        """
        if order.signature_type != POLY_1271:
            raise SignerError(
                f"signature type {order.signature_type} is not a deposit-wallet order"
            )
        try:
            wallet = to_checksum_address(order.maker)
            salt = secrets.randbits(48)
            ts_ms = int(time.time() * 1000)
            message = {
                "salt": salt,
                "maker": wallet,
                "signer": wallet,
                "tokenId": int(order.token_id),
                "makerAmount": int(order.maker_amount),
                "takerAmount": int(order.taker_amount),
                "side": order.side_value,
                "signatureType": POLY_1271,
                "timestamp": ts_ms,
                "metadata": ZERO32,
                "builder": ZERO32,
            }
            signature = self._deposit_wallet_signature(message, self._exchange_separator())
            return {
                "order": {
                    "salt": salt,
                    "maker": wallet,
                    "signer": wallet,
                    "tokenId": order.token_id,
                    "makerAmount": order.maker_amount,
                    "takerAmount": order.taker_amount,
                    "side": order.side,
                    "expiration": str(order.expiration),
                    "signatureType": POLY_1271,
                    "timestamp": str(ts_ms),
                    "metadata": ZERO32,
                    "builder": ZERO32,
                    "signature": signature,
                },
            }
        except SignerError:
            raise
        except Exception as e:
            raise SignerError(f"Failed to sign order: {e}")

    def sign_order_dict(
        self,
        token_id: str,
        price: float,
        size: float,
        side: str,
        maker: str,
        nonce: Optional[int] = None,
        fee_rate_bps: int = 0,
        signature_type: int = POLY_1271,
        expiration: str = "0",
    ) -> Dict[str, Any]:
        """
        Sign an order from dictionary parameters.

        Args:
            token_id: Market token ID
            price: Price per share
            size: Number of shares
            side: 'BUY' or 'SELL'
            maker: Maker's wallet address
            nonce: Order nonce (defaults to timestamp)
            fee_rate_bps: Fee rate in basis points

        Returns:
            Dictionary containing order and signature
        """
        order = Order(
            token_id=token_id,
            price=price,
            size=size,
            side=side,
            maker=maker,
            nonce=nonce,
            fee_rate_bps=fee_rate_bps,
            signature_type=signature_type,
            expiration=str(expiration),
        )
        return self.sign_order(order)

    def sign_message(self, message: str) -> str:
        """
        Sign a plain text message (for API key derivation).

        Args:
            message: Plain text message to sign

        Returns:
            Hex-encoded signature
        """
        from eth_account.messages import encode_defunct

        signable = encode_defunct(text=message)
        signed = self.wallet.sign_message(signable)
        return "0x" + signed.signature.hex()


# Alias for backwards compatibility
WalletSigner = OrderSigner
