import asyncio
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree as ET

import httpx
import pytest

from Trader_Server.api import ib_flex as flex


pytestmark = pytest.mark.anyio
DAY = date(2026, 11, 30)
TOKEN = "test-secret-token"
REPORT = b"""<FlexQueryResponse><FlexStatements count="2">
<FlexStatement accountId="U2"><Trades/></FlexStatement>
<FlexStatement accountId="U1"><Trades/><OpenPositions/></FlexStatement>
</FlexStatements></FlexQueryResponse>"""
READY = b"""<FlexStatementResponse><Status>Success</Status><ReferenceCode>1234</ReferenceCode>
<url>https://example.invalid/download</url></FlexStatementResponse>"""


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def clock(monkeypatch):
    value = [100.0]
    monkeypatch.setattr(flex, "time", SimpleNamespace(monotonic=lambda: value[0]))
    return value


def fail(code):
    return ET.fromstring(f"<FlexStatementResponse><Status>Warn</Status><ErrorCode>{code}</ErrorCode></FlexStatementResponse>")


async def test_flex_opt_in_and_secret_repr(monkeypatch):
    monkeypatch.delenv("TS_IB_GROSS_FLEX_TOKEN", raising=False)
    monkeypatch.delenv("TS_IB_GROSS_FLEX_QUERY_ID", raising=False)
    assert flex.FlexReportSource.from_environment() is None
    monkeypatch.setenv("TS_IB_GROSS_FLEX_TOKEN", TOKEN)
    assert flex.FlexReportSource.from_environment() is None
    monkeypatch.setenv("TS_IB_GROSS_FLEX_QUERY_ID", "234")
    source = flex.FlexReportSource.from_environment()
    assert source is not None and TOKEN not in repr(source)


async def test_send_then_poll_same_reference_and_scope_cached_report(monkeypatch, clock):
    responses = AsyncMock(side_effect=[
        ET.fromstring(READY), fail(1019), fail(1018), ET.fromstring(REPORT), ET.fromstring(READY),
    ])
    monkeypatch.setattr(flex, "_fetch_xml", responses)
    source = flex.FlexReportSource(TOKEN, "234")
    assert await source.get_report("U1", DAY) is None
    assert await source.get_report("U1", DAY) is None
    assert responses.await_count == 1
    clock[0] += 15
    assert await source.get_report("U1", DAY) is None
    clock[0] += 15
    assert await source.get_report("U1", DAY) is None
    clock[0] += 20
    assert await source.get_report("U1", DAY) is None
    clock[0] += 40
    root = await source.get_report("U1", DAY)
    assert [row.get("accountId") for row in root.findall("./FlexStatements/FlexStatement")] == ["U1"]
    assert root.find("FlexStatements").get("count") == "1"
    assert await source.get_report("U1", DAY) is root
    assert [call.args[1] for call in responses.await_args_list] == ["234", "1234", "1234", "1234"]
    assert await source.get_report("U2", DAY) is None
    clock[0] += 15
    assert await source.get_report("U2", DAY) is None
    assert responses.await_args.args[1] == "234"


async def test_cache_expires_on_failures_or_new_day(monkeypatch, clock):
    responses = AsyncMock(side_effect=[
        ET.fromstring(READY), ET.fromstring(REPORT), TimeoutError, TimeoutError, TimeoutError,
    ])
    monkeypatch.setattr(flex, "_fetch_xml", responses)
    source = flex.FlexReportSource(TOKEN, "234")
    await source.get_report("U1", DAY)
    clock[0] += 15
    report = await source.get_report("U1", DAY)
    clock[0] += 121
    assert await source.get_report("U1", DAY) is report
    clock[0] += 180
    assert await source.get_report("U1", DAY) is None
    clock[0] += 15
    assert await source.get_report("U1", DAY + timedelta(days=1)) is None
    assert responses.await_count == 5


async def test_read_budget_and_inflight_merge(monkeypatch, clock):
    entered, ended = asyncio.Event(), asyncio.Event()

    async def stalled(*args, **kwargs):
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:
            ended.set()

    fetch = AsyncMock(side_effect=stalled)
    monkeypatch.setattr(flex, "_fetch_xml", fetch)
    monkeypatch.setattr(flex, "_IO_TIMEOUT", 0.02)
    source = flex.FlexReportSource(TOKEN, "234")
    task = asyncio.create_task(source.get_report("U1", DAY))
    await entered.wait()
    assert await source.get_report("U1", DAY) is None
    assert await task is None and ended.is_set()
    assert await source.get_report("U1", DAY) is None
    assert fetch.await_count == 1


class Body(httpx.AsyncByteStream):
    def __init__(self, content):
        self.content = content

    async def __aiter__(self):
        yield self.content


@pytest.mark.parametrize("body,status,valid", [
    (READY, 200, True),
    (b"", 302, False),
    (b"<!DOCTYPE note [<!ENTITY dummy 'foo'>]><note>&dummy;</note>", 200, False),
    (b"<x/>" + b" " * 17000, 200, False),
    (b"incomplete", 200, False),
])
async def test_http_uses_fixed_tls_endpoint_and_bounds_xml(monkeypatch, caplog, body, status, valid):
    calls = []

    async def respond(request):
        calls.append((request.url.host, request.url.path, request.url.params["q"]))
        assert request.url.scheme == "https"
        assert request.url.params["v"] == "3"
        assert request.headers["User-Agent"]
        return httpx.Response(status, stream=Body(body), headers={"Location": "https://example.invalid/"})

    monkeypatch.setattr(flex.httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    if valid:
        assert (await flex._fetch_xml(TOKEN, "234", retrieve=False)).tag == "FlexStatementResponse"
        await flex._fetch_xml(TOKEN, "1234", retrieve=True)
    else:
        with pytest.raises((ValueError, ET.ParseError)):
            await flex._fetch_xml(TOKEN, "234", retrieve=False)
    expected = [("ndcdyn.interactivebrokers.com", "/AccountManagement/FlexWebService/SendRequest", "234")]
    if valid:
        expected.append(("ndcdyn.interactivebrokers.com", "/AccountManagement/FlexWebService/GetStatement", "1234"))
    assert calls == expected
    assert TOKEN not in caplog.text


async def test_send_request_carries_explicit_dates(monkeypatch):
    seen = []
    async def respond(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, stream=Body(READY))
    monkeypatch.setattr(flex.httpx, 'AsyncHTTPTransport', lambda **kwargs: httpx.MockTransport(respond))
    await flex._fetch_xml(TOKEN, '234', retrieve=False, first=DAY-timedelta(days=3), last=DAY)
    assert seen[0]['fd'] == '20261127' and seen[0]['td'] == '20261130'


async def test_previous_and_current_reports_are_kept_together(monkeypatch, clock):
    def report(stamp):
        return ET.fromstring(f'<FlexQueryResponse><FlexStatements><FlexStatement accountId="U1" '
                             f'fromDate="{stamp}" toDate="{stamp}"><Trades/><OpenPositions/>'
                             '</FlexStatement></FlexStatements></FlexQueryResponse>')
    fetch = AsyncMock(side_effect=[ET.fromstring(READY), report('20261129'),
                                  ET.fromstring(READY), report('20261130')])
    monkeypatch.setattr(flex, '_fetch_xml', fetch)
    source = flex.FlexReportSource(TOKEN, '234')
    combined = None
    for _ in range(4):
        combined = await source.get_report('U1', DAY)
        clock[0] += 15
    assert {row.get('toDate') for row in combined.iter('FlexStatement')} == {'20261129', '20261130'}
    assert fetch.await_args_list[0].kwargs['last'] == DAY-timedelta(days=1)
    assert fetch.await_args_list[2].kwargs['first'] == DAY


async def test_slightly_over_one_second_response_can_complete(monkeypatch, clock):
    async def delayed(*args, **kwargs):
        await asyncio.sleep(1.05)
        return ET.fromstring(READY)
    monkeypatch.setattr(flex, '_fetch_xml', delayed)
    source = flex.FlexReportSource(TOKEN, '234')
    await source.get_report('U1', DAY)
    assert source._reference == '1234'


async def test_reset_rejects_late_response_and_frees_reports(monkeypatch, clock):
    entered, release = asyncio.Event(), asyncio.Event()
    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return ET.fromstring(READY)
    monkeypatch.setattr(flex, '_fetch_xml', delayed)
    source = flex.FlexReportSource(TOKEN, '234')
    task = asyncio.create_task(source.get_report('U1', DAY))
    await entered.wait()
    source.reset()
    release.set()
    assert await task is None
    assert not source._reports and not source._due and not source._reference


async def test_missing_old_buy_adds_earlier_contiguous_request(monkeypatch, clock):
    report = ET.fromstring('<FlexQueryResponse><FlexStatements><FlexStatement accountId="U1" '
                          'fromDate="20251201" toDate="20261129"><Trades/><OpenPositions>'
                          '<OpenPosition levelOfDetail="LOT" originatingTransactionID="old"/>'
                          '</OpenPositions></FlexStatement></FlexStatements></FlexQueryResponse>')
    responses = AsyncMock(side_effect=[ET.fromstring(READY), report, ET.fromstring(READY),
                                      ET.fromstring(REPORT), ET.fromstring(READY)])
    monkeypatch.setattr(flex, '_fetch_xml', responses)
    source = flex.FlexReportSource(TOKEN, '234')
    for _ in range(5):
        await source.get_report('U1', DAY)
        clock[0] += 15
    requested = [call.kwargs for call in responses.await_args_list if not call.kwargs['retrieve']]
    assert len(requested) == 3
    assert requested[2]['last'] == requested[0]['first'] - timedelta(days=1)
    assert (requested[2]['last'] - requested[2]['first']).days == 364


async def test_report_expiry_does_not_erase_known_inventory_adjustment(monkeypatch, clock):
    report = ET.fromstring('<FlexQueryResponse><FlexStatements><FlexStatement accountId="U1" '
                          'fromDate="20261130" toDate="20261130"><Trades/><OpenPositions/>'
                          '<Transfers><Transfer conid="42"/></Transfers></FlexStatement>'
                          '</FlexStatements></FlexQueryResponse>')
    responses = AsyncMock(side_effect=[ET.fromstring(READY), report, TimeoutError])
    monkeypatch.setattr(flex, '_fetch_xml', responses)
    source = flex.FlexReportSource(TOKEN, '234')
    await source.get_report('U1', DAY)
    clock[0] += 15
    await source.get_report('U1', DAY)
    assert source.has_reported_adjustment('U1', DAY, 42)
    clock[0] += 301
    assert await source.get_report('U1', DAY) is None
    assert source.has_reported_adjustment('U1', DAY, 42)
    assert not source.has_reported_adjustment('U1', DAY, 43)
    source.reset()
    assert not source.has_reported_adjustment('U1', DAY, 42)


async def test_prewarm_shares_one_history_request_with_foreground(monkeypatch, clock):
    monkeypatch.setattr(flex, "_POLL_SECONDS", 0)
    ready, release = asyncio.Event(), asyncio.Event()
    async def fetch(*args, retrieve, **kwargs):
        if retrieve:
            return ET.fromstring(REPORT)
        ready.set()
        await release.wait()
        return ET.fromstring(READY)

    read = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(flex, "_fetch_xml", read)
    source = flex.FlexReportSource(TOKEN, "234")
    warm = asyncio.create_task(source.warm_history("U1", DAY, lambda: True))
    await ready.wait()
    assert await source.get_report("U1", DAY) is None
    assert source.missing_status("U1", DAY) == "pending"
    release.set()
    await warm
    assert read.await_count == 2 and source.report_version(source._report)
    await source.warm_history("U1", DAY, lambda: True)
    assert read.await_count == 2
    monkeypatch.setattr(flex, "_fetch_xml", AsyncMock(side_effect=TimeoutError))
    await source.get_report("U1", DAY)
    assert source.missing_status("U1", DAY) == "unavailable"


async def test_lot_report_version_tracks_report_facts_not_generation_time(monkeypatch, clock):
    def statement(generated, shares):
        xml = ET.fromstring(REPORT)
        row = xml.findall(".//FlexStatement")[-1]
        row.set("whenGenerated", generated)
        ET.SubElement(row.find("OpenPositions"), "OpenPosition", position=shares)
        return xml

    responses = [statement("09:30", "5"), statement("09:40", "5"), statement("10:00", "4")]
    read = AsyncMock(side_effect=[item for response in responses for item in (ET.fromstring(READY), response)])
    source = flex.FlexReportSource(TOKEN, "234")
    monkeypatch.setattr(flex, "_fetch_xml", read)
    versions = []
    for _ in responses:
        source.reset()
        clock[0] += 15
        await source.get_report("U1", DAY)
        clock[0] += 15
        fresh = await source.get_report("U1", DAY)
        versions.append(source.report_version(fresh))
    assert versions[0] == versions[1] and versions[1] != versions[2]
