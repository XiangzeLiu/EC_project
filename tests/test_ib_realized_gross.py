import asyncio
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree as ET

import pytest

from Trader_Server.api import interactive_brokers as ib
from Trader_Server.network import ws_server
from Trader_Server.services import trading_svc


DAY_START = datetime(2026, 11, 12, 14, 30, tzinfo=timezone.utc)
DAY = "2026-11-12"
CLIENT = {"auth": True, "username": "ib-trader", "trader_id": 91, "server_id": "ib-node", "session_id": "sid"}
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Clock(datetime):
    instant = DAY_START

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz)


def execution(identity, side, shares, price, minute, *, order_ref=None):
    contract = SimpleNamespace(symbol="AVX", conId=123, secType="STK", currency="USD")
    if order_ref is None:
        action = "Buy to Open" if side == "BOT" else "Sell to Close"
        order_ref = "EC:" + ib._ACTION_TO_REF[action]
    return {
        "contract": contract,
        "execution": SimpleNamespace(
            execId=identity, acctNumber="U1", clientId=1, side=side, shares=shares, price=price,
            orderRef=order_ref, time=(DAY_START + timedelta(minutes=minute)).isoformat(),
        ),
    }


@pytest.fixture
def personal_broker(monkeypatch):
    Clock.instant = DAY_START
    monkeypatch.setattr(ib, "datetime", Clock)
    monkeypatch.setattr(trading_svc, "datetime", Clock)
    monkeypatch.setattr(ws_server, "_connections", {object(): CLIENT})
    adapter = ib.IBBroker()
    adapter._account_id = "U1"
    adapter._account_verified = adapter._connected = True
    adapter._runtime_state = "ready"
    adapter._activity_source = ib._ActivitySource(
        "U1", "127.0.0.1", 4001, 200, ib._IB_SDK_VERSION, ib.NY_TZ, 0, ib.NY_TZ,
    )
    adapter._ib_app = SimpleNamespace(
        isConnected=lambda: True, serverVersion=lambda: 200,
        request_positions=AsyncMock(return_value=[]),
        request_gross_executions=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(trading_svc, "get_broker_snapshot", lambda: (adapter, 1))
    return adapter


@pytest.fixture
def broker(personal_broker, monkeypatch):
    # These legacy inventory/report regressions exercise the original account
    # adapter. Personal-trader cases below use its actual authenticated entry.
    original = personal_broker.get_realized_gross

    async def legacy_account_snapshot(trade_date, **_identity):
        return await original(trade_date)

    monkeypatch.setattr(personal_broker, "get_realized_gross", legacy_account_snapshot)
    return personal_broker


async def public_gross():
    result = await ws_server._handle_realized_gross_query({"id": "gross"}, "sid", "trace", CLIENT)
    return result["payload"]


async def test_personal_first_sale_and_restart_without_flex(personal_broker, monkeypatch):
    first = execution("ab.0.01", "BOT", 100, "10", 1, order_ref=ib.ib_order_ref("BTO", 91))
    other = execution("bb.0.01", "BOT", 100, "12", 2, order_ref=ib.ib_order_ref("BTO", 92))
    sale = execution("as.0.01", "SLD", 100, "13", 3, order_ref=ib.ib_order_ref("STC", 91))
    snapshot(personal_broker, [first, other, sale, sale], 100)
    assert (await public_gross())["total"] == "300"
    restarted = ib.IBBroker()
    for attr in ("_account_id", "_account_verified", "_connected", "_runtime_state", "_activity_source", "_ib_app"):
        setattr(restarted, attr, getattr(personal_broker, attr))
    monkeypatch.setattr(trading_svc, "get_broker_snapshot", lambda: (restarted, 2))
    assert (await public_gross())["total"] == "300"
    second_client = dict(CLIENT, username="second-trader", trader_id=92, session_id="sid2")
    monkeypatch.setattr(ws_server, "_connections", {object(): second_client})
    response = await ws_server._handle_realized_gross_query({}, "sid2", conn=second_client)
    assert response["payload"]["by_symbol"] == {"AVX": "0"}
    assert response["payload"]["total"] == "0"


async def test_personal_unmapped_sale_and_ambiguous_older_inventory(personal_broker):
    own = execution("ab.0.01", "BOT", 100, "10", 1, order_ref=ib.ib_order_ref("BTO", 91))
    sale = execution("as.0.01", "SLD", 100, "13", 2, order_ref=ib.ib_order_ref("STC", 91))
    snapshot(personal_broker, [own, sale], 100)
    assert (await public_gross())["total"] is None
    old_sale = execution("un.0.01", "SLD", 10, "14", 3)
    snapshot(personal_broker, [own, sale, old_sale], 0)
    assert (await public_gross())["total"] is None


async def test_personal_legacy_mapping_and_late_unassigned_purchase(personal_broker, monkeypatch):
    monkeypatch.setenv("TS_LEGACY_ORDER_OWNERS", '{"IB:U1":{"orders":{"701":91,"702":91}}}')
    buy = execution("b.0.01", "BOT", 100, "10", 1)
    sale = execution("s.0.01", "SLD", 100, "13", 2)
    buy["execution"].permId, sale["execution"].permId = 701, 702
    later = execution("l.0.01", "BOT", 100, "11", 3)
    snapshot(personal_broker, [buy, sale, later], 100)
    assert (await public_gross())["total"] == "300"


async def test_personal_overnight_flex_purchase_with_other_trader(personal_broker):
    sale = execution("as.0.01", "SLD", 100, "13", 2, order_ref=ib.ib_order_ref("STC", 91))
    other = execution("bb.0.01", "BOT", 100, "12", 1, order_ref=ib.ib_order_ref("BTO", 92))
    snapshot(personal_broker, [sale, other], 100)
    report = flex_report("20261112", [("ab.0.01", 100, "10", -1440)], [], [])
    row = report.find(".//Trade")
    row.set("orderReference", ib.ib_order_ref("BTO", 91))
    row.set("dateTime", (DAY_START - timedelta(days=1)).isoformat())
    personal_broker._gross_flex = SimpleNamespace(get_report=AsyncMock(return_value=report))
    assert (await public_gross())["total"] == "300"


async def test_ib_flat_round_trip_returns_gross_over_the_client_interface(broker):
    enable_matching_flex(broker)
    assert broker.effective_capabilities()["realized_gross"] is True
    initial = await public_gross()
    assert initial["complete"] is True
    assert initial["total"] == "0"

    first = execution("buy.0.01", "BOT", 3000, "4.50", 1)
    other = execution("buy.1.01", "BOT", 2400, "4.791875", 2)
    sale = execution("sell.2.01", "SLD", 4000, "4.40", 3)
    remainder = execution("sell.3.01", "SLD", 1000, "4.567", 3)
    last = execution("sell.4.01", "SLD", 400, "4.5665", 3)
    Clock.instant += timedelta(minutes=4)
    broker._ib_app.request_gross_executions.return_value = [first, other, sale, remainder, last, sale]
    result = await public_gross()
    assert result["complete"] is True
    assert result["by_symbol"] == {"AVX": "-1006.900000"}
    assert result["total"] == "-1006.900000"


async def test_ib_partial_sale_has_gross_when_open_cost_is_unique(broker):
    enable_matching_flex(broker)
    await public_gross()
    purchase = execution("buy.0.01", "BOT", 100, "1.01", 1)
    sale = execution("sell.0.01", "SLD", 40, "1.02", 2)
    broker._ib_app.request_gross_executions.return_value = [purchase, sale]
    broker._ib_app.request_positions.return_value = [{
        "account": "U1", "contract": purchase["contract"], "position": 60, "average_cost": 1.12,
    }]
    Clock.instant += timedelta(minutes=3)
    result = await public_gross()
    assert result["by_symbol"] == {"AVX": "0.40"}
    assert result["total"] == "0.40"

    broker._ib_app.request_positions.return_value[0]["position"] = 61
    result = await public_gross()
    assert result["by_symbol"] == {"AVX": None}
    assert result["total"] is None


async def test_ib_first_query_cannot_infer_opening_from_an_ending_flat_snapshot(broker):
    broker._activity_source = replace(broker._activity_source, prior_days=1)
    # Buy 100 @ 1, sell the overnight lot (100 @ 10) @ 2, then transfer
    # the day buy out. The executions and ending quantity alone suggest +100.
    overnight = execution("buy.0.01", "BOT", 100, "10", -1440)
    buy = execution("buy.1.01", "BOT", 100, "1", 1)
    sale = execution("sell.0.01", "SLD", 100, "2", 2)
    snapshot(broker, [overnight, buy, sale], 0)
    result = await public_gross()
    assert result["complete"] is False
    assert result["by_symbol"] == {"AVX": None}
    assert result["total"] is None


async def test_ib_external_fills_do_not_count_as_trader_gross(broker):
    Clock.instant += timedelta(minutes=3)
    broker._ib_app.request_gross_executions.return_value = [
        execution("buy.0.01", "BOT", 100, "1", 1, order_ref=""),
        execution("sell.0.01", "SLD", 100, "2", 2, order_ref=""),
    ]
    result = await public_gross()
    assert result["complete"] is True
    assert result["by_symbol"] == {}
    assert result["total"] == "0"


async def test_ib_restart_does_not_infer_opening_cost_from_sell_first_sequence(broker):
    Clock.instant += timedelta(minutes=3)
    broker._ib_app.request_gross_executions.return_value = [
        execution("sell.0.01", "SLD", 100, "2", 1),
        execution("buy.0.01", "BOT", 100, "1", 2),
    ]
    result = await public_gross()
    assert result["complete"] is False
    assert result["by_symbol"] == {"AVX": None}
    assert result["total"] is None


async def test_ib_multiple_buy_costs_are_unknown_until_reconciled_flat(broker):
    enable_matching_flex(broker)
    await public_gross()
    buy = execution("buy.0.01", "BOT", 100, "1", 1)
    broker._ib_app.request_gross_executions.return_value = [
        buy,
        execution("buy.1.01", "BOT", 50, "2", 2),
        execution("sell.0.01", "SLD", 100, "3", 3),
    ]
    broker._ib_app.request_positions.return_value = [{
        "account": "U1", "contract": buy["contract"], "position": 50, "average_cost": 2.20,
    }]
    Clock.instant += timedelta(minutes=4)
    assert (await public_gross())["by_symbol"] == {"AVX": None}

    broker._ib_app.request_gross_executions.return_value.append(
        execution("sell.1.01", "SLD", 50, "2", 5),
    )
    broker._ib_app.request_positions.return_value = []
    Clock.instant += timedelta(minutes=2)
    assert (await public_gross())["total"] == "200"


async def test_ib_unverified_or_conflicting_fills_do_not_publish_zero(broker):
    enable_matching_flex(broker)
    await public_gross()
    Clock.instant += timedelta(minutes=3)
    broker._ib_app.request_gross_executions.return_value = [
        execution("buy.0.01", "BOT", 100, "1", 1),
        execution("sell.0.01", "SLD", 100, "2", 2),
        execution("sell.0.01", "SLD", 100, "3", 2),
    ]
    assert (await public_gross())["total"] is None

    correction = execution("sell.0.02", "SLD", 100, "4", 2)
    correction["execution"].pendingPriceRevision = True
    broker._ib_app.request_gross_executions.return_value.append(correction)
    assert (await public_gross())["total"] is None

    correction["execution"].pendingPriceRevision = False
    assert (await public_gross())["total"] == "300"

    broker._activity_source = None
    assert (await public_gross())["total"] is None


@pytest.mark.parametrize("correct_buy", [False, True])
async def test_ib_live_correction_fences_a_stale_execution_snapshot(broker, monkeypatch, correct_buy):
    enable_matching_flex(broker)
    await public_gross()
    buy = execution("buy.0.01", "BOT", 100, "1", 1)
    sale = execution("sell.0.01", "SLD", 100, "2", 2)
    snapshot(broker, [buy, sale], 0)
    assert (await public_gross())["total"] == "100"

    requested, release_snapshot = asyncio.Event(), asyncio.Event()

    async def stale_snapshot(*_args, **_kwargs):
        requested.set()
        await release_snapshot.wait()
        return [buy, sale]

    broker._ib_app.request_gross_executions.side_effect = stale_snapshot
    broker._position_event_queue = asyncio.Queue()
    pushed = asyncio.Queue()
    broker.set_position_event_callback(pushed.put_nowait)
    monkeypatch.setattr(ib, "_POSITION_EVENT_COALESCE_SECONDS", 0)
    forward = asyncio.create_task(broker._forward_position_events())
    query = asyncio.create_task(public_gross())
    correction = (execution("buy.0.02", "BOT", 100, "1.50", 1) if correct_buy
                  else execution("sell.0.02", "SLD", 100, "3", 2))
    event = {"reason": "execution", "account_id": "U1", "symbol": "AVX",
             "_gross_execution": correction["execution"]}
    try:
        await asyncio.wait_for(requested.wait(), 1)
        broker._position_event_queue.put_nowait(event)
        assert (await asyncio.wait_for(pushed.get(), 1))["gross_symbols"] == ["AVX"]
        broker._position_event_queue.put_nowait(event)
        assert "gross_symbols" not in await asyncio.wait_for(pushed.get(), 1)
        release_snapshot.set()
        result = await query
        assert result["by_symbol"] == {"AVX": None}
        assert result["by_symbol_status"] == {"AVX": "conflict"}
        assert result["total"] is None
    finally:
        for task in (forward, query):
            task.cancel()
        await asyncio.gather(forward, query, return_exceptions=True)

    broker._ib_app.request_gross_executions.side_effect = None
    broker._ib_app.request_gross_executions.return_value = [buy, correction, sale]
    assert Decimal((await public_gross())["total"]) == (50 if correct_buy else 200)


async def test_ib_known_sale_moved_to_the_previous_day_returns_explicit_zero(broker):
    enable_matching_flex(broker)
    broker._activity_source = replace(broker._activity_source, prior_days=1)
    await public_gross()
    buy = execution("buy.0.01", "BOT", 100, "1", 1)
    sale = execution("sell.0.01", "SLD", 100, "2", 2)
    snapshot(broker, [buy, sale], 0)
    assert (await public_gross())["total"] == "100"
    correction = execution("sell.0.02", "SLD", 100, "2", -1440)
    snapshot(broker, [buy, sale, correction], 100)
    result = await public_gross()
    assert result["by_symbol"] == {"AVX": "0"}
    assert result["complete"] and result["total"] == "0"


async def test_ib_yesterday_partial_sell_cancelled_today_only_refreshes_profit(broker):
    broker._order_event_queue = asyncio.Queue()
    broker._ib_app.known_orders = {16: {
        "order": SimpleNamespace(orderRef="EC:STC", account="U1", tif="GTC"),
        "contract": execution("s.0.01", "SLD", 40, "2", -1440)["contract"],
        "status": "Cancelled", "filled": 40, "remaining": 0,
    }}
    pushed = asyncio.Queue()
    broker.set_order_event_callback(pushed.put_nowait)
    forward = asyncio.create_task(broker._forward_order_events())
    try:
        broker._order_event_queue.put_nowait({
            "kind": "status", "order_id": 16, "filled": 40, "client_id": 1, "perm_id": 400,
        })
        event = await asyncio.wait_for(pushed.get(), 1)
        assert event["gross_refresh_only"] is True
        assert event["filled_qty"] == 40 and event["status"] == "Cancelled"
        result = await public_gross()
        assert result["complete"] and result["total"] == "0"
    finally:
        forward.cancel()
        await asyncio.gather(forward, return_exceptions=True)


async def test_ib_gtc_uses_only_today_fills_even_when_cumulative_includes_yesterday(broker):
    previous_fill = execution("s.0.01", "SLD", 40, "4", -1440)
    today_fill = execution("s.1.01", "SLD", 30, "2", 3)
    for trade, cumulative in ((previous_fill, 40), (today_fill, 70)):
        trade["execution"].cumQty = Decimal(cumulative)
        trade["execution"].orderId = 16
        trade["execution"].permId = 400
    snapshot(broker, [today_fill], 30)
    # The prior statement establishes what remained after yesterday's fill.
    report = flex_report("20261111", [("b.0.01", 100, "1", -1450)],
                         [("s.0.01", -40, "4", -1440)], [("b.0.01", 60)])
    today = flex_report("20261112", [], [("s.1.01", -30, "2", 3)], [])
    row = today.find(".//FlexStatement")
    row.set("fromDate", "20261112")
    report.find("FlexStatements").append(row)
    broker._gross_flex = SimpleNamespace(get_report=AsyncMock(return_value=report))

    result = await public_gross()
    assert result["complete"] and result["by_symbol"] == {"AVX": "30"}
    assert result["total"] == "30"


async def test_ib_query_without_push_rejects_stale_report_after_buy_cost_correction(broker):
    assert (await public_gross())["total"] == "0"
    buy = execution("b.0.01", "BOT", 100, "1", 1)
    sale = execution("s.0.01", "SLD", 100, "2", 3)
    report = flex_report("20261112", [("b.0.01", 100, "1", 1)], [("s.0.01", -100, "2", 3)], [])
    broker._gross_flex = SimpleNamespace(get_report=AsyncMock(return_value=report))
    snapshot(broker, [buy, sale], 0)
    assert (await public_gross())["total"] == "100"

    correction = execution("b.0.02", "BOT", 100, "3", 1)
    snapshot(broker, [buy, sale, correction], 0)
    result = await public_gross()
    assert result["by_symbol"] == {"AVX": None}
    assert result["by_symbol_status"] == {"AVX": "conflict"}
    broker._gross_flex.get_report.return_value = flex_report(
        "20261112", [("b.0.02", 100, "3", 1)], [("s.0.01", -100, "2", 3)], [],
    )
    assert (await public_gross())["total"] == "-100"


def snapshot(broker, fills, ending):
    Clock.instant = DAY_START + timedelta(minutes=10)
    broker._ib_app.request_gross_executions.return_value = fills
    broker._ib_app.request_positions.return_value = [{
        "account": "U1", "contract": fills[0]["contract"], "position": ending, "average_cost": 999,
    }] if ending else []


@pytest.mark.parametrize(("minute", "sold", "price", "expected"), [
    (1, 40, "1.50", "20"), (2, 100, "2", "100"),
    (1, 0, "1", "0"), (1, 100, "1", "0"), (1, 100, "0.90", "-10"),
])
async def test_replay_from_independently_observed_flat_uses_exact_execution_cost(broker, minute, sold, price, expected):
    enable_matching_flex(broker)
    broker._activity_source = replace(broker._activity_source, prior_days=1)
    assert (await public_gross())["total"] == "0"
    fills = [execution("buy.a.01", "BOT", 100, "1", minute)]
    if sold:
        fills.insert(0, execution("sell.b.01", "SLD", sold, price, 2))
    snapshot(broker, fills, 100 - sold)
    for _ in range(2):
        result = await public_gross()
        assert result["complete"] and Decimal(result["by_symbol"]["AVX"]) == Decimal(expected)
        assert result["total"] == result["by_symbol"]["AVX"]


def flex_report(end_day, buys, sales, remaining):
    def stamp(minute):
        return (DAY_START + timedelta(minutes=minute)).strftime("%Y%m%d")

    report = ET.Element("FlexQueryResponse")
    st = ET.SubElement(ET.SubElement(report, "FlexStatements"), "FlexStatement",
                       accountId="U1", fromDate="20261110", toDate=end_day)
    positions = ET.SubElement(st, "OpenPositions")
    trades = ET.SubElement(st, "Trades")
    for section in ("Transfers", "TradeTransfers", "CorporateActions"):
        ET.SubElement(st, section)
    attrs = {"accountId": "U1", "assetCategory": "STK", "conid": "123", "currency": "USD", "multiplier": "1"}
    for key, qty, price, minute in buys + sales:
        ET.SubElement(trades, "Trade", attrs, levelOfDetail="EXECUTION", transactionType="ExchTrade",
                      transactionID="tx" + key, ibOrderID="ord" + key, ibExecID=key, tradeDate=stamp(minute),
                      buySell="BUY" if qty > 0 else "SELL", quantity=str(qty), tradePrice=price,
                      orderReference="EC:BTO" if qty > 0 else "EC:STC")
    for key, qty in remaining:
        ET.SubElement(positions, "OpenPosition", attrs, levelOfDetail="LOT", side="Long",
                      reportDate=end_day, position=str(qty), originatingTransactionID="tx" + key,
                      originatingOrderID="ord" + key)
    return report


def enable_matching_flex(broker):
    async def get_report(_account, day):
        report = flex_report(day.strftime("%Y%m%d"), [], [], [])
        versions = {}
        for item in broker._ib_app.request_gross_executions.return_value:
            ex = item["execution"]
            key, revision = ib._canonical_ib_execution_key(ex.execId, 0)
            prior = versions.get(key)
            if prior is None or revision > prior[0]:
                versions[key] = revision, item
        for _, item in versions.values():
            ex = item["execution"]
            local = datetime.fromisoformat(ex.time).astimezone(ib.NY_TZ)
            if local.date() != day:
                continue
            row = ET.SubElement(report.find(".//Trades"), "Trade", accountId="U1", assetCategory="STK",
                                currency="USD", conid=str(item["contract"].conId), multiplier="1")
            row.attrib.update({
                "levelOfDetail": "EXECUTION", "transactionType": "ExchTrade",
                "transactionID": "tx" + ex.execId, "ibOrderID": "ord" + ex.execId,
                "ibExecID": ex.execId, "tradeDate": day.strftime("%Y%m%d"), "dateTime": local.isoformat(),
                "buySell": "BUY" if ex.side == "BOT" else "SELL",
                "quantity": str(ex.shares if ex.side == "BOT" else -ex.shares),
                "tradePrice": str(ex.price), "orderReference": ex.orderRef,
            })
        return report

    broker._gross_flex = SimpleNamespace(get_report=get_report)


async def test_confirmed_no_sale_does_not_query_flex(broker):
    reader = AsyncMock(side_effect=AssertionError("Unexpected Flex query for a buy"))
    broker._gross_flex = SimpleNamespace(get_report=reader)
    buy = execution("b.0.01", "BOT", 100, "1", 1)
    snapshot(broker, [buy], 100)
    assert (await public_gross())["by_symbol"] == {"AVX": "0"}
    reader.assert_not_awaited()


async def test_buy_after_verified_close_keeps_profit_without_waiting_for_updated_report(broker):
    assert (await public_gross())["total"] == "0"
    buy = execution("b.0.01", "BOT", 100, "1", 1)
    sale = execution("s.0.01", "SLD", 100, "2", 3)
    later = execution("b.1.01", "BOT", 40, "3", 4)
    report = flex_report("20261112", [("b.0.01", 100, "1", 1)], [("s.0.01", -100, "2", 3)], [])
    broker._gross_flex = SimpleNamespace(get_report=AsyncMock(return_value=report))
    snapshot(broker, [buy, sale, later], 40)
    assert (await public_gross())["total"] == "100"

    # An unreported buy at the same time as a sale can change its cost.
    later["execution"].time = sale["execution"].time
    assert (await public_gross())["total"] is None


async def test_gateway_today_only_recovers_overnight_partial_from_prior_statement(broker):
    sale = execution("s.0.01", "SLD", 40, "1.50", 3)
    snapshot(broker, [sale], 60)
    assert (await public_gross())["total"] is None
    report = flex_report("20261111", [("b.0.01", 100, "1", -1440)], [], [("b.0.01", 100)])
    broker._gross_flex = SimpleNamespace(get_report=AsyncMock(return_value=report))
    assert (await public_gross())["total"] is None
    broker._activity_source = replace(broker._activity_source, flex_positions_at_et_midnight=True)
    assert (await public_gross())["total"] is None
    current = flex_report("20261112", [], [("s.0.01", -40, "1.50", 3)], [])
    current_row = current.find(".//FlexStatement")
    current_row.set("fromDate", "20261112")
    report.find("FlexStatements").append(current_row)
    assert Decimal((await public_gross())["total"]) == 20
    report.find(".//OpenPosition").set("position", "90")
    assert (await public_gross())["total"] is None


@pytest.mark.parametrize(("remaining", "expected"), [("b.1.01", 50), ("b.0.01", 30)])
async def test_live_fills_and_report_match_actual_lot_selection(broker, remaining, expected):
    assert (await public_gross())["total"] == "0"
    buys = [("b.0.01", 100, "1", 1), ("b.1.01", 100, "1.20", 2)]
    sales = [("s.0.01", -100, "1.50", 3)]
    fills = [execution(key, "BOT" if qty > 0 else "SLD", abs(qty), price, m)
             for key, qty, price, m in buys + sales]
    snapshot(broker, fills, 100)
    broker._gross_flex = SimpleNamespace(get_report=AsyncMock(return_value=None))
    assert (await public_gross())["total"] is None
    report = flex_report("20261112", buys, sales, [(remaining, 100)])
    broker._gross_flex.get_report.return_value = report
    result = await public_gross()
    assert Decimal(result["total"]) == Decimal(result["by_symbol"]["AVX"]) == expected
    # Gateway has already applied a correction absent from this otherwise matching statement.
    fills.append(execution("s.0.02", "SLD", 100, "1.55", 3))
    assert (await public_gross())["total"] is None


async def test_mixed_trader_inventory_and_torn_read_are_unknown(broker):
    enable_matching_flex(broker)
    assert (await public_gross())["total"] == "0"
    buys = [execution("b.0.01", "BOT", 100, "1", 1), execution("b.1.01", "BOT", 100, "1.20", 2)]
    buys[1]["execution"].clientId = 2
    snapshot(broker, buys + [execution("s.0.01", "SLD", 100, "1.50", 3)], 100)
    assert (await public_gross())["by_symbol"] == {"AVX": None}
    snapshot(broker, [execution("b.0.01", "BOT", 100, "1", 1),
                      execution("s.0.02", "SLD", 100, "2", 10)], 0)
    assert (await public_gross())["total"] is None
    Clock.instant += timedelta(seconds=1)
    assert (await public_gross())["total"] == "100"


async def test_conflicting_external_revision_does_not_reveal_external_symbol(broker):
    enable_matching_flex(broker)
    assert (await public_gross())["total"] == "0"
    good = [execution("b.0.01", "BOT", 10, "1", 1), execution("s.0.01", "SLD", 10, "2", 2)]
    outsiders = [execution("x.0.01", "SLD", 10, price, 4, order_ref="") for price in ("4", "5")]
    for item in outsiders:
        item["contract"].symbol, item["contract"].conId = "OUTSIDE", 987
    snapshot(broker, good + outsiders, 0)
    result = await public_gross()
    assert result["by_symbol"] == {"AVX": "10"} and result["total"] == "10"


async def test_other_stock_survives_revision_conflict_and_et_rollover(broker):
    enable_matching_flex(broker)
    assert (await public_gross())["total"] == "0"
    good = [execution("b.0.01", "BOT", 10, "1", 1), execution("s.0.01", "SLD", 10, "2", 2)]
    bad = [execution("x.0.01", "SLD", 10, price, 4) for price in ("4", "5")]
    for item in bad:
        item["contract"].symbol, item["contract"].conId = "IBM", 9
    snapshot(broker, good + bad, 0)
    result = await public_gross()
    assert result["by_symbol"] == {"AVX": "10", "IBM": None} and result["total"] is None
    Clock.instant += timedelta(days=1)
    result = await public_gross()
    assert result["trade_date"] == "2026-11-13"
    assert result["by_symbol"] == {} and result["total"] == "0"


async def test_overnight_reverse_split_cannot_turn_loss_into_profit(broker):
    # 100 older shares at 1.00 + yesterday's 100 at 1.20 -> 100 after
    # a reverse split. Selling all at 2.00 realizes -20, never +80.
    broker._activity_source = replace(broker._activity_source, prior_days=1)
    buys = [("b.0.01", 100, "1.20", -1440)]
    sales = [("s.0.01", -100, "2", 3)]
    snapshot(broker, [execution(buys[0][0], "BOT", 100, "1.20", -1440),
                      execution(sales[0][0], "SLD", 100, "2", 3)], 0)
    assert (await public_gross())["total"] is None
    current = flex_report("20261112", buys, sales, [])
    ET.SubElement(current.find(".//CorporateActions"), "CorporateAction", conid="123")
    broker._gross_flex = SimpleNamespace(get_report=AsyncMock(return_value=current))
    assert (await public_gross())["total"] is None


def test_reported_replay_rejects_known_post_snapshot_movements():
    midnight = datetime(2026, 11, 12, 0, tzinfo=ib.NY_TZ)
    key = "b.0.01"
    opening = flex_report("20261111", [(key, 100, "1", -1440)], [], [(key, 100)])
    current = flex_report("20261112", [], [("s.0.01", -40, "1.50", 3)], [])
    row = current.find(".//FlexStatement")
    row.set("fromDate", "20261112")
    ET.SubElement(row.find("Transfers"), "Transfer", conid="123")
    opening.find("FlexStatements").append(row)
    fill = ib.GrossFill("AVX", 123, DAY_START, "sell", Decimal(40), Decimal("1.50"), "s.0.01", True, False)
    args = (opening, "U1", midnight.date(), midnight, 123, [fill], Decimal(60), midnight)
    assert ib._reported_stock_gross(*args, positions_at_et_midnight=True) is None
    assert ib._reported_stock_gross(*args) is None
    row.find("Transfers").clear()
    assert ib._reported_stock_gross(*args, positions_at_et_midnight=True) == Decimal(20)
    assert ib._reported_stock_gross(*args) == Decimal(20)
    row.find(".//Trade").set("tradePrice", "1.55")
    assert ib._reported_stock_gross(*args) is None


async def test_known_adjustment_vetoes_even_the_fast_day_calculation(broker):
    assert (await public_gross())["total"] == "0"
    buys = [('b.0.01', 100, '1', 1)]
    sales = [('s.0.01', -100, '2', 3)]
    snapshot(broker, [execution('b.0.01', 'BOT', 100, '1', 1),
                      execution('s.0.01', 'SLD', 100, '2', 3)], 0)
    report = flex_report('20261112', buys, sales, [])
    ET.SubElement(report.find('.//Transfers'), 'Transfer', conid='123')
    broker._gross_flex = SimpleNamespace(get_report=AsyncMock(return_value=report))
    result = await public_gross()
    assert result['by_symbol']['AVX'] is None and result['total'] is None


async def test_ib_does_not_assume_zero_movements_between_observed_flat_snapshots(broker):
    assert (await public_gross())["total"] == "0"
    # Hidden transfer in/out can balance to zero. A sale may close a transferred
    # lot bought at 10 (a loss of 800) even with this exact execution snapshot.
    buys = [("b.0.01", 100, "1", 1)]
    sales = [("s.0.01", -100, "2", 3)]
    snapshot(broker, [execution("b.0.01", "BOT", 100, "1", 1),
                      execution("s.0.01", "SLD", 100, "2", 3)], 0)
    assert (await public_gross())["by_symbol"] == {"AVX": None}
    report = flex_report("20261112", buys, sales, [])
    broker._gross_flex = SimpleNamespace(get_report=AsyncMock(return_value=report))
    ET.SubElement(report.find(".//Transfers"), "Transfer", conid="123")
    assert (await public_gross())["total"] is None
    # The same cash executions do yield +100 if an independent, matching
    # report confirms there was no stock movement during the period.
    report.find(".//Transfers").clear()
    assert (await public_gross())["total"] == "100"


async def test_flex_download_path_combines_overnight_and_current_lots(broker, monkeypatch):
    from Trader_Server.api import ib_flex
    broker._activity_source = replace(broker._activity_source, flex_positions_at_et_midnight=True)
    buys = [('b.0.01', 100, '1', -1440), ('b.1.01', 100, '1.20', -1439)]
    sales = [('s.0.01', -100, '1.50', 3)]
    snapshot(broker, [execution('s.0.01', 'SLD', 100, '1.50', 3)], 100)
    prior = flex_report('20261111', buys, [], [('b.0.01', 100), ('b.1.01', 100)])
    current = flex_report('20261112', [], sales, [('b.1.01', 100)])
    ready = ET.fromstring('<FlexStatementResponse><Status>Success</Status><ReferenceCode>1234</ReferenceCode></FlexStatementResponse>')
    fetch = AsyncMock(side_effect=[ready, prior, ready, current])
    monkeypatch.setattr(ib_flex, '_fetch_xml', fetch)
    tick = [100.0]
    monkeypatch.setattr(ib_flex, 'time', SimpleNamespace(monotonic=lambda: tick[0]))
    broker._gross_flex = ib_flex.FlexReportSource('fake-token', 'fake-query')
    for _ in range(4):
        result = await public_gross()
        tick[0] += 15
    assert result['complete'] and Decimal(result['total']) == 50
    assert fetch.await_count == 4


async def test_history_warmup_starts_once_skips_busy_and_stops_with_session(broker):
    entered = asyncio.Event()
    stopped = asyncio.Event()

    async def warm(account, day, active):
        assert account == "U1" and day.isoformat() == DAY and active()
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    broker._gross_flex = SimpleNamespace(warm_history=AsyncMock(side_effect=warm))
    await broker.start_account_events()
    await entered.wait()
    await broker.start_account_events()
    broker._trade_activity = 1
    assert not broker._gross_flex.warm_history.await_args.args[2]()
    await broker.stop_account_events()
    assert stopped.is_set() and broker._gross_warm_task is None
    assert broker._gross_flex.warm_history.await_count == 1


async def test_report_work_resumes_for_later_symbols_and_invalidates_revisions(broker, monkeypatch):
    assert (await public_gross())["total"] == "0"
    buys = [("b.0.01", 100, "1", 1), ("b.1.01", 100, "1.20", 2)]
    sales = [("s.0.01", -100, "1.50", 3)]
    fills = [execution(key, "BOT" if qty > 0 else "SLD", abs(qty), price, m)
             for key, qty, price, m in buys + sales]
    report = flex_report("20261112", buys, sales, [("b.1.01", 100)])
    second_buys = [("other." + k, q, p, t) for k, q, p, t in buys]
    second_sales = [("other." + k, q, p, t) for k, q, p, t in sales]
    more = [execution(key, "BOT" if qty > 0 else "SLD", abs(qty), price, m)
            for key, qty, price, m in second_buys + second_sales]
    for item in more:
        item["contract"].symbol, item["contract"].conId = "XYZ", 456
    total = flex_report("20261112", second_buys, second_sales, [("other.b.0.01", 100)])
    for section in ("OpenPositions", "Trades"):
        for row in total.find(".//" + section):
            row.set("conid", "456")
            report.find(".//" + section).append(row)
    snapshot(broker, fills + more, 100)
    broker._ib_app.request_positions.return_value.append({
        "account": "U1", "contract": more[0]["contract"], "position": 100, "average_cost": 999,
    })
    token = [1]
    broker._gross_flex = SimpleNamespace(get_report=AsyncMock(return_value=report),
                                         report_version=lambda _: token[0])
    monkeypatch.setattr(ib, "_LOT_RECONCILE_SECONDS", 0)
    first = await public_gross()
    assert first["by_symbol"] == {"AVX": "50.00", "XYZ": None}
    assert first["by_symbol_status"] == {"XYZ": "conflict"}
    assert Decimal((await public_gross())["total"]) == 80
    # A new execution price in the Gateway must invalidate its cached symbol
    # even when the same Flex report is still being served.
    more[-1]["execution"].price = "1.45"
    assert (await public_gross())["by_symbol"]["XYZ"] is None
    report.findall(".//Trades/Trade")[-1].set("tradePrice", "1.45")
    token[0] += 1
    assert (await public_gross())["total"] is None
    assert Decimal((await public_gross())["total"]) == 75
