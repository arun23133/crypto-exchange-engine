import os, sys, unittest
from decimal import Decimal
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from exchange_engine import InsufficientBalance, MatchingEngine, OrderStatus, Side

class EngineTest(unittest.TestCase):
    def setUp(self):
        self.e = MatchingEngine()
        self.e.deposit("alice", "USDT", "100000")
        self.e.deposit("bob", "BTC", "10")
        self.e.deposit("carol", "BTC", "10")

    def test_non_crossing_limit_order_rests(self):
        o = self.e.place_order("alice", "BTC/USDT", "buy", "1", price="50000")
        self.assertEqual(o.status, OrderStatus.OPEN)
        self.assertEqual(self.e.best_bid("BTC/USDT"), Decimal("50000"))
        self.assertEqual(self.e.ledger, [])

    def test_crossing_orders_trade_at_maker_price(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "1", price="50000")
        buy = self.e.place_order("alice", "BTC/USDT", "buy", "1", price="51000")
        self.assertEqual(buy.status, OrderStatus.FILLED)
        self.assertEqual(len(self.e.ledger), 1)
        self.assertEqual(self.e.ledger[0].price, Decimal("50000"))  # maker price
        self.assertEqual(self.e.balance("alice", "BTC"), Decimal("1"))
        self.assertEqual(self.e.balance("alice", "USDT"), Decimal("50000"))
        self.assertEqual(self.e.balance("bob", "USDT"), Decimal("50000"))

    def test_partial_fill_rests_remainder(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "0.4", price="50000")
        buy = self.e.place_order("alice", "BTC/USDT", "buy", "1", price="50000")
        self.assertEqual(buy.status, OrderStatus.PARTIALLY_FILLED)
        self.assertEqual(buy.remaining, Decimal("0.6"))
        self.assertEqual(self.e.order_book("BTC/USDT")["bids"][0]["quantity"], Decimal("0.6"))

    def test_price_priority_beats_time(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "1", price="50100")
        self.e.place_order("carol", "BTC/USDT", "sell", "1", price="50000")
        self.e.place_order("alice", "BTC/USDT", "buy", "1", price="50200")
        self.assertEqual(self.e.ledger[0].seller, "carol")

    def test_time_priority_at_same_price(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "1", price="50000")
        self.e.place_order("carol", "BTC/USDT", "sell", "1", price="50000")
        self.e.place_order("alice", "BTC/USDT", "buy", "1", price="50000")
        self.assertEqual(self.e.ledger[0].seller, "bob")

    def test_market_order_walks_the_book(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "1", price="50000")
        self.e.place_order("carol", "BTC/USDT", "sell", "1", price="51000")
        buy = self.e.place_order("alice", "BTC/USDT", "buy", "1.5", order_type="market")
        self.assertEqual(buy.status, OrderStatus.FILLED)
        self.assertEqual([t.price for t in self.e.ledger],
                         [Decimal("50000"), Decimal("51000")])
        self.assertEqual(self.e.balance("alice", "BTC"), Decimal("1.5"))

    def test_market_order_with_no_liquidity_cancels(self):
        buy = self.e.place_order("alice", "BTC/USDT", "buy", "1", order_type="market")
        self.assertEqual(buy.status, OrderStatus.CANCELLED)
        self.assertEqual(self.e.ledger, [])

    def test_cancel_removes_from_book(self):
        o = self.e.place_order("bob", "BTC/USDT", "sell", "1", price="50000")
        self.e.cancel_order(o.id, user="bob")
        self.assertIsNone(self.e.best_ask("BTC/USDT"))
        with self.assertRaises(ValueError):
            self.e.cancel_order(o.id)

    def test_cancel_by_non_owner_rejected(self):
        o = self.e.place_order("bob", "BTC/USDT", "sell", "1", price="50000")
        with self.assertRaises(PermissionError):
            self.e.cancel_order(o.id, user="alice")

    def test_insufficient_balance_rejected(self):
        with self.assertRaises(InsufficientBalance):
            self.e.place_order("alice", "BTC/USDT", "buy", "10", price="50000")
        with self.assertRaises(InsufficientBalance):
            self.e.place_order("bob", "BTC/USDT", "sell", "99", price="50000")

    def test_validation(self):
        with self.assertRaises(ValueError):
            self.e.place_order("alice", "BTCUSDT", "buy", "1", price="1")
        with self.assertRaises(ValueError):
            self.e.place_order("alice", "BTC/USDT", "buy", "0", price="1")
        with self.assertRaises(ValueError):
            self.e.place_order("alice", "BTC/USDT", "buy", "1")  # limit needs price
        with self.assertRaises(ValueError):
            self.e.place_order("alice", "BTC/USDT", "buy", "1", price="1", order_type="market")

    def test_spread_and_depth_aggregation(self):
        self.e.place_order("bob", "BTC/USDT", "sell", "1", price="50100")
        self.e.place_order("carol", "BTC/USDT", "sell", "2", price="50100")
        self.e.place_order("alice", "BTC/USDT", "buy", "1", price="49900")
        self.assertEqual(self.e.spread("BTC/USDT"), Decimal("200"))
        self.assertEqual(self.e.order_book("BTC/USDT")["asks"],
                         [{"price": Decimal("50100"), "quantity": Decimal("3")}])

    def test_sell_into_bid_and_ledger_lookup(self):
        self.e.place_order("alice", "BTC/USDT", "buy", "2", price="50000")
        self.e.place_order("bob", "BTC/USDT", "sell", "2", price="49000")
        self.assertEqual(len(self.e.trades_for("bob")), 1)
        self.assertEqual(self.e.balance("bob", "BTC"), Decimal("8"))
        self.assertEqual(self.e.ledger[0].notional, Decimal("100000"))

if __name__ == "__main__":
    unittest.main()
