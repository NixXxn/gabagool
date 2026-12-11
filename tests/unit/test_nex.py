"""NEX switch, venue gate, settlement lock, and ack race."""

import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from src.config import Config
from src.nex import (
    Engine,
    Inventory,
    NEX_EXCHANGE,
    Settings,
    SignBudgetError,
    attach,
    enabled,
    gate_report,
    sign_batch,
    sign_v2,
    taker_allowed,
    warm_signer,
)


def _cfg(**overrides):
    base = dict(
        clob_url="https://nex.preprod.defi.euw2.polymarket.sh",
        ws_url="wss://nex-ws.preprod.defi.euw2.polymarket.sh",
        gamma_url="https://gamma-api-preprod.polymarket.dev",
        chain_id=80002,
        exchange=NEX_EXCHANGE,
        hold_ms=100,
        spender_approved=False,
        gamma_id="",
        gamma_secret="",
        price_venue="",
        ack_grace_s=0.005,
        ack_timeout_s=1.0,
    )
    base.update(overrides)
    return Settings(**base)


def _creds():
    return SimpleNamespace(api_key="key", secret="s", passphrase="p", is_valid=lambda: True)


def _bot():
    clob = SimpleNamespace(
        base_url="https://clob.polymarket.com",
        host="https://clob.polymarket.com",
        chain_id=137,
        signature_type=2,
        pool_size=0,
        timeout=5,
        api_creds=_creds(),
    )
    signer = SimpleNamespace(
        DOMAIN={"name": "ClobAuthDomain", "version": "1", "chainId": 137},
        address="0xabc",
        auth_domain={"chainId": 137},
    )
    return SimpleNamespace(
        clob=clob,
        signer=signer,
        gamma=SimpleNamespace(base_url="https://gamma-api.polymarket.com"),
        config=SimpleNamespace(
            clob_api_url="https://clob.polymarket.com",
            chain_id=137,
            dry_run=True,
            rpc_url="https://polygon-rpc.com",
        ),
        connect=lambda: True,
    )


class SwitchTest(unittest.TestCase):
    def test_default_off(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NEX_ENABLED", None)
            self.assertFalse(enabled())

    def test_on_and_off_spellings(self):
        with patch.dict(os.environ, {"NEX_ENABLED": "on"}):
            self.assertTrue(enabled())
        with patch.dict(os.environ, {"NEX_ENABLED": "off"}):
            self.assertFalse(enabled())

    def test_garbage_rejected(self):
        with patch.dict(os.environ, {"NEX_ENABLED": "maybe"}):
            with self.assertRaises(ValueError):
                enabled()

    def test_attach_points_at_sandbox(self):
        bot = _bot()
        config = SimpleNamespace(rpc_url="https://polygon-rpc.com")
        with patch.dict(os.environ, {"NEX_ENABLED": "on", "NEX_TAKER_HOLD_MS": "100"}):
            attach(bot, config)
        self.assertEqual(bot.clob.base_url, "https://nex.preprod.defi.euw2.polymarket.sh")
        self.assertEqual(bot.clob.chain_id, 80002)
        self.assertEqual(bot.clob.pool_size, 30)
        self.assertEqual(bot.signer.auth_domain["chainId"], 80002)
        self.assertTrue(bot.place_order("1", 0.4, 5, "BUY")["orderID"].startswith("dry_run_"))

    def test_data_dir_is_the_volume(self):
        with patch.dict(os.environ, {"POLY_DATA_DIR": "/data"}):
            cfg = Config.load_with_env("config/default.yaml")
        self.assertEqual(cfg.db_path, "/data/gabagool.db")
        self.assertEqual(cfg.log_dir, "/data/logs")


class VenueTest(unittest.TestCase):
    def test_deribit_clears_50_tokyo_does_not_clear_100(self):
        ok, _ = taker_allowed("deribit", 50)
        self.assertTrue(ok)
        ok, reason = taker_allowed("binance-tokyo", 100)
        self.assertFalse(ok)
        self.assertIn("128.5", reason)

    def test_bitstamp_clears_100_not_50(self):
        self.assertTrue(taker_allowed("bitstamp", 100)[0])
        self.assertFalse(taker_allowed("bitstamp", 50)[0])

    def test_report_blocks_okx_at_100(self):
        self.assertIn("okx 142.3ms BLOCKED", gate_report(100))
        self.assertIn("nex-l2 22.3ms ok", gate_report(50))

    def test_dispatch_refuses_a_slow_venue(self):
        bot = _bot()
        engine = Engine(bot, _cfg(), warm=False)
        rows = engine.dispatch(
            [{"token_id": "t", "price": 0.4, "size": 1, "side": "BUY"}],
            venue="binance-tokyo",
            dry_run=True,
        )
        self.assertEqual(rows, [None])


class InventoryTest(unittest.TestCase):
    def test_matched_is_not_sellable_until_confirmed_and_approved(self):
        inv = Inventory(spender_approved=False)
        inv.apply({"id": "t1", "asset_id": "tok", "size": "10", "status": "MATCHED"})
        self.assertFalse(inv.sellable("tok", 1)[0])
        inv.apply({"id": "t1", "status": "CONFIRMED", "transaction_hash": "0xabc"})
        self.assertFalse(inv.sellable("tok", 1)[0])
        inv.spender_approved = True
        self.assertTrue(inv.sellable("tok", 1)[0])
        inv.apply({"id": "t1", "status": "MATCHED"})
        self.assertEqual(inv.lots["t1"]["status"], "CONFIRMED")

    def test_failed_can_still_confirm(self):
        inv = Inventory(spender_approved=True)
        inv.apply({"id": "t2", "asset_id": "tok", "size": 4, "status": "FAILED"})
        self.assertFalse(inv.sellable("tok", 1)[0])
        inv.apply({"id": "t2", "status": "CONFIRMED", "transaction_hash": "0x2"})
        self.assertTrue(inv.sellable("tok", 1)[0])

    def test_fixed_math_size(self):
        inv = Inventory(spender_approved=True)
        inv.apply({"id": "t3", "asset_id": "tok", "size": "10000000", "status": "CONFIRMED"})
        self.assertTrue(inv.sellable("tok", 10)[0])
        self.assertFalse(inv.sellable("tok", 11)[0])


class SignAndAckTest(unittest.TestCase):
    def test_parallel_sign_beats_serial_budget(self):
        warm_signer()
        state = {"now": 0, "peak": 0}
        lock = __import__("threading").Lock()

        def sign_one(_order):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(0.02)
            with lock:
                state["now"] -= 1
            return {"ok": True}

        started = time.perf_counter()
        signed = sign_batch([{}] * 15, sign_one, hold_ms=100)
        elapsed = time.perf_counter() - started
        self.assertEqual(len(signed), 15)
        self.assertGreater(state["peak"], 1)
        self.assertLess(elapsed, 0.2)

    def test_slow_sign_is_not_sent(self):
        def sign_one(_order):
            time.sleep(0.08)
            return {"ok": True}

        with self.assertRaises(SignBudgetError):
            sign_batch([{}, {}], sign_one, hold_ms=50)

    def test_ws_push_beats_rest(self):
        bot = _bot()
        engine = Engine(bot, _cfg(), warm=False)

        def sign_one(_order):
            return {"orderID": "0xhash", "salt": "99", "wire": {"order": {"salt": 99}}}

        def post(_wires):
            engine.latch.push_ws({"salt": "99", "id": "ws-1", "status": "MATCHED"})
            time.sleep(0.3)
            return [{"success": True, "orderID": "rest-1", "status": "live"}]

        started = time.perf_counter()
        rows = engine.submit(
            [{"token_id": "1", "price": 0.4, "size": 1, "side": "BUY"}],
            sign_one=sign_one,
            post=post,
        )
        self.assertEqual(rows[0]["source"], "ws")
        self.assertEqual(rows[0]["orderID"], "ws-1")
        self.assertFalse(rows[0]["sellable"])
        self.assertLess(time.perf_counter() - started, 0.2)

    def test_rest_fallback_when_the_feed_is_quiet(self):
        bot = _bot()
        engine = Engine(bot, _cfg(), warm=False)

        def sign_one(_order):
            return {"orderID": "0xhash", "salt": "5", "wire": {"order": {"salt": 5}}}

        rows = engine.submit(
            [{"token_id": "1", "price": 0.4, "size": 1, "side": "BUY"}],
            sign_one=sign_one,
            post=lambda _wires: [{"success": True, "orderID": "rest-9", "status": "live"}],
        )
        self.assertEqual(rows[0]["source"], "rest")
        self.assertFalse(rows[0]["sellable"])

    def test_v2_signature_recovers_to_the_eoa(self):
        eth_account = __import__("eth_account")
        account = eth_account.Account.from_key("0x" + "11" * 32)
        signer = SimpleNamespace(address=account.address, wallet=account)
        cfg = _cfg()
        signed = sign_v2(signer, {"token_id": "12345", "price": 0.4, "size": 5, "side": "BUY"}, cfg)
        wire = signed["wire"]["order"]
        self.assertEqual(wire["signatureType"], 0)
        self.assertEqual(wire["maker"], account.address)
        self.assertEqual(wire["expiration"], "0")
        self.assertLess(wire["salt"], 2**53)
        from eth_account.messages import encode_typed_data
        from src.nex import ORDER_TYPES, ZERO32
        from eth_utils import to_checksum_address

        signable = encode_typed_data(
            domain_data={
                "name": "Polymarket CTF Exchange",
                "version": "3",
                "chainId": 80002,
                "verifyingContract": to_checksum_address(cfg.exchange),
            },
            message_types=ORDER_TYPES,
            message_data={
                "salt": wire["salt"],
                "maker": wire["maker"],
                "signer": wire["signer"],
                "tokenId": int(wire["tokenId"]),
                "makerAmount": int(wire["makerAmount"]),
                "takerAmount": int(wire["takerAmount"]),
                "side": 0,
                "signatureType": 0,
                "timestamp": int(wire["timestamp"]),
                "metadata": ZERO32,
                "builder": ZERO32,
            },
        )
        recovered = eth_account.Account.recover_message(signable, signature=wire["signature"])
        self.assertEqual(recovered, account.address)


if __name__ == "__main__":
    unittest.main()
