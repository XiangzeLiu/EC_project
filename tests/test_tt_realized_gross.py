import asyncio
import datetime
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from Trader_Server.api import tastytrade


UTC = datetime.timezone.utc
DAY = "2026-11-27"
ACCOUNT = "TT-01"
_read_live_order_page = tastytrade._GrossReadSession.live_order_page


def make_trade(tx_id, action, quantity, price, **fields):
    quantity = Decimal(quantity)
    price = Decimal(price)
    values = {
        "id": tx_id,
        "account_number": ACCOUNT,
        "transaction_type": "Trade",
        "instrument_type": "Equity",
        "symbol": "AVX",
        "action": action,
        "quantity": quantity,
        "price": price,
        "value": quantity * price,
        "executed_at": datetime.datetime(2026, 11, 27, 14, tzinfo=UTC),
        "order_id": 20,
    }
    return SimpleNamespace(**(values | fields))


def make_lot(id, buy_id, qty, price):
    return SimpleNamespace(
        id=id,
        transaction_id=buy_id,
        quantity=Decimal(qty),
        price=Decimal(price),
        quantity_direction="Long",
    )


class TastytradeGrossTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        leg = SimpleNamespace(instrument_type="Equity", symbol="AVX", action="Sell to Close")
        order = SimpleNamespace(account_number=ACCOUNT, id=20, legs=[leg])
        self.account = SimpleNamespace(
            account_number=ACCOUNT,
            get_history=AsyncMock(return_value=[]),
            get_transaction=AsyncMock(),
            get_order_history=AsyncMock(return_value=[order]),
            get_live_orders=AsyncMock(return_value=[]),
            get_positions=AsyncMock(),
        )
        self.broker = tastytrade.TastytradeBroker()
        self.broker._connected = True
        self.broker._session = SimpleNamespace(session_token="session")
        self.broker._account = self.account
        async def live_page(reads, account, offset):
            self.assertEqual(offset, 0)
            return await account.get_live_orders(reads.session)

        self.enterContext(patch.object(tastytrade._GrossReadSession, "live_order_page", live_page))

    @unittest.skipUnless(tastytrade._SDK_AVAILABLE, "Requires the installed Tastytrade SDK")
    async def test_personal_order_tag_survives_sdk_submit_history_and_restart(self):
        from tastytrade.order import Leg, PlacedOrder

        refs = []
        async def submit(session, order, dry_run):
            submitted = order.model_dump(by_alias=True, mode="json")
            refs.append(submitted["external-identifier"])
            return SimpleNamespace(order=SimpleNamespace(id=len(refs), status="Filled"))

        def equity_leg(quantity, action):
            return Leg(instrument_type="Equity", symbol="AVX", action=action, quantity=quantity)

        self.broker._get_fresh = AsyncMock(return_value=(self.broker._session, self.account))
        self.broker._get_equity = AsyncMock(return_value=SimpleNamespace(build_leg=equity_leg))
        self.account.place_order = submit
        orders = []
        trades = []
        for key, (owner, price, action) in enumerate([(11, 10, "Buy to Open"), (22, 12, "Buy to Open"),
                                                     (11, 13, "Sell to Close")], 1):
            stamp = datetime.datetime(2026, 11, 27, 14, key, tzinfo=UTC)
            await self.broker.place_order({"symbol": "AVX", "action": action, "price": price,
                                           "qty": 100, "_trader_id": owner})
            fields = {"id": key, "account-number": ACCOUNT, "time-in-force": "Day", "order-type": "Limit",
                      "underlying-symbol": "AVX", "underlying-instrument-type": "Equity", "status": "Filled",
                      "cancellable": False, "editable": False, "edited": False, "updated-at": stamp,
                      "external-identifier": refs[-1], "legs": [{"symbol": "AVX", "action": action,
                      "instrument-type": "Equity", "fills": [{"filled-at": stamp, "fill-price": price,
                      "quantity": 100, "fill-id": str(key)}]}]}
            orders.append(PlacedOrder.model_validate(fields))
            trades.append(make_trade(key, action, 100, price, executed_at=stamp, order_id=key))
        self.assertEqual(len(set(refs)), 3)
        trades[-1].lots = [make_lot("foreign-matched-lot", 2, 100, 12)]
        self.account.opened_at = datetime.datetime(2026, 10, 1, tzinfo=UTC)
        self.account.get_order_history.return_value = orders
        self.account.get_history.return_value = trades
        for owner, expected in ((11, 300), (22, 0), (11, 300)):
            fresh = tastytrade.TastytradeBroker()
            fresh._account, fresh._session, fresh._connected = self.account, self.broker._session, True
            result = await fresh.get_realized_gross(DAY, trader_id=owner)
            self.assertTrue(result["complete"])
            self.assertEqual(Decimal(result["by_symbol"]["AVX"]), expected)
        self.account.get_positions.assert_not_awaited()

    async def test_personal_legacy_gaps_and_foreign_sell_never_publish_a_wrong_total(self):
        own = tastytrade.tt_order_ref(11)
        other = tastytrade.tt_order_ref(22)
        leg = self.account.get_order_history.return_value[0].legs[0]
        orders = [SimpleNamespace(id=key, account_number=ACCOUNT, legs=[leg], external_identifier=ref)
                  for key, ref in ((10, None), (11, own), (12, other))]
        self.account.get_order_history.return_value = orders
        self.account.opened_at = datetime.datetime(2025, 1, 1, tzinfo=UTC)
        self.account.get_history.return_value = [
            make_trade(100, "Buy to Open", 100, 10, order_id=10),
            make_trade(101, "Sell to Close", 100, 13, order_id=11),
            make_trade(102, "Sell to Close", 100, 14, order_id=12, symbol="OTHER"),
        ]
        result = await self.broker.get_realized_gross(DAY, trader_id=11)
        self.assertFalse(result["complete"])
        self.assertEqual(result["by_symbol"], {"AVX": None})
        with patch.dict("os.environ", {"TS_LEGACY_ORDER_OWNERS": '{"TT:TT-01":{"orders":{"10":11}}}'}):
            result = await self.broker.get_realized_gross(DAY, trader_id=11)
        self.assertTrue(result["complete"])
        self.assertEqual(Decimal(result["by_symbol"]["AVX"]), 300)

    async def test_personal_correction_bust_and_repricing_preserve_verified_quantity(self):
        self.account.opened_at = datetime.datetime(2025, 1, 1, tzinfo=UTC)
        own = tastytrade.tt_order_ref(11)
        buy = make_trade(10, "Buy to Open", 100, 10, order_id=17)
        sale = make_trade(11, "Sell to Close", 100, 13, order_id=20)
        leg = self.account.get_order_history.return_value[0].legs[0]
        leg.fills = [SimpleNamespace(filled_at=sale.executed_at, fill_price=13, quantity=100)]
        self.account.get_order_history.return_value[0].external_identifier = own
        self.account.get_order_history.return_value.append(
            SimpleNamespace(id=17, account_number=ACCOUNT, external_identifier=own, legs=[]))
        self.account.get_history.return_value = [buy, sale]
        self.assertEqual(Decimal((await self.broker.get_realized_gross(DAY, trader_id=11))["by_symbol"]["AVX"]), 300)
        corrected = make_trade(12, "Sell to Close", 80, 13, order_id=20)
        bust = make_trade(13, "Sell to Close", 100, 13, order_id=20, reverses_id=11)
        self.account.get_history.return_value = [buy, sale, bust, corrected]
        self.assertEqual(Decimal((await self.broker.get_realized_gross(DAY, trader_id=11))["by_symbol"]["AVX"]), 240)
        # A point lookup can establish a new execution day when the sale disappears from today's list.
        self.account.get_history.return_value = [buy, sale, bust]
        self.account.get_transaction.return_value = corrected
        result = await self.broker.get_realized_gross(DAY, trader_id=11)
        self.assertIsNone(result["by_symbol"]["AVX"])
        corrected.executed_at -= datetime.timedelta(days=1)
        self.account.get_transaction.return_value = corrected
        result = await self.broker.get_realized_gross(DAY, trader_id=11)
        self.assertTrue(result["complete"])
        self.assertEqual(Decimal(result["by_symbol"]["AVX"]), 0)

    async def test_personal_only_buys_skip_prior_history_and_split_vetoes_pre_adjustment_cost(self):
        own = tastytrade.tt_order_ref(11)
        self.account.opened_at = datetime.datetime(2025, 1, 1, tzinfo=UTC)
        buy = make_trade(10, "Buy to Open", 100, 10, order_id=17)
        self.account.get_order_history.return_value = [
            SimpleNamespace(id=k, account_number=ACCOUNT, external_identifier=own, legs=[]) for k in (17, 20)]
        rows = [buy]
        def read_trades(_, **params):
            if params["start_at"] == self.account.opened_at:
                self.assertEqual(params['symbol'], 'AVX')
                return []
            return list(rows)
        self.account.get_history.side_effect = read_trades
        result = await self.broker.get_realized_gross(DAY, trader_id=11)
        self.assertTrue(result["complete"])
        self.assertEqual(self.account.get_history.await_count, 1)
        rows.append(make_trade(11, "Sell to Close", 100, 13, order_id=20,
                               executed_at=buy.executed_at + datetime.timedelta(hours=1)))
        rows.append(SimpleNamespace(account_number=ACCOUNT, transaction_type="Receive Deliver", symbol="AVX",
                                    transaction_sub_type="Forward Split", executed_at=buy.executed_at + datetime.timedelta(minutes=5)))
        result = await self.broker.get_realized_gross(DAY, trader_id=11)
        self.assertFalse(result["complete"])
        self.assertIsNone(result["by_symbol"]["AVX"])

    async def test_realizes_verified_lots_using_original_execution_prices(self):
        overnight = make_trade(
            10, "Buy to Open", 200, "1.25", value=Decimal("-250"),
            executed_at=datetime.datetime(2026, 11, 26, 17, tzinfo=UTC),
        )
        same_day = make_trade(11, "Buy to Open", 50, "1.50")
        first_sale = make_trade(12, "Sell to Close", 100, "2.00", lots=[make_lot("a", 10, 100, "1.25")])
        second_sale = make_trade(
            13, "Sell to Close", 100, "2.50", commission=Decimal("-4"), net_value=Decimal("245"),
            lots=[make_lot("b", 10, 50, "1.25"), make_lot("c", 11, 50, "1.50")],
        )
        self.account.get_history.return_value = [first_sale, same_day, second_sale, first_sale]
        self.account.get_transaction.return_value = overnight

        snapshot = await self.broker.get_realized_gross(DAY)

        self.assertEqual(snapshot, {"by_symbol": {"AVX": "187.50"}, "complete": True, "scope_complete": True})
        self.account.get_transaction.assert_awaited_once()
        reader, tx_id = self.account.get_transaction.await_args.args
        self.assertIs(reader.session, self.broker._session)
        self.assertEqual(tx_id, 10)
        self.assertEqual(self.account.get_history.call_args.kwargs["start_at"].hour, 5)

    async def test_reversed_sale_does_not_count_and_prior_et_day_is_excluded(self):
        sale = make_trade(12, "Sell to Close", 100, "2.00")
        reversal = make_trade(13, "Sell to Close", 100, "2.00", reverses_id=12)
        before_midnight_et = make_trade(
            14, "Sell to Close", 100, "2.00", executed_at=datetime.datetime(2026, 11, 27, 4, 59, tzinfo=UTC),
        )
        self.account.get_history.return_value = [sale, reversal, before_midnight_et]

        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {}, "complete": True, "scope_complete": True})
        self.account.get_transaction.assert_not_awaited()

    async def test_avx_5400_share_closed_position_excludes_78_28_in_fees(self):
        self.account.get_history.return_value = [
            make_trade(10, "Buy to Open", 5350, "4.63", commission=Decimal("25.00")),
            make_trade(11, "Buy to Open", 50, "4.60", commission=Decimal("14.14")),
            make_trade(12, "Sell to Close", 5360, "4.44", commission=Decimal("25.00"),
                       lots=[make_lot("a", 10, 5350, "4.63"), make_lot("b", 11, 10, "4.60")]),
            make_trade(13, "Sell to Close", 40, "4.88", commission=Decimal("14.14"),
                       lots=[make_lot("c", 11, 40, "4.60")]),
        ]
        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {"AVX": "-1006.90"}, "complete": True, "scope_complete": True})

    async def test_missing_cost_marks_the_symbol_unknown(self):
        self.account.get_history.return_value = [make_trade(12, "Sell to Close", 100, "2.00")]

        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {"AVX": None}, "complete": False, "scope_complete": True,
                                                                   "by_symbol_status": {"AVX": "conflict"}})

    async def test_sale_details_recover_partial_overnight_cost_after_restart(self):
        sale = make_trade(12, "Sell to Close", 40, "1.50")
        detail = make_trade(12, "Sell to Close", 40, "1.50", lots=[make_lot("a", 10, 40, "1.00")])
        buy = make_trade(10, "Buy to Open", 100, "1.00", executed_at=datetime.datetime(2026, 11, 24, 16, tzinfo=UTC))
        self.account.get_history.return_value = [sale]
        self.account.get_transaction.side_effect = lambda _, tx_id: {12: detail, 10: buy}[tx_id]
        expected = {"by_symbol": {"AVX": "20.00"}, "complete": True, "scope_complete": True}
        self.assertEqual(await self.broker.get_realized_gross(DAY), expected)

        restarted = tastytrade.TastytradeBroker()
        restarted._connected = True
        restarted._session = SimpleNamespace(session_token="new-session")
        restarted._account = self.account
        self.assertEqual(await restarted.get_realized_gross(DAY), expected)

    async def test_detail_must_match_listed_sale(self):
        listed = make_trade(12, "Sell to Close", 100, "2.00")
        conflicting = make_trade(12, "Sell to Close", 100, "3.00", lots=[make_lot("a", 10, 100, "1.00")])
        self.account.get_history.return_value = [listed, make_trade(10, "Buy to Open", 100, "1.00")]
        self.account.get_transaction.return_value = conflicting
        result = await self.broker.get_realized_gross(DAY)
        self.assertIsNone(result['by_symbol']['AVX'])
        self.assertEqual(result['by_symbol_status'], {'AVX': 'conflict'})

    async def test_one_buy_cannot_back_more_than_its_quantity_across_sales(self):
        self.account.get_history.return_value = [
            make_trade(10, "Buy to Open", 100, "1.00"),
            make_trade(12, "Sell to Close", 80, "2.00", lots=[make_lot("a", 10, 80, "1.00")]),
            make_trade(13, "Sell to Close", 30, "2.00", lots=[make_lot("b", 10, 30, "1.00")]),
        ]
        result = await self.broker.get_realized_gross(DAY)
        self.assertIsNone(result['by_symbol']['AVX'])
        self.assertEqual(result['by_symbol_status'], {'AVX': 'conflict'})

    async def test_known_lots_choose_either_buy_and_requery_reflects_correction(self):
        buys = [make_trade(10, "Buy to Open", 100, "1.00"), make_trade(11, "Buy to Open", 100, "1.20")]
        old = make_trade(12, "Sell to Close", 100, "1.50", lots=[make_lot("a", 10, 100, "1.00")])
        self.account.get_history.return_value = [*buys, old]
        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {"AVX": "50.00"}, "complete": True, "scope_complete": True})

        correction = make_trade(13, "Sell to Close", 100, "1.50", reverses_id=12)
        replacement = make_trade(14, "Sell to Close", 100, "1.50", lots=[make_lot("b", 11, 100, "1.20")])
        self.account.get_history.return_value = [replacement, *buys, correction, old, replacement]
        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {"AVX": "30.00"}, "complete": True, "scope_complete": True})

    async def test_same_second_round_trip_profit_loss_and_flat_exclude_fees(self):
        buy = make_trade(10, "Buy to Open", 100, "1.00", commission=Decimal("2"))
        self.account.get_history.return_value = [buy]
        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {}, "complete": True, "scope_complete": True})
        for price, profit in [("2.00", "100.00"), ("0.90", "-10.00"), ("1.00", "0.00")]:
            with self.subTest(price=price):
                sale = make_trade(12, "Sell to Close", 100, price, commission=Decimal("3"),
                                  lots=[make_lot("a", 10, 100, "1.00")])
                self.account.get_history.return_value = [sale, buy]
                self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {"AVX": profit}, "complete": True, "scope_complete": True})

    @unittest.skipUnless(tastytrade._SDK_AVAILABLE, "Requires the installed Tastytrade SDK")
    async def test_sdk_reads_single_object_and_list_lots_from_http(self):
        import httpx
        from tastytrade.account import Account
        from tastytrade.session import Session

        stamp = "2026-11-27T14:00:00Z"
        fields = {"account-number": ACCOUNT, "transaction-type": "Trade", "transaction-sub-type": "Trade",
                  "description": "", "executed-at": stamp, "transaction-date": DAY, "value": "100",
                  "net-value": "99", "is-estimated-fee": False, "symbol": "AVX", "instrument-type": "Equity",
                  "quantity": "100", "price": "1.00", "order-id": 20}
        lot = {"id": "opening", "transaction-id": 10, "price": "1.00", "quantity": "100",
               "quantity-direction": "Long", "executed-at": stamp, "transaction-date": DAY}
        buy = fields | {"id": 10, "action": "Buy to Open"}
        sell = fields | {"id": 12, "action": "Sell to Close", "price": "2.00", "value": "200"}
        self.account.get_history = Account.get_history.__get__(self.account)
        self.account.get_transaction = Account.get_transaction.__get__(self.account)
        for payload in (lot, [lot]):
            with self.subTest(payload=type(payload).__name__):
                def handler(request):
                    routes = {f"/accounts/{ACCOUNT}/transactions": {"items": [sell | {"lots": payload}]},
                              f"/accounts/{ACCOUNT}/transactions/10": buy}
                    return httpx.Response(200, json={"data": routes[request.url.path]})

                async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://mock.test") as client:
                    session = SimpleNamespace(refresh=AsyncMock(), _client=client)
                    session._paginate = Session._paginate.__get__(session)
                    session._get = Session._get.__get__(session)
                    self.broker._session = session
                    self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {"AVX": "100.00"}, "complete": True, "scope_complete": True})

    @unittest.skipUnless(tastytrade._SDK_AVAILABLE, "Requires the installed Tastytrade SDK")
    async def test_live_order_pages_detect_a_cold_start_gtc_sale_and_resume(self):
        import httpx

        close_stamp = "2026-11-27T15:00:00Z"
        fields = {"account-number": ACCOUNT, "time-in-force": "GTC", "order-type": "Limit",
                  "underlying-symbol": "AVX", "underlying-instrument-type": "Equity",
                  "cancellable": False, "editable": False, "edited": False, "updated-at": close_stamp,
                  "received-at": "2026-11-25T14:00:00Z"}
        sell_leg = {"instrument-type": "Equity", "symbol": "AVX", "action": "Sell to Close"}
        unfilled = fields | {"id": 19, "status": "Cancelled", "legs": [sell_leg]}
        filled_leg = sell_leg | {"fills": [
            {"fill-id": "e1", "quantity": "100", "fill-price": "2.00", "filled-at": close_stamp},
        ]}
        filled = fields | {"id": 20, "status": "Filled", "legs": [filled_leg]}
        case = {"pages": [unfilled, filled], "fault": None, "requests": []}

        def handler(request):
            self.assertEqual(request.url.path, f"/accounts/{ACCOUNT}/orders/live")
            offset = int(request.url.params["page-offset"])
            case["requests"].append(offset)
            self.assertEqual(int(request.url.params["per-page"]), 1)
            if case["fault"] == "overlap" and offset == 1:
                rows = [case["pages"][0]]
            elif case["fault"] == "changed-head" and case["requests"][-3:] == [0, 1, 0]:
                rows = [case["pages"][0] | {"updated-at": "2026-11-27T15:01:00Z"}]
            else:
                rows = [case["pages"][offset]]
            pagination = {"page-offset": offset, "per-page": 1, "total-items": 2, "total-pages": 2,
                          "item-offset": offset, "current-item-count": 1}
            if case["fault"] == "metadata" and offset == 1:
                pagination = None
            return httpx.Response(200, json={"data": {"items": rows}, "pagination": pagination})

        self.account.get_order_history.return_value = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://mock.test") as client:
            self.broker._session = SimpleNamespace(refresh=AsyncMock(), _client=client)
            with (patch.object(tastytrade._GrossReadSession, "live_order_page", _read_live_order_page),
                  patch.object(tastytrade, 'REALIZED_GROSS_LIVE_PAGE_SIZE', 1),
                  patch.object(tastytrade, 'REALIZED_GROSS_MAX_PAGES', 1)):
                for fault in ("overlap", "metadata", "changed-head"):
                    case["requests"].clear()
                    case["fault"] = fault
                    self.assertFalse((await self.broker.get_realized_gross(DAY))["scope_complete"])
                    missing = await self.broker.get_realized_gross(DAY)
                    self.assertFalse(missing["complete"])
                    self.assertFalse(missing["scope_complete"])

                case["fault"] = None
                case["requests"].clear()
                self.assertFalse((await self.broker.get_realized_gross(DAY))["scope_complete"])
                lagging = await self.broker.get_realized_gross(DAY)
                self.assertEqual(case["requests"], [0, 1, 0])
                self.assertEqual(lagging["by_symbol"], {"AVX": None})
                self.assertEqual(lagging["by_symbol_status"], {"AVX": "conflict"})
                self.assertFalse(lagging["complete"])

                self.account.get_history.return_value = [
                    make_trade(10, "Buy to Open", 100, "1.00"),
                    make_trade(12, "Sell to Close", 100, "2.00", lots=[make_lot("a", 10, 100, "1.00")]),
                ]
                self.assertFalse((await self.broker.get_realized_gross(DAY))["complete"])
                recovered = await self.broker.get_realized_gross(DAY)
                self.assertEqual(recovered["by_symbol"], {"AVX": "100.00"})
                self.assertTrue(recovered["complete"])

    @unittest.skipUnless(tastytrade._SDK_AVAILABLE, "Requires the installed Tastytrade SDK")
    async def test_live_page_requires_metadata_at_page_capacity(self):
        import httpx

        row = {"id": 10, "account-number": ACCOUNT, "time-in-force": "Day", "order-type": "Limit",
               "underlying-symbol": "AVX", "underlying-instrument-type": "Equity", "status": "Cancelled",
               "cancellable": False, "editable": False, "edited": False, "updated-at": "2026-11-27T15:00:00Z",
               "legs": [{"instrument-type": "Equity", "symbol": "AVX", "action": "Sell to Close"}]}
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"data": {"items": [row]}}))
        self.account.get_order_history.return_value = []
        async with httpx.AsyncClient(transport=transport, base_url="https://mock.test") as client:
            self.broker._session = SimpleNamespace(refresh=AsyncMock(), _client=client)
            with patch.object(tastytrade._GrossReadSession, "live_order_page", _read_live_order_page):
                with patch.object(tastytrade, 'REALIZED_GROSS_LIVE_PAGE_SIZE', 1):
                    malformed = await self.broker.get_realized_gross(DAY)
                    self.assertFalse(malformed["scope_complete"])
                unpaginated = await self.broker.get_realized_gross(DAY)
                self.assertTrue(unpaginated["complete"])

    async def test_order_fill_before_transaction_posts_does_not_show_zero(self):
        order = self.account.get_order_history.return_value[0]
        order.legs[0].fills = [SimpleNamespace(
            quantity=Decimal(100), filled_at=datetime.datetime(2026, 11, 27, 14, tzinfo=UTC),
        )]

        result = await self.broker.get_realized_gross(DAY)
        self.assertIsNone(result['by_symbol']['AVX'])
        self.assertEqual(result['by_symbol_status'], {'AVX': 'conflict'})

    async def test_unmatched_order_marks_other_sales_in_the_same_symbol_unknown(self):
        self.account.get_history.return_value = [
            make_trade(12, "Sell to Close", 100, "2.00", order_id=99),
            make_trade(13, "Sell to Close", 100, "2.00", lots=[make_lot("a", 10, 100, "1.25")]),
            make_trade(10, "Buy to Open", 100, "1.25"),
        ]

        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {"AVX": None}, "complete": False, "scope_complete": True,
                                                                   "by_symbol_status": {"AVX": "conflict"}})

    async def test_cross_account_history_invalidates_snapshot(self):
        self.account.get_history.return_value = [
            make_trade(12, "Sell to Close", 100, "2.00", account_number="ANOTHER"),
        ]
        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {}, "complete": False, "scope_complete": False})
        self.account.get_order_history.assert_not_awaited()
        self.account.get_transaction.assert_not_awaited()

    async def test_lot_price_that_disagrees_with_execution_is_unknown(self):
        sale = make_trade(12, "Sell to Close", 100, "2.00", lots=[make_lot("a", 10, 100, "1.33")])
        self.account.get_history.return_value = [sale, make_trade(10, "Buy to Open", 100, "1.25")]

        result = await self.broker.get_realized_gross(DAY)
        self.assertIsNone(result["by_symbol"]["AVX"])
        self.assertEqual(result["by_symbol_status"], {"AVX": "conflict"})
        self.assertEqual({call.args[-1] for call in self.account.get_transaction.await_args_list}, {10, 12})
        await self.broker.get_realized_gross(DAY)
        self.assertEqual(self.account.get_transaction.await_count, 2)

    def set_mismatch(self):
        from copy import deepcopy

        buy = make_trade(10, "Buy to Open", 100, "1.00", order_id=19, ext_exec_id="EX-B")
        sale = make_trade(12, "Sell to Close", 40, "1.50", order_id=20, ext_exec_id="EX-S",
                          lots=[make_lot("lot-1", 10, 40, "1.01")])
        sale.lots[0].executed_at = buy.executed_at
        self.account.get_history.return_value = [buy, sale]
        details = {tx.id: deepcopy(tx) for tx in (buy, sale)}
        self.account.get_transaction.side_effect = lambda _, key: details[key]
        self.account.get_order_history.return_value = [
            SimpleNamespace(id=tx.order_id, account_number=ACCOUNT, legs=[SimpleNamespace(
                action=tx.action, symbol="AVX", instrument_type="Equity", fills=[SimpleNamespace(
                    ext_exec_id=tx.ext_exec_id, fill_price=tx.price, quantity=tx.quantity, filled_at=tx.executed_at,
                )],
            )]) for tx in (buy, sale)
        ]
        return buy, sale, details

    async def test_both_order_executions_and_original_match_prove_partial_gross(self):
        self.set_mismatch()
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result['complete'])
        self.assertEqual(Decimal(result['by_symbol']['AVX']), Decimal('20.00'))
        await self.broker.get_realized_gross(DAY)
        self.assertEqual(self.account.get_transaction.await_count, 2)

    async def test_stale_lot_price_in_list_recovers_from_details(self):
        _, _, details = self.set_mismatch()
        details[12].lots[0].price = Decimal('1.00')
        self.account.get_order_history.return_value[0].legs[0].fills.clear()
        result = await self.broker.get_realized_gross(DAY)
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 20)

    async def test_different_detail_lot_references_cannot_replace_list_allocation(self):
        _, _, details = self.set_mismatch()
        self.account.get_history.return_value.append(make_trade(14, 'Buy to Open', 100, '1.20'))
        details[12].lots = [make_lot('different', 14, 40, '1.20')]
        result = await self.broker.get_realized_gross(DAY)
        self.assertIsNone(result['by_symbol']['AVX'])
        self.assertEqual(result['by_symbol_status'], {'AVX': 'conflict'})

    async def test_overnight_cost_mismatch_can_use_complete_intervening_activity_and_order_fills(self):
        buy, sale, details = self.set_mismatch()
        buy.executed_at -= datetime.timedelta(days=3)
        details[10].executed_at = sale.lots[0].executed_at = details[12].lots[0].executed_at = buy.executed_at
        buy_order = self.account.get_order_history.return_value.pop(0)
        buy_order.legs[0].fills[0].filled_at = buy.executed_at
        self.account.get_order = AsyncMock(return_value=buy_order)
        earlier = [buy]
        self.account.get_history.side_effect = lambda _, **kw: earlier if kw['start_at'] == buy.executed_at else [sale]
        result = await self.broker.get_realized_gross(DAY)
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 20)
        earlier.append(SimpleNamespace(id=45, account_number=ACCOUNT, transaction_type='Receive Deliver',
                                       executed_at=buy.executed_at, symbol='AVX', quantity=Decimal(50)))
        result = await self.broker.get_realized_gross(DAY)
        self.assertIsNone(result['by_symbol']['AVX'])

    async def test_missing_lots_use_only_unique_costs_from_complete_lifetime_activity(self):
        opened = self.account.opened_at = datetime.datetime(2026, 11, 23, 12, tzinfo=UTC)
        buy = make_trade(10, 'Buy to Open', 100, '10', executed_at=opened + datetime.timedelta(days=1))
        sale = make_trade(12, 'Sell to Close', 40, '12')
        self.account.get_transaction.return_value = sale
        position = SimpleNamespace(account_number=ACCOUNT, instrument_type='Equity', symbol='AVX',
                                   quantity=Decimal(60), quantity_direction='Long')
        self.account.get_positions.return_value = [position]
        earlier = [buy]
        self.account.get_history.side_effect = lambda _, **kw: earlier if kw['start_at'] == opened else [sale]
        result = await self.broker.get_realized_gross(DAY)
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 80)
        position.quantity += 1
        self.assertIsNone((await self.broker.get_realized_gross(DAY))['by_symbol']['AVX'])
        position.quantity = Decimal(70)
        earlier.append(make_trade(11, 'Buy to Open', 10, '11', executed_at=buy.executed_at))
        self.assertIsNone((await self.broker.get_realized_gross(DAY))['by_symbol']['AVX'])
        earlier.pop()
        position.quantity = Decimal(60)
        earlier.append(SimpleNamespace(id=13, account_number=ACCOUNT, transaction_type='Money Movement',
                                       executed_at=buy.executed_at, quantity=-50, symbol='AVX'))
        self.assertIsNone((await self.broker.get_realized_gross(DAY))['by_symbol']['AVX'])
        # A fully settled earlier movement cannot invalidate the later flat-to-long cycle.
        earlier[-1].executed_at = opened
        self.assertEqual(Decimal((await self.broker.get_realized_gross(DAY))['by_symbol']['AVX']), 80)

    async def test_missing_lots_cannot_override_another_sells_original_execution_conflict(self):
        buy, sale, details = self.set_mismatch()
        self.account.opened_at = buy.executed_at - datetime.timedelta(hours=1)
        missing = make_trade(13, 'Sell to Close', 60, '1.50')
        details[13] = missing
        details[10].price, details[10].value = Decimal(2), Decimal(200)
        self.account.get_history.return_value.append(missing)
        self.account.get_positions.return_value = []
        self.account.get_order_history.return_value[1].legs[0].fills.append(SimpleNamespace(
            ext_exec_id='missing', fill_price=missing.price, quantity=missing.quantity, filled_at=missing.executed_at))
        result = await self.broker.get_realized_gross(DAY)
        self.assertIsNone(result['by_symbol']['AVX'])
        self.assertEqual(result['by_symbol_status']['AVX'], 'conflict')
        self.account.get_positions.assert_not_awaited()

    async def test_historical_page_beyond_head_is_reread_even_during_continuous_use(self):
        opened = self.account.opened_at = datetime.datetime(2026, 11, 23, 12, tzinfo=UTC)
        older = make_trade(10, 'Buy to Open', 100, '10', executed_at=opened)
        other = make_trade(8, 'Buy to Open', 1, '8', executed_at=opened, symbol='OTHER')
        sale = make_trade(12, 'Sell to Close', 100, '12')
        self.account.get_transaction.return_value = sale
        self.account.get_positions.return_value = []
        def history(_, **kw):
            if kw['start_at'] != opened:
                return [sale]
            n = kw['page_offset']
            return tastytrade._GrossPage([[other, older][n]], {
                'page-offset': n, 'per-page': 1, 'total-items': 2, 'total-pages': 2,
            })
        self.account.get_history.side_effect = history
        self.assertEqual((await self.broker.get_realized_gross(DAY))['by_symbol']['AVX'], '200')
        first, pages, stamp = self.broker._gross_prior
        self.broker._gross_prior = (first, pages, stamp - 30)
        older = make_trade(10, 'Buy to Open', 100, '11', executed_at=opened)
        self.assertEqual((await self.broker.get_realized_gross(DAY))['by_symbol']['AVX'], '200')
        self.assertEqual(self.broker._gross_prior[2], stamp - 30)
        self.broker._gross_prior = (first, pages, stamp - tastytrade.REALIZED_GROSS_CACHE_SECONDS)
        self.assertEqual((await self.broker.get_realized_gross(DAY))['by_symbol']['AVX'], '100')

    async def test_partial_sales_of_one_order_on_each_execution_day(self):
        buy = make_trade(10, 'Buy to Open', 100, '10', executed_at=datetime.datetime(2026, 11, 26, 19, tzinfo=UTC))
        first = make_trade(12, 'Sell to Close', 40, '12', executed_at=buy.executed_at, lots=[make_lot('a', 10, 40, '10')])
        second = make_trade(13, 'Sell to Close', 60, '12', lots=[make_lot('b', 10, 60, '10')])
        self.account.get_history.side_effect = lambda _, **kw: [
            tx for tx in (buy, first, second) if kw['start_at'] <= tx.executed_at < kw['end_at']
        ]
        self.account.get_transaction.return_value = buy
        self.account.get_order_history.return_value[0].legs[0].fills = [
            SimpleNamespace(quantity=tx.quantity, filled_at=tx.executed_at, fill_price=tx.price)
            for tx in (first, second)
        ]
        for day, amount in [('2026-11-26', '80'), (DAY, '120')]:
            with self.subTest(day=day):
                result = await self.broker.get_realized_gross(day)
                self.assertEqual(result['by_symbol']['AVX'], amount)

    async def test_mismatch_needs_unadjusted_same_day_units_and_independent_fills(self):
        for condition in ('split', 'unattributed-transfer', 'overnight', 'missing-order-fill', 'buy-changed', 'quantity'):
            with self.subTest(condition=condition):
                self.broker._session = SimpleNamespace(session_token='new-session')
                buy, sale, details = self.set_mismatch()
                if condition in {'split', 'unattributed-transfer'}:
                    self.account.get_history.return_value.append(SimpleNamespace(
                        id=40, account_number=ACCOUNT, transaction_type="Receive Deliver",
                        symbol='AVX' if condition == 'split' else None, quantity=Decimal('40'),
                    ))
                elif condition == 'overnight':
                    buy.executed_at -= datetime.timedelta(days=1)
                    details[10].executed_at = sale.lots[0].executed_at = details[12].lots[0].executed_at = buy.executed_at
                    self.account.get_order_history.return_value[0].legs[0].fills[0].filled_at = buy.executed_at
                elif condition == 'missing-order-fill':
                    self.account.get_order_history.return_value[0].legs[0].fills.clear()
                elif condition == 'buy-changed':
                    details[10].price = Decimal('1.02')
                    details[10].value = Decimal('102')
                else:
                    self.account.get_order_history.return_value[0].legs[0].fills[0].quantity += 1
                result = await self.broker.get_realized_gross(DAY)
                self.assertIsNone(result['by_symbol']['AVX'])
                self.assertEqual(result['by_symbol_status']['AVX'], 'conflict')

    async def test_visible_buy_only_stock_has_known_zero_when_another_sale_lacks_cost(self):
        self.account.get_order_history.return_value.append(SimpleNamespace(
            account_number=ACCOUNT, id=44,
            legs=[SimpleNamespace(instrument_type="Equity", symbol="OPEN", action="Buy to Open")],
        ))
        self.account.get_history.return_value = [
            make_trade(12, "Sell to Close", 100, "2.00"),
            make_trade(15, "Buy to Open", 40, "1.00", symbol="OPEN", order_id=44),
        ]
        self.assertEqual(await self.broker.get_realized_gross(DAY),
                         {"by_symbol": {"AVX": None, "OPEN": "0"}, "complete": False, "scope_complete": True,
                          "by_symbol_status": {"AVX": "conflict"}})

    async def test_sale_with_unidentified_transaction_cannot_publish_other_sales_of_the_same_stock(self):
        self.account.get_history.return_value = [
            make_trade(10, "Buy to Open", 100, "1.00"),
            make_trade(None, "Sell to Close", 10, "2.00"),
            make_trade(12, "Sell to Close", 40, "2.00", lots=[make_lot("lot", 10, 40, "1.00")]),
        ]
        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {"AVX": None}, "complete": False, "scope_complete": True,
                                                                   "by_symbol_status": {"AVX": "conflict"}})

    async def test_sell_fill_with_ambiguous_timestamp_does_not_publish_zero(self):
        self.account.get_order_history.return_value[0].legs[0].fills = [
            SimpleNamespace(quantity=Decimal(40), filled_at=datetime.datetime(2026, 11, 27, 12)),
        ]
        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {"AVX": None}, "complete": False, "scope_complete": True,
                                                                   "by_symbol_status": {"AVX": "conflict"}})

    async def test_page_limit_does_not_publish_a_partial_total(self):
        self.account.get_history.return_value = [make_trade(12, "Sell to Close", 100, "2.00")]
        with patch.object(tastytrade, "REALIZED_GROSS_PAGE_SIZE", 1):
            snapshot = await self.broker.get_realized_gross(DAY)

        self.assertEqual(snapshot, {"by_symbol": {"AVX": None}, "complete": False, "scope_complete": False,
                                    "status": "pending", "by_symbol_status": {"AVX": "conflict"}})
        self.account.get_order_history.assert_not_awaited()

    async def test_busy_trade_skips_new_history_request(self):
        self.broker._trade_activity = 1

        self.assertEqual(await self.broker.get_realized_gross(DAY), {"by_symbol": {}, "complete": False, "scope_complete": False, "status": "pending"})
        self.account.get_history.assert_not_awaited()

    async def test_missing_or_nonfinite_realized_value_does_not_hide_valid_positions(self):
        today = datetime.datetime.now(tastytrade.ZoneInfo("America/New_York")).date()
        position = {
            "symbol": "AVX",
            "quantity": "100",
            "quantity_direction": "Long",
            "average_open_price": "1.25",
            "close_price": "1.50",
        }
        self.account.get_positions.return_value = [
            SimpleNamespace(**position),
            SimpleNamespace(**(position | {"symbol": "OPEN", "realized_day_gain": "NaN"})),
            SimpleNamespace(**(position | {"symbol": "CLOSED", "quantity": 0, "realized_day_gain_date": today})),
            SimpleNamespace(**(position | {"symbol": "OLD", "quantity": 0})),
        ]

        positions = await self.broker.get_positions()

        self.assertEqual([(row["symbol"], row["realized_today"]) for row in positions], [
            ("AVX", None), ("OPEN", None), ("CLOSED", None),
        ])

    def set_round_trips(self, count, *, overnight=False):
        buys, sales, orders = [], [], []
        for i in range(count):
            buy_id, sell_id, order_id = 1000 + i, 2000 + i, 3000 + i
            buys.append(make_trade(buy_id, "Buy to Open", 1, "1.00", order_id=4000+i,
                                  executed_at=datetime.datetime(2026, 11, 26 if overnight else 27, 13, tzinfo=UTC)))
            sales.append(make_trade(sell_id, "Sell to Close", 1, "2.00", order_id=order_id,
                                    lots=[make_lot(str(i), buy_id, 1, "1.00")]))
            orders.append(SimpleNamespace(account_number=ACCOUNT, id=order_id, legs=[SimpleNamespace(
                instrument_type="Equity", symbol="AVX", action="Sell to Close",
                fills=[SimpleNamespace(quantity=Decimal(1), filled_at=sales[-1].executed_at)],
            )]))
        rows = sales if overnight else buys + sales
        self.account.get_history.side_effect = lambda _, **kw: rows[
            kw['page_offset']*kw['per_page']:(kw['page_offset']+1)*kw['per_page']]
        self.account.get_order_history.side_effect = lambda _, **kw: orders[
            kw.get('page_offset', 0)*kw.get('per_page', 50):(kw.get('page_offset', 0)+1)*kw.get('per_page', 50)]
        self.account.get_transaction.side_effect = lambda _, tx_id: {b.id: b for b in buys}[tx_id]
        return rows, orders, buys

    async def test_more_than_first_order_page_returns_all_profit(self):
        self.set_round_trips(51)
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result['complete'])
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 51)

    async def test_exact_five_full_pages_continue_to_the_empty_sixth_page(self):
        self.set_round_trips(625)
        first = await self.broker.get_realized_gross(DAY)
        self.assertFalse(first['complete'])
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result['complete'])
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 625)
        self.assertIn(5, [call.kwargs['page_offset'] for call in self.account.get_history.await_args_list])

    async def test_historical_cost_budget_makes_progress_and_session_replacement_requeries(self):
        self.set_round_trips(25, overnight=True)
        self.assertFalse((await self.broker.get_realized_gross(DAY))['complete'])
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result['complete'])
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 25)
        self.assertEqual(self.account.get_transaction.await_count, 25)
        self.broker._session = SimpleNamespace(session_token='new')
        self.assertFalse((await self.broker.get_realized_gross(DAY))['complete'])
        self.assertEqual(self.account.get_transaction.await_count, 49)

    async def test_fee_only_duplicate_changes_do_not_invalidate_profit(self):
        buy = make_trade(10, 'Buy to Open', 100, '1.00')
        sale = make_trade(12, 'Sell to Close', 100, '2.00', commission=1, net_value=199,
                          lots=[make_lot('a', 10, 100, '1.00')])
        fee_update = SimpleNamespace(**(vars(sale) | {'commission': 2, 'net_value': 198,
                                                     'lots': [make_lot('a', 10, '100.0', '1')]}))
        self.account.get_history.return_value = [buy, sale, fee_update]
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result['complete'])
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 100)

    async def test_reversal_and_replacement_reconcile_old_order_quantity(self):
        buy = make_trade(10, 'Buy to Open', 100, '1.00')
        sale = make_trade(12, 'Sell to Close', 100, '2.00', lots=[make_lot('a', 10, 100, '1.00')])
        reverse = make_trade(13, 'Sell to Close', 100, '2.00', reverses_id=12)
        order = self.account.get_order_history.return_value[0]
        order.legs[0].fills = [SimpleNamespace(quantity=Decimal(100), filled_at=sale.executed_at)]
        self.account.get_history.return_value = [buy, sale, reverse]
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result['complete'])
        self.assertEqual(Decimal(result['by_symbol'].get('AVX', '0')), 0)
        replacement = make_trade(14, 'Sell to Close', 80, '2.00', lots=[make_lot('b', 10, 80, '1.00')])
        self.account.get_history.return_value.append(replacement)
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result['complete'])
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 80)

    async def test_slow_cost_preserves_other_stock_and_complete_execution_scope(self):
        self.account.get_history.return_value = [
            make_trade(10, 'Buy to Open', 100, '1.00'),
            make_trade(12, 'Sell to Close', 100, '2.00', lots=[make_lot('a', 10, 100, '1.00')]),
            make_trade(13, 'Sell to Close', 100, '2.00', symbol='SLOW', order_id=30,
                       lots=[make_lot('b', 11, 100, '1.00')]),
        ]
        self.account.get_order_history.return_value.append(SimpleNamespace(account_number=ACCOUNT, id=30, legs=[
            SimpleNamespace(instrument_type='Equity', symbol='SLOW', action='Sell to Close')]))
        async def stalled(*args):
            await asyncio.Event().wait()
        self.account.get_transaction.side_effect = stalled
        with patch.object(tastytrade, 'REALIZED_GROSS_TIMEOUT_SECONDS', 0.08):
            result = await self.broker.get_realized_gross(DAY)
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 100)
        self.assertIsNone(result['by_symbol']['SLOW'])
        self.assertTrue(result['scope_complete'])
        self.assertFalse(result['complete'])

    async def test_cost_revision_invalidates_cached_historical_price(self):
        from copy import deepcopy
        rows, _, buys = self.set_round_trips(1, overnight=True)
        self.account.get_transaction.side_effect = lambda _, key: deepcopy(buys[0])
        self.assertEqual(Decimal((await self.broker.get_realized_gross(DAY))['by_symbol']['AVX']), 1)
        buys[0].price = Decimal('1.20')
        buys[0].value = Decimal('1.20')
        rows[0].lots[0].price = Decimal('1.20')
        result = await self.broker.get_realized_gross(DAY)
        self.assertEqual(Decimal(result['by_symbol']['AVX']), Decimal('0.80'))
        self.assertEqual(self.account.get_transaction.await_count, 2)

    async def test_failed_early_details_do_not_starve_later_costs(self):
        rows, orders, buys = self.set_round_trips(25, overnight=True)
        rows[-1].symbol = orders[-1].legs[0].symbol = buys[-1].symbol = 'LATER'
        async def lookup(_, tx_id):
            if tx_id != buys[-1].id:
                raise TimeoutError
            return buys[-1]
        self.account.get_transaction.side_effect = lookup
        await self.broker.get_realized_gross(DAY)
        result = await self.broker.get_realized_gross(DAY)
        self.assertEqual(Decimal(result['by_symbol']['LATER']), 1)
        self.assertIsNone(result['by_symbol']['AVX'])

    async def test_partial_order_scan_continues_without_restarting_trade_scan(self):
        self.set_round_trips(6)
        with patch.object(tastytrade, 'REALIZED_GROSS_PAGE_SIZE', 2):
            for _ in range(5):
                result = await self.broker.get_realized_gross(DAY)
                if result['complete']:
                    break
        self.assertTrue(result['complete'])
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 6)

    async def test_cached_cost_expires_and_requery_changes_the_result(self):
        from copy import deepcopy
        rows, _, buys = self.set_round_trips(1, overnight=True)
        self.account.get_transaction.side_effect = lambda _, key: deepcopy(buys[0])
        await self.broker.get_realized_gross(DAY)
        self.broker._gross_details[buys[0].id] = (-1, *self.broker._gross_details[buys[0].id][1:])
        await self.broker.get_realized_gross(DAY)
        self.assertEqual(self.account.get_transaction.await_count, 2)

    async def test_active_large_cost_recovery_is_not_erased_by_cache_age(self):
        self.set_round_trips(40, overnight=True)
        tick = [100.0]
        import time as system_time
        fake_time = SimpleNamespace(monotonic=lambda: tick[0], time=system_time.time)
        with patch.object(tastytrade, 'time', fake_time), patch.object(tastytrade, 'REALIZED_GROSS_MAX_COST_LOOKUPS', 2):
            for _ in range(20):
                result = await self.broker.get_realized_gross(DAY)
                tick[0] += 15
            self.assertTrue(result['complete'])
            self.assertEqual(Decimal(result['by_symbol']['AVX']), 40)

    async def test_official_order_search_contract_and_earlier_gtc_fill(self):
        _, orders, _ = self.set_round_trips(1)
        async def search(_, **params):
            self.assertLessEqual(params['per_page'], 200)
            self.assertEqual(params['start_at'], datetime.datetime(2026, 11, 27, 5, tzinfo=UTC))
            return []  # The order was created before the searched day.
        self.account.get_order_history.side_effect = search
        self.account.get_order = AsyncMock(return_value=orders[0])
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result['complete'])
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 1)
        self.account.get_order.assert_awaited_once_with(self.broker._session, orders[0].id)

    async def test_missing_previously_confirmed_sale_cannot_publish_zero_without_reversal(self):
        buy = make_trade(10, "Buy to Open", 100, "1.00")
        sale = make_trade(12, "Sell to Close", 100, "2.00", lots=[make_lot("a", 10, 100, "1.00")])
        self.account.get_history.return_value = [buy, sale]
        self.assertEqual((await self.broker.get_realized_gross(DAY))["by_symbol"], {"AVX": "100.00"})

        # The order API supplies no fills. The transaction's temporary absence
        # provides no affirmative evidence that it was busted or re-dated.
        self.account.get_history.return_value = [buy]
        result = await self.broker.get_realized_gross(DAY)
        self.assertEqual(result["by_symbol"], {"AVX": None})
        self.assertEqual(result["by_symbol_status"], {"AVX": "conflict"})
        self.assertFalse(result["complete"])

        reversal = make_trade(13, "Sell to Close", 100, "2.00", reverses_id=12)
        self.account.get_history.return_value = [buy, sale, reversal]
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result["complete"])
        self.assertEqual(result["by_symbol"], {"AVX": "0"})

    async def test_missing_observed_sale_cannot_publish_zero_before_cost_is_confirmed(self):
        sale = make_trade(12, "Sell to Close", 100, "2.00")
        self.account.get_history.return_value = [sale]
        self.assertEqual((await self.broker.get_realized_gross(DAY))["by_symbol"], {"AVX": None})

        self.account.get_history.return_value = []
        omitted = await self.broker.get_realized_gross(DAY)
        self.assertEqual(omitted["by_symbol"], {"AVX": None})
        self.assertEqual(omitted["by_symbol_status"], {"AVX": "conflict"})
        self.assertFalse(omitted["complete"])

        self.account.get_history.return_value = [
            make_trade(13, "Sell to Close", 100, "2.00", reverses_id=12),
        ]
        cancelled = await self.broker.get_realized_gross(DAY)
        self.assertEqual(cancelled["by_symbol"], {"AVX": "0"})
        self.assertTrue(cancelled["complete"])

    async def test_order_and_ledger_quantity_must_agree_in_both_directions(self):
        buy = make_trade(10, "Buy to Open", 100, "1.00")
        order = self.account.get_order_history.return_value[0]
        for order_qty, sale_qty in ((40, 100), (100, 40)):
            with self.subTest(order_qty=order_qty, sale_qty=sale_qty):
                sale = make_trade(12, "Sell to Close", sale_qty, "2.00", lots=[make_lot("a", 10, sale_qty, "1.00")])
                order.legs[0].fills = [SimpleNamespace(
                    quantity=Decimal(order_qty), filled_at=sale.executed_at, fill_price=Decimal("2.00"),
                )]
                self.account.get_history.return_value = [buy, sale]
                result = await self.broker.get_realized_gross(DAY)
                self.assertEqual(result["by_symbol"], {"AVX": None})
                self.assertEqual(result["by_symbol_status"], {"AVX": "conflict"})

                order.legs[0].fills[0].quantity = Decimal(sale_qty)
                result = await self.broker.get_realized_gross(DAY)
                self.assertTrue(result["complete"])
                self.assertEqual(Decimal(result["by_symbol"]["AVX"]), Decimal(sale_qty))

    async def test_watched_earlier_gtc_disappears_before_ledger_then_recovers(self):
        buy = make_trade(10, "Buy to Open", 100, "1.00")
        sale = make_trade(12, "Sell to Close", 40, "2.00", lots=[make_lot("a", 10, 40, "1.00")])
        order = self.account.get_order_history.return_value[0]
        order.time_in_force = "GTC"
        order.updated_at = sale.executed_at - datetime.timedelta(days=1)
        order.status = "Live"
        order.legs[0].fills = []
        self.account.get_order_history.return_value = []
        self.account.get_live_orders.return_value = [order]
        self.account.get_order = AsyncMock()
        self.assertTrue((await self.broker.get_realized_gross(DAY))["complete"])

        order.status = "Filled"
        order.updated_at = sale.executed_at
        order.legs[0].fills = [SimpleNamespace(
            quantity=Decimal(40), filled_at=sale.executed_at, fill_price=Decimal("2.00"),
        )]
        self.account.get_order.return_value = order
        self.account.get_live_orders.return_value = []
        result = await self.broker.get_realized_gross(DAY)
        self.assertEqual(result["by_symbol"], {"AVX": None})
        self.assertEqual(result["by_symbol_status"], {"AVX": "conflict"})
        self.account.get_order.assert_awaited_once_with(self.broker._session, order.id)

        self.account.get_history.return_value = [buy, sale]
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result["complete"])
        self.assertEqual(result["by_symbol"], {"AVX": "40.00"})

    async def test_earlier_gtc_stays_discoverable_on_et_rollover(self):
        order = self.account.get_order_history.return_value[0]
        first_day_fill = datetime.datetime(2026, 11, 26, 15, tzinfo=UTC)
        order.time_in_force = "GTC"
        order.updated_at = first_day_fill
        order.status = "Partially Filled"
        order.legs[0].fills = [SimpleNamespace(
            quantity=Decimal(70), filled_at=first_day_fill, fill_price=Decimal("2.00"),
        )]
        self.account.get_order_history.return_value = []
        self.account.get_live_orders.return_value = [order]
        self.account.get_order = AsyncMock(return_value=order)
        self.assertFalse((await self.broker.get_realized_gross("2026-11-26"))["complete"])

        self.account.get_live_orders.return_value = []
        order.status = "Filled"
        order.updated_at = datetime.datetime(2026, 11, 27, 5, 1, tzinfo=UTC)
        order.legs[0].fills.append(SimpleNamespace(
            quantity=Decimal(30), filled_at=order.updated_at, fill_price=Decimal("2.00"),
        ))
        pending = await self.broker.get_realized_gross(DAY)
        self.assertEqual(pending["by_symbol"], {"AVX": None})
        self.assertEqual(pending["by_symbol_status"], {"AVX": "conflict"})
        self.account.get_order.assert_awaited_once_with(self.broker._session, order.id)

        buy = make_trade(10, "Buy to Open", 100, "1.00")
        sale = make_trade(12, "Sell to Close", 30, "2.00", executed_at=order.updated_at,
                          lots=[make_lot("a", 10, 30, "1.00")])
        buy.executed_at = first_day_fill
        self.account.get_history.return_value = [sale]
        self.account.get_transaction.return_value = buy
        recovered = await self.broker.get_realized_gross(DAY)
        self.assertTrue(recovered["complete"])
        self.assertEqual(recovered["by_symbol"], {"AVX": "30.00"})

    async def test_cancelled_earlier_gtc_with_only_prior_fills_explicitly_returns_zero(self):
        order = self.account.get_order_history.return_value[0]
        order.time_in_force = "GTC"
        order.status = "Cancelled"
        order.updated_at = datetime.datetime(2026, 11, 27, 15, tzinfo=UTC)
        order.legs[0].fills = [SimpleNamespace(
            quantity=Decimal(70), filled_at=datetime.datetime(2026, 11, 26, 15, tzinfo=UTC),
            fill_price=Decimal("2.00"),
        )]
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result["complete"])
        self.assertEqual(result["by_symbol"], {"AVX": "0"})

        # A terminal stream notification can be the only discovery of this ID.
        self.broker._watch_gross_order(order, datetime.date.fromisoformat(DAY))
        self.account.get_order_history.return_value = []
        self.account.get_order = AsyncMock(return_value=order)
        result = await self.broker.get_realized_gross(DAY)
        self.account.get_order.assert_awaited_once_with(self.broker._session, order.id)
        self.assertTrue(result["complete"])
        self.assertEqual(result["by_symbol"], {"AVX": "0"})

    async def test_new_sell_and_unchanged_slow_cost_keep_independent_status(self):
        buy = make_trade(10, "Buy to Open", 100, "1.00")
        sale = make_trade(12, "Sell to Close", 100, "2.00", lots=[make_lot("a", 10, 100, "1.00")])
        slow_buy = make_trade(11, "Buy to Open", 100, "1.00", symbol="SLOW")
        slow_sale = make_trade(13, "Sell to Close", 100, "2.00", symbol="SLOW", order_id=30,
                              lots=[make_lot("b", 11, 100, "1.00")])
        self.account.get_order_history.return_value.append(SimpleNamespace(
            account_number=ACCOUNT, id=30,
            legs=[SimpleNamespace(instrument_type="Equity", symbol="SLOW", action="Sell to Close")],
        ))
        self.account.get_history.return_value = [buy, sale, slow_buy, slow_sale]
        self.assertEqual((await self.broker.get_realized_gross(DAY))["by_symbol"], {"AVX": "100.00", "SLOW": "100.00"})

        correction = make_trade(14, "Sell to Close", 100, "2.00", reverses_id=12)
        replacement = make_trade(15, "Sell to Close", 100, "2.20", lots=[make_lot("c", 10, 100, "1.00")])
        self.account.get_transaction.side_effect = TimeoutError
        self.account.get_history.return_value = [sale, correction, replacement, slow_sale]
        result = await self.broker.get_realized_gross(DAY)
        self.assertEqual(result["by_symbol"], {"AVX": None, "SLOW": None})
        self.assertEqual(result["by_symbol_status"], {"AVX": "conflict", "SLOW": "pending"})

        self.account.get_history.return_value.extend([buy, slow_buy])
        result = await self.broker.get_realized_gross(DAY)
        self.assertTrue(result["complete"])
        self.assertEqual(result["by_symbol"], {"AVX": "120.00", "SLOW": "100.00"})

    async def test_earlier_orders_and_costs_both_make_progress(self):
        _, orders, _ = self.set_round_trips(25, overnight=True)
        self.account.get_order_history.side_effect = lambda *args, **kw: []
        self.account.get_order = AsyncMock(side_effect=lambda _, key: {order.id: order for order in orders}[key])
        for _ in range(8):
            result = await self.broker.get_realized_gross(DAY)
            if result['complete']:
                break
        self.assertTrue(result['complete'])
        self.assertEqual(Decimal(result['by_symbol']['AVX']), 25)
        self.assertEqual(self.account.get_order.await_count, 25)
        self.assertEqual(self.account.get_transaction.await_count, 25)

    async def test_public_profit_chain_preserves_known_stock_and_zero_with_missing_cost(self):
        from zoneinfo import ZoneInfo
        from Client.services.trading_session import TradingSession
        from Client.ui_qt.main_window import TradingTerminalQt
        from Trader_Server.network import ws_server
        from Trader_Server.services import trading_svc

        ny = ZoneInfo('America/New_York')
        day = datetime.datetime.now(ny).date()
        stamp = datetime.datetime.combine(day, datetime.time(12), ny)
        self.account.get_history.return_value = [
            make_trade(10, 'Buy to Open', 100, '1.00', executed_at=stamp),
            make_trade(12, 'Sell to Close', 100, '2.00', executed_at=stamp,
                       lots=[make_lot('a', 10, 100, '1.00')]),
            make_trade(13, 'Sell to Close', 100, '2.00', symbol='MISSING', order_id=30, executed_at=stamp),
        ]
        self.account.get_order_history.return_value.append(SimpleNamespace(account_number=ACCOUNT, id=30, legs=[
            SimpleNamespace(instrument_type='Equity', symbol='MISSING', action='Sell to Close')]))
        self.account.get_transaction.return_value = None
        for order in self.account.get_order_history.return_value:
            order.external_identifier = tastytrade.tt_order_ref(11)
        self.account.opened_at = stamp - datetime.timedelta(days=1)
        conn = {'auth': True, 'session_id': 'sid', 'username': 'test-trader', 'server_id': 'tt-test', 'trader_id': 11}
        with (patch.object(trading_svc, 'get_broker_snapshot', return_value=(self.broker, 1)),
              patch.dict(ws_server._connections, {object(): conn}, clear=True)):
            response = await ws_server._handle_realized_gross_query({'id': 'test'}, 'sid', conn=conn)
        session = TradingSession(Mock())
        session.connected = True
        session._se_client = Mock(is_connected=True)
        session.set_broker_detail({'connected': True, 'capabilities': {'realized_gross': True}})
        session._request_se = Mock(return_value=response)
        window = SimpleNamespace(
            _broker_positions_raw=[{'symbol': 'HELD', 'qty': 10}], _positions_snapshot_received=True,
            _realized_gross=session.query_realized_gross(), _latest_quote_snapshot=lambda symbol: {},
            positions_model=Mock(), metric_realized=(None, Mock()), metric_shares=(None, Mock()),
            metric_unrealized=(None, Mock()),
        )
        TradingTerminalQt._update_positions(window, [], activity_only=True)
        rows = {row[0]: row[7] for row in window.positions_model.set_rows.call_args.args[0]}
        self.assertEqual(rows, {'HELD': '+0.00', 'AVX': '+100.00', 'MISSING': '--'})
        window.metric_realized[1].setText.assert_called_with('--')
