"""CLI for the exchange engine.

    python3 cli.py demo                 # scripted end-to-end scenario
    python3 cli.py serve --port 8080    # REST-like JSON API (demo, no auth)
"""
from __future__ import annotations

import argparse
import sys
from decimal import Decimal

from exchange_engine import EngineConfig, MatchingEngine


def build_demo_engine() -> MatchingEngine:
    """Engine with fees + risk limits, seeded with demo accounts."""
    engine = MatchingEngine(EngineConfig(
        maker_fee_bps=Decimal("5"),    # 0.05%
        taker_fee_bps=Decimal("10"),   # 0.10%
        max_order_notional=Decimal("500000"),
        price_band_pct=Decimal("20"),
    ))
    engine.deposit("alice", "USDT", "250000")
    engine.deposit("bob", "BTC", "5")
    engine.deposit("carol", "BTC", "5")
    engine.deposit("dave", "USDT", "50000")
    return engine


def run_demo() -> int:
    engine = build_demo_engine()
    engine.place_order("bob", "BTC/USDT", "sell", "1.0", price="50000")
    engine.place_order("carol", "BTC/USDT", "sell", "1.0", price="50500")
    engine.place_order("alice", "BTC/USDT", "buy", "0.5", price="49800")
    print("Book before market buy:", engine.order_book("BTC/USDT"))
    print("Spread:", engine.spread("BTC/USDT"))
    print("Alice USDT available/held:",
          engine.available("alice", "USDT"), "/", engine.held("alice", "USDT"))

    order = engine.place_order("alice", "BTC/USDT", "buy", "1.2",
                               order_type="market")
    print(f"\nMarket buy #{order.id}: {order.status.value}, "
          f"filled {order.filled} BTC, fees {order.fees_paid} USDT")
    for trade in engine.ledger:
        print(f"  trade #{trade.id}: {trade.quantity} BTC @ {trade.price} USDT "
              f"({trade.seller} -> {trade.buyer}, maker fee {trade.maker_fee}, "
              f"taker fee {trade.taker_fee})")

    # Stop-limit: dave arms a breakout buy; a trade through 51,000 fires it.
    stop = engine.place_order("dave", "BTC/USDT", "buy", "0.2", price="51200",
                              order_type="stop_limit", trigger_price="51000")
    print(f"\nStop-limit #{stop.id}: {stop.status.value} "
          f"(trigger {stop.trigger_price})")
    engine.place_order("carol", "BTC/USDT", "sell", "0.5", price="51000")
    engine.place_order("alice", "BTC/USDT", "buy", "1.0", price="51000")
    print(f"Stop-limit #{stop.id} after trigger trade: {stop.status.value}, "
          f"filled {stop.filled} BTC")

    print("\nTicker:", engine.ticker("BTC/USDT"))
    print("Candles (60s):", engine.candles("BTC/USDT", 60))
    for user in ("alice", "bob", "carol", "dave", "FEES"):
        print(user, {a: str(row["total"])
                     for a, row in engine.account(user).items()})
    print("Book after:", engine.order_book("BTC/USDT"))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Crypto exchange engine (demo)")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("demo", help="run the scripted demo scenario")
    serve = sub.add_parser("serve", help="run the JSON API server")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    if args.command == "serve" and not (0 <= args.port <= 65535):
        parser.error("--port must be between 0 and 65535")
    if args.command == "serve":
        from api_server import serve as run_server
        run_server(args.host, args.port)
        return 0
    return run_demo()


if __name__ == "__main__":
    sys.exit(main())
