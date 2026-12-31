"""REST-like JSON API over the matching engine (stdlib ``http.server``).

Local experimentation only: there is no authentication, TLS, or rate
limiting. Never expose this to a network you do not control, and never
use it with real assets.

Endpoints
---------
GET  /health                         -> {"status": "ok"}
GET  /book?symbol=BTC/USDT&depth=10  -> aggregated bids/asks
GET  /ticker?symbol=BTC/USDT         -> last/high/low/volume/spread
GET  /candles?symbol=BTC/USDT&interval=60
GET  /trades?symbol=BTC/USDT&limit=50
GET  /account?user=alice             -> available/held/total per asset
GET  /orders?user=alice              -> open orders
POST /deposit  {"user","asset","amount"}
POST /orders   {"user","symbol","side","quantity","price"?,
                "order_type"?,"time_in_force"?,"trigger_price"?}
POST /cancel   {"order_id","user"?}

Errors return ``{"error": "..."}`` with 400 (validation / risk /
insufficient balance), 403 (not the order owner), or 404.
"""
from __future__ import annotations

import json
import logging
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, urlparse

from exchange_engine import MatchingEngine

logger = logging.getLogger(__name__)


def _jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


MAX_BODY_BYTES = 262_144


def make_handler(engine: MatchingEngine):
    # The engine is single-process state; serialise requests so threaded
    # HTTP handling cannot interleave matching/balance updates.
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "ExchangeEngine/1.0"

        def log_message(self, fmt, *args):  # route through logging
            logger.info("%s - %s", self.address_string(), fmt % args)

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(_jsonable(payload)).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError as exc:
                raise ValueError("invalid Content-Length") from exc
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError("request body too large")
            if length == 0:
                return {}
            try:
                data = json.loads(self.rfile.read(length))
            except json.JSONDecodeError as exc:
                raise ValueError(f"request body is not valid JSON: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError("request body must be a JSON object")
            return data

        @staticmethod
        def _require(data: dict, *fields: str) -> None:
            missing = [f for f in fields if data.get(f) in (None, "")]
            if missing:
                raise ValueError(f"missing field(s): {', '.join(missing)}")

        def do_GET(self):  # noqa: N802 (stdlib naming)
            with lock:
                self._do_GET()

        def _do_GET(self):
            parsed = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            try:
                if parsed.path == "/health":
                    self._send(200, {"status": "ok"})
                elif parsed.path == "/book":
                    self._require(query, "symbol")
                    depth = int(query["depth"]) if "depth" in query else None
                    self._send(200, engine.order_book(query["symbol"], depth))
                elif parsed.path == "/ticker":
                    self._require(query, "symbol")
                    self._send(200, engine.ticker(query["symbol"]))
                elif parsed.path == "/candles":
                    self._require(query, "symbol")
                    interval = int(query.get("interval", "60"))
                    self._send(200, {"candles": engine.candles(query["symbol"], interval)})
                elif parsed.path == "/trades":
                    limit = int(query.get("limit", "50"))
                    trades = engine.recent_trades(query.get("symbol"), limit)
                    self._send(200, {"trades": [t.to_dict() for t in trades]})
                elif parsed.path == "/account":
                    self._require(query, "user")
                    self._send(200, {"user": query["user"],
                                     "balances": engine.account(query["user"])})
                elif parsed.path == "/orders":
                    orders = engine.open_orders(query.get("user"), query.get("symbol"))
                    self._send(200, {"orders": [o.to_dict() for o in orders]})
                else:
                    self._send(404, {"error": f"unknown route {parsed.path}"})
            except (ValueError, KeyError) as exc:
                self._send(400, {"error": str(exc)})

        def do_POST(self):  # noqa: N802
            with lock:
                self._do_POST()

        def _do_POST(self):
            parsed = urlparse(self.path)
            try:
                data = self._body()
                if parsed.path == "/deposit":
                    self._require(data, "user", "asset", "amount")
                    balance = engine.deposit(data["user"], data["asset"], data["amount"])
                    self._send(201, {"user": data["user"], "asset": data["asset"],
                                     "balance": balance})
                elif parsed.path == "/orders":
                    self._require(data, "user", "symbol", "side", "quantity")
                    order = engine.place_order(
                        data["user"], data["symbol"], data["side"],
                        data["quantity"], price=data.get("price"),
                        order_type=data.get("order_type", "limit"),
                        time_in_force=data.get("time_in_force", "gtc"),
                        trigger_price=data.get("trigger_price"))
                    self._send(201, {"order": order.to_dict()})
                elif parsed.path == "/cancel":
                    self._require(data, "order_id")
                    if isinstance(data["order_id"], bool) or not isinstance(data["order_id"], int):
                        raise ValueError("order_id must be an integer")
                    order = engine.cancel_order(data["order_id"], data.get("user"))
                    self._send(200, {"order": order.to_dict()})
                else:
                    self._send(404, {"error": f"unknown route {parsed.path}"})
            except PermissionError as exc:
                self._send(403, {"error": str(exc)})
            except KeyError as exc:
                self._send(404, {"error": str(exc)})
            except (ValueError, TypeError) as exc:
                self._send(400, {"error": str(exc)})

    return Handler


def make_server(engine: Optional[MatchingEngine] = None,
                host: str = "127.0.0.1", port: int = 8080) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(engine or MatchingEngine()))


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    server = make_server(host=host, port=port)
    print(f"Exchange API on http://{host}:{port} (demo only, no auth)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    serve()
