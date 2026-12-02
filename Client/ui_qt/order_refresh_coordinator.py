from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

from PySide6.QtCore import QObject, QTimer, Signal

from Client.constants import (
    LIVE_STATUSES,
    ORDERS_ACTIVE_INTERVAL,
    ORDERS_INTERVAL,
    POSITIONS_INTERVAL,
)


def uses_account_activity(session: Any) -> bool:
    mode = getattr(session, 'uses_account_activity', None)
    if callable(mode):
        return bool(mode())
    capability = getattr(session, 'has_broker_capability', None)
    return callable(capability) and bool(capability('account_activity'))


class OrderRefreshCoordinator(QObject):
    """Coordinates order and position refreshes without owning their UI."""

    orders_ready = Signal(object)
    positions_ready = Signal(object, str)
    positions_meta_ready = Signal(object)
    orders_failed = Signal(str)
    positions_failed = Signal(str)
    activity_ready = Signal(object)
    realized_gross_ready = Signal(object)
    realized_gross_started = Signal(str)
    realized_gross_invalidated = Signal(object)
    _orders_fetched = Signal(object)
    _positions_fetched = Signal(object)
    _activity_fetched = Signal(object)
    _realized_gross_fetched = Signal(object)

    def __init__(
        self,
        *,
        session_provider: Callable[[], Any],
        generation_provider: Callable[[], int],
        background_runner: Callable[[Callable[[], None]], None],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._session_provider = session_provider
        self._generation_provider = generation_provider
        self._background_runner = background_runner
        self._state_lock = threading.Lock()
        self._epoch = 0
        self._request_serial = 0
        self._in_flight: dict[str, tuple[int, int] | None] = {"orders": None, "positions": None}
        self._pending = {"orders": False, "positions": False}
        self._force_pending = {"orders": False, "positions": False}
        self._event_flags = {"orders": False, "positions": False, "force_positions": False}
        self._seen_events: dict[str, float] = {}
        self._order_mode = "live"
        self._latest_orders: list[dict] = []
        self._last_orders_at = 0.0
        self._last_positions_at = 0.0
        self._last_activity_at = 0.0
        self._activity_in_flight: tuple[int, int] | None = None
        self._activity_pending = False
        self._activity_force_pending = False
        self._activity_event_requested = False
        self._realized_gross_in_flight: tuple[int, int] | None = None
        self._realized_gross_pending = False
        # Symbols changed after the current query started. "" invalidates the whole response.
        self._gross_changed_symbols: set[str] = set()
        self._gross_order_fills: OrderedDict[tuple[str, str], tuple[float, float]] = OrderedDict()
        self._event_timer_pending = False
        self._position_retry_pending = False
        self._position_retry_generation = -1
        self._position_retry_force = False
        self._activity_retry_pending = False
        self._activity_retry_generation = -1
        self._activity_retry_force = False

        self._event_timer = QTimer(self)
        self._event_timer.setSingleShot(True)
        self._event_timer.timeout.connect(self._flush_event_refresh)
        self._action_timer = QTimer(self)
        self._action_timer.setSingleShot(True)
        self._action_timer.setInterval(800)
        self._action_timer.timeout.connect(lambda: self.refresh_orders(force=True))
        self._orders_fetched.connect(self._finish_orders_fetch)
        self._positions_fetched.connect(self._finish_positions_fetch)
        self._activity_fetched.connect(self._finish_activity_fetch)
        self._realized_gross_fetched.connect(self._finish_realized_gross_fetch)

    @property
    def order_mode(self) -> str:
        return self._order_mode

    def set_order_mode(self, mode: str, *, refresh: bool = True) -> None:
        normalized = str(mode or "").lower()
        self._order_mode = normalized if normalized in {"live", "filled", "inactive", "all"} else "live"
        if refresh:
            self.refresh_orders(force=True)

    def poll(
        self,
        *,
        connected: bool,
        order_query_enabled: bool,
        positions_enabled: bool,
        activity_enabled: bool = False,
    ) -> None:
        if not connected:
            return
        now = time.monotonic()
        positions_due = (
            positions_enabled
            and now - self._last_positions_at > POSITIONS_INTERVAL / 1000
        )
        activity_due = (
            activity_enabled
            and now - self._last_activity_at > POSITIONS_INTERVAL / 1000
        )
        if positions_due:
            self.refresh_positions()
        elif activity_due:
            self.refresh_activity()
        if order_query_enabled and now - self._last_orders_at > self._orders_interval_ms() / 1000:
            self.refresh_orders()

    def _orders_interval_ms(self) -> int:
        if self._order_mode == "live" and any(
            str(order.get("raw_status") or "") in LIVE_STATUSES for order in self._latest_orders
        ):
            return ORDERS_ACTIVE_INTERVAL
        return ORDERS_INTERVAL

    def _next_token(self) -> tuple[int, int]:
        self._request_serial += 1
        return self._epoch, self._request_serial

    def refresh_orders(self, *, force: bool = False) -> None:
        session = self._session_provider()
        if session is None:
            return
        self._last_orders_at = time.monotonic()
        with self._state_lock:
            if self._in_flight["orders"] is not None:
                self._pending["orders"] = True
                self._force_pending["orders"] |= force
                return
            token = self._next_token()
            self._in_flight["orders"] = token
        mode = self._order_mode
        generation = self._generation_provider()
        self._background_runner(
            lambda: self._fetch_orders(session, mode, generation, force, token)
        )

    def _fetch_orders(
        self,
        session: Any,
        mode: str,
        generation: int,
        force: bool,
        token: tuple[int, int],
    ) -> None:
        try:
            query = getattr(session, "query_orders", None)
            if callable(query):
                query_result = query(mode, force=force)
                success = bool(query_result.success)
                orders = list(query_result.data or [])
                error = str(query_result.message or "")
            else:
                success = True
                orders = session.get_orders(mode, force=force)
                error = ""
        except Exception:
            success = False
            orders = []
            error = "订单查询失败，请稍后刷新"
        self._orders_fetched.emit({
            "success": success,
            "orders": orders,
            "error": error,
            "generation": generation,
            "token": token,
        })

    def _finish_orders_fetch(self, result: dict) -> None:
        completion = self._complete_request("orders", result.get("token"))
        if completion is None:
            return
        rerun, force = completion
        if result.get("generation") == self._generation_provider():
            if result.get("success"):
                orders = list(result.get("orders") or [])
                self._latest_orders = orders
                self.orders_ready.emit(orders)
            else:
                self.orders_failed.emit(str(result.get("error") or "订单查询失败"))
        if rerun:
            QTimer.singleShot(0, lambda: self.refresh_orders(force=force))

    def refresh_positions(
        self, *, force_orders: bool = False, _retry_attempt: bool = False,
    ) -> None:
        session = self._session_provider()
        if session is None:
            return
        if not _retry_attempt:
            self._refresh_realized_gross(session, force=force_orders)
        if self._position_retry_generation != self._generation_provider():
            self._position_retry_pending = False
            self._position_retry_force = False
        if self._position_retry_pending and not _retry_attempt:
            self._position_retry_force |= force_orders
            return
        self._last_positions_at = time.monotonic()
        with self._state_lock:
            if self._in_flight["positions"] is not None:
                self._pending["positions"] = True
                self._force_pending["positions"] |= force_orders
                return
            token = self._next_token()
            self._in_flight["positions"] = token
        if (not _retry_attempt
                and callable(getattr(session, "query_positions", None))
                and uses_account_activity(session)):
            self.refresh_activity(force=force_orders)
        generation = self._generation_provider()
        self._background_runner(
            lambda: self._fetch_positions(
                session, generation, force_orders, token, _retry_attempt
            )
        )

    def _refresh_realized_gross(self, session: Any, *, force: bool = False) -> None:
        query = getattr(session, "query_realized_gross", None)
        capability = getattr(session, "has_broker_capability", None)
        if not callable(query) or not callable(capability) or not capability("realized_gross"):
            return
        with self._state_lock:
            if self._realized_gross_in_flight is not None:
                self._realized_gross_pending |= force or bool(self._gross_changed_symbols)
                return
            token = self._next_token()
            self._realized_gross_in_flight = token
            self._gross_changed_symbols.clear()
        generation = self._generation_provider()
        self.realized_gross_started.emit(datetime.now(ZoneInfo("America/New_York")).date().isoformat())

        def fetch() -> None:
            try:
                data = query()
            except Exception:
                data = {}
            self._realized_gross_fetched.emit((token, generation, data))

        self._background_runner(fetch)

    def _finish_realized_gross_fetch(self, result: tuple) -> None:
        token, generation, data = result
        with self._state_lock:
            if token != self._realized_gross_in_flight:
                return
            self._realized_gross_in_flight = None
            rerun = self._realized_gross_pending
            self._realized_gross_pending = False
            changed = self._gross_changed_symbols
            self._gross_changed_symbols = set()
        if generation != self._generation_provider():
            return
        if "" not in changed:
            if changed and data:
                # Keep the other stocks; the old request cannot confirm the new fills.
                data = dict(data, complete=False, total=None)
                data["by_symbol"] = dict(data.get("by_symbol", {})) | dict.fromkeys(changed)
                data["by_symbol_status"] = dict(data.get("by_symbol_status", {})) | dict.fromkeys(changed, "pending")
                data.setdefault("status", "pending")
            self.realized_gross_ready.emit(data)
        if rerun:
            self._refresh_realized_gross(self._session_provider())

    def invalidate_gross_connection(self) -> None:
        """Fence off an old broker response without starting overlapping reads."""
        with self._state_lock:
            if self._realized_gross_in_flight is not None:
                self._gross_changed_symbols.add("")
            self._realized_gross_pending = False
        self._gross_order_fills.clear()

    def _fetch_positions(
        self,
        session: Any,
        generation: int,
        force_orders: bool,
        token: tuple[int, int],
        retry_attempt: bool = False,
    ) -> None:
        try:
            query_positions = getattr(session, "query_positions", None)
            split_supported = callable(query_positions) and uses_account_activity(session)
            if split_supported:
                query = query_positions
                query_result = query()
                success = bool(query_result.success)
                positions = list(query_result.data or [])
                error = str(query_result.message or "")
                meta = dict(getattr(query_result, "meta", {}) or {})
                error_code = str(getattr(query_result, "error_code", "") or "")
            else:
                query = getattr(session, "query_today_activity", None)
                if callable(query):
                    query_result = query(force_orders=force_orders)
                    success = bool(query_result.success)
                    positions = list(query_result.data or [])
                    error = str(query_result.message or "")
                    meta = dict(getattr(query_result, "meta", {}) or {})
                    error_code = str(getattr(query_result, "error_code", "") or "")
                else:
                    success = True
                    positions = session.get_today_activity(force_orders=force_orders)
                    error = str(getattr(session, "_pos_error", "") or "")
                    meta = {}
                    error_code = ""
        except Exception:
            success = False
            positions = []
            error = "持仓查询失败，请稍后刷新"
            meta = {}
            error_code = "POSITION_QUERY_FAILED"
        self._positions_fetched.emit({
            "success": success,
            "positions": positions,
            "error": error,
            "error_code": error_code,
            "meta": meta,
            "generation": generation,
            "token": token,
            "retry_attempt": retry_attempt,
        })

    def _finish_positions_fetch(self, result: dict) -> None:
        completion = self._complete_request("positions", result.get("token"))
        if completion is None:
            return
        rerun, rerun_force = completion
        if result.get("generation") == self._generation_provider():
            if result.get("success"):
                self.positions_meta_ready.emit(dict(result.get("meta") or {}))
                self.positions_ready.emit(list(result.get("positions") or []), "")
            else:
                self.positions_failed.emit(str(result.get("error") or "持仓查询失败"))
                rerun = False
                if not result.get("retry_attempt") and self._is_retryable_refresh_error(
                    str(result.get("error_code") or ""), result.get("meta")
                ):
                    self._schedule_position_retry(
                        int(result.get("generation") or 0),
                        self._epoch,
                        rerun_force,
                    )
        if rerun:
            QTimer.singleShot(0, lambda: self.refresh_positions(force_orders=rerun_force))

    @staticmethod
    def _is_retryable_refresh_error(error_code: str, meta: dict | None = None) -> bool:
        if isinstance(meta, dict) and "retryable" in meta:
            return meta["retryable"] is True
        code = str(error_code or "").upper()
        return code in {
            "POSITION_QUERY_TIMEOUT",
            "POSITION_QUERY_FAILED",
            "ACCOUNT_ACTIVITY_TIMEOUT",
            "ACCOUNT_ACTIVITY_QUERY_FAILED",
            "ACCOUNT_ACTIVITY_UNAVAILABLE",
        }

    def _schedule_position_retry(
        self, generation: int, epoch: int, force_orders: bool,
    ) -> None:
        if self._position_retry_pending:
            self._position_retry_force |= force_orders
            return
        self._position_retry_pending = True
        self._position_retry_generation = generation
        self._position_retry_force = force_orders
        QTimer.singleShot(
            2000,
            lambda: self._run_position_retry(generation, epoch),
        )

    def _run_position_retry(self, generation: int, epoch: int) -> None:
        if epoch != self._epoch or generation != self._position_retry_generation:
            return
        force_orders = self._position_retry_force
        self._position_retry_pending = False
        self._position_retry_force = False
        if generation != self._generation_provider():
            return
        self.refresh_positions(force_orders=force_orders, _retry_attempt=True)

    def refresh_activity(self, *, force: bool = False, _retry_attempt: bool = False) -> None:
        session = self._session_provider()
        if (
            session is None
            or bool(getattr(session, "mock_mode", False))
            or not callable(getattr(session, "query_account_activity", None))
        ):
            return
        if not uses_account_activity(session):
            return
        if self._activity_retry_generation != self._generation_provider():
            self._activity_retry_pending = False
            self._activity_retry_force = False
        if self._activity_retry_pending and not _retry_attempt:
            self._activity_retry_force |= force
            return
        self._last_activity_at = time.monotonic()
        with self._state_lock:
            if self._activity_in_flight is not None:
                self._activity_pending = True
                self._activity_force_pending |= force
                return
            token = self._next_token()
            self._activity_in_flight = token
        generation = self._generation_provider()
        self._background_runner(
            lambda: self._fetch_activity(session, generation, token, _retry_attempt)
        )

    def _fetch_activity(
        self,
        session: Any,
        generation: int,
        token: tuple[int, int],
        retry_attempt: bool = False,
    ) -> None:
        try:
            result = session.query_account_activity()
            success = bool(result.success)
            activity = list(result.data or [])
            meta = dict(getattr(result, "meta", {}) or {})
            error = str(result.message or "")
            error_code = str(result.error_code or "")
        except Exception:  # noqa: BLE001 - the worker must always release its request token
            success = False
            activity = []
            meta = {"quality": "unavailable", "has_trusted_data": False}
            error = "账户成交统计查询失败，请稍后刷新"
            error_code = "ACCOUNT_ACTIVITY_QUERY_FAILED"
        self._activity_fetched.emit({
            "success": success,
            "activity": activity,
            "meta": meta,
            "error": error,
            "error_code": error_code,
            "generation": generation,
            "token": token,
            "retry_attempt": retry_attempt,
        })

    def _finish_activity_fetch(self, result: dict) -> None:
        with self._state_lock:
            if result.get("token") != self._activity_in_flight:
                return
            self._activity_in_flight = None
            rerun = self._activity_pending
            rerun_force = self._activity_force_pending
            self._activity_pending = False
            self._activity_force_pending = False
        if result.get("generation") == self._generation_provider():
            self.activity_ready.emit({
                "success": bool(result.get("success")),
                "activity": list(result.get("activity") or []),
                "meta": dict(result.get("meta") or {}),
                "error": str(result.get("error") or ""),
                "error_code": str(result.get("error_code") or ""),
            })
            if not result.get("success"):
                rerun = False
            if (
                not result.get("success")
                and not result.get("retry_attempt")
                and self._is_retryable_refresh_error(
                    str(result.get("error_code") or ""), result.get("meta")
                )
            ):
                self._schedule_activity_retry(
                    int(result.get("generation") or 0), self._epoch, rerun_force
                )
                rerun = False
        if rerun:
            QTimer.singleShot(0, lambda: self.refresh_activity(force=rerun_force))

    def _schedule_activity_retry(self, generation: int, epoch: int, force: bool) -> None:
        if self._activity_retry_pending:
            self._activity_retry_force |= force
            return
        self._activity_retry_pending = True
        self._activity_retry_generation = generation
        self._activity_retry_force = force
        QTimer.singleShot(2000, lambda: self._run_activity_retry(generation, epoch))

    def _run_activity_retry(self, generation: int, epoch: int) -> None:
        if epoch != self._epoch or generation != self._activity_retry_generation:
            return
        force = self._activity_retry_force
        self._activity_retry_pending = False
        self._activity_retry_force = False
        if generation != self._generation_provider():
            return
        self.refresh_activity(force=force, _retry_attempt=True)

    def _complete_request(self, kind: str, token: Any) -> tuple[bool, bool] | None:
        with self._state_lock:
            if token != self._in_flight[kind]:
                return None
            self._in_flight[kind] = None
            rerun = self._pending[kind]
            force = self._force_pending[kind]
            self._pending[kind] = False
            self._force_pending[kind] = False
            return rerun, force

    def handle_order_status_event(self, payload: dict) -> bool:
        if not self._accept_event(payload):
            return False
        session = self._session_provider()
        if session is not None:
            session.invalidate_order_cache()
        status = str(payload.get("status") or "")
        try:
            filled_qty = float(payload.get("filled_qty") or 0)
        except (TypeError, ValueError):
            filled_qty = 0.0
        position_changed = status in {"Partial", "Filled"} or filled_qty > 0
        gross_changed = (
            payload.get("gross_refresh_only") is not True
            and self._order_fill_changes_gross(payload, filled_qty)
        )
        if gross_changed:
            symbol = str(payload.get("symbol") or "").strip().upper()
            self._invalidate_gross_symbols({symbol})
        self._queue_event_refresh(
            orders=True,
            positions=position_changed or gross_changed,
            force_positions=position_changed or gross_changed,
            activity=position_changed or gross_changed,
        )
        if status == "Filled":
            epoch = self._epoch
            QTimer.singleShot(1000, lambda: self._filled_follow_up(epoch))
        return True

    def _order_fill_changes_gross(self, event: dict, quantity: float) -> bool:
        if not isfinite(quantity) or quantity < 0:
            return False
        symbol = str(event.get("symbol") or "").strip().upper()
        order_id = str(event.get("order_id") or "").strip()
        key = (order_id, symbol)
        previous = self._gross_order_fills.get(key) if order_id else None
        filled = quantity > 0 or event.get("status") in {"Partial", "Filled"}
        if not filled and not (previous and previous[0] > 0 and "filled_qty" in event):
            return False
        try:
            price = float(event.get("avg_fill_price") or 0)
        except (TypeError, ValueError, OverflowError):
            price = 0.0
        if not isfinite(price) or price < 0:
            price = 0.0
        if previous == (quantity, price):
            return False
        if order_id:
            self._gross_order_fills[key] = (quantity, price)
            self._gross_order_fills.move_to_end(key)
            if len(self._gross_order_fills) > 4096:
                self._gross_order_fills.popitem(last=False)
        # Opening another long lot does not realize P&L. A correction of existing
        # buy executions can, however, change the cost of shares already sold.
        if str(event.get("action") or "").strip().lower() not in {"buy", "buy to open"}:
            return True
        if previous is None:
            return False
        old_qty, old_price = previous
        return quantity < old_qty or (quantity == old_qty and min(price, old_price) > 0 and price != old_price)

    def handle_action_result(self) -> None:
        """Refresh immediately, then keep one restartable consistency check."""
        self.refresh_orders(force=True)
        self._action_timer.start()

    def handle_position_event(self, payload: dict) -> bool:
        if not self._accept_event(payload):
            return False
        symbols = payload.get("gross_symbols")
        changed = set()
        if isinstance(symbols, list):
            changed = {s.strip().upper() for s in symbols if isinstance(s, str) and s.strip()}
        if changed:
            self._invalidate_gross_symbols(changed)
        self._queue_event_refresh(positions=True, activity=True, force_positions=bool(changed))
        return True

    def _invalidate_gross_symbols(self, symbols: set[str]) -> None:
        session = self._session_provider()
        capability = getattr(session, "has_broker_capability", None)
        if not callable(capability) or not capability("realized_gross"):
            return
        with self._state_lock:
            if self._realized_gross_in_flight is not None:
                self._gross_changed_symbols.update(symbols)
        self.realized_gross_invalidated.emit(symbols)

    def _filled_follow_up(self, epoch: int) -> None:
        if epoch == self._epoch:
            self.refresh_positions(force_orders=True)

    def _accept_event(self, payload: dict) -> bool:
        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            return True
        now = time.monotonic()
        cutoff = now - 120.0
        self._seen_events = {
            key: seen_at for key, seen_at in self._seen_events.items() if seen_at >= cutoff
        }
        if event_id in self._seen_events:
            return False
        self._seen_events[event_id] = now
        return True

    def _queue_event_refresh(
        self,
        *,
        orders: bool = False,
        positions: bool = False,
        force_positions: bool = False,
        activity: bool = False,
    ) -> None:
        self._event_flags["orders"] |= orders
        self._event_flags["positions"] |= positions
        self._event_flags["force_positions"] |= force_positions
        self._activity_event_requested |= activity
        if not self._event_timer_pending:
            self._event_timer_pending = True
            self._event_timer.start(300)

    def _flush_event_refresh(self) -> None:
        self._event_timer_pending = False
        flags = dict(self._event_flags)
        self._event_flags = {"orders": False, "positions": False, "force_positions": False}
        if flags["orders"]:
            self.refresh_orders(force=True)
        if flags["positions"]:
            self.refresh_positions(force_orders=flags["force_positions"])
        activity = self._activity_event_requested
        self._activity_event_requested = False
        if activity and not flags["positions"]:
            self.refresh_activity(force=True)

    def reset(self) -> None:
        with self._state_lock:
            self._epoch += 1
            self._in_flight = {"orders": None, "positions": None}
            self._pending = {"orders": False, "positions": False}
            self._force_pending = {"orders": False, "positions": False}
            self._activity_in_flight = None
            self._activity_pending = False
            self._activity_force_pending = False
            self._realized_gross_in_flight = None
            self._realized_gross_pending = False
            self._gross_changed_symbols.clear()
            self._gross_order_fills.clear()
        self._event_timer_pending = False
        self._position_retry_pending = False
        self._position_retry_force = False
        self._activity_retry_pending = False
        self._activity_retry_force = False
        self._event_flags = {"orders": False, "positions": False, "force_positions": False}
        self._activity_event_requested = False
        self._event_timer.stop()
        self._action_timer.stop()
        self._seen_events.clear()
        self._latest_orders = []
        self._last_orders_at = 0.0
        self._last_positions_at = 0.0
        self._last_activity_at = 0.0
