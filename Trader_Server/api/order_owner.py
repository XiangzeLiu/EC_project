"""Broker order references for the platform's authenticated trader accounts."""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime
from functools import lru_cache


_IB_REFERENCE = re.compile(r"EC:([A-Z_]+)(?::([1-9][0-9]{0,18}))?")
_TT_REFERENCE = re.compile(r"EC:([1-9][0-9]{0,18}):[0-9a-f]{32}")
_MAX_ACCOUNT_ID = 2**63 - 1


def _owner(match: re.Match | None, group: int) -> int | None:
    if match is None or match[group] is None:
        return None
    value = int(match[group])
    return value if value <= _MAX_ACCOUNT_ID else None


def ib_order_ref(action_code: str, trader_id: int | None) -> str:
    if trader_id is None:
        return f"EC:{action_code}"
    if type(trader_id) is not int or not 0 < trader_id <= _MAX_ACCOUNT_ID:
        raise ValueError("Invalid platform trader ID")
    return f"EC:{action_code}:{trader_id}"


def ib_order_owner(reference: object) -> int | None:
    return _owner(_IB_REFERENCE.fullmatch(str(reference or "")), 2)


def ib_order_action_code(reference: object) -> str:
    match = _IB_REFERENCE.fullmatch(str(reference or ""))
    return match[1] if match is not None else ""


def tt_order_ref(trader_id: int) -> str:
    if type(trader_id) is not int or not 0 < trader_id <= _MAX_ACCOUNT_ID:
        raise ValueError("Invalid platform trader ID")
    return f"EC:{trader_id}:{uuid.uuid4().hex}"


def tt_order_owner(reference: object) -> int | None:
    return _owner(_TT_REFERENCE.fullmatch(str(reference or "")), 1)


def _distinct_keys(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate legacy ownership records")
    return result


@lru_cache(maxsize=1)
def _legacy_bindings(raw: str) -> dict:
    try:
        result = json.loads(raw, object_pairs_hook=_distinct_keys)
    except (TypeError, ValueError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def legacy_order_owner(broker: str, account: str, order_key: object, executed_at: datetime | None,
                       *, placed_at: datetime | None = None) -> int | None:
    """Resolve pre-tag orders only from operator-verified historical ownership."""
    raw = os.getenv("TS_LEGACY_ORDER_OWNERS", "")
    if not raw or not account:
        return None
    binding = _legacy_bindings(raw).get(f"{broker}:{account}")
    if not isinstance(binding, dict):
        return None
    orders = binding.get("orders", {})
    if not isinstance(orders, dict):
        return None
    exact = orders.get(str(order_key)) if str(order_key).isascii() and str(order_key).isdecimal() and str(order_key) != "0" else None
    if exact is not None and (type(exact) is not int or not 0 < exact <= _MAX_ACCOUNT_ID):
        return None
    exclusive = binding.get("exclusive_from_inception")
    stamp = placed_at if placed_at is not None else executed_at
    if isinstance(exclusive, dict) and isinstance(stamp, datetime) and stamp.utcoffset() is not None:
        try:
            until = datetime.fromisoformat(exclusive["through"])
            account_owner = exclusive["trader_id"]
        except (KeyError, TypeError, ValueError):
            return None
        if until.utcoffset() is None or type(account_owner) is not int or not 0 < account_owner <= _MAX_ACCOUNT_ID:
            return None
        if stamp <= until:
            return account_owner if exact is None or exact == account_owner else None
    return exact
