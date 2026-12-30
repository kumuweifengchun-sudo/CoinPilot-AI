"""服务端 API、鉴权、动态币种管理与三类量化回测接口的离线回归测试。"""
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
import math
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from coinpilot_ai.application.service import CockpitService
from coinpilot_ai.core.config import DEFAULT_CONFIG
from coinpilot_ai.integrations.backend import DEFAULT_BACKEND_URL, normalize_backend_url
from coinpilot_ai.market.buffer import CandleRow
from coinpilot_ai.market.cache import FundingHistoryLoader, HistoryLoader
from coinpilot_ai.market.intervals import BARS, floor_time
from coinpilot_ai.server.app import create_app
from coinpilot_ai.server.config import ServerConfig
from coinpilot_ai.server.db import (
    CoverageStat,
    DatabaseHealth,
    DerivativeCoverageStat,
    FundingCoverageStat,
    OrderbookCoverageStat,
    json_safe,
)
from coinpilot_ai.server.okx_public import DerivativeMetricRow, OkxPublicClient, OrderbookSnapshotRow
from coinpilot_ai.workbench.settings import SettingsPage

SPEC: dict[str, object] = {
    "instId": "BTC-USDT-SWAP",
    "ctType": "linear",
    "settleCcy": "USDT",
    "ctVal": "1",
    "lotSz": "1",
    "minSz": "1",
}


class _MemoryStore:
    def __init__(self) -> None:
        self.watched: list[str] = []
        self.instruments: dict[str, dict[str, object]] = {}
        self.candles: dict[tuple[str, str], dict[int, CandleRow]] = {}
        self.spot_candles: dict[tuple[str, str], dict[int, CandleRow]] = {}
        self.funding: dict[str, dict[int, Decimal]] = {}
        self.derivatives: dict[tuple[str, str], dict[int, DerivativeMetricRow]] = {}
        self.orderbooks: dict[str, dict[int, OrderbookSnapshotRow]] = {}
        self.records: dict[tuple[str, str, str], dict[str, object]] = {}

    def initialize(self) -> None:
        return None

    def close(self) -> None:
        return None

    def health(self) -> DatabaseHealth:
        return {"ok": True, "timescaledb_enabled": True, "timescaledb_version": "2.17.0-memory"}

    def ensure_default_symbols(self, symbols: Sequence[str]) -> list[str]:
        if not self.watched:
            self.watched = list(symbols)
        return list(self.watched)

    def list_watched_symbols(self) -> list[str]:
        return list(self.watched)

    def add_watched_symbol(self, instrument: str) -> list[str]:
        if instrument not in self.watched:
            self.watched.append(instrument)
        return list(self.watched)

    def remove_watched_symbol(self, instrument: str) -> list[str]:
        self.watched = [s for s in self.watched if s != instrument]
        return list(self.watched)

    def upsert_instruments(self, specs: Sequence[Mapping[str, object]]) -> int:
        count = 0
        for spec in specs:
            inst = spec.get("instId")
            if isinstance(inst, str) and inst:
                self.instruments[inst] = dict(spec)
                count += 1
        return count

    def get_instrument(self, inst_id: str) -> dict[str, object] | None:
        spec = self.instruments.get(inst_id)
        return dict(spec) if spec is not None else None

    def list_instruments(self) -> list[dict[str, object]]:
        return [dict(v) for _, v in sorted(self.instruments.items())]

    def upsert_candles(self, instrument: str, bar: str, rows: Iterable[CandleRow], source: str = "okx") -> int:
        bucket = self.candles.setdefault((instrument, bar), {})
        count = 0
        for row in rows:
            bucket[int(row[0])] = row
            count += 1
        return count

    def get_candles(self, instrument: str, bar: str, begin_ms: int, end_ms: int) -> list[CandleRow]:
        bucket = self.candles.get((instrument, bar), {})
        return [bucket[ts] for ts in sorted(bucket) if begin_ms <= ts <= end_ms]

    def latest_candle_stamp(self, instrument: str, bar: str) -> int | None:
        bucket = self.candles.get((instrument, bar), {})
        return max(bucket) if bucket else None

    def candle_coverage(self) -> list[CoverageStat]:
        out: list[CoverageStat] = []
        for (inst, bar), bucket in sorted(self.candles.items()):
            keys = sorted(bucket)
            out.append({
                "instrument": inst,
                "bar": bar,
                "count": len(keys),
                "begin": keys[0] if keys else None,
                "end": keys[-1] if keys else None,
            })
        return out

    def upsert_funding_rates(self, instrument: str, rows: Iterable[tuple[int, Decimal]], source: str = "okx") -> int:
        bucket = self.funding.setdefault(instrument, {})
        count = 0
        for ts, rate in rows:
            bucket[int(ts)] = rate
            count += 1
        return count

    def get_funding_rates(self, instrument: str, begin_ms: int, end_ms: int) -> list[tuple[int, Decimal]]:
        bucket = self.funding.get(instrument, {})
        return [(ts, bucket[ts]) for ts in sorted(bucket) if begin_ms <= ts <= end_ms]

    def latest_funding_stamp(self, instrument: str) -> int | None:
        bucket = self.funding.get(instrument, {})
        return max(bucket) if bucket else None

    def funding_coverage(self) -> list[FundingCoverageStat]:
        out: list[FundingCoverageStat] = []
        for inst, bucket in sorted(self.funding.items()):
            keys = sorted(bucket)
            out.append({
                "instrument": inst,
                "count": len(keys),
                "begin": keys[0] if keys else None,
                "end": keys[-1] if keys else None,
            })
        return out

    def upsert_spot_candles(self, instrument: str, bar: str, rows: Iterable[CandleRow], source: str = "okx") -> int:
        bucket = self.spot_candles.setdefault((instrument, bar), {})
        count = 0
        for row in rows:
            bucket[int(row[0])] = row
            count += 1
        return count

    def get_spot_candles(self, instrument: str, bar: str, begin_ms: int, end_ms: int) -> list[CandleRow]:
        bucket = self.spot_candles.get((instrument, bar), {})
        return [bucket[ts] for ts in sorted(bucket) if begin_ms <= ts <= end_ms]

    def latest_spot_candle_stamp(self, instrument: str, bar: str) -> int | None:
        bucket = self.spot_candles.get((instrument, bar), {})
        return max(bucket) if bucket else None

    def spot_candle_coverage(self) -> list[CoverageStat]:
        out: list[CoverageStat] = []
        for (inst, bar), bucket in sorted(self.spot_candles.items()):
            keys = sorted(bucket)
            out.append({
                "instrument": inst,
                "bar": bar,
                "count": len(keys),
                "begin": keys[0] if keys else None,
                "end": keys[-1] if keys else None,
            })
        return out

    def upsert_derivative_metrics(self, instrument: str, rows: Iterable[DerivativeMetricRow]) -> int:
        count = 0
        for row in rows:
            bucket = self.derivatives.setdefault((instrument, row["period"]), {})
            ts = int(row["stamp"])
            existing = bucket.get(ts)
            if existing is None:
                bucket[ts] = {
                    "stamp": row["stamp"],
                    "period": row["period"],
                    "oi_usd": row["oi_usd"],
                    "oi_vol_usd": row["oi_vol_usd"],
                    "long_short_ratio": row["long_short_ratio"],
                    "taker_buy_usd": row["taker_buy_usd"],
                    "taker_sell_usd": row["taker_sell_usd"],
                    "basis_pct": row["basis_pct"],
                    "spot_close": row["spot_close"],
                    "swap_close": row["swap_close"],
                }
            else:
                bucket[ts] = {
                    "stamp": existing["stamp"],
                    "period": existing["period"],
                    "oi_usd": row["oi_usd"] if row["oi_usd"] is not None else existing["oi_usd"],
                    "oi_vol_usd": row["oi_vol_usd"] if row["oi_vol_usd"] is not None else existing["oi_vol_usd"],
                    "long_short_ratio": row["long_short_ratio"] if row["long_short_ratio"] is not None else existing["long_short_ratio"],
                    "taker_buy_usd": row["taker_buy_usd"] if row["taker_buy_usd"] is not None else existing["taker_buy_usd"],
                    "taker_sell_usd": row["taker_sell_usd"] if row["taker_sell_usd"] is not None else existing["taker_sell_usd"],
                    "basis_pct": row["basis_pct"] if row["basis_pct"] is not None else existing["basis_pct"],
                    "spot_close": row["spot_close"] if row["spot_close"] is not None else existing["spot_close"],
                    "swap_close": row["swap_close"] if row["swap_close"] is not None else existing["swap_close"],
                }
            count += 1
        return count

    def get_derivative_metrics(self, instrument: str, period: str, begin_ms: int, end_ms: int) -> list[DerivativeMetricRow]:
        bucket = self.derivatives.get((instrument, period), {})
        return [bucket[ts] for ts in sorted(bucket) if begin_ms <= ts <= end_ms]

    def derivative_coverage(self) -> list[DerivativeCoverageStat]:
        out: list[DerivativeCoverageStat] = []
        for (inst, period), bucket in sorted(self.derivatives.items()):
            keys = sorted(bucket)
            out.append({
                "instrument": inst,
                "period": period,
                "count": len(keys),
                "begin": keys[0] if keys else None,
                "end": keys[-1] if keys else None,
            })
        return out

    def upsert_orderbook_snapshots(self, instrument: str, rows: Iterable[OrderbookSnapshotRow]) -> int:
        bucket = self.orderbooks.setdefault(instrument, {})
        count = 0
        for row in rows:
            bucket[int(row["stamp"])] = row
            count += 1
        return count

    def get_orderbook_snapshots(self, instrument: str, begin_ms: int, end_ms: int) -> list[OrderbookSnapshotRow]:
        bucket = self.orderbooks.get(instrument, {})
        return [bucket[ts] for ts in sorted(bucket) if begin_ms <= ts <= end_ms]

    def orderbook_coverage(self) -> list[OrderbookCoverageStat]:
        out: list[OrderbookCoverageStat] = []
        for inst, bucket in sorted(self.orderbooks.items()):
            keys = sorted(bucket)
            out.append({
                "instrument": inst,
                "count": len(keys),
                "begin": keys[0] if keys else None,
                "end": keys[-1] if keys else None,
            })
        return out

    def put_record(self, kind: str, key: str, value: Mapping[str, object], scope: str = "global") -> dict[str, object]:
        safe = json_safe(value)
        assert isinstance(safe, dict)
        self.records[(scope, kind, key)] = safe
        return dict(safe)

    def append_record(self, kind: str, value: Mapping[str, object], scope: str = "global") -> str:
        key = uuid.uuid4().hex
        self.put_record(kind, key, value, scope=scope)
        return key

    def get_record(self, kind: str, key: str, scope: str = "global") -> dict[str, object] | None:
        row = self.records.get((scope, kind, key))
        return dict(row) if row is not None else None

    def list_records(self, kind: str, scope: str = "global", limit: int = 100) -> list[tuple[str, dict[str, object]]]:
        items = [(k, dict(v)) for (sc, kd, k), v in self.records.items() if sc == scope and kd == kind]
        return items[:limit]

    def delete_record(self, kind: str, key: str, scope: str = "global") -> bool:
        return self.records.pop((scope, kind, key), None) is not None


class _FakeOkxClient(OkxPublicClient):
    def __init__(self) -> None:
        super().__init__("https://example.invalid")

    async def fetch_swap_instruments(self) -> list[dict[str, object]]:
        return [dict(SPEC)]

    async def fetch_candles_range(self, inst_id: str, bar: str, begin_ms: int, end_ms: int | None = None, *,
                                  max_pages: int = 80) -> list[CandleRow]:
        return []

    async def fetch_funding_history(self, inst_id: str, begin_ms: int | None = None, end_ms: int | None = None, *,
                                    max_pages: int = 20) -> list[tuple[int, Decimal]]:
        return []


def _make_candles(bar: str, count: int, start_ms: int) -> list[CandleRow]:
    step = BARS[bar] * 1000
    rows: list[CandleRow] = []
    price = 100.0
    for i in range(count):
        delta = 3.2 * math.sin(i / 12) + 0.5 * math.cos(i / 5)
        opened = max(5.0, price)
        closed = max(5.0, opened + delta)
        rows.append((start_ms + i * step, opened, max(opened, closed) + 1.0, max(1.0, min(opened, closed) - 1.0), closed, 50.0, 0.0, 0.0, 1))
        price = closed
    return rows


def test_server_auth_symbols_strategies_and_backtests():
    store = _MemoryStore()
    start_ms = floor_time(1704038400000, "1D")
    rows_4h = _make_candles("4H", 480, start_ms)
    end_ms = rows_4h[-1][0]
    for sym in ("BTC-USDT-SWAP", "ETH-USDT-SWAP"):
        store.upsert_instruments([{**SPEC, "instId": sym}])
        store.upsert_candles(sym, "4H", rows_4h)
        store.upsert_spot_candles(sym[:-5], "4H", rows_4h)
        store.upsert_funding_rates(sym, [(rows_4h[i][0], Decimal("0.0002")) for i in range(0, len(rows_4h), 2)])
    store.upsert_derivative_metrics(
        "BTC-USDT-SWAP",
        [{
            "stamp": start_ms,
            "period": "5m",
            "oi_usd": 2000000000.0,
            "oi_vol_usd": 5000000.0,
            "long_short_ratio": 1.85,
            "taker_buy_usd": 3000000.0,
            "taker_sell_usd": 2000000.0,
            "basis_pct": 0.08,
            "spot_close": 100.0,
            "swap_close": 100.08,
        }],
    )
    store.upsert_orderbook_snapshots(
        "BTC-USDT-SWAP",
        [{
            "stamp": start_ms,
            "best_bid": 100.0,
            "best_ask": 100.05,
            "mid_price": 100.025,
            "spread_bps": 4.99875,
            "bid_depth_20": 500000.0,
            "ask_depth_20": 450000.0,
            "bid_depth_05pct": 2500000.0,
            "ask_depth_05pct": 2200000.0,
            "imbalance_20": 0.0526,
            "imbalance_05pct": 0.0638,
        }],
    )

    token = "test-secret-token-1234567890"
    cfg = ServerConfig(
        database_url="postgresql://unused",
        api_token=token,
        sync_enabled=False,
    )
    app = create_app(cfg, store=store, okx=_FakeOkxClient())
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(app) as client:
        # 1. 健康检查免鉴权，业务接口强制鉴权
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert len(health.json()["sync"]["watched_symbols"]) == 20
        assert "BTC-USDT-SWAP" in health.json()["sync"]["watched_symbols"]

        # 1b. 验证多维数据查询接口（现货 K 线、衍生品情绪/基差、盘口流动性快照、全维度同步状态）
        spot_resp = client.get("/api/v1/spot-candles", params={"instrument": "BTC-USDT-SWAP", "bar": "4H", "begin_ms": start_ms, "end_ms": end_ms}, headers=headers)
        assert spot_resp.status_code == 200 and spot_resp.json()["count"] == len(rows_4h)
        deriv_resp = client.get("/api/v1/derivatives/metrics", params={"instrument": "BTC-USDT-SWAP", "period": "5m", "begin_ms": start_ms, "end_ms": end_ms}, headers=headers)
        assert deriv_resp.status_code == 200 and deriv_resp.json()["count"] == 1
        assert deriv_resp.json()["metrics"][0]["long_short_ratio"] == 1.85
        ob_resp = client.get("/api/v1/orderbook/snapshots", params={"instrument": "BTC-USDT-SWAP", "begin_ms": start_ms, "end_ms": end_ms}, headers=headers)
        assert ob_resp.status_code == 200 and ob_resp.json()["count"] == 1
        sync_resp = client.get("/api/v1/sync/status", headers=headers)
        assert sync_resp.status_code == 200
        assert len(sync_resp.json()["derivative_coverage"]) == 1
        assert len(sync_resp.json()["orderbook_coverage"]) == 1

        assert client.get("/api/v1/presets").status_code == 401
        assert client.get("/api/v1/presets", headers={"Authorization": "Bearer wrong"}).status_code == 401

        # 2. 动态添加与移除监控币种
        added = client.post("/api/v1/sync/symbols", json={"instrument": "PEPEUSDT"}, headers=headers)
        assert added.status_code == 200
        assert "PEPE-USDT-SWAP" in added.json()["symbols"]
        removed = client.delete("/api/v1/sync/symbols/PEPE-USDT-SWAP", headers=headers)
        assert removed.status_code == 200
        assert "PEPE-USDT-SWAP" not in removed.json()["symbols"]

        # 3. 策略库 CRUD
        presets = client.get("/api/v1/presets", headers=headers)
        assert presets.status_code == 200
        first_preset = presets.json()["presets"][0]
        save_resp = client.put(
            "/api/v1/strategies/我的服务端波段",
            json={"strategy": first_preset["strategy"]},
            headers=headers,
        )
        assert save_resp.status_code == 200
        listed = client.get("/api/v1/strategies", headers=headers)
        assert any(item["name"] == "我的服务端波段" for item in listed.json()["strategies"])

        # 4. 单币波段回测
        single = client.post(
            "/api/v1/backtest/run",
            json={
                "instrument": "BTC-USDT-SWAP",
                "preset_id": "ema_cross_htf_4h",
                "begin_ms": start_ms,
                "end_ms": end_ms,
                "auto_fetch": False,
            },
            headers=headers,
        )
        assert single.status_code == 200
        assert single.json()["record_id"] is not None
        assert single.json()["result"]["coverage"]["bars"] == len(rows_4h)

        # 5. 期现资金费率套利回测
        arb = client.post(
            "/api/v1/backtest/funding-arb",
            json={
                "instrument": "BTC-USDT-SWAP",
                "begin_ms": start_ms,
                "end_ms": end_ms,
                "entry_annualized_pct": "5",
                "exit_annualized_pct": "1",
                "auto_fetch": False,
            },
            headers=headers,
        )
        assert arb.status_code == 200
        assert arb.json()["result"]["summary"]["periods_total"] == len(rows_4h) // 2

        # 6. 多币种组合回测
        portfolio = client.post(
            "/api/v1/backtest/portfolio",
            json={
                "instruments": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
                "preset_id": "ema_cross_htf_4h",
                "begin_ms": start_ms,
                "end_ms": end_ms,
                "auto_fetch": False,
            },
            headers=headers,
        )
        assert portfolio.status_code == 200
        assert portfolio.json()["result"]["summary"]["symbol_count"] == 2

        # 7. 回测历史落库查询
        history = client.get("/api/v1/backtest/history", headers=headers)
        assert history.status_code == 200
        assert len(history.json()["items"]) == 3

        # 8. 公开行情中转：TimescaleDB 命中合约规格与连续历史 K 线，并拦截非白名单/私有路径
        relay_specs = client.get(
            "/api/v1/okx/public",
            params={"path": "/api/v5/public/instruments", "instType": "SWAP"},
            headers=headers,
        )
        assert relay_specs.status_code == 200
        assert relay_specs.json()["source"] == "cloud_db"
        assert len(relay_specs.json()["data"]) == 2

        relay_hist = client.get(
            "/api/v1/okx/public",
            params={
                "path": "/api/v5/market/history-candles",
                "instId": "BTC-USDT-SWAP",
                "bar": "4H",
                "after": str(rows_4h[20][0]),
                "limit": "10",
            },
            headers=headers,
        )
        assert relay_hist.status_code == 200
        assert relay_hist.json()["source"] == "cloud_db"
        assert len(relay_hist.json()["data"]) == 10

        blocked_private = client.get(
            "/api/v1/okx/public",
            params={"path": "/api/v5/account/balance"},
            headers=headers,
        )
        assert blocked_private.status_code == 403


class _MemoryVault:
    def __init__(self) -> None:
        self.data: dict[str, dict[str, object]] = {}

    def read(self, key: str) -> dict[str, object] | None:
        val = self.data.get(key)
        return dict(val) if val is not None else None

    def write(self, key: str, value: Mapping[str, object]) -> None:
        self.data[key] = dict(value)

    def delete(self, key: str) -> None:
        self.data.pop(key, None)


def test_desktop_cloud_backend_vault_isolation_and_loaders(tmp_path, app, monkeypatch):
    assert normalize_backend_url("https://coin.new-shrimp.icu/") == DEFAULT_BACKEND_URL
    with pytest.raises(ValueError):
        normalize_backend_url("ftp://coin.new-shrimp.icu")
    with pytest.raises(ValueError):
        normalize_backend_url("https://user:pass@coin.new-shrimp.icu")

    vault = _MemoryVault()
    service = CockpitService(
        dict(DEFAULT_CONFIG),
        tmp_path / "desk.db",
        tmp_path / "cache",
        vault=vault,
        autostart=False,
    )
    try:
        with pytest.raises(ValueError, match="Token"):
            service.save_backend(enabled=True, url=DEFAULT_BACKEND_URL, token="")

        service.save_backend(enabled=True, url=DEFAULT_BACKEND_URL, token="secret-cloud-token-xyz")
        assert service.backend.configured
        assert service.has_backend_token()
        # Token 必须仅存在安全凭据库，不得写入主库 settings JSON
        stored_settings = service.store.get("settings", "workbench")
        assert "secret-cloud-token-xyz" not in str(stored_settings)
        assert vault.read("backend/api") == {"token": "secret-cloud-token-xyz"}

        # 测试 HistoryLoader 和 FundingHistoryLoader 优先走云端并标记 source='cloud'
        start_ms = floor_time(1704038400000, "1D")
        cloud_rows = _make_candles("4H", 6, start_ms)
        end_ms = cloud_rows[-1][0]
        cloud_funding = [(cloud_rows[0][0], Decimal("0.0001")), (cloud_rows[2][0], Decimal("0.0002"))]

        monkeypatch.setattr(
            service.backend,
            "candles",
            lambda inst, bar, b, e, cb, auto_fetch=True: cb(cloud_rows, None),
        )
        monkeypatch.setattr(
            service.backend,
            "funding_rates",
            lambda inst, b, e, cb, auto_fetch=True: cb(cloud_funding, None),
        )

        loader = HistoryLoader(service, service.market_cache)
        candle_done: list[tuple[object, object]] = []
        loader.finished.connect(lambda data, err: candle_done.append((data, err)))
        loader.load("BTC-USDT-SWAP", "4H", start_ms, end_ms)
        deadline = time.monotonic() + 10
        while not candle_done:
            QApplication.processEvents()
            QTest.qWait(1)
            assert time.monotonic() < deadline
        data_obj, err = candle_done[0]
        assert err is None and data_obj is not None
        if hasattr(data_obj, "close"):
            close_fn = getattr(data_obj, "close")
            close_fn()
        cov = service.market_cache.coverage("BTC-USDT-SWAP", "4H", start_ms, end_ms)
        assert cov["segments"] and cov["segments"][0]["source"] == "cloud"

        floader = FundingHistoryLoader(service, service.market_cache)
        funding_done: list[tuple[object, object]] = []
        floader.finished.connect(lambda rows, err: funding_done.append((rows, err)))
        floader.load("BTC-USDT-SWAP", start_ms, end_ms)
        deadline = time.monotonic() + 10
        while not funding_done:
            QApplication.processEvents()
            QTest.qWait(1)
            assert time.monotonic() < deadline
        f_rows, f_err = funding_done[0]
        assert f_err is None and f_rows == cloud_funding

        # 测试 SettingsPage 的“云端后端”分节
        settings_page = SettingsPage(service)
        try:
            assert "服务器配置" in settings_page.section_indices
            assert settings_page.backend_url.text() == DEFAULT_BACKEND_URL
            assert settings_page.backend_enabled.isChecked()
            settings_page.clear_backend_token()
            assert not service.backend.configured
            assert not service.has_backend_token()
        finally:
            settings_page.deleteLater()
    finally:
        service.close()


def test_okx_client_cloud_relay_fallback_and_workbench_cloud_status(tmp_path, app, monkeypatch):
    from coinpilot_ai.integrations.backend import PublicMarketApi
    from coinpilot_ai.integrations.transport import ApiError
    from coinpilot_ai.workbench.window import Workbench

    vault = _MemoryVault()
    service = CockpitService(
        dict(DEFAULT_CONFIG),
        tmp_path / "cloud_ui.db",
        tmp_path / "cache",
        vault=vault,
        autostart=False,
    )
    try:
        service.save_backend(enabled=True, url=DEFAULT_BACKEND_URL, token="tok-1234567890abcdef")
        assert service.backend.ws_url("business").startswith("wss://coin.new-shrimp.icu/api/v1/ws/okx/business?token=")
        assert service.chart_feed._ws_url().startswith("wss://coin.new-shrimp.icu/api/v1/ws/okx/business?token=")
        assert service.chart_feed._ws_live_label() == "云端实时"

        # 1. 验证 PublicMarketApi 优先走云端中转；云端失败透明回退直连 OKX 公开行情；拒绝私有请求
        calls: list[tuple[str, str]] = []

        def _fake_request(method, url, headers, body, callback, timeout=15000):
            calls.append((method, url))
            if "/api/v1/okx/public" in url and "fail_test" in url:
                callback(None, ApiError("模拟云端超时"))
            else:
                callback({"code": "0", "data": [{"instId": "BTC-USDT-SWAP"}], "source": "cloud_db"}, None)
            return "req-1"

        monkeypatch.setattr(service.transport, "request", _fake_request)
        okx = PublicMarketApi(service.transport, cloud_relay=service.backend)
        out: list[tuple[list[object] | None, ApiError | None]] = []
        okx.get("/api/v5/public/instruments", lambda rows, err: out.append((rows, err)), {"instType": "SWAP"})
        assert calls[-1][1].startswith("https://coin.new-shrimp.icu/api/v1/okx/public?")
        assert service.backend.last_relay_ok is True

        # 云端启用时，即使中转失败也绝不回退直连 www.okx.com，直接报错返回
        okx.get("/api/v5/market/tickers", lambda rows, err: out.append((rows, err)), {"instType": "fail_test"})
        assert len(calls) == 2
        assert all("www.okx.com" not in req_url for _, req_url in calls)
        assert out[-1][0] is None and out[-1][1] is not None
        assert service.backend.last_relay_ok is False

        # PublicMarketApi 严格拒绝本地私有请求（全部私有请求必须走云端后端）
        priv_out: list[tuple[list[object] | None, ApiError | None]] = []
        okx.get("/api/v5/account/balance", lambda rows, err: priv_out.append((rows, err)), private=True)
        assert priv_out and priv_out[0][1] is not None

        # 仅当明确关闭云端后端时才直连公开 OKX
        service.backend.configure(enabled=False, base_url=DEFAULT_BACKEND_URL, token="")
        okx.get("/api/v5/market/tickers", lambda rows, err: out.append((rows, err)), {"instType": "SWAP"})
        assert calls[-1][1].startswith("https://www.okx.com/api/v5/market/tickers")
        service.backend.configure(enabled=True, base_url=DEFAULT_BACKEND_URL, token="tok-1234567890abcdef")

        # 2. 验证工作台状态栏与报价栏直观显示云端连接状态
        service.backend.mark_relay_ok("cloud_db")
        service.chart_feed.stream_state = "云端实时"
        service.quotes[service.selected] = {
            "instrument": service.selected,
            "price": "88000",
            "source": "cloud",
            "time": time.time(),
            "received_at": time.time(),
        }
        window = Workbench(service)
        try:
            window.refresh("price")
            assert "行情(coin.new-shrimp.icu)" in window.status.text()
            assert "实时" in window.status.text()
            assert "88000" in window.quote_label.text()
        finally:
            window.exiting = True
            window.close()
            window.deleteLater()
    finally:
        service.close()


def test_mini_widget_receives_cloud_quotes_and_ignores_direct_errors(tmp_path, app):
    from coinpilot_ai.desktop.widget import CoinPilotWidget
    from coinpilot_ai.core.config import SettingsStore

    store = SettingsStore(tmp_path / "settings.json")
    widget = CoinPilotWidget(dict(DEFAULT_CONFIG), store, start_requests=False)
    try:
        widget.set_cloud_mode(True)
        widget.accept_cloud_quotes({
            "BTC-USDT-SWAP": {"price": "91234.5", "source": "cloud"},
            "ETH-USDT-SWAP": {"price": "3210.25", "source": "cloud"},
        })
        assert widget.quotes["BTCUSDT"].price == 91234.5
        assert widget.quotes["BTCUSDT"].source == "cloud"
        assert widget.quotes["ETHUSDT"].price == 3210.25
        # 云端模式下直连 MarketClient 的超时错误绝不能冲掉悬浮窗已有的云端报价
        widget._price_ready("BTCUSDT", None, "连接超时", "okx")
        assert widget.quotes["BTCUSDT"].price == 91234.5
        assert widget.quotes["BTCUSDT"].source == "cloud"
    finally:
        widget.shutdown()
        widget.close()
        widget.deleteLater()


def test_runtime_config_encryption_hot_reload_and_settings_ui(tmp_path, app, monkeypatch):
    from coinpilot_ai.server.config import OkxCredentials
    from coinpilot_ai.server.runtime_config import open_json, seal_json

    # 1. 加密封装与防篡改校验
    secret = "master-token-for-unit-test-123456"
    sealed = seal_json({"api_key": "fake-key-12345678", "secret_key": "fake-secret"}, secret)
    assert "fake-key-12345678" not in str(sealed)
    assert "fake-secret" not in str(sealed)
    assert open_json(sealed, secret) == {"api_key": "fake-key-12345678", "secret_key": "fake-secret"}
    assert open_json(sealed, "wrong-master-token-12345678") is None
    tampered = dict(sealed, ct="AAAA")
    assert open_json(tampered, secret) is None

    # 2. 服务端 REST 配置接口：加密存库、掩码回显、热更新、清除覆盖
    store = _MemoryStore()
    cfg = ServerConfig(
        database_url="postgresql://unused",
        api_token=secret,
        sync_enabled=False,
        execution_enabled=False,
        okx_demo_credentials=OkxCredentials("env-demo-key-1234", "env-demo-sec", "env-demo-pass"),
        telegram_bot_token="123456:env-tg-token",
        telegram_chat_id="9876543210",
    )
    api_app = create_app(cfg, store=store, okx=_FakeOkxClient(), enable_telegram_bot=False)
    headers = {"Authorization": f"Bearer {secret}"}

    with TestClient(api_app) as client:
        # 未授权拒绝
        assert client.get("/api/v1/server/config").status_code == 401

        # 初始回退 .env 状态，且绝不泄露明文密钥
        initial = client.get("/api/v1/server/config", headers=headers)
        assert initial.status_code == 200
        raw_text = initial.text
        assert "env-demo-sec" not in raw_text
        assert "env-demo-pass" not in raw_text
        assert "env-tg-token" not in raw_text
        body = initial.json()
        assert body["okx"]["demo"]["configured"] is True
        assert body["okx"]["demo"]["source"] == "env"
        assert body["okx"]["demo"]["api_key_hint"] == "env-…1234"
        assert body["okx"]["live"]["configured"] is False
        assert body["telegram"]["enabled"] is True
        assert body["telegram"]["source"] == "env"

        # 远程更新 OKX demo 密钥（热生效 + 加密存库）
        upd = client.put(
            "/api/v1/server/config/okx/demo",
            json={
                "api_key": "new-demo-key-9999",
                "secret_key": "new-demo-secret-xyz",
                "passphrase": "new-demo-pass-xyz",
            },
            headers=headers,
        )
        assert upd.status_code == 200
        assert "new-demo-secret-xyz" not in upd.text
        assert "new-demo-pass-xyz" not in upd.text
        assert upd.json()["config"]["okx"]["demo"]["source"] == "runtime"
        assert upd.json()["config"]["okx"]["demo"]["api_key_hint"] == "new-…9999"
        # 数据库中仅存在密文，无明文
        stored_secret = store.get_record("secret_override", "okx_demo", "server_runtime")
        assert stored_secret is not None
        assert "new-demo-secret-xyz" not in str(stored_secret)
        assert api_app.state.execution_engine.client_for("demo").configured is True

        # 清除覆盖后，即使 .env 有旧值也必须处于未配置状态
        cleared = client.put("/api/v1/server/config/okx/demo", json={"clear": True}, headers=headers)
        assert cleared.status_code == 200
        assert cleared.json()["config"]["okx"]["demo"]["configured"] is False
        assert api_app.state.execution_engine.client_for("demo").configured is False

        # 更新 Telegram 开关（关闭推送但保留配置）
        tg_off = client.put("/api/v1/server/config/telegram", json={"enabled": False}, headers=headers)
        assert tg_off.status_code == 200
        assert tg_off.json()["config"]["telegram"]["enabled"] is False
        assert tg_off.json()["config"]["telegram"]["configured"] is True
        assert api_app.state.execution_engine.notifier.telegram_enabled is False

        # 更新功能开关并热生效
        feat_resp = client.put(
            "/api/v1/server/config/features",
            json={
                "sync_enabled": False,
                "derivatives_enabled": False,
                "spot_enabled": True,
                "orderbook_enabled": False,
                "execution_enabled": False,
                "sync_interval_seconds": 600,
                "orderbook_interval_seconds": 120,
                "execution_poll_seconds": 30,
            },
            headers=headers,
        )
        assert feat_resp.status_code == 200
        feats = feat_resp.json()["config"]["features"]
        assert feats["derivatives_enabled"] is False
        assert feats["sync_interval_seconds"] == 600
        assert feats["execution_poll_seconds"] == 30

    # 3. 桌面端 SettingsPage 远程配置控件与回调联动验证
    vault = _MemoryVault()
    service = CockpitService(
        dict(DEFAULT_CONFIG),
        tmp_path / "settings_remote.db",
        tmp_path / "cache",
        vault=vault,
        autostart=False,
    )
    try:
        service.save_backend(enabled=True, url=DEFAULT_BACKEND_URL, token="local-test-token-123456")
        page = SettingsPage(service)
        try:
            sample_cfg: dict[str, object] = {
                "okx": {
                    "demo": {"configured": True, "source": "runtime", "api_key_hint": "918c…62b7", "has_secret": True, "has_passphrase": True},
                    "live": {"configured": False, "source": "none", "api_key_hint": "", "has_secret": False, "has_passphrase": False},
                },
                "telegram": {"enabled": True, "configured": True, "source": "env", "has_bot_token": True, "chat_id_hint": "1234…5678"},
                "features": {
                    "sync_enabled": True,
                    "derivatives_enabled": True,
                    "spot_enabled": False,
                    "orderbook_enabled": True,
                    "execution_enabled": True,
                    "sync_interval_seconds": 360,
                    "orderbook_interval_seconds": 90,
                    "execution_poll_seconds": 20,
                },
                "watched_symbols": ["BTC-USDT-SWAP", "ETH-USDT-SWAP"],
            }
            page._apply_server_config(sample_cfg)
            assert "918c…62b7" in page.okx_cfg_status.text()
            assert page.tg_enabled.isChecked()
            assert "1234…5678" in page.tg_status.text()
            assert not page.feat_spot.isChecked()
            assert page.feat_sync_interval.value() == 360
            assert "BTC, ETH" in page.backend_watched_label.text()

            # 模拟点击“保存到云端”发送 OKX 密钥后清空本地输入框
            captured: list[dict[str, object]] = []
            monkeypatch.setattr(
                service.backend,
                "update_server_okx",
                lambda env, api_key=None, secret_key=None, passphrase=None, clear=False, callback=None: (
                    captured.append({"env": env, "api_key": api_key, "clear": clear}),
                    callback({"ok": True, "env": env, "config": sample_cfg}, None) if callback else None,
                ),
            )
            page.okx_api_key.setText("temp-key")
            page.okx_secret_key.setText("temp-sec")
            page.okx_passphrase.setText("temp-pass")
            page.save_server_okx()
            assert captured and captured[0]["env"] == "demo"
            assert page.okx_api_key.text() == "" and page.okx_secret_key.text() == "" and page.okx_passphrase.text() == ""
        finally:
            page.deleteLater()
    finally:
        service.close()


def test_telegram_bot_auth_commands_and_two_step_kill_switch():
    import asyncio
    from coinpilot_ai.server.execution import ExecutionEngine
    from coinpilot_ai.server.notify import format_telegram_event
    from coinpilot_ai.server.syncer import MarketSyncer
    from coinpilot_ai.server.telegram_bot import TelegramBotController, _fmt_2f, build_sample_alerts

    assert _fmt_2f("59746.98087914634") == "59,746.98"
    assert _fmt_2f("12.34567", signed=True) == "+12.35"
    assert _fmt_2f("-3.1", signed=True) == "-3.10"

    # 1. 验证提醒样式格式化与演示标记
    samples = build_sample_alerts()
    assert len(samples) == 4
    for sample in samples:
        text, markup = format_telegram_event(sample)
        assert "示例演示" in text
        assert "inline_keyboard" in markup

    # 2. 验证严格 chat_id 鉴权、中文指令、策略控制与两步二次确认急停
    store = _MemoryStore()
    cfg = ServerConfig(
        database_url="postgresql://unused",
        api_token="master-token-for-tg-bot-test-1234",
        sync_enabled=False,
        execution_enabled=False,
    )
    okx = _FakeOkxClient()
    syncer = MarketSyncer(store, okx, cfg)
    engine = ExecutionEngine(store, okx, cfg)
    sent_messages: list[tuple[str, object]] = []

    class _TestTelegramBot(TelegramBotController):
        async def send_message(self, text: str, *, reply_markup: Mapping[str, object] | None = None) -> bool:
            sent_messages.append((text, reply_markup))
            return True

        async def _api_post(self, method: str, payload: Mapping[str, object]) -> dict[str, object] | None:
            return {"ok": True}

    bot = _TestTelegramBot(engine, syncer, enabled=True, bot_token="fake-bot-token", chat_id="10086")

    async def _run() -> None:
        try:
            # 非授权 chat_id 必须完全静默忽略
            ignored = await bot.handle_update({"message": {"chat": {"id": 99999}, "text": "/status"}})
            assert ignored is None
            assert sent_messages == []

            # 授权 chat_id 发送中文指令“状态”
            reply = await bot.handle_update({"message": {"chat": {"id": 10086}, "text": "状态"}})
            assert reply is not None
            assert "CoinPilot AI 运行总览" in reply[0]
            assert "模拟 DEMO" in reply[0] and "实盘 LIVE" in reply[0]

            # 授权用户点“急停”先返回二次确认，不会直接触发急停
            ask = await bot.handle_update(
                {"callback_query": {"id": "cb1", "data": "ask:kill:demo:0", "message": {"chat": {"id": 10086}}}}
            )
            assert ask is not None and "二次确认" in ask[0]
            assert engine.get_risk_policy("demo").kill_switch is False

            # 确认执行急停后，demo 急停激活
            done = await bot.handle_update(
                {"callback_query": {"id": "cb2", "data": "do:kill:demo:0", "message": {"chat": {"id": 10086}}}}
            )
            assert done is not None and "已执行" in done[0]
            assert engine.get_risk_policy("demo").kill_switch is True

            # 确认解除急停
            resumed = await bot.handle_update(
                {"callback_query": {"id": "cb3", "data": "do:resume:demo", "message": {"chat": {"id": 10086}}}}
            )
            assert resumed is not None and "已解除" in resumed[0]
            assert engine.get_risk_policy("demo").kill_switch is False
        finally:
            await bot.stop()
            await engine.stop()
            await okx.close()

    asyncio.run(_run())


def test_notional_usdt_conversion_and_trade_panel_exact_close(tmp_path, app):
    from coinpilot_ai.trading.models import OrderDraft, contracts_to_notional, format_notional_u, notional_to_contracts
    from coinpilot_ai.trading.panel import TradeController

    btc_spec: dict[str, object] = {
        "instId": "BTC-USDT-SWAP",
        "ctType": "linear",
        "settleCcy": "USDT",
        "ctVal": "0.01",
        "ctValCcy": "BTC",
        "ctMult": "1",
        "lotSz": "0.01",
        "minSz": "0.01",
        "tickSz": "0.1",
    }
    # 价格 100,000，每张 0.01 BTC = 1,000 U；输入 2,550 U 向下对齐到 2.55 张
    contracts = notional_to_contracts("2550", "100000", btc_spec)
    assert contracts == Decimal("2.55")
    assert contracts_to_notional(contracts, "100000", btc_spec) == Decimal("2550.00")
    assert format_notional_u(Decimal("2550")) == "2,550.00 U"
    with pytest.raises(ValueError, match="低于最小下单额"):
        notional_to_contracts("5", "100000", btc_spec)

    vault = _MemoryVault()
    service = CockpitService(
        dict(DEFAULT_CONFIG),
        tmp_path / "notional_ui.db",
        tmp_path / "cache",
        vault=vault,
        autostart=False,
    )
    try:
        service.specs["BTC-USDT-SWAP"] = dict(btc_spec)
        service.quotes["BTC-USDT-SWAP"] = {"price": "100000", "time": time.time(), "source": "cloud"}
        panel = TradeController(service)
        panel.inst.setText("BTC-USDT-SWAP")
        panel.size.setText("2550")
        draft = panel.draft()
        assert draft.size == "2.55"
        assert "2,550.00 U" in panel.size_preview.text()

        # 载入精确平仓草稿后未修改金额时，必须保留精确张数不留残渣
        panel.load_draft(OrderDraft("BTC-USDT-SWAP", action="close", direction="long", size="1.37", margin="cross"))
        assert panel.size.text() == "1370.00"
        assert panel.draft().size == "1.37"

        # 持仓表格展示名义仓位 U
        service.positions = [{
            "posId": "p1",
            "instId": "BTC-USDT-SWAP",
            "posSide": "long",
            "mgnMode": "cross",
            "pos": "2.5",
            "availPos": "2.5",
            "avgPx": "100000",
            "notionalUsd": "2500",
            "upl": "120",
            "lever": "3",
        }]
        panel.bottom.show()
        panel.refresh("account")
        cell = panel.position_table.item(0, 2)
        assert cell is not None and cell.text() == "2,500.00 U"
    finally:
        service.close()
