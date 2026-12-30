"""7x24 双节拍后台异步采集器（TimescaleDB）。

- 主同步循环（默认 5 分钟）：合约规格、永续 K 线（5m/15m/1H/4H/1D，4H/1D 回补 3 年）、
  现货 K 线、资金费率、以及 OI/多空人数比/主动买卖量/历史基差；
- 高频快照循环（默认 60 秒）：全篮子实时期现基差与浓缩盘口流动性快照（价差、深度、失衡度）。
"""
import asyncio
from dataclasses import replace
from decimal import Decimal
import logging
import time
from typing import TypedDict

from coinpilot_ai.market.intervals import BARS, shift
from coinpilot_ai.trading.models import number
from .config import ServerConfig
from .db import StorageProtocol
from .okx_public import DerivativeMetricRow, OkxPublicClient

logger = logging.getLogger(__name__)


def _spot_inst(swap_inst: str) -> str:
    return swap_inst[:-5] if swap_inst.endswith("-SWAP") else swap_inst


class SyncStatus(TypedDict):
    enabled: bool
    running: bool
    syncing: bool
    watched_symbols: list[str]
    sync_bars: list[str]
    spot_bars: list[str]
    derivatives_enabled: bool
    spot_enabled: bool
    orderbook_enabled: bool
    last_started_at: float | None
    last_finished_at: float | None
    last_instruments_at: float | None
    last_orderbook_at: float | None
    cycles_completed: int
    orderbook_cycles: int
    last_errors: dict[str, str]


class MarketSyncer:
    """定时拉取 OKX 公开多维量化数据，支持动态增删币种和按需补齐。"""

    def __init__(self, store: StorageProtocol, okx: OkxPublicClient, config: ServerConfig) -> None:
        self.store = store
        self.okx = okx
        self.config = config
        self._task: asyncio.Task[None] | None = None
        self._ob_task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._syncing = False
        self._last_started: float | None = None
        self._last_finished: float | None = None
        self._last_instruments: float | None = None
        self._last_orderbook: float | None = None
        self._cycles = 0
        self._ob_cycles = 0
        self._last_errors: dict[str, str] = {}

    def start(self) -> None:
        self.store.ensure_default_symbols(self.config.default_symbols)
        if not self.config.sync_enabled:
            return
        self._stop.clear()
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="coinpilot-market-syncer")
        if self.config.orderbook_enabled and self._ob_task is None:
            self._ob_task = asyncio.create_task(self._orderbook_loop(), name="coinpilot-orderbook-syncer")

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for attr in ("_task", "_ob_task"):
            task = getattr(self, attr)
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                setattr(self, attr, None)

    def trigger_now(self) -> None:
        self._wake.set()

    async def reconfigure_runtime(
        self,
        *,
        sync_enabled: bool,
        derivatives_enabled: bool,
        spot_enabled: bool,
        orderbook_enabled: bool,
        sync_interval_seconds: int,
        orderbook_interval_seconds: int,
    ) -> None:
        self.config = replace(
            self.config,
            sync_enabled=bool(sync_enabled),
            derivatives_enabled=bool(derivatives_enabled),
            spot_enabled=bool(spot_enabled),
            orderbook_enabled=bool(orderbook_enabled),
            sync_interval_seconds=int(sync_interval_seconds),
            orderbook_interval_seconds=int(orderbook_interval_seconds),
        )
        if not self.config.sync_enabled:
            await self.stop()
            return
        self._stop.clear()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="coinpilot-market-syncer")
        else:
            self._wake.set()
        if self.config.orderbook_enabled:
            if self._ob_task is None or self._ob_task.done():
                self._ob_task = asyncio.create_task(self._orderbook_loop(), name="coinpilot-orderbook-syncer")
        elif self._ob_task is not None:
            self._ob_task.cancel()
            try:
                await self._ob_task
            except asyncio.CancelledError:
                pass
            self._ob_task = None

    def status(self) -> SyncStatus:
        return {
            "enabled": self.config.sync_enabled,
            "running": self._task is not None and not self._task.done(),
            "syncing": self._syncing,
            "watched_symbols": self.store.list_watched_symbols(),
            "sync_bars": list(self.config.sync_bars),
            "spot_bars": list(self.config.spot_bars),
            "derivatives_enabled": self.config.derivatives_enabled,
            "spot_enabled": self.config.spot_enabled,
            "orderbook_enabled": self.config.orderbook_enabled,
            "last_started_at": self._last_started,
            "last_finished_at": self._last_finished,
            "last_instruments_at": self._last_instruments,
            "last_orderbook_at": self._last_orderbook,
            "cycles_completed": self._cycles,
            "orderbook_cycles": self._ob_cycles,
            "last_errors": dict(self._last_errors),
        }

    async def sync_instruments(self) -> int:
        specs = await self.okx.fetch_swap_instruments()
        written = await asyncio.to_thread(self.store.upsert_instruments, specs)
        self._last_instruments = time.time()
        return written

    async def ensure_candles(self, instrument: str, bar: str, begin_ms: int, end_ms: int) -> int:
        existing = await asyncio.to_thread(self.store.get_candles, instrument, bar, begin_ms, end_ms)
        step = BARS[bar] * 1000
        need_fetch = (
            len(existing) < 2
            or existing[0][0] > begin_ms + step * 2
            or existing[-1][0] + step * 2 < min(end_ms, int(time.time() * 1000))
        )
        if not need_fetch:
            return 0
        rows = await self.okx.fetch_candles_range(instrument, bar, begin_ms, end_ms, max_pages=120)
        if not rows:
            return 0
        return await asyncio.to_thread(self.store.upsert_candles, instrument, bar, rows, "okx")

    async def ensure_funding(self, instrument: str, begin_ms: int, end_ms: int) -> int:
        existing = await asyncio.to_thread(self.store.get_funding_rates, instrument, begin_ms, end_ms)
        now_ms = int(time.time() * 1000)
        recent_cutoff = min(end_ms, now_ms - 8 * 3600000)
        if existing and existing[-1][0] >= recent_cutoff:
            return 0
        rows = await self.okx.fetch_funding_history(instrument, begin_ms=begin_ms, end_ms=end_ms)
        if not rows:
            return 0
        return await asyncio.to_thread(self.store.upsert_funding_rates, instrument, rows, "okx")

    async def _sync_symbol_basis_from_candles(self, swap_inst: str, spot_inst: str, bar: str, now_ms: int) -> None:
        """从已落库的同周期现货与永续 K 线对齐计算历史期现基差并合并进 derivative_metrics。"""
        lookback_ms = 30 * 86400 * 1000 if bar == "1H" else 3 * 86400 * 1000
        begin_ms = now_ms - lookback_ms
        swaps = await asyncio.to_thread(self.store.get_candles, swap_inst, bar, begin_ms, now_ms)
        spots = await asyncio.to_thread(self.store.get_spot_candles, spot_inst, bar, begin_ms, now_ms)
        if not swaps or not spots:
            return
        spot_by_ts = {row[0]: row[4] for row in spots if row[4] > 0}
        basis_rows: list[DerivativeMetricRow] = []
        for row in swaps:
            spot_px = spot_by_ts.get(row[0])
            if spot_px is not None and spot_px > 0:
                swap_px = row[4]
                basis_rows.append({
                    "stamp": row[0],
                    "period": bar,
                    "oi_usd": None,
                    "oi_vol_usd": None,
                    "long_short_ratio": None,
                    "taker_buy_usd": None,
                    "taker_sell_usd": None,
                    "basis_pct": (swap_px - spot_px) / spot_px * 100.0,
                    "spot_close": spot_px,
                    "swap_close": swap_px,
                })
        if basis_rows:
            await asyncio.to_thread(self.store.upsert_derivative_metrics, swap_inst, basis_rows)

    async def sync_once(self) -> None:
        if self._syncing:
            return
        self._syncing = True
        self._last_started = time.time()
        errors: dict[str, str] = {}
        try:
            now = time.time()
            if self._last_instruments is None or now - self._last_instruments >= 6 * 3600:
                try:
                    count = await self.sync_instruments()
                    logger.info("已同步 OKX USDT 永续合约规格：%d 个", count)
                except Exception as exc:
                    errors["instruments"] = str(exc)
                    logger.warning("同步合约规格失败：%s", exc)

            symbols = await asyncio.to_thread(self.store.list_watched_symbols)
            now_ms = int(time.time() * 1000)
            # 检查已有覆盖最早时间，以便扩大回补年限（如 1 年 -> 3 年）后自动补齐早期缺口。
            cov_begin = {
                (item["instrument"], item["bar"]): item["begin"]
                for item in await asyncio.to_thread(self.store.candle_coverage)
            }
            spot_cov_begin = {
                (item["instrument"], item["bar"]): item["begin"]
                for item in await asyncio.to_thread(self.store.spot_candle_coverage)
            }

            for sym in symbols:
                if self._stop.is_set():
                    break
                # 1. 永续 K 线（支持首次全量与年限扩展自动补齐）
                for bar in self.config.sync_bars:
                    if self._stop.is_set():
                        break
                    try:
                        days = self.config.backfill_days_for(bar)
                        target_begin = now_ms - days * 86400 * 1000
                        latest = await asyncio.to_thread(self.store.latest_candle_stamp, sym, bar)
                        oldest = cov_begin.get((sym, bar))
                        if latest is None:
                            rows = await self.okx.fetch_candles_range(sym, bar, target_begin, now_ms, max_pages=100)
                            if rows:
                                await asyncio.to_thread(self.store.upsert_candles, sym, bar, rows, "okx")
                        else:
                            inc_rows = await self.okx.fetch_candles_range(sym, bar, shift(latest, bar, -2), now_ms, max_pages=20)
                            if inc_rows:
                                await asyncio.to_thread(self.store.upsert_candles, sym, bar, inc_rows, "okx")
                            # 若历史最早时间晚于目标回补年限超过 30 天，自动向更早回补（仅对 4H/1D 等长周期）
                            if BARS[bar] >= 14400 and oldest is not None and oldest > target_begin + 30 * 86400 * 1000:
                                back_rows = await self.okx.fetch_candles_range(sym, bar, target_begin, oldest, max_pages=100)
                                if back_rows:
                                    await asyncio.to_thread(self.store.upsert_candles, sym, bar, back_rows, "okx")
                    except Exception as exc:
                        errors[f"{sym}:{bar}"] = str(exc)
                        logger.warning("同步 %s %s 永续 K 线失败：%s", sym, bar, exc)

                # 2. 对应现货 K 线（用于期现基差与套利回测 v2）
                if self.config.spot_enabled:
                    spot_sym = _spot_inst(sym)
                    for bar in self.config.spot_bars:
                        if self._stop.is_set():
                            break
                        try:
                            days = self.config.backfill_days_for(bar)
                            target_begin = now_ms - days * 86400 * 1000
                            latest_spot = await asyncio.to_thread(self.store.latest_spot_candle_stamp, spot_sym, bar)
                            oldest_spot = spot_cov_begin.get((spot_sym, bar))
                            if latest_spot is None:
                                s_rows = await self.okx.fetch_candles_range(spot_sym, bar, target_begin, now_ms, max_pages=100)
                                if s_rows:
                                    await asyncio.to_thread(self.store.upsert_spot_candles, spot_sym, bar, s_rows, "okx")
                            else:
                                inc_s = await self.okx.fetch_candles_range(spot_sym, bar, shift(latest_spot, bar, -2), now_ms, max_pages=20)
                                if inc_s:
                                    await asyncio.to_thread(self.store.upsert_spot_candles, spot_sym, bar, inc_s, "okx")
                                if BARS[bar] >= 14400 and oldest_spot is not None and oldest_spot > target_begin + 30 * 86400 * 1000:
                                    back_s = await self.okx.fetch_candles_range(spot_sym, bar, target_begin, oldest_spot, max_pages=100)
                                    if back_s:
                                        await asyncio.to_thread(self.store.upsert_spot_candles, spot_sym, bar, back_s, "okx")
                        except Exception as exc:
                            errors[f"{spot_sym}:{bar}"] = str(exc)
                            logger.warning("同步 %s %s 现货 K 线失败：%s", spot_sym, bar, exc)

                # 3. 历史资金费率
                try:
                    latest_funding = await asyncio.to_thread(self.store.latest_funding_stamp, sym)
                    funding_begin = (latest_funding - 8 * 3600000) if latest_funding is not None else None
                    funding_rows = await self.okx.fetch_funding_history(sym, begin_ms=funding_begin, end_ms=now_ms)
                    if funding_rows:
                        await asyncio.to_thread(self.store.upsert_funding_rates, sym, funding_rows, "okx")
                except Exception as exc:
                    errors[f"{sym}:funding"] = str(exc)
                    logger.warning("同步 %s 资金费率失败：%s", sym, exc)

                # 4. 杠杆与情绪统计（5m & 1H：OI、多空持仓人数比、主动买卖量）+ 历史期现基差对齐
                if self.config.derivatives_enabled:
                    for period in ("5m", "1H"):
                        if self._stop.is_set():
                            break
                        try:
                            stats_rows = await self.okx.fetch_derivative_stats(sym, period=period)
                            if stats_rows:
                                await asyncio.to_thread(self.store.upsert_derivative_metrics, sym, stats_rows)
                        except Exception as exc:
                            errors[f"{sym}:deriv:{period}"] = str(exc)
                            logger.warning("同步 %s 衍生品情绪 (%s) 失败：%s", sym, period, exc)
                    if self.config.spot_enabled:
                        try:
                            await self._sync_symbol_basis_from_candles(sym, _spot_inst(sym), "1H", now_ms)
                        except Exception as exc:
                            errors[f"{sym}:basis"] = str(exc)

            self._cycles += 1
        finally:
            self._last_errors = errors
            self._last_finished = time.time()
            self._syncing = False

    async def sync_orderbooks_once(self) -> None:
        """每分钟采一次：全篮子实时期现基差 + 浓缩盘口流动性快照（价差 bps、前 20 档/±0.5% 深度与失衡度）。"""
        symbols = await asyncio.to_thread(self.store.list_watched_symbols)
        if not symbols:
            return
        now_ms = int(time.time() * 1000)

        # A. 2 次批量请求拿到全篮子实时期现基差并入库（period='1m'）
        if self.config.spot_enabled and self.config.derivatives_enabled:
            try:
                spot_px_map, swap_px_map = await self.okx.fetch_spot_swap_prices()
                minute_ts = (now_ms // 60000) * 60000
                for sym in symbols:
                    spot_px = spot_px_map.get(_spot_inst(sym))
                    swap_px = swap_px_map.get(sym)
                    if spot_px is not None and swap_px is not None and spot_px > 0:
                        row: DerivativeMetricRow = {
                            "stamp": minute_ts,
                            "period": "1m",
                            "oi_usd": None,
                            "oi_vol_usd": None,
                            "long_short_ratio": None,
                            "taker_buy_usd": None,
                            "taker_sell_usd": None,
                            "basis_pct": (swap_px - spot_px) / spot_px * 100.0,
                            "spot_close": spot_px,
                            "swap_close": swap_px,
                        }
                        await asyncio.to_thread(self.store.upsert_derivative_metrics, sym, [row])
            except Exception as exc:
                logger.debug("实时期现基差采样失败：%s", exc)

        # B. 逐币柔和节流采集前 100 档浓缩盘口流动性指标
        for sym in symbols:
            if self._stop.is_set():
                break
            try:
                spec = await asyncio.to_thread(self.store.get_instrument, sym)
                ct_val = number(spec["ctVal"], positive=True) if (spec and spec.get("ctVal")) else Decimal(1)
                ct_mult = number(spec.get("ctMult") or "1", positive=True) if spec else Decimal(1)
                snap = await self.okx.fetch_orderbook_snapshot(sym, ct_val, ct_mult, depth=100)
                if snap is not None:
                    await asyncio.to_thread(self.store.upsert_orderbook_snapshots, sym, [snap])
            except Exception as exc:
                logger.debug("盘口快照采样失败 (%s)：%s", sym, exc)
            await asyncio.sleep(0.12)

        self._ob_cycles += 1
        self._last_orderbook = time.time()

    async def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            await self.sync_once()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=float(self.config.sync_interval_seconds))
            except asyncio.TimeoutError:
                continue

    async def _orderbook_loop(self) -> None:
        # 稍等 5 秒让合约规格先完成首次同步。
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=5.0)
            return
        except asyncio.TimeoutError:
            pass
        while not self._stop.is_set():
            started = time.monotonic()
            await self.sync_orderbooks_once()
            elapsed = time.monotonic() - started
            wait_sec = max(5.0, float(self.config.orderbook_interval_seconds) - elapsed)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait_sec)
            except asyncio.TimeoutError:
                continue
