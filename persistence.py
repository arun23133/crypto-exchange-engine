"""Persistence for the matching engine: JSON snapshots and SQLite.

Both formats store the full engine state (config, available/held
balances, every order including resting and pending-trigger stops, the
trade ledger, last prices) so a restored engine can keep matching
exactly where the original left off. Decimals are stored as strings to
avoid binary floating-point drift.
"""
from __future__ import annotations

import json
import os
import sqlite3
from typing import Union

from exchange_engine import MatchingEngine


def save_json(engine: MatchingEngine, path: str) -> None:
    """Atomically write a JSON snapshot (tmp file + rename)."""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(engine.snapshot(), fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_json(path: str) -> MatchingEngine:
    with open(path, encoding="utf-8") as fh:
        try:
            data = json.load(fh)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid snapshot JSON in {path}: {exc}") from exc
    return MatchingEngine.restore(data)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS balances (
    user TEXT NOT NULL, asset TEXT NOT NULL, kind TEXT NOT NULL,
    amount TEXT NOT NULL, PRIMARY KEY (user, asset, kind));
CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trades (id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
"""


def save_sqlite(engine: MatchingEngine, path: str) -> None:
    """Write the full snapshot into SQLite (replacing any previous one)."""
    snap = engine.snapshot()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(_SCHEMA)
        with conn:
            conn.execute("DELETE FROM meta")
            conn.execute("DELETE FROM balances")
            conn.execute("DELETE FROM orders")
            conn.execute("DELETE FROM trades")
            conn.execute("INSERT INTO meta VALUES ('version', ?)",
                         (str(snap["version"]),))
            conn.execute("INSERT INTO meta VALUES ('config', ?)",
                         (json.dumps(snap["config"]),))
            conn.execute("INSERT INTO meta VALUES ('last_price', ?)",
                         (json.dumps(snap["last_price"]),))
            for kind in ("available", "held"):
                for user, assets in snap[kind].items():
                    for asset, amount in assets.items():
                        conn.execute(
                            "INSERT INTO balances VALUES (?, ?, ?, ?)",
                            (user, asset, kind, amount))
            for order in snap["orders"]:
                conn.execute("INSERT INTO orders VALUES (?, ?)",
                             (order["id"], json.dumps(order)))
            for trade in snap["ledger"]:
                conn.execute("INSERT INTO trades VALUES (?, ?)",
                             (trade["id"], json.dumps(trade)))
    finally:
        conn.close()


def load_sqlite(path: str) -> MatchingEngine:
    if not os.path.exists(path):
        raise ValueError(f"snapshot file not found: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        if meta.get("version") != "1":
            raise ValueError("unsupported or missing snapshot in SQLite file")
        balances = {"available": {}, "held": {}}
        for user, asset, kind, amount in conn.execute(
                "SELECT user, asset, kind, amount FROM balances"):
            if kind not in balances:
                raise ValueError(f"unknown balance kind in snapshot: {kind!r}")
            balances[kind].setdefault(user, {})[asset] = amount
        orders = [json.loads(row[0]) for row in
                  conn.execute("SELECT payload FROM orders ORDER BY id")]
        ledger = [json.loads(row[0]) for row in
                  conn.execute("SELECT payload FROM trades ORDER BY id")]
    except sqlite3.Error as exc:
        raise ValueError(f"cannot read snapshot from {path}: {exc}") from exc
    except (json.JSONDecodeError, KeyError) as exc:
        raise ValueError(f"malformed snapshot in {path}: {exc}") from exc
    finally:
        conn.close()
    if "config" not in meta:
        raise ValueError("snapshot config missing in SQLite file")
    return MatchingEngine.restore({
        "version": 1, "config": json.loads(meta["config"]),
        "available": balances["available"], "held": balances["held"],
        "orders": orders, "ledger": ledger,
        "last_price": json.loads(meta.get("last_price", "{}")),
    })
