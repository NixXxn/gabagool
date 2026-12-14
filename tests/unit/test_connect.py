"""A rejected cached API key is replaced by derive, never by create."""

import tempfile
import unittest
from pathlib import Path

from src.bot import BotConfig, TradingBot
from src.client import ApiCredentials, ApiError

_KEY = "0x" + "11" * 32


class ConnectRefreshTest(unittest.TestCase):
    def _bot(self, directory: str) -> TradingBot:
        bot = TradingBot(BotConfig(
            private_key=_KEY,
            safe_address=_KEY,
            creds_path=str(Path(directory) / "api_creds.json"),
        ))
        bot.clob.sync_time = lambda: 0
        return bot

    def test_dry_run_does_not_ask_the_clob_for_the_account(self):
        bot = TradingBot(BotConfig(
            private_key=_KEY,
            safe_address=_KEY,
            dry_run=True,
            paper_balance=300,
        ))

        def refuse(*args, **kwargs):
            raise AssertionError("dry run called the CLOB")

        bot.clob.get_open_orders = refuse
        bot.clob.get_trades = refuse
        bot.clob.get_collateral_balance = refuse
        self.assertEqual(bot.get_open_orders(), [])
        self.assertEqual(bot.get_trades(), [])
        self.assertEqual(bot.available_collateral(), 300)

    def test_rejected_cache_is_replaced_by_derive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "api_creds.json"
            ApiCredentials("stale-key", "c2VjcmV0", "pass").save(str(path))
            bot = self._bot(directory)
            created = []

            def get_open_orders(market=None):
                if bot.clob.api_creds.api_key == "stale-key":
                    raise ApiError(
                        '401 Client Error: Unauthorized {"error":"Unauthorized/Invalid api key"}'
                    )
                return []

            def derive(signer, nonce=0):
                return ApiCredentials("fresh-key", "c2VjcmV0", "pass")

            bot.clob.get_open_orders = get_open_orders
            bot.clob.derive_api_key = derive
            bot.clob.create_api_key = lambda *args, **kwargs: created.append(True)
            bot.clob.create_or_derive_api_key = lambda *args, **kwargs: created.append(True)

            self.assertTrue(bot.connect())
            self.assertEqual(bot.clob.api_creds.api_key, "fresh-key")
            self.assertEqual(ApiCredentials.load(str(path)).api_key, "fresh-key")
            self.assertEqual(created, [])

    def test_same_rejected_key_does_not_create_another(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "api_creds.json"
            ApiCredentials("same-key", "c2VjcmV0", "pass").save(str(path))
            bot = self._bot(directory)
            created = []

            def get_open_orders(market=None):
                raise ApiError('401 Unauthorized/Invalid api key')

            bot.clob.get_open_orders = get_open_orders
            bot.clob.derive_api_key = lambda signer, nonce=0: ApiCredentials(
                "same-key", "c2VjcmV0", "pass"
            )
            bot.clob.create_api_key = lambda *args, **kwargs: created.append(True)

            self.assertFalse(bot.connect())
            self.assertEqual(created, [])
            self.assertEqual(ApiCredentials.load(str(path)).api_key, "same-key")


if __name__ == "__main__":
    unittest.main()
