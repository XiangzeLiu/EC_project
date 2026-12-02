import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from Trader_Server.api.interactive_brokers import _format_limit_price as format_ib_price
from Trader_Server.api.tastytrade import _format_limit_price as format_tt_price
from Trader_Server.services import trading_svc

ORDER_PARAMS = {
    "symbol": "PENNY",
    "qty": 100,
    "action": "Buy to Open",
    "order_type": "limit",
    "tif": "Day",
    "route": "SMART",
    "hidden": True,
}

PRICE_CASES = (
    (0.9533, "0.9533"),
    (0.95339, "0.9533"),
    (0.99999, "0.9999"),
    ("0.9999999999999999999999999999", "0.9999"),
    (Decimal("0.95339"), "0.9533"),
    (0.0001, "0.0001"),
    ("0.00019", "0.0001"),
    (1, "1.00"),
    ("1.0000", "1.00"),
    (1.00999, "1.00"),
    (1.239, "1.23"),
    (190.259, "190.25"),
)

INVALID_PRICES = (
    None, 0, -0.9533, "-0.00001", "0.00009", "1e-400",
    "NaN", "sNaN", float("nan"), Decimal("NaN"),
    "Infinity", "-Infinity", float("inf"), float("-inf"),
    "not-a-price", "1e1000",
)


class OrderPriceValidationTests(unittest.TestCase):
    def test_limit_price_truncates_without_rounding_at_the_dollar_boundary(self):
        for raw, expected in PRICE_CASES:
            with self.subTest(price=raw):
                params = dict(ORDER_PARAMS, price=raw)
                normalized, error = trading_svc._validate_order_params(params)

                self.assertIsNone(error)
                self.assertEqual(normalized["price"], float(expected))
                self.assertIsInstance(normalized["price"], float)
                self.assertEqual(params["price"], raw)
                self.assertEqual(format_ib_price(normalized["price"]), expected)
                self.assertEqual(format_tt_price(normalized["price"]), expected)

    def test_invalid_or_zero_after_truncation_limit_prices_are_rejected(self):
        for raw in INVALID_PRICES:
            with self.subTest(price=raw):
                normalized, error = trading_svc._validate_order_params(
                    dict(ORDER_PARAMS, price=raw), trace_id="price-review"
                )

                self.assertIsNone(normalized)
                self.assertEqual(error["error_code"], "ORDER_INVALID_PRICE")
                self.assertEqual(error["trace_id"], "price-review")

    def test_market_orders_keep_zero_price(self):
        for raw in (None, 0, 0.95339, 190.259):
            with self.subTest(price=raw):
                normalized, error = trading_svc._validate_order_params(
                    dict(ORDER_PARAMS, order_type="market", price=raw)
                )

                self.assertIsNone(error)
                self.assertEqual(normalized["price"], 0.0)

    def test_non_finite_market_prices_are_rejected(self):
        for raw in ("NaN", "sNaN", "Infinity", "-Infinity"):
            with self.subTest(price=raw):
                normalized, error = trading_svc._validate_order_params(
                    dict(ORDER_PARAMS, order_type="market", price=raw)
                )

                self.assertIsNone(normalized)
                self.assertEqual(error["error_code"], "ORDER_INVALID_PRICE")


class OrderPriceSubmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_order_sides_receive_the_normalized_price_at_the_broker(self):
        broker = SimpleNamespace(
            capabilities=lambda: {"orders": True},
            place_order=AsyncMock(return_value={"success": True, "order_id": "review"}),
        )
        with patch.object(
            trading_svc, "_get_ready_broker", AsyncMock(return_value=(broker, None))
        ):
            for action in ("Buy to Open", "Buy to Close", "Sell to Open", "Sell to Close"):
                for raw, expected in PRICE_CASES:
                    with self.subTest(action=action, price=raw):
                        params = dict(ORDER_PARAMS, action=action, price=raw)
                        result = await trading_svc.place_order(params, "review-session")

                        self.assertTrue(result["success"])
                        submitted = broker.place_order.await_args.args[0]
                        self.assertEqual(submitted, dict(params, price=float(expected)))

    async def test_invalid_prices_never_reach_the_broker(self):
        broker = SimpleNamespace(
            capabilities=lambda: {"orders": True},
            place_order=AsyncMock(return_value={"success": True, "order_id": "review"}),
        )
        with patch.object(
            trading_svc, "_get_ready_broker", AsyncMock(return_value=(broker, None))
        ):
            for raw in INVALID_PRICES:
                with self.subTest(price=raw):
                    result = await trading_svc.place_order(
                        dict(ORDER_PARAMS, price=raw), "review-session"
                    )

                    self.assertFalse(result["success"])
                    self.assertEqual(result["error_code"], "ORDER_INVALID_PRICE")
        broker.place_order.assert_not_awaited()
