import datetime
from decimal import Decimal
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from Client.services.trading_session import QueryResult, TradingSession
from Client.ui_qt.main_window import DataTableModel, TradingTerminalQt
from Client.ui_qt.order_refresh_coordinator import OrderRefreshCoordinator


@pytest.fixture
def profit_window(monkeypatch):
    day = datetime.datetime.now(TradingSession(Mock())._ET).date().isoformat()
    clock = SimpleNamespace(now=100.0, day=day)
    monkeypatch.setattr("Client.ui_qt.main_window._current_activity_day", lambda: clock.day)
    monkeypatch.setattr("Client.ui_qt.main_window.time", SimpleNamespace(monotonic=lambda: clock.now))
    window = SimpleNamespace(
        _se_server_id="node-1", _profit_node="", _profit_display=None,
        _profit_last_tip=float("-inf"), _realized_gross={}, _broker_positions_raw=[],
        _positions_snapshot_received=True, _profit_status_label=Mock(), _show_weak_tip=Mock(),
        _order_refresh=Mock(), positions_model=Mock(),
        metric_realized=(None, Mock()), metric_shares=(None, Mock()), metric_unrealized=(None, Mock()),
    )
    for method in (
        "_start_profit_read", "_invalidate_profit", "_update_realized_gross", "_render_profit",
        "_update_positions", "_expire_activity_day",
    ):
        setattr(window, method, MethodType(getattr(TradingTerminalQt, method), window))
    return window, clock


def _gross_snapshot(day, rows, *, status="pending", reasons=None):
    rows = {symbol: Decimal(amount) if amount is not None else None for symbol, amount in rows.items()}
    complete = all(amount is not None for amount in rows.values())
    return {
        "trade_date": day, "by_symbol": rows, "scope_complete": True, "complete": complete,
        "total": sum(rows.values(), Decimal(0)) if complete else None,
        "status": status, "by_symbol_status": reasons or {},
    }


def _displayed_stock_profits(window):
    return {row[0]: row[7] for row in window.positions_model.set_rows.call_args.args[0]}


def test_missing_legacy_realized_pnl_keeps_position_available():
    session = TradingSession(Mock())
    session.connected = True
    session._se_client = Mock(is_connected=True)
    session.set_broker_detail({"connected": True, "capabilities": {"positions": True}})
    session._request_se = Mock(return_value={"payload": {"success": True, "positions": [
        {"symbol": "AAPL", "quantity": 10, "average_open_price": 5, "close_price": 6},
    ]}})
    session._request_raw_orders = Mock(return_value=[])

    result = session.query_today_activity()

    assert result.success
    assert result.data[0]["qty"] == 10
    assert result.data[0]["unrealized"] == 10


def test_legacy_ts_positions_do_not_substitute_broker_profit(profit_window):
    window, _ = profit_window
    window._latest_quote_snapshot = lambda _symbol: {}
    session = TradingSession(Mock())
    session.connected = True
    session._se_client = Mock(is_connected=True)
    session.set_broker_detail({"connected": True, "capabilities": {"positions": True}})
    session._request_se = Mock(return_value={"payload": {"success": True, "positions": [
        {"symbol": "AAPL", "quantity": 10, "average_open_price": 5, "close_price": 6, "realized_today": 7},
    ]}})
    session._request_raw_orders = Mock(return_value=[])
    window.session = session

    result = session.query_today_activity()
    assert result.success
    assert session.query_realized_gross() == {}
    window._update_positions(result.data)

    assert window.positions_model.set_rows.call_args.args[0][0][3] == 10
    assert _displayed_stock_profits(window) == {"AAPL": "--"}
    window.metric_realized[1].setText.assert_called_with("--")


def test_realized_gross_requires_capability_and_matching_day():
    session = TradingSession(Mock())
    session.connected = True
    session._se_client = Mock(is_connected=True)
    session._request_se = Mock()
    assert session.query_realized_gross() == {}
    session._request_se.assert_not_called()

    session.set_broker_detail({"connected": True, "capabilities": {"realized_gross": True}})
    today = datetime.datetime.now(session._ET).date().isoformat()
    session._request_se.return_value = {"payload": {
        "success": True, "trade_date": today, "complete": True, "total": "0.00",
        "by_symbol": {"AAPL": "10.01", "IBM": "-10.01"},
    }}
    result = session.query_realized_gross()
    assert result["trade_date"] == today
    assert result["total"] == 0
    assert str(result["by_symbol"]["AAPL"]) == "10.01"

    session._request_se.return_value["payload"].update(
        complete=False, by_symbol={"AAPL": "10.01", "IBM": None},
    )
    result = session.query_realized_gross()
    assert result["total"] is None
    assert result["by_symbol"]["IBM"] is None
    assert str(result["by_symbol"]["AAPL"]) == "10.01"

    session._request_se.return_value["payload"]["trade_date"] = "2000-01-01"
    assert session.query_realized_gross() == {}


def test_positions_refresh_finishes_while_gross_is_pending_and_reset_discards_gross():
    workers = []
    session = SimpleNamespace(
        has_broker_capability=lambda name: name in {"positions", "realized_gross"},
        query_today_activity=Mock(return_value=QueryResult(True, [{"symbol": "AAPL"}])),
        query_realized_gross=Mock(return_value={"trade_date": "2026-11-12"}),
    )
    coordinator = OrderRefreshCoordinator(
        session_provider=lambda: session,
        generation_provider=lambda: 1,
        background_runner=workers.append,
    )
    displayed_positions = []
    displayed_gross = []
    coordinator.positions_ready.connect(lambda rows, _error: displayed_positions.extend(rows))
    coordinator.realized_gross_ready.connect(displayed_gross.append)

    coordinator.refresh_positions()
    gross_worker, positions_worker = workers
    positions_worker()
    assert displayed_positions == [{"symbol": "AAPL"}]
    assert displayed_gross == []

    coordinator.reset()
    gross_worker()
    assert displayed_gross == []


def test_closed_symbol_keeps_verified_gross_without_changing_position_metrics(monkeypatch):
    monkeypatch.setattr("Client.ui_qt.main_window._current_activity_day", lambda: "2026-11-12")
    window = SimpleNamespace(
        _broker_positions_raw=[],
        _positions_snapshot_received=True,
        _realized_gross={
            "trade_date": "2026-11-12", "complete": True,
            "by_symbol": {"AVX": Decimal("-1006.90")}, "total": Decimal("-1006.90"),
        },
        positions_model=Mock(),
        metric_realized=(None, Mock()),
        metric_shares=(None, Mock()),
        metric_unrealized=(None, Mock()),
    )

    TradingTerminalQt._update_positions(window, [], activity_only=True)

    window.positions_model.set_rows.assert_called_once_with([
        ["AVX", "--", "--", "--", "--", "--", "--", "-1006.90", "--"],
    ])
    window.metric_realized[1].setText.assert_called_once_with("$-1006.90")
    window.metric_shares[1].setText.assert_called_once_with("0")
    window.metric_unrealized[1].setText.assert_called_once_with("$+0.00")


def test_closed_unknown_stock_remains_visible_alongside_known_zero(monkeypatch):
    session = TradingSession(Mock())
    day = datetime.datetime.now(session._ET).date().isoformat()
    session.connected = True
    session._se_client = Mock(is_connected=True)
    session.set_broker_detail({"connected": True, "capabilities": {"realized_gross": True}})
    session._request_se = Mock(return_value={"payload": {
        "success": True, "trade_date": day, "by_symbol": {"AVX": None, "IBM": "0"},
        "complete": False, "total": None,
    }})
    window = SimpleNamespace(
        _broker_positions_raw=[], _positions_snapshot_received=True,
        _realized_gross=session.query_realized_gross(), positions_model=Mock(),
        metric_realized=(None, Mock()), metric_shares=(None, Mock()), metric_unrealized=(None, Mock()),
    )
    monkeypatch.setattr("Client.ui_qt.main_window._current_activity_day", lambda: day)
    TradingTerminalQt._update_positions(window, [], activity_only=True)
    rows = window.positions_model.set_rows.call_args.args[0]
    assert [(row[0], row[7]) for row in rows] == [("AVX", "--"), ("IBM", "+0.00")]
    window.metric_realized[1].setText.assert_called_once_with("--")
    window.metric_shares[1].setText.assert_called_once_with("0")


def test_complete_execution_scope_preserves_zero_for_unsold_holding(monkeypatch):
    session = TradingSession(Mock())
    day = datetime.datetime.now(session._ET).date().isoformat()
    session.connected = True
    session._se_client = Mock(is_connected=True)
    session.set_broker_detail({'connected': True, 'capabilities': {'realized_gross': True}})
    session._request_se = Mock(return_value={'payload': {
        'success': True, 'trade_date': day, 'by_symbol': {'AVX': None, 'KNOWN': '100'},
        'scope_complete': True, 'complete': False, 'total': None,
    }})
    window = SimpleNamespace(
        _broker_positions_raw=[{'symbol': 'HELD', 'qty': 100, 'unrealized': 20}],
        _positions_snapshot_received=True, _realized_gross=session.query_realized_gross(),
        _latest_quote_snapshot=lambda symbol: {},
        positions_model=Mock(), metric_realized=(None, Mock()), metric_shares=(None, Mock()),
        metric_unrealized=(None, Mock()),
    )
    monkeypatch.setattr('Client.ui_qt.main_window._current_activity_day', lambda: day)
    TradingTerminalQt._update_positions(window, [], activity_only=True)
    rows = {row[0]: row[7] for row in window.positions_model.set_rows.call_args.args[0]}
    assert rows == {'HELD': '+0.00', 'AVX': '--', 'KNOWN': '+100.00'}
    window.metric_realized[1].setText.assert_called_with('--')


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_gross_state_reaches_client_and_clears_after_recovery(monkeypatch, profit_window):
    from Trader_Server.network import ws_server
    from Trader_Server.services import trading_svc

    facts = {
        "by_symbol": {"AVX": None, "KNOWN": "10"}, "scope_complete": True, "complete": False,
        "by_symbol_status": {"AVX": "pending", "KNOWN": "conflict", "HIDDEN": "pending"},
        "status": "internal broker detail",
    }
    broker = SimpleNamespace(
        broker_type="tt",
        status_detail=lambda: {"account": {"account_number": "client-profit-account"}},
        is_connected=AsyncMock(return_value=True),
        get_realized_gross=AsyncMock(return_value=facts),
    )
    monkeypatch.setattr(trading_svc, "get_broker_snapshot", lambda: (broker, 1))
    session = TradingSession(Mock())
    session.connected = True
    session._se_client = Mock(is_connected=True)
    session.set_broker_detail({"connected": True, "capabilities": {"realized_gross": True}})
    window, clock = profit_window
    window._start_profit_read(clock.day)
    conn = {"session_id": "sid", "username": "profit-trader", "server_id": "client-profit-test",
            "trader_id": 72, "auth": True}
    monkeypatch.setattr(ws_server, "_connections", {object(): conn})

    async def refresh():
        response = await ws_server._handle_realized_gross_query({"id": "gross"}, "sid", conn=conn)
        session._request_se = Mock(return_value=response)
        snapshot = session.query_realized_gross()
        window._update_realized_gross(snapshot)
        return snapshot

    first = await refresh()
    assert first["status"] == "pending" and first["by_symbol_status"] == {"AVX": "pending"}
    assert first["by_symbol"]["KNOWN"] == 10 and first["total"] is None
    assert _displayed_stock_profits(window) == {"KNOWN": "+10.00", "AVX": "--"}
    window.metric_realized[1].setText.assert_called_with("--")
    clock.now += 119
    window._render_profit(clock_tick=True)
    window._show_weak_tip.assert_not_called()
    clock.now += 1
    window._render_profit(clock_tick=True)
    window._show_weak_tip.assert_called_once_with("利润数据暂未更新，将自动重试", "warn")
    facts.update(by_symbol={"AVX": "100", "KNOWN": "10"}, complete=True)
    assert (await refresh())["total"] == 110
    assert _displayed_stock_profits(window) == {"KNOWN": "+10.00", "AVX": "+100.00"}
    window._profit_status_label.setVisible.assert_called_with(False)
    facts.update(by_symbol={"AVX": None}, complete=False)
    await refresh()
    window._show_weak_tip.assert_called_once()


def test_forced_gross_refresh_survives_failure_once():
    workers = []
    session = SimpleNamespace(has_broker_capability=lambda _: True,
                              query_realized_gross=Mock(side_effect=[TimeoutError(), {}]))
    coordinator = OrderRefreshCoordinator(
        session_provider=lambda: session, generation_provider=lambda: 1, background_runner=workers.append,
    )
    coordinator._refresh_realized_gross(session)
    for _ in range(3):
        coordinator._refresh_realized_gross(session, force=True)
    workers.pop()()
    assert len(workers) == 1
    workers.pop()()
    assert not workers and session.query_realized_gross.call_count == 2


def test_midnight_clears_old_profit_without_reporting_an_outage(profit_window):
    window, clock = profit_window
    old_day = _gross_snapshot(clock.day, {"AVX": "25"})
    window._start_profit_read(clock.day)
    window._update_realized_gross(old_day)
    clock.day = (datetime.date.fromisoformat(clock.day) + datetime.timedelta(days=1)).isoformat()

    window._expire_activity_day()
    window._update_realized_gross(old_day)
    clock.now += 125
    window._render_profit(clock_tick=True)
    assert window._realized_gross.get("total") is None
    window._order_refresh.invalidate_gross_connection.assert_called_once()
    window.metric_realized[1].setText.assert_called_with("--")
    window._show_weak_tip.assert_not_called()


def test_transient_broker_failures_expire_from_last_trusted_result(profit_window):
    window, clock = profit_window
    window._start_profit_read(clock.day)
    window._update_realized_gross(_gross_snapshot(clock.day, {"AVX": "25", "IBM": "0"}))
    recorded_at = window._profit_display.known["AVX"][2]
    for elapsed in (1, 50, 119):
        clock.now = 100 + elapsed
        window._update_realized_gross({})
        assert _displayed_stock_profits(window) == {"AVX": "+25.00", "IBM": "+0.00"}
        window.metric_realized[1].setText.assert_called_with("$+25.00")
        window._profit_status_label.setText.assert_called_with(f"利润上次更新 {recorded_at}")
    window._show_weak_tip.assert_not_called()

    clock.now = 220
    window._render_profit(clock_tick=True)
    assert _displayed_stock_profits(window) == {"AVX": "--", "IBM": "--"}
    window.metric_realized[1].setText.assert_called_with("--")
    window._show_weak_tip.assert_called_once()
    clock.now += 600
    window._update_realized_gross({})
    window._render_profit(clock_tick=True)
    window._show_weak_tip.assert_called_once()

    window._update_realized_gross(_gross_snapshot(clock.day, {"AVX": "30", "IBM": "0"}))
    assert _displayed_stock_profits(window) == {"AVX": "+30.00", "IBM": "+0.00"}
    window._profit_status_label.setVisible.assert_called_with(False)
    window._show_weak_tip.assert_called_once()


def test_first_timeout_clock_starts_when_request_is_launched(profit_window):
    window, clock = profit_window
    window._invalidate_profit({"AVX"})
    clock.now += 900
    window._render_profit(clock_tick=True)
    window._show_weak_tip.assert_not_called()
    window._start_profit_read(clock.day)
    clock.now += 119
    window._render_profit(clock_tick=True)
    window._show_weak_tip.assert_not_called()
    clock.now += 1
    window._render_profit(clock_tick=True)
    window._show_weak_tip.assert_called_once()


def test_quick_recovery_does_not_allow_a_second_weak_tip_within_cooldown(profit_window):
    window, clock = profit_window
    window._start_profit_read(clock.day)
    window._update_realized_gross(_gross_snapshot(clock.day, {"AVX": "25", "IBM": "0"}))
    clock.now += 60
    window._update_realized_gross(_gross_snapshot(clock.day, {"AVX": None, "IBM": "0"}))
    clock.now += 60
    window._render_profit(clock_tick=True)
    window._show_weak_tip.assert_called_once()
    clock.now += 1
    window._update_realized_gross(_gross_snapshot(clock.day, {"AVX": "25", "IBM": "0"}))
    assert not window._profit_display.warned
    window._show_weak_tip.assert_called_once()
    window._invalidate_profit({"AVX"})
    assert _displayed_stock_profits(window) == {"AVX": "--", "IBM": "+0.00"}
    window.metric_realized[1].setText.assert_called_with("--")
    clock.now += 119
    window._render_profit(clock_tick=True)
    window._show_weak_tip.assert_called_once()
    clock.now += 1
    window._render_profit(clock_tick=True)
    assert window._show_weak_tip.call_count == 2


def test_conflict_isolated_from_other_temporary_row_failures(profit_window):
    window, clock = profit_window
    window._start_profit_read(clock.day)
    window._update_realized_gross(_gross_snapshot(clock.day, {"AVX": "25", "IBM": "10", "MSFT": "0"}))
    clock.now += 10
    window._update_realized_gross(_gross_snapshot(
        clock.day, {"AVX": None, "IBM": None, "MSFT": "0"},
        status="conflict", reasons={"AVX": "conflict"},
    ))
    assert _displayed_stock_profits(window) == {"AVX": "--", "IBM": "+10.00", "MSFT": "+0.00"}
    window.metric_realized[1].setText.assert_called_with("--")
    window._show_weak_tip.assert_not_called()


def test_profit_node_change_discards_same_day_amounts(profit_window):
    window, clock = profit_window
    window._start_profit_read(clock.day)
    window._update_realized_gross(_gross_snapshot(clock.day, {"AVX": "25"}))
    window._se_server_id = "node-2"
    window._start_profit_read(clock.day)
    assert _displayed_stock_profits(window) == {}
    window.metric_realized[1].setText.assert_called_with("--")
    window._show_weak_tip.assert_not_called()


def test_position_event_masks_old_response_and_recovery_accepts_explicit_zero(profit_window):
    window, clock = profit_window
    old = _gross_snapshot(clock.day, {"AVX": "25", "IBM": "10"})
    confirmed = _gross_snapshot(clock.day, {"AVX": "0", "IBM": "10"})
    workers = []
    session = SimpleNamespace(has_broker_capability=lambda _: True,
                              query_realized_gross=Mock(side_effect=[old, confirmed]))
    coordinator = OrderRefreshCoordinator(
        session_provider=lambda: session, generation_provider=lambda: 1, background_runner=workers.append,
    )
    coordinator._queue_event_refresh = Mock()
    coordinator.realized_gross_ready.connect(lambda data: window._update_realized_gross(data))
    coordinator.realized_gross_invalidated.connect(lambda symbols: window._invalidate_profit(symbols))
    window._start_profit_read(clock.day)
    window._update_realized_gross(old)
    coordinator._refresh_realized_gross(session)

    coordinator.handle_position_event({"event_id": "execution-correction", "gross_symbols": ["avx"]})
    assert _displayed_stock_profits(window) == {"AVX": "--", "IBM": "+10.00"}
    window.metric_realized[1].setText.assert_called_with("--")
    coordinator._refresh_realized_gross(session, force=True)
    assert len(workers) == 1
    workers.pop()()
    assert _displayed_stock_profits(window) == {"AVX": "--", "IBM": "+10.00"}
    window.metric_realized[1].setText.assert_called_with("--")
    assert len(workers) == 1
    workers.pop()()
    assert _displayed_stock_profits(window) == {"AVX": "+0.00", "IBM": "+10.00"}
    window.metric_realized[1].setText.assert_called_with("$+10.00")
    window._show_weak_tip.assert_not_called()


def test_complete_snapshot_without_invalidated_stock_cannot_hide_missing_sale(profit_window):
    window, clock = profit_window
    window._start_profit_read(clock.day)
    window._update_realized_gross(_gross_snapshot(clock.day, {"IBM": "10"}))
    window._invalidate_profit({"AVX"})
    window._update_realized_gross(_gross_snapshot(clock.day, {"IBM": "10"}))
    assert _displayed_stock_profits(window) == {"AVX": "--", "IBM": "+10.00"}
    window.metric_realized[1].setText.assert_called_with("--")
    window._update_realized_gross(_gross_snapshot(clock.day, {"AVX": "25", "IBM": "10"}))
    window.metric_realized[1].setText.assert_called_with("$+35.00")


def test_offline_status_reply_fences_profit_even_when_session_already_updated(profit_window):
    window, clock = profit_window
    window.session = TradingSession(Mock())
    window.session.set_broker_detail({"connected": False})
    window._apply_broker_status_ui = Mock()
    workers = []
    session = SimpleNamespace(has_broker_capability=lambda _: True, query_realized_gross=Mock(
        return_value=_gross_snapshot(clock.day, {"AVX": "30"}),
    ))
    coordinator = OrderRefreshCoordinator(
        session_provider=lambda: session, generation_provider=lambda: 1, background_runner=workers.append,
    )
    window._order_refresh = coordinator
    coordinator.realized_gross_ready.connect(lambda data: window._update_realized_gross(data))
    window._start_profit_read(clock.day)
    window._update_realized_gross(_gross_snapshot(clock.day, {"AVX": "25"}))
    coordinator._refresh_realized_gross(session)

    TradingTerminalQt._handle_se_message_ui(window, {
        "type": "BROKER_STATUS_RESPONSE", "payload": {"broker_detail": {"connected": False}},
    })
    workers.pop()()
    assert _displayed_stock_profits(window) == {"AVX": "+25.00"}
    assert window._profit_status_label.setText.call_args.args[0].startswith("利润上次更新 ")
    clock.now += 120
    window._render_profit(clock_tick=True)
    assert _displayed_stock_profits(window) == {"AVX": "--"}
    window._show_weak_tip.assert_called_once()


def test_double_click_on_closed_profit_row_selects_displayed_symbol():
    model = DataTableModel(["代码", "已实现"])
    model.set_rows([["AVX", "-1006.90"]])
    slot = SimpleNamespace(panel_id=2, symbol=Mock())
    slot.symbol.findText.return_value = -1
    window = SimpleNamespace(_positions_raw=[], _active_slot=lambda: slot, _on_symbol_enter=Mock())
    TradingTerminalQt._on_position_double_clicked(window, model.index(0, 1))
    slot.symbol.setCurrentText.assert_called_once_with("AVX")
    window._on_symbol_enter.assert_called_once_with(2)
