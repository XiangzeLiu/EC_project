"""Interactive Brokers adapter backed by the official TWS Python API."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from .base import BaseBrokerAPI, FinanceCollectionSkipped
from .ib_gross import GrossFill, symbol_gross
from .order_owner import ib_order_action_code, ib_order_owner, ib_order_ref, legacy_order_owner
from .ib_flex import FlexReportSource
from .ib_flex_lots import (
    flex_no_reported_adjustment, flex_period_trades, flex_personal_history, flex_references_agree, flex_stock_lots,
    flex_unreported_day_trades,
)

log = logging.getLogger("trader_server.api.ib")
NY_TZ = ZoneInfo("America/New_York")
_LOT_RECONCILE_SECONDS = 1.5


class _PositionSnapshot(list[dict]):
    """List-compatible broker rows with their original observation time."""

    def __init__(self, rows: list[dict], *, observed_at: str, quantities: dict[int, Decimal] | None = None,
                 completed_at: datetime | None = None) -> None:
        super().__init__(rows)
        self.observed_at = observed_at
        self.quantities = quantities
        self.completed_at = completed_at


class IBRequestError(RuntimeError):
    def __init__(self, code: int | str, message: str):
        self.code = str(code)
        self.message = str(message or "Interactive Brokers request failed")
        super().__init__(f"IB {self.code}: {self.message}")


_IB_AVAILABLE = False
_IB_SDK_VERSION = ""
try:
    import ibapi
    from ibapi.client import EClient
    from ibapi.contract import Contract
    from ibapi.execution import ExecutionFilter
    from ibapi.order import Order
    from ibapi.order_cancel import OrderCancel
    from ibapi.wrapper import EWrapper

    _IB_AVAILABLE = True
    _IB_SDK_VERSION = str(getattr(ibapi, "__version__", "") or "")
except ImportError:
    EClient = object  # type: ignore[assignment,misc]
    EWrapper = object  # type: ignore[assignment,misc]
    Contract = Any  # type: ignore[assignment,misc]
    Order = Any  # type: ignore[assignment,misc]
    OrderCancel = None  # type: ignore[assignment,misc]
    ExecutionFilter = Any  # type: ignore[assignment,misc]
    log.warning("ibapi not installed, IBBroker will be unavailable")


@dataclass(frozen=True)
class _ActivitySource:
    """Scope and minimum history verified for one Gateway deployment."""

    account: str
    host: str
    port: int
    server_version: int
    sdk_version: str
    history_zone: ZoneInfo
    prior_days: int
    execution_zone: ZoneInfo | None
    flex_positions_at_et_midnight: bool = False

    @classmethod
    def from_environment(cls) -> _ActivitySource | None:
        raw = os.getenv("TS_IB_ACTIVITY_SOURCE", "").strip()
        if not raw:
            return None
        try:
            data = json.loads(raw)
            account, host, sdk = (data[key] for key in ("account", "host", "sdk_version"))
            port, version = data["port"], data["server_version"]
            prior = data.get("history_prior_days", 0)
            if not all(isinstance(s, str) and s.strip() for s in (account, host, sdk)):
                raise ValueError("invalid source identity")
            if (type(port) is not int or not 1 <= port <= 65535
                    or type(version) is not int or version <= 0
                    or type(prior) is not int or not 0 <= prior <= 7):
                raise ValueError("invalid source version or history window")
            execution_zone = data.get("execution_timezone")
            return cls(account, host, port, version, sdk, ZoneInfo(data["history_timezone"]),
                       prior, ZoneInfo(execution_zone) if execution_zone is not None else None,
                       data.get("flex_positions_at_et_midnight") is True)
        except (KeyError, TypeError, ValueError):
            log.warning("Invalid TS_IB_ACTIVITY_SOURCE; account activity cannot be marked complete")
            return None

    def history_start(self, finished: datetime) -> datetime:
        history_day = finished.astimezone(self.history_zone).date() - timedelta(days=self.prior_days)
        return datetime.combine(history_day, datetime.min.time(), self.history_zone).astimezone(timezone.utc)

    def covers(self, day: date, started: datetime, finished: datetime) -> bool:
        if day != started.astimezone(NY_TZ).date() or day != finished.astimezone(NY_TZ).date():
            return False
        target_start = datetime.combine(day, datetime.min.time(), NY_TZ)
        return self.history_start(finished) <= target_start.astimezone(timezone.utc)


_INFO_CODES = {2104, 2106, 2107, 2108, 2119, 2158}
# IB 2176 is a compatibility warning about fractional size fields. It does
# not mean that the market-data request failed and must not cancel a quote.
_NON_FATAL_WARNING_CODES = {2176}
_CONNECTION_CODES = {326, 502, 504, 1100, 1101, 1102, 1300}
_RUNTIME_CONNECTION_CODES = {1100, 1101, 1102, 1300}
_MARKET_DATA_CODES = {354, 10089, 10167, 10168}
# Fixed settings candidates sampled from production IB ContractDetails.
# Symbol-specific validExchanges remains authoritative when an order is sent.
IB_ROUTE_CANDIDATES = (
    "SMART",
    "AMEX",
    "NYSE",
    "CBOE",
    "PHLX",
    "ISE",
    "CHX",
    "ARCA",
    "NASDAQ",
    "DRCTEDGE",
    "BEX",
    "BATS",
    "EDGEA",
    "BYX",
    "IEX",
    "EDGX",
    "FOXRIVER",
    "PEARL",
    "NYSENAT",
    "LTSE",
    "MEMX",
    "IBEOS",
    "OVERNIGHT",
    "TPLUS0",
    "PSX",
    "T24X",
    "TXSE",
)
_ACTION_TO_IB = {
    "Buy to Open": "BUY",
    "Buy to Close": "BUY",
    "Sell to Open": "SELL",
    "Sell to Close": "SELL",
}
_ACTION_TO_REF = {
    "Buy to Open": "BTO",
    "Buy to Close": "BTC",
    "Sell to Open": "STO",
    "Sell to Close": "STC",
}
_REF_TO_ACTION = {value: key for key, value in _ACTION_TO_REF.items()}
_LIVE_STATUSES = {"Received", "Routing", "Live", "Cancelling", "Partial"}
_POSITION_EVENT_COALESCE_SECONDS = 0.5
_ACCOUNT_SUMMARY_TAGS = ",".join(
    (
        "AccountType",
        "NetLiquidation",
        "TotalCashValue",
        "BuyingPower",
        "AvailableFunds",
        "ExcessLiquidity",
        "MaintMarginReq",
        "RealizedPnL",
        "UnrealizedPnL",
        "Currency",
    )
)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _format_quantity(value: Any) -> str:
    number = _to_float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.8f}".rstrip("0").rstrip(".")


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


def _ib_time_to_iso(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).isoformat()
    except ValueError:
        pass

    match = re.match(r"^(\d{8})\s+(\d{2}:\d{2}:\d{2})(?:\s+(.+))?$", raw)
    if not match:
        return raw
    try:
        parsed = datetime.strptime(f"{match.group(1)} {match.group(2)}", "%Y%m%d %H:%M:%S")
        zone_name = (match.group(3) or "").strip()
        if zone_name:
            try:
                from zoneinfo import ZoneInfo

                parsed = parsed.replace(tzinfo=ZoneInfo(zone_name))
            except Exception:
                parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.isoformat()
    except ValueError:
        return raw


def _normalize_status(status: Any, filled: Any = 0, remaining: Any = 0) -> str:
    raw = str(status or "").strip()
    filled_value = _to_float(filled)
    remaining_value = _to_float(remaining)
    mapping = {
        "PendingSubmit": "Received",
        "ApiPending": "Received",
        "PreSubmitted": "Routing",
        "Submitted": "Live",
        "PendingCancel": "Cancelling",
        "ApiCancelled": "Cancelled",
        "Cancelled": "Cancelled",
        "Filled": "Filled",
        "Inactive": "Rejected",
    }
    if raw in {"ApiCancelled", "Cancelled", "Filled", "Inactive", "Expired"}:
        return mapping.get(raw, raw)
    if filled_value > 0 and remaining_value > 0:
        return "Partial"
    return mapping.get(raw, raw or "Received")


def _tif_to_ib(value: str) -> tuple[str, bool]:
    mapping = {
        "Day": ("DAY", False),
        "GTC": ("GTC", False),
        "IOC": ("IOC", False),
        "EXT": ("DAY", True),
        "GTC_EXT": ("GTC", True),
    }
    try:
        return mapping[value]
    except KeyError as exc:
        raise ValueError(f"Unsupported IB time in force: {value}") from exc


def _tif_from_ib(tif: Any, outside_rth: Any) -> str:
    raw = str(tif or "DAY").strip().upper()
    outside = bool(outside_rth)
    if raw == "DAY" and outside:
        return "EXT"
    if raw == "GTC" and outside:
        return "GTC_EXT"
    if raw == "DAY":
        return "Day"
    return raw


def _action_from_order_ref(order_ref: Any) -> str:
    raw = str(order_ref or "").strip()
    if not raw.startswith("EC:"):
        return ""
    code = raw.split(":", 2)[1]
    return _REF_TO_ACTION.get(code, "")


def _finance_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or abs(number) > 1e16:
        return None
    return number


def _ib_execution_trade_date(value: Any) -> date | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    match = re.match(r"^(\d{8})\s+(\d{2}:\d{2}:\d{2})(?:\s+(.+))?$", raw)
    if match:
        try:
            parsed = datetime.strptime(
                f"{match.group(1)} {match.group(2)}",
                "%Y%m%d %H:%M:%S",
            )
            zone_name = (match.group(3) or "America/New_York").strip()
            try:
                zone = ZoneInfo(zone_name)
            except Exception:
                zone = NY_TZ
            return parsed.replace(tzinfo=zone).astimezone(NY_TZ).date()
        except ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=NY_TZ)
        return parsed.astimezone(NY_TZ).date()
    except (TypeError, ValueError):
        return None


def _canonical_ib_execution_key(exec_id: Any, index: int) -> tuple[str, int]:
    """Return the correction-stable key used by IB execution revisions."""
    raw = str(exec_id or "").strip()
    if not raw:
        return f"__missing_exec_id_{index}", 0
    key = raw
    revision = 0
    if raw.count(".") >= 2:
        candidate_key, candidate_revision = raw.rsplit(".", 1)
        if candidate_revision.isdigit():
            key = candidate_key
            revision = int(candidate_revision)
    return key, revision


def _ib_execution_timestamp(value: Any, fallback_day: date) -> datetime:
    """Normalize IB execution time while retaining an event usable by the ledger."""
    raw = _ib_time_to_iso(value)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=NY_TZ)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        # IB normally returns an execution timestamp.  Keep a deterministic
        # fallback for unusual gateway payloads rather than making the whole
        # day disappear from finance aggregation.
        return datetime.combine(fallback_day, datetime.min.time(), NY_TZ).astimezone(timezone.utc)


def _parse_activity_execution_time(
    raw: str, execution_timezone: ZoneInfo | None,
) -> tuple[datetime | None, str]:
    match = re.fullmatch(r"(\d{8})\s+(\d{2}:\d{2}:\d{2})(.*)", raw)
    try:
        if match:
            stamp = f"{match[1]}T{match[2]}"
            suffix = match[3].strip()
            if suffix and suffix != "Z" and not suffix.startswith(("+", "-")):
                parsed = datetime.fromisoformat(stamp)
                execution_timezone = ZoneInfo(suffix)
            else:
                parsed = datetime.fromisoformat(stamp + suffix)
        elif re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", raw):
            parsed = datetime.fromisoformat(raw)
        else:
            return None, "invalid_execution_time"

        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc), ""
        if execution_timezone is None:
            return None, "execution_timezone_missing"

        instants = [parsed.replace(tzinfo=execution_timezone, fold=fold).astimezone(timezone.utc)
                    for fold in (0, 1)]
        valid = [instant for instant in instants
                 if instant.astimezone(execution_timezone).replace(tzinfo=None) == parsed]
        if not valid:
            return None, "invalid_local_execution_time"
        if len({instant.astimezone(NY_TZ).date() for instant in valid}) > 1:
            return None, "ambiguous_execution_date"
        return valid[0], ""
    except (KeyError, ValueError, OverflowError):
        return None, "invalid_execution_time"


def _normalize_ib_activity_execution(
    item: dict[str, Any],
    *,
    account_id: str,
    index: int,
    execution_timezone: ZoneInfo | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Normalize one IB execution without relying on its parent order."""
    execution = item.get("execution") if isinstance(item, dict) else None
    contract = item.get("contract") if isinstance(item, dict) else None
    if execution is None or contract is None:
        return None, "missing_execution_or_contract"

    account = str(getattr(execution, "acctNumber", "") or "").strip()
    if account != account_id:
        return None, "account_mismatch"
    sec_type = str(getattr(contract, "secType", "") or "").strip().upper()
    currency = str(getattr(contract, "currency", "") or "").strip().upper()
    if sec_type and sec_type != "STK":
        return None, "unsupported_contract"
    if currency and currency != "USD":
        return None, "unsupported_contract"
    if not sec_type or not currency:
        return None, "missing_contract_scope"
    symbol = str(getattr(contract, "symbol", "") or "").strip().upper()
    if not symbol:
        return None, "missing_symbol"

    exec_id = str(getattr(execution, "execId", "") or "").strip()
    if not exec_id:
        return None, "missing_exec_id"
    canonical_key, revision = _canonical_ib_execution_key(exec_id, index)

    quantity = _finance_number(getattr(execution, "shares", 0))
    if quantity is None or quantity <= 0:
        return None, "invalid_quantity"
    side_raw = str(getattr(execution, "side", "") or "").strip().upper()
    if side_raw in {"BOT", "BUY", "B"}:
        side = "buy"
    elif side_raw in {"SLD", "SELL", "S"}:
        side = "sell"
    else:
        return None, "invalid_side"

    executed_at, reason = _parse_activity_execution_time(
        str(getattr(execution, "time", "") or "").strip(), execution_timezone,
    )
    if executed_at is None:
        return None, reason
    trade_date = executed_at.astimezone(NY_TZ).date()
    return {
        "canonical_key": canonical_key,
        "revision": revision,
        "exec_id": exec_id,
        "symbol": symbol,
        "sec_type": sec_type,
        "currency": currency,
        "side": side,
        "quantity": abs(float(quantity)),
        "executed_at_utc": executed_at.isoformat(),
        "trade_date_et": trade_date.isoformat(),
        "valid": True,
    }, ""


def _aggregate_ib_activity(
    items: list[dict[str, Any]], *, account_id: str, trade_date: date,
    execution_timezone: ZoneInfo | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Deduplicate one broker snapshot and keep only the newest execution revision."""
    executions: dict[str, dict[str, Any]] = {}
    invalid_reasons: set[str] = set()
    conflicting_keys: set[str] = set()
    for index, item in enumerate(items):
        try:
            record, reason = _normalize_ib_activity_execution(
                item, account_id=account_id, index=index, execution_timezone=execution_timezone,
            )
        except (TypeError, ValueError, OverflowError):
            record, reason = None, "invalid_execution_fields"
        if record is None:
            if reason != "unsupported_contract":
                invalid_reasons.add(reason)
            continue
        key = record["canonical_key"]
        previous = executions.get(key)
        if previous is None or record["revision"] > previous["revision"]:
            executions[key] = record
            conflicting_keys.discard(key)
        elif record["revision"] == previous["revision"]:
            comparable_fields = (
                "symbol", "side", "quantity", "trade_date_et"
            )
            if any(record[field] != previous[field] for field in comparable_fields):
                conflicting_keys.add(key)

    if conflicting_keys:
        invalid_reasons.add("conflicting_execution_revision")

    totals: dict[str, dict[str, Any]] = {}
    for record in executions.values():
        if record["trade_date_et"] != trade_date.isoformat():
            continue
        row = totals.setdefault(
            record["symbol"],
            {"symbol": record["symbol"], "buy_quantity": 0.0,
             "sell_quantity": 0.0, "execution_count": 0},
        )
        quantity_key = "buy_quantity" if record["side"] == "buy" else "sell_quantity"
        row[quantity_key] += record["quantity"]
        row["execution_count"] += 1
    observed = [totals[symbol] for symbol in sorted(totals)]
    return observed, invalid_reasons




def _gross_decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and abs(number) <= Decimal("1e16") else None


def _ib_gross_fills(
    items: list[dict], account: str, client_id: int, since: datetime, zone: ZoneInfo | None, midnight: datetime,
    *, trader_id: int | None = None, trader_since: datetime | None = None, legacy_exclusive: bool = False,
) -> tuple[list[GrossFill], set[str], set[str], bool] | None:
    # Select the latest revision before filtering by contract, scope or day.
    versions: dict[str, tuple[int, list[dict]]] = {}
    for index, item in enumerate(items):
        execution = item.get("execution") if isinstance(item, dict) else None
        if getattr(execution, "acctNumber", "") != account or not getattr(execution, "execId", ""):
            return None
        key, revision = _canonical_ib_execution_key(execution.execId, index)
        previous, records = versions.get(key, (-1, []))
        if revision > previous:
            versions[key] = revision, [item]
        elif revision == previous:
            records.append(item)

    fills = []
    invalid: set[str] = set()
    visible: set[str] = set()
    scope_complete = True
    for _, records in versions.values():
        variants: set[GrossFill | None] = set()
        for item in records:
            execution = item["execution"]
            order_ref = str(getattr(execution, "orderRef", "") or "")
            owner_id = getattr(execution, "clientId", None)
            tagged_owner = ib_order_owner(order_ref)
            platform = order_ref.startswith("EC:")
            code = ib_order_action_code(order_ref)
            legacy = code in _REF_TO_ACTION and order_ref == f"EC:{code}"
            unknown_owner = trader_id is not None and platform and tagged_owner is None
            owned = platform and owner_id == client_id if trader_id is None else tagged_owner == trader_id
            record, reason = _normalize_ib_activity_execution(item, account_id=account, index=0, execution_timezone=zone)
            if record is None:
                if reason != "unsupported_contract":
                    symbol = str(getattr(item.get("contract"), "symbol", "") or "").strip().upper()
                    if not symbol:
                        return None
                    invalid.add(symbol)
                    if owned or unknown_owner or (platform and owner_id is None and trader_id is None):
                        scope_complete = False
                variants.add(None)
                continue
            stamp = datetime.fromisoformat(record["executed_at_utc"])
            if trader_id is not None and legacy and tagged_owner is None:
                tagged_owner = legacy_order_owner("IB", account, getattr(execution, "permId", None), stamp)
                owned = tagged_owner == trader_id or (tagged_owner is None and legacy_exclusive and owner_id == client_id)
                unknown_owner = not owned and tagged_owner is None
            if trader_since and trader_since.utcoffset() is not None and stamp < trader_since:
                if owned:
                    invalid.add(record["symbol"])
                    scope_complete = False
                owned = unknown_owner = False
            if stamp < since:
                variants.add(None)
                continue
            if owned and stamp >= midnight:
                visible.add(record["symbol"])
            contract_id = getattr(item["contract"], "conId", None)
            quantity = _gross_decimal(execution.shares)
            if type(contract_id) is not int or contract_id <= 0 or quantity is None or quantity <= 0:
                invalid.add(record["symbol"])
                variants.add(None)
                continue
            price = _gross_decimal(getattr(execution, "price", None))
            action = _action_from_order_ref(order_ref)
            if unknown_owner and stamp >= midnight and record["side"] == "sell":
                scope_complete = False
            if legacy and owner_id is None and (trader_id is None or legacy_exclusive):
                invalid.add(record["symbol"])
                if stamp >= midnight:
                    scope_complete = False
            variants.add(GrossFill(
                record["symbol"], contract_id, stamp, record["side"], quantity,
                price if price is not None and price > 0 and not getattr(execution, "pendingPriceRevision", False) else None,
                str(execution.execId), owned,
                action in {"Buy to Close", "Sell to Open"}, tagged_owner, unknown_owner,
            ))
        if len(variants) != 1:
            invalid.update(fill.symbol for fill in variants if fill is not None)
        elif (fill := variants.pop()) is not None:
            fills.append(fill)
    return fills, invalid, visible, scope_complete


def _personal_stock_gross(history: list[GrossFill], ending: Decimal, midnight: datetime,
                          account_flat_at: datetime | None, lifetime_covered: bool) -> Decimal | None:
    """Replay personal executions from a demonstrable zero personal opening."""
    own = [f for f in history if f.owned]
    if account_flat_at is not None and all(f.time > account_flat_at for f in own if f.time >= midnight):
        own = [f for f in own if f.time > account_flat_at]
        history = [f for f in history if f.time > account_flat_at]
        lifetime_covered = True
    last_sale = max(f.time for f in own if f.side == "sell" or f.short_action)
    unknown = [f for f in history if f.unknown_owner]
    if any(f.side != "buy" or f.time <= last_sale for f in unknown) or any(f.short_action for f in own):
        return None
    ending -= sum(f.quantity for f in unknown)
    net = sum((f.quantity if f.side == "buy" else -f.quantity for f in own), Decimal(0))
    if not lifetime_covered:
        # The personal books are long-only and separately backed by company shares.
        # Every other tagged trader retains at least their positive net purchases.
        # If those minima and this trader's net exhaust the current holding,
        # this trader could not also have held any older shares.
        other_net: dict[int, Decimal] = {}
        for f in history:
            if f.short_action or (not f.owned and f.trader_id is None and not f.unknown_owner):
                return None
            if not f.owned and f.trader_id is not None:
                delta = f.quantity if f.side == "buy" else -f.quantity
                other_net[f.trader_id] = other_net.get(f.trader_id, Decimal(0)) + delta
        if ending != net + sum(max(q, 0) for q in other_net.values()):
            return None
    if net < 0 or (not lifetime_covered and net > ending):
        return None
    return symbol_gross(own, net, midnight, {})


def _reported_stock_gross(report, account: str, day: date, midnight: datetime, cid: int,
                          history: list[GrossFill], ending: Decimal, history_start: datetime, *,
                          positions_at_et_midnight: bool = False, observed_flat: bool = False) -> Decimal | None:
    today = [f for f in history if f.time >= midnight]
    if ending < 0 or any(not f.owned or f.short_action or f.price is None for f in today):
        return None
    expected = {f.exec_id: (f.side, f.quantity, f.price) for f in today}
    missing = flex_unreported_day_trades(report, account, day, cid, expected)
    if missing is None:
        return None
    if missing:
        # Buys executed strictly after every close cannot change its cost.
        # An earlier report may already cover every execution through that close.
        last_sale = max((f.time for f in today if f.side == "sell"), default=None)
        later = [f for f in today if f.exec_id in missing]
        if last_sale is None or any(f.side != "buy" or f.time <= last_sale for f in later):
            return None
        today = [f for f in today if f.exec_id not in missing]
        history = [f for f in history if f.exec_id not in missing]
        ending -= sum(f.quantity for f in later)
        if ending < 0:
            return None
    net = sum((f.quantity if f.side == "buy" else -f.quantity for f in today), Decimal(0))
    initial = ending - net
    if initial < 0:
        return None
    verified_buys = {f.exec_id: (f.quantity, f.price) for f in history
                     if f.side == "buy" and f.owned and not f.short_action and f.price is not None}
    opening = {} if observed_flat else None
    replay = today if observed_flat else []
    # A Friday report can anchor Monday only if continuous execution coverage
    # starts by Saturday midnight. Do not bridge a weekend with assumed zero trades.
    earliest = history_start.astimezone(NY_TZ).date() - timedelta(days=1)
    anchor = day - timedelta(days=1)
    while opening is None and anchor >= earliest:
        first = anchor + timedelta(days=1)
        since = datetime.combine(first, datetime.min.time(), NY_TZ)
        if positions_at_et_midnight and since >= history_start:
            replay = [f for f in history if f.time >= since]
        else:
            # Adjacent reports describe their own ledger intervals. Match their
            # executions to TWS timestamps instead of treating a cutoff as midnight.
            trades = flex_period_trades(report, account, first, day, cid)
            if trades is None:
                anchor -= timedelta(days=1)
                continue
            replay = [f for f in history if f.exec_id in trades]
            actual = {f.exec_id: (f.side, f.quantity, f.price) for f in replay}
            if actual != trades or any(f.exec_id not in actual for f in today):
                anchor -= timedelta(days=1)
                continue
            if any(not f.owned or f.short_action or f.price is None for f in replay):
                return None
        qty = ending - sum((f.quantity if f.side == "buy" else -f.quantity for f in replay), Decimal(0))
        opening = flex_stock_lots(report, account, anchor, cid, expected_quantity=qty,
                                  verified_buys=verified_buys, account_inventory=True)
        if opening is not None and not flex_no_reported_adjustment(report, account, first, day, cid):
            return None
        anchor -= timedelta(days=1)
    if opening is None:
        # Old executions alone cannot rule out a reverse split or stock transfer.
        return None
    amount = symbol_gross(replay, ending, midnight, opening)
    if amount is not None:
        return amount

    # Opening and ending lot identities give the actual aggregate cost of all
    # shares sold today, even if the trader changed the broker's lot selection.
    inventory = dict(opening)
    for fill in replay:
        if fill.time >= midnight:
            continue
        if fill.side != "buy" or fill.exec_id not in verified_buys or fill.exec_id in inventory:
            return None
        inventory[fill.exec_id] = verified_buys[fill.exec_id]
    if sum((qty for qty, _ in inventory.values()), Decimal(0)) != initial:
        return None
    revenue = Decimal(0)
    for fill in today:
        if fill.side == "buy":
            if fill.exec_id in inventory:
                return None
            inventory[fill.exec_id] = fill.quantity, fill.price
        else:
            revenue += fill.quantity * fill.price
    remaining = flex_stock_lots(report, account, day, cid, expected_quantity=ending,
                                verified_buys=verified_buys, account_inventory=True)
    if remaining is None:
        return None
    for key, (qty, price) in remaining.items():
        if key not in inventory or inventory[key][0] < qty or inventory[key][1] != price:
            return None
    return (revenue - sum(qty * price for qty, price in inventory.values())
            + sum(qty * price for qty, price in remaining.values()))


def _ib_summary_value(summary: dict[str, dict], account: str, tag: str) -> float | None:
    account_data = summary.get(account) or {}
    item = account_data.get(tag) or {}
    if tag != "Currency" and str(item.get("currency") or "USD").upper() not in {"", "USD", "BASE"}:
        return None
    return _finance_number(item.get("value"))


def _build_ib_finance_report(
    *,
    account_id: str,
    trade_date: date,
    summary: dict[str, dict],
    executions: list[dict],
    include_current_balances: bool,
) -> dict:
    buy_amount = 0.0
    sell_amount = 0.0
    trade_count = 0
    total_fees = 0.0
    fees_complete = True
    commission_realized = 0.0
    commission_realized_available = False
    symbols: dict[str, dict[str, Any]] = {}
    trade_events: list[dict[str, Any]] = []

    corrected_executions: dict[str, tuple[int, dict]] = {}
    for index, item in enumerate(executions):
        execution = item.get("execution")
        exec_id = str(getattr(execution, "execId", "") or "") if execution is not None else ""
        key, revision = _canonical_ib_execution_key(exec_id, index)
        previous = corrected_executions.get(key)
        if previous is None or revision >= previous[0]:
            corrected_executions[key] = (revision, item)

    for canonical_key, (_, item) in corrected_executions.items():
        execution = item.get("execution")
        contract = item.get("contract")
        if execution is None or contract is None:
            continue
        if str(getattr(execution, "acctNumber", "") or "") != account_id:
            continue
        if _ib_execution_trade_date(getattr(execution, "time", "")) != trade_date:
            continue
        sec_type = str(getattr(contract, "secType", "") or "").strip().upper()
        if sec_type not in {"", "STK"}:
            continue
        if str(getattr(contract, "currency", "USD") or "USD").upper() != "USD":
            continue
        exec_id = str(getattr(execution, "execId", "") or "")

        quantity = abs(_finance_number(getattr(execution, "shares", 0)) or 0.0)
        price = abs(_finance_number(getattr(execution, "price", 0)) or 0.0)
        multiplier = abs(_finance_number(getattr(contract, "multiplier", 1)) or 1.0)
        gross = quantity * price * multiplier
        side = str(getattr(execution, "side", "") or "").strip().upper()
        is_buy = side in {"BOT", "BUY", "B"}
        if is_buy:
            buy_amount += gross
        else:
            sell_amount += gross
        trade_count += 1

        commission_report = item.get("commission_report")
        commission = None
        if commission_report is not None:
            commission = _finance_number(
                getattr(
                    commission_report,
                    "commissionAndFees",
                    getattr(commission_report, "commission", None),
                )
            )
        if commission is None:
            fees_complete = False
            commission_value = 0.0
        else:
            commission_value = max(0.0, commission)
            total_fees += commission_value
            realized = _finance_number(getattr(commission_report, "realizedPNL", None))
            if realized is not None:
                commission_realized += realized
                commission_realized_available = True

        symbol = str(
            getattr(contract, "symbol", "")
            if sec_type in {"", "STK"}
            else getattr(contract, "localSymbol", "") or getattr(contract, "symbol", "")
        ).strip().upper()[:64] or "UNKNOWN"
        row = symbols.setdefault(symbol, {
            "symbol": symbol,
            "buy_quantity": 0.0,
            "sell_quantity": 0.0,
            "buy_amount": 0.0,
            "sell_amount": 0.0,
            "fees": 0.0,
            "fees_complete": True,
            "trade_count": 0,
        })
        if is_buy:
            row["buy_quantity"] += quantity
            row["buy_amount"] += gross
        else:
            row["sell_quantity"] += quantity
            row["sell_amount"] += gross
        row["fees"] += commission_value
        row["fees_complete"] = row["fees_complete"] and commission is not None
        row["trade_count"] += 1
        execution_key = canonical_key
        if execution_key.startswith("__missing_exec_id_"):
            synthetic = ":".join((
                account_id,
                _ib_execution_timestamp(getattr(execution, "time", ""), trade_date).isoformat(),
                symbol,
                "buy" if is_buy else "sell",
                str(quantity),
                str(gross),
            ))
            execution_key = f"missing:{hashlib.sha256(synthetic.encode('utf-8')).hexdigest()[:40]}"
        trade_events.append({
            "execution_key": f"ib:{execution_key}",
            "executed_at": _ib_execution_timestamp(
                getattr(execution, "time", ""),
                trade_date,
            ).isoformat(),
            "symbol": symbol,
            "side": "buy" if is_buy else "sell",
            "quantity": quantity,
            "gross_amount": gross,
            "fee": commission_value if commission is not None else None,
            "realized_pnl": _finance_number(
                getattr(commission_report, "realizedPNL", None)
            ) if commission_report is not None else None,
        })

    symbol_rows = []
    for row in symbols.values():
        if row.pop("fees_complete"):
            row["trade_net_flow"] = row["sell_amount"] - row["buy_amount"] - row["fees"]
        else:
            row["fees"] = None
            row["trade_net_flow"] = None
        symbol_rows.append(row)
    symbol_rows.sort(key=lambda item: item["buy_amount"] + item["sell_amount"], reverse=True)

    realized_pnl = _ib_summary_value(summary, account_id, "RealizedPnL") if include_current_balances else None
    if realized_pnl is None and commission_realized_available:
        realized_pnl = commission_realized
    unrealized_pnl = _ib_summary_value(summary, account_id, "UnrealizedPnL") if include_current_balances else None
    net_liquidating = _ib_summary_value(summary, account_id, "NetLiquidation") if include_current_balances else None
    fees = total_fees if fees_complete else None
    return {
        "broker_account_id": account_id,
        "currency": "USD",
        "balances": {
            "net_liquidating_value": net_liquidating,
            "cash_balance": _ib_summary_value(summary, account_id, "TotalCashValue") if include_current_balances else None,
            "buying_power": _ib_summary_value(summary, account_id, "BuyingPower") if include_current_balances else None,
        },
        "trades": {
            "buy_amount": buy_amount,
            "sell_amount": sell_amount,
            "fees": fees,
            "trade_net_flow": sell_amount - buy_amount - fees if fees is not None else None,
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
            "equity_open": None,
            "equity_close": net_liquidating,
        },
        "symbols": symbol_rows,
        "trade_events": trade_events,
        "coverage": {
            "transactions_complete": True,
            "balances_available": bool(include_current_balances and summary),
            "cash_flows_available": False,
            "fees_available": bool(fees_complete),
            "pnl_available": realized_pnl is not None or unrealized_pnl is not None,
            "equity_open_scope": "unavailable",
            "broker_scope": "current_gateway_api",
        },
    }


if _IB_AVAILABLE:

    class _IBApp(EWrapper, EClient):
        def __init__(
            self,
            loop: asyncio.AbstractEventLoop,
            quote_queue: asyncio.Queue,
            order_event_queue: asyncio.Queue | None = None,
            position_event_queue: asyncio.Queue | None = None,
            runtime_event_callback: Callable[[dict[str, Any]], None] | None = None,
        ):
            EWrapper.__init__(self)
            EClient.__init__(self, self)
            self._loop = loop
            self._quote_queue = quote_queue
            self._order_event_queue = order_event_queue
            self._position_event_queue = position_event_queue
            self._runtime_event_callback = runtime_event_callback
            self.ready_event = asyncio.Event()
            self.accounts_event = asyncio.Event()
            self.closed_event = asyncio.Event()
            self.managed_accounts: list[str] = []
            self.connection_error: IBRequestError | None = None
            self.last_error: dict[str, Any] = {}

            self._last_issued_id = 1000
            self._next_order_id: int | None = None
            self._contract_waiters: dict[int, tuple[list[Any], asyncio.Future]] = {}
            self._summary_waiters: dict[int, tuple[dict[str, dict], asyncio.Future]] = {}
            self._execution_waiters: dict[int, tuple[list[dict], asyncio.Future]] = {}
            self._gross_execution_waiters: dict[int, tuple[list[dict], asyncio.Future]] = {}
            self._commission_reports: dict[str, Any] = {}
            self._positions_waiter: tuple[list[dict], asyncio.Future] | None = None
            self._portfolio_waiter: tuple[str, dict[str, dict], asyncio.Future] | None = None
            self._portfolio_cache: dict[str, dict[str, dict]] = {}
            self._portfolio_signatures: dict[str, dict[str, tuple[float, float, float]]] = {}
            self._open_orders_waiter: tuple[list[dict], asyncio.Future] | None = None
            self._completed_orders_waiter: tuple[list[dict], asyncio.Future] | None = None
            self._submit_waiters: dict[int, asyncio.Future] = {}
            self._cancel_waiters: dict[int, asyncio.Future] = {}
            self._quote_waiters: dict[int, asyncio.Future] = {}
            self._quote_snapshot_waiters: dict[int, tuple[dict, str, asyncio.Future]] = {}
            self._symbol_req_id: dict[str, int] = {}
            self._req_id_symbol: dict[int, str] = {}
            self._quotes: dict[str, dict] = {}
            self.known_orders: dict[int, dict] = {}
            self.order_updates: dict[int, str] = {}
            self._order_event_suppressed_until = 0.0
            self._account_updates_persistent = False
            self._account_updates_account = ""
            self._account_updates_initializing = ""
            self._intentional_disconnect = False

        def _soon(self, callback: Callable, *args: Any) -> None:
            self._loop.call_soon_threadsafe(callback, *args)

        def _order_events_suppressed(self) -> bool:
            return bool(
                self._open_orders_waiter
                or self._completed_orders_waiter
                or self._loop.time() < self._order_event_suppressed_until
            )

        def mark_intentional_disconnect(self) -> None:
            self._intentional_disconnect = True

        def _emit_runtime_event(self, code: int | str, state: str, message: str) -> None:
            callback = self._runtime_event_callback
            if not callback:
                return
            try:
                callback({
                    "code": str(code),
                    "state": state,
                    "message": str(message or ""),
                    "at": _iso_now(),
                })
            except Exception as exc:
                log.warning("IB runtime event callback failed: %s", exc)

        @staticmethod
        def _resolve(future: asyncio.Future | None, value: Any = None, error: Exception | None = None) -> None:
            if not future or future.done():
                return
            if error:
                future.set_exception(error)
            else:
                future.set_result(value)

        def next_request_id(self) -> int:
            # IB's error callback uses the same ID for requests and orders.
            self._last_issued_id = max(self._last_issued_id + 1, self._next_order_id or 0)
            return self._last_issued_id

        def allocate_order_id(self) -> int:
            if self._next_order_id is None:
                raise RuntimeError("IB nextValidId has not been received")
            order_id = self.next_request_id()
            self._next_order_id = order_id + 1
            return order_id

        # IB callbacks run on the API reader thread. State changes are marshalled
        # back to the asyncio loop so request dictionaries do not need locks.
        def nextValidId(self, orderId: int) -> None:
            self._soon(self._on_next_valid_id, int(orderId))

        def _on_next_valid_id(self, order_id: int) -> None:
            self._next_order_id = max(order_id, self._next_order_id or 0)
            self.ready_event.set()

        def managedAccounts(self, accountsList: str) -> None:
            accounts = [item.strip() for item in str(accountsList or "").split(",") if item.strip()]
            self._soon(self._on_managed_accounts, accounts)

        def _on_managed_accounts(self, accounts: list[str]) -> None:
            self.managed_accounts = list(dict.fromkeys(accounts))
            self.accounts_event.set()

        def connectionClosed(self) -> None:
            self._soon(self._on_connection_closed)

        def _on_connection_closed(self) -> None:
            self.closed_event.set()
            error = IBRequestError("IB_CONNECTION_CLOSED", "IB Gateway connection closed")
            order_error = IBRequestError(
                "IB_ORDER_STATUS_UNKNOWN",
                "IB connection closed while an order request was in flight",
            )
            self._fail_pending_requests(error, order_error=order_error)
            if not self._intentional_disconnect:
                self._emit_runtime_event(
                    "IB_CONNECTION_CLOSED",
                    "reconnect_required",
                    error.message,
                )

        def _fail_pending_requests(
            self,
            error: IBRequestError,
            *,
            order_error: IBRequestError | None = None,
        ) -> None:
            for _, future in self._contract_waiters.values():
                self._resolve(future, error=error)
            for _, future in self._summary_waiters.values():
                self._resolve(future, error=error)
            for _, future in self._execution_waiters.values():
                self._resolve(future, error=error)
            for _, future in self._gross_execution_waiters.values():
                self._resolve(future, error=error)
            if self._positions_waiter:
                self._resolve(self._positions_waiter[1], error=error)
            if self._portfolio_waiter:
                self._resolve(self._portfolio_waiter[2], error=error)
            if self._open_orders_waiter:
                self._resolve(self._open_orders_waiter[1], error=error)
            if self._completed_orders_waiter:
                self._resolve(self._completed_orders_waiter[1], error=error)
            for future in self._quote_waiters.values():
                self._resolve(future, error=error)
            for future in self._submit_waiters.values():
                self._resolve(future, error=order_error or error)
            for future in self._cancel_waiters.values():
                self._resolve(future, error=order_error or error)

        def error(self, reqId: int, *args: Any) -> None:
            """Accept both legacy and current IB API error callback layouts.

            Recent ibapi releases pass ``errorTime`` before ``errorCode`` and
            may append ``advancedOrderRejectJson``. Older releases omit the
            timestamp. The adapter only needs the request id, code, and text,
            but must normalize both layouts before scheduling the asyncio
            handler.
            """
            if len(args) >= 3 and isinstance(args[1], int) and not isinstance(args[1], bool):
                _, error_code, error_string = args[:3]
            elif len(args) >= 2:
                error_code, error_string = args[:2]
            else:
                log.warning("IB error callback received incomplete arguments reqId=%s args=%r", reqId, args)
                return
            try:
                normalized_req_id = int(reqId)
                normalized_code = int(error_code)
            except (TypeError, ValueError):
                log.warning("IB error callback received invalid arguments reqId=%r args=%r", reqId, args)
                return
            self._soon(
                self._on_error,
                normalized_req_id,
                normalized_code,
                str(error_string or ""),
            )

        def _on_error(self, req_id: int, code: int, message: str) -> None:
            if code in _INFO_CODES:
                return
            if code == 202 and req_id in self._cancel_waiters:
                self._resolve(
                    self._cancel_waiters.get(req_id),
                    {"order_id": req_id, "status": "Cancelled"},
                )
                return
            error = IBRequestError(code, message)
            self.last_error = {"req_id": req_id, "code": code, "message": message, "at": _iso_now()}
            log.warning("IB error reqId=%s code=%s: %s", req_id, code, message)
            if code in _NON_FATAL_WARNING_CODES:
                log.warning("IB non-fatal warning reqId=%s code=%s; request remains active", req_id, code)
                return
            if req_id in self._submit_waiters and code not in _CONNECTION_CODES:
                item = self.known_orders.get(req_id)
                if item and item.get("order") is not None and item.get("contract") is not None:
                    order = item["order"]
                    item.update(
                        {
                            "status": "Rejected",
                            "remaining": max(
                                0.0,
                                _to_float(getattr(order, "totalQuantity", 0))
                                - _to_float(item.get("filled")),
                            ),
                            "reject_reason": f"[{code}] {message}" if message else f"[{code}]",
                            "updated_at": _iso_now(),
                        }
                    )
                    self.order_updates[req_id] = item["updated_at"]
                    if self._order_event_queue is not None and not self._order_events_suppressed():
                        self._order_event_queue.put_nowait({"kind": "status", "order_id": req_id})
            if code in _CONNECTION_CODES:
                self.connection_error = error
            if code in {1100, 1300}:
                order_error = IBRequestError(
                    "IB_ORDER_STATUS_UNKNOWN",
                    "IB connection changed while an order request was in flight",
                )
                self._fail_pending_requests(error, order_error=order_error)
            if code == 1300:
                self.closed_event.set()
            if code in _RUNTIME_CONNECTION_CODES:
                runtime_state = {
                    1100: "degraded_waiting",
                    1101: "restored_data_lost",
                    1102: "restored_data_maintained",
                    1300: "reconnect_required",
                }[code]
                self._emit_runtime_event(code, runtime_state, message)
            if req_id in self._contract_waiters:
                self._resolve(self._contract_waiters[req_id][1], error=error)
            if req_id in self._summary_waiters:
                self._resolve(self._summary_waiters[req_id][1], error=error)
            if req_id in self._execution_waiters:
                self._resolve(self._execution_waiters[req_id][1], error=error)
            if req_id in self._gross_execution_waiters:
                self._resolve(self._gross_execution_waiters[req_id][1], error=error)
            if req_id in self._quote_waiters:
                self._resolve(self._quote_waiters[req_id], error=error)
            if req_id in self._submit_waiters:
                self._resolve(self._submit_waiters[req_id], error=error)
            if req_id in self._cancel_waiters:
                self._resolve(self._cancel_waiters[req_id], error=error)

        async def revalidate_session(self, timeout: float = 8.0) -> list[str]:
            self.ready_event.clear()
            self.accounts_event.clear()
            self.reqIds(-1)
            self.reqManagedAccts()
            identity_task = asyncio.gather(
                self.ready_event.wait(),
                self.accounts_event.wait(),
            )
            closed_task = asyncio.create_task(self.closed_event.wait())
            try:
                done, _ = await asyncio.wait(
                    {identity_task, closed_task},
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if closed_task in done and self.closed_event.is_set():
                    raise IBRequestError(
                        "IB_CONNECTION_CLOSED",
                        "IB Gateway connection closed during recovery validation",
                    )
                if identity_task not in done:
                    raise asyncio.TimeoutError
                await identity_task
            finally:
                for task in (identity_task, closed_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(identity_task, closed_task, return_exceptions=True)
            return list(self.managed_accounts)

        def reset_lost_market_data_subscriptions(self) -> None:
            error = IBRequestError(
                "IB_MARKET_DATA_RESET",
                "IB reported that market data subscriptions were lost",
            )
            for future in self._quote_waiters.values():
                self._resolve(future, error=error)
            self._quote_waiters.clear()
            self._quote_snapshot_waiters.clear()
            self._symbol_req_id.clear()
            self._req_id_symbol.clear()
            self._quotes.clear()

        def contractDetails(self, reqId: int, contractDetails: Any) -> None:
            self._soon(self._on_contract_details, int(reqId), contractDetails)

        def _on_contract_details(self, req_id: int, details: Any) -> None:
            waiter = self._contract_waiters.get(req_id)
            if waiter:
                waiter[0].append(details)

        def contractDetailsEnd(self, reqId: int) -> None:
            self._soon(self._on_contract_details_end, int(reqId))

        def _on_contract_details_end(self, req_id: int) -> None:
            waiter = self._contract_waiters.get(req_id)
            if waiter:
                self._resolve(waiter[1], list(waiter[0]))

        async def request_contract_details(self, contract: Any, timeout: float = 8.0) -> list[Any]:
            req_id = self.next_request_id()
            future = self._loop.create_future()
            self._contract_waiters[req_id] = ([], future)
            self.reqContractDetails(req_id, contract)
            try:
                return await asyncio.wait_for(future, timeout=timeout)
            finally:
                self._contract_waiters.pop(req_id, None)

        def accountSummary(self, reqId: int, account: str, tag: str, value: str, currency: str) -> None:
            self._soon(self._on_account_summary, int(reqId), str(account), str(tag), str(value), str(currency))

        def _on_account_summary(self, req_id: int, account: str, tag: str, value: str, currency: str) -> None:
            waiter = self._summary_waiters.get(req_id)
            if not waiter:
                return
            account_data = waiter[0].setdefault(account, {})
            account_data[tag] = {"value": value, "currency": currency}

        def accountSummaryEnd(self, reqId: int) -> None:
            self._soon(self._on_account_summary_end, int(reqId))

        def _on_account_summary_end(self, req_id: int) -> None:
            waiter = self._summary_waiters.get(req_id)
            if waiter:
                self._resolve(waiter[1], dict(waiter[0]))

        async def request_account_summary(self, timeout: float = 8.0) -> dict[str, dict]:
            req_id = self.next_request_id()
            future = self._loop.create_future()
            self._summary_waiters[req_id] = ({}, future)
            self.reqAccountSummary(req_id, "All", _ACCOUNT_SUMMARY_TAGS)
            try:
                return await asyncio.wait_for(future, timeout=timeout)
            finally:
                try:
                    self.cancelAccountSummary(req_id)
                except Exception:
                    pass
                self._summary_waiters.pop(req_id, None)

        def position(self, account: str, contract: Any, position: Any, avgCost: float) -> None:
            self._soon(
                self._on_position,
                {"account": str(account), "contract": contract, "position": position, "average_cost": avgCost},
            )

        def _on_position(self, item: dict) -> None:
            if self._positions_waiter:
                self._positions_waiter[0].append(item)

        def positionEnd(self) -> None:
            self._soon(self._on_position_end)

        def _on_position_end(self) -> None:
            if self._positions_waiter:
                self._resolve(self._positions_waiter[1], list(self._positions_waiter[0]))

        async def request_positions(self, timeout: float = 10.0) -> list[dict]:
            if self._positions_waiter and not self._positions_waiter[1].done():
                raise RuntimeError("IB position request already in progress")
            future = self._loop.create_future()
            self._positions_waiter = ([], future)
            self.reqPositions()
            try:
                return await asyncio.wait_for(future, timeout=timeout)
            finally:
                try:
                    self.cancelPositions()
                except Exception:
                    pass
                self._positions_waiter = None

        def updatePortfolio(
            self,
            contract: Any,
            position: Any,
            marketPrice: float,
            marketValue: float,
            averageCost: float,
            unrealizedPNL: float,
            realizedPNL: float,
            accountName: str,
        ) -> None:
            self._soon(
                self._on_portfolio,
                str(accountName),
                contract,
                position,
                marketPrice,
                marketValue,
                averageCost,
                unrealizedPNL,
                realizedPNL,
            )

        def _on_portfolio(
            self,
            account: str,
            contract: Any,
            position: Any,
            market_price: float,
            market_value: float,
            average_cost: float,
            unrealized_pnl: float,
            realized_pnl: float,
        ) -> None:
            key = str(getattr(contract, "conId", 0) or getattr(contract, "symbol", ""))
            item = {
                "account": account,
                "contract": contract,
                "position": position,
                "market_price": market_price,
                "market_value": market_value,
                "average_cost": average_cost,
                "unrealized_pnl": unrealized_pnl,
                "realized_pnl": realized_pnl,
            }
            self._portfolio_cache.setdefault(account, {})[key] = item
            signature = (
                _to_float(position),
                _to_float(average_cost),
                _to_float(realized_pnl),
            )
            account_signatures = self._portfolio_signatures.setdefault(account, {})
            previous_signature = account_signatures.get(key)
            account_signatures[key] = signature
            waiter = self._portfolio_waiter
            if waiter and waiter[0] == account:
                waiter[1][key] = item
            elif (
                self._position_event_queue is not None
                and self._account_updates_initializing != account
                and previous_signature != signature
            ):
                self._position_event_queue.put_nowait({
                    "reason": "portfolio",
                    "account_id": account,
                    "symbol": str(getattr(contract, "symbol", "") or "").upper(),
                    "order_id": "",
                    "updated_at": _iso_now(),
                })

        def accountDownloadEnd(self, accountName: str) -> None:
            self._soon(self._on_account_download_end, str(accountName))

        def _on_account_download_end(self, account: str) -> None:
            waiter = self._portfolio_waiter
            if waiter and waiter[0] == account:
                self._resolve(waiter[2], dict(waiter[1]))
            if self._account_updates_initializing == account:
                self._account_updates_initializing = ""

        async def request_portfolio(self, account: str, timeout: float = 10.0) -> dict[str, dict]:
            if self._account_updates_persistent and self._account_updates_account == account:
                return dict(self._portfolio_cache.get(account, {}))
            if self._portfolio_waiter and not self._portfolio_waiter[2].done():
                raise RuntimeError("IB portfolio request already in progress")
            future = self._loop.create_future()
            self._portfolio_waiter = (account, {}, future)
            self.reqAccountUpdates(True, account)
            try:
                return await asyncio.wait_for(future, timeout=timeout)
            finally:
                if not self._account_updates_persistent:
                    try:
                        self.reqAccountUpdates(False, account)
                    except Exception:
                        pass
                self._portfolio_waiter = None

        def get_cached_portfolio(self, account: str) -> dict[str, dict]:
            """Read optional P&L from the existing account subscription."""
            return dict(self._portfolio_cache.get(account, {}))

        def start_account_updates(self, account: str) -> None:
            if self._account_updates_persistent and self._account_updates_account == account:
                return
            if self._account_updates_persistent and self._account_updates_account:
                try:
                    self.reqAccountUpdates(False, self._account_updates_account)
                except Exception:
                    pass
            self._account_updates_persistent = True
            self._account_updates_account = account
            self._account_updates_initializing = account
            self._portfolio_cache[account] = {}
            self._portfolio_signatures[account] = {}
            self.reqAccountUpdates(True, account)

        def restart_account_updates(self, account: str) -> None:
            previous = self._account_updates_account
            if previous:
                try:
                    self.reqAccountUpdates(False, previous)
                except Exception:
                    pass
            self._account_updates_persistent = False
            self._account_updates_account = ""
            self._account_updates_initializing = ""
            self.start_account_updates(account)

        def stop_account_updates(self) -> None:
            account = self._account_updates_account
            self._account_updates_persistent = False
            self._account_updates_account = ""
            self._account_updates_initializing = ""
            if account:
                try:
                    self.reqAccountUpdates(False, account)
                except Exception:
                    pass

        def tickPrice(self, reqId: int, tickType: int, price: float, attrib: Any = None) -> None:
            self._soon(self._on_tick_price, int(reqId), int(tickType), float(price))

        def _on_tick_price(self, req_id: int, tick_type: int, price: float) -> None:
            symbol = self._req_id_symbol.get(req_id)
            if not symbol or price <= 0:
                return
            snapshot_waiter = self._quote_snapshot_waiters.get(req_id)
            if snapshot_waiter:
                snapshot, required_source, future = snapshot_waiter
                if tick_type == 1:
                    snapshot["bid"] = price
                elif tick_type == 2:
                    snapshot["ask"] = price
                elif tick_type in {4, 9}:
                    snapshot["last"] = price
                else:
                    return
                if float(snapshot.get(required_source, 0) or 0) > 0:
                    self._resolve(future, {"symbol": symbol, **snapshot, "ts": _iso_now()})
                return
            quote = self._quotes.setdefault(symbol, {"bid": 0.0, "ask": 0.0, "last": 0.0, "volume": 0})
            if tick_type == 1:
                quote["bid"] = price
            elif tick_type == 2:
                quote["ask"] = price
            elif tick_type in {4, 9}:
                quote["last"] = price
            else:
                return
            self._resolve(self._quote_waiters.get(req_id), True)
            payload = {"symbol": symbol, **quote, "ts": _iso_now()}
            self._quote_queue.put_nowait(payload)

        def tickSize(self, reqId: int, tickType: int, size: Any) -> None:
            self._soon(self._on_tick_size, int(reqId), int(tickType), size)

        def _on_tick_size(self, req_id: int, tick_type: int, size: Any) -> None:
            symbol = self._req_id_symbol.get(req_id)
            if not symbol or tick_type != 8:
                return
            quote = self._quotes.setdefault(symbol, {"bid": 0.0, "ask": 0.0, "last": 0.0, "volume": 0})
            quote["volume"] = int(_to_float(size))

        async def subscribe_market_data(self, symbol: str, contract: Any, timeout: float = 2.0) -> None:
            if symbol in self._symbol_req_id:
                return
            req_id = self.next_request_id()
            future = self._loop.create_future()
            self._quote_waiters[req_id] = future
            self._symbol_req_id[symbol] = req_id
            self._req_id_symbol[req_id] = symbol
            self.reqMktData(req_id, contract, "", False, False, [])
            try:
                await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
            except asyncio.TimeoutError:
                # A quiet market is not a subscription failure. Immediate IB
                # permission/contract errors are delivered before this timeout.
                pass
            except Exception:
                self.unsubscribe_market_data(symbol)
                raise
            finally:
                self._quote_waiters.pop(req_id, None)

        async def request_quote_snapshot(
            self,
            symbol: str,
            contract: Any,
            price_source: str,
            timeout: float = 5.0,
        ) -> dict:
            source = str(price_source or "").strip().lower()
            if source not in {"bid", "ask"}:
                raise ValueError("Invalid quote source")
            req_id = self.next_request_id()
            future = self._loop.create_future()
            self._quote_waiters[req_id] = future
            self._quote_snapshot_waiters[req_id] = (
                {"bid": 0.0, "ask": 0.0, "last": 0.0, "volume": 0},
                source,
                future,
            )
            self._req_id_symbol[req_id] = symbol
            self.reqMktData(req_id, contract, "", True, False, [])
            try:
                return dict(await asyncio.wait_for(asyncio.shield(future), timeout=max(0.1, float(timeout))))
            finally:
                self._quote_waiters.pop(req_id, None)
                self._quote_snapshot_waiters.pop(req_id, None)
                self._req_id_symbol.pop(req_id, None)
                try:
                    self.cancelMktData(req_id)
                except Exception:
                    pass

        def unsubscribe_market_data(self, symbol: str) -> None:
            req_id = self._symbol_req_id.pop(symbol, None)
            if req_id is None:
                return
            self._req_id_symbol.pop(req_id, None)
            self._quote_waiters.pop(req_id, None)
            self._quotes.pop(symbol, None)
            try:
                self.cancelMktData(req_id)
            except Exception:
                pass

        def openOrder(self, orderId: int, contract: Any, order: Any, orderState: Any) -> None:
            self._soon(self._on_open_order, int(orderId), contract, order, orderState)

        def _on_open_order(self, order_id: int, contract: Any, order: Any, order_state: Any) -> None:
            item = {
                "order_id": order_id,
                "contract": contract,
                "order": order,
                "order_state": order_state,
                "status": str(getattr(order_state, "status", "") or ""),
                "filled": 0,
                "remaining": getattr(order, "totalQuantity", 0),
                "updated_at": self.order_updates.get(order_id) or _iso_now(),
            }
            self.known_orders[order_id] = item
            self.order_updates[order_id] = item["updated_at"]
            if self._open_orders_waiter:
                self._open_orders_waiter[0].append(item)
            elif self._order_event_queue is not None and not self._order_events_suppressed():
                self._order_event_queue.put_nowait({"kind": "open", "order_id": order_id})

        def openOrderEnd(self) -> None:
            self._soon(self._on_open_order_end)

        def _on_open_order_end(self) -> None:
            if self._open_orders_waiter:
                self._resolve(self._open_orders_waiter[1], list(self._open_orders_waiter[0]))

        def orderStatus(
            self,
            orderId: int,
            status: str,
            filled: Any,
            remaining: Any,
            avgFillPrice: float,
            permId: int,
            parentId: int,
            lastFillPrice: float,
            clientId: int,
            whyHeld: str,
            mktCapPrice: float,
        ) -> None:
            self._soon(
                self._on_order_status,
                int(orderId),
                str(status),
                filled,
                remaining,
                avgFillPrice,
                int(permId),
                lastFillPrice,
                int(clientId),
            )

        def _on_order_status(
            self,
            order_id: int,
            status: str,
            filled: Any,
            remaining: Any,
            avg_fill_price: float,
            perm_id: int,
            last_fill_price: float,
            client_id: int,
        ) -> None:
            item = self.known_orders.setdefault(order_id, {"order_id": order_id})
            item.update(
                {
                    "status": status,
                    "filled": filled,
                    "remaining": remaining,
                    "avg_fill_price": avg_fill_price,
                    "perm_id": perm_id,
                    "last_fill_price": last_fill_price,
                    "client_id": client_id,
                    "updated_at": _iso_now(),
                }
            )
            self.order_updates[order_id] = item["updated_at"]
            normalized = _normalize_status(status, filled, remaining)
            if normalized in {"Routing", "Live", "Partial", "Filled", "Cancelled", "Rejected"}:
                if normalized == "Rejected":
                    self._resolve(self._submit_waiters.get(order_id), error=IBRequestError("ORDER_REJECTED", status))
                else:
                    self._resolve(
                        self._submit_waiters.get(order_id),
                        {"order_id": order_id, "status": normalized},
                    )
            if normalized == "Cancelled":
                self._resolve(self._cancel_waiters.get(order_id), {"order_id": order_id, "status": normalized})
            if self._order_event_queue is not None and not self._order_events_suppressed():
                self._order_event_queue.put_nowait({
                    "kind": "status", "order_id": order_id, "filled": filled,
                    "perm_id": perm_id, "client_id": client_id,
                })

        def completedOrder(self, contract: Any, order: Any, orderState: Any) -> None:
            self._soon(self._on_completed_order, contract, order, orderState)

        def _on_completed_order(self, contract: Any, order: Any, order_state: Any) -> None:
            item = {
                "order_id": int(getattr(order, "orderId", 0) or 0),
                "contract": contract,
                "order": order,
                "order_state": order_state,
                "status": str(
                    getattr(order_state, "completedStatus", "")
                    or getattr(order_state, "status", "")
                    or "Filled"
                ),
                "filled": getattr(order, "filledQuantity", 0),
                "remaining": 0,
                "perm_id": int(getattr(order, "permId", 0) or 0),
                "updated_at": _ib_time_to_iso(getattr(order_state, "completedTime", "")) or _iso_now(),
            }
            if item["order_id"]:
                self.known_orders[item["order_id"]] = item
            if self._completed_orders_waiter:
                self._completed_orders_waiter[0].append(item)
            elif self._order_event_queue is not None and item["order_id"] and not self._order_events_suppressed():
                self._order_event_queue.put_nowait({"kind": "completed", "order_id": item["order_id"]})

        def completedOrdersEnd(self) -> None:
            self._soon(self._on_completed_orders_end)

        def _on_completed_orders_end(self) -> None:
            if self._completed_orders_waiter:
                self._resolve(self._completed_orders_waiter[1], list(self._completed_orders_waiter[0]))

        def execDetails(self, reqId: int, contract: Any, execution: Any) -> None:
            self._soon(self._on_exec_details, int(reqId), contract, execution)

        def _on_exec_details(self, req_id: int, contract: Any, execution: Any) -> None:
            gross = self._gross_execution_waiters.get(req_id)
            if gross:
                if not gross[1].done():
                    gross[0].append({"contract": contract, "execution": execution})
                return
            waiter = self._execution_waiters.get(req_id)
            if waiter:
                if waiter[1].done():
                    return
                exec_id = str(getattr(execution, "execId", "") or "")
                waiter[0].append({
                    "contract": contract,
                    "execution": execution,
                    "commission_report": self._commission_reports.get(exec_id),
                })
                return
            # Positive IDs belong to requested snapshots, including replies after timeout.
            if req_id > 0:
                return
            if self._position_event_queue is not None:
                self._position_event_queue.put_nowait({
                    "reason": "execution",
                    "account_id": str(getattr(execution, "acctNumber", "") or ""),
                    "symbol": str(getattr(contract, "symbol", "") or "").upper(),
                    "order_id": str(getattr(execution, "orderId", "") or ""),
                    "updated_at": _ib_time_to_iso(getattr(execution, "time", "")) or _iso_now(),
                    "_gross_execution": execution if getattr(contract, "secType", "") == "STK"
                    and getattr(contract, "currency", "") == "USD" else None,
                })

        def execDetailsEnd(self, reqId: int) -> None:
            self._soon(self._on_exec_details_end, int(reqId))

        def commissionReport(self, commissionReport: Any) -> None:
            self._soon(self._on_commission_report, commissionReport)

        def commissionAndFeesReport(self, commissionAndFeesReport: Any) -> None:
            self._soon(self._on_commission_report, commissionAndFeesReport)

        def _on_commission_report(self, commission_report: Any) -> None:
            exec_id = str(getattr(commission_report, "execId", "") or "")
            if not exec_id:
                return
            self._commission_reports[exec_id] = commission_report
            if len(self._commission_reports) > 10000:
                self._commission_reports.pop(next(iter(self._commission_reports)))
            for items, _ in self._execution_waiters.values():
                for item in items:
                    execution = item.get("execution")
                    if str(getattr(execution, "execId", "") or "") == exec_id:
                        item["commission_report"] = commission_report

        def _on_exec_details_end(self, req_id: int) -> None:
            waiter = self._execution_waiters.get(req_id) or self._gross_execution_waiters.get(req_id)
            if waiter:
                self._resolve(waiter[1], list(waiter[0]))

        async def request_open_orders(self, timeout: float = 8.0) -> list[dict]:
            if self._open_orders_waiter and not self._open_orders_waiter[1].done():
                raise RuntimeError("IB open-order request already in progress")
            future = self._loop.create_future()
            self._open_orders_waiter = ([], future)
            self.reqOpenOrders()
            try:
                return await asyncio.wait_for(future, timeout=timeout)
            finally:
                self._open_orders_waiter = None
                self._order_event_suppressed_until = self._loop.time() + 0.25

        async def request_completed_orders(self, timeout: float = 8.0) -> list[dict]:
            if self._completed_orders_waiter and not self._completed_orders_waiter[1].done():
                raise RuntimeError("IB completed-order request already in progress")
            future = self._loop.create_future()
            self._completed_orders_waiter = ([], future)
            self.reqCompletedOrders(True)
            try:
                return await asyncio.wait_for(future, timeout=timeout)
            finally:
                self._completed_orders_waiter = None
                self._order_event_suppressed_until = self._loop.time() + 0.25

        async def request_executions(self, account: str, timeout: float = 8.0) -> list[dict]:
            return await self._request_stock_executions(account, timeout)

        async def request_activity_executions(self, account: str, timeout: float = 8.0) -> list[dict]:
            # Keep the verified default history window intact, including revisions
            # whose corrected timestamps fall outside the requested ET day.
            return await self._request_stock_executions(account, timeout)

        async def request_gross_executions(
            self, account: str, *, prior_days: int = 0, timeout: float = 4.0,
        ) -> list[dict]:
            """Request stock fills from the verified deployment window for gross P&L."""
            if not account:
                raise ValueError("A bound IB account is required for gross executions")
            filter_obj = ExecutionFilter()
            filter_obj.acctCode = account
            filter_obj.secType = "STK"
            # API protocol 200 introduced lastNDays. The default filter preserves
            # the verified window on older hosts and for today's Gateway history.
            if (0 < prior_days < 7 and hasattr(filter_obj, "lastNDays")
                    and (self.serverVersion() or 0) >= 200):
                filter_obj.lastNDays = prior_days + 1
            req_id = self.next_request_id()
            future = self._loop.create_future()
            self._gross_execution_waiters[req_id] = ([], future)
            try:
                self.reqExecutions(req_id, filter_obj)
                return await asyncio.wait_for(future, timeout=timeout)
            finally:
                self._gross_execution_waiters.pop(req_id, None)

        async def _request_stock_executions(self, account: str, timeout: float) -> list[dict]:
            filter_obj = ExecutionFilter()
            filter_obj.acctCode = account
            filter_obj.secType = "STK"
            req_id = self.next_request_id()
            future = self._loop.create_future()
            self._execution_waiters[req_id] = ([], future)
            try:
                self.reqExecutions(req_id, filter_obj)
                return await asyncio.wait_for(future, timeout=timeout)
            finally:
                self._execution_waiters.pop(req_id, None)

        async def request_finance_executions(
            self,
            account: str,
            start_time: str,
            timeout: float = 8.0,
        ) -> list[dict]:
            filter_obj = ExecutionFilter()
            filter_obj.acctCode = account
            filter_obj.time = str(start_time or "")
            req_id = self.next_request_id()
            future = self._loop.create_future()
            self._execution_waiters[req_id] = ([], future)
            try:
                self.reqExecutions(req_id, filter_obj)
                items = await asyncio.wait_for(future, timeout=timeout)
                await asyncio.sleep(0)
                for item in items:
                    execution = item.get("execution")
                    exec_id = str(getattr(execution, "execId", "") or "")
                    if exec_id and item.get("commission_report") is None:
                        item["commission_report"] = self._commission_reports.get(exec_id)
                return items
            finally:
                self._execution_waiters.pop(req_id, None)

        async def place_order_and_wait(
            self,
            order_id: int,
            contract: Any,
            order: Any,
            timeout: float = 12.0,
        ) -> dict:
            future = self._loop.create_future()
            self._submit_waiters[order_id] = future
            submitted_at = _iso_now()
            self.known_orders[order_id] = {
                "order_id": order_id,
                "contract": contract,
                "order": order,
                "status": "PendingSubmit",
                "filled": 0,
                "remaining": getattr(order, "totalQuantity", 0),
                "updated_at": submitted_at,
            }
            self.order_updates[order_id] = submitted_at
            self.placeOrder(order_id, contract, order)
            try:
                return await asyncio.wait_for(future, timeout=timeout)
            finally:
                self._submit_waiters.pop(order_id, None)

        async def cancel_order_and_wait(self, order_id: int, timeout: float = 10.0) -> dict:
            future = self._loop.create_future()
            self._cancel_waiters[order_id] = future
            try:
                if OrderCancel is None:
                    self.cancelOrder(order_id)
                else:
                    try:
                        self.cancelOrder(order_id, OrderCancel())
                    except TypeError:
                        # Compatibility with older ibapi clients that only
                        # expose cancelOrder(orderId).
                        self.cancelOrder(order_id)
                return await asyncio.wait_for(future, timeout=timeout)
            finally:
                self._cancel_waiters.pop(order_id, None)


class IBBroker(BaseBrokerAPI):
    """One-account US-stock adapter for an IB Gateway on the TS host."""

    @classmethod
    def credential_profiles(cls) -> list[tuple[str, ...]]:
        return [("host", "port", "client_id")]

    @classmethod
    def supported_tifs(cls) -> tuple[str, ...]:
        return ("Day", "GTC", "IOC", "EXT", "GTC_EXT")

    @classmethod
    def capabilities(cls) -> dict[str, bool]:
        return {
            "quotes": True,
            "orders": True,
            "cancel_order": True,
            "positions": True,
            "order_query": True,
            "account_activity": True,
            "realized_gross": True,
            "route_selection": True,
            "hidden_order": True,
        }

    def __init__(self):
        super().__init__(broker_type="interactive_brokers")
        self._ib_app: Any | None = None
        self._ib_thread: threading.Thread | None = None
        self._quote_queue: asyncio.Queue | None = None
        self._quote_task: asyncio.Task | None = None
        self._order_event_queue: asyncio.Queue | None = None
        self._position_event_queue: asyncio.Queue | None = None
        self._order_event_task: asyncio.Task | None = None
        self._position_event_task: asyncio.Task | None = None
        self._host = "127.0.0.1"
        self._port = 4001
        self._client_id = 1
        self._account_id = ""
        self._managed_accounts: list[str] = []
        self._account_verified = False
        self._contract_cache: dict[str, Any] = {}
        self._contract_routes: dict[str, list[str]] = {}
        self._positions_lock = asyncio.Lock()
        self._position_query_task: asyncio.Task | None = None
        self._position_query_generation = -1
        self._orders_lock = asyncio.Lock()
        self._activity_lock = asyncio.Lock()
        self._gross_lock = asyncio.Lock()
        self._gross_flex = FlexReportSource.from_environment()
        self._gross_warm_task: asyncio.Task | None = None
        self._lot_scope = None
        self._lot_results: dict = {}
        self._gross_anchor_scope = None
        self._gross_anchor_until: datetime | None = None
        self._gross_anchor_positions: dict[int, Decimal] = {}
        self._gross_sale_scope = None
        self._gross_trader_id: int | None = None
        self._gross_legacy_exclusive = False
        self._gross_live_sales: dict[str, tuple[int, frozenset[str]]] = {}
        self._gross_buy_revisions: dict[str, tuple[int, frozenset[str]]] = {}
        self._gross_priced_fills: dict[str, frozenset[GrossFill]] = {}
        self._gross_sale_overflow = False
        self._activity_source = _ActivitySource.from_environment()
        self._order_id_lock = asyncio.Lock()
        self._finance_lock = asyncio.Lock()
        self._trade_activity = 0
        self._runtime_state = "disconnected"
        self._runtime_recovery_code = ""
        self._runtime_status_callback: Callable[[dict[str, Any]], None] | None = None
        self._connection_generation = 0
        self._recovery_lock = asyncio.Lock()

    def set_runtime_status_callback(
        self,
        callback: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        self._runtime_status_callback = callback

    def runtime_health(self) -> dict[str, Any]:
        state = self._runtime_state
        return {
            "state": state,
            "operational": bool(state == "ready" and self._connected),
            "waiting_for_upstream": state in {"degraded_waiting", "restoring"},
            "reconnect_required": state == "reconnect_required",
            "generation": self._connection_generation,
            "recovery_code": self._runtime_recovery_code,
        }

    def _publish_runtime_event(self, event: dict[str, Any]) -> None:
        callback = self._runtime_status_callback
        if not callback:
            return
        try:
            callback(dict(event))
        except Exception as exc:
            log.warning("IB broker runtime callback failed: %s", exc)

    def _transition_runtime_state(
        self,
        state: str,
        *,
        code: str,
        message: str,
        publish: bool = True,
        data_lost: bool = False,
    ) -> bool:
        previous = self._runtime_state
        if previous == state and self._runtime_recovery_code == str(code):
            return False
        self._runtime_state = state
        self._runtime_recovery_code = str(code or "")
        self._connected = state == "ready"
        if state == "ready":
            self.clear_connection_error()
        else:
            self.set_connection_error(str(code or "IB_RUNTIME_UNAVAILABLE"), message, retryable=True)
        if publish:
            self._publish_runtime_event({
                "code": str(code or ""),
                "state": state,
                "previous_state": previous,
                "message": str(message or ""),
                "data_lost": bool(data_lost),
                "generation": self._connection_generation,
                "at": _iso_now(),
            })
        return True

    def _handle_app_runtime_event(self, generation: int, event: dict[str, Any]) -> None:
        if generation != self._connection_generation or self._ib_app is None:
            log.info(
                "Ignoring stale IB runtime event generation=%s current=%s code=%s",
                generation,
                self._connection_generation,
                event.get("code", ""),
            )
            return
        code = str(event.get("code") or "")
        message = str(event.get("message") or "IB runtime connection changed")
        source_state = str(event.get("state") or "")
        if source_state == "degraded_waiting":
            target_state = "degraded_waiting"
            data_lost = False
        elif source_state in {"restored_data_lost", "restored_data_maintained"}:
            target_state = "restoring"
            data_lost = source_state == "restored_data_lost"
        else:
            target_state = "reconnect_required"
            data_lost = False
        self._transition_runtime_state(
            target_state,
            code=code,
            message=message,
            data_lost=data_lost,
        )

    def normalize_credentials(self, credentials: dict | None) -> dict:
        data = super().normalize_credentials(credentials)
        data["host"] = str(data.get("host") or "127.0.0.1").strip()
        try:
            data["port"] = int(data.get("port", 4001))
        except (TypeError, ValueError):
            data["port"] = 0
        try:
            data["client_id"] = int(data.get("client_id", 1))
        except (TypeError, ValueError):
            data["client_id"] = -1
        data["account_id"] = str(data.get("account_id") or "").strip()
        return data

    @staticmethod
    def _validate_gateway_config(credentials: dict) -> tuple[bool, str]:
        if credentials.get("host") != "127.0.0.1":
            return False, "IB Gateway host must be 127.0.0.1"
        if credentials.get("port") != 4001:
            return False, "IB Gateway port must be 4001"
        if credentials.get("client_id") != 1:
            return False, "IB Gateway client_id must be 1"
        return True, ""

    async def connect(self, credentials: dict) -> bool:
        await self.disconnect()
        self.clear_connection_error()
        normalized = self.normalize_credentials(credentials)
        valid, reason = self._validate_gateway_config(normalized)
        if not valid:
            self.set_connection_error("IB_CONFIG_INVALID", reason, retryable=False)
            return False
        if not _IB_AVAILABLE:
            self.set_connection_error("IB_SDK_MISSING", "ibapi is not installed on Trader Server", retryable=False)
            return False

        self._credentials = dict(normalized)
        self._host = normalized["host"]
        self._port = normalized["port"]
        self._client_id = normalized["client_id"]
        self._account_id = normalized["account_id"]
        self._managed_accounts = []
        self._account_verified = False
        self._contract_cache.clear()
        self._contract_routes.clear()
        self._connection_generation += 1
        generation = self._connection_generation
        self._runtime_state = "connecting"
        self._runtime_recovery_code = ""

        loop = asyncio.get_running_loop()
        self._quote_queue = asyncio.Queue()
        self._order_event_queue = asyncio.Queue()
        self._position_event_queue = asyncio.Queue()
        app = _IBApp(
            loop,
            self._quote_queue,
            self._order_event_queue,
            self._position_event_queue,
            runtime_event_callback=lambda event, current=generation: self._handle_app_runtime_event(
                current,
                event,
            ),
        )
        self._ib_app = app

        try:
            await asyncio.to_thread(app.connect, self._host, self._port, self._client_id)
            if not app.isConnected():
                raise IBRequestError("IB_GATEWAY_UNREACHABLE", "IB Gateway socket is not available")
            self._ib_thread = threading.Thread(target=app.run, name="ibapi-reader", daemon=True)
            self._ib_thread.start()
            await asyncio.wait_for(app.ready_event.wait(), timeout=10.0)
            try:
                app.reqManagedAccts()
            except Exception:
                pass
            await asyncio.wait_for(app.accounts_event.wait(), timeout=8.0)
            self._managed_accounts = list(app.managed_accounts)
            if not self._managed_accounts:
                raise IBRequestError("IB_NO_MANAGED_ACCOUNTS", "IB Gateway returned no managed accounts")
            if self._account_id and self._account_id not in self._managed_accounts:
                raise IBRequestError(
                    "IB_ACCOUNT_NOT_MANAGED",
                    f"Configured account is not managed by this IB Gateway: {self._account_id}",
                )

            self._account_verified = bool(self._account_id)
            self._runtime_state = "ready"
            self._runtime_recovery_code = ""
            self._connected = True
            self._start_quote_forwarder()
            log.info(
                "IB connected host=%s port=%s client_id=%s accounts=%s selected=%s",
                self._host,
                self._port,
                self._client_id,
                len(self._managed_accounts),
                self._account_id or "(validation-only)",
            )
            return True
        except asyncio.TimeoutError:
            detail = app.connection_error.message if app.connection_error else "IB API handshake timed out"
            code = "IB_CLIENT_ID_IN_USE" if app.connection_error and app.connection_error.code == "326" else "IB_API_HANDSHAKE_TIMEOUT"
            self.set_connection_error(code, detail, retryable=True)
        except IBRequestError as exc:
            retryable = exc.code not in {"IB_ACCOUNT_NOT_MANAGED", "IB_CONFIG_INVALID"}
            self.set_connection_error(exc.code, exc.message, retryable=retryable)
        except Exception as exc:
            message = str(exc) or "Unable to connect to IB Gateway"
            code = "IB_CLIENT_ID_IN_USE" if "client id" in message.lower() else "IB_GATEWAY_UNREACHABLE"
            self.set_connection_error(code, message, retryable=True)

        await self.disconnect()
        return False

    async def disconnect(self) -> None:
        self._lot_scope, self._lot_results = None, {}
        self._gross_anchor_scope = self._gross_anchor_until = self._gross_sale_scope = None
        self._gross_anchor_positions.clear()
        self._gross_live_sales.clear()
        self._gross_buy_revisions.clear()
        self._gross_priced_fills.clear()
        self._gross_sale_overflow = False
        reset_gross = getattr(self._gross_flex, 'reset', None)
        if callable(reset_gross):
            reset_gross()
        await self.stop_account_events()
        quote_task = self._quote_task
        self._quote_task = None
        if quote_task and not quote_task.done():
            quote_task.cancel()
            try:
                await quote_task
            except (asyncio.CancelledError, Exception):
                pass

        app = self._ib_app
        thread = self._ib_thread
        self._ib_app = None
        self._ib_thread = None
        if app:
            mark_intentional = getattr(app, "mark_intentional_disconnect", None)
            if callable(mark_intentional):
                mark_intentional()
            for symbol in list(getattr(app, "_symbol_req_id", {}).keys()):
                app.unsubscribe_market_data(symbol)
            try:
                app.disconnect()
            except Exception:
                pass
        if thread and thread.is_alive() and thread is not threading.current_thread():
            await asyncio.to_thread(thread.join, 2.0)

        self._connected = False
        self._runtime_state = "disconnected"
        self._runtime_recovery_code = ""
        self._account_verified = False
        self._managed_accounts = []
        self._contract_cache.clear()
        self._contract_routes.clear()
        self._order_event_queue = None
        self._position_event_queue = None

    async def start_account_events(self) -> None:
        if self._runtime_state != "ready" or not self._connected or not self._account_id:
            return
        if self._order_event_queue is not None and (
            self._order_event_task is None or self._order_event_task.done()
        ):
            self._order_event_task = asyncio.create_task(
                self._forward_order_events(),
                name="ib-order-events",
            )
        if self._position_event_queue is not None and (
            self._position_event_task is None or self._position_event_task.done()
        ):
            self._position_event_task = asyncio.create_task(
                self._forward_position_events(),
                name="ib-position-events",
            )
        start_updates = getattr(self._ib_app, "start_account_updates", None)
        if callable(start_updates):
            start_updates(self._account_id)
        source = self._gross_flex
        if (source is not None and self._verified_activity_source(self._ib_app) is not None
                and (self._gross_warm_task is None or self._gross_warm_task.done())):
            generation, account = self._connection_generation, self._account_id
            day = datetime.now(NY_TZ).date()

            def active() -> bool:
                return (generation == self._connection_generation and account == self._account_id
                        and self._connected and self._runtime_state == "ready" and not self._trade_activity
                        and day == datetime.now(NY_TZ).date())

            self._gross_warm_task = asyncio.create_task(
                source.warm_history(account, day, active), name="ib-profit-history",
            )

    async def stop_account_events(self) -> None:
        stop_updates = getattr(self._ib_app, "stop_account_updates", None)
        if callable(stop_updates):
            stop_updates()
        tasks = [self._order_event_task, self._position_event_task, self._gross_warm_task]
        self._order_event_task = None
        self._position_event_task = None
        self._gross_warm_task = None
        for task in tasks:
            if task and not task.done():
                task.cancel()
        for task in tasks:
            if not task:
                continue
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _forward_order_events(self) -> None:
        queue = self._order_event_queue
        while queue is not None and self._ib_app is not None:
            event = await queue.get()
            order_id = int(event.get("order_id") or 0)
            item = self._ib_app.known_orders.get(order_id) if self._ib_app else None
            if not self._is_owned_order(item):
                continue
            order = item.get("order")
            contract = item.get("contract")
            filled = _to_float(item.get("filled"))
            remaining = _to_float(item.get("remaining"))
            status = _normalize_status(item.get("status"), filled, remaining)
            symbol = str(getattr(contract, "symbol", "") or "").upper()
            self._on_order_event({
                "order_id": str(order_id),
                "symbol": symbol,
                "status": status,
                "filled_qty": filled,
                "remaining_qty": remaining,
                "avg_fill_price": _to_float(item.get("avg_fill_price")),
                "status_message": str(item.get("reject_reason") or ""),
                "can_cancel": status in _LIVE_STATUSES,
                "updated_at": str(item.get("updated_at") or _iso_now()),
                "action": _action_from_order_ref(getattr(order, "orderRef", "")),
                "gross_refresh_only": True,
                **({"_profit_owner": owner} if (owner := ib_order_owner(getattr(order, "orderRef", ""))) is not None else {}),
            })

    async def _forward_position_events(self) -> None:
        queue = self._position_event_queue
        while queue is not None and self._ib_app is not None:
            events = [await queue.get()]
            gross_symbols = self._observe_gross_execution(events[0])
            deadline = asyncio.get_running_loop().time() + _POSITION_EVENT_COALESCE_SECONDS
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=remaining)
                    events.append(event)
                    gross_symbols.update(self._observe_gross_execution(event))
                except asyncio.TimeoutError:
                    break
            account_events = [
                event for event in events
                if str(event.get("account_id") or "") == self._account_id
            ]
            if not account_events:
                continue
            latest = account_events[-1]
            symbols = {
                str(event.get("symbol") or "").upper()
                for event in account_events
                if str(event.get("symbol") or "").strip()
            }
            order_ids = {
                str(event.get("order_id") or "")
                for event in account_events
                if str(event.get("order_id") or "").strip()
            }
            self._on_position_event({
                "reason": "execution" if any(
                    event.get("reason") == "execution" for event in account_events
                ) else "portfolio",
                "symbol": next(iter(symbols)) if len(symbols) == 1 else "",
                "order_id": next(iter(order_ids)) if len(order_ids) == 1 else "",
                "updated_at": str(latest.get("updated_at") or _iso_now()),
                **({"gross_symbols": sorted(gross_symbols)} if gross_symbols else {}),
                **({"_profit_owner": self._gross_trader_id} if gross_symbols and self._gross_trader_id is not None else {}),
            })

    def _observe_gross_execution(self, event: dict) -> set[str]:
        if str(event.get("account_id") or "") != self._account_id:
            return set()
        execution = event.get("_gross_execution")
        identity = getattr(execution, "execId", "")
        if not identity:
            return set()
        self._gross_event_scope()
        key, revision = _canonical_ib_execution_key(identity, 0)
        prior_sale = self._gross_live_sales.get(key)
        prior_buy = self._gross_buy_revisions.get(key)
        prior = prior_sale or prior_buy
        if prior and revision <= prior[0]:
            return set()
        reference = getattr(execution, "orderRef", "")
        side = str(getattr(execution, "side", "")).upper()
        owned = getattr(execution, "clientId", None) == self._client_id
        if self._gross_trader_id is not None:
            tag = ib_order_owner(reference)
            owned = tag == self._gross_trader_id or (tag is None and owned and self._gross_legacy_exclusive)
        code = ib_order_action_code(reference)
        is_sale = owned and code == "STC" and side in {"SELL", "SLD"}
        is_buy = owned and code == "BTO" and side in {"BUY", "BOT"}
        symbol = str(event.get("symbol") or "").strip().upper()
        if prior_sale or is_sale:
            source = self._activity_source
            stamp, _ = _parse_activity_execution_time(
                str(getattr(execution, "time", "") or "").strip(), source.execution_zone if source else None)
            if prior_sale or (stamp is not None and stamp.astimezone(NY_TZ).date() == self._gross_sale_scope[2]):
                return set(self._remember_gross_revision(self._gross_live_sales, key, revision, symbol))
        # An ordinary new buy cannot realize a profit; a replacement buy can
        # change the acquisition price even if the order status is unchanged.
        if prior_buy or (is_buy and revision > 1):
            affected = self._remember_gross_revision(self._gross_buy_revisions, key, revision, symbol)
            return {s for s in affected if s in self._gross_priced_fills or any(
                s in symbols for _, symbols in self._gross_live_sales.values()
            )}
        return set()

    async def is_connected(self) -> bool:
        app = self._ib_app
        closed_event = getattr(app, "closed_event", None) if app else None
        closed = bool(closed_event and closed_event.is_set())
        transport_connected = bool(app and app.isConnected() and not closed)
        connected = bool(
            self._runtime_state == "ready"
            and self._connected
            and transport_connected
        )
        if not connected:
            self._connected = False
            if self._runtime_state == "ready" and not transport_connected:
                self._transition_runtime_state(
                    "reconnect_required",
                    code="IB_CONNECTION_CLOSED",
                    message="IB Gateway transport connection is unavailable",
                )
        return connected

    def effective_capabilities(self) -> dict[str, bool]:
        capabilities = dict(self.capabilities())
        if self._runtime_state in {"connecting", "degraded_waiting", "restoring", "reconnect_required"}:
            for key in ("quotes", "orders", "cancel_order", "positions", "order_query", "account_activity", "realized_gross"):
                capabilities[key] = False
            return capabilities
        account_ready = bool(self._account_id and self._account_verified)
        if not account_ready:
            capabilities["orders"] = False
            capabilities["cancel_order"] = False
            capabilities["positions"] = False
            capabilities["order_query"] = False
            capabilities["account_activity"] = False
            capabilities["realized_gross"] = False
        return capabilities

    def status_detail(self) -> dict[str, Any]:
        return {
            "runtime_state": self._runtime_state,
            "gateway": {"host": self._host, "port": self._port, "client_id": self._client_id},
            "account": {
                "account_id": self._account_id,
                "configured": bool(self._account_id),
                "managed": bool(self._account_verified),
            },
            "managed_account_count": len(self._managed_accounts),
            "order_options": {
                "default_route": "SMART",
                "routes": list(IB_ROUTE_CANDIDATES),
                "route_editable": True,
                "hidden_order": True,
                "supported_tifs": list(self.supported_tifs()),
            },
        }

    def _default_routes(self) -> list[str]:
        return list(IB_ROUTE_CANDIDATES)

    async def get_symbol_order_options(self, symbol: str) -> dict[str, Any]:
        normalized = str(symbol or "").strip().upper()
        await self._resolve_stock_contract(normalized)
        return {
            "symbol": normalized,
            "default_route": "SMART",
            "routes": list(self._contract_routes.get(normalized) or ["SMART"]),
            "route_editable": True,
            "hidden_order": True,
            "routes_validated": True,
            "supported_tifs": list(self.supported_tifs()),
        }

    def _require_app(self, require_account: bool = False, *, allow_recovering: bool = False) -> Any:
        app = self._ib_app
        allowed_states = {"ready", "restoring"} if allow_recovering else {"ready"}
        closed_event = getattr(app, "closed_event", None) if app else None
        closed = bool(closed_event and closed_event.is_set())
        if self._runtime_state not in allowed_states or not app or not app.isConnected() or closed:
            raise RuntimeError("Unable to connect to IB Gateway")
        if require_account and not self._account_verified:
            raise RuntimeError("IB account is not selected or managed by this Gateway")
        return app

    async def get_accounts(self) -> list[dict]:
        app = self._require_app(require_account=False)
        accounts = list(app.managed_accounts or self._managed_accounts)
        return [{"account_id": account_id} for account_id in accounts]

    async def get_account_summary(self, account_id: str = "") -> dict:
        app = self._require_app(require_account=False)
        selected = str(account_id or self._account_id or "").strip()
        if not selected:
            raise ValueError("account_id is required")
        if selected not in self._managed_accounts:
            raise ValueError("account_id is not managed by this IB Gateway")
        summaries = await app.request_account_summary()
        return {"account_id": selected, "values": summaries.get(selected, {})}

    @staticmethod
    def _stock_contract(symbol: str) -> Any:
        if not _IB_AVAILABLE:
            raise RuntimeError("ibapi is not installed")
        contract = Contract()
        contract.symbol = symbol
        contract.secType = "STK"
        contract.exchange = "SMART"
        contract.currency = "USD"
        return contract

    async def _resolve_stock_contract(self, symbol: str, *, allow_recovering: bool = False) -> Any:
        app = self._require_app(require_account=False, allow_recovering=allow_recovering)
        normalized = str(symbol or "").strip().upper()
        if not normalized:
            raise ValueError("symbol is required")
        if normalized in self._contract_cache:
            return self._contract_cache[normalized]
        details = await app.request_contract_details(self._stock_contract(normalized))
        stock_details = [
            item
            for item in details
            if str(getattr(getattr(item, "contract", None), "secType", "")).upper() == "STK"
            and str(getattr(getattr(item, "contract", None), "currency", "")).upper() == "USD"
        ]
        if not stock_details:
            raise IBRequestError("IB_CONTRACT_NOT_FOUND", f"US stock contract not found: {normalized}")
        unique = {}
        routes: list[str] = ["SMART"]
        for item in stock_details:
            contract = item.contract
            key = int(getattr(contract, "conId", 0) or 0) or repr(contract)
            unique[key] = contract
            valid_exchanges = str(getattr(item, "validExchanges", "") or "")
            for route in valid_exchanges.split(","):
                normalized_route = route.strip().upper()
                if normalized_route and normalized_route not in routes:
                    routes.append(normalized_route)
        if len(unique) != 1:
            raise IBRequestError("IB_CONTRACT_AMBIGUOUS", f"US stock symbol is ambiguous: {normalized}")
        contract = next(iter(unique.values()))
        self._contract_cache[normalized] = contract
        self._contract_routes[normalized] = routes
        return contract

    def _contract_for_route(self, contract: Any, route: str) -> Any:
        selected = str(route or "SMART").strip().upper() or "SMART"
        if selected in {"DEFAULT", "SMART"}:
            return contract
        routed = Contract()
        routed.symbol = getattr(contract, "symbol", "")
        routed.secType = getattr(contract, "secType", "STK")
        routed.currency = getattr(contract, "currency", "USD")
        routed.exchange = selected
        routed.primaryExchange = str(getattr(contract, "primaryExchange", "") or "")
        routed.conId = int(getattr(contract, "conId", 0) or 0)
        return routed

    async def subscribe_quotes(self, symbols: list[str]) -> None:
        app = self._require_app(require_account=False)
        for symbol in symbols or []:
            normalized = str(symbol or "").strip().upper()
            if not normalized:
                continue
            contract = await self._resolve_stock_contract(normalized)
            await app.subscribe_market_data(normalized, contract)

    async def refresh_quote(
        self,
        symbol: str,
        price_source: str,
        timeout: float = 5.0,
    ) -> dict:
        app = self._require_app(require_account=False)
        normalized = str(symbol or "").strip().upper()
        contract = await self._resolve_stock_contract(normalized)
        return await app.request_quote_snapshot(
            normalized,
            contract,
            price_source,
            timeout=timeout,
        )

    async def restore_quote_subscriptions(self, symbols: list[str]) -> None:
        app = self._require_app(require_account=False, allow_recovering=True)
        for symbol in symbols or []:
            normalized = str(symbol or "").strip().upper()
            if not normalized:
                continue
            contract = await self._resolve_stock_contract(
                normalized,
                allow_recovering=True,
            )
            await app.subscribe_market_data(normalized, contract)

    async def prepare_runtime_recovery(self, *, data_lost: bool) -> bool:
        async with self._recovery_lock:
            if self._runtime_state != "restoring":
                return False
            app = self._require_app(require_account=False, allow_recovering=True)
            accounts = await app.revalidate_session()
            self._managed_accounts = list(accounts)
            if not self._managed_accounts:
                raise IBRequestError(
                    "IB_NO_MANAGED_ACCOUNTS",
                    "IB Gateway returned no managed accounts after recovery",
                )
            if self._account_id and self._account_id not in self._managed_accounts:
                raise IBRequestError(
                    "IB_ACCOUNT_NOT_MANAGED",
                    "Configured account is no longer managed after IB recovery",
                )
            self._account_verified = bool(self._account_id)
            if data_lost:
                app.reset_lost_market_data_subscriptions()
                if self._account_id:
                    app.restart_account_updates(self._account_id)
            if self._account_id:
                async with self._orders_lock:
                    await app.request_open_orders()
            return True

    def complete_runtime_recovery(self) -> bool:
        app = self._ib_app
        closed_event = getattr(app, "closed_event", None) if app else None
        closed = bool(closed_event and closed_event.is_set())
        if self._runtime_state != "restoring" or not app or not app.isConnected() or closed:
            return False
        self._runtime_state = "ready"
        self._runtime_recovery_code = ""
        self._connected = True
        self.clear_connection_error()
        return True

    def mark_runtime_reconnect_required(self, code: str, message: str) -> None:
        self._transition_runtime_state(
            "reconnect_required",
            code=code,
            message=message,
            publish=False,
        )

    async def unsubscribe_quotes(self, symbols: list[str]) -> None:
        app = self._ib_app
        if not app:
            return
        for symbol in symbols or []:
            normalized = str(symbol or "").strip().upper()
            if normalized:
                app.unsubscribe_market_data(normalized)

    async def collect_finance_report(self, trade_date: str, timeout: float = 12.0) -> dict:
        """Run low-priority, request-id-scoped IB reads on the existing API session."""
        if (
            self._finance_lock.locked()
            or self._orders_lock.locked()
            or self._positions_lock.locked()
            or self._order_id_lock.locked()
            or self._trade_activity
        ):
            raise FinanceCollectionSkipped("FINANCE_BUSY", "IB trading or account read is in progress")
        try:
            await asyncio.wait_for(self._finance_lock.acquire(), timeout=0.05)
        except asyncio.TimeoutError as exc:
            raise FinanceCollectionSkipped("FINANCE_BUSY", "IB finance read lock unavailable") from exc

        try:
            try:
                requested_date = date.fromisoformat(str(trade_date or ""))
            except ValueError as exc:
                raise ValueError("trade_date must use YYYY-MM-DD") from exc
            try:
                app = self._require_app(require_account=True)
            except RuntimeError as exc:
                raise FinanceCollectionSkipped("BROKER_NOT_READY", str(exc)) from exc
            generation = self._connection_generation
            account_id = self._account_id

            from zoneinfo import ZoneInfo

            current_date = datetime.now(ZoneInfo("America/New_York")).date()
            include_current_balances = requested_date == current_date
            # Ask for the complete Gateway-visible execution set, then apply
            # the broker execution date locally. This avoids TWS-timezone
            # ambiguity in ExecutionFilter.time and includes overnight fills.
            start_time = ""

            def ensure_trade_idle() -> None:
                if self._trade_activity:
                    raise FinanceCollectionSkipped(
                        "FINANCE_PREEMPTED",
                        "IB trade request preempted finance collection",
                    )

            async def collect() -> tuple[dict[str, dict], list[dict]]:
                ensure_trade_idle()
                executions = await app.request_finance_executions(
                    account_id,
                    start_time,
                    timeout=min(8.0, max(2.0, float(timeout))),
                )
                ensure_trade_idle()
                if include_current_balances:
                    summary = await app.request_account_summary(
                        timeout=min(8.0, max(2.0, float(timeout))),
                    )
                    ensure_trade_idle()
                    return summary, executions
                return {}, executions

            try:
                summary, executions = await asyncio.wait_for(
                    collect(),
                    timeout=max(2.0, float(timeout)),
                )
            except asyncio.TimeoutError as exc:
                raise FinanceCollectionSkipped("FINANCE_TIMEOUT", "IB finance read timed out") from exc

            if (
                self._ib_app is not app
                or self._connection_generation != generation
                or self._runtime_state != "ready"
                or not self._connected
            ):
                raise FinanceCollectionSkipped("BROKER_CHANGED", "IB connection changed during finance read")
            return _build_ib_finance_report(
                account_id=account_id,
                trade_date=requested_date,
                summary=summary,
                executions=executions,
                include_current_balances=include_current_balances,
            )
        finally:
            self._finance_lock.release()

    async def get_positions(self, filters: dict | None = None) -> list[dict]:
        # Share only an in-flight read. Completed snapshots are not cached in
        # TS, and one cancelled Client waiter cannot cancel another's read.
        task = self._position_query_task
        if (task is None or task.done()
                or self._position_query_generation != self._connection_generation):
            task = asyncio.create_task(self._query_positions(), name="ib-position-query")
            self._position_query_task = task
            self._position_query_generation = self._connection_generation
            task.add_done_callback(self._release_position_query)
        snapshot = await asyncio.shield(task)
        result = snapshot
        if filters and filters.get("symbols"):
            allowed = {str(symbol).strip().upper() for symbol in filters["symbols"]}
            result = [item for item in result if item["symbol"] in allowed]
        return _PositionSnapshot(
            [dict(item) for item in result], observed_at=snapshot.observed_at,
            quantities=snapshot.quantities, completed_at=snapshot.completed_at,
        )

    def _release_position_query(self, task: asyncio.Task) -> None:
        if self._position_query_task is task:
            self._position_query_task = None
        if not task.cancelled():
            task.exception()  # Retrieve failures even if every Client waiter left.

    async def _query_positions(self) -> list[dict]:
        app = self._require_app(require_account=True)
        account = self._account_id
        generation = self._connection_generation
        async with self._positions_lock:
            observed_at = _iso_now()
            positions = await app.request_positions()
            completed_at = datetime.now(timezone.utc)
            read_portfolio = getattr(app, "get_cached_portfolio", None)
            try:
                portfolio = read_portfolio(account) if callable(read_portfolio) else {}
                if not isinstance(portfolio, dict):
                    portfolio = {}
            except (RuntimeError, TypeError, ValueError) as exc:
                log.warning("IB portfolio cache unavailable: %s", exc)
                portfolio = {}

        if (self._ib_app is not app or self._account_id != account
                or self._connection_generation != generation or not self._connected):
            raise RuntimeError('IB connection changed during position query')

        portfolio_by_symbol = {
            str(getattr(item.get("contract"), "symbol", "")).upper(): item
            for item in portfolio.values()
            if item.get("contract") is not None
            and str(item.get("account") or self._account_id) == self._account_id
        }
        result = []
        result_symbols = set()
        quantities: dict[int, Decimal] = {}
        quantities_valid = True
        for item in positions:
            contract = item["contract"]
            if item["account"] != self._account_id:
                continue
            if str(getattr(contract, "secType", "")).upper() != "STK":
                continue
            if str(getattr(contract, "currency", "")).upper() != "USD":
                continue
            symbol = str(getattr(contract, "symbol", "")).upper()
            quantity = _finance_number(item.get("position"))
            if not symbol or quantity is None:
                raise ValueError("IB position identity or quantity is invalid")
            contract_id = getattr(contract, "conId", None)
            exact_quantity = _gross_decimal(item.get("position"))
            if type(contract_id) is int and contract_id > 0 and exact_quantity is not None and contract_id not in quantities:
                quantities[contract_id] = exact_quantity
            else:
                quantities_valid = False
            enriched = portfolio_by_symbol.get(symbol, {})
            realized = _finance_number(enriched.get("realized_pnl"))
            average_cost = _to_float(enriched.get("average_cost"), _to_float(item["average_cost"]))
            result.append(
                {
                    "symbol": symbol,
                    "quantity": quantity,
                    "direction": "Long" if quantity >= 0 else "Short",
                    "average_open_price": average_cost,
                    "close_price": _to_float(enriched.get("market_price")),
                    "unrealized": _finance_number(enriched.get("unrealized_pnl")),
                    "realized_today": realized,
                }
            )
            result_symbols.add(symbol)

        for item in portfolio.values():
            contract = item.get("contract")
            if contract is None:
                continue
            if str(item.get("account") or self._account_id) != self._account_id:
                continue
            if str(getattr(contract, "secType", "")).upper() != "STK":
                continue
            if str(getattr(contract, "currency", "")).upper() != "USD":
                continue
            symbol = str(getattr(contract, "symbol", "")).upper()
            if not symbol or symbol in result_symbols or _finance_number(item.get("position")) != 0:
                continue
            realized = _finance_number(item.get("realized_pnl"))
            if realized is None:
                continue
            result.append(
                {
                    "symbol": symbol,
                    "quantity": 0.0,
                    "direction": "Long",
                    "average_open_price": _to_float(item.get("average_cost")),
                    "close_price": _to_float(item.get("market_price")),
                    "unrealized": _finance_number(item.get("unrealized_pnl")),
                    "realized_today": realized,
                }
            )
            result_symbols.add(symbol)

        if (self._ib_app is not app or self._account_id != account
                or self._connection_generation != generation or not self._connected):
            raise RuntimeError('IB connection changed during position query')

        day = completed_at.astimezone(NY_TZ).date()
        anchor_scope = (account, generation, day)
        if (quantities_valid and self._gross_anchor_scope != anchor_scope and len(quantities) <= 50000
                and datetime.fromisoformat(observed_at).astimezone(NY_TZ).date() == day):
            self._gross_anchor_scope = anchor_scope
            self._gross_anchor_until = completed_at
            self._gross_anchor_positions = dict(quantities)
        return _PositionSnapshot(result, observed_at=observed_at, completed_at=completed_at,
                                 quantities=quantities if quantities_valid else None)

    def _verified_activity_source(self, app: Any) -> _ActivitySource | None:
        source = self._activity_source
        if source is None or (
            source.account, source.host, source.port, source.sdk_version
        ) != (self._account_id, self._host, self._port, _IB_SDK_VERSION):
            return None
        server_version = getattr(app, "serverVersion", None)
        if not callable(server_version) or server_version() != source.server_version:
            return None
        return source

    def _gross_event_scope(self) -> None:
        scope = (self._account_id, self._connection_generation, datetime.now(NY_TZ).date())
        if self._gross_sale_scope != scope:
            self._gross_live_sales.clear()
            self._gross_buy_revisions.clear()
            self._gross_priced_fills.clear()
            self._gross_sale_overflow = False
            self._gross_sale_scope = scope

    def _remember_gross_revision(
        self, records: dict[str, tuple[int, frozenset[str]]], key: str, revision: int, symbol: str,
    ) -> frozenset[str]:
        previous, symbols = records.get(key, (-1, frozenset()))
        if revision <= previous:
            return symbols
        affected = symbols | {symbol} if symbol else symbols
        if (key not in records and len(records) >= 50000) or len(affected) > 16:
            self._gross_sale_overflow = True
            return affected
        records[key] = revision, affected
        return affected

    def _unconfirmed_gross_executions(
        self, fills: list[GrossFill], sold_symbols: set[str],
    ) -> tuple[set[str], set[str]]:
        # See corrected executions outside today when the verified source can
        # supply them, including a sale explicitly moved to an earlier day.
        latest = dict(_canonical_ib_execution_key(f.exec_id, 0) for f in fills)
        pending = set()
        confirmed = set()
        for key, (revision, symbols) in self._gross_live_sales.items():
            if latest.get(key, -1) >= revision:
                confirmed.update(symbols)
            else:
                pending.update(symbols)
        for key, (revision, symbols) in self._gross_buy_revisions.items():
            if revision > 1 and latest.get(key, -1) < revision:
                pending.update(symbols & sold_symbols)
        return pending, confirmed - pending

    async def get_realized_gross(self, trade_date: str, *, trader_id: int | None = None,
                                 trader_since: datetime | None = None, legacy_exclusive: bool = False) -> dict | None:
        if self._trade_activity or self._gross_lock.locked():
            return {"by_symbol": {}, "complete": False, "scope_complete": False, "status": "pending"}
        app = self._require_app(require_account=True)
        source = self._verified_activity_source(app)
        if source is None:
            return None
        day = date.fromisoformat(trade_date)
        midnight = datetime.combine(day, datetime.min.time(), NY_TZ).astimezone(timezone.utc)
        account, generation = self._account_id, self._connection_generation

        def current() -> bool:
            return (self._ib_app is app and self._account_id == account and self._connected
                    and self._connection_generation == generation and self._runtime_state == "ready"
                    and not self._trade_activity and datetime.now(NY_TZ).date() == day)

        async with self._gross_lock:
            if (self._gross_trader_id, self._gross_legacy_exclusive) != (trader_id, legacy_exclusive):
                self._gross_trader_id = trader_id
                self._gross_legacy_exclusive = legacy_exclusive
                self._gross_sale_scope = None
            async def read_report():
                try:
                    return await self._gross_flex.get_report(account, day)
                except (ValueError, TimeoutError, OSError):
                    return None

            report = None
            self._gross_event_scope()
            # Start the known fallback alongside positions to preserve the service
            # deadline on repeat reads. A first read without sales needs neither report.
            report_started = trader_id is None and self._gross_flex is not None and bool(self._gross_live_sales)
            if report_started:
                tasks = [asyncio.create_task(self.get_positions()), asyncio.create_task(read_report())]
                try:
                    positions, report = await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
            else:
                positions = await self.get_positions()
            if not current() or positions.quantities is None or positions.completed_at is None:
                return None
            observed = datetime.fromisoformat(positions.observed_at)
            if observed.astimezone(NY_TZ).date() != day:
                return None
            started = datetime.now(timezone.utc)
            items = await app.request_gross_executions(account, prior_days=source.prior_days, timeout=4.0)
            finished = datetime.now(timezone.utc)
            if not current() or not isinstance(items, list) or not source.covers(day, started, finished):
                return None
            history_start = source.history_start(finished)
            facts = _ib_gross_fills(items, account, self._client_id, history_start,
                                    source.execution_zone, midnight, trader_id=trader_id,
                                    trader_since=trader_since, legacy_exclusive=legacy_exclusive)
            if facts is None:
                return None
            fills, invalid, visible, scope_complete = facts
            anchor_scope = (account, generation, day)
            by_contract: dict[int, list[GrossFill]] = {}
            sales: dict[str, set[GrossFill]] = {}
            self._gross_event_scope()
            for fill in fills:
                by_contract.setdefault(fill.contract_id, []).append(fill)
                if fill.owned and fill.time >= midnight and (fill.side == "sell" or fill.short_action):
                    sales.setdefault(fill.symbol, set()).add(fill)
            if trader_id is None and sales and self._gross_flex is not None and not report_started:
                report = await read_report()
                if not current():
                    return None
            cost_facts: dict[str, set[GrossFill]] = {symbol: set(closing) for symbol, closing in sales.items()}
            last_sale = {symbol: max(f.time for f in closing) for symbol, closing in sales.items()}
            for fill in fills:
                if (fill.owned and fill.side == "buy" and fill.symbol in last_sale
                        and fill.time <= last_sale[fill.symbol]):
                    cost_facts[fill.symbol].add(fill)
            by_symbol: dict[str, Decimal | None] = dict.fromkeys(invalid & visible)
            reasons = dict.fromkeys(by_symbol, "conflict")
            unresolved = []
            amounts = {}
            for cid, history in by_contract.items():
                if not any(f.owned and f.time >= midnight for f in history):
                    continue
                symbol = history[0].symbol
                ending = positions.quantities.get(cid, Decimal(0))
                symbols = {f.symbol for f in history}
                if symbols & invalid or len(symbols) != 1 or any(
                        f.time >= observed.replace(microsecond=0) for f in history):
                    # A fill may have arrived after the position snapshot started.
                    by_symbol.update(dict.fromkeys(symbols & visible))
                    reason = "conflict" if symbols & invalid or len(symbols) != 1 else "pending"
                    for name in symbols & visible:
                        reasons.setdefault(name, reason)
                    continue
                today = [f for f in history if f.time >= midnight]
                if trader_id is not None and any(f.unknown_owner and f.side == "sell" for f in today):
                    by_symbol[symbol] = None
                    reasons[symbol] = "conflict"
                    continue
                if not any(f.owned and (f.side == "sell" or f.short_action) for f in today):
                    amounts[cid] = Decimal(0)
                    continue
                movement = getattr(self._gross_flex, 'has_reported_adjustment', None)
                if ((callable(movement) and movement(account, day, cid))
                        or (report is not None and not flex_no_reported_adjustment(report, account, day, day, cid))):
                    by_symbol[symbol] = None
                    reasons[symbol] = "conflict"
                    continue
                amounts[cid] = None
                if trader_id is not None:
                    flat = (self._gross_anchor_until if self._gross_anchor_scope == anchor_scope
                            and not self._gross_anchor_positions.get(cid) else None)
                    lifetime = (trader_since is not None and trader_since.utcoffset() is not None
                                and history_start <= trader_since <= finished)
                    amounts[cid] = _personal_stock_gross(history, ending, midnight, flat, lifetime)
                    if amounts[cid] is not None:
                        continue
                if self._gross_flex is not None:
                    observed_flat = (self._gross_anchor_scope == anchor_scope and self._gross_anchor_until is not None
                                     and not self._gross_anchor_positions.get(cid)
                                     and all(f.time > self._gross_anchor_until for f in today))
                    unresolved.append((cid, history, ending, observed_flat))
            if trader_id is not None and unresolved and self._gross_flex is not None:
                report = await read_report()
            checked = {}
            if unresolved and report is not None and current():
                historical_owner = legacy_order_owner("IB", account, None, finished) if trader_id is not None else None
                start = source.history_start(finished)
                version = getattr(self._gross_flex, "report_version", lambda _: None)
                scope = (account, day, generation, trader_id, start, source.flex_positions_at_et_midnight, version(report))
                # The bounded worklist only reuses answers from precisely the same
                # executions, position and report. A correction invalidates its result.
                reusable = scope[-1] is not None and len(unresolved) <= 4096 and sum(
                    len(history) for _, history, _, _ in unresolved) <= 50000
                previous = self._lot_results if reusable and self._lot_scope == scope else {}
                def reconcile():
                    results = {}
                    deadline = time.monotonic() + _LOT_RECONCILE_SECONDS
                    attempted = False
                    for cid, history, ending, observed_flat in unresolved:
                        key = (ending, observed_flat, frozenset(history)) if reusable else None
                        cached = previous.get(cid)
                        if cached is not None and cached[0] == key:
                            results[cid] = cached
                        elif not attempted or time.monotonic() < deadline:
                            attempted = True
                            own_lots = (trader_id is not None and all(f.owned for f in history)
                                        and flex_references_agree(report, account, cid, trader_id,
                                                                  exclusive=historical_owner == trader_id or legacy_exclusive))
                            value = None
                            if trader_id is not None:
                                extra = flex_personal_history(report, account, cid, history[0].symbol,
                                                              trader_id, start, history)
                                if extra is not None:
                                    first, combined = extra
                                    keys = [_canonical_ib_execution_key(f.exec_id, 0)[0] for f in combined]
                                    if len(keys) == len(set(keys)):
                                        lifetime = (trader_since is not None and trader_since.utcoffset() is not None
                                                    and first <= trader_since <= finished)
                                        value = _personal_stock_gross(combined, ending, midnight, None, lifetime)
                            if value is None and (trader_id is None or own_lots):
                                value = _reported_stock_gross(
                                    report, account, day, midnight, cid, history, ending, start,
                                    positions_at_et_midnight=source.flex_positions_at_et_midnight,
                                    observed_flat=observed_flat,
                                )
                            results[cid] = (key, value)
                    return results
                checked = await asyncio.to_thread(reconcile)
                if not current() or (callable(getattr(self._gross_flex, "report_version", None))
                                     and (scope[-1] is None or version(report) != scope[-1])):
                    return None
                self._lot_scope, self._lot_results = scope, checked if reusable else {}
                amounts.update((cid, entry[1]) for cid, entry in checked.items())
            else:
                self._lot_scope, self._lot_results = None, {}
            if not current():
                return None
            missing_status = getattr(self._gross_flex, "missing_status", None)
            missing = missing_status(account, day) if callable(missing_status) else "unavailable"
            for cid, amount in amounts.items():
                symbol = by_contract[cid][0].symbol
                previous = by_symbol.get(symbol, Decimal(0))
                by_symbol[symbol] = previous + amount if previous is not None and amount is not None else None
                if amount is None:
                    deferred = report is not None and cid not in checked and self._gross_flex is not None
                    reasons.setdefault(symbol, "pending" if deferred else missing)
            for symbol, closing in sales.items():
                for fill in closing:
                    if fill.side == "sell":
                        key, revision = _canonical_ib_execution_key(fill.exec_id, 0)
                        self._remember_gross_revision(self._gross_live_sales, key, revision, symbol)
            for fill in fills:
                if fill.owned and fill.side == "buy" and fill.symbol in sales:
                    key, revision = _canonical_ib_execution_key(fill.exec_id, 0)
                    self._remember_gross_revision(self._gross_buy_revisions, key, revision, fill.symbol)
            if self._gross_sale_scope != anchor_scope or self._gross_sale_overflow:
                return {"by_symbol": {}, "scope_complete": False, "complete": False, "status": "conflict"}
            pending, confirmed = self._unconfirmed_gross_executions(fills, set(sales) | self._gross_priced_fills.keys())
            for symbol in pending:
                by_symbol[symbol] = None
                reasons[symbol] = "conflict"
            if scope_complete:
                for symbol in confirmed - invalid:
                    by_symbol.setdefault(symbol, Decimal(0))
            for symbol, amount in by_symbol.items():
                present = cost_facts.get(symbol)
                if amount is None:
                    # A missed push must not let changed executions keep the
                    # prior profit during the Client's transient-error grace.
                    if present and present != self._gross_priced_fills.get(symbol):
                        reasons[symbol] = "conflict"
                elif present:
                    self._gross_priced_fills[symbol] = frozenset(present)
                else:
                    self._gross_priced_fills.pop(symbol, None)
            result = {"by_symbol": by_symbol, "scope_complete": scope_complete,
                      "complete": scope_complete and all(amount is not None for amount in by_symbol.values())}
            if reasons:
                result["by_symbol_status"] = reasons
            return result

    async def get_account_activity(self, trade_date: str = "") -> dict:
        """Return the current Gateway snapshot without persisting execution data."""
        requested_date = date.fromisoformat(trade_date) if trade_date else datetime.now(NY_TZ).date()
        day = requested_date.isoformat()
        account = self._account_id
        generation = self._connection_generation
        app = self._ib_app
        if not account:
            raise RuntimeError("Account activity requires a bound account")

        def unchanged() -> bool:
            return (self._ib_app is app and self._account_id == account
                and self._connection_generation == generation
                and self._runtime_state == "ready" and self._connected)

        def response(
            quality: str,
            *,
            note: str,
            observed_activity: list[dict] | None = None,
            retryable: bool = False,
            observed_at: str = "",
            scope_verified: bool = False,
            range_verified: bool = False,
        ) -> dict:
            observed_at = observed_at or _iso_now()
            activity = observed_activity or []
            trusted = quality == "complete"
            coverage = {
                "state": quality,
                "source": "IB.reqExecutions",
                "account_scope_verified": scope_verified,
                "time_range_verified": range_verified,
                "note": note,
            }
            return {
                "trade_date": day,
                "account_scope": hashlib.sha256(account.encode("utf-8")).hexdigest()[:16],
                "activity": activity if trusted else [],
                "observed_activity": activity,
                "quality": quality,
                "observed_at": observed_at,
                "last_complete_at": observed_at if trusted else "",
                "has_trusted_data": trusted,
                "retryable": retryable,
                "coverage": coverage,
                "reconciliation": {"state": "unavailable", "reason": "evidence_not_collected"},
                "note": note,
            }

        try:
            self._require_app(require_account=True)
        except RuntimeError:
            return response("unavailable", note="交易连接不可用，等待重新查询券商")

        async with self._activity_lock:
            if not unchanged():
                return response("unavailable", note="查询期间账户或连接已变化")
            source = self._verified_activity_source(app)
            started = datetime.now(timezone.utc)
            try:
                items = await app.request_activity_executions(account)
            except Exception as exc:
                log.warning("IB execution query unavailable: %s", exc)
                return response(
                    "unavailable", note="成交查询失败，等待重新查询券商",
                    retryable=(isinstance(exc, (TimeoutError, ConnectionError, OSError))
                               or isinstance(exc, IBRequestError) and exc.code in {
                                   "IB_CONNECTION_CLOSED", "502", "504", "1100", "1300",
                               }),
                )
            finished = datetime.now(timezone.utc)
            if not unchanged():
                return response("unavailable", note="查询期间账户或连接已变化")
            if not isinstance(items, list):
                return response("partial", note="券商成交查询返回格式无法核验")
            observed, invalid_reasons = _aggregate_ib_activity(
                items, account_id=account, trade_date=requested_date,
                execution_timezone=source.execution_zone if source else None,
            )
            range_verified = source is not None and source.covers(requested_date, started, finished)
            notes = []
            if source is None:
                notes.append("当前IB连接无匹配的全账户成交验收配置")
            elif not range_verified:
                notes.append("券商成交回查窗口未覆盖所请求的美东自然日")
            if invalid_reasons:
                notes.append("部分成交字段无法核验：" + ", ".join(sorted(invalid_reasons)[:5]))
            return response(
                "partial" if notes else "complete", note="；".join(notes),
                observed_activity=observed, observed_at=started.isoformat(),
                scope_verified=source is not None, range_verified=range_verified,
            )

    async def place_order(self, order_params: dict) -> dict:
        self._trade_activity += 1
        try:
            return await self._place_order_impl(order_params)
        finally:
            self._trade_activity = max(0, self._trade_activity - 1)

    async def _place_order_impl(self, order_params: dict) -> dict:
        app = self._require_app(require_account=True)
        symbol = str(order_params.get("symbol") or "").strip().upper()
        action_label = str(order_params.get("action") or "").strip()
        order_type = str(order_params.get("order_type") or "limit").strip().lower()
        tif_label = str(order_params.get("tif") or "Day").strip()
        route = str(order_params.get("route") or "SMART").strip().upper() or "SMART"
        hidden = bool(order_params.get("hidden", False))
        quantity = int(order_params.get("qty") or 0)
        price = _to_float(order_params.get("price"))
        if action_label not in _ACTION_TO_IB:
            raise ValueError(f"Unsupported IB order action: {action_label}")
        if order_type not in {"limit", "market"}:
            raise ValueError(f"Unsupported IB order type: {order_type}")
        if quantity <= 0:
            raise ValueError("Order quantity must be greater than zero")

        contract = await self._resolve_stock_contract(symbol)
        allowed_routes = self._contract_routes.get(symbol, ["SMART"])
        if route == "DEFAULT":
            route = "SMART"
        if route != "SMART" and allowed_routes and route not in allowed_routes:
            raise IBRequestError(
                "IB_ROUTE_UNAVAILABLE",
                f"IB route {route} is not available for {symbol}",
            )
        contract = self._contract_for_route(contract, route)
        ib_tif, outside_rth = _tif_to_ib(tif_label)
        async with self._order_id_lock:
            order_id = app.allocate_order_id()

        order = Order()
        order.action = _ACTION_TO_IB[action_label]
        order.totalQuantity = quantity
        order.orderType = "LMT" if order_type == "limit" else "MKT"
        if order.orderType == "LMT":
            order.lmtPrice = price
        order.tif = ib_tif
        order.outsideRth = outside_rth
        order.account = self._account_id
        order.orderRef = ib_order_ref(_ACTION_TO_REF[action_label], order_params.get("_trader_id"))
        order.hidden = hidden
        order.transmit = True
        result = await app.place_order_and_wait(order_id, contract, order)
        return {"success": True, "order_id": str(order_id), "status": result.get("status", "Live")}

    async def cancel_order(self, order_id: str) -> dict:
        self._trade_activity += 1
        try:
            return await self._cancel_order_impl(order_id)
        finally:
            self._trade_activity = max(0, self._trade_activity - 1)

    async def _cancel_order_impl(self, order_id: str) -> dict:
        app = self._require_app(require_account=True)
        try:
            numeric_id = int(str(order_id).strip())
        except ValueError as exc:
            raise ValueError("IB order_id must be numeric") from exc

        item = app.known_orders.get(numeric_id)
        if not self._is_owned_order(item):
            async with self._orders_lock:
                await app.request_open_orders()
            item = app.known_orders.get(numeric_id)
        if not self._is_owned_order(item):
            raise PermissionError("Order is not owned by this Trader Server account connection")
        result = await app.cancel_order_and_wait(numeric_id)
        return {"success": True, "order_id": str(numeric_id), "status": result.get("status", "Cancelled")}

    def _is_owned_order(self, item: dict | None) -> bool:
        if not item:
            return False
        order = item.get("order")
        if not order:
            return False
        return bool(
            str(getattr(order, "account", "") or "") == self._account_id
            and str(getattr(order, "orderRef", "") or "").startswith("EC:")
        )

    async def get_orders(self, mode: str = "live") -> list[dict]:
        app = self._require_app(require_account=True)
        mode = "all" if str(mode or "").lower() == "all" else "live"
        async with self._orders_lock:
            open_orders = await app.request_open_orders()
            completed_orders: list[dict] = []
            executions: list[dict] = []
            retained_terminal_orders: list[dict] = []
            if mode == "all":
                completed_orders = await app.request_completed_orders()
                executions = await app.request_executions(self._account_id)
                retained_terminal_orders = [
                    item
                    for item in app.known_orders.values()
                    if _normalize_status(
                        item.get("status"),
                        item.get("filled"),
                        item.get("remaining"),
                    )
                    in {"Filled", "Cancelled", "Rejected", "Expired"}
                ]

        execution_map: dict[tuple, list[dict]] = {}
        execution_versions: dict[str, tuple[int, dict]] = {}
        for index, item in enumerate(executions):
            execution = item["execution"]
            if str(getattr(execution, "acctNumber", "") or "") != self._account_id:
                continue
            key, revision = _canonical_ib_execution_key(getattr(execution, "execId", ""), index)
            previous = execution_versions.get(key)
            if previous is None or revision > previous[0]:
                execution_versions[key] = (revision, item)
        for _revision, item in execution_versions.values():
            execution = item["execution"]
            account = str(getattr(execution, "acctNumber", "") or "")
            if account != self._account_id:
                continue
            order_key = int(getattr(execution, "orderId", 0) or 0)
            perm_key = int(getattr(execution, "permId", 0) or 0)
            client_key = getattr(execution, "clientId", None)
            try:
                client_key = int(client_key) if client_key is not None else None
            except (TypeError, ValueError):
                client_key = None
            fill = {
                "fill_price": str(_to_float(getattr(execution, "price", 0))),
                "quantity": _format_quantity(getattr(execution, "shares", 0)),
                "filled_at": _ib_time_to_iso(getattr(execution, "time", "")),
            }
            entry = {"fill": fill, "contract": item.get("contract"), "perm_id": perm_key}
            if order_key and client_key is not None:
                execution_map.setdefault(("order", account, client_key, order_key), []).append(entry)
            if perm_key:
                execution_map.setdefault(("perm", account, perm_key), []).append(entry)

        merged: dict[tuple[str, int], dict] = {}
        aliases: dict[tuple[str, int], tuple[str, int]] = {}
        for item in retained_terminal_orders + open_orders + completed_orders:
            if not self._is_owned_order(item):
                continue
            contract = item.get("contract")
            if str(getattr(contract, "secType", "")).upper() != "STK":
                continue
            order_id = int(item.get("order_id") or 0)
            perm_id = int(item.get("perm_id") or getattr(item.get("order"), "permId", 0) or 0)
            identity_keys = []
            if order_id:
                identity_keys.append(("order", order_id))
            if perm_id:
                identity_keys.append(("perm", perm_id))
            if not identity_keys:
                continue
            key = next(
                (aliases[identity] for identity in identity_keys if identity in aliases),
                identity_keys[0],
            )
            merged[key] = item
            for identity in identity_keys:
                aliases[identity] = key

        result = []
        for key, item in merged.items():
            serialized = self._serialize_order(item, execution_map)
            if not serialized:
                continue
            if mode == "live" and serialized["status"] not in _LIVE_STATUSES:
                continue
            result.append(serialized)
        result.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
        return result

    def _serialize_order(self, item: dict, execution_map: dict[tuple, list[dict]]) -> dict:
        order = item.get("order")
        contract = item.get("contract")
        if not order or not contract:
            return {}
        action = _action_from_order_ref(getattr(order, "orderRef", ""))
        if not action:
            return {}
        order_id = int(item.get("order_id") or getattr(order, "orderId", 0) or 0)
        perm_id = int(item.get("perm_id") or getattr(order, "permId", 0) or 0)
        account = str(getattr(order, "account", "") or self._account_id)
        raw_client_id = getattr(order, "clientId", item.get("client_id"))
        try:
            client_id = int(raw_client_id) if raw_client_id is not None else None
        except (TypeError, ValueError):
            client_id = None
        candidates = execution_map.get(("perm", account, perm_id), []) if perm_id else []
        if not candidates:
            candidates = [
                entry for entry in execution_map.get(("order", account, client_id, order_id), [])
                if not perm_id or not entry["perm_id"]
            ]
        fills = []
        for entry in candidates:
            fill_contract = entry.get("contract")
            if fill_contract is None:
                continue
            if any(
                str(getattr(fill_contract, field, "") or "").upper()
                != str(getattr(contract, field, "") or "").upper()
                for field in ("symbol", "secType", "currency")
            ):
                continue
            order_con_id = int(getattr(contract, "conId", 0) or 0)
            fill_con_id = int(getattr(fill_contract, "conId", 0) or 0)
            if order_con_id and fill_con_id and order_con_id != fill_con_id:
                continue
            fills.append(dict(entry["fill"]))
        filled = item.get("filled", 0)
        remaining = item.get("remaining", 0)
        if fills and not _to_float(filled):
            filled = sum(_to_float(fill.get("quantity")) for fill in fills)
            remaining = max(0.0, _to_float(getattr(order, "totalQuantity", 0)) - _to_float(filled))
        status = _normalize_status(item.get("status"), filled, remaining)
        order_type = str(getattr(order, "orderType", "") or "").upper()
        price = "MKT"
        if order_type == "LMT":
            price = _format_limit_price(getattr(order, "lmtPrice", 0))
        symbol = str(getattr(contract, "symbol", "") or "").upper()
        quantity = _format_quantity(getattr(order, "totalQuantity", 0))
        return {
            "id": str(order_id),
            "symbol": symbol,
            "action": action,
            "qty": quantity,
            "price": price,
            "type": "LIMIT" if order_type == "LMT" else "MARKET",
            "tif": _tif_from_ib(getattr(order, "tif", "DAY"), getattr(order, "outsideRth", False)),
            "status": status,
            "status_message": str(item.get("reject_reason") or ""),
            "can_cancel": status in _LIVE_STATUSES,
            "updated_at": str(item.get("updated_at") or _iso_now()),
            "legs": [
                {
                    "symbol": symbol,
                    "action": action,
                    "quantity": quantity,
                    "fills": fills,
                }
            ],
        }

    def _start_quote_forwarder(self) -> None:
        if self._quote_task and not self._quote_task.done():
            return

        async def forward() -> None:
            queue = self._quote_queue
            while queue is not None and self._ib_app is not None:
                quote = await queue.get()
                self._on_quote_data(quote)

        self._quote_task = asyncio.create_task(forward(), name="ib-quote-forwarder")


__all__ = [
    "IBBroker",
    "IBRequestError",
    "_action_from_order_ref",
    "_normalize_status",
    "_tif_from_ib",
    "_tif_to_ib",
]
