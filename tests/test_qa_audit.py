"""QA-audit regressions: chained stops, symbol canonicalisation, validation."""
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from decimal import Decimal

from api_server import make_server
from exchange_engine import MatchingEngine, OrderStatus
from persistence import load_json, load_sqlite, save_json


class TestQaAudit(unittest.TestCase):
    def test_chained_stop_limits_do_not_crash_or_strand_orders(self):
        e = MatchingEngine()
        for u in "abcd":
            e.deposit(u, "USDT", "1000000")
            e.deposit(u, "BTC", "10")
        e.place_order("b", "BTC/USDT", "sell", "1", price="100")
        e.place_order("a", "BTC/USDT", "buy", "1", price="100")
        s1 = e.place_order("c", "BTC/USDT", "buy", "1", price="120",
                           order_type="stop_limit", trigger_price="110")
        s2 = e.place_order("d", "BTC/USDT", "buy", "1", price="130",
                           order_type="stop_limit", trigger_price="115")
        e.place_order("b", "BTC/USDT", "sell", "1", price="110")
        e.place_order("b", "BTC/USDT", "sell", "1", price="115")
        e.place_order("a", "BTC/USDT", "buy", "1", price="110")
        self.assertEqual(s1.status, OrderStatus.FILLED)
        # s2 triggered off s1's 115 trade; no asks remain, so it rests.
        self.assertEqual(s2.status, OrderStatus.OPEN)
        self.assertEqual(e.best_bid("BTC/USDT"), Decimal("130"))
        self.assertEqual(e.held("d", "USDT"), Decimal("130"))

    def test_symbol_and_asset_case_canonicalised(self):
        e = MatchingEngine()
        e.deposit("a", "usdt", "100000")
        e.deposit("b", "btc", "5")
        e.place_order("b", " btc/usdt ", "sell", "1", price="50000")
        self.assertEqual(e.best_ask("BTC/USDT"), Decimal("50000"))
        order = e.place_order("a", "BTC/usdt", "buy", "1", price="50000")
        self.assertEqual(order.status, OrderStatus.FILLED)
        self.assertEqual(e.balance("a", "BTC"), Decimal("1"))
        self.assertEqual(e.last_price("btc/USDT"), Decimal("50000"))

    def test_invalid_inputs_rejected(self):
        e = MatchingEngine()
        e.deposit("a", "USDT", "1000")
        for fn in (
            lambda: e.place_order("a", "BTC/BTC", "buy", "1", price="1"),
            lambda: e.place_order("a", "BTC/USDT", "buy", True, price="1"),
            lambda: e.place_order("a", "BTC/USDT", "buy", "nan", price="1"),
            lambda: e.place_order("a", "BTC/USDT", 123, "1", price="1"),
            lambda: e.deposit("a", "USDT", "inf"),
            lambda: e.deposit(123, "USDT", "1"),
            lambda: e.order_book("BTC/USDT", depth=0),
            lambda: e.order_book("BTC/USDT", depth=-1),
            lambda: e.candles("BTC/USDT", 0),
            lambda: e.recent_trades("BTC/USDT", -1),
            lambda: e.cancel_order(True),
            lambda: e.cancel_order(1.5),
        ):
            with self.assertRaises(ValueError):
                fn()

    def test_malformed_snapshot_rejected_as_value_error(self):
        e = MatchingEngine()
        e.deposit("a", "USDT", "1000")
        snap = e.snapshot()
        snap["available"]["a"]["USDT"] = "-5"
        with self.assertRaises(ValueError):
            MatchingEngine.restore(snap)
        snap = e.snapshot()
        del snap["orders"]
        with self.assertRaises(ValueError):
            MatchingEngine.restore(snap)

    def test_persistence_missing_sqlite_does_not_create_file(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "missing.db")
            with self.assertRaises(ValueError):
                load_sqlite(path)
            self.assertFalse(os.path.exists(path))
            e = MatchingEngine()
            e.deposit("a", "USDT", "10")
            jpath = os.path.join(td, "snap.json")
            save_json(e, jpath)
            self.assertEqual(load_json(jpath).balance("a", "USDT"), Decimal("10"))
            self.assertFalse(os.path.exists(jpath + ".tmp"))

    def test_api_rejects_bool_order_id_and_oversized_body(self):
        server = make_server(port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/cancel",
                data=json.dumps({"order_id": True}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/deposit",
                data=b"x" * 300_000, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
