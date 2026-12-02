"""Read fee-free long US stock lot evidence from an IBKR Activity Flex XML report."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree.ElementTree import Element
from zoneinfo import ZoneInfo

from .ib_gross import GrossFill
from .order_owner import ib_order_action_code, ib_order_owner, legacy_order_owner


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        return None


def _decimal(value: str | None) -> Decimal | None:
    try:
        number = Decimal(value or "")
    except InvalidOperation:
        return None
    return number if number.is_finite() and number.copy_abs() <= Decimal("1e16") else None


def _statements(report: Element, account: str) -> list[Element]:
    return [row for row in report.iter("FlexStatement") if row.get("accountId") == account]


def _stock_rows(
    section: Element, tags: set[str], account: str, con_id: int, *, skip: tuple[str, ...] = (),
) -> list[Element] | None:
    rows = []
    for row in section:
        if row.tag in skip:
            continue
        if row.get("assetCategory") not in (None, "", "STK"):
            continue
        if row.get("conid") not in (None, "", str(con_id)):
            continue
        if (
            row.tag not in tags or row.get("conid") != str(con_id)
            or row.get("accountId") != account or row.get("assetCategory") != "STK"
            or row.get("currency") != "USD" or _decimal(row.get("multiplier")) != 1
        ):
            return None
        rows.append(row)
    return rows


def _covers_without_adjustments(
    statements: list[Element], first: date, last: date, con_id: int, *, require_coverage: bool = True,
) -> bool:
    # A split followed by a sale can leave a quantity smaller than the original buy.
    # Quantity reconciliation alone would then accept an obsolete per-share price.
    intervals = []
    for statement in statements:
        start = _date(statement.get("fromDate"))
        end = _date(statement.get("toDate"))
        if start is None or end is None or start > end:
            return False
        if end < first or start > last:
            continue
        for name in ("CorporateActions", "Transfers", "TradeTransfers"):
            sections = statement.findall(name)
            if len(sections) != 1:
                return False
            if any(
                row.get("conid") in (None, "", str(con_id))
                or row.get("underlyingConid") == str(con_id)
                for row in sections[0]
            ):
                return False
        intervals.append((start, end))
    if not require_coverage:
        return True
    cursor = first
    for start, end in sorted(intervals):
        if start > cursor:
            break
        if end >= last:
            return True
        cursor = max(cursor, end + timedelta(days=1))
    return False


def flex_no_reported_adjustment(report: Element, account: str, first: date, last: date, con_id: int) -> bool:
    """Veto adjusted inventory whenever a statement covering the replay reports a movement."""
    return _covers_without_adjustments(_statements(report, account), first, last, con_id, require_coverage=False)


def _trade_values(row: Element) -> tuple[str, Decimal, Decimal] | None:
    if row.get("transactionType") not in {"ExchTrade", "FracShare"}:
        return None
    side = row.get("buySell")
    qty = _decimal(row.get("quantity"))
    price = _decimal(row.get("tradePrice"))
    if side not in {"BUY", "SELL"} or qty is None or price is None or price <= 0:
        return None
    if (side == "BUY" and qty <= 0) or (side == "SELL" and qty >= 0):
        return None
    return side.lower(), abs(qty), price


def _trade_identity(row: Element) -> tuple:
    # Fee/basis/report formatting changes cannot alter the raw execution cost.
    return tuple(row.get(key) for key in (
        'accountId', 'assetCategory', 'currency', 'conid', 'multiplier', 'transactionType',
        'transactionID', 'ibExecID', 'ibOrderID', 'tradeDate', 'dateTime', 'orderReference',
    )) + (_trade_values(row),)


def _execution_rows(statements: list[Element], account: str, con_id: int) -> list[Element] | None:
    result = []
    for statement in statements:
        sections = statement.findall("Trades")
        if len(sections) != 1:
            return None
        # IB exports closed lots and order summaries beside the actual trades.
        # They never supply an execution's transaction ID or price here.
        rows = _stock_rows(sections[0], {"Trade"}, account, con_id,
                           skip=("Lot", "WashSale", "Order", "AssetSummary", "SymbolSummary"))
        if rows is None:
            return None
        for row in rows:
            level = row.get("levelOfDetail")
            if level == "EXECUTION":
                result.append(row)
            elif level not in {"CLOSED_LOT", "WASH_SALE", "ORDER", "SYMBOL_SUMMARY", "ASSET_CLASS"}:
                return None
    return result


def flex_stock_lots(
    report: Element, account: str, snapshot_date: date, con_id: int, *,
    expected_quantity: Decimal,
    verified_buys: Mapping[str, tuple[Decimal, Decimal]] | None = None,
    account_inventory: bool = False,
) -> dict[str, tuple[Decimal, Decimal]] | None:
    """Return account inventory (shares and raw price by exact buy execution ID).

    The platform reference in old reports only identifies an order's origin.
    The caller must independently verify sales ownership and use inventory only
    where the sold cost is unique or the actual ending lots prove the allocation.
    For opening account inventory, a multi-day report may omit orderReference;
    IB's explicit link to the original buy still establishes the inventory cost.
    """
    statements = _statements(report, account)
    snapshots = [s for s in statements if _date(s.get("toDate")) == snapshot_date]
    if not snapshots:
        # A multiday query may include a distinct earlier reportDate. Absence of a
        # stock row on such a date is insufficient evidence that the account was flat.
        stamp = str(con_id)
        snapshots = [
            s for s in statements if any(
                row.get("conid") == stamp and _date(row.get("reportDate")) == snapshot_date
                for section in s.findall("OpenPositions") for row in section
            )
        ]
    if len(snapshots) != 1:
        return None
    snapshot = snapshots[0]
    start, end = _date(snapshot.get("fromDate")), _date(snapshot.get("toDate"))
    if start is None or end is None or not start <= snapshot_date <= end:
        return None
    sections = snapshot.findall("OpenPositions")
    if len(sections) != 1:
        return None
    rows = _stock_rows(sections[0], {"OpenPosition", "Lot"}, account, con_id)
    if rows is None:
        return None
    lot_rows = []
    summary = None
    for row in rows:
        stamp = _date(row.get("reportDate"))
        if stamp is None or not start <= stamp <= end:
            return None
        if stamp != snapshot_date:
            continue
        if row.get("levelOfDetail") == "SUMMARY":
            if summary is not None or (summary := _decimal(row.get("position"))) != expected_quantity:
                return None
        elif row.get("levelOfDetail") == "LOT" and row.get("side", "").upper() == "LONG":
            lot_rows.append(row)
        else:
            return None
    if not lot_rows:
        if rows and not any(_date(row.get("reportDate")) == snapshot_date for row in rows):
            return None
        return {} if expected_quantity == 0 else None

    executions = _execution_rows(statements, account, con_id)
    if executions is None:
        return None
    buys = {}
    exec_ids = {}
    for execution in executions:
        transaction_id = execution.get("transactionID")
        exec_id = execution.get("ibExecID")
        if not transaction_id or not exec_id or _trade_values(execution) is None:
            return None
        if exec_id in exec_ids and exec_ids[exec_id] != transaction_id:
            return None
        previous = buys.get(transaction_id)
        if previous is not None and _trade_identity(previous) != _trade_identity(execution):
            return None
        exec_ids[exec_id] = transaction_id
        buys[transaction_id] = execution

    lots = {}
    first_open = snapshot_date
    for lot in lot_rows:
        execution = buys.get(lot.get("originatingTransactionID"))
        order_id = lot.get("originatingOrderID")
        if execution is None or not order_id or order_id != execution.get("ibOrderID"):
            return None
        exec_id = execution.get("ibExecID")
        open_day = _date(execution.get("tradeDate"))
        quantity = _decimal(lot.get("position"))
        side, original_quantity, price = _trade_values(execution)
        if (
            side != "buy" or not exec_id or exec_id in lots or open_day is None or open_day > snapshot_date
            or quantity is None or not 0 < quantity <= original_quantity
        ):
            return None
        verified = (verified_buys or {}).get(exec_id)
        reference = execution.get("orderReference") or ""
        if verified is not None:
            if verified != (original_quantity, price) or (reference and ib_order_action_code(reference) != "BTO"):
                return None
        elif account_inventory:
            if reference.startswith("EC:") and ib_order_action_code(reference) != "BTO":
                return None
        elif ib_order_action_code(reference) != "BTO":
            return None
        lots[exec_id] = quantity, price
        first_open = min(first_open, open_day)
    if sum(quantity for quantity, _ in lots.values()) != expected_quantity:
        return None
    return lots if _covers_without_adjustments(statements, first_open, snapshot_date, con_id) else None


def flex_unreported_day_trades(
    report: Element, account: str, day: date, con_id: int,
    expected: Mapping[str, tuple[str, Decimal, Decimal]],
) -> set[str] | None:
    """Return absent TWS executions, or None for ambiguous coverage or contradictory records."""
    statements = [s for s in _statements(report, account)
                  if (_date(s.get('fromDate')) or date.max) <= day <= (_date(s.get('toDate')) or date.min)]
    if not statements or not _covers_without_adjustments(statements, day, day, con_id):
        return None
    observed = {}
    for statement in statements:
        executions = _execution_rows([statement], account, con_id)
        if executions is None:
            return None
        seen = set()
        for row in executions:
            exec_id = row.get('ibExecID')
            # Exact IDs were already dated using live executions. A broker ledger
            # date is not allowed to move those executions to a different ET day.
            if exec_id not in expected:
                trade_day = _date(row.get('tradeDate'))
                stamp = row.get('dateTime')
                if stamp:
                    try:
                        instant = datetime.fromisoformat(stamp)
                    except ValueError:
                        return None
                    if instant.utcoffset() is None:
                        return None
                    trade_day = instant.astimezone(ZoneInfo('America/New_York')).date()
                if trade_day is None:
                    return None
                if trade_day != day:
                    continue
            values = _trade_values(row)
            if (not exec_id or exec_id in seen or values is None
                    or (exec_id in observed and observed[exec_id] != values)):
                return None
            reference = row.get('orderReference')
            if reference and ib_order_action_code(reference) != {'buy': 'BTO', 'sell': 'STC'}[values[0]]:
                return None
            seen.add(exec_id)
            observed[exec_id] = values
    if any(expected.get(key) != values for key, values in observed.items()):
        return None
    return expected.keys() - observed.keys()


def flex_day_trades_match(
    report: Element, account: str, day: date, con_id: int,
    expected: Mapping[str, tuple[str, Decimal, Decimal]],
) -> bool:
    return flex_unreported_day_trades(report, account, day, con_id, expected) == set()


def flex_references_agree(report: Element, account: str, cid: int, trader_id: int, *, exclusive: bool) -> bool:
    """An exclusive-history declaration cannot supersede a different explicit owner."""
    rows = _execution_rows(_statements(report, account), account, cid)
    if rows is None:
        return False
    for row in rows:
        ref = row.get("orderReference") or ""
        if ib_order_owner(ref) == trader_id:
            continue
        if not exclusive or ref not in ("", "EC:BTO", "EC:STC"):
            return False
    return True


def flex_personal_history(report: Element, account: str, cid: int, symbol: str, trader_id: int,
                          window_start: datetime, live: list[GrossFill]) -> tuple[datetime, list[GrossFill]] | None:
    """Extend a complete TWS window with a contiguous prior set of dated executions."""
    ny = ZoneInfo("America/New_York")
    last = window_start.astimezone(ny).date()
    statements = _statements(report, account)
    starts = [_date(s.get("fromDate")) for s in statements]
    if not starts or None in starts:
        return None
    first = min(starts)
    if first >= last or not _covers_without_adjustments(statements, first, last, cid):
        return None
    rows = _execution_rows(statements, account, cid)
    if rows is None:
        return None
    existing = {f.exec_id: f for f in live}
    older = {}
    for row in rows:
        identity = row.get("ibExecID")
        value = _trade_values(row)
        ref = row.get("orderReference") or ""
        owner = ib_order_owner(ref)
        if not identity or value is None:
            return None
        side, qty, price = value
        if identity in existing:
            fill = existing[identity]
            if ref in ("EC:BTO", "EC:STC"):
                owner = legacy_order_owner("IB", account, row.get("ibOrderID"), fill.time)
            if value != (fill.side, fill.quantity, fill.price) or (owner is not None and owner != fill.trader_id):
                return None
            continue
        try:
            stamp = datetime.fromisoformat(row.get("dateTime") or "")
        except ValueError:
            return None
        if stamp.utcoffset() is None or stamp >= window_start:
            return None
        if ref in ("EC:BTO", "EC:STC"):
            owner = legacy_order_owner("IB", account, row.get("ibOrderID"), stamp)
        code = ib_order_action_code(ref)
        fill = GrossFill(symbol, cid, stamp, side, qty, price, identity, owner == trader_id,
                         code in {"BTC", "STO"}, owner, owner is None and ref.startswith("EC:"))
        if older.setdefault(identity, fill) != fill:
            return None
    return datetime.combine(first, datetime.min.time(), ny), list(older.values()) + live


def flex_period_trades(report: Element, account: str, first: date, last: date,
                       con_id: int) -> dict[str, tuple[str, Decimal, Decimal]] | None:
    """Exact executions recorded after a prior statement's actual cutoff."""
    statements = [s for s in _statements(report, account)
                  if first <= (_date(s.get("fromDate")) or date.min)
                  <= (_date(s.get("toDate")) or date.max) <= last]
    if not _covers_without_adjustments(statements, first, last, con_id):
        return None
    rows = _execution_rows(statements, account, con_id)
    if rows is None:
        return None
    trades = {}
    for row in rows:
        exec_id = row.get("ibExecID")
        values = _trade_values(row)
        if not exec_id or values is None or (exec_id in trades and trades[exec_id] != values):
            return None
        trades[exec_id] = values
    return trades
