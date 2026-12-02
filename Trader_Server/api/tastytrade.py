"""
Tastytrade 券商适配器

从 origin_demo/server.py 移植核心逻辑:
  - Session 缓存与复用 (get_fresh 模式)
  - ACTION/TIF 枚举映射
  - Leg 构建 + 下单/撤单/持仓查询
  - Order 序列化
"""

import asyncio
import datetime
import hashlib
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any
from zoneinfo import ZoneInfo

from .base import BaseBrokerAPI, FinanceCollectionSkipped
from .ib_gross import GrossFill, symbol_gross
from .order_owner import legacy_order_owner, tt_order_owner, tt_order_ref

log = logging.getLogger("trader_server.api.tastytrade")
QUOTE_STREAM_MAX_AGE_SECONDS = 6 * 60 * 60
QUOTE_STREAM_IDLE_SECONDS = 15 * 60
REALIZED_GROSS_TIMEOUT_SECONDS = 4.0
REALIZED_GROSS_PAGE_SIZE = 250
REALIZED_GROSS_ORDER_PAGE_SIZE = 200
REALIZED_GROSS_LIVE_PAGE_SIZE = 100
REALIZED_GROSS_MAX_PAGES = 5
REALIZED_GROSS_MAX_COST_LOOKUPS = 24
REALIZED_GROSS_MAX_ROWS = 100000
REALIZED_GROSS_CACHE_SIZE = 4096
REALIZED_GROSS_CACHE_SECONDS = 120
REALIZED_GROSS_DETAIL_TIMEOUT = 2.0
_CLOSED_ORDER_STATES = {"cancelled", "expired", "rejected", "removed", "filled"}
# SDK 导入标记
_SDK_AVAILABLE = False
_DX_AVAILABLE = False
try:
    from tastytrade import AlertStreamer, Session, DXLinkStreamer
    from tastytrade.account import Account, CurrentPosition
    from tastytrade.instruments import Equity
    from tastytrade.order import (
        NewOrder, OrderAction, OrderTimeInForce, OrderType, PlacedOrder,
    )
    from tastytrade.utils import validate_response
    try:
        from tastytrade.dxfeed import Quote as DXQuote
        _DX_AVAILABLE = True
    except ImportError:
        DXQuote = None
    _SDK_AVAILABLE = True
except ImportError:
    AlertStreamer = None
    CurrentPosition = None
    PlacedOrder = None
    validate_response = None
    DXQuote = None
    log.warning("Tastytrade SDK not available, TastytradeBroker will be non-functional")


# ── 映射表（与 origin_demo 一致）─────────────────────────────────────

if _SDK_AVAILABLE:
    ACTION_MAP = {
        "Buy to Open":   OrderAction.BUY_TO_OPEN,
        "Sell to Close": OrderAction.SELL_TO_CLOSE,
        "Sell to Open":  OrderAction.SELL_TO_OPEN,
        "Buy to Close":  OrderAction.BUY_TO_CLOSE,
    }

    TIF_MAP = {
        "Day":     OrderTimeInForce.DAY,
        "GTC":     OrderTimeInForce.GTC,
        "EXT":     OrderTimeInForce.EXT,
        "GTC_EXT": OrderTimeInForce.GTC_EXT,
    }
else:
    ACTION_MAP = {}
    TIF_MAP = {}


def _finance_float(value: Any, *, nullable: bool = False) -> float | None:
    if value is None or value == "":
        return None if nullable else 0.0
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None if nullable else 0.0
    if result != result or result in {float("inf"), float("-inf")}:
        return None if nullable else 0.0
    return result


def _format_limit_price(value: Any) -> str:
    try:
        price = abs(Decimal(str(value)))
        if not price.is_finite():
            raise InvalidOperation
    except (InvalidOperation, TypeError, ValueError):
        return "0.00"
    quantum = Decimal("0.0001") if price < Decimal("1") else Decimal("0.01")
    truncated = price.quantize(quantum, rounding=ROUND_DOWN)
    places = 4 if truncated < Decimal("1") else 2
    return f"{truncated:.{places}f}"


def _enum_text(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip()


def _transaction_trade_date(transaction: Any) -> datetime.date | None:
    value = getattr(transaction, "transaction_date", None)
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=datetime.timezone.utc)
        return value.astimezone(ZoneInfo("America/New_York")).date()
    if isinstance(value, datetime.date):
        return value
    executed = getattr(transaction, "executed_at", None)
    if isinstance(executed, datetime.datetime):
        try:
            if executed.tzinfo is None:
                executed = executed.replace(tzinfo=datetime.timezone.utc)
            return executed.astimezone(ZoneInfo("America/New_York")).date()
        except Exception:
            return executed.date()
    return None


def _transaction_executed_at(transaction: Any, fallback_day: datetime.date) -> datetime.datetime:
    """Return a stable UTC timestamp for the TS-to-SM execution ledger."""
    executed = getattr(transaction, "executed_at", None)
    if isinstance(executed, datetime.datetime):
        if executed.tzinfo is None:
            executed = executed.replace(tzinfo=datetime.timezone.utc)
        return executed.astimezone(datetime.timezone.utc)
    if isinstance(executed, str) and executed.strip():
        try:
            parsed = datetime.datetime.fromisoformat(executed.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=datetime.timezone.utc)
            return parsed.astimezone(datetime.timezone.utc)
        except ValueError:
            pass
    return datetime.datetime.combine(
        fallback_day,
        datetime.time.min,
        ZoneInfo("America/New_York"),
    ).astimezone(
        datetime.timezone.utc
    )


def _is_equity_transaction(transaction: Any) -> bool:
    """Keep phase-one accounting scoped to US equity trades only."""
    instrument_type = _enum_text(getattr(transaction, "instrument_type", None)).lower()
    return not instrument_type or instrument_type == "equity"


def _equity_trade(transaction: Any) -> bool:
    return (
        _enum_text(getattr(transaction, "transaction_type", None)).lower() == "trade"
        and _enum_text(getattr(transaction, "instrument_type", None)).lower() == "equity"
    )


def _positive_decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() and number > 0 else None


def _transaction_fill(transaction: Any) -> tuple[Decimal, Decimal] | None:
    quantity = _positive_decimal(getattr(transaction, "quantity", None))
    price = _positive_decimal(getattr(transaction, "price", None))
    value = getattr(transaction, "value", None)
    gross_value = _positive_decimal(str(value).lstrip("-"))
    if quantity is not None and price is not None and gross_value is not None:
        if abs(gross_value - quantity * price) <= Decimal("0.005"):
            return quantity, price
    return None


def _on_et_day(executed: Any, day: datetime.date) -> bool | None:
    if not isinstance(executed, datetime.datetime) or executed.utcoffset() is None:
        return None
    return executed.astimezone(ZoneInfo("America/New_York")).date() == day


def _stock_fill_totals(leg: Any, day: datetime.date | None) -> tuple[Decimal | None, Decimal | None]:
    """A missing fill list is not a broker-confirmed zero."""
    fills = getattr(leg, "fills", None)
    if fills is None:
        return None, None
    quantity, value = Decimal(0), Decimal(0)
    seen = {}
    for fill in fills:
        executed = getattr(fill, "filled_at", None)
        if day is not None:
            same_day = _on_et_day(executed, day)
            if same_day is None:
                return None, None
            if not same_day:
                continue
        qty = _positive_decimal(getattr(fill, "quantity", None))
        price = _positive_decimal(getattr(fill, "fill_price", None))
        if qty is None:
            return None, None
        identity = getattr(fill, "ext_exec_id", None) or getattr(fill, "fill_id", None)
        if identity:
            signature = (executed, qty, price)
            if identity in seen:
                if seen[identity] != signature:
                    return None, None
                continue
            seen[identity] = signature
        quantity += qty
        value = value + qty * price if value is not None and price is not None else None
    return quantity, value


@dataclass(frozen=True)
class _GrossPage:
    rows: list
    pagination: dict | None


class _GrossReadSession:
    """Use the SDK session without discarding the gross read's paging metadata."""
    def __init__(self, session: Any):
        self.session = session

    @staticmethod
    def _normalize(row: dict) -> dict:
        lots = row.get("lots")
        return row | {"lots": [lots]} if isinstance(lots, dict) else row

    async def _paginate(self, model: type, url: str, params: dict) -> _GrossPage:
        await self.session.refresh()
        response = await self.session._client.get(url, params={key: value for key, value in params.items()
                                                              if value is not None})
        validate_response(response)
        payload = response.json()
        data = payload.get("data")
        rows = data.get("items") if isinstance(data, dict) else None
        if not isinstance(rows, list) or len(rows) > REALIZED_GROSS_MAX_ROWS:
            raise ValueError("Invalid TT gross page")
        return _GrossPage([model(**self._normalize(row)) for row in rows],
                          payload.get("pagination"))

    async def live_order_page(self, account, offset: int) -> _GrossPage:
        return await self._paginate(PlacedOrder, f"/accounts/{account.account_number}/orders/live", {
            "page-offset": offset, "per-page": REALIZED_GROSS_LIVE_PAGE_SIZE,
        })

    async def _get(self, url: str) -> dict:
        return self._normalize(await self.session._get(url))


def _gross_signature(transaction: Any, *, lots: bool = True) -> tuple:
    """Only facts affecting stock profit; broker fee estimates are not revisions."""
    fields = ('id', 'account_number', 'transaction_type', 'instrument_type', 'symbol',
              'action', 'quantity', 'price', 'executed_at', 'order_id', 'reverses_id',
              'ext_exec_id', 'cost_basis_reconciliation_date')
    values = tuple(getattr(transaction, field, None) for field in fields)
    values += (_transaction_fill(transaction),)
    if lots:
        lot_values = [(str(getattr(lot, 'id', '') or ''), getattr(lot, 'transaction_id', None),
                       _positive_decimal(getattr(lot, 'quantity', None)),
                       _positive_decimal(getattr(lot, 'price', None)),
                       _enum_text(getattr(lot, 'quantity_direction', None)).lower(),
                       getattr(lot, 'executed_at', None))
                      for lot in getattr(transaction, 'lots', None) or ()]
        values += (tuple(sorted(lot_values, key=repr)),)
    return values


def _gross_page_signature(row) -> tuple:
    if not hasattr(row, "legs"):
        return _gross_signature(row)
    return (row.id, row.account_number, getattr(row, "external_identifier", None),
            getattr(row, "status", None), getattr(row, "updated_at", None),
            tuple((leg.symbol, leg.action, leg.instrument_type,
                   tuple((getattr(fill, "fill_id", None), getattr(fill, "ext_exec_id", None),
                          getattr(fill, "filled_at", None), getattr(fill, "quantity", None),
                          getattr(fill, "fill_price", None))
                         for fill in getattr(leg, "fills", None) or ()))
                  for leg in row.legs))


def _order_trader(order, account_number, executed_at=None):
    reference = getattr(order, "external_identifier", None)
    if reference:
        return tt_order_owner(reference)
    return legacy_order_owner("TT", account_number, getattr(order, "id", None), executed_at,
                              placed_at=getattr(order, "received_at", None))


class _GrossPages:
    """An unfinished read resumes next refresh; completed reads are never a live cache."""

    def __init__(self):
        self.rows: list = []
        self.offset = 0
        self.complete = False
        self._totals: tuple[int, int, int] | None = None
        self._seen_ids: set[int] = set()
        self._head: tuple | None = None

    def _accept(self, page: _GrossPage, page_size: int) -> bool:
        ids = tuple(getattr(row, "id", None) for row in page.rows)
        if any(type(item) is not int or item <= 0 for item in ids):
            return False
        if len(ids) != len(set(ids)) or self._seen_ids.intersection(ids):
            return False
        if self.offset == 0:
            self._head = tuple(_gross_page_signature(row) for row in page.rows)
        pagination = page.pagination
        if pagination is None:
            self.complete = self.offset == 0 and len(ids) < page_size
            return self.complete
        if not isinstance(pagination, dict):
            return False
        page_offset, per_page, total_items, total_pages = (
            pagination.get(key) for key in ("page-offset", "per-page", "total-items", "total-pages")
        )
        if (any(type(value) is not int or value < 0 for value in (page_offset, per_page, total_items, total_pages))
                or page_offset != self.offset or per_page <= 0 or total_items > REALIZED_GROSS_MAX_ROWS):
            return False
        totals = (per_page, total_items, total_pages)
        item_offset = self.offset * per_page
        expected_pages = (total_items + per_page - 1) // per_page
        if ((self._totals is not None and self._totals != totals)
                or total_pages not in ({0, 1} if not total_items else {expected_pages})
                or pagination.get("item-offset", item_offset) != item_offset
                or pagination.get("current-item-count", len(ids)) != len(ids)
                or item_offset > total_items or len(ids) > per_page
                or len(self.rows) + len(ids) > total_items):
            return False
        last = self.offset + 1 >= total_pages
        if ((last and len(self.rows) + len(ids) != total_items)
                or (not last and len(ids) != per_page)):
            return False
        self.complete = last
        self._totals = totals
        self._seen_ids.update(ids)
        return True

    async def read(self, loader, ensure_current, deadline: float, *, page_size: int, on_page=None) -> bool:
        for _ in range(REALIZED_GROSS_MAX_PAGES):
            if self.complete:
                return True
            ensure_current()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                page = await asyncio.wait_for(loader(self.offset), timeout=remaining)
            except TimeoutError:
                return False
            ensure_current()
            if isinstance(page, _GrossPage):
                if not self._accept(page, page_size):
                    self.__init__()
                    return False
                rows = page.rows
            else:
                rows = page
            if not isinstance(rows, list) or len(self.rows) + len(rows) > REALIZED_GROSS_MAX_ROWS:
                raise FinanceCollectionSkipped('GROSS_CAPACITY', 'Gross page capacity exceeded')
            if isinstance(page, list):
                self.complete = len(rows) < page_size
            self.rows.extend(rows)
            self.offset += 1
            if on_page is not None:
                on_page(rows)
        return self.complete

    async def verify_head(self, loader, ensure_current, deadline: float, *, page_size: int) -> bool:
        if self._head is None:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            head = await asyncio.wait_for(loader(0), timeout=remaining)
        except TimeoutError:
            return False
        ensure_current()
        reference = _GrossPages()
        if isinstance(head, _GrossPage):
            if (reference._accept(head, page_size)
                    and reference._totals == self._totals and reference._head == self._head):
                return True
        self.__init__()
        return False


def _realized_sell_gross(
    sale: Any, buys: dict[int, Any], consumed: dict[int, Decimal],
    verified_lots: frozenset[str] = frozenset(),
) -> Decimal | None:
    fill = _transaction_fill(sale)
    lots = getattr(sale, "lots", None)
    if fill is None or not isinstance(lots, list) or not lots:
        return None
    sell_qty, sell_price = fill
    matched_qty = Decimal(0)
    matched_cost = Decimal(0)
    seen: set[str] = set()
    matched_by_trade: dict[int, Decimal] = {}
    for lot in lots:
        lot_id = str(getattr(lot, "id", "") or "")
        buy_id = getattr(lot, "transaction_id", None)
        buy = buys.get(buy_id)
        buy_fill = _transaction_fill(buy)
        lot_qty = _positive_decimal(getattr(lot, "quantity", None))
        lot_price = _positive_decimal(getattr(lot, "price", None))
        if (
            not lot_id or lot_id in seen or buy_fill is None or lot_qty is None
            or _enum_text(getattr(lot, "quantity_direction", None)).lower() != "long"
            or getattr(buy, "symbol", None) != getattr(sale, "symbol", None)
            or getattr(buy, "account_number", None) != getattr(sale, "account_number", None)
            or not _equity_trade(buy)
            or _enum_text(getattr(buy, "action", None)).lower() not in {"buy", "buy to open"}
            or getattr(buy, "reverses_id", None)
        ):
            return None
        buy_qty, buy_price = buy_fill
        purchased = getattr(buy, "executed_at", None)
        sold = getattr(sale, "executed_at", None)
        if (
            lot_price is None or (lot_price != buy_price and lot_id not in verified_lots)
            or not isinstance(purchased, datetime.datetime) or purchased.utcoffset() is None
            or not isinstance(sold, datetime.datetime) or sold.utcoffset() is None
            or purchased > sold
        ):
            return None
        seen.add(lot_id)
        used_qty = matched_by_trade.get(buy_id, Decimal(0)) + lot_qty
        if consumed.get(buy_id, Decimal(0)) + used_qty > buy_qty:
            return None
        matched_by_trade[buy_id] = used_qty
        matched_qty += lot_qty
        matched_cost += lot_qty * buy_price
    if matched_qty != sell_qty:
        return None
    for buy_id, quantity in matched_by_trade.items():
        consumed[buy_id] = consumed.get(buy_id, Decimal(0)) + quantity
    return sell_qty * sell_price - matched_cost


def _order_confirms_execution(order: Any, trade: Any) -> bool:
    """Corroborate a specific transaction using the originating order's execution."""
    execution_id = getattr(trade, 'ext_exec_id', None)
    if not execution_id or order is None or order.account_number != trade.account_number:
        return False
    matches = [fill for leg in order.legs
               if leg.symbol == trade.symbol and leg.instrument_type == trade.instrument_type
               and leg.action == trade.action
               for fill in getattr(leg, 'fills', None) or ()
               if getattr(fill, 'ext_exec_id', None) == execution_id]
    return (len(matches) == 1 and matches[0].filled_at == trade.executed_at
            and (_positive_decimal(matches[0].quantity), _positive_decimal(matches[0].fill_price))
            == _transaction_fill(trade))


def _lot_allocation(trade: Any) -> tuple:
    # Price updates can be checked against the original buy. Contradictory
    # allocations or quantities have no public version ordering.
    return tuple(sorted(((lot.id, lot.transaction_id, lot.quantity, lot.quantity_direction)
                         for lot in trade.lots), key=repr))


def _stock_movements(rows):
    for tx in rows:
        if (not _equity_trade(tx)
                and (_enum_text(getattr(tx, 'transaction_type', None)).lower() in {'receive deliver', 'administrative transfer'}
                     or _positive_decimal(str(getattr(tx, 'quantity', None)).lstrip('-')) is not None)):
            yield getattr(tx, 'symbol', None) or getattr(tx, 'underlying_symbol', None), getattr(tx, 'executed_at', None)


def _profit_from_opening_history(rows, symbols, midnight, opened_at, positions, account_number):
    """Recover only allocation-independent profit from the account's complete lifetime activity."""
    if not isinstance(positions, list):
        return {}
    fills = {symbol: {} for symbol in symbols}
    invalid = set()
    last_movement = {}
    for name, stamp in _stock_movements(rows):
        if not isinstance(stamp, datetime.datetime) or stamp.utcoffset() is None or stamp >= midnight:
            if not name:
                return {}
            invalid.add(name)
        else:
            last_movement[name] = max(last_movement.get(name, stamp), stamp)
    for tx in rows:
        if not _equity_trade(tx):
            continue
        symbol = getattr(tx, 'symbol', None)
        if not symbol:
            return {}
        if symbol not in fills or symbol in invalid:
            continue
        tx_id = getattr(tx, 'id', None)
        side = _enum_text(getattr(tx, 'action', None)).lower()
        stamp = getattr(tx, 'executed_at', None)
        cutoff = max((t for t in (last_movement.get(symbol), last_movement.get(None)) if t), default=None)
        if cutoff is not None and isinstance(stamp, datetime.datetime) and stamp.utcoffset() is not None and stamp < cutoff:
            continue
        trade = _transaction_fill(tx)
        if (type(tx_id) is not int or tx_id <= 0 or trade is None
                or side not in {'buy', 'buy to open', 'sell', 'sell to close'}
                or not isinstance(stamp, datetime.datetime) or stamp.utcoffset() is None or stamp < opened_at or stamp == cutoff
                or getattr(tx, 'reverses_id', None) or getattr(tx, 'cost_basis_reconciliation_date', None)):
            invalid.add(symbol)
            continue
        fill = GrossFill(symbol, 0, stamp, 'buy' if side.startswith('buy') else 'sell',
                         trade[0], trade[1], str(tx_id), True, False)
        if fills[symbol].setdefault(tx_id, fill) != fill:
            invalid.add(symbol)
    quantities = {}
    for position in positions:
        if getattr(position, 'account_number', None) != account_number:
            return {}
        if _enum_text(getattr(position, 'instrument_type', None)).lower() != 'equity':
            continue
        symbol = getattr(position, 'symbol', None)
        if not symbol:
            return {}
        qty = getattr(position, 'quantity', None)
        if (symbol in quantities or not isinstance(qty, Decimal) or not qty.is_finite() or qty < 0
                or (qty and _enum_text(getattr(position, 'quantity_direction', None)).lower() != 'long')):
            invalid.add(symbol)
        else:
            quantities[symbol] = qty
    result = {}
    for symbol in fills.keys() - invalid:
        history = list(fills[symbol].values())
        # After a past inventory movement the subsequent transactions may begin
        # from flat only when their net equals the independently read holding.
        amount = symbol_gross(history, quantities.get(symbol, Decimal(0)), midnight, {})
        if amount is not None:
            result[symbol] = amount
    return result


def _transaction_execution_key(
    transaction: Any,
    *,
    account_id: str,
    executed_at: datetime.datetime,
    symbol: str,
    side: str,
    quantity: float,
    gross_amount: float,
    occurrence: int,
) -> str:
    transaction_id = str(getattr(transaction, "id", "") or "").strip()
    if transaction_id:
        return f"tt:{transaction_id}"
    fingerprint = ":".join((
        account_id,
        executed_at.isoformat(),
        symbol,
        side,
        str(quantity),
        str(gross_amount),
        str(occurrence),
    ))
    return f"tt:missing:{hashlib.sha256(fingerprint.encode('utf-8')).hexdigest()[:40]}"


def _build_tastytrade_finance_report(
    *,
    account: Any,
    trade_date: datetime.date,
    transactions: list[Any],
    transactions_complete: bool,
    balance: Any | None,
    positions: list[Any],
    equity_open: float | None,
    equity_close: float | None,
) -> dict:
    buy_amount = 0.0
    sell_amount = 0.0
    total_fees = 0.0
    trade_count = 0
    symbols: dict[str, dict[str, Any]] = {}
    trade_events: list[dict[str, Any]] = []
    seen_transactions: set[str] = set()
    synthetic_occurrences: dict[str, int] = {}
    skipped_non_equity = 0
    reversed_ids = {
        str(getattr(transaction, "reverses_id", "") or "")
        for transaction in transactions
        if getattr(transaction, "reverses_id", None)
    }

    for transaction in transactions:
        if _transaction_trade_date(transaction) not in {None, trade_date}:
            continue
        transaction_id = str(getattr(transaction, "id", "") or "")
        if transaction_id in reversed_ids or getattr(transaction, "reverses_id", None):
            continue
        if transaction_id and transaction_id in seen_transactions:
            continue
        if transaction_id:
            seen_transactions.add(transaction_id)

        action = _enum_text(getattr(transaction, "action", None))
        transaction_type = str(getattr(transaction, "transaction_type", "") or "")
        transaction_sub_type = str(getattr(transaction, "transaction_sub_type", "") or "")
        description = str(getattr(transaction, "description", "") or "")
        classification = " ".join((transaction_type, transaction_sub_type, description)).lower()
        quantity = abs(_finance_float(getattr(transaction, "quantity", 0)) or 0.0)
        price = abs(_finance_float(getattr(transaction, "price", 0)) or 0.0)
        value = _finance_float(getattr(transaction, "value", 0)) or 0.0
        net_value = _finance_float(getattr(transaction, "net_value", value)) or 0.0
        fees = sum(
            abs(_finance_float(getattr(transaction, field, 0)) or 0.0)
            for field in (
                "regulatory_fees",
                "clearing_fees",
                "commission",
                "proprietary_index_option_fees",
                "other_charge",
            )
        )

        is_trade = bool(action and ("buy" in action.lower() or "sell" in action.lower()))
        is_trade = is_trade or transaction_type.strip().lower() == "trade"
        if not is_trade:
            continue
        if not _is_equity_transaction(transaction):
            skipped_non_equity += 1
            continue

        gross = abs(value) or abs(quantity * price)
        is_buy = action.lower().startswith("buy")
        is_sell = action.lower().startswith("sell")
        if not is_buy and not is_sell:
            is_buy = value < 0
            is_sell = not is_buy
        side = "buy" if is_buy else "sell"
        if is_buy:
            buy_amount += gross
        else:
            sell_amount += gross
        total_fees += fees
        trade_count += 1
        symbol = str(
            getattr(transaction, "symbol", "")
            or getattr(transaction, "underlying_symbol", "")
            or "UNKNOWN"
        ).strip().upper()[:64] or "UNKNOWN"
        row = symbols.setdefault(symbol, {
            "symbol": symbol,
            "buy_quantity": 0.0,
            "sell_quantity": 0.0,
            "buy_amount": 0.0,
            "sell_amount": 0.0,
            "fees": 0.0,
            "trade_count": 0,
        })
        if is_buy:
            row["buy_quantity"] += quantity
            row["buy_amount"] += gross
        else:
            row["sell_quantity"] += quantity
            row["sell_amount"] += gross
        row["fees"] += fees
        row["trade_count"] += 1
        executed_at = _transaction_executed_at(transaction, trade_date)
        synthetic_base = ":".join((executed_at.isoformat(), symbol, side, str(quantity), str(gross)))
        occurrence = synthetic_occurrences.get(synthetic_base, 0) + 1
        synthetic_occurrences[synthetic_base] = occurrence
        trade_events.append({
            "execution_key": _transaction_execution_key(
                transaction,
                account_id=str(getattr(account, "account_number", "") or ""),
                executed_at=executed_at,
                symbol=symbol,
                side=side,
                quantity=quantity,
                gross_amount=gross,
                occurrence=occurrence,
            ),
            "executed_at": executed_at.isoformat(),
            "symbol": symbol,
            "side": side,
            "quantity": quantity,
            "gross_amount": gross,
            "fee": fees,
            "realized_pnl": None,
        })

    realized_pnl = None
    unrealized_pnl = None
    if positions:
        realized_pnl = 0.0
        unrealized_pnl = 0.0
        for position in positions:
            realized_date = getattr(position, "realized_today_date", None)
            if realized_date in {None, trade_date}:
                realized_pnl += _finance_float(getattr(position, "realized_today", 0)) or 0.0
            quantity = abs(_finance_float(getattr(position, "quantity", 0)) or 0.0)
            direction = str(getattr(position, "quantity_direction", "Long") or "Long").lower()
            signed_quantity = -quantity if direction.startswith("short") else quantity
            mark = _finance_float(
                getattr(position, "mark_price", None),
                nullable=True,
            )
            if mark is None:
                mark = _finance_float(getattr(position, "mark", None), nullable=True)
            if mark is None:
                mark = _finance_float(getattr(position, "close_price", None), nullable=True)
            average = _finance_float(getattr(position, "average_open_price", None), nullable=True)
            multiplier = _finance_float(getattr(position, "multiplier", 1)) or 1.0
            if mark is not None and average is not None:
                unrealized_pnl += (mark - average) * signed_quantity * multiplier

    symbol_rows = []
    for row in symbols.values():
        row["trade_net_flow"] = row["sell_amount"] - row["buy_amount"] - row["fees"]
        symbol_rows.append(row)
    symbol_rows.sort(key=lambda item: item["buy_amount"] + item["sell_amount"], reverse=True)

    net_liquidating = (
        _finance_float(getattr(balance, "net_liquidating_value", None), nullable=True)
        if balance is not None else None
    )
    if equity_close is None:
        equity_close = net_liquidating
    return {
        "broker_account_id": str(getattr(account, "account_number", "") or ""),
        "currency": "USD",
        "balances": {
            "net_liquidating_value": net_liquidating,
            "cash_balance": _finance_float(getattr(balance, "cash_balance", None), nullable=True) if balance is not None else None,
            "buying_power": _finance_float(getattr(balance, "equity_buying_power", None), nullable=True) if balance is not None else None,
        },
        "trades": {
            "buy_amount": buy_amount,
            "sell_amount": sell_amount,
            "fees": total_fees,
            "trade_net_flow": sell_amount - buy_amount - total_fees,
            "trade_count": trade_count,
        },
        "cash_flows": {
            "deposits": None,
            "withdrawals": None,
            "dividends": None,
            "interest": None,
            "other_cash_flow": None,
        },
        "pnl": {
            "realized_pnl": realized_pnl,
            "unrealized_pnl": unrealized_pnl,
            "equity_open": equity_open,
            "equity_close": equity_close,
        },
        "symbols": symbol_rows,
        "trade_events": trade_events,
        "coverage": {
            "transactions_complete": bool(transactions_complete),
            "balances_available": balance is not None,
            "cash_flows_available": False,
            "fees_available": True,
            "pnl_available": bool(positions),
            "equity_open_scope": "broker_bod_snapshot" if equity_open is not None else "first_collected_snapshot",
            "broker_scope": "oauth_account_api",
        },
        "warnings": (
            [f"Skipped {skipped_non_equity} non-equity transaction(s) in phase-one finance reporting"]
            if skipped_non_equity else []
        ),
    }



class TastytradeBroker(BaseBrokerAPI):
    """
    Tastytrade 券商 API 适配器
    
    凭证格式 (credentials dict):
        secret (str): 必填 - Tastytrade Session Secret
        token (str):  必填 - Tastytrade Session Token
        account_number (str): 可选 - 账号号，留空则使用默认账户

    secret/token 分别对应 OAuth Client Secret 和 Refresh Token。
    """

    @classmethod
    def capabilities(cls) -> dict[str, bool]:
        return {**super().capabilities(), "realized_gross": True}

    @classmethod
    def credential_profiles(cls) -> list[tuple[str, ...]]:
        return [("token", "secret")]

    @classmethod
    def supported_tifs(cls) -> tuple[str, ...]:
        return ("Day", "GTC", "EXT", "GTC_EXT")

    @staticmethod
    def _classify_connect_exception(exc: Exception) -> tuple[str, str, bool]:
        message = str(exc or "")[:240]
        lower = message.lower()
        if any(flag in lower for flag in (
            "invalid_grant",
            "invalid jwt",
            "invalid credentials",
            "invalid login",
            "invalid token",
            "please check your username and password",
            "unauthorized",
            "401",
        )):
            return "BROKER_AUTH_INVALID", message, False
        if "forbidden" in lower or "403" in lower:
            return "BROKER_AUTH_FORBIDDEN", message, False
        if "no accounts found" in lower:
            return "BROKER_ACCOUNT_MISSING", message, False
        return "BROKER_CONNECT_FAILED", message, True
    def __init__(self):
        super().__init__(broker_type="tastytrade")

        # Session 缓存（复用 origin_demo 的 session_store 模式）
        self._session: Any | None = None
        self._account: Any | None = None
        self._account_authority = "unknown"
        self._equity_cache: dict[str, Any] = {}

        # TT DX 行情流状态
        self._quote_streamer: Any | None = None
        self._quote_streamer_cm: Any | None = None
        self._quote_task: asyncio.Task | None = None
        self._quote_owner_task: asyncio.Task | None = None
        self._quote_stop_event = asyncio.Event()
        self._quote_ready_event = asyncio.Event()
        self._quote_stream_error: Exception | None = None
        self._subscribed_symbols: set[str] = set()
        self._quote_lock = asyncio.Lock()
        self._quote_refresh_waiters: dict[str, list[tuple[str, asyncio.Future]]] = {}
        self._quote_stream_started_at = 0.0
        self._account_streamer: Any | None = None
        self._account_streamer_cm: Any | None = None
        self._account_event_tasks: list[asyncio.Task] = []
        self._account_stream_owner_task: asyncio.Task | None = None
        self._account_stream_stop_event = asyncio.Event()
        self._account_stream_ready_event = asyncio.Event()
        self._account_stream_error: Exception | None = None
        self._account_event_restart_task: asyncio.Task | None = None
        self._account_event_lock = asyncio.Lock()
        self._finance_lock = asyncio.Lock()
        self._realized_gross_lock = asyncio.Lock()
        self._gross_scope = None
        self._gross_scan = None
        self._gross_prior = None
        self._gross_personal_prior = OrderedDict()
        self._gross_details: OrderedDict = OrderedDict()
        self._gross_attempts: OrderedDict = OrderedDict()
        self._gross_used: dict[Any, float] = {}
        self._gross_confirmed_sales: dict[str, dict[int, tuple]] = {}
        self._gross_observed_sales: dict[str, set[int]] = {}
        self._gross_observed_full = False
        self._gross_watch_scope = None
        self._gross_watched_orders = {}
        self._gross_watch_full = False
        self._trade_activity = 0
        self._finance_equity_open_cache: dict[str, float] = {}
        self._last_connect_detail: dict[str, Any] = {}

    def set_connection_error(
        self,
        code: str,
        message: str,
        retryable: bool = True,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().set_connection_error(code, message, retryable=retryable)
        self._last_connect_detail = dict(detail or {})

    def clear_connection_error(self) -> None:
        super().clear_connection_error()
        self._last_connect_detail = {}

    def get_connection_error(self) -> dict[str, Any]:
        err = super().get_connection_error()
        if self._last_connect_detail:
            err.update(self._last_connect_detail)
        return err



    async def connect(self, credentials: dict) -> bool:
        """Create the TS-managed tastytrade OAuth session."""
        # Reconnect can be requested by a normal broker operation when the
        # cached session expires. Stop old streams before replacing the
        # session so their owner tasks can close their contexts cleanly.
        if self._account_stream_owner_task or self._quote_owner_task:
            await self.stop_account_events()
            await self._stop_quote_stream()
        self._connected = False
        self._session = None
        self._account = None
        self._account_authority = "unknown"
        self._equity_cache = {}
        self._finance_equity_open_cache.clear()

        if not _SDK_AVAILABLE:
            self.set_connection_error("BROKER_SDK_MISSING", "Tastytrade SDK not installed", retryable=False)
            log.error("Tastytrade SDK not installed")
            return False

        normalized = self.normalize_credentials(credentials)
        valid, reason = self.validate_credentials(normalized)
        if not valid:
            self.set_connection_error("BROKER_CREDENTIALS_INVALID", reason, retryable=False)
            log.error(f"Tastytrade credentials invalid: {reason}")
            return False

        self._credentials = normalized
        secret = normalized.get("secret", "")
        token = normalized.get("token", "")
        acct_num = str(normalized.get("account_number", "") or "").strip()

        try:
            self._session = Session(secret, token)
            account_records = await self._get_account_records(self._session)
            if acct_num:
                selected_record = next(
                    (
                        record
                        for record in account_records
                        if str(getattr(record["account"], "account_number", "")) == acct_num
                    ),
                    None,
                )
                if selected_record is None:
                    self.set_connection_error(
                        "BROKER_ACCOUNT_NOT_FOUND",
                        f"Configured account {acct_num} is not accessible with this OAuth grant",
                        retryable=False,
                    )
                    return False
            else:
                selected_record = next(
                    (
                        record
                        for record in account_records
                        if not bool(getattr(record["account"], "is_closed", False))
                    ),
                    None,
                )

            if not selected_record:
                self.set_connection_error("BROKER_ACCOUNT_MISSING", "No accounts found for this session", retryable=False)
                log.error("No accounts found for this session")
                return False
            self._account = selected_record["account"]
            self._account_authority = selected_record["authority_level"]
            if bool(getattr(self._account, "is_closed", False)):
                self.set_connection_error(
                    "BROKER_ACCOUNT_CLOSED",
                    f"Configured account {acct_num} is closed",
                    retryable=False,
                )
                self._account = None
                return False

            self._connected = True
            self.clear_connection_error()
            account_num = getattr(self._account, "account_number", "?")
            log.info(f"TastytradeBroker connected, account={account_num}")
            return True

        except Exception as e:
            code, message, retryable = self._classify_connect_exception(e)
            self.set_connection_error(code, message, retryable=retryable)
            log.error(f"TastytradeBroker connect failed [{code}]: {message}")
            self._account = None
            return False
        finally:
            if not self._connected and self._session is not None:
                session = self._session
                self._session = None
                client = getattr(session, "_client", None)
                if client is not None:
                    try:
                        await client.aclose()
                    except Exception:
                        pass

    async def _get_account_records(self, session: Any) -> list[dict[str, Any]]:
        data = await session._get("/customers/me/accounts")
        items = data.get("items", []) if isinstance(data, dict) else []
        records: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("account"), dict):
                continue
            records.append({
                "account": Account(**item["account"]),
                "authority_level": str(
                    item.get("authority-level") or item.get("authority_level") or "unknown"
                ).strip().lower(),
            })
        return records

    def effective_capabilities(self) -> dict[str, bool]:
        capabilities = super().effective_capabilities()
        if self._account_authority in {"read-only", "read_only", "readonly"}:
            capabilities["orders"] = False
            capabilities["cancel_order"] = False
        return capabilities

    def status_detail(self) -> dict[str, Any]:
        account = self._account
        return {
            "account": {
                "account_number": str(getattr(account, "account_number", "") or ""),
                "nickname": str(getattr(account, "nickname", "") or ""),
                "account_type": str(getattr(account, "account_type_name", "") or ""),
                "authority_level": self._account_authority,
                "is_closed": bool(getattr(account, "is_closed", False)) if account else False,
            },
            "order_options": {
                "default_route": "SMART",
                "routes": ["SMART"],
                "route_editable": False,
                "hidden_order": False,
                "supported_tifs": list(self.supported_tifs()),
            },
        }

    async def disconnect(self) -> None:
        """断开连接，清除缓存"""
        self._gross_scope = self._gross_scan = None
        self._gross_prior = None
        self._gross_personal_prior.clear()
        self._gross_details.clear()
        self._gross_attempts.clear()
        self._gross_used.clear()
        self._gross_confirmed_sales.clear()
        self._gross_observed_sales.clear()
        self._gross_observed_full = False
        self._gross_watched_orders.clear()
        self._gross_watch_scope = None
        self._gross_watch_full = False
        await self.stop_account_events()
        await self._stop_quote_stream()
        session = self._session
        self._session = None
        self._account = None
        self._account_authority = "unknown"
        self._equity_cache.clear()
        self._connected = False
        client = getattr(session, "_client", None)
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass
        log.info("TastytradeBroker disconnected")

    async def start_account_events(self) -> None:
        if not AlertStreamer or not PlacedOrder or not CurrentPosition:
            raise RuntimeError("Tastytrade account alert stream is unavailable")
        if not self._connected or not self._session or not self._account:
            return
        async with self._account_event_lock:
            if self._account_stream_owner_task and not self._account_stream_owner_task.done():
                return
            await self._stop_account_events_locked()
            self._account_stream_stop_event = asyncio.Event()
            self._account_stream_ready_event = asyncio.Event()
            self._account_stream_error = None
            self._account_stream_owner_task = asyncio.create_task(
                self._account_stream_owner(),
                name="tt-account-stream-owner",
            )
            try:
                await asyncio.wait_for(self._account_stream_ready_event.wait(), timeout=15)
            except Exception:
                owner = self._account_stream_owner_task
                if owner and not owner.done():
                    owner.cancel()
                raise
            owner = self._account_stream_owner_task
            if owner and owner.done() and not owner.cancelled():
                owner.result()

    async def _account_stream_owner(self) -> None:
        """Own the TT account context from enter through exit in one task."""
        try:
            streamer = AlertStreamer(self._session)
            async with streamer as entered:
                self._account_streamer_cm = streamer
                self._account_streamer = entered if entered is not None else streamer
                await self._account_streamer.subscribe_accounts([self._account])
                self._account_event_tasks = [
                    asyncio.create_task(
                        self._consume_account_alerts(PlacedOrder, self._handle_order_alert),
                        name="tt-order-alerts",
                    ),
                    asyncio.create_task(
                        self._consume_account_alerts(CurrentPosition, self._handle_position_alert),
                        name="tt-position-alerts",
                    ),
                ]
                self._account_stream_ready_event.set()
                log.info("TT account event stream started")
                await self._account_stream_stop_event.wait()
        except Exception as exc:
            self._account_stream_error = exc
            raise
        finally:
            current = asyncio.current_task()
            tasks = list(self._account_event_tasks)
            self._account_event_tasks = []
            for task in tasks:
                if task is not current and not task.done():
                    task.cancel()
            if tasks:
                await asyncio.gather(*[task for task in tasks if task is not current], return_exceptions=True)
            self._account_streamer = None
            self._account_streamer_cm = None
            if not self._account_stream_ready_event.is_set():
                self._account_stream_ready_event.set()

    async def stop_account_events(self) -> None:
        restart_task = self._account_event_restart_task
        self._account_event_restart_task = None
        if restart_task and restart_task is not asyncio.current_task() and not restart_task.done():
            restart_task.cancel()
        async with self._account_event_lock:
            await self._stop_account_events_locked()

    async def _stop_account_events_locked(self) -> None:
        owner = self._account_stream_owner_task
        if owner and not owner.done():
            self._account_stream_stop_event.set()
            if owner is not asyncio.current_task():
                try:
                    await owner
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    log.warning("TT account streamer close failed: %s", exc)
        self._account_stream_owner_task = None
        self._account_event_tasks = []
        self._account_streamer = None
        self._account_streamer_cm = None
        self._account_stream_error = None

    async def _consume_account_alerts(self, alert_type: Any, handler: Any) -> None:
        try:
            stream = self._account_streamer.listen(alert_type)
            async for alert in stream:
                if not self._connected:
                    return
                handler(alert)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("TT account event stream failed (%s): %s", getattr(alert_type, "__name__", alert_type), exc)
            self._schedule_account_event_restart()

    def _schedule_account_event_restart(self) -> None:
        if not self._connected:
            return
        task = self._account_event_restart_task
        if task and not task.done():
            return
        self._account_event_restart_task = asyncio.create_task(
            self._restart_account_events(),
            name="tt-account-events-restart",
        )

    async def _restart_account_events(self) -> None:
        try:
            await asyncio.sleep(1.0)
            await self.stop_account_events()
            if self._connected:
                await self.start_account_events()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("TT account event stream restart failed: %s", exc)
        finally:
            if self._account_event_restart_task is asyncio.current_task():
                self._account_event_restart_task = None

    @staticmethod
    def _filled_quantity(order: Any) -> float:
        total = 0.0
        for leg in getattr(order, "legs", []) or []:
            for fill in getattr(leg, "fills", []) or []:
                try:
                    total += float(getattr(fill, "quantity", 0) or 0)
                except (TypeError, ValueError):
                    pass
        return total

    def _select_gross_watch(self, day: datetime.date) -> None:
        scope = (id(self._session), id(self._account), day)
        previous = self._gross_watch_scope
        if scope == previous:
            return
        if previous and previous[:2] == scope[:2] and previous[2] < day:
            # The order may close before the first new-day read. Keep only
            # still-live GTC identities, without carrying yesterday's fills.
            self._gross_watched_orders = {
                key: (fact[0], None, None, False, True)
                for key, fact in self._gross_watched_orders.items() if fact[4]
            }
        else:
            self._gross_watched_orders.clear()
        self._gross_watch_scope = scope
        self._gross_watch_full = False

    def _watch_gross_order(self, order: Any, day: datetime.date) -> None:
        """Remember sell evidence that may disappear from the live/day listings."""
        self._select_gross_watch(day)
        order_id = getattr(order, 'id', None)
        if not isinstance(order_id, int) or order_id <= 0:
            return
        updated = getattr(order, 'updated_at', None)
        stamp = updated if isinstance(updated, datetime.datetime) and updated.utcoffset() is not None else None
        status = _enum_text(getattr(order, 'status', None)).lower()
        terminal_today = status in _CLOSED_ORDER_STATES and _on_et_day(stamp, day) is True
        open_gtc = (status not in _CLOSED_ORDER_STATES
                    and _enum_text(getattr(order, 'time_in_force', None)).upper().startswith('GTC'))
        for leg in getattr(order, 'legs', None) or ():
            if (_enum_text(getattr(leg, 'instrument_type', None)).lower() != 'equity'
                    or _enum_text(getattr(leg, 'action', None)).lower() not in {'sell', 'sell to close'}):
                continue
            qty, value = _stock_fill_totals(leg, day)
            fills = getattr(leg, 'fills', None)
            needs_dated_fill = terminal_today and status == 'filled' and not fills
            prior_fills_only = terminal_today and qty == 0 and bool(fills)
            key = (order_id, leg.symbol)
            previous = self._gross_watched_orders.get(key)
            if not (open_gtc or needs_dated_fill or qty or prior_fills_only or previous):
                continue
            if needs_dated_fill:
                qty, value = None, None  # Wait for dated fills on this order.
            if previous and previous[0] is not None and (stamp is None or stamp < previous[0]):
                continue
            if previous and previous[0] == stamp and previous[1] and not qty:
                continue  # Sparse repeat of the same version cannot erase dated fills.
            if not previous and len(self._gross_watched_orders) >= REALIZED_GROSS_CACHE_SIZE:
                self._gross_watch_full = True
                continue
            self._gross_watched_orders[key] = (stamp, qty, value, needs_dated_fill, open_gtc)

    def _handle_order_alert(self, order: Any) -> None:
        account_number = str(getattr(order, "account_number", "") or "")
        selected = str(getattr(self._account, "account_number", "") or "")
        if selected and account_number != selected:
            return
        legs = getattr(order, 'legs', None) or []
        equity_leg = (legs[0] if len(legs) == 1
                      and _enum_text(getattr(legs[0], 'instrument_type', None)).lower() == 'equity' else None)
        avg_fill_price = 0.0
        if equity_leg is not None:
            qty, value = _stock_fill_totals(equity_leg, None)
            if qty and value is not None:
                avg_fill_price = float(value / qty)
        if selected and self._connected:
            self._watch_gross_order(order, datetime.datetime.now(ZoneInfo("America/New_York")).date())
        status = str(getattr(order, "status", "") or "")
        filled = self._filled_quantity(order)
        try:
            quantity = float(getattr(order, "size", 0) or 0)
        except (TypeError, ValueError):
            quantity = 0.0
        remaining = max(0.0, quantity - filled)
        if filled > 0 and remaining > 0:
            status = "Partial"
        elif status == "Routed":
            status = "Routing"
        elif status == "In Flight":
            status = "Routing"
        elif status == "Cancel Requested":
            status = "Cancelling"
        owner = _order_trader(order, selected, getattr(order, "updated_at", None))
        self._on_order_event({
            **({"_profit_owner": owner} if owner is not None else {}),
            "order_id": str(getattr(order, "id", "") or ""),
            "symbol": str(getattr(order, "underlying_symbol", "") or "").upper(),
            "status": status,
            "status_message": str(getattr(order, "reject_reason", "") or ""),
            "filled_qty": filled,
            "remaining_qty": remaining,
            "avg_fill_price": avg_fill_price,
            "action": _enum_text(getattr(equity_leg, 'action', None)),
            "can_cancel": bool(getattr(order, "cancellable", False)),
            "updated_at": str(getattr(order, "updated_at", "") or ""),
        })

    def _handle_position_alert(self, position: Any) -> None:
        account_number = str(getattr(position, "account_number", "") or "")
        selected = str(getattr(self._account, "account_number", "") or "")
        if selected and account_number != selected:
            return
        self._on_position_event({
            "reason": "position_update",
            "symbol": str(getattr(position, "symbol", "") or "").upper(),
            "updated_at": str(getattr(position, "updated_at", "") or ""),
        })


    async def is_connected(self) -> bool:
        """检查 Session 是否有效"""
        if not self._connected or not self._session:
            return False
        # TT Session 对象有 is_active 或类似属性
        return hasattr(self._session, "session_token") and bool(getattr(
            self._session, "session_token", None
        ))

    async def reconnect(self) -> bool:
        """重新创建 Session 连接"""
        return await self.connect(self._credentials)

    def _ensure_session(self) -> tuple[Any, Any]:
        """
        确保返回有效的 (session, account)，类似 origin_demo.get_fresh()
        
        Raises:
            RuntimeError: 未连接时抛出
        """
        if not self._connected or not self._session or not self._account:
            raise RuntimeError("TastytradeBroker not connected. Call connect() first.")
        return self._session, self._account

    @staticmethod
    def _normalize_place_order_response(response: Any) -> dict:
        placed_order = getattr(response, "order", None) if response else None
        if placed_order is None:
            return {
                "success": False,
                "code": "ORDER_RESPONSE_INVALID",
                "order_id": "",
                "status": "Rejected",
                "status_message": "券商未返回订单信息",
            }
        order_id = str(getattr(placed_order, "id", "") or "")
        order_status = str(getattr(placed_order, "status", "") or "").split(".")[-1]
        status_message = str(getattr(placed_order, "reject_reason", "") or "")
        if order_status == "Rejected":
            return {
                "success": False,
                "code": "ORDER_REJECTED",
                "order_id": order_id,
                "status": order_status,
                "status_message": status_message or "订单被券商拒绝",
            }
        return {
            "success": True,
            "order_id": order_id,
            "status": order_status or "Received",
            "status_message": status_message,
        }

    async def place_order(self, order_params: dict) -> dict:
        """下单"""
        self._trade_activity += 1
        try:
            return await self._place_order_impl(order_params)
        finally:
            self._trade_activity = max(0, self._trade_activity - 1)

    async def _place_order_impl(self, order_params: dict) -> dict:
        tif_str = str(order_params.get("tif") or "Day").strip() or "Day"
        if tif_str not in self.supported_tifs():
            return {
                "success": False,
                "code": "ORDER_UNSUPPORTED_TIF",
                "order_id": "",
                "status": "Rejected",
                "status_message": f"当前交易通道不支持 {tif_str} 订单",
            }

        s, a = await self._get_fresh()
        symbol = order_params["symbol"]
        qty = order_params.get("qty", 1)
        price = float(order_params.get("price", 0.0))
        action_str = order_params.get("action", "Buy to Open")
        order_type_str = order_params.get("order_type", "limit")
        route = str(order_params.get("route") or "SMART").strip().upper()
        hidden = bool(order_params.get("hidden", False))
        if route and route not in {"SMART", "DEFAULT"}:
            raise ValueError("tastytrade only supports SMART route in this Client")
        if hidden:
            raise ValueError("tastytrade does not support hidden orders in this Client")

        act = ACTION_MAP.get(action_str, OrderAction.BUY_TO_OPEN)
        tif_enum = TIF_MAP[tif_str]
        is_buy = "Buy" in action_str

        equity = await self._get_equity(s, symbol)
        leg = equity.build_leg(Decimal(str(qty)), act)

        if order_type_str == "market":
            order = NewOrder(time_in_force=tif_enum, order_type=OrderType.MARKET, legs=[leg])
            sdk_price = "MKT"
        else:
            signed = Decimal(str(price)) * (-1 if is_buy else 1)
            order = NewOrder(
                time_in_force=tif_enum, order_type=OrderType.LIMIT,
                legs=[leg], price=signed,
            )
            sdk_price = str(signed)

        if order_params.get("_trader_id") is not None:
            order.external_identifier = tt_order_ref(order_params["_trader_id"])

        log.info(
            "[ORDER_DIAG][TT_SUBMIT] symbol=%s action=%s qty=%s client_price=%s sdk_price=%s order_type=%s tif=%s route=%s hidden=%s is_buy=%s",
            symbol,
            action_str,
            qty,
            price,
            sdk_price,
            order_type_str,
            tif_str,
            route,
            hidden,
            is_buy,
        )

        resp = await a.place_order(s, order, dry_run=False)
        result = self._normalize_place_order_response(resp)
        if not result["success"]:
            log.warning(
                "Order rejected: %s %s %s @ %s reason=%s",
                action_str,
                qty,
                symbol,
                price,
                result["status_message"] or "unknown",
            )
            log.warning(
                "[ORDER_DIAG][TT_REJECT] symbol=%s action=%s qty=%s client_price=%s sdk_price=%s order_type=%s tif=%s route=%s hidden=%s code=%s status=%s reason=%s",
                symbol,
                action_str,
                qty,
                price,
                sdk_price,
                order_type_str,
                tif_str,
                route,
                hidden,
                result.get("code", ""),
                result.get("status", ""),
                result.get("status_message", ""),
            )
            return result
        log.info(f"Order placed: {action_str} {qty} {symbol} @ {price}")
        return result

    async def cancel_order(self, order_id: str) -> dict:
        """撤单"""
        self._trade_activity += 1
        try:
            s, a = await self._get_fresh()
            await a.delete_order(s, order_id)
            log.info(f"Order cancelled: {order_id}")
            return {"success": True}
        finally:
            self._trade_activity = max(0, self._trade_activity - 1)

    async def collect_finance_report(self, trade_date: str, timeout: float = 12.0) -> dict:
        """Collect account finance data without refreshing or replacing the TT session."""
        if self._finance_lock.locked() or self._trade_activity:
            raise FinanceCollectionSkipped("FINANCE_BUSY", "Tastytrade finance read already in progress")
        try:
            await asyncio.wait_for(self._finance_lock.acquire(), timeout=0.05)
        except asyncio.TimeoutError as exc:
            raise FinanceCollectionSkipped("FINANCE_BUSY", "Tastytrade finance read lock unavailable") from exc

        try:
            session = self._session
            account = self._account
            if self._trade_activity or not self._connected or session is None or account is None:
                raise FinanceCollectionSkipped("BROKER_NOT_READY", "Tastytrade session is not connected")

            try:
                day = datetime.date.fromisoformat(str(trade_date or ""))
            except ValueError as exc:
                raise ValueError("trade_date must use YYYY-MM-DD") from exc

            async def collect() -> dict:
                from zoneinfo import ZoneInfo

                def ensure_idle() -> None:
                    if self._trade_activity:
                        raise FinanceCollectionSkipped(
                            "FINANCE_PREEMPTED",
                            "Tastytrade trade request preempted finance collection",
                        )

                ny_today = datetime.datetime.now(ZoneInfo("America/New_York")).date()
                is_current = day == ny_today
                transactions: list[Any] = []
                transactions_complete = True
                page_size = 250
                for page_offset in range(20):
                    ensure_idle()
                    page = await account.get_history(
                        session,
                        per_page=page_size,
                        page_offset=page_offset,
                        sort="Asc",
                        start_date=day,
                        end_date=day,
                    )
                    transactions.extend(page)
                    if len(page) < page_size:
                        break
                else:
                    transactions_complete = False

                balance = None
                equity_open = None
                equity_close = None
                positions: list[Any] = []
                if is_current:
                    ensure_idle()
                    balance = await account.get_balances(session, currency="USD")
                    ensure_idle()
                    positions = await account.get_positions(
                        session,
                        include_closed=True,
                        include_marks=True,
                    )
                    equity_close = _finance_float(getattr(balance, "net_liquidating_value", None), nullable=True)
                    equity_open = self._finance_equity_open_cache.get(day.isoformat())
                    if equity_open is None:
                        ensure_idle()
                        bod = await account.get_balance_snapshots(
                            session,
                            snapshot_date=day,
                            time_of_day="BOD",
                            currency="USD",
                        )
                        if bod:
                            equity_open = _finance_float(
                                getattr(bod[-1], "net_liquidating_value", None),
                                nullable=True,
                            )
                            if equity_open is not None:
                                self._finance_equity_open_cache[day.isoformat()] = equity_open
                else:
                    ensure_idle()
                    bod = await account.get_balance_snapshots(
                        session,
                        snapshot_date=day,
                        time_of_day="BOD",
                        currency="USD",
                    )
                    ensure_idle()
                    eod = await account.get_balance_snapshots(
                        session,
                        snapshot_date=day,
                        time_of_day="EOD",
                        currency="USD",
                    )
                    if bod:
                        equity_open = _finance_float(getattr(bod[-1], "net_liquidating_value", None), nullable=True)
                    if eod:
                        balance = eod[-1]
                        equity_close = _finance_float(getattr(balance, "net_liquidating_value", None), nullable=True)

                ensure_idle()
                return _build_tastytrade_finance_report(
                    account=account,
                    trade_date=day,
                    transactions=transactions,
                    transactions_complete=transactions_complete,
                    balance=balance,
                    positions=positions,
                    equity_open=equity_open,
                    equity_close=equity_close,
                )

            try:
                report = await asyncio.wait_for(collect(), timeout=max(2.0, float(timeout)))
            except asyncio.TimeoutError as exc:
                raise FinanceCollectionSkipped("FINANCE_TIMEOUT", "Tastytrade finance read timed out") from exc
            if self._session is not session or self._account is not account or not self._connected:
                raise FinanceCollectionSkipped("BROKER_CHANGED", "Tastytrade session changed during finance read")
            return report
        finally:
            self._finance_lock.release()

    async def get_positions(self, filters: dict | None = None) -> list[dict]:
        """获取持仓列表"""
        s, a = await self._get_fresh()
        raw_positions = await a.get_positions(s, include_closed=True)
        today = datetime.datetime.now(ZoneInfo("America/New_York")).date()

        result = []
        for p in raw_positions:
            quantity = float(p.quantity)
            realized_date = getattr(p, "realized_day_gain_date", None)
            if isinstance(realized_date, str):
                try:
                    realized_date = datetime.date.fromisoformat(realized_date)
                except ValueError:
                    realized_date = None

            realized_today = _finance_float(getattr(p, "realized_day_gain", None), nullable=True)
            if realized_date is not None and realized_date != today:
                realized_today = 0.0
            if quantity == 0 and realized_date != today:
                continue

            result.append({
                "symbol": p.symbol,
                "quantity": quantity,
                "direction": getattr(p, "quantity_direction", "Long"),
                "average_open_price": float(p.average_open_price or 0),
                "close_price": float(p.close_price or 0),
                "realized_today": realized_today,
            })

        # 可选过滤
        if filters and "symbols" in filters:
            sym_set = set(filters["symbols"])
            result = [p for p in result if p["symbol"] in sym_set]

        log.info(f"Positions retrieved: {len(result)} items")
        return result

    async def get_realized_gross(self, trade_date: str, *, trader_id=None, trader_since=None,
                                 legacy_exclusive=False) -> dict:
        unavailable = {"by_symbol": {}, "complete": False, "scope_complete": False}
        if self._trade_activity or self._realized_gross_lock.locked():
            return unavailable | {"status": "pending"}
        async with self._realized_gross_lock:
            try:
                return await self._get_realized_gross(datetime.date.fromisoformat(trade_date), trader_id=trader_id,
                                                      trader_since=trader_since, legacy_exclusive=legacy_exclusive)
            except FinanceCollectionSkipped as exc:
                return unavailable | {"status": "pending"} if exc.code == "FINANCE_BUSY" else unavailable
            except TimeoutError:
                return unavailable

    async def _get_realized_gross(self, day: datetime.date, *, trader_id=None, trader_since=None,
                                  legacy_exclusive=False) -> dict:
        session, account = self._ensure_session()
        account_number = str(getattr(account, "account_number", "") or "")
        unavailable = {"by_symbol": {}, "complete": False, "scope_complete": False}
        if not account_number:
            return unavailable
        deadline = time.monotonic() + REALIZED_GROSS_TIMEOUT_SECONDS
        reads = _GrossReadSession(session)

        def ensure_idle() -> None:
            expiration = getattr(session, "session_expiration", None)
            if self._trade_activity or self._finance_lock.locked():
                raise FinanceCollectionSkipped("FINANCE_BUSY", "Trading has priority over a gross read")
            if (
                not self._connected or self._session is not session or self._account is not account
                or self._gross_scope != scope or self._gross_watch_scope != (id(session), id(account), day)
                or (isinstance(expiration, (int, float)) and expiration <= time.time() + 60)
            ):
                raise FinanceCollectionSkipped("GROSS_UNAVAILABLE", "Tastytrade gross read unavailable")

        scope = (id(session), id(account), account_number, day, trader_id, trader_since, legacy_exclusive)
        self._select_gross_watch(day)
        if self._gross_scope != scope:
            self._gross_scope, self._gross_scan = scope, None
            self._gross_prior = None
            self._gross_personal_prior.clear()
            self._gross_details.clear()
            self._gross_attempts.clear()
            self._gross_used.clear()
            self._gross_confirmed_sales.clear()
            self._gross_observed_sales.clear()
            self._gross_observed_full = False
        now = time.monotonic()
        if self._gross_prior is not None and now - self._gross_prior[2] >= REALIZED_GROSS_CACHE_SECONDS:
            self._gross_prior = None
        for tx_id in list(self._gross_details):
            if now - self._gross_used.get(tx_id, float('-inf')) >= REALIZED_GROSS_CACHE_SECONDS:
                self._gross_details.pop(tx_id, None)
                self._gross_used.pop(tx_id, None)
        # Abandon an interrupted scan only after inactivity, not every read budget.
        if self._gross_scan is None or now - self._gross_scan[3] > 300:
            self._gross_scan = (_GrossPages(), _GrossPages(), _GrossPages(), now)
        trade_pages, order_pages, live_pages, _ = self._gross_scan
        self._gross_scan = (trade_pages, order_pages, live_pages, now)
        resumed = {page for page in (trade_pages, order_pages, live_pages) if page.offset}
        ny = ZoneInfo("America/New_York")
        start = datetime.datetime.combine(day, datetime.time.min, ny).astimezone(datetime.timezone.utc)
        end = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time.min, ny).astimezone(datetime.timezone.utc)
        inception = start
        has_opening = False
        if trader_id is not None:
            bounds = [stamp for stamp in (trader_since, getattr(account, 'opened_at', None))
                      if isinstance(stamp, datetime.datetime) and stamp.utcoffset() is not None]
            has_opening = bool(bounds)
            if bounds:
                inception = max(bounds)
                if inception >= end:
                    return unavailable

        async def load_trades(offset):
            return await account.get_history(reads, per_page=REALIZED_GROSS_PAGE_SIZE, page_offset=offset,
                                             sort="Asc", start_at=start, end_at=end)

        async def load_orders(offset):
            return await account.get_order_history(reads, per_page=REALIZED_GROSS_ORDER_PAGE_SIZE, page_offset=offset,
                                                   sort="Asc", start_at=start, end_at=end)

        async def load_live(offset):
            return await reads.live_order_page(account, offset)

        if trader_id is not None:
            return await self._personal_gross(account, reads, trader_id, legacy_exclusive, has_opening,
                                              inception, start, end, ensure_idle, deadline, (
                (trade_pages, load_trades, REALIZED_GROSS_PAGE_SIZE),
                (order_pages, load_orders, REALIZED_GROSS_ORDER_PAGE_SIZE),
                (live_pages, load_live, REALIZED_GROSS_LIVE_PAGE_SIZE),
            ))

        def sale_signatures(rows, reversed_ids=()):
            signatures: dict[str, dict[int, tuple]] = {}
            for sale in rows:
                tx_id = getattr(sale, 'id', None)
                symbol = getattr(sale, 'symbol', None)
                if (type(tx_id) is int and tx_id > 0 and tx_id not in reversed_ids and symbol
                        and getattr(sale, 'account_number', None) == account_number
                        and not getattr(sale, 'reverses_id', None) and _equity_trade(sale)
                        and _enum_text(getattr(sale, 'action', None)).lower() in {'sell', 'sell to close'}
                        and _on_et_day(getattr(sale, 'executed_at', None), day) is True):
                    signatures.setdefault(symbol, {})[tx_id] = _gross_signature(sale, lots=False)
            return signatures

        def remember_sales(signatures):
            new_sales = {symbol: facts.keys() - self._gross_observed_sales.get(symbol, set())
                         for symbol, facts in signatures.items()}
            if sum(map(len, self._gross_observed_sales.values())) + sum(map(len, new_sales.values())) > REALIZED_GROSS_MAX_ROWS:
                self._gross_observed_full = True
                return
            for symbol, ids in new_sales.items():
                if ids:
                    self._gross_observed_sales.setdefault(symbol, set()).update(ids)

        def pending_result(symbols, reason='pending'):
            if symbols:
                return unavailable | {'by_symbol': dict.fromkeys(symbols), 'status': reason,
                                      'by_symbol_status': dict.fromkeys(symbols, 'conflict')}
            return unavailable | {'status': reason}

        # A valid partial page already proves a new sale, even when a later
        # page fails or its pagination metadata forces the cursor to rewind.
        read_trades = []
        if not await trade_pages.read(load_trades, ensure_idle, deadline, page_size=REALIZED_GROSS_PAGE_SIZE,
                                      on_page=read_trades.extend):
            signatures = sale_signatures(read_trades)
            remember_sales(signatures)
            changed = {symbol for symbol, facts in signatures.items()
                       if any(self._gross_confirmed_sales.get(symbol, {}).get(tx_id) != signature
                              for tx_id, signature in facts.items())}
            return pending_result(changed)
        if any(getattr(tx, 'account_number', None) != account_number for tx in trade_pages.rows):
            self._gross_scan = None
            return unavailable
        by_id: dict[int, Any] = {}
        conflicts: set[int] = set()
        by_symbol: dict[str, Decimal | None] = {}
        scope_complete = not self._gross_watch_full
        statuses: dict[str, str] = {}
        for transaction in trade_pages.rows:
            tx_id = getattr(transaction, 'id', None)
            if not isinstance(tx_id, int) or tx_id <= 0:
                if _equity_trade(transaction) and _on_et_day(getattr(transaction, 'executed_at', None), day) is not False:
                    symbol = getattr(transaction, 'symbol', None)
                    if not symbol:
                        return unavailable
                    by_symbol[symbol] = None
                    statuses[symbol] = 'conflict'
                continue
            previous = by_id.get(tx_id)
            if previous is not None and _gross_signature(previous) != _gross_signature(transaction):
                # A missing lot list may be enriched; two contradictory lot lists cannot.
                same_fill = _gross_signature(previous, lots=False) == _gross_signature(transaction, lots=False)
                if same_fill and (not getattr(previous, 'lots', None) or not getattr(transaction, 'lots', None)):
                    if getattr(previous, 'lots', None):
                        transaction = previous
                else:
                    conflicts.add(tx_id)
                    for entry in (previous, transaction):
                        if _equity_trade(entry) and getattr(entry, 'symbol', None):
                            by_symbol[entry.symbol] = None
                            statuses[entry.symbol] = 'conflict'
            by_id[tx_id] = transaction
        reversed_ids = {target for tx_id, transaction in by_id.items()
                        if tx_id not in conflicts and _equity_trade(transaction)
                        and type(target := getattr(transaction, 'reverses_id', None)) is int
                        and target > 0 and target != tx_id}
        for tx_id in reversed_ids:
            self._gross_details.pop(tx_id, None)

        # Even if the next order/cost read stalls, a new or corrected sell
        # on the transaction list invalidates the last published profit.
        sale_facts = sale_signatures(by_id.values(), reversed_ids)
        changed_sales = {symbol for symbol in self._gross_confirmed_sales.keys() | sale_facts.keys()
                         if self._gross_confirmed_sales.get(symbol) != sale_facts.get(symbol)}

        # Keep observed sales even if their cost has never been available.
        # An omitted transaction and an omitted order fill cannot prove a cancellation.
        for symbol, observed in self._gross_observed_sales.items():
            removed = observed - sale_facts.get(symbol, {}).keys()
            if not removed:
                continue
            resolved = set()
            for tx_id in removed:
                moved = by_id.get(tx_id)
                if tx_id in reversed_ids or (
                    tx_id not in conflicts and _equity_trade(moved)
                    and getattr(moved, 'symbol', None) == symbol
                    and _enum_text(getattr(moved, 'action', None)).lower() in {'sell', 'sell to close'}
                    and _on_et_day(getattr(moved, 'executed_at', None), day) is False
                ):
                    resolved.add(tx_id)
            # Keep resolved evidence until the full order check confirms the zero
            # or revised amount. A query failure must not erase the prior sale.
            if resolved != removed:
                by_symbol[symbol] = None
                statuses[symbol] = 'conflict'
            elif symbol not in sale_facts:
                by_symbol.setdefault(symbol, Decimal(0))

        remember_sales(sale_facts)
        if self._gross_observed_full:
            self._gross_scan = None
            return unavailable | {'status': 'conflict'}

        def orders_pending(reason: str = 'pending') -> dict:
            ensure_idle()
            return pending_result(changed_sales | statuses.keys(), reason)

        # The official order search requires a start and permits <=200 per page.
        # Earlier GTC orders are also resolved by the day's transaction order IDs.
        try:
            for pages, loader, size in (
                (order_pages, load_orders, REALIZED_GROSS_ORDER_PAGE_SIZE),
                (live_pages, load_live, REALIZED_GROSS_LIVE_PAGE_SIZE),
            ):
                if not await pages.read(loader, ensure_idle, deadline, page_size=size):
                    return orders_pending()
            for pages, loader, size in (
                (trade_pages, load_trades, REALIZED_GROSS_PAGE_SIZE),
                (order_pages, load_orders, REALIZED_GROSS_ORDER_PAGE_SIZE),
                (live_pages, load_live, REALIZED_GROSS_LIVE_PAGE_SIZE),
            ):
                if (pages in resumed or pages.offset > 1) and not await pages.verify_head(
                    loader, ensure_idle, deadline, page_size=size,
                ):
                    return orders_pending()
        except FinanceCollectionSkipped:
            raise
        except Exception as exc:
            log.debug('TT gross order list unavailable: %s', type(exc).__name__)
            return orders_pending('unavailable')
        ensure_idle()
        self._gross_scan = None
        live_orders = live_pages.rows
        for order in live_orders:
            if getattr(order, 'account_number', None) == account_number:
                self._watch_gross_order(order, day)
        watched = self._gross_watched_orders.copy()
        attempted: set[int] = set()

        async def details(ids, *, orders: bool = False, versions: dict | None = None) -> None:
            wanted_ids = ({('order', key) for key in ids} if orders else set(ids) - conflicts - reversed_ids)
            now = time.monotonic()
            for key in wanted_ids:
                self._gross_used[key] = now
                entry = self._gross_details.get(key)
                if versions and entry and entry[2] != versions.get(key):
                    self._gross_details.pop(key)
            pending = {key for key in wanted_ids - attempted if self._gross_details.get(key, (0, None))[0] <= now}
            # Never let repeatedly failing early lots starve later lots.
            # Used historical facts stay available while a bounded refresh
            # revalidates them. TTL must not erase progress halfway through a large read.
            remaining_calls = REALIZED_GROSS_MAX_COST_LOOKUPS
            if orders:
                order_budget = min(8, max(1, REALIZED_GROSS_MAX_COST_LOOKUPS // 3))
                remaining_calls = order_budget - sum(isinstance(key, tuple) for key in attempted)
            for tx_id in sorted(pending, key=lambda key: (
                    self._gross_details.get(key, (0, None))[1] is not None,
                    self._gross_attempts.get(key, float('-inf')))):
                if len(attempted) >= REALIZED_GROSS_MAX_COST_LOOKUPS or remaining_calls <= 0:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                ensure_idle()
                attempted.add(tx_id)
                remaining_calls -= 1
                self._gross_attempts[tx_id] = time.monotonic()
                self._gross_attempts.move_to_end(tx_id)
                detail = None
                try:
                    lookup_id = tx_id[1] if orders else tx_id
                    read = account.get_order(session, lookup_id) if orders else account.get_transaction(reads, lookup_id)
                    candidate = await asyncio.wait_for(read, min(REALIZED_GROSS_DETAIL_TIMEOUT, remaining))
                    ensure_idle()
                    if getattr(candidate, 'id', None) == lookup_id and getattr(candidate, 'account_number', None) == account_number:
                        detail = candidate
                except FinanceCollectionSkipped:
                    raise
                except Exception as exc:  # noqa: BLE001 -- Isolate third-party detail failures per symbol.
                    log.debug('TT gross transaction detail unavailable: %s', type(exc).__name__)
                ttl = REALIZED_GROSS_CACHE_SECONDS if detail is not None else 15
                version = versions.get(tx_id) if versions else None
                self._gross_details[tx_id] = (time.monotonic() + ttl, detail, version)
                self._gross_details.move_to_end(tx_id)
                while len(self._gross_details) > REALIZED_GROSS_CACHE_SIZE:
                    expired, _ = self._gross_details.popitem(last=False)
                    self._gross_used.pop(expired, None)
                while len(self._gross_attempts) > REALIZED_GROSS_CACHE_SIZE:
                    self._gross_attempts.popitem(last=False)
            # References not yet fetched must not grow a second unbounded cache.
            self._gross_used = {key: used for key, used in self._gross_used.items() if key in self._gross_details}

        order_fills: dict[tuple[int, str], set[tuple[Decimal, Decimal | None]]] = {}
        newer_orders = set()
        terminal_orders = {}
        buy_order_keys: set[tuple[int, str]] = set()
        listed_orders = order_pages.rows + live_orders
        listed_ids = {getattr(order, 'id', None) for order in listed_orders}
        missing_ids = {getattr(tx, 'order_id', None) for tx in by_id.values()
                       if _equity_trade(tx) and _on_et_day(getattr(tx, 'executed_at', None), day) is True
                       and _enum_text(getattr(tx, 'action', None)).lower() in {'sell', 'sell to close'}}
        missing_ids.update(key[0] for key in watched)
        missing_ids = {key for key in missing_ids - listed_ids if isinstance(key, int) and key > 0}
        order_versions = {('order', key[0]): fact for key, fact in watched.items() if key[0] in missing_ids}
        await details(missing_ids, orders=True, versions=order_versions)
        for key in missing_ids:
            order = self._gross_details.get(('order', key), (0, None))[1]
            if order is not None:
                listed_orders.append(order)
        for order in listed_orders:
            if getattr(order, 'account_number', None) != account_number:
                return unavailable
            updated = getattr(order, 'updated_at', None)
            status = _enum_text(getattr(order, 'status', None)).lower()
            terminal_today = status in _CLOSED_ORDER_STATES and _on_et_day(updated, day) is True
            for leg in order.legs:
                if _enum_text(leg.instrument_type).lower() != 'equity':
                    continue
                side = _enum_text(leg.action).lower()
                key = (order.id, leg.symbol)
                if side in {'buy', 'buy to open'}:
                    buy_order_keys.add(key)
                    continue
                if side not in {'sell', 'sell to close'}:
                    continue
                readings = order_fills.setdefault(key, set())
                hint = watched.get(key)
                filled, value = _stock_fill_totals(leg, day)
                if hint and isinstance(updated, datetime.datetime) and updated.utcoffset() is not None:
                    if filled is not None and hint[0] is not None and updated > hint[0]:
                        newer_orders.add(key)
                    if hint[4] and status in _CLOSED_ORDER_STATES and (hint[0] is None or updated >= hint[0]):
                        terminal_orders[key] = updated
                # A previously live order has disappeared from both listings.
                # Its point lookup can still lag both the terminal event and the ledger.
                if hint and key[0] in missing_ids and not filled and status not in _CLOSED_ORDER_STATES:
                    by_symbol[leg.symbol] = None
                    statuses.setdefault(leg.symbol, 'pending')
                fills = getattr(leg, 'fills', None)
                if terminal_today and status == 'filled' and not filled and not fills:
                    by_symbol[leg.symbol] = None
                    statuses[leg.symbol] = 'conflict'
                elif filled is not None:
                    readings.add((filled, value))
                    if terminal_today and filled == 0 and fills:
                        by_symbol.setdefault(leg.symbol, Decimal(0))
                elif fills:
                    by_symbol[leg.symbol] = None
                    statuses[leg.symbol] = 'conflict'
        for key, (_, qty, value, needs_dated_fill, _) in watched.items():
            readings = order_fills.get(key)
            if readings is None or (needs_dated_fill and qty is None and key not in newer_orders
                                    and not any(q for q, _ in readings)):
                by_symbol[key[1]] = None
                statuses.setdefault(key[1], 'conflict' if qty or needs_dated_fill else 'pending')
            elif qty and key not in newer_orders:
                readings.add((qty, value))
        sales = {}
        for tx_id, sale in by_id.items():
            if tx_id in reversed_ids or getattr(sale, 'reverses_id', None) or not _equity_trade(sale):
                continue
            side = _enum_text(getattr(sale, 'action', None)).lower()
            on_day = _on_et_day(getattr(sale, 'executed_at', None), day)
            if on_day is False:
                continue
            symbol = str(getattr(sale, 'symbol', '') or '')
            key = (getattr(sale, 'order_id', None), symbol)
            if side in {'buy', 'buy to open'} and key in buy_order_keys and on_day is True:
                by_symbol.setdefault(symbol, Decimal(0))
            if side not in {'sell', 'sell to close'}:
                continue
            if not symbol:
                return unavailable
            if key not in order_fills or on_day is None or tx_id in conflicts:
                by_symbol[symbol] = None
                if on_day is None or tx_id in conflicts:
                    statuses[symbol] = 'conflict'
                else:
                    statuses.setdefault(symbol, 'pending')
                continue
            sales[tx_id] = sale

        def cached(key):
            return self._gross_details.get(key, (0, None))[1]

        async def sale_details(ids):
            versions = {key: _gross_signature(by_id[key]) for key in ids}
            await details(versions, versions=versions)
            for key in ids:
                detail = cached(key)
                if detail is None:
                    continue
                listed = by_id[key]
                if (_gross_signature(detail, lots=False) != _gross_signature(listed, lots=False)
                        or (getattr(listed, 'lots', None) and getattr(detail, 'lots', None)
                            and _lot_allocation(listed) != _lot_allocation(detail))):
                    by_symbol[listed.symbol] = None
                    statuses[listed.symbol] = 'conflict'
                else:
                    sales[key] = detail

        valid_ids = by_id.keys() - conflicts - reversed_ids
        buys = {key: by_id[key] for key in valid_ids}

        async def buy_details(items, *, review_listed=False):
            prices: dict[int, set] = {}
            for sale in items:
                for lot in getattr(sale, 'lots', None) or ():
                    key = getattr(lot, 'transaction_id', None)
                    if isinstance(key, int) and key > 0 and (review_listed or key not in by_id):
                        prices.setdefault(key, set()).add(_positive_decimal(getattr(lot, 'price', None)))
            versions = {key: frozenset(values) for key, values in prices.items()}
            await details(versions, versions=versions)
            for key in prices.keys() - by_id.keys() - reversed_ids:
                if cached(key) is not None:
                    buys[key] = cached(key)
                else:
                    buys.pop(key, None)

        await sale_details([key for key, sale in sales.items() if not getattr(sale, 'lots', None)])
        await buy_details(sales.values())
        suspect = {key for key, sale in sales.items()
                   if getattr(sale, 'lots', None) and _realized_sell_gross(sale, buys, {}) is None
                   and all(lot.transaction_id in buys or lot.transaction_id in self._gross_details
                           for lot in sale.lots)}
        # Full transaction detail may already have corrected the list's stale lots.
        # Read both sides even when the original buy was present on the list.
        if suspect:
            await sale_details(suspect)
            await buy_details([sales[key] for key in suspect], review_listed=True)

        opened = getattr(account, 'opened_at', None)
        if not isinstance(opened, datetime.datetime) or opened.utcoffset() is None or opened >= end:
            opened = None
        no_lots = {sale.symbol for sale in sales.values() if not getattr(sale, 'lots', None)}
        since = [opened] if no_lots and opened is not None else []
        for tx_id in suspect:
            for lot in getattr(sales[tx_id], 'lots', None) or ():
                bought = getattr(buys.get(lot.transaction_id), 'executed_at', None)
                if (isinstance(bought, datetime.datetime) and bought.utcoffset() is not None
                        and bought < start):
                    since.append(bought)
        prior_rows = None
        if since:
            earliest = min(since)
            if earliest >= start:
                prior_rows = []
            else:
                if self._gross_prior is None or self._gross_prior[0] != earliest:
                    self._gross_prior = (earliest, _GrossPages(), time.monotonic())
                _, pages, _ = self._gross_prior
                reuse_complete = pages.complete
                if not reuse_complete:
                    self._gross_prior = (earliest, pages, time.monotonic())

                async def load_prior(offset):
                    return await account.get_history(reads, per_page=REALIZED_GROSS_PAGE_SIZE,
                                                     page_offset=offset, sort='Asc', start_at=earliest, end_at=start)

                try:
                    if (await pages.read(load_prior, ensure_idle, deadline, page_size=REALIZED_GROSS_PAGE_SIZE)
                            and await pages.verify_head(load_prior, ensure_idle, deadline, page_size=REALIZED_GROSS_PAGE_SIZE)):
                        if all(getattr(tx, 'account_number', None) == account_number
                               and isinstance(stamp := getattr(tx, 'executed_at', None), datetime.datetime)
                               and stamp.utcoffset() is not None and earliest <= stamp <= start
                               for tx in pages.rows):
                            prior_rows = pages.rows
                        # At expiry the entire range is reread, including changes
                        # beyond the first page. Reusing a completed scan never
                        # extends its lifetime. Unversioned replies are not cached.
                        if prior_rows is None or pages._head is None:
                            self._gross_prior = None
                        elif not reuse_complete:
                            self._gross_prior = (earliest, pages, time.monotonic())
                except FinanceCollectionSkipped as exc:
                    if exc.code != 'GROSS_CAPACITY':
                        raise
                    self._gross_prior = None
                except Exception as exc:
                    log.debug('TT gross historical activity unavailable: %s', type(exc).__name__)

        prior_by_id = {tx.id: tx for tx in prior_rows or () if type(getattr(tx, 'id', None)) is int}
        prior_reversals = {getattr(tx, 'reverses_id', None) for tx in prior_rows or ()}
        orders_by_id = {order.id: order for order in listed_orders} if suspect else {}
        missing_buy_orders = {buy.order_id for key in suspect for lot in getattr(sales[key], 'lots', None) or ()
                              if (buy := buys.get(lot.transaction_id)) is not None
                              and (_on_et_day(buy.executed_at, day) is True or buy.id in prior_by_id)
                              and isinstance(buy.order_id, int) and buy.order_id not in orders_by_id}
        if missing_buy_orders:
            await details(missing_buy_orders, orders=True)
            orders_by_id.update((key, cached(('order', key))) for key in missing_buy_orders)
        movements = {symbol for symbol, _ in _stock_movements(trade_pages.rows)} if suspect else set()
        prior_movements = {symbol for symbol, _ in _stock_movements(prior_rows or ())}
        initial_unknown = {symbol for symbol, amount in by_symbol.items() if amount is None}
        consumed: dict[int, Decimal] = {}
        transaction_qty: dict[tuple[int, str], Decimal] = {}
        transaction_value: dict[tuple[int, str], Decimal] = {}
        for tx_id, sale in sales.items():
            symbol = sale.symbol
            key = (sale.order_id, symbol)
            transaction_qty[key] = transaction_qty.get(key, Decimal(0)) + (_positive_decimal(sale.quantity) or Decimal(0))
            fill = _transaction_fill(sale)
            if fill is not None:
                transaction_value[key] = transaction_value.get(key, Decimal(0)) + fill[0] * fill[1]
            verified = set()
            if tx_id in suspect:
                detail = cached(tx_id)
                lots = getattr(sale, 'lots', None) or ()
                # The meaning of lot.price can differ from the execution price.
                # A match can instead be proved by BOTH orders' actual
                # executions, the original buy detail, and the broker's lot link.
                if (detail is sale and None not in movements and symbol not in movements
                        and not getattr(sale, 'cost_basis_reconciliation_date', None)
                        and _order_confirms_execution(orders_by_id.get(sale.order_id), sale)):
                    for lot in lots:
                        buy_id = getattr(lot, 'transaction_id', None)
                        buy = buys.get(buy_id)
                        source = cached(buy_id)
                        listed_buy = prior_by_id.get(buy_id)
                        original_confirmed = buy is not None and (
                            (buy_id in valid_ids and _on_et_day(buy.executed_at, day) is True)
                            or (listed_buy is not None and buy_id not in prior_reversals
                                and buy_id not in reversed_ids and None not in prior_movements
                                and symbol not in prior_movements and _gross_signature(listed_buy) == _gross_signature(buy))
                        )
                        if (original_confirmed and source is not None
                                and not getattr(buy, 'cost_basis_reconciliation_date', None)
                                and getattr(lot, 'executed_at', None) == buy.executed_at
                                and _order_confirms_execution(orders_by_id.get(buy.order_id), buy)):
                            verified.add(str(lot.id))
                # A disagreement in the original execution itself cannot be resolved
                # by picking the price from the list or ignoring the detail.
                if any(lot.transaction_id in valid_ids and cached(lot.transaction_id) is not None
                       and _gross_signature(by_id[lot.transaction_id], lots=False)
                       != _gross_signature(cached(lot.transaction_id), lots=False) for lot in lots):
                    by_symbol[symbol] = None
                    statuses[symbol] = 'conflict'
                    initial_unknown.add(symbol)
                    continue
            gross = _realized_sell_gross(sale, buys, consumed, frozenset(verified))
            if gross is None:
                lots = getattr(sale, 'lots', None) or ()
                if lots:
                    initial_unknown.add(symbol)
                if lots and all(lot.transaction_id in buys for lot in lots):
                    statuses[symbol] = 'conflict'
                else:
                    statuses.setdefault(symbol, 'pending')
            current = by_symbol.get(symbol, Decimal(0))
            by_symbol[symbol] = current + gross if current is not None and gross is not None else None
        if prior_rows is not None and opened is not None and no_lots - initial_unknown:
            recovered = {}
            remaining = deadline - time.monotonic()
            if remaining > 0:
                ensure_idle()
                try:
                    positions = await asyncio.wait_for(account.get_positions(session),
                                                       min(remaining, REALIZED_GROSS_DETAIL_TIMEOUT))
                except Exception as exc:
                    log.debug('TT gross ending inventory unavailable: %s', type(exc).__name__)
                else:
                    ensure_idle()
                    today_rows = [tx for tx in trade_pages.rows if _on_et_day(getattr(tx, 'executed_at', None), day) is not False]
                    recovered = _profit_from_opening_history(prior_rows + today_rows, no_lots - initial_unknown,
                                                             start, opened, positions, account_number)
            for symbol, amount in recovered.items():
                by_symbol[symbol] = amount
                statuses.pop(symbol, None)
        cancelled_qty: dict[tuple[int, str], Decimal] = {}
        cancelled_value: dict[tuple[int, str], Decimal] = {}
        for tx_id in reversed_ids - conflicts:
            original = by_id.get(tx_id)
            if (original is None or not _equity_trade(original)
                    or _on_et_day(getattr(original, 'executed_at', None), day) is not True
                    or _enum_text(getattr(original, 'action', None)).lower() not in {'sell', 'sell to close'}):
                continue
            fill = _transaction_fill(original)
            if fill is not None:
                key = (original.order_id, original.symbol)
                cancelled_qty[key] = cancelled_qty.get(key, Decimal(0)) + fill[0]
                cancelled_value[key] = cancelled_value.get(key, Decimal(0)) + fill[0] * fill[1]
        for key, readings in order_fills.items():
            effective = transaction_qty.get(key, Decimal(0))
            cancelled = cancelled_qty.get(key, Decimal(0))
            expected = {(effective, transaction_value.get(key, Decimal(0)))}
            if cancelled:
                reversed_value = cancelled_value[key]
                expected.add((effective + cancelled, transaction_value.get(key, Decimal(0)) + reversed_value))
                if effective <= cancelled:
                    expected.add((cancelled, reversed_value))
            for filled, value in readings:
                # An order snapshot may still show the explicitly reversed fills
                # (alone or together with their replacement) until it updates.
                if not any(filled == qty and (value is None or abs(value - proceeds) <= Decimal("0.005"))
                           for qty, proceeds in expected):
                    by_symbol[key[1]] = None
                    statuses[key[1]] = 'conflict'
                elif cancelled or (key in watched and effective == 0 and filled == 0):
                    by_symbol.setdefault(key[1], Decimal(0))
        # Events arriving during a detail fetch invalidate only that order's symbol.
        for key, fact in self._gross_watched_orders.items():
            if watched.get(key) != fact:
                by_symbol[key[1]] = None
                statuses.setdefault(key[1], 'conflict' if fact[1] or fact[3] else 'pending')
            elif key in terminal_orders:
                self._gross_watched_orders[key] = (terminal_orders[key], *fact[1:4], False)
        scope_complete = scope_complete and not self._gross_watch_full and not self._gross_observed_full
        ensure_idle()
        for symbol in changed_sales:
            if by_symbol.get(symbol) is None and (symbol in by_symbol or not scope_complete):
                by_symbol[symbol] = None
                statuses[symbol] = 'conflict'
        for symbol in self._gross_confirmed_sales.keys() | by_symbol.keys():
            if (symbol in by_symbol and by_symbol[symbol] is not None) or (scope_complete and symbol not in by_symbol):
                if symbol in sale_facts:
                    self._gross_confirmed_sales[symbol] = sale_facts[symbol]
                    self._gross_observed_sales[symbol] = set(sale_facts[symbol])
                else:
                    self._gross_confirmed_sales.pop(symbol, None)
                    self._gross_observed_sales.pop(symbol, None)
        return {
            'by_symbol': {symbol: str(gross) if gross is not None else None for symbol, gross in by_symbol.items()},
            'scope_complete': scope_complete,
            'complete': scope_complete and all(gross is not None for gross in by_symbol.values()),
            **({'by_symbol_status': statuses} if statuses else {}),
        }

    async def _personal_prior_for_symbol(self, account, reads, symbol, inception, midnight, ensure_idle, deadline):
        """Read only this equity's pre-today records, resuming bounded pagination across queries."""
        now = time.monotonic()
        state = self._gross_personal_prior.get(symbol)
        if state is None or now - state[2] >= REALIZED_GROSS_CACHE_SECONDS:
            state = (_GrossPages(), _GrossPages(), now)
            self._gross_personal_prior[symbol] = state
        trades, orders, stamp = state
        if trades.complete and orders.complete:
            return trades.rows, orders.rows
        self._gross_personal_prior.move_to_end(symbol)
        while (len(self._gross_personal_prior) > 128 or
               sum(len(t.rows) + len(o.rows) for t, o, _ in self._gross_personal_prior.values()) > REALIZED_GROSS_MAX_ROWS):
            key, _ = self._gross_personal_prior.popitem(last=False)
            if key == symbol:
                return None
        async def prior_trades(offset):
            return await account.get_history(reads, sort="Asc", start_at=inception, end_at=midnight, symbol=symbol,
                                             page_offset=offset, per_page=REALIZED_GROSS_PAGE_SIZE)

        async def prior_orders(offset):
            return await account.get_order_history(reads, sort="Asc", start_at=inception, end_at=midnight,
                                                   underlying_symbol=symbol, page_offset=offset,
                                                   per_page=REALIZED_GROSS_ORDER_PAGE_SIZE)

        try:
            for pages, loader, size in ((trades, prior_trades, REALIZED_GROSS_PAGE_SIZE),
                                        (orders, prior_orders, REALIZED_GROSS_ORDER_PAGE_SIZE)):
                if not await pages.read(loader, ensure_idle, deadline, page_size=size):
                    # Keep active scans through multiple bounded reads. Recheck completed data after a fixed TTL.
                    self._gross_personal_prior[symbol] = (trades, orders, now)
                    return None
                if pages.offset > 1 and not await pages.verify_head(loader, ensure_idle, deadline, page_size=size):
                    return None
        except FinanceCollectionSkipped:
            raise
        except Exception as exc:
            log.debug("TT personal cost history unavailable: %s", type(exc).__name__)
            return None
        self._gross_personal_prior[symbol] = (trades, orders, now)
        return trades.rows, orders.rows

    async def _personal_gross(self, account, reads, trader_id, legacy_exclusive, has_opening,
                              inception, midnight, end, ensure_idle, deadline, scans):
        """Join broker executions to order owners before computing a trader's inventory."""
        unavailable = {"by_symbol": {}, "complete": False, "scope_complete": False, "status": "pending"}
        account_number = account.account_number
        day = midnight.astimezone(ZoneInfo("America/New_York")).date()
        try:
            for pages, loader, size in scans:
                if not await pages.read(loader, ensure_idle, deadline, page_size=size):
                    return unavailable
            for pages, loader, size in scans:
                if pages.offset > 1 and not await pages.verify_head(loader, ensure_idle, deadline, page_size=size):
                    return unavailable
        except FinanceCollectionSkipped:
            raise
        except Exception as exc:
            log.debug("TT personal execution history unavailable: %s", type(exc).__name__)
            return unavailable
        ensure_idle()
        self._gross_scan = None
        trade_pages, order_pages, live_pages = (entry[0] for entry in scans)
        orders = {}
        for order in order_pages.rows + live_pages.rows:
            if getattr(order, "account_number", None) != account_number:
                return unavailable
            previous = orders.get(order.id)
            if previous is not None and getattr(previous, "external_identifier", None) != getattr(order, "external_identifier", None):
                return unavailable
            orders[order.id] = order
        # Recover opening inventory per sold stock. Accounts with only buys need no historical scan.
        prior_incomplete = set()
        day_trades = list(trade_pages.rows)
        all_trades = day_trades.copy()
        if has_opening and inception < midnight:
            required_symbols = set()
            for tx in day_trades:
                if (not _equity_trade(tx) or _enum_text(getattr(tx, "action", "")).lower() not in {"sell", "sell to close"}
                        or not getattr(tx, "symbol", None) or getattr(tx, "reverses_id", None)):
                    continue
                order = orders.get(getattr(tx, "order_id", None))
                owner = _order_trader(order, account_number, getattr(tx, "executed_at", None))
                if order is None or owner == trader_id or (legacy_exclusive and owner is None):
                    required_symbols.add(tx.symbol)
            for symbol in sorted(required_symbols, key=lambda name: self._gross_personal_prior.get(name, (None, None, 0))[2]):
                prior = await self._personal_prior_for_symbol(account, reads, symbol, inception, midnight, ensure_idle, deadline)
                if prior is None:
                    prior_incomplete.add(symbol)
                    continue
                prior_trades, prior_orders = prior
                for tx in prior_trades:
                    stamp = getattr(tx, "executed_at", None)
                    if not isinstance(stamp, datetime.datetime) or stamp.utcoffset() is None:
                        prior_incomplete.add(symbol)
                    elif inception <= stamp < midnight:
                        all_trades.append(tx)
                for order in prior_orders:
                    if getattr(order, "account_number", None) != account_number:
                        return unavailable
                    previous = orders.setdefault(order.id, order)
                    if getattr(previous, "external_identifier", None) != getattr(order, "external_identifier", None):
                        return unavailable
        transactions = {}
        conflicts = set()
        reversed_ids = set()
        adjustments = {}
        for tx in all_trades:
            if getattr(tx, "account_number", None) != account_number:
                return unavailable
            target = getattr(tx, "reverses_id", None)
            if type(target) is int and target > 0 and target != getattr(tx, "id", None):
                reversed_ids.add(target)
            if not _equity_trade(tx):
                kind = _enum_text(getattr(tx, "transaction_sub_type", None)).lower()
                if any(word in kind for word in ("split", "merger", "symbol change", "corporate action", "spinoff", "spin-off")):
                    name = getattr(tx, "symbol", None) or getattr(tx, "underlying_symbol", None)
                    adjustments.setdefault(name, []).append(getattr(tx, "executed_at", None))
                continue
            key = getattr(tx, "id", None)
            if type(key) is not int or key <= 0:
                return unavailable
            previous = transactions.setdefault(key, tx)
            if _gross_signature(previous) != _gross_signature(tx):
                conflicts.add(key)
        # A vanished sale is not a bust. Recover explicit redating from the individual transaction.
        missing_observed = set().union(*self._gross_observed_sales.values()) - transactions.keys() - reversed_ids
        missing = sorted(missing_observed, key=lambda key: self._gross_attempts.get(("missing", key), float("-inf")))
        for key in missing[:REALIZED_GROSS_MAX_COST_LOOKUPS]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ensure_idle()
            self._gross_attempts[("missing", key)] = time.monotonic()
            self._gross_attempts.move_to_end(("missing", key))
            while len(self._gross_attempts) > REALIZED_GROSS_CACHE_SIZE:
                self._gross_attempts.popitem(last=False)
            try:
                moved = await asyncio.wait_for(account.get_transaction(reads, key), min(REALIZED_GROSS_DETAIL_TIMEOUT, remaining))
            except Exception:
                continue
            if (getattr(moved, "id", None) == key and getattr(moved, "account_number", None) == account_number
                    and _equity_trade(moved) and _on_et_day(getattr(moved, "executed_at", None), day) is False):
                transactions[key] = moved
        watched = self._gross_watched_orders.copy()
        # Earlier GTC sales may surface in the ledger before their order is listed.
        required = {tx.order_id for tx in transactions.values() if type(getattr(tx, "order_id", None)) is int}
        required.update(key[0] for key in watched)
        missing = required - orders.keys()
        now = time.monotonic()
        pending = []
        for order_id in missing:
            key = ("order", order_id)
            self._gross_used[key] = now
            cached = self._gross_details.get(key)
            if cached and cached[0] > now:
                if cached[1] is not None:
                    orders[order_id] = cached[1]
            else:
                pending.append(key)
        pending.sort(key=lambda key: self._gross_attempts.get(key, float("-inf")))
        for key in pending[:REALIZED_GROSS_MAX_COST_LOOKUPS]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ensure_idle()
            order_id = key[1]
            self._gross_attempts[key] = time.monotonic()
            self._gross_attempts.move_to_end(key)
            candidate = None
            try:
                order = await asyncio.wait_for(account.get_order(reads.session, order_id),
                                               min(remaining, REALIZED_GROSS_DETAIL_TIMEOUT))
                if order.id == order_id and order.account_number == account_number:
                    candidate = orders[order_id] = order
            except Exception as exc:
                log.debug("TT personal order detail unavailable: %s", type(exc).__name__)
            ensure_idle()
            ttl = REALIZED_GROSS_CACHE_SECONDS if candidate is not None else 15
            self._gross_details[key] = (time.monotonic() + ttl, candidate, None)
            self._gross_details.move_to_end(key)
            while len(self._gross_details) > REALIZED_GROSS_CACHE_SIZE:
                expired, _ = self._gross_details.popitem(last=False)
                self._gross_used.pop(expired, None)
            while len(self._gross_attempts) > REALIZED_GROSS_CACHE_SIZE:
                self._gross_attempts.popitem(last=False)
        self._gross_used = {key: used for key, used in self._gross_used.items() if key in self._gross_details}

        earliest_fills = {}
        for tx in transactions.values():
            stamp = getattr(tx, "executed_at", None)
            key = getattr(tx, "order_id", None)
            if isinstance(stamp, datetime.datetime) and stamp.utcoffset() is not None:
                earliest_fills[key] = min(stamp, earliest_fills.get(key, stamp))
        own_orders = set()
        foreign_orders = set()
        for key, order in orders.items():
            reference = getattr(order, "external_identifier", None)
            owner = _order_trader(order, account_number, earliest_fills.get(key))
            if owner == trader_id or (legacy_exclusive and owner is None and not reference):
                own_orders.add(key)
            elif owner is not None:
                foreign_orders.add(key)

        by_symbol = {}
        visible = set()
        ambiguous = set()
        unowned_activity = {}
        own_trades = {}
        sale_totals = {}
        cancelled_totals = {}
        resolved_ids = set(reversed_ids)
        for key, tx in transactions.items():
            if getattr(tx, "reverses_id", None):
                continue
            order_id = getattr(tx, "order_id", None)
            if order_id in foreign_orders:
                continue
            symbol = getattr(tx, "symbol", None)
            stamp = getattr(tx, "executed_at", None)
            action = _enum_text(getattr(tx, "action", None)).lower()
            if not symbol or not isinstance(stamp, datetime.datetime) or stamp.utcoffset() is None:
                return unavailable
            if (key not in conflicts and order_id in own_orders and action in {"sell", "sell to close"}
                    and key in self._gross_observed_sales.get(symbol, ()) and _on_et_day(stamp, day) is False):
                resolved_ids.add(key)
            if key in reversed_ids:
                if key not in conflicts and order_id in own_orders and midnight <= stamp < end:
                    fill = _transaction_fill(tx)
                    if fill is not None and action in {"sell", "sell to close"}:
                        grouped = (order_id, symbol)
                        qty, value = cancelled_totals.get(grouped, (0, 0))
                        cancelled_totals[grouped] = qty + fill[0], value + fill[0] * fill[1]
                continue
            if stamp < inception or stamp >= end:
                continue
            if order_id not in own_orders:
                unowned_activity[symbol] = min(unowned_activity.get(symbol, stamp), stamp)
                if stamp >= midnight and action not in {"buy", "buy to open"}:
                    ambiguous.add(symbol)
                continue
            if stamp >= midnight:
                visible.add(symbol)
            fill = _transaction_fill(tx)
            if (fill is None or key in conflicts or action not in {"buy", "buy to open", "sell", "sell to close"}
                    or getattr(tx, "cost_basis_reconciliation_date", None)):
                ambiguous.add(symbol)
                continue
            own_trades.setdefault(symbol, []).append(tx)
            if stamp >= midnight and action.startswith("sell"):
                grouped = (order_id, symbol)
                qty, value = sale_totals.get(grouped, (Decimal(0), Decimal(0)))
                sale_totals[grouped] = (qty + fill[0], value + fill[0] * fill[1])

        scope_complete = not self._gross_watch_full
        invalid_orders = set()
        for key, order in orders.items():
            if key in foreign_orders:
                continue
            for leg in order.legs:
                if (_enum_text(leg.instrument_type).lower() != "equity"
                        or _enum_text(leg.action).lower() not in {"sell", "sell to close"}):
                    continue
                qty, value = _stock_fill_totals(leg, day)
                filled_today = (_enum_text(getattr(order, "status", None)).lower() == "filled"
                                and _on_et_day(getattr(order, "updated_at", None), day) is True)
                if not qty and not (filled_today and not getattr(leg, "fills", None)):
                    continue
                if key in own_orders:
                    visible.add(leg.symbol)
                else:
                    ambiguous.add(leg.symbol)
                    continue
                recorded_qty, recorded_value = sale_totals.get((key, leg.symbol), (0, 0))
                cancelled, cancelled_value = cancelled_totals.get((key, leg.symbol), (0, 0))
                expected = [(recorded_qty, recorded_value)]
                if cancelled:
                    expected.append((recorded_qty + cancelled, recorded_value + cancelled_value))
                    if recorded_qty <= cancelled:
                        expected.append((cancelled, cancelled_value))
                if not any(qty == q and (value is None or abs(value - v) <= Decimal(".005")) for q, v in expected):
                    invalid_orders.add(leg.symbol)
        ensure_idle()
        for key, fact in self._gross_watched_orders.items():
            if key[0] in foreign_orders:
                continue
            qty = sale_totals.get(key, (0, 0))[0]
            cancelled = cancelled_totals.get(key, (0, 0))[0]
            valid_qty = {qty, qty + cancelled}
            if qty <= cancelled:
                valid_qty.add(cancelled)
            if watched.get(key) != fact or (fact[1] and fact[1] not in valid_qty) or (fact[3] and not qty and not cancelled):
                ambiguous.add(key[1])
        for symbol in visible:
            history = own_trades.get(symbol, [])
            sells = [tx for tx in history if tx.executed_at >= midnight
                     and _enum_text(tx.action).lower().startswith("sell")]
            observed = self._gross_observed_sales.setdefault(symbol, set())
            observed.difference_update(resolved_ids)
            current_sales = {tx.id for tx in sells}
            if observed - current_sales:
                invalid_orders.add(symbol)
            observed.update(current_sales)
            amount = Decimal(0)
            if sells:
                amount = None
                last_sale = max(tx.executed_at for tx in sells)
                history_adjusted = False
                for stamp in adjustments.get(symbol, []) + adjustments.get(None, []):
                    if not isinstance(stamp, datetime.datetime) or stamp.utcoffset() is None:
                        history_adjusted = True
                    elif stamp <= last_sale and any(tx.executed_at <= stamp for tx in history):
                        before = [tx for tx in history if tx.executed_at <= stamp]
                        balance = sum((tx.quantity if _enum_text(tx.action).lower().startswith("buy")
                                       else -tx.quantity for tx in before), Decimal(0))
                        history_adjusted |= balance != 0 or any(tx.executed_at == stamp for tx in before)
                if history_adjusted:
                    invalid_orders.add(symbol)
                    continue
                if (has_opening and symbol not in prior_incomplete
                        and (symbol not in unowned_activity or unowned_activity[symbol] > last_sale)):
                    fills = []
                    for tx in history:
                        if tx.executed_at <= last_sale:
                            qty, price = _transaction_fill(tx)
                            side = "buy" if _enum_text(tx.action).lower().startswith("buy") else "sell"
                            fills.append(GrossFill(symbol, 0, tx.executed_at, side, qty, price, str(tx.id), True, False))
                    personal_quantity = sum((f.quantity if f.side == "buy" else -f.quantity for f in fills), Decimal(0))
                    amount = symbol_gross(fills, personal_quantity, midnight, {})
                if amount is None:
                    # Only a link between this trader's own effective executions can settle an ambiguous allocation.
                    buys = {tx.id: tx for tx in history if _enum_text(tx.action).lower().startswith("buy")}
                    consumed = {}
                    amount = Decimal(0)
                    for sale in sorted(history, key=lambda tx: (tx.executed_at, tx.id)):
                        if _enum_text(sale.action).lower().startswith("sell"):
                            verified = set()
                            if symbol not in prior_incomplete and _order_confirms_execution(orders.get(sale.order_id), sale):
                                for lot in getattr(sale, "lots", None) or ():
                                    buy = buys.get(lot.transaction_id)
                                    if (buy is not None and getattr(lot, "executed_at", None) == buy.executed_at
                                            and _order_confirms_execution(orders.get(buy.order_id), buy)):
                                        verified.add(str(lot.id))
                            profit = _realized_sell_gross(sale, buys, consumed, frozenset(verified))
                            if profit is None:
                                amount = None
                                break
                            if sale.executed_at >= midnight:
                                amount += profit
            by_symbol[symbol] = str(amount) if amount is not None else None
        for symbol, observed in self._gross_observed_sales.items():
            if symbol not in visible:
                observed.difference_update(resolved_ids)
                if observed:
                    visible.add(symbol)
                    invalid_orders.add(symbol)
        for symbol in ambiguous | invalid_orders:
            if symbol in visible:
                by_symbol[symbol] = None
            else:
                scope_complete = False
        statuses = {symbol: "conflict" for symbol, amount in by_symbol.items() if amount is None}
        return {"by_symbol": by_symbol, "scope_complete": scope_complete,
                "complete": scope_complete and not statuses, "by_symbol_status": statuses}

    async def get_orders(self, mode: str = "live") -> list[dict]:
        """查询订单列表"""
        s, a = await self._get_fresh()
        mode = (mode or "live").lower()
        if mode == "all":
            raw = await a.get_order_history(s)
        else:
            raw = await a.get_live_orders(s)
        if s is self._session and a is self._account and self._connected:
            day = datetime.datetime.now(ZoneInfo("America/New_York")).date()
            for order in raw:
                if getattr(order, 'account_number', None) == getattr(a, 'account_number', None):
                    self._watch_gross_order(order, day)
        return [self.serialize_order(o) for o in raw]

    async def subscribe_quotes(self, symbols: list[str]) -> None:
        """订阅 TT 行情（DXLink）"""
        if not _SDK_AVAILABLE or not _DX_AVAILABLE or not DXQuote:
            raise RuntimeError("Tastytrade DX quote stream is unavailable")

        valid = {str(s).strip().upper() for s in (symbols or []) if str(s).strip()}
        if not valid:
            return

        async with self._quote_lock:
            _, _ = await self._get_fresh()
            wanted_symbols = set(self._subscribed_symbols) | valid

            if self._quote_stream_needs_rebuild_locked():
                await self._rebuild_quote_stream_locked(wanted_symbols)
                log.info(f"TT quote stream rebuilt; subscribed: {sorted(wanted_symbols)}")
                return

            await self._ensure_quote_streamer_locked(start_consumer=False)

            new_syms = sorted(valid - self._subscribed_symbols)
            if not new_syms:
                await self._ensure_quote_streamer_locked(start_consumer=True)
                return

            await self._streamer_subscribe(new_syms)
            self._subscribed_symbols.update(new_syms)
            await self._ensure_quote_streamer_locked(start_consumer=True)
            log.info(f"TT quote subscribed: {new_syms}")



    async def unsubscribe_quotes(self, symbols: list[str]) -> None:
        valid = {str(s).strip().upper() for s in (symbols or []) if str(s).strip()}
        if not valid:
            return

        async with self._quote_lock:
            remove_syms = sorted(valid & self._subscribed_symbols)
            if not remove_syms:
                return

            if self._quote_streamer and hasattr(self._quote_streamer, "unsubscribe"):
                await self._streamer_unsubscribe(remove_syms)



            self._subscribed_symbols.difference_update(remove_syms)
            log.info(f"TT quote unsubscribed: {remove_syms}")

    async def refresh_quote(
        self,
        symbol: str,
        price_source: str,
        timeout: float = 5.0,
    ) -> dict:
        """Wait for a post-request quote event without rebuilding DXLink."""
        normalized = str(symbol or "").strip().upper()
        source = str(price_source or "").strip().lower()
        if not normalized or source not in {"bid", "ask"}:
            raise ValueError("Invalid quote refresh parameters")
        if normalized not in self._subscribed_symbols:
            await self.subscribe_quotes([normalized])
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        async with self._quote_lock:
            self._quote_refresh_waiters.setdefault(normalized, []).append((source, future))
            try:
                await self._ensure_quote_streamer_locked(start_consumer=True)
            except Exception:
                waiters = self._quote_refresh_waiters.get(normalized, [])
                self._quote_refresh_waiters[normalized] = [
                    item for item in waiters if item[1] is not future
                ]
                if not self._quote_refresh_waiters[normalized]:
                    self._quote_refresh_waiters.pop(normalized, None)
                raise
        try:
            return dict(await asyncio.wait_for(asyncio.shield(future), timeout=max(0.1, float(timeout))))
        finally:
            waiters = self._quote_refresh_waiters.get(normalized, [])
            self._quote_refresh_waiters[normalized] = [
                item for item in waiters if item[1] is not future
            ]
            if not self._quote_refresh_waiters[normalized]:
                self._quote_refresh_waiters.pop(normalized, None)

    async def _ensure_quote_streamer_locked(self, start_consumer: bool = True) -> None:
        if self._quote_owner_task is None or self._quote_owner_task.done():
            self._quote_stop_event = asyncio.Event()
            self._quote_ready_event = asyncio.Event()
            self._quote_stream_error = None
            self._quote_owner_task = asyncio.create_task(
                self._quote_stream_owner(),
                name="tt-quote-stream-owner",
            )
            try:
                await asyncio.wait_for(self._quote_ready_event.wait(), timeout=15)
            except Exception:
                owner = self._quote_owner_task
                if owner and not owner.done():
                    owner.cancel()
                raise
            owner = self._quote_owner_task
            if owner and owner.done() and not owner.cancelled():
                owner.result()

        if self._quote_streamer is None:
            raise RuntimeError("Tastytrade quote stream failed to start")

    async def _quote_stream_owner(self) -> None:
        """Own the TT quote context from enter through exit in one task."""
        streamer = None
        cm = None
        try:
            streamer = await self._create_quote_streamer()
            cm = streamer if hasattr(streamer, "__aenter__") else None
            if cm is None:
                self._quote_streamer = streamer
                self._quote_streamer_cm = None
                self._quote_stream_started_at = time.monotonic()
                self._quote_ready_event.set()
                self._quote_task = asyncio.create_task(
                    self._quote_consume_loop(),
                    name="tt-quote-consumer",
                )
                await self._quote_stop_event.wait()
                close_fn = getattr(streamer, "close", None)
                if close_fn:
                    await self._maybe_await(close_fn())
                return

            async with cm as entered:
                self._quote_streamer_cm = cm
                self._quote_streamer = entered if entered is not None else cm
                self._quote_stream_started_at = time.monotonic()
                self._quote_ready_event.set()
                self._quote_task = asyncio.create_task(
                    self._quote_consume_loop(),
                    name="tt-quote-consumer",
                )
                await self._quote_stop_event.wait()
        except Exception as exc:
            self._quote_stream_error = exc
            raise
        finally:
            task = self._quote_task
            self._quote_task = None
            if task and task is not asyncio.current_task() and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._quote_streamer = None
            self._quote_streamer_cm = None
            self._quote_stream_started_at = 0.0
            if not self._quote_ready_event.is_set():
                self._quote_ready_event.set()

    def _quote_stream_needs_rebuild_locked(self) -> bool:
        if self._quote_streamer is None:
            return False
        if self._quote_task is not None and self._quote_task.done():
            return True
        age = time.monotonic() - self._quote_stream_started_at if self._quote_stream_started_at else 0
        return age > QUOTE_STREAM_MAX_AGE_SECONDS

    async def _create_quote_streamer(self):
        if hasattr(DXLinkStreamer, "create"):
            streamer = await self._maybe_await(DXLinkStreamer.create(self._session))
        else:
            streamer = await self._maybe_await(DXLinkStreamer(self._session))

        return streamer

    async def _stop_quote_stream(self) -> None:
        async with self._quote_lock:
            self._subscribed_symbols.clear()
            await self._stop_quote_stream_locked()

    async def _stop_quote_stream_locked(self) -> None:
        for waiters in self._quote_refresh_waiters.values():
            for _source, future in waiters:
                if not future.done():
                    future.set_exception(RuntimeError("TT quote stream stopped"))
        self._quote_refresh_waiters.clear()
        owner = self._quote_owner_task
        if owner and not owner.done():
            self._quote_stop_event.set()
            if owner is not asyncio.current_task():
                try:
                    await owner
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    log.warning(f"TT quote streamer close failed: {e}")

        self._quote_owner_task = None
        self._quote_task = None
        self._quote_streamer = None
        self._quote_streamer_cm = None
        self._quote_stream_started_at = 0.0
        self._quote_stream_error = None

    async def _rebuild_quote_stream_locked(self, symbols: set[str] | list[str] | tuple[str, ...]) -> None:
        wanted = sorted({str(sym).strip().upper() for sym in symbols if str(sym).strip()})
        await self._stop_quote_stream_locked()
        self._subscribed_symbols = set()
        await self._ensure_quote_streamer_locked(start_consumer=True)
        if wanted:
            await self._streamer_subscribe(wanted)
            self._subscribed_symbols.update(wanted)

    async def _restart_quote_stream_after_consume_error(self, reason: str) -> None:
        async with self._quote_lock:
            wanted = set(self._subscribed_symbols)
            if not self._connected or not wanted:
                await self._stop_quote_stream_locked()
                return
            try:
                await self._rebuild_quote_stream_locked(wanted)
                log.info("TT quote stream restarted after %s; subscribed: %s", reason, sorted(wanted))
            except Exception as exc:
                log.warning("TT quote stream restart failed after %s: %s", reason, exc)

    async def _quote_consume_loop(self) -> None:
        while self._connected and self._quote_streamer is not None:
            try:
                if hasattr(self._quote_streamer, "get_event"):
                    waitable = self._streamer_get_event()
                    if self._subscribed_symbols:
                        event = await asyncio.wait_for(waitable, timeout=QUOTE_STREAM_IDLE_SECONDS)
                    else:
                        event = await waitable
                    quote = self._normalize_quote_event(event)
                    self._publish_quote(quote)
                    continue

                if hasattr(self._quote_streamer, "listen"):
                    stream = await self._streamer_listen()
                    async for event in stream:
                        if not self._connected:
                            return
                        quote = self._normalize_quote_event(event)
                        self._publish_quote(quote)
                    continue

                log.error("TT quote streamer has no supported consume API")
                return
            except asyncio.CancelledError:
                break
            except asyncio.TimeoutError:
                log.warning("TT quote stream idle for %ss; restarting", QUOTE_STREAM_IDLE_SECONDS)
                asyncio.create_task(
                    self._restart_quote_stream_after_consume_error("idle timeout"),
                    name="tt-quote-stream-restart",
                )
                return
            except Exception as e:
                log.warning(f"TT quote consume loop error: {e}")
                asyncio.create_task(
                    self._restart_quote_stream_after_consume_error(type(e).__name__),
                    name="tt-quote-stream-restart",
                )
                return

    def _publish_quote(self, quote: dict | None) -> None:
        if not quote:
            return
        symbol = str(quote.get("symbol") or "").strip().upper()
        if not symbol:
            return
        for source, future in list(self._quote_refresh_waiters.get(symbol, [])):
            if not future.done() and float(quote.get(source, 0) or 0) > 0:
                future.set_result(dict(quote))
        if self._quote_callback:
            self._quote_callback(quote)

    async def _streamer_subscribe(self, symbols: list[str]) -> None:
        fn = getattr(self._quote_streamer, "subscribe", None)
        if not fn:
            raise RuntimeError("TT quote streamer missing subscribe()")

        last_err: Exception | None = None
        for args in ((DXQuote, symbols), (symbols,)):
            try:
                await self._maybe_await(fn(*args))
                return
            except TypeError as e:
                last_err = e
        raise last_err or RuntimeError("TT quote subscribe failed")

    async def _streamer_unsubscribe(self, symbols: list[str]) -> None:
        fn = getattr(self._quote_streamer, "unsubscribe", None)
        if not fn:
            return

        last_err: Exception | None = None
        for args in ((DXQuote, symbols), (symbols,)):
            try:
                await self._maybe_await(fn(*args))
                return
            except TypeError as e:
                last_err = e
        if last_err:
            raise last_err

    async def _streamer_get_event(self):
        fn = self._quote_streamer.get_event
        last_err: Exception | None = None
        for args in ((DXQuote,), tuple()):
            try:
                return await self._maybe_await(fn(*args))
            except TypeError as e:
                last_err = e
        raise last_err or RuntimeError("TT quote get_event failed")

    async def _streamer_listen(self):
        fn = self._quote_streamer.listen
        last_err: Exception | None = None
        for args in ((DXQuote,), tuple()):
            try:
                stream = fn(*args)
                return await self._maybe_await(stream)
            except TypeError as e:
                last_err = e
        raise last_err or RuntimeError("TT quote listen failed")



    @staticmethod
    async def _maybe_await(value):
        if asyncio.iscoroutine(value):
            return await value
        return value

    @staticmethod
    def _normalize_quote_event(event: Any) -> dict | None:

        try:
            symbol = str(getattr(event, "event_symbol", "") or getattr(event, "symbol", "")).strip().upper()
            if not symbol:
                return None

            bid = float(getattr(event, "bid_price", None) or getattr(event, "bid", 0) or 0)
            ask = float(getattr(event, "ask_price", None) or getattr(event, "ask", 0) or 0)
            last = float(getattr(event, "last_price", None) or getattr(event, "price", 0) or 0)
            if last <= 0 and bid > 0 and ask > 0:
                last = round((bid + ask) / 2, 4)

            volume = int(
                float(
                    getattr(event, "day_volume", None)
                    or getattr(event, "volume", None)
                    or 0
                )
            )

            if bid <= 0 and ask <= 0 and last <= 0:
                return None

            return {
                "symbol": symbol,
                "bid": bid,
                "ask": ask,
                "last": last,
                "volume": volume,
                "ts": datetime.datetime.now().strftime("%H:%M:%S"),
            }
        except Exception:
            return None

    # ── 内部辅助 ───────────────────────────────────────────────


    async def _get_fresh(self) -> tuple[Any, Any]:
        """
        确保返回有效的 session/account（带自动重建能力）
        
        与 origin_demo server.py 第143-153行 get_fresh() 逻辑一致:
          - 有缓存且有效 → 直接返回
          - 无缓存或失效 → 用凭证重新创建
        """
        if self._session and self._account and await self.is_connected():
            return self._session, self._account

        # fallback: 重新连接
        ok = await self.reconnect()
        if not ok:
            raise RuntimeError("Failed to refresh Tastytrade session")
        return self._session, self._account

    async def _get_equity(self, session: Any, symbol: str) -> Any:
        sym = (symbol or "").strip().upper()
        if not sym:
            raise ValueError("symbol is required")
        cached = self._equity_cache.get(sym)
        if cached is not None:
            return cached
        equity = await Equity.get(session, sym)
        self._equity_cache[sym] = equity
        return equity

    @staticmethod
    def serialize_order(order_obj: Any) -> dict:
        """
        序列化 Order 对象为字典
        
        与 origin_demo server.py 第485-517行 _serialize_order() 逻辑一致。
        用于订单详情展示和 P&L 计算。
        """
        try:
            leg = order_obj.legs[0] if order_obj.legs else None
            
            legs_data = []
            for l in (order_obj.legs or []):
                fills_data = []
                for f in (getattr(l, "fills", []) or []):
                    fills_data.append({
                        "fill_price": str(getattr(f, "fill_price", 0) or 0),
                        "quantity":   str(getattr(f, "quantity", 0) or 0),
                        "filled_at":  str(getattr(f, "filled_at", "") or ""),
                    })
                legs_data.append({
                    "symbol":   str(l.symbol),
                    "action":   str(l.action),
                    "quantity": str(l.quantity),
                    "fills":    fills_data,
                })

            return {
                "id":         str(order_obj.id),
                "symbol":     leg.symbol if leg else "\u2014",
                "action":     str(leg.action) if leg else "\u2014",
                "qty":        str(leg.quantity) if leg else "\u2014",
                "price":      _format_limit_price(order_obj.price) if order_obj.price else "MKT",
                "type":       str(order_obj.order_type).split(".")[-1] if order_obj.order_type else "\u2014",
                "tif":        str(order_obj.time_in_force).split(".")[-1] if hasattr(order_obj, "time_in_force") else "\u2014",
                "status":     str(order_obj.status).split(".")[-1] if order_obj.status else "\u2014",
                "status_message": str(getattr(order_obj, "reject_reason", "") or ""),
                "can_cancel": bool(getattr(order_obj, "cancellable", False)),
                "updated_at": str(getattr(order_obj, "updated_at", "") or ""),
                "legs":       legs_data,
            }
        except Exception as e:
            log.warning(f"serialize_order error: {e}")
            return {}

