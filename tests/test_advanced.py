import json, os, sys, tempfile, threading, unittest, urllib.request, urllib.error
from decimal import Decimal
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from exchange_engine import (EngineConfig, InsufficientBalance, MatchingEngine,
                             OrderStatus, RiskRejected)
import persistence
from api_server import make_server


def funded(config=None, clock=None):
    e = MatchingEngine(config, clock=clock) if clock else MatchingEngine(config)
    e.deposit("alice", "USDT", "200000")
    e.deposit("bob", "BTC", "10")
    e.deposit("carol", "BTC", "10")
    e.deposit("dave", "USDT", "100000")
    return e


class FeesAndHoldsTest(unittest.TestCase):
    def setUp(self):
        self.e = funded(EngineConfig(maker_fee_bps=5, taker_fee_bps=10))

    def test_maker_taker_fees_credited_to_fee_account(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "1", price="50000")
        buy = self.e.place_order("alice", "BTC/USDT", "buy", "1", price="50000")
        trade = self.e.ledger[0]
        self.assertEqual(trade.maker_fee, Decimal("25"))   # 0.05% of 50000
        self.assertEqual(trade.taker_fee, Decimal("50"))   # 0.10%
        self.assertEqual(buy.fees_paid, Decimal("50"))
        self.assertEqual(self.e.balance("FEES", "USDT"), Decimal("75"))
        self.assertEqual(self.e.balance("alice", "USDT"), Decimal("149950"))
        self.assertEqual(self.e.balance("bob", "USDT"), Decimal("49975"))

    def test_resting_buy_holds_funds_and_cancel_releases(self):
        order = self.e.place_order("alice", "BTC/USDT", "buy", "1", price="50000")
        # hold = 50000 * (1 + max fee 0.10%) = 50050
        self.assertEqual(self.e.held("alice", "USDT"), Decimal("50050"))
        self.assertEqual(self.e.available("alice", "USDT"), Decimal("149950"))
        with self.assertRaises(InsufficientBalance):
            self.e.withdraw("alice", "USDT", "150000")
        self.e.cancel_order(order.id, user="alice")
        self.assertEqual(self.e.held("alice", "USDT"), Decimal("0"))
        self.assertEqual(self.e.available("alice", "USDT"), Decimal("200000"))

    def test_held_funds_cannot_back_second_order(self):
        self.e.place_order("alice", "BTC/USDT", "buy", "3", price="50000")
        with self.assertRaises(InsufficientBalance):
            self.e.place_order("alice", "BTC/USDT", "buy", "2", price="50000")

    def test_price_improvement_releases_difference(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "1", price="49000")
        self.e.place_order("alice", "BTC/USDT", "buy", "1", price="50000")
        # paid 49000 + 49 taker fee; the rest of the hold came back
        self.assertEqual(self.e.held("alice", "USDT"), Decimal("0"))
        self.assertEqual(self.e.balance("alice", "USDT"), Decimal("200000") - 49049)

    def test_sell_hold_and_partial_fill(self):
        order = self.e.place_order("bob", "BTC/USDT", "sell", "2", price="50000")
        self.assertEqual(self.e.held("bob", "BTC"), Decimal("2"))
        self.e.place_order("alice", "BTC/USDT", "buy", "0.5", price="50000")
        self.assertEqual(order.status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(self.e.held("bob", "BTC"), Decimal("1.5"))


class OrderTypesTest(unittest.TestCase):
    def setUp(self):
        self.e = funded()

    def test_ioc_cancels_remainder_and_releases_hold(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "0.4", price="50000")
        order = self.e.place_order("alice", "BTC/USDT", "buy", "1",
                                   price="50000", time_in_force="ioc")
        self.assertEqual(order.status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(order.filled, Decimal("0.4"))
        self.assertIsNone(self.e.best_bid("BTC/USDT"))
        self.assertEqual(self.e.held("alice", "USDT"), Decimal("0"))

    def test_fok_rejected_when_liquidity_short(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "0.4", price="50000")
        order = self.e.place_order("alice", "BTC/USDT", "buy", "1",
                                   price="50000", time_in_force="fok")
        self.assertEqual(order.status, OrderStatus.CANCELLED)
        self.assertEqual(self.e.ledger, [])
        self.assertEqual(self.e.balance("alice", "USDT"), Decimal("200000"))

    def test_fok_fills_across_levels(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "0.6", price="50000")
        self.e.place_order("carol", "BTC/USDT", "sell", "0.6", price="50100")
        order = self.e.place_order("alice", "BTC/USDT", "buy", "1",
                                   price="50100", time_in_force="fok")
        self.assertEqual(order.status, OrderStatus.FILLED)
        self.assertEqual(len(self.e.ledger), 2)

    def test_stop_limit_triggers_on_trade_through(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "1", price="50000")
        self.e.place_order("alice", "BTC/USDT", "buy", "1", price="50000")
        stop = self.e.place_order("dave", "BTC/USDT", "buy", "0.5",
                                  price="51500", order_type="stop_limit",
                                  trigger_price="51000")
        self.assertEqual(stop.status, OrderStatus.PENDING_TRIGGER)
        self.assertEqual(self.e.held("dave", "USDT"), Decimal("25750"))
        self.e.place_order("carol", "BTC/USDT", "sell", "1", price="51000")
        self.e.place_order("alice", "BTC/USDT", "buy", "0.5", price="51000")
        self.assertEqual(stop.status, OrderStatus.FILLED)
        self.assertEqual(self.e.balance("dave", "BTC"), Decimal("0.5"))

    def test_stop_limit_cancel_releases_hold(self):
        stop = self.e.place_order("dave", "BTC/USDT", "buy", "1", price="51500",
                                  order_type="stop_limit", trigger_price="51000")
        self.e.cancel_order(stop.id, user="dave")
        self.assertEqual(self.e.held("dave", "USDT"), Decimal("0"))

    def test_stop_validation(self):
        with self.assertRaises(ValueError):
            self.e.place_order("dave", "BTC/USDT", "buy", "1", price="51500",
                               order_type="stop_limit")  # no trigger
        with self.assertRaises(ValueError):
            self.e.place_order("dave", "BTC/USDT", "buy", "1", price="51500",
                               trigger_price="51000")  # trigger on plain limit


class RiskChecksTest(unittest.TestCase):
    def test_max_notional_and_quantity(self):
        e = funded(EngineConfig(max_order_notional=10000, max_order_quantity=5))
        with self.assertRaises(RiskRejected):
            e.place_order("alice", "BTC/USDT", "buy", "1", price="50000")
        with self.assertRaises(RiskRejected):
            e.place_order("bob", "BTC/USDT", "sell", "6", price="100")

    def test_price_band_against_last_trade(self):
        e = funded(EngineConfig(price_band_pct=10))
        e.place_order("bob", "BTC/USDT", "sell", "1", price="50000")
        e.place_order("alice", "BTC/USDT", "buy", "1", price="50000")
        with self.assertRaises(RiskRejected):  # 60000 is +20% from 50000
            e.place_order("alice", "BTC/USDT", "buy", "0.1", price="60000")
        e.place_order("alice", "BTC/USDT", "buy", "0.1", price="54000")  # +8% ok

    def test_tick_and_step(self):
        e = funded(EngineConfig(tick_size="0.5", quantity_step="0.001"))
        with self.assertRaises(RiskRejected):
            e.place_order("bob", "BTC/USDT", "sell", "1", price="50000.25")
        with self.assertRaises(RiskRejected):
            e.place_order("bob", "BTC/USDT", "sell", "1.0001", price="50000")

    def test_self_trade_prevention_skips_own_order(self):
        e = funded()
        e.deposit("alice", "BTC", "5")
        e.place_order("alice", "BTC/USDT", "sell", "1", price="50000")
        e.place_order("bob", "BTC/USDT", "sell", "1", price="50100")
        buy = e.place_order("alice", "BTC/USDT", "buy", "1", price="50100")
        self.assertEqual(buy.status, OrderStatus.FILLED)
        self.assertEqual(e.ledger[0].seller, "bob")  # not herself
        self.assertEqual(e.best_ask("BTC/USDT"), Decimal("50000"))


class MarketDataTest(unittest.TestCase):
    def test_candles_and_ticker(self):
        times = iter([0, 10, 20, 70, 80, 90])  # order,order,trade,order,order,trade
        e = funded(clock=lambda: next(times))
        e.deposit("alice", "USDT", "100000")
        e.place_order("bob", "BTC/USDT", "sell", "3", price="50000")   # t=0
        e.place_order("alice", "BTC/USDT", "buy", "1", price="50000")   # t=10 trade
        e.place_order("carol", "BTC/USDT", "sell", "1", price="51000")  # t=70
        e.place_order("alice", "BTC/USDT", "buy", "1", price="51000")   # t=80: walks 50000 then 51000? no: 2 left @50000
        candles = e.candles("BTC/USDT", 60)
        self.assertEqual(len(candles), 2)
        self.assertEqual(candles[0]["volume"], Decimal("1"))
        self.assertEqual(candles[0]["close"], Decimal("50000"))
        ticker = e.ticker("BTC/USDT")
        self.assertEqual(ticker["trades"], 2)
        self.assertEqual(ticker["volume"], Decimal("2"))


class PersistenceTest(unittest.TestCase):
    def _engine_with_state(self):
        e = funded(EngineConfig(maker_fee_bps=5, taker_fee_bps=10))
        e.place_order("bob", "BTC/USDT", "sell", "1", price="50000")
        e.place_order("alice", "BTC/USDT", "buy", "0.4", price="50000")
        e.place_order("carol", "BTC/USDT", "sell", "2", price="51000")  # rests
        e.place_order("dave", "BTC/USDT", "buy", "0.5", price="52000",
                      order_type="stop_limit", trigger_price="51500")
        return e

    def _assert_restored(self, restored):
        self.assertEqual(restored.balance("alice", "BTC"), Decimal("0.4"))
        self.assertEqual(restored.held("carol", "BTC"), Decimal("2"))
        self.assertEqual(restored.best_ask("BTC/USDT"), Decimal("50000"))  # bob remainder
        self.assertEqual(len(restored.ledger), 1)
        self.assertEqual(restored.config.maker_fee_bps, Decimal("5"))
        # Matching continues: ids do not collide, resting order fills.
        order = restored.place_order("alice", "BTC/USDT", "buy", "1", price="51000")
        self.assertEqual(order.status, OrderStatus.FILLED)
        self.assertEqual(order.id, 5)
        self.assertEqual(restored.ledger[-1].id, 3)  # filled across two levels

    def test_json_roundtrip(self):
        e = self._engine_with_state()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "snap.json")
            persistence.save_json(e, path)
            self._assert_restored(persistence.load_json(path))

    def test_sqlite_roundtrip(self):
        e = self._engine_with_state()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "snap.db")
            persistence.save_sqlite(e, path)
            self._assert_restored(persistence.load_sqlite(path))
            persistence.save_sqlite(e, path)  # overwrite works
            self._assert_restored(persistence.load_sqlite(path))

    def test_bad_snapshot_rejected(self):
        with self.assertRaises(ValueError):
            MatchingEngine.restore({"version": 99})


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.server = make_server(MatchingEngine(), port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _call(self, method, path, payload=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_end_to_end_flow(self):
        self.assertEqual(self._call("GET", "/health")[1], {"status": "ok"})
        self.assertEqual(self._call("POST", "/deposit",
                                    {"user": "alice", "asset": "USDT",
                                     "amount": "100000"})[0], 201)
        self._call("POST", "/deposit", {"user": "bob", "asset": "BTC", "amount": "5"})
        status, body = self._call("POST", "/orders",
                                  {"user": "bob", "symbol": "BTC/USDT",
                                   "side": "sell", "quantity": "1", "price": "50000"})
        self.assertEqual(status, 201)
        sell_id = body["order"]["id"]
        status, body = self._call("POST", "/orders",
                                  {"user": "alice", "symbol": "BTC/USDT",
                                   "side": "buy", "quantity": "0.5",
                                   "order_type": "market"})
        self.assertEqual(body["order"]["status"], "filled")
        status, body = self._call("GET", "/ticker?symbol=BTC%2FUSDT")
        self.assertEqual(body["last"], "50000")
        status, body = self._call("GET", "/account?user=alice")
        self.assertEqual(body["balances"]["BTC"]["total"], "0.5")
        # Cancelling someone else's order is forbidden; owner's works.
        self.assertEqual(self._call("POST", "/cancel",
                                    {"order_id": sell_id, "user": "alice"})[0], 403)
        self.assertEqual(self._call("POST", "/cancel",
                                    {"order_id": sell_id, "user": "bob"})[0], 200)

    def test_error_responses(self):
        self.assertEqual(self._call("GET", "/nope")[0], 404)
        status, body = self._call("POST", "/orders", {"user": "alice"})
        self.assertEqual(status, 400)
        self.assertIn("missing", body["error"])
        status, _ = self._call("POST", "/orders",
                               {"user": "alice", "symbol": "BTC/USDT",
                                "side": "buy", "quantity": "1", "price": "50000"})
        self.assertEqual(status, 400)  # insufficient balance


if __name__ == "__main__":
    unittest.main()
