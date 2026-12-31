# Crypto Exchange Engine

A dependency-free central limit order book (CLOB) matching engine in
Python — the core mechanism behind crypto exchanges, implemented with
the real rules explicit: price-time priority, partial fills, balance
holds, maker/taker fees, risk limits, persistence, and a JSON API.

> Educational / prototyping code. Single-process and in-memory (with
> snapshot persistence); the API has no authentication or TLS. Do not
> use it to custody or trade real assets, and do not expose the API to
> a network you do not control.

## The problem

Matching-engine tutorials usually either hide the interesting parts
(price-time priority, who gets which price, how funds are reserved)
behind a framework, or use floats for money and quietly accumulate
rounding error. This project implements those rules directly, with
`Decimal` arithmetic throughout and a test for every behaviour.

## Features

- **Order types:** limit, market, and stop-limit (triggered by the
  last trade price, then matched as a limit order)
- **Time-in-force:** GTC (remainder rests), IOC (remainder cancelled),
  FOK (fill completely across levels or not at all — no partial trades)
- **Price-time priority:** best price first, earliest order first at
  the same price; trades execute at the resting (maker) order's price
- **Balance holds:** resting buys reserve quote (plus a worst-case fee
  buffer), resting sells reserve base; holds are consumed by fills,
  price improvement is refunded, cancellation releases everything —
  the same money can never back two orders or be withdrawn
- **Maker/taker fees** in basis points, credited to a fee account,
  with per-order `fees_paid` and per-trade fee breakdown
- **Risk checks** (`EngineConfig`): max order quantity/notional,
  price band vs. reference price, tick size, quantity step, minimum
  quantity, and self-trade prevention (own orders are skipped)
- **Market data:** aggregated depth (with depth limit), best bid/ask,
  spread, ticker (last/high/low/volume/change), OHLCV candles
  bucketed from the trade ledger, recent-trade queries
- **Persistence:** full JSON snapshot/restore and SQLite storage
  (`persistence.py`) — config, available/held balances, resting and
  pending-trigger orders, and the ledger all survive a restart, and
  ID sequences continue without collisions
- **REST-like JSON API** (`api_server.py`, stdlib `http.server`):
  `/health`, `/book`, `/ticker`, `/candles`, `/trades`, `/account`,
  `/orders`, `POST /deposit`, `POST /orders`, `POST /cancel`, with
  structured `{"error": ...}` responses (400/403/404)
- **CLI demo** (`cli.py demo`) and structured logging; zero
  dependencies, Python 3.9+ standard library only

## Quickstart

```bash
git clone https://github.com/arun23133/crypto-exchange-engine.git
cd crypto-exchange-engine
python3 examples/demo.py                    # fees, holds, stop-limit demo
python3 cli.py serve --port 8080            # JSON API (local demo only)
python3 -m unittest discover -s tests -v    # 40 tests
```

Real output from `python3 examples/demo.py` (trimmed):

```
Book before market buy: {'bids': [{'price': Decimal('49800'), 'quantity': Decimal('0.5')}], 'asks': [{'price': Decimal('50000'), 'quantity': Decimal('1.0')}, {'price': Decimal('50500'), 'quantity': Decimal('1.0')}]}
Spread: 200
Alice USDT available/held: 225075.1000 / 24924.9000

Market buy #4: filled, filled 1.2 BTC, fees 60.1 USDT
  trade #1: 1.0 BTC @ 50000 USDT (bob -> alice, maker fee 25.0, taker fee 50.0)
  trade #2: 0.2 BTC @ 50500 USDT (carol -> alice, maker fee 5.05, taker fee 10.1)

Stop-limit #5: pending_trigger (trigger 51000)
Stop-limit #5 after trigger trade: filled, filled 0.2 BTC
```

```python
from decimal import Decimal
from exchange_engine import EngineConfig, MatchingEngine

engine = MatchingEngine(EngineConfig(maker_fee_bps=5, taker_fee_bps=10,
                                     price_band_pct=Decimal("20")))
engine.deposit("alice", "USDT", "100000")
engine.deposit("bob", "BTC", "5")

engine.place_order("bob", "BTC/USDT", "sell", "1.0", price="50000")
order = engine.place_order("alice", "BTC/USDT", "buy", "0.5", price="51000")

print(order.status)                      # OrderStatus.FILLED (maker price)
print(engine.balance("alice", "BTC"))    # Decimal('0.5')
print(engine.held("alice", "USDT"))      # Decimal('0') — hold settled
print(engine.ticker("BTC/USDT")["last"]) # Decimal('50000')
```

## Architecture

```
exchange_engine.py  EngineConfig (fees/risk), Order/Trade dataclasses,
                    MatchingEngine: accounts+holds, matching, stop
                    triggers, market data, snapshot/restore
persistence.py      JSON snapshot files and SQLite storage
api_server.py       REST-like JSON API on stdlib http.server
cli.py              `demo` scenario and `serve` command
examples/demo.py    Runnable end-to-end demo
tests/              40 unittest cases: priority, partial fills, fees,
                    holds, IOC/FOK, stop-limit, risk checks, STP,
                    candles/ticker, JSON+SQLite round-trips, API flow
.github/workflows/  CI on Python 3.9 / 3.11 / 3.12
```

Matching loop: an incoming (taker) order repeatedly fills against the
best resting (maker) order while prices cross, settling balances,
fees, and holds on every fill and appending a `Trade` to the ledger.
Resting books are kept sorted best-first, so the head of the opposite
book is always the correct counterparty (skipping the taker's own
orders when self-trade prevention is on). After any execution, pending
stop orders are re-checked, since a triggered stop can itself move
the last price and trigger further stops.

## Honest limitations

- Single-process; the API serialises requests on a lock so threaded
  HTTP handling cannot interleave matching, but there is no
  auth/TLS/rate limiting — local experimentation only
- Stop triggers use last trade price only (no mark/index price)
- Fees are charged in quote currency only; no fee tiers or rebates
- Snapshot persistence is whole-state, not an incremental event log

## Roadmap

- [ ] WebSocket market-data stream
- [ ] Event log + replay instead of whole-state snapshots
- [ ] Per-symbol config (tick/step/fees per market)
- [ ] Post-only orders and iceberg orders

## Contributing

Issues and pull requests are welcome. Please add a failing test first
for behaviour changes, keep the standard-library-only rule, and run
`python3 -m unittest discover -s tests -v` before submitting.

## License

[MIT](LICENSE) © Arun Patil
