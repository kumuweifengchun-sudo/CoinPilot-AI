"""币航云端量化后端（FastAPI + TimescaleDB）异步客户端。"""
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation
import json
import time
from typing import Literal
from urllib.parse import quote, urlencode, urlparse

from coinpilot_ai.market.buffer import CandleRow, candle
from .transport import ApiError, JsonTransport

DEFAULT_BACKEND_URL = "https://coin.new-shrimp.icu"

PUBLIC_RELAY_PATHS: frozenset[str] = frozenset({
    "/api/v5/public/instruments",
    "/api/v5/market/candles",
    "/api/v5/market/history-candles",
    "/api/v5/market/tickers",
    "/api/v5/market/ticker",
    "/api/v5/market/books",
    "/api/v5/market/trades",
    "/api/v5/public/funding-rate",
    "/api/v5/public/funding-rate-history",
    "/api/v5/public/open-interest",
    "/api/v5/public/mark-price",
    "/api/v5/market/index-tickers",
})


def normalize_backend_url(value: str) -> str:
    text = value.strip().rstrip("/")
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("后端地址须以 http:// 或 https:// 开头，例如 https://coin.new-shrimp.icu")
    if parsed.username or parsed.password:
        raise ValueError("后端地址不能包含明文账号密码")
    return text


class CloudBackendClient:
    """复用 JsonTransport 访问用户自托管的 CoinPilot AI 后端，Token 仅来源于安全凭据库。"""

    def __init__(self, transport: JsonTransport, *, enabled: bool = False,
                 base_url: str = DEFAULT_BACKEND_URL, token: str = "") -> None:
        self.transport = transport
        self.enabled = bool(enabled)
        self.base_url = base_url.strip().rstrip("/") or DEFAULT_BACKEND_URL
        self.token = token.strip()
        self.PUBLIC_RELAY_PATHS = PUBLIC_RELAY_PATHS
        self.last_relay_ok: bool | None = None
        self.last_relay_source = ""
        self.last_relay_time = 0.0

    def configure(self, *, enabled: bool, base_url: str, token: str) -> None:
        self.enabled = bool(enabled)
        self.base_url = normalize_backend_url(base_url) if base_url.strip() else DEFAULT_BACKEND_URL
        self.token = token.strip()
        self.last_relay_ok = None
        self.last_relay_source = ""
        self.last_relay_time = 0.0

    @property
    def configured(self) -> bool:
        return self.enabled and bool(self.base_url) and bool(self.token)

    @property
    def host_label(self) -> str:
        parsed = urlparse(self.base_url)
        return parsed.netloc or self.base_url

    def relay_request_target(self, path: str, params: Mapping[str, object] | None = None) -> tuple[str, dict[str, str]]:
        query: dict[str, str] = {"path": path}
        if params:
            for key, value in params.items():
                if value is not None and value != "" and key != "path":
                    query[str(key)] = str(value)
        url = self.base_url + "/api/v1/okx/public?" + urlencode(query)
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.token}"}
        return url, headers

    def ws_url(self, group: Literal["public", "business"]) -> str:
        if self.base_url.startswith("https://"):
            ws_base = "wss://" + self.base_url[len("https://"):]
        elif self.base_url.startswith("http://"):
            ws_base = "ws://" + self.base_url[len("http://"):]
        else:
            ws_base = self.base_url
        return f"{ws_base}/api/v1/ws/okx/{group}?token={quote(self.token, safe='')}"

    def update_latest_target(self) -> tuple[str, dict[str, str]]:
        url = self.base_url + "/api/v1/updates/latest"
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.token}"}
        return url, headers

    def update_asset_target(self, tag: str, name: str) -> tuple[str, dict[str, str]]:
        url = self.base_url + "/api/v1/updates/asset?" + urlencode({"tag": tag, "name": name})
        headers = {"Accept": "application/octet-stream", "Authorization": f"Bearer {self.token}"}
        return url, headers

    def icon_target(self, base_symbol: str) -> tuple[str, dict[str, str]]:
        clean = base_symbol.strip().upper()
        url = self.base_url + "/api/v1/assets/icon/" + quote(clean, safe="")
        headers = {"Accept": "image/png", "Authorization": f"Bearer {self.token}"}
        return url, headers

    def mark_relay_ok(self, source: str = "cloud") -> None:
        self.last_relay_ok = True
        self.last_relay_source = source
        self.last_relay_time = time.time()

    def mark_relay_fallback(self) -> None:
        self.last_relay_ok = False
        self.last_relay_source = "fallback_okx"
        self.last_relay_time = time.time()

    def _request(
        self,
        method: str,
        path: str,
        callback: Callable[[object, ApiError | None], None],
        *,
        params: Mapping[str, str] | None = None,
        data: Mapping[str, object] | None = None,
        auth: bool = True,
        url_override: str | None = None,
        token_override: str | None = None,
        timeout: int = 30000,
    ) -> str | None:
        base = (url_override or self.base_url).strip().rstrip("/")
        tok = (token_override if token_override is not None else self.token).strip()
        if not base:
            callback(None, ApiError("尚未配置云端后端地址"))
            return None
        headers: dict[str, str] = {"Accept": "application/json"}
        if auth:
            if not tok:
                callback(None, ApiError("请先在设置中配置云端后端 API Token"))
                return None
            headers["Authorization"] = f"Bearer {tok}"
        full_path = path
        if params:
            full_path += "?" + urlencode({k: v for k, v in params.items() if v != ""})
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8") if data is not None else b""
        return self.transport.request(method, base + full_path, headers, body, callback, timeout=timeout)

    def health(
        self,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        url_override: str | None = None,
    ) -> str | None:
        def done(result: object, error: ApiError | None) -> None:
            if error or not isinstance(result, dict):
                callback(None, error or ApiError("后端健康检查响应无效"))
                return
            callback(dict(result), None)

        return self._request("GET", "/health", done, auth=False, url_override=url_override, timeout=10000)

    def sync_status(
        self,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        url_override: str | None = None,
        token_override: str | None = None,
    ) -> str | None:
        def done(result: object, error: ApiError | None) -> None:
            if error or not isinstance(result, dict):
                callback(None, error or ApiError("后端状态接口响应无效"))
                return
            callback(dict(result), None)

        return self._request(
            "GET",
            "/api/v1/sync/status",
            done,
            auth=True,
            url_override=url_override,
            token_override=token_override,
            timeout=15000,
        )

    def candles(
        self,
        instrument: str,
        bar: str,
        begin_ms: int,
        end_ms: int,
        callback: Callable[[list[CandleRow] | None, ApiError | None], None],
        *,
        auto_fetch: bool = True,
    ) -> str | None:
        def done(result: object, error: ApiError | None) -> None:
            if error or not isinstance(result, dict):
                callback(None, error or ApiError("云端 K 线响应无效"))
                return
            raw_rows = result.get("candles")
            if not isinstance(raw_rows, list):
                callback(None, ApiError("云端 K 线数据结构无效"))
                return
            parsed: list[CandleRow] = []
            for item in raw_rows:
                try:
                    parsed.append(candle(item))
                except (TypeError, ValueError):
                    continue
            callback(parsed, None)

        return self._request(
            "GET",
            "/api/v1/candles",
            done,
            params={
                "instrument": instrument,
                "bar": bar,
                "begin_ms": str(int(begin_ms)),
                "end_ms": str(int(end_ms)),
                "auto_fetch": "true" if auto_fetch else "false",
            },
            timeout=45000,
        )

    def funding_rates(
        self,
        instrument: str,
        begin_ms: int,
        end_ms: int,
        callback: Callable[[list[tuple[int, Decimal]] | None, ApiError | None], None],
        *,
        auto_fetch: bool = True,
    ) -> str | None:
        def done(result: object, error: ApiError | None) -> None:
            if error or not isinstance(result, dict):
                callback(None, error or ApiError("云端资金费率响应无效"))
                return
            raw_rates = result.get("rates")
            if not isinstance(raw_rates, list):
                callback(None, ApiError("云端资金费率数据结构无效"))
                return
            parsed: list[tuple[int, Decimal]] = []
            for item in raw_rates:
                if not isinstance(item, Mapping):
                    continue
                try:
                    ts = int(str(item.get("funding_time")))
                    rate = Decimal(str(item.get("rate")))
                except (TypeError, ValueError, InvalidOperation):
                    continue
                if ts > 0 and rate.is_finite():
                    parsed.append((ts, rate))
            callback(parsed, None)

        return self._request(
            "GET",
            "/api/v1/funding-rates",
            done,
            params={
                "instrument": instrument,
                "begin_ms": str(int(begin_ms)),
                "end_ms": str(int(end_ms)),
                "auto_fetch": "true" if auto_fetch else "false",
            },
            timeout=30000,
        )

    def list_strategies(
        self,
        callback: Callable[[list[tuple[str, dict[str, object]]] | None, ApiError | None], None],
    ) -> str | None:
        def done(result: object, error: ApiError | None) -> None:
            if error or not isinstance(result, dict):
                callback(None, error or ApiError("云端策略列表响应无效"))
                return
            raw = result.get("strategies")
            if not isinstance(raw, list):
                callback(None, ApiError("云端策略列表格式无效"))
                return
            items: list[tuple[str, dict[str, object]]] = []
            for entry in raw:
                if isinstance(entry, Mapping):
                    name = entry.get("name")
                    body = entry.get("strategy")
                    if isinstance(name, str) and name and isinstance(body, dict):
                        items.append((name, dict(body)))
            callback(items, None)

        return self._request("GET", "/api/v1/strategies", done)

    def save_strategy(
        self,
        name: str,
        strategy: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        def done(result: object, error: ApiError | None) -> None:
            if error or not isinstance(result, dict):
                callback(None, error or ApiError("保存云端策略失败"))
                return
            callback(dict(result), None)

        return self._request("PUT", "/api/v1/strategies/" + quote(name, safe=""), done, data={"strategy": dict(strategy)})

    def add_watched_symbol(
        self,
        instrument: str,
        callback: Callable[[list[str] | None, ApiError | None], None],
    ) -> str | None:
        def done(result: object, error: ApiError | None) -> None:
            if error or not isinstance(result, dict):
                callback(None, error or ApiError("添加服务器采集币种失败"))
                return
            raw = result.get("symbols")
            callback([str(s) for s in raw] if isinstance(raw, list) else [], None)

        return self._request("POST", "/api/v1/sync/symbols", done, data={"instrument": instrument})

    # ------------------------------------------------------------------
    # 云端 7×24 自动化量化执行引擎 API
    # ------------------------------------------------------------------

    def execution_ws_url(self) -> str:
        if self.base_url.startswith("https://"):
            ws_base = "wss://" + self.base_url[len("https://"):]
        elif self.base_url.startswith("http://"):
            ws_base = "ws://" + self.base_url[len("http://"):]
        else:
            ws_base = self.base_url
        return f"{ws_base}/api/v1/ws/execution?token={quote(self.token, safe='')}"

    def _dict_callback(
        self,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        error_msg: str,
    ) -> Callable[[object, ApiError | None], None]:
        def done(result: object, error: ApiError | None) -> None:
            if error or not isinstance(result, dict):
                callback(None, error or ApiError(error_msg))
                return
            callback(dict(result), None)
        return done

    def execution_status(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/status",
            self._dict_callback(callback, "执行状态响应无效"),
        )

    def get_execution_risk(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/risk",
            self._dict_callback(callback, "风控配置响应无效"),
        )

    def update_execution_risk(
        self,
        env: Literal["demo", "live"],
        policy: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "PUT",
            f"/api/v1/execution/{env}/risk",
            self._dict_callback(callback, "更新风控配置失败"),
            data={"policy": dict(policy)},
        )

    def trigger_kill_switch(
        self,
        env: Literal["demo", "live"],
        active: bool,
        reason: str,
        emergency_close_all: bool,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/execution/{env}/kill-switch",
            self._dict_callback(callback, "急停指令执行失败"),
            data={
                "active": bool(active),
                "reason": reason,
                "emergency_close_all": bool(emergency_close_all),
            },
        )

    def list_execution_instances(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/instances",
            self._dict_callback(callback, "策略实例列表响应无效"),
        )

    def create_execution_instance(
        self,
        env: Literal["demo", "live"],
        body: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/execution/{env}/instances",
            self._dict_callback(callback, "创建云端策略实例失败"),
            data=dict(body),
        )

    def execution_instance_action(
        self,
        env: Literal["demo", "live"],
        instance_id: str,
        action: Literal["start", "pause", "resume", "stop", "reduce_only", "reset", "step"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/execution/{env}/instances/{quote(instance_id, safe='')}/{action}",
            self._dict_callback(callback, "策略实例操作失败"),
            data={},
        )

    def update_execution_instance_budget(
        self,
        env: Literal["demo", "live"],
        instance_id: str,
        sizing_mode: Literal["account_equity", "fixed_budget"],
        budget_usdt: str | None,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "PUT",
            f"/api/v1/execution/{env}/instances/{quote(instance_id, safe='')}/budget",
            self._dict_callback(callback, "更新策略实例本金预算失败"),
            data={"sizing_mode": sizing_mode, "budget_usdt": budget_usdt},
        )

    def delete_execution_instance(
        self,
        env: Literal["demo", "live"],
        instance_id: str,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "DELETE",
            f"/api/v1/execution/{env}/instances/{quote(instance_id, safe='')}",
            self._dict_callback(callback, "删除策略实例失败"),
        )

    def submit_execution_order(
        self,
        env: Literal["demo", "live"],
        body: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/execution/{env}/orders",
            self._dict_callback(callback, "提交云端订单失败"),
            data=dict(body),
        )

    def list_execution_orders(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        limit: int = 50,
    ) -> str | None:
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/orders",
            self._dict_callback(callback, "云端订单列表响应无效"),
            params={"limit": str(int(limit))},
        )

    def reconcile_execution(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/execution/{env}/reconcile",
            self._dict_callback(callback, "云端对账失败"),
            data={},
        )

    def list_execution_audit(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        limit: int = 100,
    ) -> str | None:
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/audit",
            self._dict_callback(callback, "云端审计日志响应无效"),
            params={"limit": str(int(limit))},
        )

    def execution_account(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/account",
            self._dict_callback(callback, "云端账户快照响应无效"),
        )

    def execution_equity_history(
        self,
        env: Literal["demo", "live"],
        days: int,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/equity-history",
            self._dict_callback(callback, "资金历史响应无效"),
            params={"days": str(max(1, min(int(days), 90)))},
            timeout=30000,
        )

    def get_execution_leverage(
        self,
        env: Literal["demo", "live"],
        instrument: str,
        margin_mode: Literal["cross", "isolated"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/leverage",
            self._dict_callback(callback, "云端杠杆信息响应无效"),
            params={"instrument": instrument, "margin_mode": margin_mode},
        )

    def cancel_execution_order(
        self,
        env: Literal["demo", "live"],
        instrument: str,
        order_id: str,
        source: str,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/execution/{env}/cancel-order",
            self._dict_callback(callback, "云端撤单失败"),
            data={"instrument": instrument, "order_id": order_id, "source": source},
        )

    def set_execution_leverage(
        self,
        env: Literal["demo", "live"],
        instrument: str,
        leverage: str,
        margin_mode: Literal["cross", "isolated"],
        source: str,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/execution/{env}/set-leverage",
            self._dict_callback(callback, "云端调整杠杆失败"),
            data={"instrument": instrument, "leverage": leverage, "margin_mode": margin_mode, "source": source},
        )

    def place_execution_algo(
        self,
        env: Literal["demo", "live"],
        payload: Mapping[str, object],
        source: str,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/execution/{env}/algo-order",
            self._dict_callback(callback, "云端提交止盈止损失败"),
            data={"payload": dict(payload), "source": source},
        )

    def cancel_execution_algos(
        self,
        env: Literal["demo", "live"],
        items: list[dict[str, object]],
        source: str,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/execution/{env}/cancel-algos",
            self._dict_callback(callback, "云端撤销止盈止损失败"),
            data={"items": [dict(item) for item in items], "source": source},
        )

    def execution_history(
        self,
        env: Literal["demo", "live"],
        begin_ms: int,
        end_ms: int,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        instrument: str | None = None,
    ) -> str | None:
        params: dict[str, str] = {"begin_ms": str(int(begin_ms)), "end_ms": str(int(end_ms))}
        if instrument:
            params["instrument"] = instrument
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/history",
            self._dict_callback(callback, "云端历史成交响应无效"),
            params=params,
            timeout=45000,
        )

    def run_backtest(
        self,
        payload: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        timeout: int = 120000,
    ) -> str | None:
        return self._request(
            "POST",
            "/api/v1/backtest/run",
            self._dict_callback(callback, "云端单币回测响应无效"),
            data=payload,
            timeout=timeout,
        )

    def run_funding_arb_backtest(
        self,
        payload: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        timeout: int = 120000,
    ) -> str | None:
        return self._request(
            "POST",
            "/api/v1/backtest/funding-arb",
            self._dict_callback(callback, "云端套利回测响应无效"),
            data=payload,
            timeout=timeout,
        )

    def run_portfolio_backtest(
        self,
        payload: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        timeout: int = 180000,
    ) -> str | None:
        return self._request(
            "POST",
            "/api/v1/backtest/portfolio",
            self._dict_callback(callback, "云端组合回测响应无效"),
            data=payload,
            timeout=timeout,
        )

    def execution_review(
        self,
        env: Literal["demo", "live"],
        begin_ms: int,
        end_ms: int,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        instrument: str | None = None,
        sync: bool = False,
    ) -> str | None:
        params: dict[str, str] = {
            "begin_ms": str(int(begin_ms)),
            "end_ms": str(int(end_ms)),
            "sync": "true" if sync else "false",
        }
        if instrument:
            params["instrument"] = instrument
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/review",
            self._dict_callback(callback, "云端交易复盘响应无效"),
            params=params,
            timeout=60000,
        )

    def save_review_note(
        self,
        env: Literal["demo", "live"],
        trade_id: str,
        note: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "PUT",
            f"/api/v1/execution/{env}/review/notes/{quote(trade_id, safe='')}",
            self._dict_callback(callback, "保存云端交易日志失败"),
            data=dict(note),
            timeout=20000,
        )

    def list_indicators(
        self,
        callback: Callable[[list[dict[str, object]] | None, ApiError | None], None],
    ) -> str | None:
        def done(result: object, error: ApiError | None) -> None:
            if error or not isinstance(result, dict):
                callback(None, error or ApiError("云端指标列表响应无效"))
                return
            raw = result.get("items")
            items = [dict(row) for row in raw if isinstance(row, Mapping)] if isinstance(raw, list) else []
            callback(items, None)

        return self._request("GET", "/api/v1/indicators", done, timeout=20000)

    def save_indicator(
        self,
        payload: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            "/api/v1/indicators",
            self._dict_callback(callback, "保存云端自定义指标失败"),
            data=dict(payload),
            timeout=20000,
        )

    def delete_indicator(
        self,
        identity: str,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "DELETE",
            f"/api/v1/indicators/{quote(identity, safe='')}",
            self._dict_callback(callback, "删除云端自定义指标失败"),
            timeout=20000,
        )

    def delete_strategy(
        self,
        name: str,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "DELETE",
            f"/api/v1/strategies/{quote(name, safe='')}",
            self._dict_callback(callback, "删除云端策略失败"),
            timeout=20000,
        )

    def remove_watched_symbol(
        self,
        instrument: str,
        callback: Callable[[list[str] | None, ApiError | None], None],
    ) -> str | None:
        def done(result: object, error: ApiError | None) -> None:
            if error or not isinstance(result, dict):
                callback(None, error or ApiError("移除服务器采集币种失败"))
                return
            raw = result.get("symbols")
            callback([str(s) for s in raw] if isinstance(raw, list) else [], None)

        return self._request("DELETE", f"/api/v1/sync/symbols/{quote(instrument, safe='')}", done)

    def get_server_config(
        self,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "GET",
            "/api/v1/server/config",
            self._dict_callback(callback, "读取云端服务配置失败"),
            timeout=15000,
        )

    def update_server_okx(
        self,
        env: Literal["demo", "live"],
        *,
        api_key: str | None = None,
        secret_key: str | None = None,
        passphrase: str | None = None,
        clear: bool = False,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        payload: dict[str, object] = {"clear": bool(clear)}
        if not clear:
            if api_key is not None and api_key.strip():
                payload["api_key"] = api_key.strip()
            if secret_key is not None and secret_key.strip():
                payload["secret_key"] = secret_key.strip()
            if passphrase is not None and passphrase.strip():
                payload["passphrase"] = passphrase.strip()
        return self._request(
            "PUT",
            f"/api/v1/server/config/okx/{env}",
            self._dict_callback(callback, f"保存云端 OKX {env} 密钥失败"),
            data=payload,
            timeout=20000,
        )

    def test_server_okx(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/server/config/okx/{env}/test",
            self._dict_callback(callback, f"测试云端 OKX {env} 连通性失败"),
            timeout=20000,
        )

    def update_server_telegram(
        self,
        *,
        enabled: bool | None = None,
        bot_token: str | None = None,
        chat_id: str | None = None,
        clear: bool = False,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        payload: dict[str, object] = {"clear": bool(clear)}
        if not clear:
            if enabled is not None:
                payload["enabled"] = bool(enabled)
            if bot_token is not None and bot_token.strip():
                payload["bot_token"] = bot_token.strip()
            if chat_id is not None and chat_id.strip():
                payload["chat_id"] = chat_id.strip()
        return self._request(
            "PUT",
            "/api/v1/server/config/telegram",
            self._dict_callback(callback, "保存云端 Telegram 配置失败"),
            data=payload,
            timeout=20000,
        )

    def test_server_telegram(
        self,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            "/api/v1/server/config/telegram/test",
            self._dict_callback(callback, "发送 Telegram 测试通知失败"),
            timeout=20000,
        )

    def update_server_features(
        self,
        patch: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "PUT",
            "/api/v1/server/config/features",
            self._dict_callback(callback, "保存云端功能开关失败"),
            data=dict(patch),
            timeout=20000,
        )

    def list_signal_channels(
        self,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "GET",
            "/api/v1/signals/channels",
            self._dict_callback(callback, "获取信号跟单频道列表失败"),
            timeout=15000,
        )

    def upsert_signal_channel(
        self,
        payload: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            "/api/v1/signals/channels",
            self._dict_callback(callback, "保存信号跟单频道失败"),
            data=dict(payload),
            timeout=20000,
        )

    def update_signal_channel(
        self,
        channel_id: str,
        patch: Mapping[str, object],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "PUT",
            f"/api/v1/signals/channels/{quote(channel_id, safe='')}",
            self._dict_callback(callback, "更新信号跟单频道失败"),
            data={"patch": dict(patch)},
            timeout=20000,
        )

    def delete_signal_channel(
        self,
        channel_id: str,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "DELETE",
            f"/api/v1/signals/channels/{quote(channel_id, safe='')}",
            self._dict_callback(callback, "删除信号跟单频道失败"),
            timeout=15000,
        )

    def poll_signal_channel(
        self,
        channel_id: str,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        dry_run: bool = False,
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/signals/channels/{quote(channel_id, safe='')}/poll",
            self._dict_callback(callback, "拉取信号频道失败"),
            params={"dry_run": "true" if dry_run else "false"},
            timeout=25000,
        )

    def list_signal_events(
        self,
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        channel_id: str | None = None,
        limit: int = 50,
    ) -> str | None:
        params: dict[str, str] = {"limit": str(int(limit))}
        if channel_id:
            params["channel_id"] = channel_id
        return self._request(
            "GET",
            "/api/v1/signals/events",
            self._dict_callback(callback, "获取信号跟单事件日志失败"),
            params=params,
            timeout=15000,
        )

    def list_signal_positions(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "GET",
            f"/api/v1/signals/positions/{env}",
            self._dict_callback(callback, "获取信号跟单持仓失败"),
            timeout=15000,
        )

    def sync_signal_positions(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        channel_id: str | None = None,
    ) -> str | None:
        payload: dict[str, object] = {}
        if channel_id:
            payload["channel_id"] = channel_id
        return self._request(
            "POST",
            f"/api/v1/signals/positions/{env}/sync",
            self._dict_callback(callback, "同步交易所持仓失败"),
            data=payload,
            timeout=25000,
        )

    def list_live_positions_for_binding(
        self,
        env: Literal["demo", "live"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "GET",
            f"/api/v1/execution/{env}/positions/live",
            self._dict_callback(callback, "获取交易所当前持仓失败"),
            timeout=20000,
        )

    def apply_position_bindings(
        self,
        env: Literal["demo", "live"],
        bindings: list[dict[str, object]],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/execution/{env}/positions/bind",
            self._dict_callback(callback, "保存持仓归属绑定失败"),
            data={"bindings": bindings},
            timeout=25000,
        )

    def close_signal_position(
        self,
        env: Literal["demo", "live"],
        channel_id: str,
        instrument: str,
        side: Literal["long", "short"],
        callback: Callable[[dict[str, object] | None, ApiError | None], None],
        *,
        reason: str = "控制台手动平掉跟单仓位",
    ) -> str | None:
        return self._request(
            "POST",
            f"/api/v1/signals/positions/{env}/close",
            self._dict_callback(callback, "平掉跟单仓位失败"),
            data={
                "channel_id": channel_id,
                "instrument": instrument,
                "side": side,
                "reason": reason,
            },
            timeout=25000,
        )


class PublicMarketApi:
    """只读公开行情客户端：优先走云端中转实现客户端免代理，禁止任何私有请求。"""

    def __init__(
        self,
        transport: JsonTransport,
        cloud_relay: CloudBackendClient | None = None,
        base_url: str = "https://www.okx.com",
    ) -> None:
        self.transport = transport
        self.cloud_relay = cloud_relay
        self.base_url = base_url.rstrip("/")

    def get(
        self,
        path: str,
        callback: Callable[[list[object] | None, ApiError | None], None],
        params: Mapping[str, object] | None = None,
        private: bool = False,
    ) -> str | None:
        if private:
            callback(None, ApiError("客户端已禁用直连私有 OKX 请求，请通过云端执行接口访问"))
            return None
        relay = self.cloud_relay
        if relay is not None and relay.configured:
            if path not in PUBLIC_RELAY_PATHS:
                callback(None, ApiError(f"云端行情中转暂不支持该公开路径：{path}"))
                return None
            url, relay_headers = relay.relay_request_target(path, params)

            def relay_finished(result: object, error: ApiError | None) -> None:
                if not error and isinstance(result, dict) and str(result.get("code")) == "0":
                    rows = result.get("data", [])
                    candle_request = path in ("/api/v5/market/candles", "/api/v5/market/history-candles")
                    if isinstance(rows, list) and all(isinstance(row, list if candle_request else dict) for row in rows):
                        relay.mark_relay_ok(str(result.get("source") or "cloud"))
                        callback(rows, None)
                        return
                relay.mark_relay_fallback()
                if error is not None:
                    callback(None, error)
                    return
                code = str(result.get("code", "unknown")) if isinstance(result, dict) else "invalid"
                callback(None, ApiError(f"云端行情中转返回异常（{code}）", code))

            return self.transport.request("GET", url, relay_headers, b"", relay_finished)
        return self._direct_get(path, callback, params=params)

    def _direct_get(
        self,
        path: str,
        callback: Callable[[list[object] | None, ApiError | None], None],
        *,
        params: Mapping[str, object] | None = None,
    ) -> str | None:
        full_path = path
        if params:
            filtered = {str(k): str(v) for k, v in params.items() if v is not None and v != ""}
            if filtered:
                full_path += "?" + urlencode(filtered)

        def finished(result: object, error: ApiError | None) -> None:
            if error:
                callback(None, error)
                return
            if not isinstance(result, dict) or str(result.get("code")) != "0":
                code = str(result.get("code", "unknown")) if isinstance(result, dict) else "invalid"
                callback(None, ApiError(f"OKX 公开行情请求失败（{code}）", code))
                return
            rows = result.get("data", [])
            candle_request = path in ("/api/v5/market/candles", "/api/v5/market/history-candles")
            if not isinstance(rows, list) or any(not isinstance(row, list if candle_request else dict) for row in rows):
                callback(None, ApiError("OKX 返回的数据结构不符合接口要求"))
                return
            callback(rows, None)

        return self.transport.request("GET", self.base_url + full_path, {}, b"", finished)
