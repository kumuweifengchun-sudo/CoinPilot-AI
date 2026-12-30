"""云端交易复盘归集与日志、自定义指标库＋远端回测、币种图标代理离线测试。"""
from __future__ import annotations

from decimal import Decimal
import time

from fastapi.testclient import TestClient
import httpx

from coinpilot_ai.market.intervals import floor_time, shift
from coinpilot_ai.server.app import create_app
from coinpilot_ai.server.config import ServerConfig
from coinpilot_ai.server.okx_public import OkxPublicClient
from coinpilot_ai.server.updates import AssetIconRelay
from tests.server.test_execution_engine import FakeOkxPrivateBroker, SWAP_SPEC
from tests.server.test_server_api import _MemoryStore

TOKEN = "cloud-ext-token-123456"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class _ReviewBroker(FakeOkxPrivateBroker):
    def __init__(self, fills: list[dict[str, object]], bills: list[dict[str, object]]) -> None:
        super().__init__()
        self._fills = fills
        self._bills = bills

    async def get_fills_history(
        self, begin_ms: int, end_ms: int, inst_id: str | None = None, limit: int = 100
    ) -> list[dict[str, object]]:
        return list(self._fills)

    async def get_bills_history(
        self, begin_ms: int, end_ms: int, limit: int = 100
    ) -> list[dict[str, object]]:
        return list(self._bills)


def _make_app(
    *,
    store: _MemoryStore | None = None,
    demo_broker: FakeOkxPrivateBroker | None = None,
    icon_handler=None,
) -> tuple[TestClient, _MemoryStore]:
    db = store or _MemoryStore()
    cfg = ServerConfig(
        database_url="postgresql://unused",
        api_token=TOKEN,
        okx_base_url="https://example.invalid",
        default_symbols=("BTC-USDT-SWAP",),
        sync_bars=("1H",),
        sync_enabled=False,
        execution_enabled=False,
    )
    icon_relay = None
    if icon_handler is not None:
        http_client = httpx.AsyncClient(transport=httpx.MockTransport(icon_handler), follow_redirects=False)
        icon_relay = AssetIconRelay(client=http_client, cache_ttl=3600.0)
    app = create_app(
        cfg,
        store=db,
        okx=OkxPublicClient("https://example.invalid"),
        private_clients={"demo": demo_broker or FakeOkxPrivateBroker(), "live": FakeOkxPrivateBroker()},
        icon_relay=icon_relay,
    )
    return TestClient(app), db


def test_cloud_review_aggregation_and_persistent_notes() -> None:
    now_ms = int(time.time() * 1000)
    t_open = now_ms - 3_600_000
    t_close = now_ms - 1_800_000
    fills: list[dict[str, object]] = [
        {
            "billId": "101",
            "tradeId": "101",
            "ordId": "o1",
            "instId": "BTC-USDT-SWAP",
            "fillTime": str(t_open),
            "ts": str(t_open),
            "side": "buy",
            "posSide": "long",
            "mgnMode": "cross",
            "fillSz": "2",
            "fillPx": "60000",
            "fillPnl": "0",
            "fee": "-1",
            "feeCcy": "USDT",
        },
        {
            "billId": "102",
            "tradeId": "102",
            "ordId": "o2",
            "instId": "BTC-USDT-SWAP",
            "fillTime": str(t_close),
            "ts": str(t_close),
            "side": "sell",
            "posSide": "long",
            "mgnMode": "cross",
            "fillSz": "2",
            "fillPx": "61000",
            "fillPnl": "20",
            "fee": "-1",
            "feeCcy": "USDT",
        },
    ]
    bills: list[dict[str, object]] = [
        {
            "billId": "201",
            "type": "8",
            "instId": "BTC-USDT-SWAP",
            "posSide": "long",
            "ts": str(t_open + 60_000),
            "balChg": "-0.5",
            "ccy": "USDT",
        }
    ]
    client, _ = _make_app(demo_broker=_ReviewBroker(fills, bills))
    with client:
        assert client.get(
            "/api/v1/execution/demo/review",
            params={"begin_ms": t_open - 60_000, "end_ms": now_ms, "sync": "true"},
        ).status_code == 401

        r_sync = client.get(
            "/api/v1/execution/demo/review",
            params={"begin_ms": t_open - 60_000, "end_ms": now_ms, "sync": "true"},
            headers=HEADERS,
        )
        assert r_sync.status_code == 200
        body = r_sync.json()
        assert body["synced_fills"] == 2
        assert len(body["trades"]) == 1
        trade = body["trades"][0]
        assert trade["id"] == "101:long"
        assert Decimal(str(trade["net"])) == Decimal("17.5")
        assert body["statistics"]["trades"] == 1
        assert len(body["equity_curve"]) == 1

        # 保存交易日志并再次以 sync=false 读取，验证跨请求持久化与 R 值统计
        r_note = client.put(
            "/api/v1/execution/demo/review/notes/101:long",
            json={"reason": "均线突破", "mistake": "", "tags": ["趋势", "突破"], "risk_budget": "10"},
            headers=HEADERS,
        )
        assert r_note.status_code == 200
        r_cached = client.get(
            "/api/v1/execution/demo/review",
            params={"begin_ms": t_open - 60_000, "end_ms": now_ms, "sync": "false"},
            headers=HEADERS,
        )
        assert r_cached.status_code == 200
        cached_body = r_cached.json()
        assert cached_body["trades"][0]["note"]["reason"] == "均线突破"
        assert cached_body["trades"][0]["note"]["tags"] == ["趋势", "突破"]
        assert cached_body["statistics"]["r_samples"] == 1


def test_cloud_custom_indicator_crud_and_remote_backtest() -> None:
    store = _MemoryStore()
    store.upsert_instruments([SWAP_SPEC])
    base_ms = floor_time(int(time.time() * 1000) - 80 * 3_600_000, "1H")
    candles = []
    for i in range(40):
        close = 100.0 + (20.0 if i % 6 >= 3 else 0.0)
        candles.append((shift(base_ms, "1H", i), close, close + 2.0, close - 2.0, close, 10.0, 0.0, 0.0, 1))
    store.upsert_candles("BTC-USDT-SWAP", "1H", candles)

    pine_source = (
        '//@version=6\n'
        'indicator("CloudBreakout", overlay=true)\n'
        'buy = close > 110\n'
        'plotshape(buy)\n'
    )
    client, _ = _make_app(store=store)
    with client:
        assert client.get("/api/v1/indicators").status_code == 401
        created = client.post(
            "/api/v1/indicators",
            json={"source": pine_source, "language": "pine", "identity": "custom.cloud_breakout"},
            headers=HEADERS,
        )
        assert created.status_code == 200
        ind = created.json()["indicator"]
        assert ind["id"] == "custom.cloud_breakout" and ind["revision"] == 1

        listed = client.get("/api/v1/indicators", headers=HEADERS)
        assert listed.status_code == 200
        assert any(item["id"] == "custom.cloud_breakout" for item in listed.json()["items"])

        # 直接在服务端使用已保存的 custom.* 指标执行远端回测
        bt = client.post(
            "/api/v1/backtest/run",
            json={
                "instrument": "BTC-USDT-SWAP",
                "begin_ms": candles[0][0],
                "end_ms": candles[-1][0],
                "auto_fetch": False,
                "include_funding": False,
                "strategy": {
                    "bar": "1H",
                    "direction": "long",
                    "stop_percent": "2",
                    "target_percent": "2",
                    "risk_percent": "1",
                    "conditions": [
                        {
                            "metric": "indicator",
                            "indicator": {"definition": "custom.cloud_breakout", "definition_revision": 1, "inputs": {}},
                            "line": "buy",
                            "op": "is_true",
                        }
                    ],
                },
            },
            headers=HEADERS,
        )
        assert bt.status_code == 200, bt.text
        assert bt.json()["result"]["coverage"]["bars"] == 40
        assert bt.json()["result"]["summary"]["trade_count"] >= 1

        # 删除自定义指标
        deleted = client.delete("/api/v1/indicators/custom.cloud_breakout", headers=HEADERS)
        assert deleted.status_code == 200 and deleted.json()["revisions_removed"] == 1
        assert client.delete("/api/v1/indicators/builtin.ema", headers=HEADERS).status_code == 400


def test_cloud_asset_icon_proxy_auth_cache_and_validation() -> None:
    calls = 0
    mode = {"kind": "png"}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert str(request.url) == "https://bin.bnbstatic.com/static/assets/logos/BTC.png"
        if mode["kind"] == "bad":
            return httpx.Response(200, content=b"<html>not a png</html>")
        return httpx.Response(200, content=PNG_BYTES)

    client, _ = _make_app(icon_handler=handler)
    with client:
        assert client.get("/api/v1/assets/icon/BTC").status_code == 401
        assert client.get("/api/v1/assets/icon/BAD-SYM!", headers=HEADERS).status_code == 400

        r1 = client.get("/api/v1/assets/icon/btc", headers=HEADERS)
        r2 = client.get("/api/v1/assets/icon/BTC", headers=HEADERS)
        assert r1.status_code == 200 and r1.content == PNG_BYTES
        assert r2.status_code == 200 and calls == 1

    # 非 PNG 内容必须拒绝
    mode["kind"] = "bad"
    client2, _ = _make_app(icon_handler=handler)
    with client2:
        assert client2.get("/api/v1/assets/icon/BTC", headers=HEADERS).status_code == 502
