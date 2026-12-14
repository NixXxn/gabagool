"""Deposit-wallet V3 orders: the signature and the L2 request that the CLOB accepted."""

import base64
import hashlib
import hmac
import json
import time
import unittest

from eth_account import Account
from eth_utils import to_checksum_address

from src.client import ApiCredentials, ClobClient
from src.signer import (
    EXCHANGE_V3,
    ORDER_TYPE_STRING,
    POLY_1271,
    OrderSigner,
    SignerError,
    lot_amounts,
)

# ExchangeV3 domainSeparator() on Polygon.
_V3_SEPARATOR = "466c63910185bbd55e8679264200c4e0abdcbb0c6264eb3d41d13326022e095b"
_KEY = "0x" + "11" * 32
_WALLET = to_checksum_address("0x" + "ab" * 20)


class DepositWalletOrderTest(unittest.TestCase):
    def setUp(self):
        self.signer = OrderSigner(_KEY, chain_id=137)
        self.eoa = Account.from_key(_KEY).address

    def test_domain_separator_is_exchange_v3(self):
        self.assertEqual(self.signer._exchange_separator().hex(), _V3_SEPARATOR)
        self.assertEqual(
            to_checksum_address(EXCHANGE_V3),
            "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa",
        )

    def test_buy_order_is_a_deposit_wallet_signature(self):
        signed = self.signer.sign_order_dict(
            token_id="12345",
            price=0.4,
            size=5,
            side="BUY",
            maker=_WALLET,
        )
        order = signed["order"]
        self.assertEqual(order["signatureType"], POLY_1271)
        self.assertEqual(order["maker"], _WALLET)
        self.assertEqual(order["signer"], _WALLET)
        self.assertEqual(order["makerAmount"], "2000000")
        self.assertEqual(order["takerAmount"], "5000000")
        self.assertEqual(order["expiration"], "0")
        self.assertLess(order["salt"], 2**53)

        raw = bytes.fromhex(order["signature"][2:])
        type_len = len(ORDER_TYPE_STRING)
        self.assertEqual(len(raw), 65 + 32 + 32 + type_len + 2)
        self.assertEqual(raw[65:97].hex(), _V3_SEPARATOR)
        self.assertEqual(raw[-type_len - 2:-2], ORDER_TYPE_STRING.encode())
        self.assertEqual(int.from_bytes(raw[-2:], "big"), type_len)

        digest = self._digest(order, raw)
        recovered = Account._recover_hash(digest, signature=raw[:65])
        self.assertEqual(recovered, self.eoa)

    def test_fractional_budget_rounds_down_to_a_lot(self):
        size, maker, taker = lot_amounts(0.46, 50 / 0.46, "BUY")
        self.assertEqual(size, "108.69")
        self.assertEqual(maker, "49997400")
        self.assertEqual(taker, "108690000")

    def test_sell_order_pays_shares(self):
        signed = self.signer.sign_order_dict(
            token_id="12345", price=0.4, size=5, side="SELL", maker=_WALLET,
        )
        order = signed["order"]
        self.assertEqual(order["makerAmount"], "5000000")
        self.assertEqual(order["takerAmount"], "2000000")
        self.assertEqual(order["side"], "SELL")

    def test_other_signature_types_are_refused(self):
        with self.assertRaises(SignerError):
            self.signer.sign_order_dict(
                token_id="12345", price=0.4, size=5, side="BUY",
                maker=_WALLET, signature_type=2,
            )

    def test_clock_offset_shifts_the_l2_timestamp(self):
        secret = base64.urlsafe_b64encode(b"supersecret!!").decode()
        client = ClobClient(address=self.eoa)
        client.set_api_creds(ApiCredentials("api-key-id", secret, "pass"))
        client.clock_offset = 240
        before = int(time.time())
        stamp = int(client._build_headers("GET", "/data/orders")["POLY_TIMESTAMP"])
        self.assertGreaterEqual(stamp, before + 240)
        self.assertLess(stamp, before + 250)

    def test_sync_time_reads_the_server_clock(self):
        client = ClobClient(address=self.eoa)
        client._request = lambda *args, **kwargs: int(time.time()) - 180
        offset = client.sync_time()
        self.assertLess(offset, -150)
        self.assertGreater(offset, -210)

    def test_post_signs_the_bytes_it_sends_and_names_the_eoa(self):
        secret = base64.urlsafe_b64encode(b"supersecret!!").decode()
        client = ClobClient(address=self.eoa, funder=_WALLET, signature_type=POLY_1271)
        client.set_api_creds(ApiCredentials("api-key-id", secret, "pass"))
        captured = {}

        def fake_request(method, endpoint, data=None, headers=None, params=None,
                         retry_count=None, raw_body=None):
            captured.update(method=method, endpoint=endpoint, headers=headers, raw_body=raw_body)
            return {"orderID": "0x1", "success": True, "status": "live"}

        client._request = fake_request
        signed = self.signer.sign_order_dict(
            token_id="12345", price=0.4, size=5, side="BUY", maker=_WALLET,
        )
        client.post_order(signed)

        body = captured["raw_body"].decode()
        stamp = captured["headers"]["POLY_TIMESTAMP"]
        mac = hmac.new(base64.urlsafe_b64decode(secret), f"{stamp}POST/order{body}".encode(), hashlib.sha256)
        self.assertEqual(
            captured["headers"]["POLY_SIGNATURE"],
            base64.urlsafe_b64encode(mac.digest()).decode(),
        )
        self.assertEqual(captured["headers"]["POLY_ADDRESS"], self.eoa)
        payload = json.loads(body)
        self.assertEqual(payload["owner"], "api-key-id")
        self.assertEqual(payload["order"]["maker"], _WALLET)
        self.assertFalse(payload["postOnly"])
        self.assertNotIn(" ", body)

    def test_gtd_expiration_stays_out_of_the_signature(self):
        signed = self.signer.sign_order_dict(
            token_id="12345", price=0.4, size=5, side="BUY", maker=_WALLET,
            expiration="1893456000",
        )
        order = signed["order"]
        self.assertEqual(order["expiration"], "1893456000")
        raw = bytes.fromhex(order["signature"][2:])
        digest = self._digest(order, raw)
        recovered = Account._recover_hash(digest, signature=raw[:65])
        self.assertEqual(recovered, self.eoa)

    def test_post_only_is_a_body_flag(self):
        secret = base64.urlsafe_b64encode(b"supersecret!!").decode()
        client = ClobClient(address=self.eoa, funder=_WALLET, signature_type=POLY_1271)
        client.set_api_creds(ApiCredentials("api-key-id", secret, "pass"))
        captured = {}

        def fake_request(method, endpoint, data=None, headers=None, params=None,
                         retry_count=None, raw_body=None):
            captured["body"] = json.loads(raw_body.decode())
            return {"orderID": "0x1", "status": "live"}

        client._request = fake_request
        signed = self.signer.sign_order_dict(
            token_id="12345", price=0.4, size=5, side="BUY", maker=_WALLET,
        )
        client.post_order(signed, order_type="GTD", post_only=True)
        self.assertTrue(captured["body"]["postOnly"])
        self.assertEqual(captured["body"]["orderType"], "GTD")

    def test_heartbeat_retries_the_id_from_a_mismatch(self):
        from src.client import ApiError
        secret = base64.urlsafe_b64encode(b"supersecret!!").decode()
        client = ClobClient(address=self.eoa, funder=_WALLET, signature_type=POLY_1271)
        client.set_api_creds(ApiCredentials("api-key-id", secret, "pass"))
        bodies = []
        seen = {}

        def fake_request(method, endpoint, data=None, headers=None, params=None,
                         retry_count=None, raw_body=None):
            seen["endpoint"] = endpoint
            body = json.loads(raw_body.decode())
            bodies.append(body)
            if len(bodies) == 1:
                raise ApiError(
                    '400 {"error_msg": "Invalid Heartbeat ID", "heartbeat_id": "abc"}'
                )
            return {"heartbeat_id": "def"}

        client._request = fake_request
        self.assertEqual(client.send_heartbeat(""), "def")
        self.assertEqual(bodies[0]["heartbeat_id"], "")
        self.assertEqual(bodies[1]["heartbeat_id"], "abc")
        self.assertEqual(seen["endpoint"], "/v1/heartbeats")

    def _digest(self, order, raw):
        """Rebuild the TypedDataSign digest from the wire order and its wrapper."""
        from eth_abi import encode as abi_encode
        from eth_utils import keccak
        from src.signer import (
            ZERO32,
            _DEPOSIT_NAME_HASH,
            _DEPOSIT_VERSION_HASH,
            _ORDER_TYPE_HASH,
            _SOLADY_TYPE_HASH,
        )

        def b32(hex_str):
            return bytes.fromhex(hex_str.replace("0x", "").zfill(64))

        contents_hash = keccak(abi_encode(
            [
                "bytes32", "uint256", "address", "address", "uint256",
                "uint256", "uint256", "uint8", "uint8", "uint256", "bytes32", "bytes32",
            ],
            [
                _ORDER_TYPE_HASH,
                int(order["salt"]),
                order["maker"],
                order["signer"],
                int(order["tokenId"]),
                int(order["makerAmount"]),
                int(order["takerAmount"]),
                0 if order["side"] == "BUY" else 1,
                POLY_1271,
                int(order["timestamp"]),
                b32(order["metadata"]),
                b32(order["builder"]),
            ],
        ))
        self.assertEqual(raw[97:129], contents_hash)
        struct_hash = keccak(abi_encode(
            ["bytes32", "bytes32", "bytes32", "bytes32", "uint256", "address", "bytes32"],
            [
                _SOLADY_TYPE_HASH,
                contents_hash,
                _DEPOSIT_NAME_HASH,
                _DEPOSIT_VERSION_HASH,
                137,
                order["signer"],
                b32(ZERO32),
            ],
        ))
        return keccak(b"\x19\x01" + raw[65:97] + struct_hash)


if __name__ == "__main__":
    unittest.main()
