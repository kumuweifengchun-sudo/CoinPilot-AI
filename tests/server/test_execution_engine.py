"""云端 7×24 自动量化执行引擎、风控熔断、对账恢复与 FastAPI/WS 控制面的离线全链路测试。"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from decimal import Decimal
import math
import time
from typing import Literal

from fastapi.testclient import TestClient
import pytest

from coinpilot_ai.market.buffer import CandleRow
from coinpilot_ai.market.intervals import floor_time, shift
from coinpilot_ai.research.evaluator import Environment
from coinpilot_ai.server.app import create_app
from coinpilot_ai.server.config import ServerConfig
from coinpilot_ai.server.execution import ExecutionEngine
from coinpilot_ai.server.okx_private import OkxApiError
from coinpilot_ai.server.okx_public import OkxPublicClient
from coinpilot_ai.trading.models import OrderDraft
from tests.server.test_server_api import _MemoryStore

TOKEN = "test-secret-token-123456"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}

SWAP_SPEC: dict[str, object] = {
    "instId": "BTC-USDT-SWAP",
    "state": "live",
    "ctType": "linear",
    "settleCcy": "USDT",
    "ctVal": "0.01",
    "ctMult": "1",
    "ctValCcy": "BTC",
    "lotSz": "1",
    "minSz": "1",
    "tickSz": "0.1",
}

SIMPLE_CROSS_STRATEGY: dict[str, object] = {
    "bar": "1H",
    "direction": "both",
    "long_conditions": [
        {
            "metric": "indicator",
            "indicator": {"definition": "builtin.ema", "definition_revision": 1, "inputs": {"period": 3}},
            "line": "value",
            "op": "cross_above",
            "compare": {
                "indicator": {"definition": "builtin.ema", "definition_revision": 1, "inputs": {"period": 8}},
                "line": "value",
            },
        }
    ],
    "short_conditions": [
        {
            "metric": "indicator",
            "indicator": {"definition": "builtin.ema", "definition_revision": 1, "inputs": {"period": 3}},
            "line": "value",
            "op": "cross_below",
            "compare": {
                "indicator": {"definition": "builtin.ema", "definition_revision": 1, "inputs": {"period": 8}},
                "line": "value",
            },
        }
    ],
    "stop_mode": "atr",
    "atr_period": 5,
    "atr_stop_mult": "2.0",
    "trailing_atr_mult": "2.0",
    "target_mode": "none",
    "risk_percent": "1.0",
    "max_leverage": "3",
    "reverse_on_signal": True,
}


class FakePublicClient(OkxPublicClient):
    def __init__(self, candles: list[CandleRow]) -> None:
        self._candles = list(candles)

    async def close(self) -> None:
        return None

    async def fetch_swap_instruments(self) -> list[dict[str, object]]:
        return [dict(SWAP_SPEC)]

    async def fetch_candles_range(
        self,
        inst_id: str,
        bar: str,
        begin_ms: int,
        end_ms: int | None = None,
        *,
        max_pages: int = 80,
    ) -> list[CandleRow]:
        upper = end_ms if end_ms is not None else 10**18
        return [row for row in self._candles if begin_ms <= row[0] <= upper]


class FakeOkxPrivateBroker:
    """支持单向/双向持仓、附带止损、改单、不确定超时与保护单故障注入的离线模拟交易所。"""

    def __init__(
        self,
        environment: Environment = "demo",
        *,
        pos_mode: Literal["net_mode", "long_short_mode"] = "net_mode",
        equity: str = "10000",
        price: str = "50000.0",
        configured: bool = True,
    ) -> None:
        self._environment: Environment = environment
        self._configured = configured
        self.pos_mode = pos_mode
        self.equity = equity
        self.upl = "0"
        self.price = price
        self.orders: dict[str, dict[str, object]] = {}
        self.pending_orders: list[dict[str, object]] = []
        self.account_bills: list[dict[str, object]] = []
        self.algos: dict[str, dict[str, object]] = {}
        self.positions: dict[tuple[str, str, str], Decimal] = {}
        self.fail_next_order_uncertain = False
        self.uncertain_actually_filled = False
        self.fail_attached_stop = False
        self.fail_fallback_algo = False
        self.amended_stops: list[str] = []
        self.canceled_orders: list[str] = []
        self.leverages_set: list[tuple[str, str, str, str | None]] = []
        self._seq = 0

    @property
    def environment(self) -> Environment:
        return self._environment

    @property
    def configured(self) -> bool:
        return self._configured

    async def close(self) -> None:
        return None

    async def get_account_config(self) -> dict[str, object]:
        return {"posMode": self.pos_mode, "acctLv": "2"}

    async def get_balance(self) -> dict[str, object]:
        return {"totalEq": self.equity, "availEq": self.equity, "upl": self.upl}

    async def get_positions(self, inst_id: str | None = None) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        px = Decimal(self.price)
        for (inst, mgn, pside), sz in self.positions.items():
            if sz == 0:
                continue
            if inst_id and inst != inst_id:
                continue
            rows.append({
                "instId": inst,
                "mgnMode": mgn,
                "posSide": pside,
                "pos": str(sz),
                "availPos": str(abs(sz)),
                "avgPx": self.price,
                "markPx": self.price,
                "notionalUsd": str(abs(sz) * Decimal("0.01") * px),
            })
        return rows

    async def get_pending_orders(self, inst_id: str | None = None) -> list[dict[str, object]]:
        return [o for o in self.pending_orders if not inst_id or o.get("instId") == inst_id]

    async def get_pending_algos(
        self,
        inst_id: str | None = None,
        ord_type: str = "conditional",
    ) -> list[dict[str, object]]:
        return [a for a in self.algos.values() if not inst_id or a.get("instId") == inst_id]

    async def get_order(
        self,
        inst_id: str,
        *,
        cl_ord_id: str | None = None,
        ord_id: str | None = None,
    ) -> dict[str, object] | None:
        if cl_ord_id and cl_ord_id in self.orders:
            return dict(self.orders[cl_ord_id])
        for row in self.orders.values():
            if ord_id and row.get("ordId") == ord_id:
                return dict(row)
        return None

    async def get_ticker(self, inst_id: str) -> dict[str, object]:
        return {"instId": inst_id, "last": self.price, "markPx": self.price}

    def _apply_fill(self, payload: Mapping[str, object]) -> dict[str, object]:
        self._seq += 1
        ord_id = f"ord_{self._seq}"
        cid = str(payload["clOrdId"])
        inst = str(payload["instId"])
        mgn = str(payload["tdMode"])
        sz = Decimal(str(payload["sz"]))
        side = str(payload["side"])

        if self.pos_mode == "long_short_mode":
            pside = str(payload.get("posSide") or "long")
            key = (inst, mgn, pside)
            delta = sz if (pside == "long" and side == "buy") or (pside == "short" and side == "sell") else -sz
            new_sz = self.positions.get(key, Decimal(0)) + delta
            if new_sz <= 0:
                self.positions.pop(key, None)
            else:
                self.positions[key] = new_sz
        else:
            key = (inst, mgn, "net")
            delta = sz if side == "buy" else -sz
            new_sz = self.positions.get(key, Decimal(0)) + delta
            if new_sz == 0:
                self.positions.pop(key, None)
            else:
                self.positions[key] = new_sz

        attached_out: list[dict[str, object]] = []
        raw_attached = payload.get("attachAlgoOrds")
        if isinstance(raw_attached, list) and raw_attached:
            if self.fail_attached_stop:
                attached_out.append({"failCode": "51279", "algoId": ""})
            else:
                algo_id = f"algo_{self._seq}"
                self.algos[algo_id] = {"instId": inst, "algoId": algo_id, **dict(raw_attached[0])}
                attached_out.append({"algoId": algo_id, "failCode": "0"})

        record: dict[str, object] = {
            "ordId": ord_id,
            "clOrdId": cid,
            "instId": inst,
            "state": "filled",
            "avgPx": self.price,
            "accFillSz": str(sz),
            "attachAlgoOrds": attached_out,
        }
        self.orders[cid] = record
        return record

    async def place_order(self, payload: Mapping[str, object]) -> dict[str, object]:
        if self.fail_next_order_uncertain:
            self.fail_next_order_uncertain = False
            if self.uncertain_actually_filled:
                self._apply_fill(payload)
            raise OkxApiError("OKX 请求超时", code="50004", uncertain=True)
        record = self._apply_fill(payload)
        return {"ordId": record["ordId"], "clOrdId": record["clOrdId"], "sCode": "0"}

    async def cancel_order(
        self,
        inst_id: str,
        *,
        ord_id: str | None = None,
        cl_ord_id: str | None = None,
    ) -> dict[str, object]:
        if ord_id:
            self.canceled_orders.append(ord_id)
            self.pending_orders = [o for o in self.pending_orders if o.get("ordId") != ord_id]
        return {"ordId": ord_id or "", "sCode": "0"}

    async def place_algo_order(self, payload: Mapping[str, object]) -> dict[str, object]:
        if self.fail_fallback_algo:
            raise OkxApiError("止损挂单失败", code="51279", uncertain=False)
        self._seq += 1
        algo_id = f"algo_{self._seq}"
        self.algos[algo_id] = {"algoId": algo_id, **dict(payload)}
        return {"algoId": algo_id, "sCode": "0"}

    async def amend_algo_order(self, payload: Mapping[str, object]) -> dict[str, object]:
        algo_id = str(payload.get("algoId") or "")
        new_sl = str(payload.get("newSlTriggerPx") or "")
        self.amended_stops.append(new_sl)
        if algo_id in self.algos:
            self.algos[algo_id]["slTriggerPx"] = new_sl
        return {"algoId": algo_id, "sCode": "0"}

    async def cancel_algo_orders(self, items: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
        for item in items:
            algo_id = str(item.get("algoId") or "")
            self.algos.pop(algo_id, None)
        return [{"sCode": "0"} for _ in items]

    async def set_leverage(
        self,
        inst_id: str,
        lever: str,
        mgn_mode: str,
        *,
        pos_side: str | None = None,
    ) -> dict[str, object]:
        self.leverages_set.append((inst_id, lever, mgn_mode, pos_side))
        return {"instId": inst_id, "lever": lever}

    async def get_leverage_info(self, inst_id: str, mgn_mode: str) -> list[dict[str, object]]:
        return [{"instId": inst_id, "mgnMode": mgn_mode, "lever": "5", "posSide": "net"}]

    async def get_fills_history(
        self,
        begin_ms: int,
        end_ms: int,
        inst_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        return []

    async def get_orders_history(
        self,
        begin_ms: int,
        end_ms: int,
        inst_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        return list(self.orders.values())

    async def get_bills_history(
        self,
        begin_ms: int,
        end_ms: int,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        return []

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
        if after:
            return []
        rows: list[dict[str, object]] = []
        for row in self.account_bills:
            try:
                ts_ms = int(str(row.get("ts") or 0))
            except (ValueError, TypeError):
                continue
            if begin_ms <= ts_ms <= end_ms:
                rows.append(dict(row))
        return rows[:limit]


def _make_candles(count: int, bar: str = "1H", *, warmup_count: int = 60) -> list[CandleRow]:
    # 让前 warmup_count 根 K 线紧贴当前时间之前，使预热窗口与真实线上一致
    anchor_now = floor_time(int(time.time() * 1000), bar)
    ts = shift(anchor_now, bar, -(warmup_count + 1))
    rows: list[CandleRow] = []
    price = 50000.0
    for i in range(count):
        # 清晰的多轮上升/下跌反转波段，确保触发开多、追踪止损上移与反手做空
        drift = 450.0 * math.sin(i / 8.0)
        opened = price
        closed = max(10000.0, opened + drift)
        high = max(opened, closed) + 250.0
        low = min(opened, closed) - 250.0
        rows.append((ts, round(opened, 1), round(high, 1), round(low, 1), round(closed, 1), 100.0, 1.0, 50000.0, 1))
        ts = shift(ts, bar)
        price = closed
    return rows


def _make_config() -> ServerConfig:
    return ServerConfig(
        database_url="postgresql://unused",
        api_token=TOKEN,
        sync_enabled=False,
        execution_enabled=False,
    )


def test_autonomous_strategy_open_trail_reverse_and_idempotency() -> None:
    candles = _make_candles(120, bar="1H")
    store = _MemoryStore()
    store.upsert_instruments([SWAP_SPEC])
    store.upsert_candles("BTC-USDT-SWAP", "1H", candles[:60])

    demo_broker = FakeOkxPrivateBroker("demo", pos_mode="net_mode")
    live_broker = FakeOkxPrivateBroker("live", pos_mode="long_short_mode")
    engine = ExecutionEngine(
        store,
        FakePublicClient(candles[:60]),
        _make_config(),
        private_clients={"demo": demo_broker, "live": live_broker},
    )

    async def scenario() -> None:
        # 实盘无需任何模拟盘验收即可直接创建并运行策略
        inst_live = await engine.create_instance(
            "live",
            name="实盘双向波段",
            instrument="BTCUSDT",
            strategy=SIMPLE_CROSS_STRATEGY,
            margin_mode="cross",
            leverage="3",
            warmup_bars=60,
        )
        started = await engine.start_instance("live", str(inst_live["instance_id"]))
        assert started["status"] == "running"
        assert len(live_broker.leverages_set) == 2  # long_short_mode 分别为 long/short 设置杠杆

        # 同环境同合约禁止第二个策略并发运行
        conflict = await engine.create_instance(
            "live",
            name="冲突策略",
            instrument="BTC-USDT-SWAP",
            strategy=SIMPLE_CROSS_STRATEGY,
            warmup_bars=60,
        )
        with pytest.raises(ValueError, match="已有运行中的策略实例"):
            await engine.start_instance("live", str(conflict["instance_id"]))

        # 逐步喂入后续收盘 K 线，触发自动开仓、移动止损改单与反手平开
        all_actions: list[dict[str, object]] = []
        for row in candles[60:]:
            live_broker.price = str(row[4])
            step_res = await engine.step_instance("live", str(inst_live["instance_id"]), closed_candles=[row])
            actions = step_res["actions"]
            assert isinstance(actions, list)
            all_actions.extend(actions)

        assert len(live_broker.orders) >= 2
        assert len(live_broker.amended_stops) >= 1

        # 重复喂最后一根已收盘 K 线绝不二次下单
        before_count = len(live_broker.orders)
        dup = await engine.step_instance("live", str(inst_live["instance_id"]), closed_candles=[candles[-1]])
        assert dup["processed_bars"] == 0
        assert len(live_broker.orders) == before_count

        # 模拟盘环境完全隔离，没有任何实盘记录泄漏
        assert engine.list_instances("demo") == []
        assert engine.list_orders("demo") == []

    asyncio.run(scenario())


def test_uncertain_timeout_reconcile_protection_failure_and_phantom_position() -> None:
    candles = _make_candles(120, bar="1H")
    store = _MemoryStore()
    store.upsert_instruments([SWAP_SPEC])
    store.upsert_candles("BTC-USDT-SWAP", "1H", candles[:60])

    broker = FakeOkxPrivateBroker("demo", pos_mode="net_mode")
    engine = ExecutionEngine(
        store,
        FakePublicClient(candles[:60]),
        _make_config(),
        private_clients={"demo": broker, "live": FakeOkxPrivateBroker("live", configured=False)},
    )

    async def scenario() -> None:
        # 1. 不确定超时 -> 落库 unknown 且拒绝重复下单 -> reconcile 查单恢复 filled
        broker.fail_next_order_uncertain = True
        broker.uncertain_actually_filled = True
        draft = OrderDraft(
            instrument="BTC-USDT-SWAP",
            action="open",
            direction="long",
            order_type="market",
            size="2",
            margin="cross",
            stop_loss="48000.0",
        )
        res = await engine.execute_order("demo", draft, source="ai_autonomous", client_id="cp_timeout_1")
        assert res["status"] == "unknown"

        with pytest.raises(ValueError, match="待对账"):
            await engine.execute_order("demo", draft, source="ai_autonomous", client_id="cp_timeout_2")

        rec = await engine.reconcile_env("demo")
        assert rec["orders_checked"] == 1
        saved = engine.list_orders("demo")[0]
        assert saved["status"] == "filled"

        # 2. 对账发现本地空仓但交易所存在未受管持仓（幽灵持仓）-> 启动被拒绝并 error_halted
        inst = await engine.create_instance(
            "demo",
            name="幽灵持仓测试",
            instrument="BTC-USDT-SWAP",
            strategy=SIMPLE_CROSS_STRATEGY,
            warmup_bars=60,
        )
        with pytest.raises(ValueError, match="未受管持仓"):
            await engine.start_instance("demo", str(inst["instance_id"]))
        halted_inst = engine.get_instance("demo", str(inst["instance_id"]))
        assert halted_inst is not None and halted_inst["status"] == "error_halted"

        # 3. 清理仓位后重置并启动，注入附带+补挂止损双失败 -> 自动保护性平仓并 error_halted
        broker.positions.clear()
        await engine.transition_instance("demo", str(inst["instance_id"]), "reset")
        await engine.start_instance("demo", str(inst["instance_id"]))

        broker.fail_attached_stop = True
        broker.fail_fallback_algo = True
        halted = False
        for row in candles[60:]:
            broker.price = str(row[4])
            step = await engine.step_instance("demo", str(inst["instance_id"]), closed_candles=[row])
            if step["status"] == "error_halted":
                halted = True
                break
        assert halted
        assert broker.positions == {}  # 保护性紧急平仓已执行，零裸仓残留

    asyncio.run(scenario())


def test_server_execution_api_kill_switch_risk_and_ws_stream() -> None:
    candles = _make_candles(80, bar="1H")
    store = _MemoryStore()
    store.upsert_instruments([SWAP_SPEC])
    store.upsert_candles("BTC-USDT-SWAP", "1H", candles[:60])

    demo_broker = FakeOkxPrivateBroker("demo", pos_mode="net_mode", price="50000.0")
    demo_broker.pending_orders.append({"instId": "BTC-USDT-SWAP", "ordId": "pending_99"})
    live_broker = FakeOkxPrivateBroker("live", pos_mode="net_mode", price="50000.0")

    app = create_app(
        _make_config(),
        store=store,
        okx=FakePublicClient(candles[:60]),
        private_clients={"demo": demo_broker, "live": live_broker},
    )

    with TestClient(app) as client:
        # 未鉴权拒绝
        assert client.get("/api/v1/execution/demo/status").status_code == 401

        # 配置风控策略（开启 AI 自主单笔预算 600 USDT）
        put_risk = client.put(
            "/api/v1/execution/live/risk",
            headers=HEADERS,
            json={
                "policy": {
                    "require_stop_loss": True,
                    "ai_autonomous_max_order_usdt": "600",
                    "daily_loss_limit_enabled": False,
                }
            },
        )
        assert put_risk.status_code == 200

        # AI Autonomous 下单超预算（2 张 * 0.01 * 50000 = 1000 USDT > 600）被风控拦截
        rejected = client.post(
            "/api/v1/execution/live/orders",
            headers=HEADERS,
            json={
                "instrument": "BTC-USDT-SWAP",
                "action": "open",
                "direction": "long",
                "order_type": "market",
                "size": "2",
                "stop_loss": "48500.0",
                "source": "ai_autonomous",
            },
        )
        assert rejected.status_code == 200
        assert rejected.json()["order"]["status"] == "rejected_by_risk"
        assert rejected.json()["order"]["code"] == "AI_AUTONOMOUS_BUDGET_LIMIT"

        # 预算内（1 张 = 500 USDT）直接实盘开仓成功
        filled = client.post(
            "/api/v1/execution/live/orders",
            headers=HEADERS,
            json={
                "instrument": "BTC-USDT-SWAP",
                "action": "open",
                "direction": "long",
                "order_type": "market",
                "size": "1",
                "stop_loss": "48500.0",
                "source": "ai_autonomous",
            },
        )
        assert filled.status_code == 200
        assert filled.json()["order"]["status"] == "filled"
        assert len(live_broker.positions) == 1

        # WebSocket 事件流推送与全局一键急停（附带市价全平）
        with client.websocket_connect(f"/api/v1/ws/execution?token={TOKEN}") as ws:
            first_event = ws.receive_json()
            assert first_event["env"] == "live"

            ks = client.post(
                "/api/v1/execution/live/kill-switch",
                headers=HEADERS,
                json={"active": True, "reason": "实盘应急停机", "emergency_close_all": True},
            )
            assert ks.status_code == 200
            body = ks.json()
            assert body["kill_switch"] is True
            assert len(body["closed_positions"]) == 1
            assert live_broker.positions == {}

        # 急停激活状态下再开仓被拦截
        blocked = client.post(
            "/api/v1/execution/live/orders",
            headers=HEADERS,
            json={
                "instrument": "BTC-USDT-SWAP",
                "action": "open",
                "direction": "long",
                "order_type": "market",
                "size": "1",
                "stop_loss": "48500.0",
                "source": "strategy",
            },
        )
        assert blocked.status_code == 200
        assert blocked.json()["order"]["code"] == "KILL_SWITCH"

        # 审计日志完整落库
        audits = client.get("/api/v1/execution/live/audit", headers=HEADERS)
        assert audits.status_code == 200
        types = {item["type"] for item in audits.json()["items"]}
        assert {"risk_policy_updated", "risk_rejected", "order_executed", "kill_switch"}.issubset(types)

        # 解除急停后测试新增的统一私有代理端点（账户快照、杠杆、止盈止损、撤单、历史成交）
        client.post("/api/v1/execution/live/kill-switch", headers=HEADERS, json={"active": False})
        acct = client.get("/api/v1/execution/live/account", headers=HEADERS)
        assert acct.status_code == 200
        assert acct.json()["configured"] is True
        assert acct.json()["account"]["posMode"] == "net_mode"

        lev_info = client.get("/api/v1/execution/live/leverage", headers=HEADERS, params={"instrument": "BTC-USDT-SWAP", "margin_mode": "cross"})
        assert lev_info.status_code == 200
        assert lev_info.json()["items"][0]["lever"] == "5"

        set_lev = client.post(
            "/api/v1/execution/live/set-leverage",
            headers=HEADERS,
            json={"instrument": "BTC-USDT-SWAP", "leverage": "3", "margin_mode": "cross", "source": "manual"},
        )
        assert set_lev.status_code == 200
        assert set_lev.json()["status"] == "updated"

        algo = client.post(
            "/api/v1/execution/live/algo-order",
            headers=HEADERS,
            json={"payload": {"instId": "BTC-USDT-SWAP", "slTriggerPx": "48000", "ordType": "conditional", "sz": "1"}, "source": "manual"},
        )
        assert algo.status_code == 200
        algo_id = algo.json()["algo_id"]
        assert algo_id

        cancel_algo = client.post(
            "/api/v1/execution/live/cancel-algos",
            headers=HEADERS,
            json={"items": [{"instId": "BTC-USDT-SWAP", "algoId": algo_id}], "source": "manual"},
        )
        assert cancel_algo.status_code == 200

        cancel_ord = client.post(
            "/api/v1/execution/live/cancel-order",
            headers=HEADERS,
            json={"instrument": "BTC-USDT-SWAP", "order_id": "pending_1", "source": "manual"},
        )
        assert cancel_ord.status_code == 200
        assert cancel_ord.json()["status"] == "canceled"

        hist = client.get(
            "/api/v1/execution/live/history",
            headers=HEADERS,
            params={"begin_ms": 1_700_000_000_000, "end_ms": 1_700_086_400_000},
        )
        assert hist.status_code == 200
        assert "orders" in hist.json() and "fills" in hist.json() and "bills" in hist.json()


def test_execution_instance_fixed_budget_and_update_endpoint() -> None:
    store = _MemoryStore()
    store.upsert_instruments([SWAP_SPEC])
    # 生成足够数量的连续 K 线用于策略预热
    base_ms = floor_time(int(time.time() * 1000), "1H") - 100 * 3600 * 1000
    candles: list[CandleRow] = []
    for i in range(100):
        px = 50000.0 + math.sin(i / 4.0) * 800.0
        candles.append((base_ms + i * 3600 * 1000, px, px + 200.0, px - 200.0, px + 50.0, 100.0, 100.0, 5000000.0, 1))
    cfg = ServerConfig(
        database_url="postgresql://mock/mock",
        api_token=TOKEN,
        sync_enabled=False,
        execution_enabled=False,
    )
    demo = FakeOkxPrivateBroker("demo", equity="10000", price="50000.0")
    live = FakeOkxPrivateBroker("live", equity="10000", price="50000.0")
    app = create_app(cfg, store=store, okx=FakePublicClient(candles), private_clients={"demo": demo, "live": live})

    with TestClient(app) as client:
        # fixed_budget 缺少 budget_usdt 返回 400
        bad = client.post(
            "/api/v1/execution/demo/instances",
            headers=HEADERS,
            json={
                "name": "无预算报错",
                "instrument": "BTC-USDT-SWAP",
                "strategy": SIMPLE_CROSS_STRATEGY,
                "sizing_mode": "fixed_budget",
            },
        )
        assert bad.status_code == 400

        created = client.post(
            "/api/v1/execution/demo/instances",
            headers=HEADERS,
            json={
                "name": "200U本金测试",
                "instrument": "BTC-USDT-SWAP",
                "strategy": SIMPLE_CROSS_STRATEGY,
                "leverage": "5",
                "warmup_bars": 60,
                "sizing_mode": "fixed_budget",
                "budget_usdt": "200",
            },
        )
        assert created.status_code == 200
        item = created.json()["item"]
        inst_id = item["instance_id"]
        assert item["sizing_mode"] == "fixed_budget"
        assert item["budget_usdt"] == "200"

        # 热更新本金预算
        updated = client.put(
            f"/api/v1/execution/demo/instances/{inst_id}/budget",
            headers=HEADERS,
            json={"sizing_mode": "fixed_budget", "budget_usdt": "350"},
        )
        assert updated.status_code == 200
        assert updated.json()["item"]["budget_usdt"] == "350"

    # 验证 _effective_instance_equity 严格按 min(total_eq, budget_usdt) 封顶不随盈利扩大
    engine = ExecutionEngine(store, FakePublicClient(candles), cfg, private_clients={"demo": demo, "live": live})
    row = engine.get_instance("demo", inst_id)
    assert row is not None
    assert engine._effective_instance_equity(row, Decimal("10000")) == Decimal("350")
    assert engine._effective_instance_equity(row, Decimal("250")) == Decimal("250")
    assert engine._effective_instance_equity(row, Decimal("50000")) == Decimal("350")


def test_equity_history_merges_bills_snapshots_and_isolates_envs() -> None:
    store = _MemoryStore()
    candles = _make_candles(20)
    cfg = ServerConfig(
        database_url="postgresql://mock/mock",
        api_token=TOKEN,
        sync_enabled=False,
        execution_enabled=False,
    )
    now_ms = int(time.time() * 1000)
    demo = FakeOkxPrivateBroker("demo", equity="10000", price="50000.0")
    live = FakeOkxPrivateBroker("live", equity="12500", price="50000.0")
    live.account_bills = [
        {
            "billId": "b1",
            "ts": str(now_ms - 3 * 3600_000),
            "type": "1",
            "instId": "",
            "balChg": "2000",
            "pnl": "0",
            "fee": "0",
            "bal": "10000",
        },
        {
            "billId": "b2",
            "ts": str(now_ms - 2 * 3600_000),
            "type": "2",
            "instId": "BTC-USDT-SWAP",
            "balChg": "2480",
            "pnl": "2500",
            "fee": "-20",
            "bal": "12480",
        },
        {
            "billId": "b3",
            "ts": str(now_ms - 3600_000),
            "type": "8",
            "instId": "BTC-USDT-SWAP",
            "balChg": "20",
            "pnl": "0",
            "fee": "0",
            "bal": "12500",
        },
    ]
    app = create_app(cfg, store=store, okx=FakePublicClient(candles), private_clients={"demo": demo, "live": live})

    with TestClient(app) as client:
        resp_live = client.get("/api/v1/execution/live/equity-history?days=7", headers=HEADERS)
        assert resp_live.status_code == 200
        data = resp_live.json()
        assert data["env"] == "live"
        assert len(data["bills"]) == 3
        assert len(data["curve"]) >= 3
        summary = data["summary"]
        assert Decimal(str(summary["current_equity"])) == Decimal("12500")
        assert Decimal(str(summary["start_equity"])) == Decimal("10000")
        assert Decimal(str(summary["change_usdt"])) == Decimal("2500")
        assert Decimal(str(summary["net_transfer"])) == Decimal("2000")
        assert Decimal(str(summary["total_pnl"])) == Decimal("2500")
        assert Decimal(str(summary["total_fee"])) == Decimal("-20")
        assert Decimal(str(summary["total_funding"])) == Decimal("20")

        # 验证 demo 与 live 严格隔离
        resp_demo = client.get("/api/v1/execution/demo/equity-history?days=7", headers=HEADERS)
        assert resp_demo.status_code == 200
        demo_data = resp_demo.json()
        assert demo_data["bills"] == []
        assert Decimal(str(demo_data["summary"]["current_equity"])) == Decimal("10000")
