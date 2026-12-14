"""A finished maker quote can be replaced. An open one cannot."""

import tempfile
import time
import unittest
from pathlib import Path

from src.db import TradingDatabase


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


if __name__ == "__main__":
    unittest.main()
