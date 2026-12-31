"""A dependency-free crypto matching engine (educational / prototyping).

Implements a central limit order book (CLOB) with price-time priority:

* Order types: limit, market, stop-limit (triggered by last trade price)
* Time-in-force: GTC (rest), IOC (fill what you can, cancel the rest),
  FOK (fill completely or not at all)
* Maker/taker fees in basis points, credited to a fee account
* Balance holds: resting orders reserve funds, released on fill/cancel,
  so the same money can never back two orders
* Risk checks: max order quantity / notional, price band around the
  reference price, tick size, quantity step, self-trade prevention
* Market data: aggregated depth, ticker, OHLCV candles from the ledger
* JSON snapshot / restore (see ``persistence.py`` for SQLite storage)
* Append-only trade ledger; all money/quantities are ``Decimal``

This is single-process and in-memory. It has no authentication and must
not be used to custody or trade real assets. ``api_server.py`` exposes a
small REST-like JSON API on top for local experimentation only.
"""
from __future__ import annotations

import itertools
import logging
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Callable, Dict, Iterable, List, Optional, Union

logger = logging.getLogger(__name__)

Number = Union[int, float, str, Decimal]
ZERO = Decimal("0")


def _dec(value: Number, name: str) -> Decimal:
    """Coerce ``value`` to a finite Decimal or raise ``ValueError``."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a number, got {value!r}")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} must be a number, got {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    if result and abs(result.adjusted()) > 50:
        raise ValueError(f"{name} is outside the supported magnitude range")
    return result


def _clean_user(user) -> str:
    if not isinstance(user, str) or not user.strip():
        raise ValueError("user must be a non-empty string")
    return user.strip()


def _clean_asset(asset) -> str:
    if not isinstance(asset, str) or not asset.strip():
        raise ValueError("asset must be a non-empty string")
    return asset.strip().upper()


class Side(Enum):
    BUY = "buy"
    SELL = "sell"

    @property
    def opposite(self) -> "Side":
        return Side.SELL if self is Side.BUY else Side.BUY


class OrderType(Enum):
    LIMIT = "limit"
    MARKET = "market"
    STOP_LIMIT = "stop_limit"


class TimeInForce(Enum):
    GTC = "gtc"   # good-till-cancelled: remainder rests on the book
    IOC = "ioc"   # immediate-or-cancel: remainder is cancelled
    FOK = "fok"   # fill-or-kill: all of it, immediately, or nothing


class OrderStatus(Enum):
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    PENDING_TRIGGER = "pending_trigger"  # stop-limit not yet triggered


class InsufficientBalance(ValueError):
    """Raised when an account cannot fund an order (incl. fees/holds)."""


class RiskRejected(ValueError):
    """Raised when an order breaches a configured risk limit."""


@dataclass(frozen=True)
class EngineConfig:
    """Fees and risk limits. Defaults preserve a plain, feeless engine.

    ``price_band_pct`` rejects limit prices further than that percentage
    from the reference price (last trade, else mid, else no check).
    ``tick_size`` / ``quantity_step`` of 0 disable those checks.
    """

    maker_fee_bps: Decimal = ZERO
    taker_fee_bps: Decimal = ZERO
    fee_account: str = "FEES"
    max_order_quantity: Optional[Decimal] = None
    max_order_notional: Optional[Decimal] = None
    price_band_pct: Optional[Decimal] = None
    tick_size: Decimal = ZERO
    quantity_step: Decimal = ZERO
    min_quantity: Decimal = ZERO
    prevent_self_trade: bool = True

    def __post_init__(self) -> None:
        for name in ("maker_fee_bps", "taker_fee_bps"):
            value = _dec(getattr(self, name), name)
            if value < 0 or value >= 10_000:
                raise ValueError(f"{name} must be in [0, 10000) bps")
            object.__setattr__(self, name, value)
        for name in ("max_order_quantity", "max_order_notional", "price_band_pct"):
            value = getattr(self, name)
            if value is not None:
                value = _dec(value, name)
                if value <= 0:
                    raise ValueError(f"{name} must be positive")
                object.__setattr__(self, name, value)
        if not isinstance(self.fee_account, str) or not self.fee_account.strip():
            raise ValueError("fee_account must be a non-empty string")
        object.__setattr__(self, "fee_account", self.fee_account.strip())
        if not isinstance(self.prevent_self_trade, bool):
            raise ValueError("prevent_self_trade must be a boolean")
        for name in ("tick_size", "quantity_step", "min_quantity"):
            value = _dec(getattr(self, name), name)
            if value < 0:
                raise ValueError(f"{name} must be non-negative")
            object.__setattr__(self, name, value)

    @property
    def max_fee_rate(self) -> Decimal:
        return max(self.maker_fee_bps, self.taker_fee_bps) / Decimal("10000")


@dataclass
class Order:
    id: int
    user: str
    symbol: str          # e.g. "BTC/USDT" -> base BTC, quote USDT
    side: Side
    order_type: OrderType
    quantity: Decimal
    price: Optional[Decimal]          # limit price; None for market
    sequence: int
    time_in_force: TimeInForce = TimeInForce.GTC
    trigger_price: Optional[Decimal] = None   # stop-limit only
    remaining: Decimal = field(init=False)
    status: OrderStatus = OrderStatus.OPEN
    created_at: float = 0.0
    # Funds reserved for this order (asset + amount still held).
    hold_asset: Optional[str] = None
    hold_remaining: Decimal = ZERO
    fees_paid: Decimal = ZERO

    def __post_init__(self) -> None:
        self.remaining = self.quantity

    @property
    def filled(self) -> Decimal:
        return self.quantity - self.remaining

    @property
    def is_open(self) -> bool:
        return self.status in (
            OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED,
            OrderStatus.PENDING_TRIGGER)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "user": self.user, "symbol": self.symbol,
            "side": self.side.value, "order_type": self.order_type.value,
            "time_in_force": self.time_in_force.value,
            "quantity": str(self.quantity), "remaining": str(self.remaining),
            "filled": str(self.filled),
            "price": None if self.price is None else str(self.price),
            "trigger_price": (None if self.trigger_price is None
                              else str(self.trigger_price)),
            "status": self.status.value, "fees_paid": str(self.fees_paid),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class Trade:
    id: int
    symbol: str
    price: Decimal
    quantity: Decimal
    buyer: str
    seller: str
    buy_order_id: int
    sell_order_id: int
    sequence: int
    timestamp: float = 0.0
    maker_fee: Decimal = ZERO   # quote currency, paid by the maker side
    taker_fee: Decimal = ZERO   # quote currency, paid by the taker side
    taker_side: Side = Side.BUY

    @property
    def notional(self) -> Decimal:
        return self.price * self.quantity

    def to_dict(self) -> dict:
        return {
            "id": self.id, "symbol": self.symbol, "price": str(self.price),
            "quantity": str(self.quantity), "notional": str(self.notional),
            "buyer": self.buyer, "seller": self.seller,
            "buy_order_id": self.buy_order_id,
            "sell_order_id": self.sell_order_id,
            "timestamp": self.timestamp,
            "maker_fee": str(self.maker_fee), "taker_fee": str(self.taker_fee),
            "taker_side": self.taker_side.value,
        }


class MatchingEngine:
    """Price-time priority matching engine for BASE/QUOTE symbols.

    Balances are split into *available* and *held*. ``balance()`` returns
    the total; ``available()`` / ``held()`` expose the split. A resting
    buy holds ``quantity * limit_price`` quote (plus a worst-case fee
    buffer); a resting sell holds ``quantity`` base. Holds are consumed
    by fills and released on cancellation.
    """

    def __init__(self, config: Optional[EngineConfig] = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.config = config or EngineConfig()
        self._clock = clock
        self._order_ids = itertools.count(1)
        self._trade_ids = itertools.count(1)
        self._sequence = itertools.count(1)
        self._available: Dict[str, Dict[str, Decimal]] = {}
        self._held: Dict[str, Dict[str, Decimal]] = {}
        self.orders: Dict[int, Order] = {}
        self._books: Dict[str, Dict[Side, List[Order]]] = {}
        self._stops: Dict[str, List[Order]] = {}
        self.ledger: List[Trade] = []
        self._last_price: Dict[str, Decimal] = {}
        self._checking_stops: set = set()

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------
    def deposit(self, user: str, asset: str, amount: Number) -> Decimal:
        user, asset = _clean_user(user), _clean_asset(asset)
        amount = _dec(amount, "amount")
        if amount <= 0:
            raise ValueError("deposit amount must be positive")
        self._move_available(user, asset, amount)
        return self.balance(user, asset)

    def withdraw(self, user: str, asset: str, amount: Number) -> Decimal:
        """Withdraw from *available* funds only (held funds are locked)."""
        user, asset = _clean_user(user), _clean_asset(asset)
        amount = _dec(amount, "amount")
        if amount <= 0:
            raise ValueError("withdraw amount must be positive")
        if self.available(user, asset) < amount:
            raise InsufficientBalance(
                f"{user} has {self.available(user, asset)} {asset} available "
                f"({self.held(user, asset)} held), cannot withdraw {amount}")
        self._move_available(user, asset, -amount)
        return self.balance(user, asset)

    def balance(self, user: str, asset: str) -> Decimal:
        """Total balance (available + held)."""
        return self.available(user, asset) + self.held(user, asset)

    def available(self, user: str, asset: str) -> Decimal:
        value = self._available.get(_clean_user(user), {}).get(_clean_asset(asset), ZERO)
        return ZERO if value == 0 else value

    def held(self, user: str, asset: str) -> Decimal:
        value = self._held.get(_clean_user(user), {}).get(_clean_asset(asset), ZERO)
        return ZERO if value == 0 else value

    def account(self, user: str) -> Dict[str, dict]:
        user = _clean_user(user)
        assets = set(self._available.get(user, {})) | set(self._held.get(user, {}))
        return {a: {"available": self.available(user, a),
                    "held": self.held(user, a),
                    "total": self.balance(user, a)} for a in sorted(assets)}

    @property
    def balances(self) -> Dict[str, Dict[str, Decimal]]:
        """Total balances per user/asset (backwards-compatible view)."""
        users = set(self._available) | set(self._held)
        return {u: {a: row["total"] for a, row in self.account(u).items()}
                for u in users}

    def _move_available(self, user: str, asset: str, delta: Decimal) -> None:
        account = self._available.setdefault(user, {})
        account[asset] = account.get(asset, ZERO) + delta

    def _move_held(self, user: str, asset: str, delta: Decimal) -> None:
        account = self._held.setdefault(user, {})
        account[asset] = account.get(asset, ZERO) + delta

    def _place_hold(self, order: Order, asset: str, amount: Decimal) -> None:
        if amount <= 0:
            return
        if self.available(order.user, asset) < amount:
            raise InsufficientBalance(
                f"{order.user} has {self.available(order.user, asset)} {asset} "
                f"available, needs {amount} (incl. fee buffer)")
        self._move_available(order.user, asset, -amount)
        self._move_held(order.user, asset, amount)
        order.hold_asset, order.hold_remaining = asset, amount

    def _release_hold(self, order: Order, amount: Optional[Decimal] = None) -> None:
        """Return held funds (all remaining, or ``amount``) to available."""
        if order.hold_asset is None or order.hold_remaining <= 0:
            return
        amount = order.hold_remaining if amount is None else min(amount, order.hold_remaining)
        if amount <= 0:
            return
        self._move_held(order.user, order.hold_asset, -amount)
        self._move_available(order.user, order.hold_asset, amount)
        order.hold_remaining -= amount

    def _consume_hold(self, order: Order, amount: Decimal) -> Decimal:
        """Spend up to ``amount`` of the hold; returns the amount spent.

        Any shortfall must be covered from available funds by the caller.
        """
        spent = min(amount, order.hold_remaining)
        if spent > 0 and order.hold_asset is not None:
            self._move_held(order.user, order.hold_asset, -spent)
            order.hold_remaining -= spent
        return spent

    # ------------------------------------------------------------------
    # Order entry
    # ------------------------------------------------------------------
    def place_order(
        self,
        user: str,
        symbol: str,
        side: Union[Side, str],
        quantity: Number,
        price: Optional[Number] = None,
        order_type: Union[OrderType, str] = OrderType.LIMIT,
        time_in_force: Union[TimeInForce, str] = TimeInForce.GTC,
        trigger_price: Optional[Number] = None,
    ) -> Order:
        """Place an order, matching immediately where possible.

        Stop-limit orders rest off-book until the last trade price crosses
        ``trigger_price``, then behave as limit orders. IOC remainders are
        cancelled; FOK orders that cannot fill completely are cancelled
        with no trades. Returns the resulting order.
        """
        try:
            side = Side(side) if isinstance(side, str) else side
            order_type = OrderType(order_type) if isinstance(order_type, str) else order_type
            tif = (TimeInForce(time_in_force)
                   if isinstance(time_in_force, str) else time_in_force)
        except ValueError as exc:
            raise ValueError(f"invalid side/order_type/time_in_force: {exc}") from exc
        if not isinstance(side, Side) or not isinstance(order_type, OrderType) \
                or not isinstance(tif, TimeInForce):
            raise ValueError("side, order_type and time_in_force must be valid values")
        user = _clean_user(user)
        base, quote = self._split(symbol)
        symbol = f"{base}/{quote}"
        qty = _dec(quantity, "quantity")
        if qty <= 0:
            raise ValueError("quantity must be positive")
        limit_price: Optional[Decimal] = None
        trigger: Optional[Decimal] = None
        if order_type is OrderType.MARKET:
            if price is not None or trigger_price is not None:
                raise ValueError("market orders must not specify a price")
            if tif is TimeInForce.GTC:
                tif = TimeInForce.IOC  # market orders never rest
        else:
            if price is None:
                raise ValueError("limit/stop-limit orders require a price")
            limit_price = _dec(price, "price")
            if limit_price <= 0:
                raise ValueError("price must be positive")
            if order_type is OrderType.STOP_LIMIT:
                if trigger_price is None:
                    raise ValueError("stop-limit orders require a trigger_price")
                trigger = _dec(trigger_price, "trigger_price")
                if trigger <= 0:
                    raise ValueError("trigger_price must be positive")
            elif trigger_price is not None:
                raise ValueError("trigger_price is only for stop-limit orders")
        self._risk_checks(symbol, qty, limit_price)

        order = Order(
            id=next(self._order_ids), user=user, symbol=symbol, side=side,
            order_type=order_type, quantity=qty, price=limit_price,
            sequence=next(self._sequence), time_in_force=tif,
            trigger_price=trigger, created_at=self._clock(),
        )
        # Reserve funds before matching so fills/cancels are always funded.
        # Market orders are funded fill-by-fill from available balance.
        if order_type is not OrderType.MARKET:
            if side is Side.BUY:
                hold = qty * limit_price * (1 + self.config.max_fee_rate)
                self._place_hold(order, quote, hold)
            else:
                self._place_hold(order, base, qty)
        elif side is Side.SELL and self.available(user, base) < qty:
            raise InsufficientBalance(
                f"{user} has {self.available(user, base)} {base} available, needs {qty}")

        self.orders[order.id] = order
        logger.info("order %s %s %s %s %s @ %s (%s/%s)", order.id, user,
                    side.value, qty, symbol, limit_price,
                    order_type.value, tif.value)

        if order_type is OrderType.STOP_LIMIT and not self._stop_triggered(order):
            order.status = OrderStatus.PENDING_TRIGGER
            self._stops.setdefault(symbol, []).append(order)
            return order
        self._execute(order, base, quote)
        return order

    def _execute(self, order: Order, base: str, quote: str) -> None:
        """Match a (possibly just-triggered) order and settle its status."""
        if order.time_in_force is TimeInForce.FOK and not self._can_fully_fill(order):
            self._release_hold(order)
            order.status = OrderStatus.CANCELLED
            logger.info("order %s FOK cancelled: insufficient liquidity", order.id)
            return
        self._match(order, base, quote)
        if order.remaining == 0:
            order.status = OrderStatus.FILLED
            self._release_hold(order)  # leftover fee buffer / price improvement
        elif order.time_in_force in (TimeInForce.IOC, TimeInForce.FOK) \
                or order.order_type is OrderType.MARKET:
            order.status = (OrderStatus.CANCELLED if order.filled == 0
                            else OrderStatus.PARTIALLY_FILLED)
            self._release_hold(order)
        else:
            order.status = (OrderStatus.PARTIALLY_FILLED if order.filled
                            else OrderStatus.OPEN)
            self._rest(order)
        self._check_stops(order.symbol)

    def _risk_checks(self, symbol: str, qty: Decimal,
                     price: Optional[Decimal]) -> None:
        cfg = self.config
        if qty < cfg.min_quantity:
            raise RiskRejected(f"quantity {qty} below minimum {cfg.min_quantity}")
        if cfg.quantity_step and qty % cfg.quantity_step != 0:
            raise RiskRejected(f"quantity {qty} is not a multiple of step {cfg.quantity_step}")
        if cfg.max_order_quantity is not None and qty > cfg.max_order_quantity:
            raise RiskRejected(
                f"quantity {qty} exceeds max order quantity {cfg.max_order_quantity}")
        if price is not None:
            if cfg.tick_size and price % cfg.tick_size != 0:
                raise RiskRejected(f"price {price} is not a multiple of tick {cfg.tick_size}")
            if cfg.max_order_notional is not None and qty * price > cfg.max_order_notional:
                raise RiskRejected(
                    f"notional {qty * price} exceeds max {cfg.max_order_notional}")
            if cfg.price_band_pct is not None:
                reference = self._reference_price(symbol)
                if reference:
                    deviation = abs(price - reference) / reference * 100
                    if deviation > cfg.price_band_pct:
                        raise RiskRejected(
                            f"price {price} is {deviation:.2f}% from reference "
                            f"{reference}, outside the {cfg.price_band_pct}% band")

    def _reference_price(self, symbol: str) -> Optional[Decimal]:
        if symbol in self._last_price:
            return self._last_price[symbol]
        bid, ask = self.best_bid(symbol), self.best_ask(symbol)
        if bid is not None and ask is not None:
            return (bid + ask) / 2
        return bid or ask

    def _crosses(self, taker: Order, maker_price: Decimal) -> bool:
        if taker.order_type is OrderType.MARKET:
            return True
        return (taker.price >= maker_price if taker.side is Side.BUY
                else taker.price <= maker_price)

    def _fillable(self, taker: Order) -> Decimal:
        """Quantity executable right now (respecting STP and market funds)."""
        base, quote = self._split(taker.symbol)
        total, budget = ZERO, None
        if taker.side is Side.BUY and taker.order_type is OrderType.MARKET:
            budget = self.available(taker.user, quote)
        for maker in self._book(taker.symbol)[taker.side.opposite]:
            if not self._crosses(taker, maker.price):
                break
            if self.config.prevent_self_trade and maker.user == taker.user:
                continue
            qty = maker.remaining
            if budget is not None:
                unit_cost = maker.price * (1 + self.config.taker_fee_bps / 10_000)
                qty = min(qty, budget / unit_cost)
                if self.config.quantity_step:
                    qty = (qty // self.config.quantity_step) * self.config.quantity_step
                budget -= qty * unit_cost
            total += qty
            if total >= taker.quantity:
                break
        return total

    def _can_fully_fill(self, taker: Order) -> bool:
        return self._fillable(taker) >= taker.quantity

    def _match(self, taker: Order, base: str, quote: str) -> None:
        book = self._book(taker.symbol)[taker.side.opposite]
        index = 0
        while taker.remaining > 0 and index < len(book):
            maker = book[index]  # best price, then earliest sequence
            if not self._crosses(taker, maker.price):
                break
            if self.config.prevent_self_trade and maker.user == taker.user:
                index += 1  # skip own order; it stays resting
                continue
            fill_qty = min(taker.remaining, maker.remaining)
            buyer = taker.user if taker.side is Side.BUY else maker.user
            if taker.side is Side.BUY and taker.order_type is OrderType.MARKET:
                unit_cost = maker.price * (1 + self.config.taker_fee_bps / 10_000)
                affordable = self.available(buyer, quote) / unit_cost
                if self.config.quantity_step:
                    affordable = (affordable // self.config.quantity_step) \
                        * self.config.quantity_step
                if affordable <= 0:
                    break
                fill_qty = min(fill_qty, affordable)
            self._settle(taker, maker, base, quote, maker.price, fill_qty)
            if maker.remaining == 0:
                maker.status = OrderStatus.FILLED
                self._release_hold(maker)
                book.pop(index)
            else:
                maker.status = OrderStatus.PARTIALLY_FILLED
                index += 1

    def _settle(self, taker: Order, maker: Order, base: str, quote: str,
                price: Decimal, qty: Decimal) -> None:
        """Settle one fill at the maker price, charging maker/taker fees.

        Buyer pays notional + buyer fee in quote; seller receives
        notional - seller fee. Fees go to the configured fee account.
        Resting (maker) funds come out of their hold; a limit taker's
        funds come out of its hold, a market taker's from available.
        """
        notional = price * qty
        maker_fee = notional * self.config.maker_fee_bps / 10_000
        taker_fee = notional * self.config.taker_fee_bps / 10_000
        buy_order = taker if taker.side is Side.BUY else maker
        sell_order = maker if taker.side is Side.BUY else taker
        buyer_fee = taker_fee if taker.side is Side.BUY else maker_fee
        seller_fee = maker_fee if taker.side is Side.BUY else taker_fee
        buyer, seller = buy_order.user, sell_order.user

        # Buyer quote out: hold first (limit), then available (market).
        due = notional + buyer_fee
        spent = self._consume_hold(buy_order, due) \
            if buy_order.order_type is not OrderType.MARKET else ZERO
        if due > spent:
            self._move_available(buyer, quote, -(due - spent))
        # Price improvement: a limit buy filled below its limit frees the
        # difference for the filled quantity back to available.
        if buy_order.order_type is not OrderType.MARKET and buy_order.price > price:
            buffer = qty * buy_order.price * (1 + self.config.max_fee_rate)
            self._release_hold(buy_order, buffer - due)
        self._move_available(buyer, base, qty)
        buy_order.fees_paid += buyer_fee

        # Seller base out: hold first (limit), then available (market).
        spent_base = self._consume_hold(sell_order, qty) \
            if sell_order.order_type is not OrderType.MARKET else ZERO
        if qty > spent_base:
            self._move_available(seller, base, -(qty - spent_base))
        self._move_available(seller, quote, notional - seller_fee)
        sell_order.fees_paid += seller_fee

        total_fees = maker_fee + taker_fee
        if total_fees:
            self._move_available(self.config.fee_account, quote, total_fees)

        taker.remaining -= qty
        maker.remaining -= qty
        self._last_price[taker.symbol] = price
        trade = Trade(
            id=next(self._trade_ids), symbol=taker.symbol, price=price,
            quantity=qty, buyer=buyer, seller=seller,
            buy_order_id=buy_order.id, sell_order_id=sell_order.id,
            sequence=next(self._sequence), timestamp=self._clock(),
            maker_fee=maker_fee, taker_fee=taker_fee, taker_side=taker.side)
        self.ledger.append(trade)
        logger.info("trade %s %s %s @ %s (%s -> %s)", trade.id, qty,
                    taker.symbol, price, seller, buyer)

    def _rest(self, order: Order) -> None:
        book = self._book(order.symbol)[order.side]
        book.append(order)
        if order.side is Side.BUY:
            book.sort(key=lambda o: (-o.price, o.sequence))
        else:
            book.sort(key=lambda o: (o.price, o.sequence))

    # ------------------------------------------------------------------
    # Stop-limit triggers
    # ------------------------------------------------------------------
    def _stop_triggered(self, order: Order) -> bool:
        last = self._last_price.get(order.symbol)
        if last is None:
            return False
        return (last >= order.trigger_price if order.side is Side.BUY
                else last <= order.trigger_price)

    def _check_stops(self, symbol: str) -> None:
        """Trigger stop orders whose price the last trade has crossed.

        Triggering can create trades that trigger further stops, so loop
        until a full pass triggers nothing. Each order triggers once.
        """
        symbol = self._canonical(symbol)
        if symbol in self._checking_stops:
            # Re-entrant call from a triggered stop's own execution: the
            # outer loop rescans until a full pass triggers nothing, so
            # chained stops are picked up there exactly once.
            return
        base, quote = self._split(symbol)
        self._checking_stops.add(symbol)
        try:
            progressed = True
            while progressed:
                progressed = False
                for order in list(self._stops.get(symbol, [])):
                    if order not in self._stops.get(symbol, []):
                        continue
                    if self._stop_triggered(order):
                        self._stops[symbol].remove(order)
                        order.status = OrderStatus.OPEN
                        logger.info("stop order %s triggered at %s",
                                    order.id, self._last_price.get(symbol))
                        self._execute(order, base, quote)
                        progressed = True
        finally:
            self._checking_stops.discard(symbol)

    def cancel_order(self, order_id: int, user: Optional[str] = None) -> Order:
        if isinstance(order_id, bool) or not isinstance(order_id, int):
            raise ValueError("order_id must be an integer")
        if user is not None:
            user = _clean_user(user)
        order = self.orders.get(order_id)
        if order is None:
            raise KeyError(f"unknown order id {order_id}")
        if user is not None and order.user != user:
            raise PermissionError("only the order owner can cancel it")
        book = self._book(order.symbol)[order.side]
        stops = self._stops.get(order.symbol, [])
        if order in book:
            book.remove(order)
        elif order in stops:
            stops.remove(order)
        else:
            raise ValueError(f"order {order_id} is {order.status.value}, cannot cancel")
        order.status = OrderStatus.CANCELLED
        self._release_hold(order)
        return order

    def open_orders(self, user: Optional[str] = None,
                    symbol: Optional[str] = None) -> List[Order]:
        if user is not None:
            user = _clean_user(user)
        if symbol is not None:
            symbol = self._canonical(symbol)
        return [o for o in self.orders.values() if o.is_open
                and (user is None or o.user == user)
                and (symbol is None or o.symbol == symbol)]

    # ------------------------------------------------------------------
    # Market data
    # ------------------------------------------------------------------
    def _book(self, symbol: str) -> Dict[Side, List[Order]]:
        return self._books.setdefault(symbol, {Side.BUY: [], Side.SELL: []})

    @staticmethod
    def _split(symbol: str) -> tuple:
        parts = symbol.split("/") if isinstance(symbol, str) else []
        if len(parts) != 2 or not all(p.strip() for p in parts):
            raise ValueError(f"symbol must look like 'BTC/USDT', got {symbol!r}")
        base, quote = parts[0].strip().upper(), parts[1].strip().upper()
        import re
        if not all(re.fullmatch(r"[A-Z0-9][A-Z0-9._-]*", p) for p in (base, quote)):
            raise ValueError(f"symbol must look like 'BTC/USDT', got {symbol!r}")
        if base == quote:
            raise ValueError("base and quote assets must differ")
        return base, quote

    @classmethod
    def _canonical(cls, symbol: str) -> str:
        base, quote = cls._split(symbol)
        return f"{base}/{quote}"

    def order_book(self, symbol: str, depth: Optional[int] = None) -> Dict[str, List[dict]]:
        """Aggregated depth: [{'price': Decimal, 'quantity': Decimal}, ...]."""
        if depth is not None and (isinstance(depth, bool)
                                  or not isinstance(depth, int) or depth <= 0):
            raise ValueError("depth must be a positive integer")
        book = self._book(self._canonical(symbol))

        def aggregate(orders: Iterable[Order]) -> List[dict]:
            levels: Dict[Decimal, Decimal] = {}
            for o in orders:
                levels[o.price] = levels.get(o.price, ZERO) + o.remaining
            rows = [{"price": p, "quantity": q} for p, q in levels.items()]
            return rows[:depth] if depth is not None else rows

        return {"bids": aggregate(book[Side.BUY]), "asks": aggregate(book[Side.SELL])}

    def best_bid(self, symbol: str) -> Optional[Decimal]:
        bids = self._book(self._canonical(symbol))[Side.BUY]
        return bids[0].price if bids else None

    def best_ask(self, symbol: str) -> Optional[Decimal]:
        asks = self._book(self._canonical(symbol))[Side.SELL]
        return asks[0].price if asks else None

    def spread(self, symbol: str) -> Optional[Decimal]:
        bid, ask = self.best_bid(symbol), self.best_ask(symbol)
        return None if bid is None or ask is None else ask - bid

    def last_price(self, symbol: str) -> Optional[Decimal]:
        return self._last_price.get(self._canonical(symbol))

    def ticker(self, symbol: str) -> dict:
        """Summary from the ledger: last/high/low/volume/count + book."""
        symbol = self._canonical(symbol)
        trades = [t for t in self.ledger if t.symbol == symbol]
        result = {"symbol": symbol, "last": self.last_price(symbol),
                  "best_bid": self.best_bid(symbol),
                  "best_ask": self.best_ask(symbol),
                  "spread": self.spread(symbol), "trades": len(trades),
                  "volume": sum((t.quantity for t in trades), ZERO),
                  "high": max((t.price for t in trades), default=None),
                  "low": min((t.price for t in trades), default=None),
                  "change_pct": None}
        if len(trades) >= 2 and trades[0].price:
            result["change_pct"] = float(
                (trades[-1].price - trades[0].price) / trades[0].price * 100)
        return result

    def candles(self, symbol: str, interval_seconds: int = 60) -> List[dict]:
        """OHLCV candles bucketed from ledger trades (empty buckets omitted)."""
        symbol = self._canonical(symbol)
        if isinstance(interval_seconds, bool) \
                or not isinstance(interval_seconds, int) or interval_seconds <= 0:
            raise ValueError("interval_seconds must be a positive integer")
        buckets: Dict[int, dict] = {}
        for trade in self.ledger:
            if trade.symbol != symbol:
                continue
            start = int(trade.timestamp // interval_seconds) * interval_seconds
            candle = buckets.get(start)
            if candle is None:
                buckets[start] = {"start": start, "open": trade.price,
                                  "high": trade.price, "low": trade.price,
                                  "close": trade.price,
                                  "volume": trade.quantity, "trades": 1}
            else:
                candle["high"] = max(candle["high"], trade.price)
                candle["low"] = min(candle["low"], trade.price)
                candle["close"] = trade.price
                candle["volume"] += trade.quantity
                candle["trades"] += 1
        return [buckets[k] for k in sorted(buckets)]

    def recent_trades(self, symbol: Optional[str] = None,
                      limit: int = 50) -> List[Trade]:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        if symbol is not None:
            symbol = self._canonical(symbol)
        trades = [t for t in self.ledger if symbol is None or t.symbol == symbol]
        return trades[-limit:] if limit > 0 else []

    def trades_for(self, user: str) -> List[Trade]:
        return [t for t in self.ledger if user in (t.buyer, t.seller)]

    # ------------------------------------------------------------------
    # Snapshot / restore (JSON-friendly dict; see persistence.py)
    # ------------------------------------------------------------------
    def snapshot(self) -> dict:
        return {
            "version": 1,
            "config": {
                "maker_fee_bps": str(self.config.maker_fee_bps),
                "taker_fee_bps": str(self.config.taker_fee_bps),
                "fee_account": self.config.fee_account,
                "max_order_quantity": _opt_str(self.config.max_order_quantity),
                "max_order_notional": _opt_str(self.config.max_order_notional),
                "price_band_pct": _opt_str(self.config.price_band_pct),
                "tick_size": str(self.config.tick_size),
                "quantity_step": str(self.config.quantity_step),
                "min_quantity": str(self.config.min_quantity),
                "prevent_self_trade": self.config.prevent_self_trade,
            },
            "available": _dump_balances(self._available),
            "held": _dump_balances(self._held),
            "orders": [dict(o.to_dict(), sequence=o.sequence,
                            hold_asset=o.hold_asset,
                            hold_remaining=str(o.hold_remaining))
                       for o in self.orders.values()],
            "ledger": [dict(t.to_dict(), sequence=t.sequence)
                       for t in self.ledger],
            "last_price": {k: str(v) for k, v in self._last_price.items()},
        }

    @classmethod
    def restore(cls, data: dict,
                clock: Callable[[], float] = time.time) -> "MatchingEngine":
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("unsupported snapshot (expected version 1)")
        try:
            return cls._restore_validated(data, clock)
        except ValueError:
            raise
        except Exception as exc:  # KeyError/TypeError/InvalidOperation etc.
            raise ValueError(f"malformed snapshot: {exc}") from exc

    @classmethod
    def _restore_validated(cls, data: dict, clock) -> "MatchingEngine":
        if not isinstance(data.get("config"), dict):
            raise ValueError("snapshot config must be an object")
        engine = cls(EngineConfig(**data["config"]), clock=clock)
        engine._available = _load_balances(data["available"])
        engine._held = _load_balances(data["held"])
        max_order_id = max_trade_id = max_sequence = 0
        for raw in data["orders"]:
            order = Order(
                id=raw["id"], user=raw["user"], symbol=raw["symbol"],
                side=Side(raw["side"]), order_type=OrderType(raw["order_type"]),
                quantity=Decimal(raw["quantity"]),
                price=None if raw["price"] is None else Decimal(raw["price"]),
                sequence=raw["sequence"],
                time_in_force=TimeInForce(raw["time_in_force"]),
                trigger_price=(None if raw["trigger_price"] is None
                               else Decimal(raw["trigger_price"])),
                created_at=raw.get("created_at", 0.0))
            if order.id in engine.orders:
                raise ValueError(f"duplicate order id {order.id} in snapshot")
            order.symbol = cls._canonical(order.symbol)
            order.user = _clean_user(order.user)
            if order.quantity <= 0:
                raise ValueError("snapshot order quantity must be positive")
            if order.order_type is OrderType.MARKET and raw["status"] in (
                    "open", "partially_filled", "pending_trigger"):
                raise ValueError("market orders cannot rest in a snapshot")
            if order.order_type is not OrderType.MARKET and (
                    order.price is None or order.price <= 0):
                raise ValueError("snapshot limit order needs a positive price")
            order.remaining = Decimal(raw["remaining"])
            if not (0 <= order.remaining <= order.quantity):
                raise ValueError("snapshot order remaining out of range")
            order.status = OrderStatus(raw["status"])
            order.fees_paid = Decimal(raw.get("fees_paid", "0"))
            order.hold_asset = raw.get("hold_asset")
            order.hold_remaining = Decimal(raw.get("hold_remaining", "0"))
            if order.hold_remaining < 0 or not order.hold_remaining.is_finite():
                raise ValueError("snapshot hold_remaining must be non-negative")
            engine.orders[order.id] = order
            max_order_id = max(max_order_id, order.id)
            max_sequence = max(max_sequence, order.sequence)
            if order.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED):
                engine._rest(order)
            elif order.status is OrderStatus.PENDING_TRIGGER:
                engine._stops.setdefault(order.symbol, []).append(order)
        for raw in data["ledger"]:
            trade = Trade(
                id=raw["id"], symbol=raw["symbol"], price=Decimal(raw["price"]),
                quantity=Decimal(raw["quantity"]), buyer=raw["buyer"],
                seller=raw["seller"], buy_order_id=raw["buy_order_id"],
                sell_order_id=raw["sell_order_id"], sequence=raw["sequence"],
                timestamp=raw.get("timestamp", 0.0),
                maker_fee=Decimal(raw.get("maker_fee", "0")),
                taker_fee=Decimal(raw.get("taker_fee", "0")),
                taker_side=Side(raw.get("taker_side", "buy")))
            trade_symbol = cls._canonical(trade.symbol)
            if trade.price <= 0 or trade.quantity <= 0:
                raise ValueError("snapshot trade price/quantity must be positive")
            object.__setattr__(trade, "symbol", trade_symbol)
            engine.ledger.append(trade)
            max_trade_id = max(max_trade_id, trade.id)
            max_sequence = max(max_sequence, trade.sequence)
        engine._last_price = {cls._canonical(k): Decimal(v)
                              for k, v in data.get("last_price", {}).items()}
        if any(v <= 0 or not v.is_finite() for v in engine._last_price.values()):
            raise ValueError("snapshot last_price values must be positive")
        engine._order_ids = itertools.count(max_order_id + 1)
        engine._trade_ids = itertools.count(max_trade_id + 1)
        engine._sequence = itertools.count(max_sequence + 1)
        return engine


def _opt_str(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else str(value)


def _dump_balances(balances: Dict[str, Dict[str, Decimal]]) -> dict:
    return {user: {asset: str(amount) for asset, amount in assets.items()}
            for user, assets in balances.items()}


def _load_balances(data: dict) -> Dict[str, Dict[str, Decimal]]:
    if not isinstance(data, dict):
        raise ValueError("snapshot balances must be an object")
    out = {}
    for user, assets in data.items():
        if not isinstance(assets, dict):
            raise ValueError("snapshot balances must be an object per user")
        row = {}
        for asset, amount in assets.items():
            value = Decimal(amount)
            if value < 0 or not value.is_finite():
                raise ValueError("snapshot balances cannot be negative")
            row[_clean_asset(asset)] = value
        out[_clean_user(user)] = row
    return out
