"""异步 OKX 公开行情客户端（零 Qt 依赖，仅访问公开行情与衍生品历史接口）。"""
import asyncio
from decimal import Decimal, InvalidOperation
import math
import time
from typing import TypedDict

import httpx

from coinpilot_ai.market.buffer import CandleRow, candle
from coinpilot_ai.market.intervals import BARS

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


class DerivativeMetricRow(TypedDict):
    stamp: int
    period: str
    oi_usd: float | None
    oi_vol_usd: float | None
    long_short_ratio: float | None
    taker_buy_usd: float | None
    taker_sell_usd: float | None
    basis_pct: float | None
    spot_close: float | None
    swap_close: float | None


class OrderbookSnapshotRow(TypedDict):
    stamp: int
    best_bid: float
    best_ask: float
    mid_price: float
    spread_bps: float
    bid_depth_20: float
    ask_depth_20: float
    bid_depth_05pct: float
    ask_depth_05pct: float
    imbalance_20: float
    imbalance_05pct: float


def _safe_float(value: object) -> float | None:
    if value in (None, ""):
        return None
    try:
        num = float(str(value))
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


class OkxPublicClient:
    """只读公开行情客户端：用于服务端拉取永续合约规格、已收盘 K 线与历史资金费率。"""

    def __init__(self, base_url: str = "https://www.okx.com", *, timeout: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout),
            headers={"Accept": "application/json", "User-Agent": "CoinPilot-AI-Server/1.0"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: dict[str, str] | None = None) -> list[object]:
        response = await self._client.get(path, params=params)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            code = payload.get("code") if isinstance(payload, dict) else "invalid"
            msg = payload.get("msg") if isinstance(payload, dict) else "响应格式无效"
            raise RuntimeError(f"OKX 公开接口返回异常（code={code}）：{msg}")
        data = payload.get("data")
        if not isinstance(data, list):
            raise RuntimeError("OKX 返回的 data 字段不是列表")
        return data

    async def fetch_public_raw(self, path: str, params: dict[str, str] | None = None) -> list[object]:
        if path not in PUBLIC_RELAY_PATHS:
            raise ValueError(f"不允许通过云端公开中转访问路径：{path}")
        return await self._get(path, params)

    async def fetch_swap_instruments(self) -> list[dict[str, object]]:
        rows = await self._get("/api/v5/public/instruments", {"instType": "SWAP"})
        result: list[dict[str, object]] = []
        for item in rows:
            if isinstance(item, dict) and item.get("ctType") == "linear" and item.get("settleCcy") == "USDT":
                inst = item.get("instId")
                if isinstance(inst, str) and inst:
                    result.append(dict(item))
        return result

    async def fetch_candles_range(
        self,
        inst_id: str,
        bar: str,
        begin_ms: int,
        end_ms: int | None = None,
        *,
        max_pages: int = 80,
    ) -> list[CandleRow]:
        if bar not in BARS:
            raise ValueError(f"无效周期：{bar}")
        target_end = int(end_ms) if end_ms is not None else int(time.time() * 1000)
        target_begin = int(begin_ms)
        if target_begin > target_end:
            return []

        by_ts: dict[int, CandleRow] = {}
        now_ms = int(time.time() * 1000)
        cursor: int | None = None

        # 目标尾部靠近当前时间时先拉 /market/candles 拿到最新已收盘 K 线。
        if target_end >= now_ms - BARS[bar] * 1000 * 100:
            latest = await self._get("/api/v5/market/candles", {"instId": inst_id, "bar": bar, "limit": "100"})
            stamps: list[int] = []
            for raw in latest:
                try:
                    row = candle(raw)
                except (TypeError, ValueError):
                    continue
                stamps.append(row[0])
                if row[8] == 1 and target_begin <= row[0] <= target_end:
                    by_ts[row[0]] = row
            if stamps:
                cursor = min(stamps)
        else:
            cursor = target_end + BARS[bar] * 1000

        for _ in range(max_pages):
            if cursor is None or cursor <= target_begin:
                break
            page = await self._get(
                "/api/v5/market/history-candles",
                {"instId": inst_id, "bar": bar, "after": str(cursor), "limit": "100"},
            )
            if not page:
                break
            page_stamps: list[int] = []
            for raw in page:
                try:
                    row = candle(raw)
                except (TypeError, ValueError):
                    continue
                page_stamps.append(row[0])
                if row[8] == 1 and target_begin <= row[0] <= target_end:
                    by_ts[row[0]] = row
            if not page_stamps:
                break
            oldest = min(page_stamps)
            if oldest >= cursor:
                break
            cursor = oldest
            await asyncio.sleep(0.07)

        return [by_ts[ts] for ts in sorted(by_ts)]

    async def fetch_funding_history(
        self,
        inst_id: str,
        begin_ms: int | None = None,
        end_ms: int | None = None,
        *,
        max_pages: int = 20,
    ) -> list[tuple[int, Decimal]]:
        by_ts: dict[int, Decimal] = {}
        cursor: int | None = int(end_ms) + 1 if end_ms is not None else None
        for _ in range(max_pages):
            params: dict[str, str] = {"instId": inst_id, "limit": "100"}
            if cursor is not None:
                params["after"] = str(cursor)
            page = await self._get("/api/v5/public/funding-rate-history", params)
            if not page:
                break
            page_stamps: list[int] = []
            for item in page:
                if not isinstance(item, dict):
                    continue
                raw_ts = item.get("fundingTime")
                raw_rate = item.get("realizedRate")
                if raw_rate in (None, ""):
                    raw_rate = item.get("fundingRate")
                if raw_ts in (None, "") or raw_rate in (None, ""):
                    continue
                try:
                    ts = int(str(raw_ts).strip())
                    rate = Decimal(str(raw_rate).strip())
                except (TypeError, ValueError, InvalidOperation):
                    continue
                if ts <= 0 or not rate.is_finite():
                    continue
                page_stamps.append(ts)
                if (begin_ms is None or ts >= begin_ms) and (end_ms is None or ts <= end_ms):
                    by_ts[ts] = rate
            if not page_stamps:
                break
            oldest = min(page_stamps)
            if cursor is not None and oldest >= cursor:
                break
            if begin_ms is not None and oldest <= begin_ms:
                break
            cursor = oldest
            await asyncio.sleep(0.06)

        return sorted(by_ts.items(), key=lambda pair: pair[0])

    async def fetch_derivative_stats(self, inst_id: str, period: str = "5m") -> list[DerivativeMetricRow]:
        """拉取 OKX 公开的 OI、多空持仓人数比与主动买卖量并按时间戳合并。"""
        ccy = inst_id.split("-")[0]
        merged: dict[int, DerivativeMetricRow] = {}

        def slot(ts: int) -> DerivativeMetricRow:
            row = merged.get(ts)
            if row is None:
                created: DerivativeMetricRow = {
                    "stamp": ts,
                    "period": period,
                    "oi_usd": None,
                    "oi_vol_usd": None,
                    "long_short_ratio": None,
                    "taker_buy_usd": None,
                    "taker_sell_usd": None,
                    "basis_pct": None,
                    "spot_close": None,
                    "swap_close": None,
                }
                merged[ts] = created
                return created
            return row

        # 1. 合约持仓量与成交量（USD）
        try:
            oi_rows = await self._get(
                "/api/v5/rubik/stat/contracts/open-interest-volume",
                {"ccy": ccy, "period": period},
            )
            for item in oi_rows:
                if isinstance(item, list) and len(item) >= 3:
                    try:
                        ts = int(str(item[0]))
                    except ValueError:
                        continue
                    if ts > 0:
                        entry = slot(ts)
                        entry["oi_usd"] = _safe_float(item[1])
                        entry["oi_vol_usd"] = _safe_float(item[2])
        except Exception:
            pass
        await asyncio.sleep(0.06)

        # 2. 多空持仓人数比
        try:
            ls_rows = await self._get(
                "/api/v5/rubik/stat/contracts/long-short-account-ratio",
                {"ccy": ccy, "period": period},
            )
            for item in ls_rows:
                if isinstance(item, list) and len(item) >= 2:
                    try:
                        ts = int(str(item[0]))
                    except ValueError:
                        continue
                    if ts > 0:
                        slot(ts)["long_short_ratio"] = _safe_float(item[1])
        except Exception:
            pass
        await asyncio.sleep(0.06)

        # 3. 合约主动卖出/买入成交量（OKX 返回顺序为 [ts, sellVol, buyVol]）
        try:
            taker_rows = await self._get(
                "/api/v5/rubik/stat/taker-volume",
                {"ccy": ccy, "instType": "CONTRACTS", "period": period},
            )
            for item in taker_rows:
                if isinstance(item, list) and len(item) >= 3:
                    try:
                        ts = int(str(item[0]))
                    except ValueError:
                        continue
                    if ts > 0:
                        entry = slot(ts)
                        entry["taker_sell_usd"] = _safe_float(item[1])
                        entry["taker_buy_usd"] = _safe_float(item[2])
        except Exception:
            pass

        return [merged[ts] for ts in sorted(merged)]

    async def fetch_spot_swap_prices(self) -> tuple[dict[str, float], dict[str, float]]:
        """两次请求获取全市场现货与永续最新成交价，用于低开销计算实时期现基差。"""
        spot_rows = await self._get("/api/v5/market/tickers", {"instType": "SPOT"})
        await asyncio.sleep(0.05)
        swap_rows = await self._get("/api/v5/market/tickers", {"instType": "SWAP"})
        spot_map: dict[str, float] = {}
        swap_map: dict[str, float] = {}
        for row in spot_rows:
            if isinstance(row, dict):
                inst = row.get("instId")
                px = _safe_float(row.get("last"))
                if isinstance(inst, str) and px is not None and px > 0:
                    spot_map[inst] = px
        for row in swap_rows:
            if isinstance(row, dict):
                inst = row.get("instId")
                px = _safe_float(row.get("last"))
                if isinstance(inst, str) and px is not None and px > 0:
                    swap_map[inst] = px
        return spot_map, swap_map

    async def fetch_orderbook_snapshot(
        self,
        inst_id: str,
        ct_val: Decimal,
        ct_mult: Decimal,
        *,
        depth: int = 100,
    ) -> OrderbookSnapshotRow | None:
        """拉取合约前 N 档盘口并计算浓缩流动性指标（价差 bps、深度 USDT、买卖失衡度）。"""
        rows = await self._get("/api/v5/market/books", {"instId": inst_id, "sz": str(depth)})
        if not rows or not isinstance(rows[0], dict):
            return None
        book = rows[0]
        raw_bids = book.get("bids")
        raw_asks = book.get("asks")
        if not isinstance(raw_bids, list) or not isinstance(raw_asks, list) or not raw_bids or not raw_asks:
            return None
        try:
            ts = int(str(book.get("ts") or int(time.time() * 1000)))
        except ValueError:
            ts = int(time.time() * 1000)

        unit = float(ct_val * ct_mult)
        bids: list[tuple[float, float]] = []
        asks: list[tuple[float, float]] = []
        for side_raw, target in ((raw_bids, bids), (raw_asks, asks)):
            for lvl in side_raw:
                if isinstance(lvl, list) and len(lvl) >= 2:
                    px = _safe_float(lvl[0])
                    sz = _safe_float(lvl[1])
                    if px is not None and sz is not None and px > 0 and sz > 0:
                        target.append((px, sz * unit * px))
        if not bids or not asks:
            return None

        best_bid = bids[0][0]
        best_ask = asks[0][0]
        mid = (best_bid + best_ask) / 2.0
        if mid <= 0:
            return None
        spread_bps = (best_ask - best_bid) / mid * 10000.0

        bid_20 = sum(notional for _, notional in bids[:20])
        ask_20 = sum(notional for _, notional in asks[:20])
        low_cut = mid * 0.995
        high_cut = mid * 1.005
        bid_05 = sum(notional for px, notional in bids if px >= low_cut)
        ask_05 = sum(notional for px, notional in asks if px <= high_cut)

        imb_20 = (bid_20 - ask_20) / (bid_20 + ask_20) if (bid_20 + ask_20) > 0 else 0.0
        imb_05 = (bid_05 - ask_05) / (bid_05 + ask_05) if (bid_05 + ask_05) > 0 else 0.0
        return {
            "stamp": ts,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "mid_price": mid,
            "spread_bps": spread_bps,
            "bid_depth_20": bid_20,
            "ask_depth_20": ask_20,
            "bid_depth_05pct": bid_05,
            "ask_depth_05pct": ask_05,
            "imbalance_20": imb_20,
            "imbalance_05pct": imb_05,
        }
