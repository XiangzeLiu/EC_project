from datetime import date
from decimal import Decimal as D
from xml.etree import ElementTree as ET

import pytest

from Trader_Server.api.ib_flex_lots import flex_day_trades_match, flex_stock_lots


DAY = date(2026, 11, 27)
CONTRACT = {"accountId": "U1", "conid": "42", "currency": "USD", "assetCategory": "STK", "multiplier": "1"}


def statement(report, start="20261126", end="20261127"):
    elem = ET.SubElement(report, "FlexStatement", accountId="U1", fromDate=start, toDate=end)
    for section in ("OpenPositions", "Trades", "CorporateActions", "Transfers", "TradeTransfers"):
        ET.SubElement(elem, section)
    return elem


def trade(elem, key, quantity, price, *, day="20261127", ref=None):
    side = "BUY" if quantity > 0 else "SELL"
    return ET.SubElement(
        elem.find("Trades"), "Trade", CONTRACT, levelOfDetail="EXECUTION", buySell=side,
        transactionType="ExchTrade", quantity=str(quantity), tradePrice=str(price), tradeDate=day,
        transactionID="tx" + key, ibOrderID="order" + key, ibExecID=key,
        orderReference=ref if ref is not None else ("EC:BTO" if quantity > 0 else "EC:STC"),
    )


def position(elem, key, qty):
    return ET.SubElement(
        elem.find("OpenPositions"), "OpenPosition", CONTRACT, levelOfDetail="LOT",
        position=str(qty), side="Long", reportDate=elem.get("toDate"), costBasisPrice="9999",
        originatingTransactionID="tx" + key, originatingOrderID="order" + key,
    )


@pytest.fixture
def mixed_buys():
    report = ET.Element("FlexStatements")
    elem = statement(report)
    trade(elem, "low.01", 100, "1.00", day="20261126")
    trade(elem, "high.01", 100, "1.20")
    trade(elem, "sale.01", -100, "1.50")
    position(elem, "high.01", 100)
    return report


def lots(report, qty=100, **kwargs):
    return flex_stock_lots(report, "U1", DAY, 42, expected_quantity=D(qty), **kwargs)


def test_non_fifo_and_original_matching(mixed_buys):
    assert lots(mixed_buys) == {"high.01": (D(100), D("1.20"))}
    row = mixed_buys.find(".//OpenPosition")
    row.set("originatingTransactionID", "txlow.01")
    row.set("originatingOrderID", "orderlow.01")
    assert lots(mixed_buys) == {"low.01": (D(100), D("1.00"))}


def test_missing_ref_requires_verified_own_exact_execution(mixed_buys):
    high = mixed_buys.find(".//Trade[@ibExecID='high.01']")
    high.attrib.pop("orderReference")
    assert lots(mixed_buys) is None
    assert lots(mixed_buys, verified_buys={"high.01": (D(100), D("1.20"))})
    assert lots(mixed_buys, verified_buys={"high.01": (D(99), D("1.20"))}) is None


@pytest.mark.parametrize("reference", ["", "TWS DESK"])
def test_opening_inventory_needs_price_proof_but_may_include_external_buys(mixed_buys, reference):
    buy = mixed_buys.find(".//Trade[@ibExecID='high.01']")
    buy.set("orderReference", reference)
    assert lots(mixed_buys, account_inventory=True) == {"high.01": (D(100), D("1.2"))}
    assert lots(mixed_buys) is None
    buy.set("ibOrderID", "mismatch")
    assert lots(mixed_buys, account_inventory=True) is None


def test_account_inventory_rejects_explicit_short_action_and_conflicting_price(mixed_buys):
    buy = mixed_buys.find(".//Trade[@ibExecID='high.01']")
    buy.set("orderReference", "EC:BTC")
    assert lots(mixed_buys, account_inventory=True) is None
    buy.set("orderReference", "")
    assert lots(mixed_buys, account_inventory=True, verified_buys={"high.01": (D(100), D(1))}) is None


@pytest.mark.parametrize(("path", "key", "value"), [
    (".//FlexStatement", "accountId", "U2"),
    (".//FlexStatement", "toDate", "20261126"),
    (".//OpenPosition", "levelOfDetail", "SUMMARY"),
    (".//OpenPosition", "reportDate", "20261126"),
    (".//OpenPosition", "side", "Short"),
    (".//OpenPosition", "originatingOrderID", ""),
    (".//OpenPosition", "originatingTransactionID", "txmissing"),
    (".//OpenPosition", "position", "99"),
    (".//OpenPosition", "currency", "CAD"),
    (".//Trade[@ibExecID='high.01']", "ibOrderID", "another"),
    (".//Trade[@ibExecID='high.01']", "orderReference", "external"),
    (".//Trade[@ibExecID='high.01']", "transactionType", "TradeCancel"),
    (".//Trade[@ibExecID='high.01']", "tradePrice", "NaN"),
    (".//Trade[@ibExecID='high.01']", "quantity", "1"),
    (".//Trade[@ibExecID='high.01']", "conid", "99"),
])
def test_invalid_lot_evidence(mixed_buys, path, key, value):
    mixed_buys.find(path).set(key, value)
    assert lots(mixed_buys) is None


def test_stale_summary_does_not_hide_missing_lot(mixed_buys):
    row = mixed_buys.find(".//OpenPosition")
    ET.SubElement(mixed_buys.find(".//OpenPositions"), "OpenPosition", {
        **row.attrib, "levelOfDetail": "SUMMARY", "position": "99",
    })
    assert lots(mixed_buys) is None


def test_history_coverage_and_adjustments(mixed_buys):
    mixed_buys.find(".//Trade[@ibExecID='high.01']").set("tradeDate", "20261022")
    assert lots(mixed_buys) is None
    prior = statement(mixed_buys, "20261022", "20261125")
    assert lots(mixed_buys)
    adj = ET.SubElement(prior.find("CorporateActions"), "CorporateAction", conid="42")
    assert lots(mixed_buys) is None
    adj.set("conid", "77")
    assert lots(mixed_buys)
    prior.remove(prior.find("Transfers"))
    assert lots(mixed_buys) is None


def test_dated_empty_positions_require_explicit_flat_and_statement(mixed_buys):
    mixed_buys.find(".//OpenPositions").clear()
    assert lots(mixed_buys) is None
    assert lots(mixed_buys, 0) == {}
    mixed_buys.find(".//FlexStatement").remove(mixed_buys.find(".//OpenPositions"))
    assert lots(mixed_buys, 0) is None


def test_stale_missing_extra_duplicate_or_amended_trades(mixed_buys):
    current = {"high.01": ("buy", D(100), D("1.2")), "sale.01": ("sell", D(100), D("1.5"))}
    assert flex_day_trades_match(mixed_buys, "U1", DAY, 42, current)
    assert not flex_day_trades_match(mixed_buys, "U1", DAY, 42, {"sale.01": current["sale.01"]})
    assert not flex_day_trades_match(mixed_buys, "U1", DAY, 42, {**current, "x": current["sale.01"]})
    sale = mixed_buys.find(".//Trade[@ibExecID='sale.01']")
    sale.set("ibExecID", "sale.02")
    assert not flex_day_trades_match(mixed_buys, "U1", DAY, 42, current)
    sale.set("ibExecID", "sale.01")
    trade(mixed_buys.find(".//FlexStatement"), "sale.01", -100, "1.50")
    assert not flex_day_trades_match(mixed_buys, "U1", DAY, 42, current)


def test_multiday_requires_a_dated_prior_snapshot(mixed_buys):
    prior = date(2026, 11, 26)
    assert flex_stock_lots(mixed_buys, "U1", prior, 42, expected_quantity=D(0)) is None
    earlier = position(mixed_buys.find("FlexStatement"), "low.01", 100)
    earlier.set("reportDate", "20261126")
    # Prices may only come from the original execution, irrespective of the
    # presence of a separate contemporary, fee-adjusted closed-lot element.
    earlier.tag = "Lot"
    ET.SubElement(mixed_buys.find(".//Trades"), "Lot", levelOfDetail="CLOSED_LOT")
    assert flex_stock_lots(mixed_buys, "U1", prior, 42, expected_quantity=D(100)) == {
        "low.01": (D(100), D(1)),
    }
    assert lots(mixed_buys) == {"high.01": (D(100), D("1.2"))}


def test_same_trade_in_two_statement_periods_has_one_identity(mixed_buys):
    earlier = statement(mixed_buys, "20261126", "20261126")
    repeated = trade(earlier, "low.01", 100, "1.00", day="20261126")
    assert lots(mixed_buys) is not None
    repeated.set("ibExecID", "other.01")
    assert lots(mixed_buys) is None


def test_ledger_date_does_not_override_verified_execution_day(mixed_buys):
    current = {'high.01': ('buy', D(100), D('1.2')), 'sale.01': ('sell', D(100), D('1.5'))}
    sale = mixed_buys.find(".//Trade[@ibExecID='sale.01']")
    sale.set('tradeDate', '20261128')
    sale.set('dateTime', '2026-11-28T01:00:00Z')  # Nov 27 evening in New York.
    mixed_buys.find('.//FlexStatement').set('toDate', '20261128')
    assert flex_day_trades_match(mixed_buys, 'U1', DAY, 42, current)


def test_fee_update_in_overlapping_report_does_not_change_original_buy(mixed_buys):
    earlier = statement(mixed_buys, '20261126', '20261126')
    repeated = trade(earlier, 'low.01', 100, '1.00', day='20261126')
    repeated.set('ibCommission', '-2')
    assert lots(mixed_buys) is not None
