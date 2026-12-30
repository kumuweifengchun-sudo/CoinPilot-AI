"""异步 OKX V5 私有交易客户端（支持模拟盘与实盘严格隔离，零 Qt 依赖）。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import base64
from datetime import datetime, timezone
import hashlib
import hmac
import json
from typing import Literal, Protocol
from urllib.parse import urlencode

import httpx

from .config import OkxCredentials

UNCERTAIN_CODES: frozenset[str] = frozenset({"50004", "50011", "50013", "empty"})


def sign(secret: str, timestamp: str, method: str, path: str, body: bytes = b"") -> str:
    data = timestamp.encode() + method.encode() + path.encode() + body
    return base64.b64encode(hmac.new(secret.encode(), data, hashlib.sha256).digest()).decode()


class OkxApiError(RuntimeError):
    """OKX V5 接口错误，明确区分确定性拒单与结果待对账的不确定异常。"""

    def __init__(self, message: str, *, code: str = "unknown", uncertain: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.uncertain = uncertain


class OkxPrivateProtocol(Protocol):
    @property
    def environment(self) -> Literal["demo", "live"]: ...

    @property
    def configured(self) -> bool: ...

    async def close(self) -> None: ...

    async def get_account_config(self) -> dict[str, object]: ...

    async def get_balance(self) -> dict[str, object]: ...

    async def get_positions(self, inst_id: str | None = None) -> list[dict[str, object]]: ...

    async def get_pending_orders(self, inst_id: str | None = None) -> list[dict[str, object]]: ...

    async def get_pending_algos(
        self,
        inst_id: str | None = None,
        ord_type: str = "conditional",
    ) -> list[dict[str, object]]: ...

    async def get_order(
        self,
        inst_id: str,
        *,
        cl_ord_id: str | None = None,
        ord_id: str | None = None,
    ) -> dict[str, object] | None: ...

    async def get_ticker(self, inst_id: str) -> dict[str, object]: ...

    async def place_order(self, payload: Mapping[str, object]) -> dict[str, object]: ...

    async def cancel_order(
        self,
        inst_id: str,
        *,
        ord_id: str | None = None,
        cl_ord_id: str | None = None,
    ) -> dict[str, object]: ...

    async def place_algo_order(self, payload: Mapping[str, object]) -> dict[str, object]: ...

    async def amend_algo_order(self, payload: Mapping[str, object]) -> dict[str, object]: ...

    async def cancel_algo_orders(self, items: Sequence[Mapping[str, object]]) -> list[dict[str, object]]: ...

    async def set_leverage(
        self,
        inst_id: str,
        lever: str,
        mgn_mode: str,
        *,
        pos_side: str | None = None,
    ) -> dict[str, object]: ...

    async def get_leverage_info(self, inst_id: str, mgn_mode: str) -> list[dict[str, object]]: ...

    async def get_fills_history(
        self,
        begin_ms: int,
        end_ms: int,
        inst_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]: ...

    async def get_orders_history(
        self,
        begin_ms: int,
        end_ms: int,
        inst_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]: ...

    async def get_bills_history(
        self,
        begin_ms: int,
        end_ms: int,
        limit: int = 100,
    ) -> list[dict[str, object]]: ...

    async def get_account_bills(
        self,
        begin_ms: int,
        end_ms: int,
        *,
        ccy: str = "USDT",
        archive: bool = False,
        limit: int = 100,
        after: str | None = None,
    ) -> list[dict[str, object]]: ...


class OkxPrivateClient:
    """基于 httpx 的 OKX V5 异步签名客户端，凭据仅留存于服务端内存。"""

    def __init__(
        self,
        environment: Literal["demo", "live"],
        credentials: OkxCredentials,
        *,
        base_url: str = "https://www.okx.com",
        timeout: float = 15.0,
    ) -> None:
        self._environment: Literal["demo", "live"] = environment
        self._credentials = credentials
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )

    @property
    def environment(self) -> Literal["demo", "live"]:
        return self._environment

    @property
    def configured(self) -> bool:
        return self._credentials.configured

    async def close(self) -> None:
        await self._client.aclose()

    def _signed_headers(self, method: str, request_path: str, body: bytes) -> dict[str, str]:
        if not self._credentials.configured:
            raise OkxApiError(f"服务端尚未配置 {self._environment} 环境的 OKX API 凭据", code="NO_CREDENTIALS")
        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        headers = {
            "OK-ACCESS-KEY": self._credentials.api_key,
            "OK-ACCESS-TIMESTAMP": stamp,
            "OK-ACCESS-PASSPHRASE": self._credentials.passphrase,
            "OK-ACCESS-SIGN": sign(self._credentials.secret_key, stamp, method, request_path, body),
        }
        if self._environment == "demo":
            headers["x-simulated-trading"] = "1"
        return headers

    async def _request(
        self,
        method: Literal["GET", "POST"],
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        data: object | None = None,
        private: bool = True,
    ) -> list[dict[str, object]]:
        request_path = path
        if params:
            filtered = {k: v for k, v in params.items() if v}
            if filtered:
                request_path = f"{path}?{urlencode(filtered)}"
        body = (
            json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            if data is not None
            else b""
        )
        headers = self._signed_headers(method, request_path, body) if private else {}
        is_write = method != "GET"

        try:
            response = await self._client.request(method, request_path, headers=headers, content=body if is_write else None)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise OkxApiError(f"OKX 网络异常：{exc}", code="NETWORK", uncertain=is_write) from exc

        try:
            payload = response.json()
        except ValueError as exc:
            raise OkxApiError(
                f"OKX 响应解析失败（HTTP {response.status_code}）",
                code=str(response.status_code),
                uncertain=is_write,
            ) from exc

        if not isinstance(payload, dict):
            raise OkxApiError("OKX 响应根结构无效", code="INVALID_PAYLOAD", uncertain=is_write)

        top_code = str(payload.get("code", "unknown"))
        rows_raw = payload.get("data")
        rows: list[dict[str, object]] = (
            [dict(item) for item in rows_raw if isinstance(item, Mapping)]
            if isinstance(rows_raw, list)
            else []
        )

        if top_code != "0":
            detail_code = str(rows[0].get("sCode") or top_code) if rows else top_code
            detail_msg = str(rows[0].get("sMsg") or payload.get("msg") or "") if rows else str(payload.get("msg") or "")
            raise OkxApiError(
                f"OKX 请求失败（{detail_code}）：{detail_msg}".rstrip("："),
                code=detail_code,
                uncertain=is_write and detail_code in UNCERTAIN_CODES,
            )

        if is_write and rows:
            first = rows[0]
            s_code = str(first.get("sCode", "0"))
            if s_code != "0":
                s_msg = str(first.get("sMsg") or "")
                raise OkxApiError(
                    f"OKX 订单被拒（{s_code}）：{s_msg}".rstrip("："),
                    code=s_code,
                    uncertain=s_code in UNCERTAIN_CODES,
                )
        return rows

    async def get_account_config(self) -> dict[str, object]:
        rows = await self._request("GET", "/api/v5/account/config")
        if not rows:
            raise OkxApiError("OKX 未返回账户配置", code="EMPTY_CONFIG")
        return rows[0]

    async def get_balance(self) -> dict[str, object]:
        rows = await self._request("GET", "/api/v5/account/balance")
        return rows[0] if rows else {}

    async def get_positions(self, inst_id: str | None = None) -> list[dict[str, object]]:
        params = {"instType": "SWAP"}
        if inst_id:
            params["instId"] = inst_id
        return await self._request("GET", "/api/v5/account/positions", params=params)

    async def get_pending_orders(self, inst_id: str | None = None) -> list[dict[str, object]]:
        params = {"instType": "SWAP"}
        if inst_id:
            params["instId"] = inst_id
        return await self._request("GET", "/api/v5/trade/orders-pending", params=params)

    async def get_pending_algos(
        self,
        inst_id: str | None = None,
        ord_type: str = "conditional",
    ) -> list[dict[str, object]]:
        params = {"instType": "SWAP", "ordType": ord_type}
        if inst_id:
            params["instId"] = inst_id
        return await self._request("GET", "/api/v5/trade/orders-algo-pending", params=params)

    async def get_order(
        self,
        inst_id: str,
        *,
        cl_ord_id: str | None = None,
        ord_id: str | None = None,
    ) -> dict[str, object] | None:
        params: dict[str, str] = {"instId": inst_id}
        if cl_ord_id:
            params["clOrdId"] = cl_ord_id
        if ord_id:
            params["ordId"] = ord_id
        try:
            rows = await self._request("GET", "/api/v5/trade/order", params=params)
        except OkxApiError as exc:
            if exc.code == "51603":  # OKX 订单不存在
                return None
            raise
        return rows[0] if rows else None

    async def get_ticker(self, inst_id: str) -> dict[str, object]:
        rows = await self._request("GET", "/api/v5/market/ticker", params={"instId": inst_id}, private=False)
        if not rows:
            raise OkxApiError(f"未获取到 {inst_id} 最新行情", code="EMPTY_TICKER")
        return rows[0]

    async def place_order(self, payload: Mapping[str, object]) -> dict[str, object]:
        rows = await self._request("POST", "/api/v5/trade/order", data=dict(payload))
        if not rows:
            raise OkxApiError("OKX 下单返回空结果", code="empty", uncertain=True)
        return rows[0]

    async def cancel_order(
        self,
        inst_id: str,
        *,
        ord_id: str | None = None,
        cl_ord_id: str | None = None,
    ) -> dict[str, object]:
        body: dict[str, object] = {"instId": inst_id}
        if ord_id:
            body["ordId"] = ord_id
        if cl_ord_id:
            body["clOrdId"] = cl_ord_id
        rows = await self._request("POST", "/api/v5/trade/cancel-order", data=body)
        return rows[0] if rows else {}

    async def place_algo_order(self, payload: Mapping[str, object]) -> dict[str, object]:
        rows = await self._request("POST", "/api/v5/trade/order-algo", data=dict(payload))
        if not rows:
            raise OkxApiError("OKX 止盈止损挂单返回空结果", code="empty", uncertain=True)
        return rows[0]

    async def amend_algo_order(self, payload: Mapping[str, object]) -> dict[str, object]:
        rows = await self._request("POST", "/api/v5/trade/amend-algos", data=dict(payload))
        return rows[0] if rows else {}

    async def cancel_algo_orders(self, items: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
        if not items:
            return []
        return await self._request("POST", "/api/v5/trade/cancel-algos", data=[dict(item) for item in items])

    async def set_leverage(
        self,
        inst_id: str,
        lever: str,
        mgn_mode: str,
        *,
        pos_side: str | None = None,
    ) -> dict[str, object]:
        body: dict[str, object] = {"instId": inst_id, "lever": lever, "mgnMode": mgn_mode}
        if pos_side:
            body["posSide"] = pos_side
        rows = await self._request("POST", "/api/v5/account/set-leverage", data=body)
        return rows[0] if rows else {}

    async def get_leverage_info(self, inst_id: str, mgn_mode: str) -> list[dict[str, object]]:
        return await self._request(
            "GET",
            "/api/v5/account/leverage-info",
            params={"instId": inst_id, "mgnMode": mgn_mode},
        )

    async def get_fills_history(
        self,
        begin_ms: int,
        end_ms: int,
        inst_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        params: dict[str, str] = {
            "instType": "SWAP",
            "begin": str(int(begin_ms)),
            "end": str(int(end_ms)),
            "limit": str(max(1, min(int(limit), 100))),
        }
        if inst_id:
            params["instId"] = inst_id
        return await self._request("GET", "/api/v5/trade/fills-history", params=params)

    async def get_orders_history(
        self,
        begin_ms: int,
        end_ms: int,
        inst_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        params: dict[str, str] = {
            "instType": "SWAP",
            "begin": str(int(begin_ms)),
            "end": str(int(end_ms)),
            "limit": str(max(1, min(int(limit), 100))),
        }
        if inst_id:
            params["instId"] = inst_id
        return await self._request("GET", "/api/v5/trade/orders-history", params=params)

    async def get_bills_history(
        self,
        begin_ms: int,
        end_ms: int,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        params: dict[str, str] = {
            "instType": "SWAP",
            "begin": str(int(begin_ms)),
            "end": str(int(end_ms)),
            "limit": str(max(1, min(int(limit), 100))),
        }
        return await self._request("GET", "/api/v5/account/bills", params=params)

    async def get_account_bills(
        self,
        begin_ms: int,
        end_ms: int,
        *,
        ccy: str = "USDT",
        archive: bool = False,
        limit: int = 100,
        after: str | None = None,
    ) -> list[dict[str, object]]:
        """拉取全账户 USDT 账单（含划转、开平仓盈亏、手续费、资金费率及变动后余额）。"""
        params: dict[str, str] = {
            "ccy": ccy.strip().upper() or "USDT",
            "begin": str(int(begin_ms)),
            "end": str(int(end_ms)),
            "limit": str(max(1, min(int(limit), 100))),
        }
        if after:
            params["after"] = str(after)
        path = "/api/v5/account/bills-archive" if archive else "/api/v5/account/bills"
        return await self._request("GET", path, params=params)
