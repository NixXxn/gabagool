#!/usr/bin/env python3
"""Auto payout ladder: each rung once, 20% of spendable balance."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from eth_account import Account

from src.db import TradingDatabase
from src.payout import (
    PUSD,
    PayoutService,
    balance_units,
    due_tier,
    highest_reached,
    payout_units,
    transfer_calldata,
)


ANVIL = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
PAYOUT_TO = "0x1111111111111111111111111111111111111111"


class TestLadder(unittest.TestCase):
    def test_rungs(self):
        self.assertEqual(highest_reached(149.99), 0)
        self.assertEqual(highest_reached(150), 150)
        self.assertEqual(highest_reached(199.9), 150)
        self.assertEqual(highest_reached(200), 200)
        self.assertEqual(highest_reached(349.2), 300)
        self.assertEqual(highest_reached(350), 350)
        self.assertEqual(due_tier(160, 0), 150)
        self.assertEqual(due_tier(320, 0), 300)
        self.assertEqual(due_tier(320, 300), 0)
        self.assertEqual(due_tier(210, 150), 200)

    def test_twenty_percent_of_balance(self):
        self.assertEqual(payout_units(160), 32_000_000)
        self.assertEqual(payout_units(320), 64_000_000)
        self.assertLess(payout_units(320), balance_units(320))

    def test_transfer_calldata(self):
        data = transfer_calldata(PAYOUT_TO, 32_000_000)
        self.assertTrue(data.startswith("0xa9059cbb"))
        self.assertEqual(int(data[-64:], 16), 32_000_000)
        self.assertIn("1111111111111111111111111111111111111111", data)


class _Signer:
    def __init__(self):
        self.wallet = Account.from_key(ANVIL)
        self.address = self.wallet.address
        self.chain_id = 137


class _Bot:
    def __init__(self, balance):
        self.signer = _Signer()
        self.balance = balance

        class Config:
            safe_address = "0x0000000000000000000000000000000000000001"

        self.config = Config()

    def available_collateral(self):
        return self.balance


class TestPayoutService(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.db = TradingDatabase(self.tmp.name)
        self.saved = {
            name: os.environ.get(name)
            for name in (
                "POLY_PAYOUT_ADDRESS",
                "POLY_BUILDER_API_KEY",
                "POLY_BUILDER_API_SECRET",
                "POLY_BUILDER_API_PASSPHRASE",
            )
        }

    def tearDown(self):
        self.db.close()
        os.unlink(self.tmp.name)
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def _enable(self):
        os.environ["POLY_PAYOUT_ADDRESS"] = PAYOUT_TO
        os.environ["POLY_BUILDER_API_KEY"] = "key"
        os.environ["POLY_BUILDER_API_SECRET"] = "c2VjcmV0"
        os.environ["POLY_BUILDER_API_PASSPHRASE"] = "pass"

    def test_off_without_address(self):
        os.environ.pop("POLY_PAYOUT_ADDRESS", None)
        bot = _Bot(320)
        service = PayoutService(bot, self.db, dry_run=False)
        service._request = lambda *args, **kwargs: self.fail("request")
        service.tick()
        self.assertEqual(self.db.payout_high_water(), 0)
        self.assertFalse(service.blocks_entries())

    def test_dry_run_does_not_record(self):
        os.environ["POLY_PAYOUT_ADDRESS"] = PAYOUT_TO
        bot = _Bot(160)
        service = PayoutService(bot, self.db, dry_run=True)
        service._request = lambda *args, **kwargs: self.fail("request")
        self.assertFalse(service.blocks_entries())
        service.tick()
        service.tick()
        self.assertEqual(self.db.payout_high_water(), 0)
        self.assertFalse(service.blocks_entries())

    def test_missing_builder_keys_does_not_send(self):
        os.environ["POLY_PAYOUT_ADDRESS"] = PAYOUT_TO
        for name in (
            "POLY_BUILDER_API_KEY",
            "POLY_BUILDER_API_SECRET",
            "POLY_BUILDER_API_PASSPHRASE",
        ):
            os.environ.pop(name, None)
        bot = _Bot(320)
        service = PayoutService(bot, self.db, dry_run=False)
        service._request = lambda *args, **kwargs: self.fail("request")
        service.tick()
        self.assertEqual(self.db.payout_high_water(), 0)

    def test_jump_pays_once_and_a_failure_can_retry(self):
        self._enable()
        bot = _Bot(320)
        service = PayoutService(bot, self.db, dry_run=False)
        posts = []
        polls = {"n": 0}

        def fake(method, path, params=None, body=""):
            if path.endswith("/params"):
                return {"nonce": "3"}
            if method == "POST":
                posts.append(body)
                return {"transactionID": f"tx-{len(posts)}", "state": "STATE_NEW"}
            polls["n"] += 1
            if polls["n"] == 1:
                return {"state": "STATE_FAILED", "error_msg": "boom"}
            return {"state": "STATE_CONFIRMED", "transaction_hash": "0xabc"}

        service._request = fake
        service.tick()
        self.assertEqual(len(posts), 1)
        self.assertEqual(self.db.payout_high_water(), 300)
        body = posts[0]
        self.assertIn(PAYOUT_TO[2:].lower(), body)
        self.assertIn(PUSD, body)
        self.assertIn("a9059cbb", body)
        self.assertNotIn(ANVIL, body)

        service.tick()
        self.assertEqual(self.db.payout_high_water(), 0)

        service.tick()
        self.assertEqual(len(posts), 2)
        self.assertEqual(self.db.payout_high_water(), 300)

        service.tick()
        self.assertEqual(self.db.payout_high_water(), 300)
        row = self.db.conn.execute(
            "SELECT status, tx_hash, amount_units FROM payouts WHERE status = 'confirmed'"
        ).fetchone()
        self.assertEqual(row["status"], "confirmed")
        self.assertEqual(row["tx_hash"], "0xabc")
        self.assertEqual(row["amount_units"], 64_000_000)

        service.tick()
        self.assertEqual(len(posts), 2)

    def test_pauses_entries_around_a_live_payout(self):
        self._enable()
        bot = _Bot(320)
        service = PayoutService(bot, self.db, dry_run=False)
        posts = []

        def fake(method, path, params=None, body=""):
            if path.endswith("/params"):
                return {"nonce": "3"}
            if method == "POST":
                posts.append(body)
                return {"transactionID": "tx-1", "state": "STATE_NEW"}
            return {"state": "STATE_CONFIRMED", "transaction_hash": "0xabc"}

        service._request = fake
        with self.assertLogs("payout", level="INFO") as captured:
            # Due rung pauses before anything is sent.
            self.assertTrue(service.blocks_entries())
            self.assertTrue(service.blocks_entries())
            self.assertEqual(posts, [])
            self.assertEqual(self.db.payout_high_water(), 0)

            service.tick()
            self.assertEqual(len(posts), 1)
            self.assertIsNotNone(self.db.payout_pending())

            # Pending keeps entries paused, and does not send again.
            self.assertTrue(service.blocks_entries())
            self.assertEqual(len(posts), 1)

            service.tick()
            self.assertIsNone(self.db.payout_pending())
            self.assertEqual(self.db.payout_high_water(), 300)

            # One further check stays paused, then trading resumes.
            bot.balance = 256
            self.assertTrue(service.blocks_entries())
            self.assertFalse(service.blocks_entries())
            self.assertEqual(len(posts), 1)

            # A later rung can pause again, once.
            bot.balance = 400
            self.assertTrue(service.blocks_entries())

        paused = [line for line in captured.output if "Trading paused for payout" in line]
        self.assertEqual(len(paused), 2)
