from __future__ import annotations

import asyncio
import json
import threading
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from Client.services.trading_session import QueryResult, TradingSession
from Client.ui_qt.main_window import TradingTerminalQt
from Client.ui_qt.order_refresh_coordinator import OrderRefreshCoordinator
from Trader_Server.api import interactive_brokers as ib
from Trader_Server.api.interactive_brokers import IBBroker
from Trader_Server.network import ws_server
from Trader_Server.services import trading_svc


def _execution(
    exec_id: str,
    *,
    shares: float,
    side: str,
    time: str = "20261112 09:30:00 America/New_York",
    order_id: int = 0,
    perm_id: int = 0,
) -> dict:
    return {
        "execution": SimpleNamespace(
            execId=exec_id,
            acctNumber="U1",
            shares=shares,
            side=side,
            time=time,
            orderId=order_id,
            permId=perm_id,
            clientId=7,
        ),
        "contract": SimpleNamespace(
            symbol="AFJKU",
            conId=123,
            secType="STK",
            currency="USD",
        ),
    }


class FakeExecutionApp:
    def __init__(self, items):
        self.items = list(items)

    @staticmethod
    def isConnected():
        return True

    async def request_executions(self, _account):
        return list(self.items)

    async def request_activity_executions(self, account):
        return await self.request_executions(account)

    def serverVersion(self):
        return 200


class FailingExecutionApp(FakeExecutionApp):
    async def request_executions(self, _account):
        raise RuntimeError("gateway unavailable")


class DailyActivityAdapterTests(unittest.IsolatedAsyncioTestCase):
    def test_only_conflicts_in_final_execution_revision_make_snapshot_incomplete(self):
        base = _execution("fill.0.01", shares=100, side="BOT")
        stale_conflict = _execution("fill.0.01", shares=110, side="BOT")
        corrected = _execution("fill.0.02", shares=80, side="BOT")
        current_conflict = _execution("fill.0.02", shares=90, side="BOT")
        for items in ([base, stale_conflict, corrected], [corrected, stale_conflict, base]):
            rows, errors = ib._aggregate_ib_activity(items, account_id="U1", trade_date=date(2026, 11, 12))
            self.assertEqual(rows[0]["buy_quantity"], 80)
            self.assertEqual(errors, set())
        _, errors = ib._aggregate_ib_activity(
            [base, corrected, current_conflict], account_id="U1", trade_date=date(2026, 11, 12),
        )
        self.assertEqual(errors, {"conflicting_execution_revision"})

    async def test_cancelling_one_position_waiter_does_not_cancel_shared_read(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def positions():
            started.set()
            await release.wait()
            return []

        app = FakeExecutionApp([])
        app.request_positions = AsyncMock(side_effect=positions)
        app.get_cached_portfolio = Mock(return_value={})
        broker = IBBroker()
        broker._ib_app = app
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        first = asyncio.create_task(broker.get_positions())
        await started.wait()
        second = asyncio.create_task(broker.get_positions())
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        release.set()

        self.assertEqual(await second, [])
        self.assertEqual(app.request_positions.await_count, 1)
        self.assertIsNone(broker._position_query_task)

    async def test_concurrent_position_queries_share_one_live_broker_read(self):
        started, release = asyncio.Event(), asyncio.Event()
        contract = SimpleNamespace(symbol="AFJKU", secType="STK", currency="USD")

        async def positions():
            started.set()
            await release.wait()
            return [{"account": "U1", "contract": contract, "position": 100, "average_cost": 1}]

        app = FakeExecutionApp([])
        app.request_positions = AsyncMock(side_effect=positions)
        app.get_cached_portfolio = Mock(return_value={})
        broker = IBBroker()
        broker._ib_app = app
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        first = asyncio.create_task(broker.get_positions({"symbols": ["OTHER"]}))
        await started.wait()
        second = asyncio.create_task(broker.get_positions())
        await asyncio.sleep(0)
        release.set()
        filtered, all_positions = await asyncio.gather(first, second)

        self.assertEqual(filtered, [])
        self.assertEqual(all_positions[0]["quantity"], 100)
        self.assertEqual(filtered.observed_at, all_positions.observed_at)
        self.assertTrue(all_positions.observed_at)
        self.assertEqual(app.request_positions.await_count, 1)
        await broker.get_positions()
        self.assertEqual(app.request_positions.await_count, 2)

    async def test_revision_moving_to_next_day_removes_previous_day_quantity(self):
        broker = IBBroker()
        broker._ib_app = FakeExecutionApp([
            _execution("cross.0.0", shares=10, side="BOT",
                       time="20261112 23:59:59 America/New_York"),
            _execution("cross.0.1", shares=10, side="BOT",
                       time="20261113 00:00:01 America/New_York"),
        ])
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"

        result = await broker.get_account_activity("2026-11-12")

        self.assertEqual(result["observed_activity"], [])

    async def test_valid_positions_do_not_wait_for_optional_portfolio_query(self):
        contract = SimpleNamespace(symbol="AFJKU", secType="STK", currency="USD")
        app = FakeExecutionApp([])
        app.request_positions = AsyncMock(return_value=[{
            "account": "U1", "contract": contract, "position": 100, "average_cost": 1,
        }])
        app.get_cached_portfolio = Mock(return_value={})
        app.request_portfolio = AsyncMock(side_effect=AssertionError("Optional network read"))
        broker = IBBroker()
        broker._ib_app = app
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"

        result = await broker.get_positions()

        self.assertEqual(result[0]["quantity"], 100)
        app.request_portfolio.assert_not_called()

    async def test_invalid_broker_position_is_rejected_before_becoming_zero(self):
        contract = SimpleNamespace(symbol="AFJKU", secType="STK", currency="USD")
        app = FakeExecutionApp([])
        app.request_positions = AsyncMock(return_value=[{
            "account": "U1", "contract": contract, "position": "invalid", "average_cost": 1,
        }])
        app.get_cached_portfolio = Mock(return_value={})
        app.request_portfolio = AsyncMock(return_value={})
        broker = IBBroker()
        broker._ib_app = app
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"

        with self.assertRaises(ValueError):
            await broker.get_positions()

    async def test_empty_query_is_not_trusted_without_verified_account_coverage(self):
        broker = IBBroker()
        broker._ib_app = FakeExecutionApp([])
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        result = await broker.get_account_activity("2026-11-12")
        self.assertEqual(result["quality"], "partial")
        self.assertFalse(result["has_trusted_data"])
        self.assertEqual(result["activity"], [])

    async def test_observed_snapshot_counts_external_fill_once_without_trusting_scope(self):
        items = [
            _execution("own-buy", shares=1741, side="BOT"),
            _execution("external-buy", shares=100, side="BOT"),
            _execution("external-buy", shares=100, side="BOT"),
            _execution("account-sell", shares=1841, side="SLD"),
        ]
        broker = IBBroker()
        broker._ib_app = FakeExecutionApp(items)
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        result = await broker.get_account_activity("2026-11-12")

        self.assertEqual(result["quality"], "partial")
        self.assertFalse(result["has_trusted_data"])
        self.assertEqual(
            result["observed_activity"],
            [{
                "symbol": "AFJKU",
                "buy_quantity": 1841.0,
                "sell_quantity": 1841.0,
                "execution_count": 3,
            }],
        )

    async def test_execution_revision_is_replaced_within_snapshot(self):
        broker = IBBroker()
        broker._ib_app = FakeExecutionApp([
            _execution("exec-1.0.0", shares=100, side="BOT"),
            _execution("exec-1.0.1", shares=80, side="BOT"),
        ])
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        result = await broker.get_account_activity("2026-11-12")

        self.assertEqual(result["quality"], "partial")
        self.assertEqual(result["observed_activity"][0]["buy_quantity"], 80)
        self.assertEqual(result["observed_activity"][0]["execution_count"], 1)

    async def test_account_change_during_query_does_not_publish_new_account_snapshot(
        self,
    ):
        broker = IBBroker()
        app = FakeExecutionApp([])

        async def change_account(_account):
            broker._account_id = "U2"
            broker._connection_generation += 1
            return []

        app.request_executions = change_account
        broker._ib_app = app
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        result = await broker.get_account_activity("2026-11-12")
        self.assertEqual(result["quality"], "unavailable")
        self.assertFalse(result["has_trusted_data"])

    async def test_external_execution_is_counted_without_parent_order(self):
        items = [
            _execution("exec-buy", shares=100, side="BOT"),
            _execution("exec-sell", shares=1841, side="SLD"),
            _execution("exec-buy-2", shares=1741, side="BOT"),
        ]
        broker = IBBroker()
        broker._ib_app = FakeExecutionApp(items)
        broker._connected = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        broker._account_verified = True

        result = await broker.get_account_activity("2026-11-12")

        self.assertEqual(result["quality"], "partial")
        self.assertFalse(result["has_trusted_data"])
        self.assertEqual(
            result["observed_activity"],
            [
                {
                    "symbol": "AFJKU",
                    "buy_quantity": 1841.0,
                    "sell_quantity": 1841.0,
                    "execution_count": 3,
                }
            ],
        )

    async def test_missing_identity_is_partial_and_has_no_trusted_initial_value(self):
        broker = IBBroker()
        broker._ib_app = FakeExecutionApp([_execution("", shares=100, side="BOT")])
        broker._connected = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        broker._account_verified = True

        result = await broker.get_account_activity("2026-11-12")

        self.assertEqual(result["quality"], "partial")
        self.assertFalse(result["has_trusted_data"])
        self.assertEqual(result["activity"], [])
        self.assertIn("missing_exec_id", result["note"])

    async def test_revised_execution_replaces_old_quantity(self):
        broker = IBBroker()
        broker._connected = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        broker._account_verified = True
        app = FakeExecutionApp([_execution("exec-1.0.0", shares=100, side="BOT")])
        broker._ib_app = app

        first = await broker.get_account_activity("2026-11-12")
        app.items = [_execution("exec-1.0.1", shares=80, side="BOT")]
        second = await broker.get_account_activity("2026-11-12")

        self.assertEqual(first["observed_activity"][0]["buy_quantity"], 100)
        self.assertEqual(second["observed_activity"][0]["buy_quantity"], 80)

    async def test_gateway_failure_has_no_server_persistent_fallback(self):
        broker = IBBroker()
        broker._connected = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        broker._account_verified = True

        broker._ib_app = FailingExecutionApp([])
        result = await broker.get_account_activity("2026-11-12")

        self.assertEqual(result["quality"], "unavailable")
        self.assertFalse(result["has_trusted_data"])
        self.assertEqual(result["activity"], [])

    async def test_disconnected_broker_has_no_server_persistent_fallback(self):
        broker = IBBroker()
        broker._connected = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        broker._account_verified = True

        broker._ib_app = None
        broker._connected = False
        broker._runtime_state = "disconnected"
        result = await broker.get_account_activity("2026-11-12")

        self.assertEqual(result["quality"], "unavailable")
        self.assertFalse(result["has_trusted_data"])

    async def test_utc_and_dst_boundaries_use_new_york_calendar_date(self):
        items = [
            _execution(
                "before-midnight",
                shares=10,
                side="BOT",
                time="2026-11-02T04:30:00+00:00",
            ),
            _execution(
                "after-midnight-edt",
                shares=20,
                side="BOT",
                time="20261102 00:30:00 America/New_York",
            ),
            _execution(
                "after-midnight-utc",
                shares=30,
                side="BOT",
                time="2026-11-02T05:30:00+00:00",
            ),
            _execution(
                "fall-back-ambiguous",
                shares=7,
                side="BOT",
                time="20261101 01:30:00 America/New_York",
            ),
        ]
        broker = IBBroker()
        broker._ib_app = FakeExecutionApp(items)
        broker._connected = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        broker._account_verified = True

        previous_day = await broker.get_account_activity("2026-11-01")
        current_day = await broker.get_account_activity("2026-11-02")

        self.assertEqual(previous_day["observed_activity"][0]["buy_quantity"], 17)
        self.assertEqual(current_day["observed_activity"][0]["buy_quantity"], 50)


class DailyActivityServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_verified_scope_publishes_actual_quantities_through_the_client_table(self):
        now = datetime(2026, 11, 12, 16, tzinfo=timezone.utc)
        day = "2026-11-12"
        rows = [
            _execution("avx-buy.0.01", shares=4200, side="BOT", time="20261112  01:00:00"),
            _execution("avx-buy.0.02", shares=4100, side="BOT", time="20261112  01:00:00"),
            _execution("avx-partial", shares=1300, side="BOT", time="20261112 08:00:00+0000"),
            _execution("avx-sell", shares=5400, side="SLD", time="2026-11-12T14:00:00Z"),
            _execution("previous-day", shares=999, side="BOT", time="2026-11-12T04:59:59Z"),
        ]
        rows.insert(1, rows[0])
        for row in rows:
            row["contract"].symbol = "AVX"
        app = FakeExecutionApp(rows)
        profile = json.dumps({
            "account": "U1", "host": "127.0.0.1", "port": 4001,
            "server_version": 200, "sdk_version": "test-sdk",
            "history_timezone": "America/New_York", "execution_timezone": "America/New_York",
        })
        with patch.dict("os.environ", {"TS_IB_ACTIVITY_SOURCE": profile}):
            broker = IBBroker()
        broker._ib_app = app
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        window = SimpleNamespace(
            session=session, _latest_quote_snapshot=lambda _symbol: {},
            _positions_observed_at=(now + timedelta(seconds=1)).isoformat(),
            _se_server_id="node-1", _profit_node="", _profit_display=None,
            _profit_last_tip=float("-inf"),
            positions_model=SimpleNamespace(set_rows=Mock()),
            metric_shares=(None, SimpleNamespace(setText=Mock())),
            metric_realized=(None, SimpleNamespace(setText=Mock())),
            metric_unrealized=(None, SimpleNamespace(setText=Mock())),
        )
        window._update_positions = MethodType(TradingTerminalQt._update_positions, window)
        window._start_profit_read = MethodType(TradingTerminalQt._start_profit_read, window)
        window._render_profit = MethodType(TradingTerminalQt._render_profit, window)

        async def refresh():
            response = await ws_server._handle_daily_activity_query(
                {"id": "query", "payload": {"trade_date": day}}, "test-session",
            )
            session._request_se = Mock(return_value=response)
            result = session.query_account_activity(trade_date=day)
            TradingTerminalQt._update_activity(window, {"activity": result.data, "meta": result.meta})
            return result, window.positions_model.set_rows.call_args.args[0]

        with (patch.object(ib, "_IB_SDK_VERSION", "test-sdk"),
              patch.object(ib, "datetime", wraps=datetime) as clock,
              patch.object(trading_svc, "_get_ready_broker", AsyncMock(return_value=(broker, None))),
              patch("Client.ui_qt.main_window._current_activity_day", return_value=day)):
            clock.now.return_value = now
            window._update_positions([])
            complete, displayed = await refresh()
            self.assertEqual(complete.meta["quality"], "complete")
            self.assertTrue(complete.meta["coverage"]["time_range_verified"])
            self.assertEqual(displayed[0][:4], ["AVX", 5400, 5400, 0])
            self.assertEqual(displayed[0][-1], 3)
            window.metric_unrealized[1].setText.assert_called_with("$+0.00")
            window.metric_realized[1].setText.assert_called_with("--")

            window._update_positions([{
                "symbol": "AVX", "qty": 0, "realized_today": -1085.18, "unrealized": 0,
            }])
            display_with_pnl = window.positions_model.set_rows.call_args.args[0]
            self.assertEqual(display_with_pnl[0][:4], ["AVX", 5400, 5400, 0])
            self.assertEqual(display_with_pnl[0][7], "--")
            window.metric_realized[1].setText.assert_called_with("--")
            TradingTerminalQt._update_realized_gross(window, {
                "trade_date": day,
                "by_symbol": {"AVX": Decimal("-1006.90")},
                "complete": True,
                "total": Decimal("-1006.90"),
            })
            self.assertEqual(window.positions_model.set_rows.call_args.args[0][0][7], "-1006.90")
            window.metric_realized[1].setText.assert_called_with("$-1006.90")
            window._update_positions([])

            # The same broker responds outside the verified deployment version.
            with patch.object(app, "serverVersion", return_value=201):
                partial, displayed = await refresh()
            self.assertEqual(partial.meta["quality"], "partial")
            self.assertFalse(partial.meta["coverage"]["account_scope_verified"])
            self.assertEqual(partial.meta["last_complete_at"], complete.meta["last_complete_at"])
            self.assertEqual(displayed[0][:4], ["AVX", 5400, 5400, 0])

            malformed = _execution("bad-fill", shares=25, side="BOT", time="20261112")
            app.items.append(malformed)
            partial, displayed = await refresh()
            self.assertEqual(partial.meta["quality"], "partial")
            self.assertIn("invalid_execution_time", partial.meta["coverage"]["note"])
            self.assertEqual(displayed[0][:4], ["AVX", 5400, 5400, 0])

            # A verified empty snapshot is a true zero on the remaining position.
            app.items.clear()
            window._update_positions([{"symbol": "AVX", "qty": 20}])
            empty, displayed = await refresh()
            self.assertEqual(empty.meta["quality"], "complete")
            self.assertEqual(displayed[0][:4], ["AVX", 0, 0, 20])
            self.assertEqual(displayed[0][-1], 0)

            # UTC midnight occurred after the ET day began and omitted its first hours.
            clock.now.return_value = datetime(2026, 11, 13, 1, tzinfo=timezone.utc)
            broker._activity_source = replace(broker._activity_source, history_zone=ZoneInfo("UTC"))
            partial, _ = await refresh()
            self.assertEqual(partial.meta["quality"], "partial")
            self.assertTrue(partial.meta["coverage"]["account_scope_verified"])
            self.assertFalse(partial.meta["coverage"]["time_range_verified"])

            # A request in flight at ET midnight cannot seed yesterday's cache.
            before = datetime(2026, 11, 13, 4, 59, 59, tzinfo=timezone.utc)
            clock.now.side_effect = [before, before + timedelta(seconds=2)]
            partial, _ = await refresh()
            self.assertEqual(partial.meta["quality"], "partial")
            self.assertFalse(partial.meta["coverage"]["time_range_verified"])

    async def test_gateway_timeout_is_retryable_through_service_and_client(self):
        app = FakeExecutionApp([])
        app.request_executions = AsyncMock(side_effect=TimeoutError("gateway timeout"))
        broker = IBBroker()
        broker._ib_app = app
        broker._connected = broker._account_verified = True
        broker._runtime_state = "ready"
        broker._account_id = "U1"
        with patch.object(trading_svc, "_get_ready_broker", AsyncMock(return_value=(broker, None))):
            response = await trading_svc.get_account_activity("2026-11-12")
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(return_value={"payload": response})

        result = session.query_account_activity(trade_date="2026-11-12")

        self.assertFalse(result.success)
        self.assertTrue(result.meta["retryable"])
        self.assertEqual(result.meta["quality"], "unavailable")

    async def test_position_service_preserves_broker_observation_time(self):
        class PositionRows(list):
            observed_at = "2026-11-12T14:00:00+00:00"

        broker = SimpleNamespace(
            get_positions=AsyncMock(return_value=PositionRows([{
                "symbol": "AAPL", "quantity": 10, "realized_today": -12.50,
            }])),
            effective_capabilities=lambda: {"positions": True},
        )
        with patch.object(trading_svc, "_get_ready_broker", AsyncMock(return_value=(broker, None))):
            result = await trading_svc.get_positions()

        self.assertEqual(result["observed_at"], PositionRows.observed_at)
        self.assertEqual(result["positions"], [{"symbol": "AAPL", "quantity": 10}])

    async def test_realized_gross_wss_exposes_only_verified_amounts(self):
        broker = SimpleNamespace(
            broker_type="tt", status_detail=lambda: {"account": {"account_number": "only-alice"}},
            is_connected=AsyncMock(return_value=True),
            get_realized_gross=AsyncMock(return_value={
                "by_symbol": {"AVX": "-1006.90", "AAPL": "30.1"},
                "complete": True,
                "total": 999,
                "commission": 78.28,
            }),
        )
        conn = {"auth": True, "username": "alice", "server_id": "gross-node", "session_id": "sid", "trader_id": 7}
        with (patch.object(trading_svc, "get_broker_snapshot", return_value=(broker, 1)),
              patch.dict(ws_server._connections, {object(): conn}, clear=True)):
            response = await ws_server._handle_realized_gross_query(
                {"id": "gross", "payload": {"username": "mallory", "trader_id": 13}}, "sid", "trace", conn,
            )

        self.assertEqual(broker.get_realized_gross.await_args.kwargs["trader_id"], 7)
        self.assertEqual(response["type"], "REALIZED_GROSS_RESPONSE")
        self.assertEqual(response["id"], "gross")
        self.assertEqual(response["payload"]["by_symbol"], {"AVX": "-1006.90", "AAPL": "30.1"})
        self.assertEqual(response["payload"]["total"], "-976.80")
        self.assertTrue(response["payload"]["complete"])
        self.assertNotIn("commission", response["payload"])

    async def test_replacement_discards_late_profit_and_reads_new_traders_own_orders(self):
        alice = {"auth": True, "username": "alice", "server_id": "gross-node", "session_id": "first", "trader_id": 7}
        bob = {**alice, "username": "bob", "session_id": "second", "trader_id": 13}

        async def during_read(day, *, trader_id, trader_since):
            if trader_id == 7:
                ws_server._connections[object()] = bob
                return {"complete": True, "by_symbol": {"XYZ": "300"}}
            return {"complete": True, "by_symbol": {"XYZ": "0"}}

        broker = SimpleNamespace(is_connected=AsyncMock(return_value=True), get_realized_gross=AsyncMock(side_effect=during_read))
        with (patch.object(trading_svc, "get_broker_snapshot", return_value=(broker, 1)),
              patch.dict(ws_server._connections, {object(): alice}, clear=True)):
            late = await ws_server._handle_realized_gross_query({}, "first", conn=alice)
            self.assertIsNone(late["payload"]["total"])
            current = await ws_server._handle_realized_gross_query({}, "second", conn=bob)
            self.assertEqual(current["payload"]["total"], "0")
            missing = await ws_server._handle_realized_gross_query({"payload": bob}, "second")
            self.assertIsNone(missing["payload"]["total"])
            self.assertEqual(broker.get_realized_gross.await_count, 2)

    async def test_old_sm_or_invalid_personal_identity_cannot_read_account_profit(self):
        broker = SimpleNamespace(get_realized_gross=AsyncMock())
        with patch.object(trading_svc, "get_broker_snapshot", return_value=(broker, 1)):
            for identity in (None, True, 0, "7"):
                with self.subTest(identity=identity):
                    conn = {"auth": True, "username": "alice", "server_id": "node", "session_id": "sid",
                            "trader_id": identity}
                    with patch.dict(ws_server._connections, {object(): conn}, clear=True):
                        result = await ws_server._handle_realized_gross_query(
                            {"payload": {"trader_id": 7}}, "sid", conn=conn,
                        )
                    self.assertFalse(result["payload"]["complete"])
                    self.assertIsNone(result["payload"]["total"])
            broker.get_realized_gross.assert_not_awaited()

    async def test_unavailable_ib_gross_never_reports_zero_or_net(self):
        broker = IBBroker()
        broker.is_connected = AsyncMock(return_value=True)
        with patch.object(trading_svc, "get_broker_snapshot", return_value=(broker, 1)):
            result = await trading_svc.get_realized_gross(trader_id=7)

        self.assertEqual(result["by_symbol"], {})
        self.assertIsNone(result["total"])
        self.assertFalse(result["complete"])

    async def test_gross_with_unknown_symbol_keeps_known_amounts_without_a_total(self):
        broker = SimpleNamespace(
            is_connected=AsyncMock(return_value=True),
            get_realized_gross=AsyncMock(return_value={
                "by_symbol": {"AAPL": 25, "AVX": None}, "complete": True,
            }),
        )
        with patch.object(trading_svc, "get_broker_snapshot", return_value=(broker, 1)):
            result = await trading_svc.get_realized_gross(trader_id=7)

        self.assertEqual(result["by_symbol"], {"AAPL": "25", "AVX": None})
        self.assertIsNone(result["total"])
        self.assertFalse(result["complete"])

    async def test_service_exposes_safe_account_activity_payload(self):
        broker = SimpleNamespace(
            effective_capabilities=lambda: {"account_activity": True},
            get_account_activity=AsyncMock(
                return_value={
                    "trade_date": "2026-11-12",
                    "account_scope": "scope-1",
                    "activity": [
                        {
                            "symbol": "AFJKU",
                            "buy_quantity": 1841,
                            "sell_quantity": 1841,
                            "execution_count": 3,
                        }
                    ],
                    "quality": "complete",
                    "observed_at": "2026-11-12T14:00:00+00:00",
                    "last_complete_at": "2026-11-12T14:00:00+00:00",
                    "has_trusted_data": True,
                    "coverage": {"state": "complete"},
                    "reconciliation": {
                        "state": "partial",
                        "reason": "non_trade_adjustments_missing",
                    },
                }
            ),
        )
        with (
            patch.object(
                trading_svc, "ensure_broker_connected", AsyncMock(return_value=True)
            ),
            patch.object(trading_svc, "get_current_broker", return_value=broker),
        ):
            result = await trading_svc.get_account_activity(
                trade_date="2026-11-12",
                session_id="sid",
                trace_id="trace",
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["code"], "ACCOUNT_ACTIVITY_OK")
        self.assertEqual(result["activity"][0]["buy_quantity"], 1841)
        self.assertEqual(result["reconciliation"]["state"], "partial")
        self.assertNotIn("account_id", result)

    async def test_unsupported_broker_does_not_fallback_to_order_history(self):
        broker = SimpleNamespace(
            effective_capabilities=lambda: {"account_activity": False}
        )
        with (
            patch.object(
                trading_svc, "ensure_broker_connected", AsyncMock(return_value=True)
            ),
            patch.object(trading_svc, "get_current_broker", return_value=broker),
        ):
            result = await trading_svc.get_account_activity(trace_id="trace")

        self.assertFalse(result["success"])
        self.assertEqual(result["code"], "ACCOUNT_ACTIVITY_NOT_SUPPORTED")

    async def test_wss_handler_exposes_read_only_daily_activity_response(self):
        payload = {
            "success": True,
            "code": "ACCOUNT_ACTIVITY_OK",
            "activity": [{"symbol": "AFJKU", "buy_quantity": 10}],
            "quality": "complete",
        }
        with patch.object(
            trading_svc, "get_account_activity", AsyncMock(return_value=payload)
        ):
            response = await ws_server._handle_daily_activity_query(
                {"id": "activity-1", "payload": {"trade_date": "2026-11-12"}},
                "sid",
                "trace",
                {"username": "user", "server_id": "node"},
            )

        self.assertEqual(response["type"], "DAILY_ACTIVITY_RESPONSE")
        self.assertEqual(response["id"], "activity-1")
        self.assertEqual(response["payload"], payload)


class DailyActivityClientTests(unittest.TestCase):
    def setUp(self):
        clock_patch = patch(
            "Client.ui_qt.main_window._current_activity_day", return_value="2026-11-12"
        )
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def test_missing_quantity_is_rejected_without_raising(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(
            return_value={
                "payload": {
                    "success": True,
                    "trade_date": "2026-11-12",
                    "account_scope": "s1",
                    "quality": "complete",
                    "has_trusted_data": True,
                    "activity": [{"symbol": "AFJKU"}],
                }
            }
        )
        result = session.query_account_activity(trade_date="2026-11-12")
        self.assertFalse(result.success)
        self.assertFalse(result.meta.get("has_trusted_data"))

    def test_cross_day_query_evicts_previous_day_memory_even_on_failure(self):
        session = TradingSession(SimpleNamespace())
        session._activity_scope = "s1"
        session._activity_cache[("s1", "2026-11-12")] = {"activity": [], "meta": {}}

        session.query_account_activity(trade_date="2026-11-13")

        self.assertEqual(session._activity_cache, {})

    def test_transport_reconnect_keeps_trusted_cache_until_logout(self):
        session = TradingSession(SimpleNamespace())
        session._activity_scope = "s1"
        session._activity_cache[("s1", "2026-11-12")] = {"activity": [], "meta": {}}

        session.bind_se_client(None)
        session.bind_se_client(SimpleNamespace(is_connected=True))

        self.assertEqual(len(session._activity_cache), 1)
        session.clear_local_auth()
        self.assertEqual(session._activity_cache, {})

    def test_unavailable_activity_response_is_failure_and_keeps_retryability(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(return_value={"payload": {
            "success": True, "quality": "unavailable", "account_scope": "s1",
            "trade_date": "2026-11-12", "activity": [], "retryable": True,
        }})

        result = session.query_account_activity(trade_date="2026-11-12")

        self.assertFalse(result.success)
        self.assertTrue(result.meta["retryable"])

    def test_partial_response_cannot_seed_a_trusted_cache(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(return_value={"payload": {
            "success": True, "quality": "partial", "has_trusted_data": True,
            "account_scope": "s1", "trade_date": "2026-11-12", "activity": [],
        }})

        result = session.query_account_activity(trade_date="2026-11-12")

        self.assertFalse(result.meta["has_trusted_data"])
        self.assertEqual(session._activity_cache, {})

    def test_sustained_warning_is_once_until_recovery(self):
        window = SimpleNamespace(_append_log=Mock(), _refresh_warning_times={})
        with patch("Client.ui_qt.main_window.time.monotonic", side_effect=[1, 200]):
            TradingTerminalQt._log_refresh_warning_once(window, "activity_partial", "数据不完整")
            TradingTerminalQt._log_refresh_warning_once(window, "activity_partial", "仍不完整")
        window._append_log.assert_called_once()

    def test_simultaneous_activity_and_position_outage_share_one_tip(self):
        window = SimpleNamespace(_append_log=Mock(), _refresh_warning_times={})
        with patch("Client.ui_qt.main_window.time.monotonic", side_effect=[1, 2]):
            TradingTerminalQt._log_refresh_warning_once(window, "positions_unavailable", "持仓失败")
            TradingTerminalQt._log_refresh_warning_once(window, "activity_unavailable", "成交失败")
        window._append_log.assert_called_once()

    def test_old_day_response_cannot_repopulate_new_day_cache(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)

        def request(*_args, **_kwargs):
            session.connected = False
            session.query_account_activity(trade_date="2026-11-13")
            return {"payload": {
                "success": True, "quality": "complete", "has_trusted_data": True,
                "account_scope": "s1", "trade_date": "2026-11-12", "activity": [],
            }}

        session._request_se = request
        result = session.query_account_activity(trade_date="2026-11-12")

        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "ACCOUNT_ACTIVITY_STALE")
        self.assertEqual(session._activity_cache, {})

    def test_invalid_new_account_reply_cannot_reuse_old_account_cache(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._activity_scope = "old"
        session._activity_cache[("old", "2026-11-12")] = {
            "activity": [{"symbol": "OLD", "qty_bot": 5}],
            "meta": {},
        }
        session._request_se = Mock(
            return_value={
                "payload": {
                    "success": True,
                    "trade_date": "2026-11-12",
                    "account_scope": "new",
                    "quality": "complete",
                    "has_trusted_data": True,
                    "activity": [
                        {
                            "symbol": "NEW",
                            "buy_quantity": "NaN",
                            "sell_quantity": 0,
                            "execution_count": 1,
                        }
                    ],
                }
            }
        )
        result = session.query_account_activity(trade_date="2026-11-12")
        self.assertFalse(result.meta.get("has_trusted_data"))
        self.assertEqual(result.data, [])

    def test_disconnect_keeps_account_activity_mode_and_trusted_fallback(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.set_broker_detail(
            {"connected": True, "capabilities": {"account_activity": True}}
        )
        session._activity_scope = "s1"
        session._activity_cache[("s1", "2026-11-12")] = {
            "activity": [{"symbol": "AFJKU", "qty_bot": 5}],
            "meta": {"trade_date": "2026-11-12", "account_scope": "s1"},
        }
        session.set_broker_detail(
            {"connected": False, "capabilities": {"account_activity": False}}
        )
        self.assertTrue(session.uses_account_activity())
        result = session.query_account_activity(trade_date="2026-11-12")
        self.assertFalse(result.success)
        self.assertTrue(result.meta["has_trusted_data"])
        self.assertEqual(result.data[0]["qty_bot"], 5)

    def test_old_day_activity_cannot_be_displayed_as_today(self):
        window = self._window()
        with patch(
            "Client.ui_qt.main_window._current_activity_day", return_value="2026-11-13"
        ):
            TradingTerminalQt._update_activity(
                window,
                {
                    "activity": [{"symbol": "AFJKU", "qty_bot": 5}],
                    "meta": {
                        "trade_date": "2026-11-12",
                        "quality": "complete",
                        "has_trusted_data": True,
                    },
                },
            )
        self.assertFalse(window._activity_meta["has_trusted_data"])
        self.assertEqual(window._activity_by_symbol, {})

    def test_unknown_unrealized_total_is_not_zero(self):
        window = self._window()
        window._update_positions([{"symbol": "AFJKU", "qty": 0, "unrealized": None}])
        window.metric_unrealized[1].setText.assert_called_with("--")

    def test_activity_without_position_snapshot_keeps_quantity_unknown(self):
        window = self._window()
        TradingTerminalQt._update_activity(
            window,
            {
                "activity": [
                    {"symbol": "AFJKU", "qty_bot": 10, "qty_sld": 10, "exes": 2}
                ],
                "meta": {
                    "trade_date": "2026-11-12",
                    "quality": "complete",
                    "has_trusted_data": True,
                },
            },
        )
        row = window.positions_model.set_rows.call_args.args[0][0]
        self.assertEqual(row[3], "--")
        window.metric_shares[1].setText.assert_called_with("--")

    def test_midnight_expires_statistics_without_discarding_broker_positions(self):
        from types import MethodType

        window = self._window()
        window._update_activity = MethodType(TradingTerminalQt._update_activity, window)
        window._update_positions([{"symbol": "AFJKU", "qty": 5}])
        window._activity_meta = {
            "trade_date": "2026-11-11",
            "quality": "complete",
            "has_trusted_data": True,
        }
        window._activity_by_symbol = {"AFJKU": {"qty_bot": 100}}
        TradingTerminalQt._expire_activity_day(window)
        row = window.positions_model.set_rows.call_args.args[0][0]
        self.assertEqual(row[1:4], ["--", "--", 5])

    def test_partial_reply_keeps_same_day_trusted_client_cache(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(
            side_effect=[
                {
                    "payload": {
                        "success": True,
                        "trade_date": "2026-11-12",
                        "account_scope": "s1",
                        "quality": "complete",
                        "has_trusted_data": True,
                        "observed_at": "2026-11-12T14:01:00+00:00",
                        "last_complete_at": "t1",
                        "activity": [
                            {
                                "symbol": "AFJKU",
                                "buy_quantity": 10,
                                "sell_quantity": 10,
                                "execution_count": 2,
                            }
                        ],
                    }
                },
                {
                    "payload": {
                        "success": True,
                        "trade_date": "2026-11-12",
                        "account_scope": "s1",
                        "quality": "partial",
                        "has_trusted_data": False,
                        "observed_at": "2026-11-12T14:02:00+00:00",
                        "activity": [],
                    }
                },
            ]
        )
        session.query_account_activity(trade_date="2026-11-12")
        result = session.query_account_activity(trade_date="2026-11-12")
        self.assertTrue(result.meta["has_trusted_data"])
        self.assertEqual(result.meta["quality"], "partial")
        self.assertEqual(result.meta["last_complete_at"], "t1")
        self.assertEqual(result.meta["observed_at"], "2026-11-12T14:01:00+00:00")
        self.assertEqual(result.data[0]["qty_bot"], 10)

    def test_connection_change_during_activity_fetch_cannot_repopulate_cache(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        started, release = threading.Event(), threading.Event()

        def request(*_args, **_kwargs):
            started.set()
            if not release.wait(2):
                raise TimeoutError("Test worker was not released")
            return {
                "payload": {
                    "success": True,
                    "trade_date": "2026-11-12",
                    "account_scope": "s1",
                    "quality": "complete",
                    "has_trusted_data": True,
                    "activity": [],
                }
            }

        session._request_se = request
        worker = threading.Thread(
            target=lambda: session.query_account_activity(trade_date="2026-11-12")
        )
        worker.start()
        try:
            self.assertTrue(started.wait(1))
            session.bind_se_client(None)
        finally:
            release.set()
            worker.join(2)
        self.assertEqual(session._activity_scope, "")
        self.assertEqual(session._activity_cache, {})

    def test_malformed_activity_row_must_not_be_trusted_as_zero(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(
            return_value={
                "payload": {
                    "success": True,
                    "trade_date": "2026-11-12",
                    "account_scope": "s1",
                    "quality": "complete",
                    "has_trusted_data": True,
                    "activity": [
                        {
                            "symbol": "AFJKU",
                            "buy_quantity": "NaN",
                            "sell_quantity": 0,
                            "execution_count": 1,
                        }
                    ],
                }
            }
        )
        result = session.query_account_activity(trade_date="2026-11-12")
        self.assertFalse(result.success)
        self.assertFalse(result.meta.get("has_trusted_data"))

    @staticmethod
    def _window():
        from types import MethodType

        window = SimpleNamespace(
            session=SimpleNamespace(
                has_broker_capability=lambda name: name == "account_activity"
            ),
            _positions_raw=[],
            _broker_positions_raw=[],
            _activity_by_symbol={},
            _activity_meta={},
            _latest_quote_snapshot=lambda _symbol: {},
            positions_model=SimpleNamespace(set_rows=Mock()),
            metric_shares=(None, SimpleNamespace(setText=Mock())),
            metric_realized=(None, SimpleNamespace(setText=Mock())),
            metric_unrealized=(None, SimpleNamespace(setText=Mock())),
            _log_user_error_once=Mock(),
        )
        window._update_positions = MethodType(
            TradingTerminalQt._update_positions, window
        )
        return window

    def test_activity_arriving_after_empty_positions_creates_closed_activity_row(self):
        window = self._window()
        window._positions_observed_at = "2026-11-12T14:00:01+00:00"
        window._update_positions([])
        TradingTerminalQt._update_activity(
            window,
            {
                "activity": [
                    {"symbol": "AFJKU", "qty_bot": 10, "qty_sld": 10, "exes": 2}
                ],
                "meta": {
                    "trade_date": "2026-11-12",
                    "quality": "complete",
                    "has_trusted_data": True,
                    "observed_at": "2026-11-12T14:00:00+00:00",
                },
            },
        )
        rows = window.positions_model.set_rows.call_args.args[0]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0:4], ["AFJKU", 10, 10, 0])

    def test_newer_activity_does_not_synthesize_zero_from_older_positions(self):
        window = self._window()
        window._positions_observed_at = "2026-11-12T14:00:00+00:00"
        window._update_positions([])
        TradingTerminalQt._update_activity(
            window,
            {
                "activity": [
                    {"symbol": "AFJKU", "qty_bot": 10, "qty_sld": 0, "exes": 1}
                ],
                "meta": {
                    "trade_date": "2026-11-12",
                    "quality": "complete",
                    "has_trusted_data": True,
                    "observed_at": "2026-11-12T14:00:02+00:00",
                },
            },
        )
        rows = window.positions_model.set_rows.call_args.args[0]
        self.assertEqual(rows[0][0:3], ["AFJKU", 10, 0])
        self.assertEqual(rows[0][3], "--")
        window.metric_shares[1].setText.assert_called_with("--")

    def test_unsynchronized_reconciliation_does_not_warn_as_imbalance(self):
        status = []
        logger = Mock()
        window = SimpleNamespace(
            _positions_snapshot_received=True,
            _positions_observed_at="2026-11-12T14:00:00+00:00",
            _activity_status_label=SimpleNamespace(
                setText=status.append, setVisible=lambda _visible: None
            ),
            positions_table=SimpleNamespace(setToolTip=lambda _value: None),
            metric_shares=(SimpleNamespace(setToolTip=lambda _value: None), SimpleNamespace()),
            _positions_raw=[],
            _activity_meta={},
            _activity_by_symbol={},
            _log_user_error_once=logger,
            _update_positions=lambda *_args, **_kwargs: None,
        )

        TradingTerminalQt._update_activity(
            window,
            {
                "activity": [],
                "meta": {
                    "trade_date": "2026-11-12",
                    "quality": "complete",
                    "has_trusted_data": True,
                    "observed_at": "2026-11-12T14:00:02+00:00",
                    "reconciliation": {
                        "state": "mismatch",
                        "evidence_complete": True,
                        "opening_position_complete": True,
                        "execution_coverage_complete": True,
                        "non_trade_changes_complete": True,
                        "observed_at": "2026-11-12T14:00:02+00:00",
                    },
                },
            },
        )

        logger.assert_not_called()
        self.assertIn("持仓对账待核对", status[-1])

    def test_reconciliation_warns_only_with_complete_same_time_evidence(self):
        from types import MethodType

        timestamp = "2026-11-12T14:00:00+00:00"
        append = Mock()
        window = SimpleNamespace(
            _positions_snapshot_received=True,
            _positions_observed_at=timestamp,
            _refresh_warning_times={},
            _append_log=append,
            _positions_raw=[],
            _activity_meta={},
            _activity_by_symbol={},
            _activity_status_label=SimpleNamespace(
                setText=lambda _value: None, setVisible=lambda _visible: None
            ),
            positions_table=SimpleNamespace(setToolTip=lambda _value: None),
            metric_shares=(SimpleNamespace(setToolTip=lambda _value: None), SimpleNamespace()),
            _update_positions=lambda *_args, **_kwargs: None,
        )
        window._log_refresh_warning_once = MethodType(
            TradingTerminalQt._log_refresh_warning_once, window
        )

        TradingTerminalQt._update_activity(
            window,
            {
                "activity": [],
                "meta": {
                    "trade_date": "2026-11-12",
                    "quality": "complete",
                    "has_trusted_data": True,
                    "observed_at": timestamp,
                    "reconciliation": {
                        "state": "mismatch",
                        "observed_at": timestamp,
                        "evidence_complete": True,
                        "opening_position_complete": True,
                        "execution_coverage_complete": True,
                        "non_trade_changes_complete": True,
                    },
                },
            },
        )

        append.assert_called_once()
        self.assertEqual(append.call_args.args[1], "warn")

    def test_activity_only_row_disappears_after_new_empty_day_result(self):
        window = self._window()
        window._activity_meta = {
            "trade_date": "2026-11-12",
            "quality": "complete",
            "has_trusted_data": True,
        }
        window._activity_by_symbol = {
            "AFJKU": {"qty_bot": 10, "qty_sld": 10, "exes": 2}
        }
        window._update_positions([])
        TradingTerminalQt._update_activity(
            window,
            {
                "activity": [],
                "meta": {
                    "trade_date": "2026-11-12",
                    "quality": "partial",
                    "has_trusted_data": False,
                },
            },
        )
        self.assertEqual(window.positions_model.set_rows.call_args.args[0], [])

    def test_wrong_date_activity_response_is_rejected(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(
            return_value={
                "payload": {
                    "success": True,
                    "trade_date": "2026-11-11",
                    "account_scope": "scope-1",
                    "quality": "complete",
                    "has_trusted_data": True,
                    "activity": [],
                }
            }
        )
        result = session.query_account_activity(trade_date="2026-11-12")
        self.assertFalse(result.success)
        self.assertFalse(result.meta.get("has_trusted_data"))

    def test_client_keeps_trusted_snapshot_when_next_query_times_out(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(
            side_effect=[
                {
                    "payload": {
                        "success": True,
                        "trade_date": "2026-11-12",
                        "account_scope": "scope-1",
                        "quality": "complete",
                        "has_trusted_data": True,
                        "observed_at": "2026-11-12T14:00:00+00:00",
                        "last_complete_at": "2026-11-12T14:00:00+00:00",
                        "activity": [
                            {
                                "symbol": "AFJKU",
                                "buy_quantity": 1841,
                                "sell_quantity": 1841,
                                "execution_count": 3,
                            }
                        ],
                        "reconciliation": {
                            "state": "unavailable",
                            "reason": "opening_position_missing",
                        },
                    }
                },
                None,
            ]
        )

        first = session.query_account_activity(trade_date="2026-11-12")
        second = session.query_account_activity(trade_date="2026-11-12")

        self.assertTrue(first.success)
        self.assertEqual(first.data[0]["qty_bot"], 1841)
        self.assertEqual(first.meta["reconciliation"]["state"], "unavailable")
        self.assertFalse(second.success)
        self.assertEqual(second.meta["quality"], "unavailable")
        self.assertTrue(second.meta["has_trusted_data"])
        self.assertEqual(second.data[0]["qty_sld"], 1841)

    def test_positions_query_does_not_request_orders(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(
            return_value={
                "payload": {
                    "success": True,
                    "positions": [
                        {
                            "symbol": "AFJKU",
                            "quantity": 0,
                            "direction": "Long",
                            "average_open_price": 0,
                            "close_price": 1.0,
                            "realized_today": 0,
                            "unrealized": 0,
                        }
                    ],
                }
            }
        )

        result = session.query_positions()

        self.assertTrue(result.success)
        self.assertEqual(result.data[0]["symbol"], "AFJKU")
        self.assertEqual(session._request_se.call_args.args[0], "POSITION_QUERY")

    def test_positions_query_preserves_observation_time_and_missing_pnl(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(
            return_value={
                "payload": {
                    "success": True,
                    "observed_at": "2026-11-12T14:00:00+00:00",
                    "positions": [
                        {
                            "symbol": "AFJKU",
                            "quantity": 100,
                            "average_open_price": 1.25,
                            "realized_today": "invalid",
                            "unrealized": None,
                        }
                    ],
                }
            }
        )

        result = session.query_positions()

        self.assertTrue(result.success)
        self.assertEqual(result.data[0]["qty"], 100)
        self.assertIsNone(result.data[0]["realized_today"])
        self.assertIsNone(result.data[0]["unrealized"])
        self.assertEqual(result.meta["observed_at"], "2026-11-12T14:00:00+00:00")

    def test_invalid_position_quantity_does_not_become_successful_empty_snapshot(self):
        session = TradingSession(SimpleNamespace())
        session.connected = True
        session.has_broker_capability = Mock(return_value=True)
        session._request_se = Mock(
            return_value={
                "payload": {
                    "success": True,
                    "positions": [{"symbol": "AFJKU", "quantity": "NaN"}],
                }
            }
        )

        result = session.query_positions()

        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "POSITION_INVALID_DATA")

    def test_refresh_warning_cooldown_is_per_class_and_two_minutes(self):
        append = Mock()
        window = SimpleNamespace(_append_log=append, _refresh_warning_times={})

        with patch(
            "Client.ui_qt.main_window.time.monotonic",
            side_effect=[10.0, 129.0, 130.0, 131.0],
        ):
            TradingTerminalQt._log_refresh_warning_once(window, "activity", "活动不可用")
            TradingTerminalQt._clear_refresh_warning(window, "activity")
            TradingTerminalQt._log_refresh_warning_once(window, "activity", "活动仍不可用")
            TradingTerminalQt._clear_refresh_warning(window, "activity")
            TradingTerminalQt._log_refresh_warning_once(window, "activity", "活动再次不可用")
            TradingTerminalQt._log_refresh_warning_once(window, "positions", "持仓不可用")

        self.assertEqual(append.call_count, 3)

    def test_ui_uses_activity_values_and_does_not_turn_missing_pnl_into_zero(self):
        rows = []
        realized_text = []
        window = SimpleNamespace(
            session=SimpleNamespace(
                has_broker_capability=lambda name: name == "account_activity"
            ),
            _activity_meta={
                "trade_date": "2026-11-12",
                "quality": "complete",
                "has_trusted_data": True,
            },
            _activity_by_symbol={
                "AFJKU": {"qty_bot": 1841, "qty_sld": 1841, "exes": 3}
            },
            _positions_raw=[],
            _latest_quote_snapshot=lambda _symbol: {},
            positions_model=SimpleNamespace(set_rows=lambda value: rows.extend(value)),
            metric_shares=(None, SimpleNamespace(setText=lambda _value: None)),
            metric_realized=(None, SimpleNamespace(setText=realized_text.append)),
            metric_unrealized=(None, SimpleNamespace(setText=lambda _value: None)),
            _log_user_error_once=lambda *_args, **_kwargs: None,
        )

        TradingTerminalQt._update_positions(
            window,
            [
                {
                    "symbol": "AFJKU",
                    "qty": 0,
                    "direction": "Long",
                    "avg_open": 0,
                    "close_px": 0,
                    "realized_today": None,
                    "unrealized": None,
                }
            ],
        )

        self.assertEqual(rows[0][1:3], [1841, 1841])
        self.assertEqual(rows[0][8], 3)
        self.assertEqual(rows[0][7], "--")
        self.assertEqual(realized_text[-1], "--")

    def test_ui_exposes_activity_quality_and_result_time(self):
        tooltips = []

        class TooltipWidget:
            def setToolTip(self, value):
                tooltips.append(value)

        window = SimpleNamespace(
            _positions_raw=[],
            positions_table=TooltipWidget(),
            metric_shares=(TooltipWidget(), SimpleNamespace()),
            _log_user_error_once=lambda *_args, **_kwargs: None,
        )

        TradingTerminalQt._update_activity(
            window,
            {
                "activity": [],
                "meta": {
                    "trade_date": "2026-11-12",
                    "quality": "unavailable",
                    "has_trusted_data": True,
                    "last_complete_at": "2026-11-12T14:00:00+00:00",
                    "coverage": {"note": "全账户和日期覆盖待Gateway验收"},
                },
            },
        )

        self.assertEqual(len(tooltips), 2)
        self.assertIn("暂不可用", tooltips[0])
        self.assertIn("2026-11-12T14:00:00+00:00", tooltips[0])
        self.assertIn("全账户和日期覆盖待Gateway验收", tooltips[0])


class DailyActivityRefreshTests(unittest.TestCase):
    def test_new_generation_is_not_blocked_by_old_retry(self):
        jobs, generation, timers = [], [1], []
        session = SimpleNamespace(query_today_activity=Mock(
            return_value=QueryResult(False, error_code="POSITION_QUERY_TIMEOUT")
        ))
        coordinator = OrderRefreshCoordinator(
            session_provider=lambda: session,
            generation_provider=lambda: generation[0], background_runner=jobs.append,
        )
        with patch("Client.ui_qt.order_refresh_coordinator.QTimer.singleShot",
                   side_effect=lambda delay, callback: timers.append((delay, callback))):
            coordinator.refresh_positions()
            jobs.pop(0)()
            generation[0] = 2
            coordinator.refresh_positions()
            self.assertEqual(len(jobs), 1)
            timers.pop(0)[1]()
            self.assertFalse(coordinator._position_retry_pending)

    def test_failed_retry_does_not_schedule_immediate_pending_rerun(self):
        jobs, timers = [], []
        session = SimpleNamespace(query_today_activity=Mock(
            return_value=QueryResult(False, error_code="POSITION_QUERY_TIMEOUT")
        ))
        coordinator = OrderRefreshCoordinator(
            session_provider=lambda: session,
            generation_provider=lambda: 1, background_runner=jobs.append,
        )
        with patch("Client.ui_qt.order_refresh_coordinator.QTimer.singleShot",
                   side_effect=lambda delay, callback: timers.append((delay, callback))):
            coordinator.refresh_positions()
            jobs.pop(0)()
            timers.pop(0)[1]()
            coordinator.refresh_positions()
            jobs.pop(0)()
            self.assertEqual(timers, [])

    def test_activity_transient_failure_metadata_triggers_retry(self):
        jobs, timers = [], []
        session = SimpleNamespace(
            uses_account_activity=lambda: True,
            query_account_activity=Mock(return_value=QueryResult(
                False, error_code="ACCOUNT_ACTIVITY_UNAVAILABLE",
                meta={"retryable": False},
            )),
        )
        coordinator = OrderRefreshCoordinator(
            session_provider=lambda: session,
            generation_provider=lambda: 1, background_runner=jobs.append,
        )
        with patch("Client.ui_qt.order_refresh_coordinator.QTimer.singleShot",
                   side_effect=lambda delay, callback: timers.append((delay, callback))):
            coordinator.refresh_activity()
            jobs.pop(0)()
        self.assertEqual(timers, [])

    @staticmethod
    def _coordinator():
        jobs, generation = [], [1]
        session = SimpleNamespace(
            uses_account_activity=lambda: True,
            has_broker_capability=lambda _name: False,
            query_positions=Mock(
                return_value=QueryResult(True, [{"symbol": "AFJKU", "qty": 5}])
            ),
            query_today_activity=Mock(
                side_effect=AssertionError("Legacy statistics must not run")
            ),
            query_account_activity=Mock(
                return_value=QueryResult(
                    False,
                    meta={
                        "trade_date": "2026-11-12",
                        "quality": "unavailable",
                        "has_trusted_data": False,
                    },
                )
            ),
        )
        coordinator = OrderRefreshCoordinator(
            session_provider=lambda: session,
            generation_provider=lambda: generation[0],
            background_runner=jobs.append,
        )
        return coordinator, session, jobs, generation

    def test_positions_complete_without_waiting_for_activity_even_during_outage(self):
        coordinator, session, jobs, _generation = self._coordinator()
        received = []
        coordinator.positions_ready.connect(
            lambda positions, _err: received.extend(positions)
        )
        coordinator.refresh_positions()
        self.assertEqual(len(jobs), 2)
        jobs[1]()  # Only run positions. The activity job remains pending.
        self.assertEqual(received[0]["qty"], 5)
        session.query_account_activity.assert_not_called()
        session.query_today_activity.assert_not_called()

    def test_activity_reset_discards_old_completion_and_preserves_new_request(self):
        coordinator, _session, jobs, generation = self._coordinator()
        received = []
        coordinator.activity_ready.connect(received.append)
        coordinator.refresh_activity()
        coordinator.reset()
        generation[0] += 1
        coordinator.refresh_activity()
        jobs[0]()
        self.assertEqual(received, [])
        self.assertIsNotNone(coordinator._activity_in_flight)
        jobs[1]()
        self.assertEqual(len(received), 1)
        self.assertIsNone(coordinator._activity_in_flight)

    def test_event_burst_does_not_restart_debounce_timer(self):
        starts = []
        coordinator = OrderRefreshCoordinator(
            session_provider=lambda: SimpleNamespace(),
            generation_provider=lambda: 1,
            background_runner=lambda _job: None,
        )
        coordinator._event_timer = SimpleNamespace(
            start=lambda delay: starts.append(delay), stop=lambda: None
        )

        coordinator._queue_event_refresh(positions=True)
        coordinator._queue_event_refresh(orders=True)
        coordinator._queue_event_refresh(activity=True)

        self.assertEqual(starts, [300])

    def test_position_event_refreshes_activity_only_once(self):
        jobs = []
        session = SimpleNamespace(
            uses_account_activity=lambda: True,
            query_positions=Mock(return_value=QueryResult(True, [])),
            query_account_activity=Mock(return_value=QueryResult(True, [])),
        )
        coordinator = OrderRefreshCoordinator(
            session_provider=lambda: session,
            generation_provider=lambda: 1,
            background_runner=jobs.append,
        )

        coordinator._queue_event_refresh(positions=True, activity=True)
        coordinator._flush_event_refresh()
        for job in jobs:
            job()

        session.query_positions.assert_called_once()
        session.query_account_activity.assert_called_once()

    def test_transient_position_failure_schedules_exactly_one_delayed_retry(self):
        jobs = []
        timers = []
        session = SimpleNamespace(
            uses_account_activity=lambda: False,
            query_today_activity=Mock(
                side_effect=[
                    QueryResult(False, error_code="POSITION_QUERY_TIMEOUT"),
                    QueryResult(True, [{"symbol": "AFJKU", "qty": 5}]),
                ]
            ),
        )
        coordinator = OrderRefreshCoordinator(
            session_provider=lambda: session,
            generation_provider=lambda: 1,
            background_runner=jobs.append,
        )

        with patch(
            "Client.ui_qt.order_refresh_coordinator.QTimer.singleShot",
            side_effect=lambda delay, callback: timers.append((delay, callback)),
        ):
            coordinator.refresh_positions()
            jobs.pop(0)()
            self.assertEqual([delay for delay, _ in timers], [2000])
            timers.pop(0)[1]()
            jobs.pop(0)()

        self.assertEqual(session.query_today_activity.call_count, 2)
        self.assertEqual(timers, [])

    def test_transient_activity_failure_schedules_exactly_one_delayed_retry(self):
        jobs = []
        timers = []
        session = SimpleNamespace(
            uses_account_activity=lambda: True,
            query_account_activity=Mock(
                side_effect=[
                    QueryResult(False, error_code="ACCOUNT_ACTIVITY_TIMEOUT"),
                    QueryResult(True, [], meta={"quality": "partial"}),
                ]
            ),
        )
        coordinator = OrderRefreshCoordinator(
            session_provider=lambda: session,
            generation_provider=lambda: 1,
            background_runner=jobs.append,
        )

        with patch(
            "Client.ui_qt.order_refresh_coordinator.QTimer.singleShot",
            side_effect=lambda delay, callback: timers.append((delay, callback)),
        ):
            coordinator.refresh_activity()
            jobs.pop(0)()
            self.assertEqual([delay for delay, _ in timers], [2000])
            timers.pop(0)[1]()
            jobs.pop(0)()

        self.assertEqual(session.query_account_activity.call_count, 2)
        self.assertEqual(timers, [])


if __name__ == "__main__":
    unittest.main()
