"""
券商 API 抽象基类

定义所有券商适配器必须实现的统一接口。
每个具体券商实现（Tastytrade / IB 等）需继承此类并实现所有抽象方法。
"""

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Callable, Any
import logging

log = logging.getLogger("trader_server.api.base")


class FinanceCollectionSkipped(RuntimeError):
    """A low-priority finance read was skipped to protect trading traffic."""

    def __init__(self, code: str, message: str):
        self.code = str(code or "FINANCE_COLLECTION_SKIPPED")
        self.message = str(message or "Finance collection skipped")
        super().__init__(f"{self.code}: {self.message}")


class BaseBrokerAPI(ABC):
    """
    券商适配器统一接口
    
    所有券商实现必须遵循以下生命周期:
        connect(credentials) → [is_connected() → 操作 → disconnect()]
    """

    def __init__(self, broker_type: str):
        self.broker_type = broker_type
        self._connected = False
        self._credentials = {}
        self._quote_callback: Callable | None = None
        self._order_event_callback: Callable | None = None
        self._position_event_callback: Callable | None = None
        self._last_connect_error: dict[str, Any] = {
            "code": "",
            "message": "",
            "retryable": True,
        }
    @classmethod
    def capabilities(cls) -> dict[str, bool]:
        """Return the adapter capabilities exposed to upper layers."""
        return {
            "quotes": True,
            "orders": True,
            "cancel_order": True,
            "positions": True,
            "order_query": True,
            "account_activity": False,
            "route_selection": False,
            "hidden_order": False,
        }

    @classmethod
    def supported_tifs(cls) -> tuple[str, ...]:
        """Return TIF values that the adapter can submit safely."""
        return ("Day",)

    @classmethod
    def credential_profiles(cls) -> list[tuple[str, ...]]:
        """
        返回支持的凭证组合（任意一个满足即可）。

        默认空列表表示不做统一校验，由具体适配器自行处理。
        示例：[("token", "secret"), ("account_username", "account_password", "token", "secret")]
        """
        return []

    def normalize_credentials(self, credentials: dict | None) -> dict:
        """
        统一凭证字段名，减少上游分支判断。

        - username -> account_username
        - password -> account_password
        """
        data = dict(credentials or {})
        if "username" in data and "account_username" not in data:
            data["account_username"] = data.get("username")
        if "password" in data and "account_password" not in data:
            data["account_password"] = data.get("password")
        return data

    def validate_credentials(self, credentials: dict | None) -> tuple[bool, str]:
        """
        使用 credential_profiles 做通用校验。
        """
        data = self.normalize_credentials(credentials)
        profiles = self.credential_profiles()
        if not profiles:
            return True, ""

        for profile in profiles:
            if all(str(data.get(k, "")).strip() for k in profile):
                return True, ""

        expected = " or ".join("+".join(p) for p in profiles)
        return False, f"Missing required credentials, expected: {expected}"

    # ── 生命周期 ──────────────────────────────────────────────

    @abstractmethod
    async def connect(self, credentials: dict) -> bool:
        """
        使用凭证连接到券商 API
        
        Args:
            credentials: 券商特定的凭证字典
            
        Returns:
            连接是否成功
        """
        ...

    @abstractmethod
    async def disconnect(self) -> None:
        """断开与券商 API 的连接，释放资源"""
        ...

    async def reconnect(self) -> bool:
        """
        使用缓存的凭证重新连接
        
        默认实现：disconnect + connect。子类可覆写以优化重连逻辑。
        """
        await self.disconnect()
        return await self.connect(self._credentials)

    @abstractmethod
    async def is_connected(self) -> bool:
        """检查当前是否处于已连接状态"""
        ...

    # ── 交易操作 ──────────────────────────────────────────────

    @abstractmethod
    async def place_order(self, order_params: dict) -> dict:
        """
        下单
        
        Args:
            order_params: {
                symbol (str), qty (int), price (float),
                action (str): "Buy to Open" / "Sell to Close" / ...,
                order_type (str): "limit" | "market",
                tif (str): "Day" | "GTC" | ...,
                route (str, optional): broker route/exchange,
                hidden (bool, optional): hidden order flag
            }
            
        Returns:
            {"success": bool, "order_id": str, ...} 或抛异常
        """
        ...

    @abstractmethod
    async def cancel_order(self, order_id: str) -> dict:
        """撤单。Returns: {"success": bool, ...}"""
        ...

    @abstractmethod
    async def get_positions(self, filters: dict | None = None) -> list[dict]:
        """
        获取持仓列表
        
        Args:
            filters: 可选过滤条件，如 {"symbols": ["AAPL"]}
            
        Returns:
            [{"symbol", "quantity", "direction", "average_open_price", "close_price", ...}, ...]
        """
        ...

    async def get_orders(self, mode: str = "live") -> list[dict]:
        """
        查询订单列表（可选能力，默认不支持）

        Args:
            mode: "live" | "all"
        """
        raise NotImplementedError("Order query not supported by this broker adapter")

    async def get_account_activity(self, trade_date: str = "") -> dict:
        """Return account-scoped daily executions and coverage metadata.

        This is deliberately optional so existing adapters and test brokers do
        not need to implement the IB-specific activity contract.
        """
        raise NotImplementedError("Account activity query not supported by this broker adapter")

    async def get_accounts(self) -> list[dict]:
        """Return broker accounts visible to the current connection."""
        raise NotImplementedError("Account discovery not supported by this broker adapter")

    async def get_realized_gross(
        self, trade_date: str, *, trader_id: int | None = None,
        trader_since: datetime | None = None, legacy_exclusive: bool = False,
    ) -> dict | None:
        """Return fee-free stock P&L by symbol, or None if unavailable.

        scope_complete proves the day's visible executions are enumerated;
        complete additionally requires every symbol's amount to be known.
        Missing symbols are zero only with scope_complete, never on read failure.
        An incomplete read may include status and by_symbol_status, using only
        pending, conflict or unavailable for amounts that could not be confirmed.
        A personal query uses SM's authenticated account ID. trader_since is
        the earliest possible platform execution for that trader.
        """
        return None

    async def get_account_summary(self, account_id: str = "") -> dict:
        """Return a non-normalized account summary for validation/diagnostics."""
        raise NotImplementedError("Account summary not supported by this broker adapter")

    async def collect_finance_report(self, trade_date: str, timeout: float = 12.0) -> dict:
        """Return one full day-to-date finance report without changing broker state.

        Implementations must use an already-connected session and must never
        reconnect, place orders, cancel orders, or hold a trading lifecycle
        lock while waiting for broker data.
        """
        raise NotImplementedError("Finance reporting not supported by this broker adapter")

    async def collect_finance_late_fee_report(self, trade_date: str) -> dict | None:
        """Return passive late fee updates without issuing a broker query.

        Adapters that cannot receive asynchronous fee callbacks simply return
        ``None``.  This keeps the finance reporter from querying prior days.
        """
        return None

    async def get_symbol_order_options(self, symbol: str) -> dict[str, Any]:
        """Return safe order-entry options for one confirmed symbol.

        Adapters with symbol-specific routing should override this method. The
        default keeps fixed-route brokers compatible without exposing broker
        SDK objects to upper layers.
        """
        normalized = str(symbol or "").strip().upper()
        detail = self.status_detail()
        options = detail.get("order_options") if isinstance(detail, dict) else {}
        options = options if isinstance(options, dict) else {}
        default_route = str(options.get("default_route") or "SMART").strip().upper() or "SMART"
        routes: list[str] = []
        for route in options.get("routes") or []:
            value = str(route or "").strip().upper()
            if value and value not in routes:
                routes.append(value)
        if default_route not in routes:
            routes.insert(0, default_route)
        route_editable = bool(options.get("route_editable", False))
        return {
            "symbol": normalized,
            "default_route": default_route,
            "routes": routes,
            "route_editable": route_editable,
            "hidden_order": bool(options.get("hidden_order", False)),
            "routes_validated": not route_editable,
            "supported_tifs": list(self.supported_tifs()),
        }

    # ── 行情 ──────────────────────────────────────────────────

    @abstractmethod
    async def subscribe_quotes(self, symbols: list[str]) -> None:
        """订阅行情数据"""
        ...

    @abstractmethod
    async def unsubscribe_quotes(self, symbols: list[str]) -> None:
        """取消订阅行情数据"""
        ...

    async def refresh_quote(
        self,
        symbol: str,
        price_source: str,
        timeout: float = 5.0,
    ) -> dict:
        """Return a quote confirmed after this refresh request started."""
        raise NotImplementedError("Quote refresh is not supported by this broker adapter")

    def set_quote_callback(self, callback: Callable[[dict], None]) -> None:
        """
        注册行情数据回调函数
        
        当有新行情数据时，调用 callback(quote_dict)
        quote_dict 格式: {"symbol", "bid", "ask", "last", "volume", "ts"}
        """
        self._quote_callback = callback

    def _on_quote_data(self, quote: dict) -> None:
        """鍐呴儴鏂规硶锛氬綋鏀跺埌琛屾儏鏁版嵁鏃惰皟鐢ㄥ洖璋?"""
        if self._quote_callback:
            try:
                self._quote_callback(quote)
            except Exception as e:
                log.warning(f"Quote callback error: {e}")

    def set_order_event_callback(self, callback: Callable[[dict], None] | None) -> None:
        self._order_event_callback = callback

    def set_position_event_callback(self, callback: Callable[[dict], None] | None) -> None:
        self._position_event_callback = callback

    def _on_order_event(self, event: dict) -> None:
        if self._order_event_callback:
            try:
                self._order_event_callback(dict(event or {}))
            except Exception as exc:
                log.warning("Order event callback error: %s", exc)

    def _on_position_event(self, event: dict) -> None:
        if self._position_event_callback:
            try:
                self._position_event_callback(dict(event or {}))
            except Exception as exc:
                log.warning("Position event callback error: %s", exc)

    async def start_account_events(self) -> None:
        """Start optional broker account event streams."""

    async def stop_account_events(self) -> None:
        """Stop optional broker account event streams."""

    def set_connection_error(self, code: str, message: str, retryable: bool = True) -> None:
        self._last_connect_error = {
            "code": str(code or ""),
            "message": str(message or ""),
            "retryable": bool(retryable),
        }

    def clear_connection_error(self) -> None:
        self._last_connect_error = {
            "code": "",
            "message": "",
            "retryable": True,
        }

    def get_connection_error(self) -> dict[str, Any]:
        return dict(self._last_connect_error)

    def effective_capabilities(self) -> dict[str, bool]:
        """Return capabilities after applying runtime account restrictions."""
        return dict(self.capabilities())

    def status_detail(self) -> dict[str, Any]:
        """Return non-sensitive broker-specific status details."""
        return {}
    # ── 辅助 ──────────────────────────────────────────────────

    def __repr__(self) -> str:
        status = "CONNECTED" if self._connected else "DISCONNECTED"
        return f"<{self.__class__.__name__} type={self.broker_type} status={status}>"

