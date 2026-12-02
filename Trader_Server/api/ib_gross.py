"""Fee-free P&L for long USD stocks using verified execution and position evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import groupby


@dataclass(frozen=True)
class GrossFill:
    symbol: str
    contract_id: int
    time: datetime
    side: str
    quantity: Decimal
    price: Decimal | None
    exec_id: str
    owned: bool
    short_action: bool
    trader_id: int | None = None
    unknown_owner: bool = False


def _value(quantity: Decimal, price: Decimal | None) -> Decimal | None:
    return quantity * price if price is not None else None


def _add(left: Decimal | None, right: Decimal | None) -> Decimal | None:
    return left + right if left is not None and right is not None else None


def _cycle_profit(fills: list[GrossFill], initial: Decimal, opening: dict[str, tuple[Decimal, Decimal]],
                  midnight: datetime) -> Decimal | None:
    """A cycle spans one continuous position, up to and including a return to flat."""
    if not any(f.time >= midnight and f.owned and (f.side == "sell" or f.short_action) for f in fills):
        return Decimal(0)
    if any(not f.owned or f.short_action for f in fills):
        return None

    qty = initial
    prices = {price for _, price in opening.values()}
    basis = sum((q * price for q, price in opening.values()), Decimal(0))
    partial = proceeds = Decimal(0)
    day_cost = None
    today = False
    for instant, group in groupby(fills, key=lambda f: f.time):
        if not today and instant >= midnight:
            today, day_cost = True, basis
        sold = revenue = Decimal(0)
        for fill in group:
            value = _value(fill.quantity, fill.price)
            if fill.side == "buy":
                qty += fill.quantity
                prices.add(fill.price)
                basis = _add(basis, value)
                if today:
                    day_cost = _add(day_cost, value)
            else:
                sold += fill.quantity
                revenue = _add(revenue, value)
        if not sold:
            continue
        # A same-second set has no reliable intra-second order. These two cost
        # cases are invariant under every long-only allocation of its sales.
        cost = basis if sold == qty else (
            _value(sold, next(iter(prices))) if len(prices) == 1 else None
        )
        qty -= sold
        basis = basis - cost if basis is not None and cost is not None else None
        if today:
            proceeds = _add(proceeds, revenue)
            partial = _add(partial, revenue - cost if cost is not None and revenue is not None else None)
    if not qty and today:
        # Intermediate lot choices cannot affect a cycle fully closed today.
        return proceeds - day_cost if proceeds is not None and day_cost is not None else None
    return partial


def symbol_gross(fills: list[GrossFill], ending: Decimal, midnight: datetime,
                 opening: dict[str, tuple[Decimal, Decimal]]) -> Decimal | None:
    """Replay from independently established opening lots; {} means observed flat."""
    ordered = sorted(fills, key=lambda f: f.time)
    initial = sum((qty for qty, _ in opening.values()), Decimal(0))
    net = sum((f.quantity if f.side == "buy" else -f.quantity for f in ordered), Decimal(0))
    if initial < 0 or ending < 0 or ending != initial + net:
        return None
    balance = initial
    total = Decimal(0)
    cycle: list[GrossFill] = []
    for _, group in groupby(ordered, key=lambda f: f.time):
        for fill in group:
            cycle.append(fill)
            balance += fill.quantity if fill.side == "buy" else -fill.quantity
        if balance < 0:
            return None
        if balance == 0:
            total = _add(total, _cycle_profit(cycle, initial, opening, midnight))
            cycle.clear()
            initial, opening = Decimal(0), {}
    if cycle:
        total = _add(total, _cycle_profit(cycle, initial, opening, midnight))
    return total
