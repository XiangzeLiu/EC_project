import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from Trader_Server.api import interactive_brokers as ib


pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(not ib._IB_AVAILABLE, reason="official IB SDK is not installed"),
]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("version,prior_days,requested_days", [
    (200, 0, None), (199, 3, None), (200, 3, 4), (200, 6, 7), (200, 7, None),
])
async def test_gross_history_filter_preserves_other_query_filters(version, prior_days, requested_days):
    app = ib._IBApp(asyncio.get_running_loop(), asyncio.Queue())
    app.serverVersion = Mock(return_value=version)
    app.reqExecutions = Mock(side_effect=lambda req_id, _: app._on_exec_details_end(req_id))

    await app.request_gross_executions("U1", prior_days=prior_days)
    await app.request_activity_executions("U1")
    await app.request_executions("U1")
    await app.request_finance_executions("U1", "20261112-00:00:00")
    calls = [call.args for call in app.reqExecutions.call_args_list]
    assert len({req_id for req_id, _ in calls}) == 4
    gross, activity, orders, finance = [filt for _, filt in calls]
    default = ib.ExecutionFilter()
    assert gross.acctCode == activity.acctCode == orders.acctCode == "U1"
    assert gross.secType == activity.secType == orders.secType == "STK"
    if hasattr(default, "lastNDays"):
        assert gross.lastNDays == (default.lastNDays if requested_days is None else requested_days)
        assert activity.lastNDays == orders.lastNDays == finance.lastNDays == default.lastNDays
    assert finance.secType == default.secType
    assert finance.time == "20261112-00:00:00"


async def test_overlapping_requested_snapshots_and_live_execution_remain_separate():
    events = asyncio.Queue()
    app = ib._IBApp(asyncio.get_running_loop(), asyncio.Queue(), position_event_queue=events)
    app.reqExecutions = Mock()
    gross = asyncio.create_task(app.request_gross_executions("U1"))
    activity = asyncio.create_task(app.request_activity_executions("U1"))
    await asyncio.sleep(0)
    gross_id, activity_id = [call.args[0] for call in app.reqExecutions.call_args_list]
    contract = SimpleNamespace(symbol="AVX")
    bought = SimpleNamespace(execId="buy", acctNumber="U1")
    sold = SimpleNamespace(execId="sell", acctNumber="U1")
    app._on_exec_details(gross_id, contract, bought)
    app._on_exec_details(activity_id, contract, sold)
    app._on_exec_details(-1, contract, sold)
    app._on_exec_details_end(activity_id)
    app._on_exec_details_end(gross_id)

    assert (await gross) == [{"contract": contract, "execution": bought}]
    assert [item["execution"] for item in await activity] == [sold]
    assert events.get_nowait()["reason"] == "execution"
    assert events.empty()
    assert not app._gross_execution_waiters


@pytest.mark.parametrize("failure", ["timeout", "request_error", "disconnect", "cancel"])
async def test_failed_gross_read_releases_waiter_and_drops_late_replies(failure):
    events = asyncio.Queue()
    app = ib._IBApp(asyncio.get_running_loop(), asyncio.Queue(), position_event_queue=events)
    app.reqExecutions = Mock()
    task = asyncio.create_task(app.request_gross_executions("U1", timeout=0.01 if failure == "timeout" else 1))
    await asyncio.sleep(0)
    req_id = app.reqExecutions.call_args.args[0]
    expected = TimeoutError
    if failure == "request_error":
        app._on_error(req_id, 321, "invalid execution filter")
        expected = ib.IBRequestError
    elif failure == "disconnect":
        app._on_connection_closed()
        expected = ib.IBRequestError
    elif failure == "cancel":
        task.cancel()
        expected = asyncio.CancelledError
    with pytest.raises(expected):
        await task

    app._on_exec_details(req_id, object(), object())
    app._on_exec_details_end(req_id)
    assert not app._gross_execution_waiters
    assert events.empty()
