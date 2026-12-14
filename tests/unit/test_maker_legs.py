"""A finished maker quote can be replaced. An open one cannot."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from src.db import TradingDatabase
from strategies.gabagool_strategy import GabagoolStrategy


class MakerLegSaveTest(unittest.TestCase):
    def _save(self, db: TradingDatabase, market_id: str, order_id: str) -> None:
        db.maker_leg_save(
            market_id, order_id, "YES", "yes", "no",
            0.45, 10, time.time() + 10, 0, "slug",
        )

    def test_finished_quote_is_replaced(self):
        with tempfile.TemporaryDirectory() as root:
            db = TradingDatabase(str(Path(root) / "t.db"))
            self._save(db, "7790428", "first")
            db.maker_leg_finish("7790428")
            self._save(db, "7790428", "second")
            rows = db.maker_legs_open()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["order_id"], "second")
            self.assertEqual(rows[0]["status"], "open")
            db.close()

    def test_open_quote_is_left_in_place(self):
        with tempfile.TemporaryDirectory() as root:
            db = TradingDatabase(str(Path(root) / "t.db"))
            self._save(db, "7790428", "first")
            self._save(db, "7790428", "second")
            rows = db.maker_legs_open()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["order_id"], "first")
            db.close()

    def test_live_scan_drops_a_dry_run_order_without_calling_the_clob(self):
        asyncio.run(self._drops_simulated())

    async def _drops_simulated(self):
        with tempfile.TemporaryDirectory() as root:
            db = TradingDatabase(str(Path(root) / "t.db"))
            asked = []

            class Bot:
                config = type("Cfg", (), {"dry_run": False})()

                def get_order(self, order_id):
                    asked.append(order_id)
                    return None

            strategy = GabagoolStrategy(
                bot=Bot(),
                config={},
                position_tracker=None,
                risk_manager=None,
                stats_tracker=None,
                db=db,
            )
            db.maker_leg_save(
                "7790428", "dry_run_73005560", "YES", "yes", "no",
                0.45, 10, time.time() + 10, 0, "slug",
            )
            row = dict(db.maker_legs_open()[0])
            self.assertFalse(await strategy._advance_maker_body(row))
            self.assertEqual(asked, [])
            self.assertEqual(db.maker_legs_open(), [])
            db.close()


if __name__ == "__main__":
    unittest.main()
